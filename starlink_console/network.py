from __future__ import annotations

import socket
from typing import Any


def interface_catalog() -> list[dict[str, Any]]:
    import psutil

    addrs = psutil.net_if_addrs()
    stats = psutil.net_if_stats()
    interfaces: list[dict[str, Any]] = []

    for name, entries in addrs.items():
        ipv4 = None
        broadcast = None
        for entry in entries:
            if getattr(entry, "family", None) == socket.AF_INET:
                ipv4 = entry.address
                broadcast = entry.broadcast
                break
        stat = stats.get(name)
        interfaces.append(
            {
                "name": name,
                "ipv4": ipv4,
                "broadcast": broadcast,
                "up": bool(stat.isup) if stat else False,
                "speed_mbps": stat.speed if stat else 0,
                "is_wireless": name.startswith("wl"),
                "is_loopback": name == "lo" or name == "lo0",
            }
        )
    return interfaces


def interface_by_name(name: str | None) -> dict[str, Any] | None:
    if not name or name == "any":
        return None
    for iface in interface_catalog():
        if iface["name"] == name:
            return iface
    return None


def resolve_bind_host(interface_name: str | None, fallback: str = "0.0.0.0") -> str:
    iface = interface_by_name(interface_name)
    if iface and iface.get("ipv4"):
        return str(iface["ipv4"])
    return fallback


def resolve_broadcast_host(interface_name: str | None, fallback: str = "255.255.255.255") -> str:
    iface = interface_by_name(interface_name)
    if iface and iface.get("broadcast"):
        return str(iface["broadcast"])
    return fallback
