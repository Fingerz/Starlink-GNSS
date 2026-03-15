# Starlink GNSS

Starlink GNSS is a Raspberry Pi-hosted control plane and NMEA bridge for turning Starlink terminal positioning into operational marine or edge-navigation telemetry.

It supports:

- Starlink gRPC monitoring from the dish
- ForeFlight GDL-90 monitoring from the Starlink router
- dual-source fusion monitoring with source preference and fallback
- NMEA 0183 output over TCP, UDP broadcast, and serial
- a responsive web interface for configuration, monitoring, and operations
- SQLite-based local telemetry logging for edge deployments
- heuristic detection of divergence, uncertainty spikes, and possible spoofing/jamming conditions
- explicit assignment of Starlink, web-client, and NMEA-output interface roles
- Pi Wi-Fi monitoring and management through NetworkManager

## Main components

- `run_control_panel.py`
  Starts the FastAPI-based control panel.
- `starlink_console/`
  Backend package for auth, config, database, telemetry, networking, Wi-Fi, and UI routes.
- `starlink_nmea_bridge.py`
  Legacy standalone bridge runtime and source/NMEA primitives reused by the control panel.
- `starlink_location_monitor.py`
  Reference monitor for logging Starlink location accuracy against a known point.

## Setup

```bash
chmod +x setup.sh
./setup.sh
```

Then run the control panel:

```bash
./.venv/bin/python run_control_panel.py
```

Default UI address:

```text
http://<pi-address>:8080
```

## Deploy to a Pi

Populate `.env.local` with the target Pi host and credentials, then run:

```bash
./deploy_to_pi.sh
```

This installs:

- the Python environment and dependencies
- the control-panel user service
- the restricted Wi-Fi admin helper and sudoers rule

## Docs

- `docs/OVERVIEW.md`
- `docs/CONTROL_PANEL.md`

## Tests

```bash
python3 -m unittest discover -s tests -v
```
