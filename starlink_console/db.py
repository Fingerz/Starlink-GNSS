from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from .auth import AuthBootstrapResult, bootstrap_admin_password, hash_password
from .config import AppConfig, Paths, ReferenceProfile


class Database:
    def __init__(self, paths: Paths):
        self.paths = paths
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.paths.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS admin_users (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reference_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    latitude REAL NOT NULL,
                    longitude REAL NOT NULL,
                    altitude_m REAL NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    is_active INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    alt_m REAL NOT NULL,
                    sog_kt REAL,
                    cog_deg REAL,
                    hdop REAL,
                    nic INTEGER,
                    nacp INTEGER,
                    uncertainty_m REAL,
                    reference_offset_m REAL,
                    selected INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_samples_recorded_at ON samples(recorded_at DESC);
                CREATE INDEX IF NOT EXISTS idx_samples_source_recorded_at ON samples(source, recorded_at DESC);
                """
            )

        self.ensure_defaults()

    def ensure_defaults(self) -> None:
        with self._lock:
            with self.connect() as conn:
                row = conn.execute(
                    "SELECT value FROM app_settings WHERE key = 'app_config'"
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO app_settings (key, value) VALUES (?, ?)",
                        ("app_config", AppConfig().to_json()),
                    )

                user_count = conn.execute(
                    "SELECT COUNT(*) AS count FROM admin_users"
                ).fetchone()["count"]
                if user_count == 0:
                    password = bootstrap_admin_password(self.paths)
                    conn.execute(
                        "INSERT INTO admin_users (username, password_hash, created_at) VALUES (?, ?, ?)",
                        (
                            "admin",
                            hash_password(password),
                            datetime.now(timezone.utc).isoformat(),
                        ),
                    )

                profile_count = conn.execute(
                    "SELECT COUNT(*) AS count FROM reference_profiles"
                ).fetchone()["count"]
                if profile_count == 0:
                    conn.execute(
                        """
                        INSERT INTO reference_profiles
                            (name, latitude, longitude, altitude_m, notes, is_active)
                        VALUES (?, ?, ?, ?, ?, 1)
                        """,
                        ("Default Reference", 25.0, 55.0, 0.0, "Set this to the installed Starlink location."),
                    )

    def get_admin_hash(self, username: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT password_hash FROM admin_users WHERE username = ?",
                (username,),
            ).fetchone()
            return row["password_hash"] if row else None

    def update_admin_password(self, username: str, password_hash: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE admin_users SET password_hash = ? WHERE username = ?",
                (password_hash, username),
            )

    def load_config(self) -> AppConfig:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'app_config'"
            ).fetchone()
            return AppConfig.from_json(row["value"])

    def save_config(self, config: AppConfig) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE app_settings SET value = ? WHERE key = 'app_config'",
                (config.to_json(),),
            )

    def list_reference_profiles(self) -> list[ReferenceProfile]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, name, latitude, longitude, altitude_m, notes, is_active FROM reference_profiles ORDER BY name"
            ).fetchall()
        return [
            ReferenceProfile(
                profile_id=row["id"],
                name=row["name"],
                latitude=row["latitude"],
                longitude=row["longitude"],
                altitude_m=row["altitude_m"],
                notes=row["notes"],
                is_active=bool(row["is_active"]),
            )
            for row in rows
        ]

    def get_active_reference(self) -> ReferenceProfile | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT id, name, latitude, longitude, altitude_m, notes, is_active
                FROM reference_profiles
                WHERE is_active = 1
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        return ReferenceProfile(
            profile_id=row["id"],
            name=row["name"],
            latitude=row["latitude"],
            longitude=row["longitude"],
            altitude_m=row["altitude_m"],
            notes=row["notes"],
            is_active=bool(row["is_active"]),
        )

    def upsert_reference_profile(self, profile: ReferenceProfile) -> int:
        with self.connect() as conn:
            if profile.is_active:
                conn.execute("UPDATE reference_profiles SET is_active = 0")
            if profile.profile_id is None:
                cursor = conn.execute(
                    """
                    INSERT INTO reference_profiles (name, latitude, longitude, altitude_m, notes, is_active)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        profile.name,
                        profile.latitude,
                        profile.longitude,
                        profile.altitude_m,
                        profile.notes,
                        int(profile.is_active),
                    ),
                )
                return int(cursor.lastrowid)
            conn.execute(
                """
                UPDATE reference_profiles
                SET name = ?, latitude = ?, longitude = ?, altitude_m = ?, notes = ?, is_active = ?
                WHERE id = ?
                """,
                (
                    profile.name,
                    profile.latitude,
                    profile.longitude,
                    profile.altitude_m,
                    profile.notes,
                    int(profile.is_active),
                    profile.profile_id,
                ),
            )
            return profile.profile_id

    def insert_sample(self, sample: dict) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO samples (
                    source, recorded_at, lat, lon, alt_m, sog_kt, cog_deg,
                    hdop, nic, nacp, uncertainty_m, reference_offset_m, selected
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sample["source"],
                    sample["recorded_at"],
                    sample["lat"],
                    sample["lon"],
                    sample["alt_m"],
                    sample.get("sog_kt"),
                    sample.get("cog_deg"),
                    sample.get("hdop"),
                    sample.get("nic"),
                    sample.get("nacp"),
                    sample.get("uncertainty_m"),
                    sample.get("reference_offset_m"),
                    int(sample.get("selected", False)),
                ),
            )

    def prune_samples(self, retention_days: int) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM samples WHERE recorded_at < ?",
                (cutoff.isoformat(),),
            )

    def recent_samples(self, minutes: int = 60, sources: Iterable[str] | None = None) -> list[dict]:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        sql = """
            SELECT source, recorded_at, lat, lon, alt_m, sog_kt, cog_deg, hdop, nic, nacp,
                   uncertainty_m, reference_offset_m, selected
            FROM samples
            WHERE recorded_at >= ?
        """
        params: list[object] = [cutoff.isoformat()]
        if sources:
            placeholders = ",".join("?" for _ in sources)
            sql += f" AND source IN ({placeholders})"
            params.extend(list(sources))
        sql += " ORDER BY recorded_at ASC LIMIT 5000"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]
