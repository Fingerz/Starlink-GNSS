# Starlink GNSS Control Panel

The control panel is a LAN-first web application for operating the Starlink GNSS integration directly on the Raspberry Pi.

## What it does

- Authenticated local admin access with session cookies and CSRF protection
- Real-time monitoring of both Starlink gRPC and ForeFlight GDL-90 telemetry
- Accuracy visualizations against a configurable known reference location
- Heuristic interference scoring for possible jamming, spoofing, uncertainty spikes, and source divergence
- Direct control of the integrated NMEA output engine for TCP, UDP broadcast, and serial
- Local telemetry logging to SQLite in WAL mode instead of CSV
- Network visibility for the Pi so the Starlink-facing path and secondary USB WAN path are both visible to the operator
- Wi-Fi monitoring and management for `wlan0`, including radio state, active/saved profiles, network scans, connect/disconnect, and profile removal

## Local database

Telemetry is stored in `data/starlink_console.db`.

SQLite was chosen because it is a strong fit for an edge IoT controller:

- single-file local persistence
- low operational overhead
- WAL mode for good concurrent read/write behavior
- flexible schema evolution for future alarms, audit events, and derived metrics
- easy export for forensic analysis

## First login

On first startup, the app creates an `admin` account.

- If `STARLINK_UI_ADMIN_PASSWORD` is set, that password is used.
- Otherwise a random bootstrap password is generated and written to `data/bootstrap_admin_password.txt` with local-only file permissions.

## Runtime model

The web service owns the telemetry collectors and the NMEA output engine.

This avoids GDL-90 socket contention between a separate bridge process and the monitoring UI, while still allowing the operator to start, stop, and reconfigure NMEA output from the browser.

## Wi-Fi management model

The browser UI manages `wlan0` through NetworkManager.

- A root-owned helper is installed to `/usr/local/sbin/starlink-wifi-admin`
- The control-panel service calls it through a narrow `sudoers` rule
- The web app itself does not run as root

This keeps the privilege boundary small while still allowing the operator to:

- scan nearby SSIDs
- turn the Wi-Fi radio on or off
- connect to WPA/WPA2/WPA3 networks
- disconnect `wlan0`
- forget saved wireless profiles

## Interface role assignments

The control panel now tracks three independent network roles:

- `starlink_interface`
- `web_interface`
- `nmea_interface`

Each role can be set to `any` or pinned to a specific Pi interface such as `eth0`, `wlan0`, or a USB Ethernet adapter.

Operational behavior:

- `starlink_interface`
  GDL-90 discovery and listening bind to that interface’s address and broadcast path. The control plane also installs a host route for the configured dish address through that interface.
- `web_interface`
  The control panel service binds to the selected interface address on restart. If left as `any`, it binds to `0.0.0.0`.
- `nmea_interface`
  NMEA TCP/UDP output binds to that interface’s address and interface-specific broadcast target when available.

This allows deployments such as:

- Starlink over Wi-Fi, web clients over the same Wi-Fi
- Starlink over built-in Ethernet, web clients over Wi-Fi AP mode
- Starlink over one port, NMEA consumers over a different isolated port

## Deploying to the Pi

Use:

```bash
./deploy_to_pi.sh
```

This will:

- sync the project to `/home/jimmy/starlink-gnss-nmea`
- create the Python virtual environment
- install dependencies
- compile the SpaceX gRPC stubs
- disable the legacy standalone bridge service
- enable the `starlink-control-panel.service` user service

The control panel then listens on port `8080` by default.
