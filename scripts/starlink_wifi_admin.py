#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any


def split_terse(line: str, sep: str = ":") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    escaped = False
    for char in line.rstrip("\n"):
        if escaped:
            buf.append(char)
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == sep:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(char)
    parts.append("".join(buf))
    return parts


def run_nmcli(*args: str) -> str:
    result = subprocess.run(
        ["nmcli", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def device_status(interface: str) -> dict[str, Any]:
    devices_raw = run_nmcli("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status")
    radio_raw = run_nmcli("-t", "-f", "WIFI,WIFI-HW", "radio")
    active_raw = run_nmcli("-t", "-f", "NAME,UUID,TYPE,DEVICE", "connection", "show", "--active")
    saved_raw = run_nmcli("-t", "-f", "NAME,UUID,AUTOCONNECT,TYPE", "connection", "show")

    device_line = next((line for line in devices_raw.splitlines() if line.startswith(f"{interface}:")), "")
    device = split_terse(device_line) if device_line else [interface, "wifi", "unavailable", ""]
    radio = split_terse(radio_raw.splitlines()[0]) if radio_raw.strip() else ["enabled", "enabled"]

    active: dict[str, Any] | None = None
    for line in active_raw.splitlines():
        fields = split_terse(line)
        if len(fields) >= 4 and fields[3] == interface and fields[2] == "802-11-wireless":
            active = {
                "name": fields[0],
                "uuid": fields[1],
                "device": fields[3],
            }
            break

    saved_connections = []
    for line in saved_raw.splitlines():
        fields = split_terse(line)
        if len(fields) >= 4 and fields[3] == "802-11-wireless":
            saved_connections.append(
                {
                    "name": fields[0],
                    "uuid": fields[1],
                    "autoconnect": fields[2] == "yes",
                }
            )

    return {
        "ok": True,
        "available": True,
        "interface": interface,
        "device_type": device[1] if len(device) > 1 else "wifi",
        "device_state": device[2] if len(device) > 2 else "unknown",
        "active_connection": device[3] if len(device) > 3 else "",
        "wifi_radio": radio[0] == "enabled",
        "hardware_radio": radio[1] == "enabled",
        "connected": device[2] == "connected",
        "active_profile": active,
        "saved_connections": saved_connections,
    }


def scan_networks(interface: str) -> dict[str, Any]:
    output = run_nmcli("-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY,CHAN,BARS", "device", "wifi", "list", "ifname", interface, "--rescan", "yes")
    networks = []
    seen: set[tuple[str, str]] = set()
    for line in output.splitlines():
        fields = split_terse(line)
        while len(fields) < 6:
            fields.append("")
        key = (fields[1], fields[4])
        if key in seen:
            continue
        seen.add(key)
        networks.append(
            {
                "in_use": fields[0] == "*",
                "ssid": fields[1],
                "signal": int(fields[2]) if fields[2].isdigit() else None,
                "security": fields[3],
                "channel": fields[4],
                "bars": fields[5],
            }
        )
    networks.sort(key=lambda item: (item["ssid"] == "", -(item["signal"] or 0), item["ssid"]))
    return {"ok": True, "networks": networks}


def connect_network(interface: str, ssid: str, password: str | None, hidden: bool, autoconnect: bool) -> dict[str, Any]:
    cmd = ["device", "wifi", "connect", ssid, "ifname", interface]
    if password:
        cmd.extend(["password", password])
    if hidden:
        cmd.extend(["hidden", "yes"])
    run_nmcli(*cmd)
    if autoconnect:
        conns = run_nmcli("-t", "-f", "NAME,UUID,DEVICE", "connection", "show", "--active")
        for line in conns.splitlines():
            fields = split_terse(line)
            if len(fields) >= 3 and fields[0] == ssid and fields[2] == interface:
                run_nmcli("connection", "modify", fields[1], "connection.autoconnect", "yes")
                break
    return {"ok": True, "message": f"Connected to {ssid}"}


def disconnect_network(interface: str) -> dict[str, Any]:
    run_nmcli("device", "disconnect", interface)
    return {"ok": True, "message": f"Disconnected {interface}"}


def forget_network(uuid: str) -> dict[str, Any]:
    run_nmcli("connection", "delete", "uuid", uuid)
    return {"ok": True, "message": f"Deleted Wi-Fi profile {uuid}"}


def set_radio(enabled: bool) -> dict[str, Any]:
    run_nmcli("radio", "wifi", "on" if enabled else "off")
    return {"ok": True, "message": f"Wi-Fi radio {'enabled' if enabled else 'disabled'}"}


def apply_route(interface: str, destination: str) -> dict[str, Any]:
    subprocess.run(
        ["ip", "route", "replace", f"{destination}/32", "dev", interface],
        check=True,
        capture_output=True,
        text=True,
    )
    return {"ok": True, "message": f"Route to {destination} forced via {interface}"}


def clear_route(destination: str) -> dict[str, Any]:
    subprocess.run(
        ["ip", "route", "del", f"{destination}/32"],
        check=False,
        capture_output=True,
        text=True,
    )
    return {"ok": True, "message": f"Route to {destination} cleared"}


def main() -> int:
    parser = argparse.ArgumentParser(description="Restricted NetworkManager helper for Starlink control panel")
    parser.add_argument("--interface", default="wlan0")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status")
    sub.add_parser("scan")

    radio = sub.add_parser("radio")
    radio.add_argument("state", choices=["on", "off"])

    connect = sub.add_parser("connect")
    connect.add_argument("--ssid", required=True)
    connect.add_argument("--password")
    connect.add_argument("--hidden", action="store_true")
    connect.add_argument("--autoconnect", action="store_true")

    sub.add_parser("disconnect")

    forget = sub.add_parser("forget")
    forget.add_argument("--uuid", required=True)

    route = sub.add_parser("route")
    route.add_argument("--destination", required=True)
    route.add_argument("--action", choices=["apply", "clear"], required=True)

    args = parser.parse_args()

    try:
        if args.command == "status":
            payload = device_status(args.interface)
        elif args.command == "scan":
            payload = scan_networks(args.interface)
        elif args.command == "radio":
            payload = set_radio(args.state == "on")
        elif args.command == "connect":
            payload = connect_network(args.interface, args.ssid, args.password, args.hidden, args.autoconnect)
        elif args.command == "disconnect":
            payload = disconnect_network(args.interface)
        elif args.command == "forget":
            payload = forget_network(args.uuid)
        elif args.command == "route":
            payload = apply_route(args.interface, args.destination) if args.action == "apply" else clear_route(args.destination)
        else:
            raise ValueError("Unsupported command")
        print(json.dumps(payload))
        return 0
    except subprocess.CalledProcessError as exc:
        print(json.dumps({"ok": False, "error": exc.stderr.strip() or exc.stdout.strip() or str(exc)}))
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
