#!/usr/bin/env python3
"""
ELCOME Starlink NMEA Bridge
============================
Converts Starlink's GPS-independent "fusion" location data into standard
NMEA 0183 sentences for maritime navigation equipment.

This tool provides an alternative position source that is resistant to GPS
spoofing and jamming — a critical need for vessels operating in the Arabian
Gulf and Arabian Sea.

Architecture
------------
The bridge has two position source backends that can run simultaneously:

  1. GDL-90 listener  (preferred — includes velocity + track)
     Starlink broadcasts GDL-90 Ownship Reports via UDP when ForeFlight
     integration is enabled.  This tool emulates a ForeFlight client so
     that the Starlink router unicasts GDL-90 data to the Pi.
     Requires: Pi on the Starlink WiFi network (non-Guest SSID).
     Starlink portal: Location Request Mode = Local, ForeFlight = Enabled.

  2. gRPC poller  (fallback — position only, SOG/COG derived)
     Polls the dish directly at 192.168.100.1:9200 via Ethernet.
     SOG and COG are calculated from successive position fixes.
     Requires: Starlink app → Advanced → Debug → Starlink location ON.

NMEA output is served simultaneously on:
  • TCP server (default port 10110) — connect chart plotters, ECDIS, etc.
  • Serial port (optional)        — RS-422 via USB-to-serial adapter
  • UDP broadcast (optional)      — for LAN-connected equipment

NMEA sentences generated:
  $GNGGA  — GPS Fix Data
  $GNRMC  — Recommended Minimum Navigation
  $GNVTG  — Track Made Good and Ground Speed
  $GNZDA  — Time and Date
  $PSXSL  — Proprietary Starlink status (source, uncertainty, sat-GNSS)

The talker ID "GN" (multi-constellation GNSS) is used because Starlink's
fusion algorithm combines GPS with the Starlink constellation.

Requirements
------------
  pip install grpcio grpcio-tools protobuf

  Then run setup.sh from the location monitor package to compile the proto
  stubs, or compile manually:
    cd enterprise-api/device-api
    python3 -m grpc_tools.protoc -I . --python_out=. --pyi_out=. \
      --grpc_python_out=. device.proto

Usage
-----
  # GDL-90 mode (Pi on Starlink WiFi):
  python3 starlink_nmea_bridge.py --mode gdl90

  # gRPC mode (Pi on Ethernet to dish):
  python3 starlink_nmea_bridge.py --mode grpc

  # Both sources (Pi on WiFi + Ethernet, GDL-90 preferred):
  python3 starlink_nmea_bridge.py --mode dual

  # With serial output for helm chart plotter:
  python3 starlink_nmea_bridge.py --mode grpc --serial /dev/ttyUSB0

  # Custom TCP port + UDP broadcast:
  python3 starlink_nmea_bridge.py --mode grpc --tcp-port 10110 --udp-broadcast 10111

Copyright (c) 2026 ELCOME International LLC. All rights reserved.
"""

import argparse
import io
import json
import math
import os
import select
import signal
import socket
import struct
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone, timedelta
from typing import Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
TALKER_ID = "GN"  # Multi-constellation GNSS

# GDL-90 framing
GDL90_FLAG = 0x7E
GDL90_ESCAPE = 0x7D
GDL90_MSG_HEARTBEAT = 0
GDL90_MSG_OWNSHIP = 10
GDL90_MSG_GEO_ALT = 11
GDL90_MSG_TRAFFIC = 20

# ForeFlight discovery
FF_BROADCAST_PORT = 63093
FF_BROADCAST_INTERVAL = 5.0  # seconds
GDL90_LISTEN_PORT = 4000

# gRPC
DISH_GRPC_ADDR = "192.168.100.1:9200"
GPS_EPOCH_OFFSET = 315964800  # Unix timestamp of GPS epoch (1980-01-06)

# Conversion
KT_TO_KMH = 1.852
FT_TO_M = 0.3048
M_TO_FT = 3.28084


# ---------------------------------------------------------------------------
# GDL-90 CRC-CCITT (per §2.2.3 of the spec)
# ---------------------------------------------------------------------------
_crc_table = []

def _crc_init():
    for i in range(256):
        crc = i << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if (crc & 0x8000) else (crc << 1)
            crc &= 0xFFFF
        _crc_table.append(crc)

_crc_init()

def _crc_compute(data: bytes) -> int:
    crc = 0
    for b in data:
        crc = (_crc_table[crc >> 8] ^ (crc << 8) ^ b) & 0xFFFF
    return crc


# ---------------------------------------------------------------------------
# GDL-90 frame decoder
# ---------------------------------------------------------------------------
def gdl90_unstuff(raw: bytes) -> list[bytes]:
    """Extract GDL-90 messages from a raw UDP payload.

    A single UDP packet may contain multiple back-to-back messages, each
    delimited by 0x7E flag bytes.  Returns a list of de-stuffed, CRC-checked
    message payloads (Message ID + data, no flags or CRC).
    """
    messages = []
    buf = bytearray()
    in_msg = False

    for b in raw:
        if b == GDL90_FLAG:
            if in_msg and len(buf) > 2:
                # Remove byte-stuffing
                cleaned = bytearray()
                i = 0
                while i < len(buf):
                    if buf[i] == GDL90_ESCAPE and i + 1 < len(buf):
                        cleaned.append(buf[i + 1] ^ 0x20)
                        i += 2
                    else:
                        cleaned.append(buf[i])
                        i += 1
                # Verify CRC (last 2 bytes, LSB first)
                if len(cleaned) >= 3:
                    payload = bytes(cleaned[:-2])
                    crc_recv = cleaned[-2] | (cleaned[-1] << 8)
                    crc_calc = _crc_compute(payload)
                    if crc_recv == crc_calc:
                        messages.append(payload)
            buf.clear()
            in_msg = True
        elif in_msg:
            buf.append(b)

    return messages


def _decode_lat_lon_24(b0, b1, b2) -> float:
    """Decode a 24-bit signed semicircle value to degrees."""
    val = (b0 << 16) | (b1 << 8) | b2
    if val & 0x800000:
        val -= 0x1000000
    return val * (180.0 / (1 << 23))


def parse_ownship_report(payload: bytes) -> Optional[dict]:
    """Parse a GDL-90 Ownship Report (message ID 10).

    Returns a dict with: lat, lon, alt_pressure_ft, h_velocity_kt,
    v_velocity_fpm, track_deg, nic, nacp, airborne, misc_tt_type, or None.
    """
    if len(payload) < 28:
        return None
    if payload[0] != GDL90_MSG_OWNSHIP:
        return None

    d = payload[1:]  # 27 bytes of report data
    # Layout (0-indexed into d):
    #   d[0]     = st (status 4b + addr type 4b)
    #   d[1:4]   = participant address (24 bits)
    #   d[4:7]   = latitude  (24 bits)
    #   d[7:10]  = longitude (24 bits)
    #   d[10:12] = altitude (12b) + misc (4b)
    #   d[12]    = NIC (4b) + NACp (4b)
    #   d[13:15] = h_velocity (12b) + vv_high (4b)
    #   d[15]    = vv_low (8b)     [combined with d[14] low nibble]
    #   d[16]    = track/heading (8b)

    lat = _decode_lat_lon_24(d[4], d[5], d[6])
    lon = _decode_lat_lon_24(d[7], d[8], d[9])

    alt_raw = ((d[10] << 4) | (d[11] >> 4)) & 0xFFF
    alt_ft = (alt_raw * 25) - 1000 if alt_raw != 0xFFF else None

    misc = d[11] & 0x0F
    airborne = bool(misc & 0x08)
    tt_type = misc & 0x03  # 0=invalid, 1=true track, 2=mag heading, 3=true heading

    nic = (d[12] >> 4) & 0x0F
    nacp = d[12] & 0x0F

    h_vel_raw = ((d[13] << 4) | (d[14] >> 4)) & 0xFFF
    h_velocity_kt = h_vel_raw if h_vel_raw < 0xFFF else None

    vv_raw = ((d[14] & 0x0F) << 8) | d[15]
    if vv_raw == 0x800:
        v_velocity_fpm = None
    else:
        if vv_raw & 0x800:
            vv_raw -= 0x1000
        v_velocity_fpm = vv_raw * 64

    track_raw = d[16]
    track_deg = track_raw * (360.0 / 256.0) if tt_type != 0 else None

    # Check for invalid position (all zeros)
    if lat == 0 and lon == 0 and nic == 0:
        return None

    return {
        "lat": lat,
        "lon": lon,
        "alt_pressure_ft": alt_ft,
        "h_velocity_kt": h_velocity_kt,
        "v_velocity_fpm": v_velocity_fpm,
        "track_deg": track_deg,
        "track_type": tt_type,
        "nic": nic,
        "nacp": nacp,
        "airborne": airborne,
    }


def parse_geo_altitude(payload: bytes) -> Optional[dict]:
    """Parse a GDL-90 Ownship Geometric Altitude (message ID 11)."""
    if len(payload) < 5:
        return None
    if payload[0] != GDL90_MSG_GEO_ALT:
        return None

    alt_raw = struct.unpack(">h", payload[1:3])[0]
    geo_alt_ft = alt_raw * 5

    metrics = (payload[3] << 8) | payload[4]
    vert_warning = bool(metrics & 0x8000)
    vfom_raw = metrics & 0x7FFF
    vfom_m = None if vfom_raw == 0x7FFF else (32766.0 if vfom_raw >= 0x7FFE else float(vfom_raw))

    return {
        "geo_alt_ft": geo_alt_ft,
        "geo_alt_m": geo_alt_ft * FT_TO_M,
        "vert_warning": vert_warning,
        "vfom_m": vfom_m,
    }


# ---------------------------------------------------------------------------
# NACp to approximate HDOP mapping (from GDL-90 spec Table 10)
# ---------------------------------------------------------------------------
_NACP_TO_HDOP = {
    0: 99.0, 1: 18.5, 2: 7.4, 3: 3.7, 4: 1.8, 5: 0.9,
    6: 0.55, 7: 0.18, 8: 0.09, 9: 0.05, 10: 0.02, 11: 0.005,
}


def nacp_to_hdop(nacp: int) -> float:
    return _NACP_TO_HDOP.get(nacp, 99.0)


# ---------------------------------------------------------------------------
# NMEA 0183 sentence generation
# ---------------------------------------------------------------------------
def _nmea_checksum(sentence: str) -> str:
    """Compute XOR checksum for the content between $ and *."""
    cs = 0
    for c in sentence:
        cs ^= ord(c)
    return f"{cs:02X}"


def _nmea_sentence(body: str) -> str:
    """Wrap body in $ ... *CS \\r\\n."""
    cs = _nmea_checksum(body)
    return f"${body}*{cs}\r\n"


def _dd_to_nmea_lat(dd: float) -> str:
    """Convert decimal degrees to NMEA ddmm.mmmmm,N/S."""
    hemi = "N" if dd >= 0 else "S"
    dd = abs(dd)
    deg = int(dd)
    minutes = (dd - deg) * 60.0
    return f"{deg:02d}{minutes:08.5f},{hemi}"


def _dd_to_nmea_lon(dd: float) -> str:
    """Convert decimal degrees to NMEA dddmm.mmmmm,E/W."""
    hemi = "E" if dd >= 0 else "W"
    dd = abs(dd)
    deg = int(dd)
    minutes = (dd - deg) * 60.0
    return f"{deg:03d}{minutes:08.5f},{hemi}"


class NMEAGenerator:
    """Generate NMEA 0183 sentences from position/velocity data."""

    def __init__(self, talker: str = TALKER_ID):
        self.talker = talker

    def gga(self, utc: datetime, lat: float, lon: float,
            fix_quality: int = 1, num_sv: int = 12,
            hdop: float = 1.0, alt_msl: float = 0.0,
            geoid_sep: float = 0.0) -> str:
        """$xxGGA — GPS Fix Data."""
        ts = utc.strftime("%H%M%S.%f")[:10]  # hhmmss.ss
        body = (
            f"{self.talker}GGA,{ts},"
            f"{_dd_to_nmea_lat(lat)},"
            f"{_dd_to_nmea_lon(lon)},"
            f"{fix_quality},{num_sv:02d},{hdop:.1f},"
            f"{alt_msl:.1f},M,"
            f"{geoid_sep:.1f},M,,"
        )
        return _nmea_sentence(body)

    def rmc(self, utc: datetime, lat: float, lon: float,
            sog_kt: Optional[float] = None,
            cog_deg: Optional[float] = None,
            mag_var: float = 0.0) -> str:
        """$xxRMC — Recommended Minimum Navigation."""
        ts = utc.strftime("%H%M%S.%f")[:10]
        ds = utc.strftime("%d%m%y")
        sog_str = f"{sog_kt:.1f}" if sog_kt is not None else ""
        cog_str = f"{cog_deg:.1f}" if cog_deg is not None else ""
        mv_hemi = "E" if mag_var >= 0 else "W"
        mv_str = f"{abs(mag_var):.1f},{mv_hemi}" if mag_var != 0 else ","
        body = (
            f"{self.talker}RMC,{ts},A,"
            f"{_dd_to_nmea_lat(lat)},"
            f"{_dd_to_nmea_lon(lon)},"
            f"{sog_str},{cog_str},{ds},{mv_str},A"
        )
        return _nmea_sentence(body)

    def vtg(self, cog_true: Optional[float] = None,
            cog_mag: Optional[float] = None,
            sog_kt: Optional[float] = None) -> str:
        """$xxVTG — Track Made Good and Ground Speed."""
        ct = f"{cog_true:.1f}" if cog_true is not None else ""
        cm = f"{cog_mag:.1f}" if cog_mag is not None else ""
        sk = f"{sog_kt:.1f}" if sog_kt is not None else ""
        skm = f"{sog_kt * KT_TO_KMH:.1f}" if sog_kt is not None else ""
        body = f"{self.talker}VTG,{ct},T,{cm},M,{sk},N,{skm},K,A"
        return _nmea_sentence(body)

    def zda(self, utc: datetime) -> str:
        """$xxZDA — Time and Date."""
        ts = utc.strftime("%H%M%S.%f")[:10]
        body = (
            f"{self.talker}ZDA,{ts},"
            f"{utc.day:02d},{utc.month:02d},{utc.year},00,00"
        )
        return _nmea_sentence(body)

    def psxsl(self, source: str, uncertainty_m: Optional[float] = None,
              nic: int = 0, nacp: int = 0) -> str:
        """$PSXSL — Proprietary Starlink status sentence.

        Fields: source (GDL90|GRPC), uncertainty_m, NIC, NACp
        """
        unc = f"{uncertainty_m:.1f}" if uncertainty_m is not None else ""
        body = f"PSXSL,{source},{unc},{nic},{nacp}"
        return _nmea_sentence(body)


# ---------------------------------------------------------------------------
# Position data container
# ---------------------------------------------------------------------------
class PositionFix:
    """A single position fix from any source."""
    __slots__ = (
        "timestamp", "lat", "lon", "alt_msl_m", "sog_kt", "cog_deg",
        "hdop", "nic", "nacp", "source", "uncertainty_m", "num_sv",
    )

    def __init__(self):
        self.timestamp: datetime = datetime.now(timezone.utc)
        self.lat: float = 0.0
        self.lon: float = 0.0
        self.alt_msl_m: float = 0.0
        self.sog_kt: Optional[float] = None
        self.cog_deg: Optional[float] = None
        self.hdop: float = 99.0
        self.nic: int = 0
        self.nacp: int = 0
        self.source: str = "NONE"
        self.uncertainty_m: Optional[float] = None
        self.num_sv: int = 12


# ---------------------------------------------------------------------------
# SOG/COG calculator from successive fixes (for gRPC mode)
# ---------------------------------------------------------------------------
class VelocityEstimator:
    """Derive SOG and COG from successive lat/lon fixes."""

    def __init__(self, smoothing: int = 3):
        self._history: deque = deque(maxlen=smoothing + 1)

    def update(self, t: float, lat: float, lon: float):
        self._history.append((t, lat, lon))

    def get(self) -> tuple[Optional[float], Optional[float]]:
        """Return (sog_kt, cog_deg) or (None, None)."""
        if len(self._history) < 2:
            return None, None

        t0, lat0, lon0 = self._history[-2]
        t1, lat1, lon1 = self._history[-1]
        dt = t1 - t0
        if dt <= 0:
            return None, None

        # Haversine distance
        R = 6_371_000.0
        rlat0, rlat1 = math.radians(lat0), math.radians(lat1)
        dlat = math.radians(lat1 - lat0)
        dlon = math.radians(lon1 - lon0)
        a = (math.sin(dlat / 2) ** 2 +
             math.cos(rlat0) * math.cos(rlat1) * math.sin(dlon / 2) ** 2)
        dist_m = R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

        sog_ms = dist_m / dt
        sog_kt = sog_ms * 1.94384  # m/s to knots

        # Initial bearing
        x = math.sin(dlon) * math.cos(rlat1)
        y = (math.cos(rlat0) * math.sin(rlat1) -
             math.sin(rlat0) * math.cos(rlat1) * math.cos(dlon))
        cog = math.degrees(math.atan2(x, y)) % 360.0

        # Suppress COG jitter when nearly stationary
        if sog_kt < 0.5:
            return sog_kt, None

        return sog_kt, cog


# ---------------------------------------------------------------------------
# NMEA TCP/UDP/Serial output server
# ---------------------------------------------------------------------------
class NMEAOutputServer:
    """Serve NMEA sentences to connected TCP clients, UDP, and serial."""

    def __init__(self, tcp_port: Optional[int] = 10110,
                 udp_port: Optional[int] = None,
                 serial_port: Optional[str] = None,
                 serial_baud: int = 4800,
                 bind_host: str = "0.0.0.0",
                 udp_broadcast_host: str = "255.255.255.255"):
        self.tcp_port = tcp_port
        self.udp_port = udp_port
        self.serial_port = serial_port
        self.serial_baud = serial_baud
        self.bind_host = bind_host
        self.udp_broadcast_host = udp_broadcast_host

        self._tcp_server: Optional[socket.socket] = None
        self._tcp_clients: list[socket.socket] = []
        self._tcp_lock = threading.Lock()
        self._udp_sock: Optional[socket.socket] = None
        self._serial_fd = None

        self._running = False

    def start(self):
        self._running = True

        # TCP server
        if self.tcp_port:
            self._tcp_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._tcp_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._tcp_server.bind((self.bind_host, self.tcp_port))
            self._tcp_server.listen(5)
            self._tcp_server.setblocking(False)
            print(f"  NMEA TCP server listening on {self.bind_host}:{self.tcp_port}")

            # TCP accept thread
            self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
            self._accept_thread.start()

        # UDP
        if self.udp_port:
            self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            print(f"  NMEA UDP broadcast on port {self.udp_port}")

        # Serial
        if self.serial_port:
            try:
                import serial as pyserial
                self._serial_fd = pyserial.Serial(
                    self.serial_port, self.serial_baud,
                    bytesize=pyserial.EIGHTBITS,
                    parity=pyserial.PARITY_NONE,
                    stopbits=pyserial.STOPBITS_ONE,
                    timeout=1,
                )
                print(f"  NMEA serial output on {self.serial_port} @ {self.serial_baud} baud")
            except ImportError:
                print(f"  WARNING: pyserial not installed. Serial output disabled.")
                print(f"           Install with: pip install pyserial")
            except Exception as e:
                print(f"  WARNING: Cannot open {self.serial_port}: {e}")

    def _accept_loop(self):
        while self._running:
            try:
                if self._tcp_server is None:
                    return
                r, _, _ = select.select([self._tcp_server], [], [], 1.0)
                if r:
                    client, addr = self._tcp_server.accept()
                    client.setblocking(False)
                    with self._tcp_lock:
                        self._tcp_clients.append(client)
                    print(f"  NMEA client connected: {addr[0]}:{addr[1]}")
            except Exception:
                pass

    def send(self, sentences: str):
        """Send NMEA sentence string to all outputs."""
        data = sentences.encode("ascii", errors="replace")

        # TCP clients
        with self._tcp_lock:
            dead = []
            for client in self._tcp_clients:
                try:
                    client.sendall(data)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    dead.append(client)
            for d in dead:
                self._tcp_clients.remove(d)
                try:
                    d.close()
                except Exception:
                    pass

        # UDP broadcast
        if self._udp_sock and self.udp_port:
            try:
                self._udp_sock.sendto(data, (self.udp_broadcast_host, self.udp_port))
            except Exception:
                pass

        # Serial
        if self._serial_fd:
            try:
                self._serial_fd.write(data)
            except Exception:
                pass

    def stop(self):
        self._running = False
        with self._tcp_lock:
            for c in self._tcp_clients:
                try:
                    c.close()
                except Exception:
                    pass
            self._tcp_clients.clear()
        if self._tcp_server:
            self._tcp_server.close()
        if self._udp_sock:
            self._udp_sock.close()
        if self._serial_fd:
            self._serial_fd.close()

    @property
    def client_count(self) -> int:
        with self._tcp_lock:
            return len(self._tcp_clients)


# ---------------------------------------------------------------------------
# GDL-90 listener (ForeFlight emulation)
# ---------------------------------------------------------------------------
class GDL90Listener:
    """Emulate a ForeFlight client and listen for GDL-90 from Starlink."""

    def __init__(self, listen_port: int = GDL90_LISTEN_PORT,
                 broadcast_port: int = FF_BROADCAST_PORT,
                 bind_host: str = "0.0.0.0",
                 broadcast_host: str = "255.255.255.255"):
        self.listen_port = listen_port
        self.broadcast_port = broadcast_port
        self.bind_host = bind_host
        self.broadcast_host = broadcast_host

        self._running = False
        self._sock: Optional[socket.socket] = None
        self._bcast_sock: Optional[socket.socket] = None

        self.last_ownship: Optional[dict] = None
        self.last_geo_alt: Optional[dict] = None
        self.last_update: float = 0
        self._lock = threading.Lock()

    def start(self):
        self._running = True

        # GDL-90 listener
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except (AttributeError, OSError):
            pass
        self._sock.bind((self.bind_host, self.listen_port))
        self._sock.settimeout(1.0)

        # ForeFlight discovery broadcast socket
        self._bcast_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._bcast_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

        # Start threads
        self._listen_thread = threading.Thread(target=self._listen_loop, daemon=True)
        self._listen_thread.start()

        self._bcast_thread = threading.Thread(target=self._broadcast_loop, daemon=True)
        self._bcast_thread.start()

        print(f"  GDL-90 listener on {self.bind_host}:{self.listen_port}")
        print(f"  ForeFlight discovery broadcast to {self.broadcast_host}:{self.broadcast_port}")

    def _broadcast_loop(self):
        """Periodically broadcast ForeFlight discovery JSON so Starlink
        detects us and starts sending GDL-90 data."""
        msg = json.dumps({
            "App": "ForeFlight",
            "GDL90": {"port": self.listen_port},
        }).encode("utf-8")

        while self._running:
            try:
                self._bcast_sock.sendto(msg, (self.broadcast_host, self.broadcast_port))
            except Exception:
                pass
            time.sleep(FF_BROADCAST_INTERVAL)

    def _listen_loop(self):
        """Receive and parse GDL-90 messages."""
        while self._running:
            try:
                data, addr = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except Exception:
                continue

            for msg in gdl90_unstuff(data):
                if not msg:
                    continue
                msg_id = msg[0]

                if msg_id == GDL90_MSG_OWNSHIP:
                    parsed = parse_ownship_report(msg)
                    if parsed:
                        with self._lock:
                            self.last_ownship = parsed
                            self.last_update = time.monotonic()

                elif msg_id == GDL90_MSG_GEO_ALT:
                    parsed = parse_geo_altitude(msg)
                    if parsed:
                        with self._lock:
                            self.last_geo_alt = parsed

    def get_fix(self) -> Optional[PositionFix]:
        """Return the latest position fix, or None if stale (>10s)."""
        with self._lock:
            if self.last_ownship is None:
                return None
            if time.monotonic() - self.last_update > 10.0:
                return None

            o = self.last_ownship
            g = self.last_geo_alt

            fix = PositionFix()
            fix.timestamp = datetime.now(timezone.utc)
            fix.lat = o["lat"]
            fix.lon = o["lon"]
            fix.sog_kt = o.get("h_velocity_kt")
            fix.cog_deg = o.get("track_deg")
            fix.nic = o.get("nic", 0)
            fix.nacp = o.get("nacp", 0)
            fix.hdop = nacp_to_hdop(fix.nacp)
            fix.source = "GDL90"

            # Use geometric altitude (MSL) if available, else pressure altitude
            if g and g.get("geo_alt_m") is not None:
                fix.alt_msl_m = g["geo_alt_m"]
                if g.get("vfom_m") is not None:
                    fix.uncertainty_m = g["vfom_m"]
            elif o.get("alt_pressure_ft") is not None:
                fix.alt_msl_m = o["alt_pressure_ft"] * FT_TO_M

            return fix

    def stop(self):
        self._running = False
        if self._sock:
            self._sock.close()
        if self._bcast_sock:
            self._bcast_sock.close()


# ---------------------------------------------------------------------------
# gRPC poller
# ---------------------------------------------------------------------------
class GRPCPoller:
    """Poll the Starlink dish gRPC API for location data."""

    def __init__(self, dish_addr: str = DISH_GRPC_ADDR, interval: float = 1.0):
        self.dish_addr = dish_addr
        self.interval = interval

        self._running = False
        self._lock = threading.Lock()
        self._last_fix: Optional[PositionFix] = None
        self._last_update: float = 0
        self._vel = VelocityEstimator(smoothing=3)

    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()
        print(f"  gRPC poller targeting {self.dish_addr} every {self.interval}s")

    def _poll_loop(self):
        try:
            import grpc
            import device_pb2
            import device_pb2_grpc
        except ImportError:
            print("  ERROR: gRPC stubs not found. Run setup.sh first.")
            return

        channel = grpc.insecure_channel(self.dish_addr)
        stub = device_pb2_grpc.DeviceStub(channel)

        while self._running:
            try:
                request = device_pb2.Request(
                    get_diagnostics=device_pb2.GetDiagnosticsRequest()
                )
                response = stub.Handle(request)
                loc = response.dish_get_diagnostics.location

                if not loc.enabled:
                    time.sleep(self.interval)
                    continue

                now = time.monotonic()
                self._vel.update(now, loc.latitude, loc.longitude)
                sog, cog = self._vel.get()

                fix = PositionFix()
                fix.timestamp = datetime.now(timezone.utc)
                fix.lat = loc.latitude
                fix.lon = loc.longitude
                fix.alt_msl_m = loc.altitude_meters
                fix.sog_kt = sog
                fix.cog_deg = cog
                fix.source = "GRPC"

                if loc.uncertainty_meters_valid:
                    fix.uncertainty_m = loc.uncertainty_meters
                    # Rough HDOP approximation from uncertainty
                    fix.hdop = max(0.5, loc.uncertainty_meters / 5.0)
                else:
                    fix.hdop = 2.0

                with self._lock:
                    self._last_fix = fix
                    self._last_update = time.monotonic()

            except Exception as e:
                # Avoid spamming on connection errors
                pass

            time.sleep(self.interval)

        channel.close()

    def get_fix(self) -> Optional[PositionFix]:
        with self._lock:
            if self._last_fix is None:
                return None
            if time.monotonic() - self._last_update > 15.0:
                return None
            return self._last_fix

    def stop(self):
        self._running = False


# ---------------------------------------------------------------------------
# Main bridge loop
# ---------------------------------------------------------------------------
def run_bridge(args):
    print("=" * 72)
    print("  ELCOME Starlink NMEA Bridge")
    print("  GPS-independent positioning for maritime navigation")
    print("=" * 72)
    print(f"  Mode              : {args.mode}")
    print(f"  NMEA TCP port     : {args.tcp_port}")
    if args.udp_broadcast:
        print(f"  NMEA UDP port     : {args.udp_broadcast}")
    if args.serial:
        print(f"  NMEA serial       : {args.serial} @ {args.serial_baud}")
    print(f"  Output rate       : {args.rate} Hz")
    print("=" * 72)

    nmea = NMEAGenerator(TALKER_ID)
    server = NMEAOutputServer(
        tcp_port=args.tcp_port,
        udp_port=args.udp_broadcast,
        serial_port=args.serial,
        serial_baud=args.serial_baud,
    )
    server.start()

    gdl90 = None
    grpc = None

    if args.mode in ("gdl90", "dual"):
        gdl90 = GDL90Listener()
        gdl90.start()

    if args.mode in ("grpc", "dual"):
        grpc = GRPCPoller(
            dish_addr=args.dish_addr,
            interval=max(0.5, 1.0 / args.rate),
        )
        grpc.start()

    running = True

    def _signal_handler(sig, frame):
        nonlocal running
        print("\n  Shutting down...")
        running = False

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    interval = 1.0 / args.rate
    fix_count = 0
    last_source = "NONE"
    last_status_time = 0

    print()
    print("  Waiting for position data...")
    print()

    while running:
        fix = None

        # In dual mode, prefer GDL-90 (has native velocity)
        if gdl90:
            fix = gdl90.get_fix()
        if fix is None and grpc:
            fix = grpc.get_fix()

        if fix is not None:
            fix_count += 1

            # Build NMEA sentences
            sentences = ""
            sentences += nmea.gga(
                utc=fix.timestamp,
                lat=fix.lat, lon=fix.lon,
                fix_quality=2,  # 2 = Differential GPS (Starlink-augmented)
                num_sv=fix.num_sv,
                hdop=fix.hdop,
                alt_msl=fix.alt_msl_m,
            )
            sentences += nmea.rmc(
                utc=fix.timestamp,
                lat=fix.lat, lon=fix.lon,
                sog_kt=fix.sog_kt,
                cog_deg=fix.cog_deg,
            )
            sentences += nmea.vtg(
                cog_true=fix.cog_deg,
                sog_kt=fix.sog_kt,
            )

            # ZDA once per second (not every cycle at high rates)
            if fix_count % max(1, int(args.rate)) == 0:
                sentences += nmea.zda(utc=fix.timestamp)

            # Proprietary Starlink status
            sentences += nmea.psxsl(
                source=fix.source,
                uncertainty_m=fix.uncertainty_m,
                nic=fix.nic,
                nacp=fix.nacp,
            )

            server.send(sentences)

            # Console status every 5 seconds
            now = time.monotonic()
            if now - last_status_time >= 5.0 or fix.source != last_source:
                clients = server.client_count
                sog_str = f"{fix.sog_kt:.1f}kt" if fix.sog_kt is not None else "n/a"
                cog_str = f"{fix.cog_deg:.0f}°" if fix.cog_deg is not None else "n/a"
                unc_str = f"{fix.uncertainty_m:.1f}m" if fix.uncertainty_m is not None else "n/a"
                print(
                    f"  [{fix.timestamp:%H:%M:%S}] {fix.source:5s}  "
                    f"lat={fix.lat:+.7f}  lon={fix.lon:+.7f}  "
                    f"SOG={sog_str}  COG={cog_str}  "
                    f"unc={unc_str}  clients={clients}"
                )
                last_source = fix.source
                last_status_time = now

        # Sleep for the output interval
        _interruptible_sleep(interval, lambda: running)

    # Shutdown
    print()
    print(f"  Total fixes output: {fix_count}")
    if gdl90:
        gdl90.stop()
    if grpc:
        grpc.stop()
    server.stop()
    print("  Bridge stopped.")


def _interruptible_sleep(seconds: float, is_running):
    end = time.monotonic() + seconds
    while time.monotonic() < end and is_running():
        time.sleep(min(0.1, end - time.monotonic()))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(
        description="ELCOME Starlink NMEA Bridge — GPS-independent positioning for maritime navigation.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Modes:
  gdl90  — Listen for GDL-90 broadcasts from Starlink router (WiFi required)
  grpc   — Poll dish gRPC API at 192.168.100.1:9200 (Ethernet)
  dual   — Both sources, GDL-90 preferred when available

Examples:
  # Basic gRPC mode, NMEA on TCP port 10110:
  python3 starlink_nmea_bridge.py --mode grpc

  # GDL-90 mode with serial output for chart plotter:
  python3 starlink_nmea_bridge.py --mode gdl90 --serial /dev/ttyUSB0

  # Dual mode with UDP broadcast for all bridge equipment:
  python3 starlink_nmea_bridge.py --mode dual --udp-broadcast 10111

  # High-rate output for ECDIS:
  python3 starlink_nmea_bridge.py --mode gdl90 --rate 5

Environment variables:
  STARLINK_DISH_ADDR       gRPC address (default: 192.168.100.1:9200)
  STARLINK_NMEA_TCP_PORT   TCP port (default: 10110)
  STARLINK_NMEA_SERIAL     Serial port path
  STARLINK_NMEA_RATE       Output rate in Hz (default: 1)
""",
    )
    p.add_argument("--mode", choices=["gdl90", "grpc", "dual"], default="grpc",
                   help="Position source mode (default: grpc)")
    p.add_argument("--tcp-port", type=int,
                   default=int(os.environ.get("STARLINK_NMEA_TCP_PORT", 10110)),
                   help="NMEA TCP server port (default: 10110)")
    p.add_argument("--udp-broadcast", type=int, default=None,
                   help="NMEA UDP broadcast port (optional)")
    p.add_argument("--serial", type=str,
                   default=os.environ.get("STARLINK_NMEA_SERIAL"),
                   help="Serial port for NMEA output (e.g. /dev/ttyUSB0)")
    p.add_argument("--serial-baud", type=int, default=4800,
                   help="Serial baud rate (default: 4800, standard NMEA)")
    p.add_argument("--rate", type=float,
                   default=float(os.environ.get("STARLINK_NMEA_RATE", 1)),
                   help="Output rate in Hz (default: 1)")
    p.add_argument("--dish-addr", type=str,
                   default=os.environ.get("STARLINK_DISH_ADDR", DISH_GRPC_ADDR),
                   help=f"Dish gRPC address (default: {DISH_GRPC_ADDR})")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run_bridge(args)
