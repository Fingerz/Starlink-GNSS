#!/usr/bin/env python3
"""
Starlink Location Monitor
=========================
Polls the Starlink dish gRPC API for GPS location data at a configurable
interval, calculates the horizontal and 3D positional error against a known
reference position, and logs every sample to a daily CSV file.

Requirements:
    pip install grpcio grpcio-tools protobuf

Setup (one-time):
    1. Clone the enterprise-api repo:
         git clone https://github.com/SpaceExplorationTechnologies/enterprise-api.git
    2. Compile the proto:
         cd enterprise-api/device-api
         python3 -m grpc_tools.protoc -I . --python_out=. --pyi_out=. --grpc_python_out=. device.proto
    3. Either run this script from enterprise-api/device-api/ or copy the
       generated device_pb2.py, device_pb2_grpc.py, and device_pb2.pyi here.

    Alternatively, run the included setup.sh which does all of the above.

Usage:
    python3 starlink_location_monitor.py --lat 25.123456 --lon 55.234567 --alt 12.0

    All parameters can also be set via environment variables (see --help).
"""

import argparse
import csv
import math
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# GPS epoch offset: seconds between GPS epoch (1980-01-06) and Unix epoch
# ---------------------------------------------------------------------------
GPS_EPOCH_OFFSET = 315964800  # Unix timestamp of 1980-01-06T00:00:00Z

# ---------------------------------------------------------------------------
# WGS-84 constants for Vincenty / Haversine
# ---------------------------------------------------------------------------
WGS84_A = 6_378_137.0           # semi-major axis (m)
WGS84_F = 1 / 298.257223563     # flattening
WGS84_B = WGS84_A * (1 - WGS84_F)  # semi-minor axis (m)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return the great-circle distance in metres between two WGS-84 points."""
    R = 6_371_000.0  # mean Earth radius (m)
    rlat1, rlat2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2)
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def error_3d_m(lat1: float, lon1: float, alt1: float,
               lat2: float, lon2: float, alt2: float) -> float:
    """Euclidean 3-D error: sqrt(horizontal_error² + vertical_error²)."""
    h = haversine_m(lat1, lon1, lat2, lon2)
    v = alt2 - alt1
    return math.sqrt(h * h + v * v)


def gps_time_to_utc(gps_s: float) -> datetime:
    """Convert GPS-epoch seconds to a UTC datetime (ignoring leap-seconds)."""
    return datetime.fromtimestamp(gps_s + GPS_EPOCH_OFFSET, tz=timezone.utc)


# ---------------------------------------------------------------------------
# Running statistics (Welford's online algorithm)
# ---------------------------------------------------------------------------
class RunningStats:
    """Incrementally compute count, mean, variance, min, and max."""

    def __init__(self):
        self.n = 0
        self._mean = 0.0
        self._m2 = 0.0
        self.min_val = float("inf")
        self.max_val = float("-inf")

    def update(self, x: float):
        self.n += 1
        delta = x - self._mean
        self._mean += delta / self.n
        delta2 = x - self._mean
        self._m2 += delta * delta2
        if x < self.min_val:
            self.min_val = x
        if x > self.max_val:
            self.max_val = x

    @property
    def mean(self) -> float:
        return self._mean if self.n else 0.0

    @property
    def variance(self) -> float:
        return self._m2 / self.n if self.n > 0 else 0.0

    @property
    def std(self) -> float:
        return math.sqrt(self.variance)

    def summary(self) -> str:
        if self.n == 0:
            return "no samples"
        return (
            f"n={self.n}  mean={self.mean:.3f}m  "
            f"var={self.variance:.3f}m²  std={self.std:.3f}m  "
            f"min={self.min_val:.3f}m  max={self.max_val:.3f}m"
        )


# ---------------------------------------------------------------------------
# CSV logger (one file per UTC day)
# ---------------------------------------------------------------------------
CSV_HEADER = [
    "utc_timestamp",
    "gps_time_s",
    "latitude",
    "longitude",
    "altitude_m",
    "reported_uncertainty_m",
    "uncertainty_valid",
    "horizontal_error_m",
    "vertical_error_m",
    "error_3d_m",
    "ref_latitude",
    "ref_longitude",
    "ref_altitude_m",
]


class DailyCSVLogger:
    """Manages one CSV file per UTC day in a given directory."""

    def __init__(self, output_dir: Path):
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._current_date: str | None = None
        self._file = None
        self._writer = None

    def _rotate_if_needed(self, utc_now: datetime):
        today = utc_now.strftime("%Y-%m-%d")
        if today == self._current_date:
            return
        self.close()
        self._current_date = today
        filepath = self.output_dir / f"starlink_location_{today}.csv"
        file_exists = filepath.exists()
        self._file = open(filepath, "a", newline="")
        self._writer = csv.writer(self._file)
        if not file_exists:
            self._writer.writerow(CSV_HEADER)
            self._file.flush()

    def write(self, row: list):
        utc_now = datetime.now(timezone.utc)
        self._rotate_if_needed(utc_now)
        self._writer.writerow(row)
        self._file.flush()

    def close(self):
        if self._file:
            self._file.close()
            self._file = None
            self._writer = None


# ---------------------------------------------------------------------------
# gRPC client
# ---------------------------------------------------------------------------
def fetch_location(stub):
    """
    Call GetDiagnostics on the dish and return the Location sub-message,
    or None if the dish didn't provide location data.
    """
    import device_pb2  # imported here so module-load doesn't fail before setup

    request = device_pb2.Request(
        get_diagnostics=device_pb2.GetDiagnosticsRequest()
    )
    response = stub.Handle(request)

    diag = response.dish_get_diagnostics
    loc = diag.location
    if not loc.enabled:
        return None
    return loc


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def run(args):
    import grpc
    import device_pb2_grpc

    ref_lat = args.lat
    ref_lon = args.lon
    ref_alt = args.alt
    interval = args.interval
    dish_addr = args.dish_addr

    logger = DailyCSVLogger(Path(args.output_dir))
    stats_h = RunningStats()   # horizontal error
    stats_v = RunningStats()   # vertical error
    stats_3d = RunningStats()  # 3-D error

    print("=" * 72)
    print("Starlink Location Monitor")
    print("=" * 72)
    print(f"  Dish gRPC address : {dish_addr}")
    print(f"  Poll interval     : {interval}s")
    print(f"  Reference position: {ref_lat:.8f}°, {ref_lon:.8f}°, {ref_alt:.2f}m")
    print(f"  CSV output dir    : {os.path.abspath(args.output_dir)}")
    print("=" * 72)
    print()

    channel = grpc.insecure_channel(dish_addr)
    stub = device_pb2_grpc.DeviceStub(channel)

    # Graceful shutdown
    running = True

    def _signal_handler(sig, frame):
        nonlocal running
        print("\nShutting down...")
        running = False

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    while running:
        ts = datetime.now(timezone.utc)
        try:
            loc = fetch_location(stub)
        except Exception as exc:
            print(f"[{ts:%H:%M:%S}] gRPC error: {exc}")
            _sleep(interval, lambda: running)
            continue

        if loc is None:
            print(f"[{ts:%H:%M:%S}] Location not enabled on dish "
                  "(enable in Starlink app → Advanced → Debug data → Starlink location)")
            _sleep(interval, lambda: running)
            continue

        h_err = haversine_m(ref_lat, ref_lon, loc.latitude, loc.longitude)
        v_err = loc.altitude_meters - ref_alt
        err_3d = math.sqrt(h_err ** 2 + v_err ** 2)

        stats_h.update(h_err)
        stats_v.update(abs(v_err))
        stats_3d.update(err_3d)

        # Resolve GPS timestamp
        gps_ts_str = ""
        if loc.gps_time_s > 0:
            try:
                gps_ts_str = gps_time_to_utc(loc.gps_time_s).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            except (OSError, OverflowError):
                gps_ts_str = f"raw:{loc.gps_time_s:.3f}"

        # Console output
        unc_str = (f"{loc.uncertainty_meters:.2f}m"
                   if loc.uncertainty_meters_valid else "n/a")
        print(
            f"[{ts:%H:%M:%S}]  "
            f"lat={loc.latitude:+.8f}  lon={loc.longitude:+.8f}  alt={loc.altitude_meters:+.2f}m  "
            f"h_err={h_err:.2f}m  v_err={v_err:+.2f}m  3d_err={err_3d:.2f}m  "
            f"unc={unc_str}"
        )

        # CSV row
        logger.write([
            ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            f"{loc.gps_time_s:.3f}",
            f"{loc.latitude:.10f}",
            f"{loc.longitude:.10f}",
            f"{loc.altitude_meters:.4f}",
            f"{loc.uncertainty_meters:.4f}" if loc.uncertainty_meters_valid else "",
            loc.uncertainty_meters_valid,
            f"{h_err:.4f}",
            f"{v_err:.4f}",
            f"{err_3d:.4f}",
            f"{ref_lat:.10f}",
            f"{ref_lon:.10f}",
            f"{ref_alt:.4f}",
        ])

        # Periodic summary every 10 samples
        if stats_h.n % 10 == 0:
            print(f"  ── Horizontal : {stats_h.summary()}")
            print(f"  ── Vertical   : {stats_v.summary()}")
            print(f"  ── 3-D        : {stats_3d.summary()}")

        _sleep(interval, lambda: running)

    # Final summary
    print()
    print("=" * 72)
    print("Session summary")
    print("=" * 72)
    print(f"  Horizontal error : {stats_h.summary()}")
    print(f"  Vertical error   : {stats_v.summary()}")
    print(f"  3-D error        : {stats_3d.summary()}")
    print("=" * 72)

    logger.close()
    channel.close()


def _sleep(seconds: float, is_running):
    """Sleep in small increments so we can exit quickly on signal."""
    end = time.monotonic() + seconds
    while time.monotonic() < end and is_running():
        time.sleep(min(0.5, end - time.monotonic()))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(
        description="Poll Starlink dish GPS location and calculate positional error.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Environment variable overrides (take precedence over defaults but not CLI flags):
  STARLINK_REF_LAT        Reference latitude   (decimal degrees)
  STARLINK_REF_LON        Reference longitude   (decimal degrees)
  STARLINK_REF_ALT        Reference altitude    (metres above sea level)
  STARLINK_POLL_INTERVAL  Polling interval       (seconds)
  STARLINK_DISH_ADDR      Dish gRPC address      (host:port)
  STARLINK_OUTPUT_DIR     CSV output directory
""",
    )
    p.add_argument("--lat", type=float,
                   default=float(os.environ.get("STARLINK_REF_LAT", 0)),
                   help="Reference latitude in decimal degrees (required)")
    p.add_argument("--lon", type=float,
                   default=float(os.environ.get("STARLINK_REF_LON", 0)),
                   help="Reference longitude in decimal degrees (required)")
    p.add_argument("--alt", type=float,
                   default=float(os.environ.get("STARLINK_REF_ALT", 0)),
                   help="Reference altitude in metres above sea level (default: 0)")
    p.add_argument("--interval", type=float,
                   default=float(os.environ.get("STARLINK_POLL_INTERVAL", 15)),
                   help="Polling interval in seconds (default: 15)")
    p.add_argument("--dish-addr", type=str,
                   default=os.environ.get("STARLINK_DISH_ADDR", "192.168.100.1:9200"),
                   help="Dish gRPC address (default: 192.168.100.1:9200)")
    p.add_argument("--output-dir", type=str,
                   default=os.environ.get("STARLINK_OUTPUT_DIR", "./starlink_logs"),
                   help="Directory for daily CSV files (default: ./starlink_logs)")
    args = p.parse_args()

    if args.lat == 0 and args.lon == 0:
        p.error("You must specify a reference position with --lat and --lon "
                "(or STARLINK_REF_LAT / STARLINK_REF_LON environment variables)")
    return args


if __name__ == "__main__":
    args = parse_args()
    run(args)
