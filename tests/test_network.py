from __future__ import annotations

import socket
import unittest
from unittest.mock import patch

from starlink_console.network import resolve_bind_host, resolve_broadcast_host


class NetworkTests(unittest.TestCase):
    @patch("starlink_console.network.interface_catalog")
    def test_resolve_bind_host_prefers_selected_interface_ipv4(self, catalog_mock) -> None:
        catalog_mock.return_value = [
            {"name": "eth0", "ipv4": "192.168.100.2", "broadcast": "192.168.100.255", "up": True, "speed_mbps": 1000, "is_wireless": False, "is_loopback": False}
        ]
        self.assertEqual(resolve_bind_host("eth0"), "192.168.100.2")
        self.assertEqual(resolve_broadcast_host("eth0"), "192.168.100.255")

    @patch("starlink_console.network.interface_catalog")
    def test_resolve_bind_host_falls_back_when_interface_has_no_ipv4(self, catalog_mock) -> None:
        catalog_mock.return_value = [
            {"name": "wlan0", "ipv4": None, "broadcast": None, "up": False, "speed_mbps": 0, "is_wireless": True, "is_loopback": False}
        ]
        self.assertEqual(resolve_bind_host("wlan0", fallback="0.0.0.0"), "0.0.0.0")
        self.assertEqual(resolve_broadcast_host("wlan0", fallback="255.255.255.255"), "255.255.255.255")


if __name__ == "__main__":
    unittest.main()
