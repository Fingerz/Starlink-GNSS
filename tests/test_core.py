from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from starlink_console.auth import hash_password, verify_password
from starlink_console.config import AppConfig, Paths, ReferenceProfile
from starlink_console.db import Database
from starlink_console.heuristics import assess_health


class AuthTests(unittest.TestCase):
    def test_password_hash_round_trip(self) -> None:
        stored = hash_password("correct horse battery staple")
        self.assertTrue(verify_password("correct horse battery staple", stored))
        self.assertFalse(verify_password("wrong", stored))


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.paths = Paths(Path(self.temp_dir.name))
        self.paths.ensure()
        os.environ["STARLINK_UI_ADMIN_PASSWORD"] = "secret-admin-pass"
        self.addCleanup(os.environ.pop, "STARLINK_UI_ADMIN_PASSWORD", None)
        self.db = Database(self.paths)

    def test_default_config_and_admin_are_created(self) -> None:
        config = self.db.load_config()
        self.assertIsInstance(config, AppConfig)
        self.assertIsNotNone(self.db.get_admin_hash("admin"))
        self.assertIsNotNone(self.db.get_active_reference())

    def test_reference_activation_is_exclusive(self) -> None:
        ref_id = self.db.upsert_reference_profile(
            ReferenceProfile(
                name="Pier A",
                latitude=25.123,
                longitude=55.456,
                altitude_m=10.0,
                is_active=True,
            )
        )
        active = self.db.get_active_reference()
        self.assertEqual(active.profile_id, ref_id)
        active_count = sum(1 for ref in self.db.list_reference_profiles() if ref.is_active)
        self.assertEqual(active_count, 1)


class HeuristicsTests(unittest.TestCase):
    def test_detects_source_divergence(self) -> None:
        config = AppConfig(
            alert_divergence_threshold_m=30.0,
            alert_reference_threshold_m=50.0,
            alert_uncertainty_threshold_m=40.0,
        )
        selected = {"lat": 25.0, "lon": 55.0, "uncertainty_m": 5.0, "sog_kt": 0.1, "source": "GDL90"}
        grpc = {"lat": 25.0, "lon": 55.0}
        gdl90 = {"lat": 25.0005, "lon": 55.0005}
        ref = ReferenceProfile(name="Ref", latitude=25.0, longitude=55.0)
        health = assess_health(config, selected, grpc, gdl90, ref)
        self.assertEqual(health.level, "critical")
        self.assertIn("differ", health.summary)


if __name__ == "__main__":
    unittest.main()
