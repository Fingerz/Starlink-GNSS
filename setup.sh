#!/usr/bin/env bash
#
# setup.sh — Prepare the Starlink GNSS tooling on a Raspberry Pi
#
# This script:
#   1. Creates/updates a local Python virtualenv
#   2. Installs Python dependencies from requirements.txt
#   3. Clones the SpaceX enterprise-api repository (if not already present)
#   4. Compiles device.proto into Python gRPC stubs
#   5. Copies the generated stubs alongside the local scripts
#
# Run once:
#   chmod +x setup.sh && ./setup.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_URL="https://github.com/SpaceExplorationTechnologies/enterprise-api.git"
REPO_DIR="${SCRIPT_DIR}/enterprise-api"
PROTO_DIR="${REPO_DIR}/device-api"
VENV_DIR="${SCRIPT_DIR}/.venv"
PYTHON_BIN="${PYTHON_BIN:-python3}"

echo "======================================"
echo " Starlink GNSS Tooling — Setup"
echo "======================================"
echo

if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
    echo "ERROR: ${PYTHON_BIN} is not installed." >&2
    exit 1
fi

if ! "${PYTHON_BIN}" -m venv --help >/dev/null 2>&1; then
    echo "ERROR: ${PYTHON_BIN} does not provide venv support." >&2
    echo "Install the platform venv package first, for example:" >&2
    echo "  sudo apt-get update && sudo apt-get install -y python3-venv" >&2
    exit 1
fi

echo "[1/4] Creating/updating virtual environment..."
if [ ! -d "${VENV_DIR}" ]; then
    "${PYTHON_BIN}" -m venv "${VENV_DIR}"
fi
# shellcheck disable=SC1091
source "${VENV_DIR}/bin/activate"
python -m pip install --upgrade pip wheel setuptools
python -m pip install -r "${SCRIPT_DIR}/requirements.txt"
echo "       Done."
echo

echo "[2/4] Fetching enterprise-api..."
if [ -d "${PROTO_DIR}" ]; then
    echo "       enterprise-api repo already present, pulling latest..."
    (
        cd "${REPO_DIR}"
        git pull --ff-only 2>/dev/null || true
    )
else
    echo "       Cloning enterprise-api..."
    git clone "${REPO_URL}" "${REPO_DIR}"
fi
echo "       Done."
echo

echo "[3/4] Compiling device.proto..."
(
    cd "${PROTO_DIR}"
    python -m grpc_tools.protoc \
        -I . \
        --python_out=. \
        --pyi_out=. \
        --grpc_python_out=. \
        device.proto
)

cp -f "${PROTO_DIR}/device_pb2.py" "${SCRIPT_DIR}/"
cp -f "${PROTO_DIR}/device_pb2_grpc.py" "${SCRIPT_DIR}/"
cp -f "${PROTO_DIR}/device_pb2.pyi" "${SCRIPT_DIR}/"
echo "       Done."
echo

echo "[4/4] Verifying local runtime..."
python -m py_compile \
    "${SCRIPT_DIR}/run_control_panel.py" \
    "${SCRIPT_DIR}/starlink_location_monitor.py" \
    "${SCRIPT_DIR}/starlink_nmea_bridge.py" \
    "${SCRIPT_DIR}/starlink_console/"*.py \
    "${SCRIPT_DIR}/scripts/"*.py
echo "       Done."
echo

echo "======================================"
echo " Setup complete."
echo ""
echo " Virtualenv:"
echo "   source ${VENV_DIR}/bin/activate"
echo ""
echo " Usage:"
echo "   cd ${SCRIPT_DIR}"
echo "   ./.venv/bin/python run_control_panel.py"
echo ""
echo " Control panel:"
echo "   Browse to http://<pi-address>:8080"
echo ""
echo " Legacy CLI bridge:"
echo "   ./.venv/bin/python starlink_nmea_bridge.py --mode dual"
echo "======================================"
