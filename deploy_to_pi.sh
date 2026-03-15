#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="${SCRIPT_DIR}/.env.local"

if [ ! -f "${ENV_FILE}" ]; then
    echo "ERROR: ${ENV_FILE} is missing." >&2
    exit 1
fi

set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a

: "${PI_HOST:?PI_HOST is required in .env.local}"
: "${PI_USER:?PI_USER is required in .env.local}"
: "${PI_PASSWORD:?PI_PASSWORD is required in .env.local}"

REMOTE_DIR="/home/${PI_USER}/starlink-gnss-nmea"

run_remote() {
    local remote_cmd="$1"
    expect <<EOF
set timeout 120
spawn ssh -tt -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null ${PI_USER}@${PI_HOST} "${remote_cmd}"
expect {
  -re "assword:" { send "${PI_PASSWORD}\r"; exp_continue }
  eof
}
EOF
}

copy_remote() {
    local source_path="$1"
    local dest_path="$2"
    expect <<EOF
set timeout 120
spawn scp -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -r "${source_path}" "${PI_USER}@${PI_HOST}:${dest_path}"
expect {
  -re "assword:" { send "${PI_PASSWORD}\r"; exp_continue }
  eof
}
EOF
}

run_remote "mkdir -p '${REMOTE_DIR}'"
copy_remote "${SCRIPT_DIR}/starlink_nmea_bridge.py" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/starlink_location_monitor.py" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/setup.sh" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/requirements.txt" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/docs" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/static" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/templates" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/starlink_console" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/scripts" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/run_control_panel.py" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/starlink-nmea-bridge.service" "${REMOTE_DIR}/"
copy_remote "${SCRIPT_DIR}/starlink-control-panel.service" "${REMOTE_DIR}/"

run_remote "cd '${REMOTE_DIR}' && chmod +x setup.sh && ./setup.sh"
run_remote "printf '%s\n' '${PI_PASSWORD}' | sudo -S loginctl enable-linger '${PI_USER}'"
run_remote "printf '%s\n' '${PI_PASSWORD}' | sudo -S install -o root -g root -m 0755 '${REMOTE_DIR}/scripts/starlink_wifi_admin.py' /usr/local/sbin/starlink-wifi-admin && printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/starlink-wifi-admin *\n' '${PI_USER}' | sudo tee /etc/sudoers.d/starlink-wifi-admin >/dev/null && sudo chmod 440 /etc/sudoers.d/starlink-wifi-admin && sudo visudo -cf /etc/sudoers.d/starlink-wifi-admin"
run_remote "mkdir -p /home/${PI_USER}/.config/systemd/user && cp '${REMOTE_DIR}/starlink-nmea-bridge.service' /home/${PI_USER}/.config/systemd/user/starlink-nmea-bridge.service && cp '${REMOTE_DIR}/starlink-control-panel.service' /home/${PI_USER}/.config/systemd/user/starlink-control-panel.service && systemctl --user daemon-reload && systemctl --user disable --now starlink-nmea-bridge.service || true && systemctl --user enable starlink-control-panel.service && systemctl --user restart starlink-control-panel.service"
run_remote "systemctl --user --no-pager --full status starlink-control-panel.service | sed -n '1,25p'"
