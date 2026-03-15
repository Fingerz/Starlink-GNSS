from __future__ import annotations

import json
import os
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable


RunCommand = Callable[[list[str]], subprocess.CompletedProcess]


def _default_runner(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=True, capture_output=True, text=True)


@dataclass(slots=True)
class WiFiManager:
    interface: str = "wlan0"
    helper_path: str | None = None
    runner: RunCommand = _default_runner
    _lock: threading.RLock = field(init=False, repr=False)
    _last_scan: list[dict[str, Any]] = field(init=False, repr=False, default_factory=list)
    _last_scan_at: str | None = field(init=False, repr=False, default=None)

    def __post_init__(self) -> None:
        if self.helper_path is None:
            self.helper_path = os.environ.get("STARLINK_WIFI_HELPER", "/usr/local/sbin/starlink-wifi-admin")
        self._lock = threading.RLock()

    def helper_available(self) -> bool:
        return bool(self.helper_path and os.path.exists(self.helper_path))

    def _execute(self, *args: str, interface: str | None = None) -> dict[str, Any]:
        if not self.helper_available():
            raise FileNotFoundError(f"Wi-Fi helper not installed at {self.helper_path}")
        cmd = ["sudo", "-n", self.helper_path, "--interface", interface or self.interface, *args]
        result = self.runner(cmd)
        payload = json.loads(result.stdout or "{}")
        if payload.get("ok") is False:
            raise RuntimeError(payload.get("error", "Wi-Fi helper returned an error"))
        return payload

    def snapshot(self) -> dict[str, Any]:
        try:
            status = self._execute("status")
            with self._lock:
                status["scan_results"] = list(self._last_scan)
                status["last_scan_at"] = self._last_scan_at
            return status
        except FileNotFoundError as exc:
            return {
                "ok": False,
                "available": False,
                "error": str(exc),
                "interface": self.interface,
                "scan_results": [],
                "last_scan_at": None,
            }
        except Exception as exc:
            return {
                "ok": False,
                "available": True,
                "error": str(exc),
                "interface": self.interface,
                "scan_results": [],
                "last_scan_at": None,
            }

    def scan(self) -> dict[str, Any]:
        payload = self._execute("scan")
        with self._lock:
            self._last_scan = payload.get("networks", [])
            self._last_scan_at = datetime.now(timezone.utc).isoformat()
        payload["last_scan_at"] = self._last_scan_at
        return payload

    def set_radio(self, enabled: bool) -> dict[str, Any]:
        return self._execute("radio", "on" if enabled else "off")

    def connect(self, ssid: str, password: str | None = None, hidden: bool = False, autoconnect: bool = True) -> dict[str, Any]:
        args = ["connect", "--ssid", ssid]
        if password:
            args.extend(["--password", password])
        if hidden:
            args.append("--hidden")
        if autoconnect:
            args.append("--autoconnect")
        return self._execute(*args)

    def disconnect(self) -> dict[str, Any]:
        return self._execute("disconnect")

    def forget(self, uuid: str) -> dict[str, Any]:
        return self._execute("forget", "--uuid", uuid)

    def apply_host_route(self, interface: str, destination: str) -> dict[str, Any]:
        return self._execute("route", "--destination", destination, "--action", "apply", interface=interface)

    def clear_host_route(self, destination: str) -> dict[str, Any]:
        return self._execute("route", "--destination", destination, "--action", "clear")
