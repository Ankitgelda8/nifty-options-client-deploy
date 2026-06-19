"""
connector/config.py – Client-deployable config.
All secrets from environment variables. No hardcoded credentials.
"""

import os
from pathlib import Path

# ── Sharekhan API credentials (MUST be set via env or /etc/default/nifty-options-order) ──
SHAREKHAN_API_KEY = os.environ.get("SHAREKHAN_API_KEY", "")
SHAREKHAN_SECRET_KEY = os.environ.get("SHAREKHAN_SECRET_KEY", "")

# ── Strike / Lot (SEBI-defined, same for all clients) ──
STRIKE_GAP = 50
LOT_SIZE = int(os.environ.get("NIFTY_LOT_SIZE", "75"))

# ── Paths (resolved from APP_DIR env var) ──
APP_DIR = Path(os.environ.get("APP_DIR", Path(__file__).resolve().parents[2]))

CACHE_DIR = APP_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

SHAREKHAN_TOKEN_FILE = Path(
    os.environ.get("SHAREKHAN_TOKEN_FILE", str(CACHE_DIR / "sharekhan_token.json"))
)

# ── yfinance fallback symbol ──
YF_NIFTY = "^NSEI"
