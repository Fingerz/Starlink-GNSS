from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.starlink_wifi_admin import device_status
from starlink_console.wifi import WiFiManager


class FakeRunner:
    def __init__(self, response: dict | None = None):
        self.calls: list[list[str]] = []
        self.response = response or {"ok": True}

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(self.response), stderr="")


class WiFiManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.helper = Path(self.temp_dir.name) / "starlink-wifi-admin"
        self.helper.write_text("#!/bin/sh\n", encoding="utf-8")

    def test_snapshot_reports_missing_helper(self) -> None:
        manager = WiFiManager(helper_path=str(self.helper) + "-missing")
        snapshot = manager.snapshot()
        self.assertFalse(snapshot["available"])
        self.assertIn("helper not installed", snapshot["error"])

    def test_connect_invokes_restricted_helper(self) -> None:
        runner = FakeRunner({"ok": True, "message": "Connected"})
        manager = WiFiManager(helper_path=str(self.helper), runner=runner)
        result = manager.connect("Starlink WiFi", password="secret", hidden=True, autoconnect=True)
        self.assertTrue(result["ok"])
        self.assertEqual(
            runner.calls[0],
            [
                "sudo",
                "-n",
                str(self.helper),
                "--interface",
                "wlan0",
                "connect",
                "--ssid",
                "Starlink WiFi",
                "--password",
                "secret",
                "--hidden",
                "--autoconnect",
            ],
        )

    def test_scan_caches_results(self) -> None:
        runner = FakeRunner({"ok": True, "networks": [{"ssid": "Starlink", "signal": 82}]})
        manager = WiFiManager(helper_path=str(self.helper), runner=runner)
        first = manager.scan()
        second = manager.snapshot()
        self.assertEqual(first["networks"][0]["ssid"], "Starlink")
        self.assertEqual(second["scan_results"][0]["ssid"], "Starlink")

    def test_apply_host_route_uses_selected_interface(self) -> None:
        runner = FakeRunner({"ok": True, "message": "route applied"})
        manager = WiFiManager(helper_path=str(self.helper), runner=runner)
        manager.apply_host_route("eth0", "192.168.100.1")
        self.assertEqual(
            runner.calls[0],
            [
                "sudo",
                "-n",
                str(self.helper),
                "--interface",
                "eth0",
                "route",
                "--destination",
                "192.168.100.1",
                "--action",
                "apply",
            ],
        )


class WiFiHelperTests(unittest.TestCase):
    @patch("scripts.starlink_wifi_admin.run_nmcli")
    def test_device_status_uses_nmcli_wifi_hw_field(self, run_nmcli_mock) -> None:
        run_nmcli_mock.side_effect = [
            "wlan0:wifi:connected:Starlink\n",
            "enabled:enabled\n",
            "Starlink:uuid-1:802-11-wireless:wlan0\n",
            "Starlink:uuid-1:yes:802-11-wireless\n",
        ]
        status = device_status("wlan0")
        self.assertTrue(status["wifi_radio"])
        self.assertEqual(run_nmcli_mock.call_args_list[1].args, ("-t", "-f", "WIFI,WIFI-HW", "radio"))


if __name__ == "__main__":
    unittest.main()
