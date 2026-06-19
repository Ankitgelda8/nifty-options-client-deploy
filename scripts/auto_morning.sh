#!/usr/bin/env bash
# auto_morning.sh – Pre-market token refresh + master cache download.
# Called by cron at 09:05 IST every weekday.
#
# Expects APP_DIR env var (set in /etc/default/nifty-options-order).
# Falls back to script's parent directory.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="${APP_DIR:-$(dirname "$SCRIPT_DIR")}"
PYTHON="${APP_DIR}/venv/bin/python3"
LOG_FILE="${APP_DIR}/logs/auto_morning.log"

mkdir -p "${APP_DIR}/logs"

echo "=== Morning refresh $(TZ=Asia/Kolkata date '+%Y-%m-%d %H:%M:%S IST') ===" >> "$LOG_FILE"


# Step 1: Refresh Sharekhan token
echo "Step 1: Token refresh" >> "$LOG_FILE"
"${PYTHON}" "${SCRIPT_DIR}/refresh_token.py" >> "$LOG_FILE" 2>&1

# Step 2: Download and cache NF master
echo "Step 2: Master cache download" >> "$LOG_FILE"
"${PYTHON}" -c "
import sys, os
sys.path.insert(0, os.environ.get('APP_DIR', '$APP_DIR'))
from connector.sharekhan_connector import SharekhanClient
client = SharekhanClient()
client.login()
master = client.get_master('NF')
print(f'Master cached: {len(master)} instruments')
" >> "$LOG_FILE" 2>&1

echo "=== Morning refresh done ===" >> "$LOG_FILE"
