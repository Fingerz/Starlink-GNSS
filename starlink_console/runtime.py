from __future__ import annotations

import json
import ipaddress
import socket
import subprocess
import threading
import time
from collections import deque
from dataclasses import asdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import psutil

from starlink_location_monitor import haversine_m
from starlink_nmea_bridge import GDL90Listener, GRPCPoller, NMEAGenerator, NMEAOutputServer

from .config import AppConfig, ReferenceProfile
from .db import Database
from .heuristics import assess_health
from .network import interface_catalog, resolve_bind_host, resolve_broadcast_host
from .wifi import WiFiManager


def _fix_to_dict(fix) -> dict[str, Any]:
    return {
        "timestamp": fix.timestamp.isoformat(),
        "lat": fix.lat,
        "lon": fix.lon,
        "alt_m": fix.alt_msl_m,
        "sog_kt": fix.sog_kt,
        "cog_deg": fix.cog_deg,
        "hdop": fix.hdop,
        "nic": fix.nic,
        "nacp": fix.nacp,
        "source": fix.source,
        "uncertainty_m": fix.uncertainty_m,
        "num_sv": fix.num_sv,
    }


class NMEAService:
    def __init__(self, telemetry: "TelemetryHub"):
        self.telemetry = telemetry
        self._generator = NMEAGenerator()
        self._server: NMEAOutputServer | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._running = False
        self._lock = threading.RLock()
        self._config: AppConfig | None = None

    def start(self, config: AppConfig) -> None:
        with self._lock:
            self.stop()
            if not config.nmea_enabled:
                self._config = config
                return

            self._config = config
            self._server = NMEAOutputServer(
                tcp_port=config.tcp_port if config.tcp_enabled else 0,
                udp_port=config.udp_port if config.udp_enabled else None,
                serial_port=config.serial_port if config.serial_enabled else None,
                serial_baud=config.serial_baud,
                bind_host=resolve_bind_host(config.nmea_interface),
                udp_broadcast_host=resolve_broadcast_host(config.nmea_interface),
            )
            self._server.start()
            self._stop.clear()
            self._running = True
            self._thread = threading.Thread(target=self._loop, name="nmea-service", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        assert self._config is not None
        interval = 1.0 / max(self._config.output_rate_hz, 0.2)
        tick = 0
        while not self._stop.is_set():
            fix = self.telemetry.selected_fix(self._config.nmea_mode)
            if fix and self._server:
                tick += 1
                ts = datetime.fromisoformat(fix["timestamp"])
                payload = ""
                payload += self._generator.gga(
                    utc=ts,
                    lat=fix["lat"],
                    lon=fix["lon"],
                    fix_quality=2,
                    num_sv=fix.get("num_sv", 12),
                    hdop=fix.get("hdop") or 1.0,
                    alt_msl=fix.get("alt_m", 0.0),
                )
                payload += self._generator.rmc(
                    utc=ts,
                    lat=fix["lat"],
                    lon=fix["lon"],
                    sog_kt=fix.get("sog_kt"),
                    cog_deg=fix.get("cog_deg"),
                )
                payload += self._generator.vtg(
                    cog_true=fix.get("cog_deg"),
                    sog_kt=fix.get("sog_kt"),
                )
                if tick % max(1, int(self._config.output_rate_hz)) == 0:
                    payload += self._generator.zda(utc=ts)
                payload += self._generator.psxsl(
                    source=fix["source"],
                    uncertainty_m=fix.get("uncertainty_m"),
                    nic=fix.get("nic") or 0,
                    nacp=fix.get("nacp") or 0,
                )
                self._server.send(payload)
            self._stop.wait(interval)

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=2)
            if self._server:
                self._server.stop()
            self._thread = None
            self._server = None
            self._running = False

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "tcp_port": self._config.tcp_port if self._config else None,
                "mode": self._config.nmea_mode if self._config else None,
                "clients": self._server.client_count if self._server else 0,
            }


class TelemetryHub:
    def __init__(self, db: Database, wifi: WiFiManager | None = None):
        self.db = db
        self.wifi = wifi
        self.grpc: GRPCPoller | None = None
        self.gdl90: GDL90Listener | None = None
        self._config = db.load_config()
        self._reference = db.get_active_reference()
        self._latest: dict[str, dict[str, Any] | None] = {"GRPC": None, "GDL90": None}
        self._history: dict[str, deque[dict[str, Any]]] = {
            "GRPC": deque(maxlen=240),
            "GDL90": deque(maxlen=240),
            "SELECTED": deque(maxlen=240),
        }
        self._watchers: list[threading.Event] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_seen: dict[str, str | None] = {"GRPC": None, "GDL90": None}
        self._prune_counter = 0
        self._last_starlink_route: tuple[str, str] | None = None

    def start(self) -> None:
        with self._lock:
            self._config = self.db.load_config()
            self._reference = self.db.get_active_reference()
            self._apply_starlink_route()
            if self._config.grpc_enabled:
                self.grpc = GRPCPoller(self._config.dish_addr, interval=max(0.5, 1.0 / self._config.monitor_interval_hz))
                self.grpc.start()
            if self._config.gdl90_enabled:
                self.gdl90 = GDL90Listener(
                    bind_host=resolve_bind_host(self._config.starlink_interface),
                    broadcast_host=resolve_broadcast_host(self._config.starlink_interface),
                )
                self.gdl90.start()
            self._stop.clear()
            self._thread = threading.Thread(target=self._sample_loop, name="telemetry-hub", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        if self.grpc:
            self.grpc.stop()
        if self.gdl90:
            self.gdl90.stop()

    def reload(self) -> None:
        self.stop()
        self._latest = {"GRPC": None, "GDL90": None}
        self._history = {k: deque(maxlen=240) for k in ("GRPC", "GDL90", "SELECTED")}
        self._last_seen = {"GRPC": None, "GDL90": None}
        self.start()

    def _apply_starlink_route(self) -> None:
        if not self.wifi:
            return
        interface = self._config.starlink_interface
        if not interface or interface == "any":
            return
        try:
            host = self._config.dish_addr.rsplit(":", 1)[0]
            ipaddress.ip_address(host)
        except Exception:
            return
        try:
            self.wifi.apply_host_route(interface, host)
            self._last_starlink_route = (interface, host)
        except Exception:
            pass

    def _sample_loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                self._config = self.db.load_config()
                self._reference = self.db.get_active_reference()
                if self._config.dish_addr and self.grpc:
                    self.grpc.dish_addr = self._config.dish_addr

            self._ingest_fix("GRPC", self.grpc.get_fix() if self.grpc else None)
            self._ingest_fix("GDL90", self.gdl90.get_fix() if self.gdl90 else None)

            selected = self.selected_fix(self._config.nmea_mode)
            if selected:
                self._history["SELECTED"].append(selected)

            self._notify_watchers()
            self._stop.wait(1.0 / max(self._config.monitor_interval_hz, 0.5))

    def _ingest_fix(self, source: str, fix) -> None:
        if fix is None:
            return
        sample = _fix_to_dict(fix)
        if self._last_seen[source] == sample["timestamp"]:
            return

        ref_offset = None
        if self._reference:
            ref_offset = haversine_m(
                self._reference.latitude,
                self._reference.longitude,
                sample["lat"],
                sample["lon"],
            )

        sample["reference_offset_m"] = ref_offset
        sample["recorded_at"] = sample["timestamp"]
        sample["selected"] = False
        with self._lock:
            self._latest[source] = sample
            self._history[source].append(sample)
            self._last_seen[source] = sample["timestamp"]

        self.db.insert_sample(sample)
        self._prune_counter += 1
        if self._prune_counter >= 60:
            self.db.prune_samples(self._config.log_retention_days)
            self._prune_counter = 0

    def selected_fix(self, mode: str) -> dict[str, Any] | None:
        with self._lock:
            grpc_fix = self._latest["GRPC"]
            gdl90_fix = self._latest["GDL90"]

        order = {
            "dual": [gdl90_fix, grpc_fix],
            "gdl90": [gdl90_fix],
            "grpc": [grpc_fix],
        }.get(mode, [gdl90_fix, grpc_fix])

        for item in order:
            if item:
                return {**item, "selected": True}
        return None

    def register_watcher(self) -> threading.Event:
        event = threading.Event()
        with self._lock:
            self._watchers.append(event)
        return event

    def unregister_watcher(self, event: threading.Event) -> None:
        with self._lock:
            if event in self._watchers:
                self._watchers.remove(event)

    def _notify_watchers(self) -> None:
        with self._lock:
            watchers = list(self._watchers)
        for event in watchers:
            event.set()

    def network_status(self) -> list[dict[str, Any]]:
        default_iface = None
        try:
            route = subprocess.run(
                ["sh", "-c", "ip route show default 2>/dev/null | awk '/default/ {print $5; exit}'"],
                capture_output=True,
                text=True,
                check=False,
            )
            default_iface = route.stdout.strip() or None
        except Exception:
            default_iface = None

        interfaces = []
        stats = psutil.net_if_stats()
        io_counters = psutil.net_io_counters(pernic=True)
        for iface in interface_catalog():
            name = iface["name"]
            if not iface.get("ipv4") and not iface.get("is_wireless"):
                continue
            stat = stats.get(name)
            counters = io_counters.get(name)
            interfaces.append(
                {
                    **iface,
                    "default_route": name == default_iface,
                    "rx_mb": round((counters.bytes_recv if counters else 0) / 1_000_000, 1),
                    "tx_mb": round((counters.bytes_sent if counters else 0) / 1_000_000, 1),
                    "roles": {
                        "starlink": name == self._config.starlink_interface,
                        "web": name == self._config.web_interface,
                        "nmea": name == self._config.nmea_interface,
                    },
                }
            )
        return sorted(interfaces, key=lambda item: (not item["default_route"], item["name"]))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            grpc_fix = self._latest["GRPC"]
            gdl90_fix = self._latest["GDL90"]
            selected = self.selected_fix(self._config.nmea_mode)
            reference = self._reference
            history = {
                key: list(value)
                for key, value in self._history.items()
            }

        health = assess_health(self._config, selected, grpc_fix, gdl90_fix, reference)
        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "config": asdict(self._config),
            "reference": asdict(reference) if reference else None,
            "sources": {
                "grpc": grpc_fix,
                "gdl90": gdl90_fix,
                "selected": selected,
            },
            "history": history,
            "health": asdict(health),
            "network": self.network_status(),
            "wifi": self.wifi.snapshot() if self.wifi else {"available": False, "error": "Wi-Fi manager not configured"},
        }
