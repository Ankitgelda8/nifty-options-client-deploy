#!/usr/bin/env bash
# run_entry.sh – Execute entry order based on Google Sheet signal.
# Called by systemd timer at 09:15 IST.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="${APP_DIR:-$(dirname "$SCRIPT_DIR")}"
PYTHON="${APP_DIR}/venv/bin/python3"

cd "${APP_DIR}"
"${PYTHON}" -m executor.futures_signal_order_executor --mode entry --live
