from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(slots=True)
class AppConfig:
    dish_addr: str = "192.168.100.1:9200"
    starlink_interface: str = "any"
    web_interface: str = "any"
    nmea_interface: str = "any"
    nmea_mode: str = "dual"
    nmea_enabled: bool = False
    tcp_enabled: bool = True
    tcp_port: int = 10110
    udp_enabled: bool = False
    udp_port: int = 10111
    serial_enabled: bool = False
    serial_port: str = "/dev/ttyUSB0"
    serial_baud: int = 4800
    output_rate_hz: float = 1.0
    log_retention_days: int = 30
    monitor_interval_hz: float = 1.0
    gdl90_enabled: bool = True
    grpc_enabled: bool = True
    alert_reference_threshold_m: float = 50.0
    alert_divergence_threshold_m: float = 35.0
    alert_uncertainty_threshold_m: float = 40.0
    web_host: str = "0.0.0.0"
    web_port: int = 8080

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> "AppConfig":
        data = json.loads(raw)
        return cls(**data)


@dataclass(slots=True)
class ReferenceProfile:
    name: str
    latitude: float
    longitude: float
    altitude_m: float = 0.0
    notes: str = ""
    is_active: bool = False
    profile_id: int | None = None


class Paths:
    def __init__(self, root: Path):
        self.root = root
        self.data_dir = root / "data"
        self.templates_dir = root / "templates"
        self.static_dir = root / "static"
        self.db_path = self.data_dir / "starlink_console.db"
        self.secret_path = self.data_dir / "session_secret.txt"
        self.bootstrap_password_path = self.data_dir / "bootstrap_admin_password.txt"

    def ensure(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.static_dir.mkdir(parents=True, exist_ok=True)
        self.templates_dir.mkdir(parents=True, exist_ok=True)


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def load_paths() -> Paths:
    paths = Paths(project_root())
    paths.ensure()
    return paths


def load_session_secret(paths: Paths) -> str:
    override = os.environ.get("STARLINK_UI_SESSION_SECRET")
    if override:
        return override

    if paths.secret_path.exists():
        return paths.secret_path.read_text(encoding="utf-8").strip()

    secret = secrets.token_urlsafe(48)
    paths.secret_path.write_text(secret, encoding="utf-8")
    os.chmod(paths.secret_path, 0o600)
    return secret
