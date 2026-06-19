#!/usr/bin/env bash
# run_exit.sh – Execute exit order to close open position.
# Called by systemd timer at 15:25 IST.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="${APP_DIR:-$(dirname "$SCRIPT_DIR")}"
PYTHON="${APP_DIR}/venv/bin/python3"

cd "${APP_DIR}"
"${PYTHON}" -m executor.futures_signal_order_executor --mode exit --live
