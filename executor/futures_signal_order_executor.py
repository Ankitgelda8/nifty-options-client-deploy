"""
Futures-signal driven Nifty options order executor — client deployment version.

Behavior:
- Reads direction from Google Sheet tab
- BUY  -> buys 1 lot ATM CE
- SELL -> buys 1 lot ATM PE
- NO_TRADE -> does nothing for the day
- Exit mode places opposite order to close the open position

Default is DRY RUN unless --live is passed or env ENABLE_LIVE_ORDERS=1.

All paths and credentials are read from environment variables.
No hardcoded secrets or user-specific paths.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import gspread
from loguru import logger

# ── Resolve APP_DIR and add to sys.path ──────────────────────────────────
APP_DIR = Path(os.environ.get("APP_DIR", Path(__file__).resolve().parents[1]))
if str(APP_DIR) not in os.sys.path:
    os.sys.path.insert(0, str(APP_DIR))

from connector.config import LOT_SIZE, SHAREKHAN_API_KEY, STRIKE_GAP  # noqa: E402
from connector.sharekhan_connector import SharekhanConnector  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")

# ── All defaults from env vars (no hardcoded user paths) ─────────────────
DEFAULT_TAB_NAME = "Futures — Signal"
DEFAULT_STATE_FILE = APP_DIR / "state" / "futures_signal_order_state.json"
DEFAULT_TOKEN_FILE = APP_DIR / "cache" / "sharekhan_token.json"
DEFAULT_MASTER_CACHE_DIR = APP_DIR / "cache"
DEFAULT_CREDS_FILE = APP_DIR / "config" / "credentials.json"
DEFAULT_SHEET_ID = os.environ.get("FUTURES_SIGNAL_SHEET_ID", "")
DEFAULT_ORDER_URL = "https://api.sharekhan.com/skapi/services/orders"
DEFAULT_EXCHANGE = "NF"
DEFAULT_VALIDITY = "GFD"
DEFAULT_PRODUCT_TYPE = "INVESTMENT"
DEFAULT_INSTRUMENT_TYPE = "OI"
DEFAULT_ORDER_TYPE = "NORMAL"
DEFAULT_REQUEST_TYPE = "NEW"
DEFAULT_ORDER_LOT_QTY = int(os.environ.get("DEFAULT_ORDER_LOT_QTY", "65"))


@dataclass
class SignalRow:
    signal: str
    signal_date: str
    source_cell: str


@dataclass
class OptionInstrument:
    scrip_code: int
    trading_symbol: str
    strike: int
    option_type: str
    expiry: str
    lot_size: int


@dataclass
class UnderlyingInstrument:
    scrip_code: int
    trading_symbol: str


class StateStore:
    def __init__(self, state_file: Path):
        self.state_file = state_file
        self.state_file.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {
                "last_entry_date": None,
                "last_no_trade_date": None,
                "open_position": None,
                "history": [],
            }
        try:
            return json.loads(self.state_file.read_text())
        except Exception as exc:
            logger.warning("State file unreadable, resetting: {}", exc)
            return {
                "last_entry_date": None,
                "last_no_trade_date": None,
                "open_position": None,
                "history": [],
            }

    def save(self, state: dict[str, Any]) -> None:
        self.state_file.write_text(json.dumps(state, indent=2, sort_keys=True, default=str))


def now_ist() -> datetime:
    return datetime.now(IST)


def today_ist() -> str:
    return now_ist().strftime("%Y-%m-%d")


def parse_signal_text(raw: str | None) -> str:
    text = (raw or "").upper()
    if "NO_TRADE" in text or "NO TRADE" in text:
        return "NO_TRADE"
    if "BUY" in text:
        return "BUY"
    if "SELL" in text:
        return "SELL"
    raise ValueError(f"Could not parse signal from text: {raw!r}")


def parse_sheet_signal_date(title_cell_value: str | None) -> str | None:
    text = (title_cell_value or "").upper().strip()
    match = re.search(r"(\d{1,2}\s+[A-Z]{3}\s+\d{4})", text)
    if not match:
        return None
    dt = datetime.strptime(match.group(1), "%d %b %Y")
    return dt.strftime("%Y-%m-%d")


class FuturesSignalReader:
    def __init__(self, creds_file: Path, sheet_id: str, tab_name: str):
        self.creds_file = creds_file
        self.sheet_id = sheet_id
        self.tab_name = tab_name

    def read(self) -> SignalRow:
        gc = gspread.service_account(filename=str(self.creds_file))
        sh = gc.open_by_key(self.sheet_id)
        ws = sh.worksheet(self.tab_name)
        raw_signal = ws.acell("A4").value
        signal = parse_signal_text(raw_signal)
        title_text = ws.acell("A1").value
        parsed_date = parse_sheet_signal_date(title_text) or today_ist()
        return SignalRow(signal=signal, signal_date=parsed_date, source_cell=raw_signal or "")


def _token_get(token_data: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = token_data.get(key)
        if value:
            return str(value)
    return None


def load_token_data(token_file: Path) -> dict[str, Any]:
    if not token_file.exists():
        raise FileNotFoundError(f"Token file not found: {token_file}")
    data = json.loads(token_file.read_text())
    if not isinstance(data, dict):
        raise ValueError("Token file must be a JSON object")
    return data


def get_access_token(token_data: dict[str, Any]) -> str:
    token = _token_get(
        token_data,
        "access_token", "accessToken", "sessionToken", "session_token", "token",
    )
    if not token:
        raise ValueError("No access token/session token found in token JSON")
    return token


def get_customer_id(token_data: dict[str, Any]) -> str | None:
    return _token_get(token_data, "customerId", "customer_id", "clientCode", "loginId", "userId")


def get_login_id(token_data: dict[str, Any]) -> str | None:
    return _token_get(token_data, "loginId", "login_id", "userId", "clientCode")


def resolve_channel_user(token_data: dict[str, Any], customer_id: str) -> str:
    env_value = os.getenv("SHAREKHAN_CHANNEL_USER")
    if env_value:
        return env_value
    login_id = get_login_id(token_data)
    if login_id:
        return login_id
    logger.warning("Falling back to customerId for channelUser.")
    return customer_id


def parse_expiry_for_order(expiry_value: Any) -> str:
    text = str(expiry_value)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            dt = datetime.strptime(text[:10], fmt)
            return dt.strftime("%d/%m/%Y")
        except Exception:
            continue
    raise ValueError(f"Unsupported expiry format: {expiry_value}")


def load_latest_master(master_cache_dir: Path) -> list[dict[str, Any]]:
    files = sorted(master_cache_dir.glob("sharekhan_master_NF_*.json"), reverse=True)
    if not files:
        raise FileNotFoundError(f"No NF master cache found in {master_cache_dir}")
    data = json.loads(files[0].read_text())
    if isinstance(data, dict):
        for key in ("data", "records", "master", "items"):
            val = data.get(key)
            if isinstance(val, list):
                return val
    if isinstance(data, list):
        return data
    raise ValueError("Master cache format unsupported")


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(str(value).strip()))
    except Exception:
        return default


def extract_last_price_from_tick(tick_data: dict[str, Any]) -> float | None:
    candidate_keys = (
        'lastTradedPrice', 'last_traded_price', 'ltp', 'LTP',
        'price', 'lastPrice', 'last_rate', 'rate', 'close',
    )
    for key in candidate_keys:
        value = tick_data.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except Exception:
            continue
    for nested_key in ('data', 'tick', 'payload', 'message'):
        nested_value = tick_data.get(nested_key)
        if isinstance(nested_value, dict):
            price = extract_last_price_from_tick(nested_value)
            if price is not None:
                return price
    return None


def get_option_latest_price(access_token: str, trading_symbol: str, scrip_code: int, timeout_seconds: int = 5) -> float | None:
    # Fetch latest traded price for an option scrip via WebSocket.
    try:
        connector = SharekhanConnector(session_token=access_token)
        tick_data = connector.get_first_tick([str(scrip_code)], timeout=timeout_seconds)
        latest_price = extract_last_price_from_tick(tick_data)
        if latest_price is None:
            logger.warning("Could not extract latest price for scrip %s (%s)", scrip_code, trading_symbol)
            return None
        logger.info("Latest option price for %s (scrip %s): %s", trading_symbol, scrip_code, latest_price)
        return float(latest_price)
    except Exception as exc:
        logger.warning("Failed to get latest price for scrip %s (%s): %s", scrip_code, trading_symbol, exc)
        return None


def resolve_live_nifty_underlying(master_rows: list[dict[str, Any]]) -> UnderlyingInstrument:
    env_symbol = os.getenv('NIFTY_LIVE_SYMBOL', '').strip().upper()
    exact_symbols = [s for s in (env_symbol, 'NIFTY', 'NIFTY 50', 'NIFTY50') if s]
    for row in master_rows:
        trading_symbol = str(row.get('tradingSymbol') or '').strip()
        if trading_symbol.upper() not in exact_symbols:
            continue
        if str(row.get('optionType') or '').strip():
            continue
        return UnderlyingInstrument(scrip_code=_to_int(row.get('scripCode')), trading_symbol=trading_symbol)
    fallback_symbol = os.getenv('NIFTY_LIVE_SYMBOL', 'NIFTY').strip()
    return UnderlyingInstrument(scrip_code=0, trading_symbol=fallback_symbol)


def get_live_nifty_spot_price(access_token, master_rows, timeout_seconds=10) -> float:
    underlying = resolve_live_nifty_underlying(master_rows)
    connector = SharekhanConnector(session_token=access_token)
    feed_symbol = f"NF{underlying.scrip_code}" if underlying.scrip_code > 0 else underlying.trading_symbol
    tick_data = connector.get_first_tick([feed_symbol], timeout=timeout_seconds)
    live_price = extract_last_price_from_tick(tick_data)
    if live_price is None:
        raise ValueError(f'Could not extract live Nifty price from tick: {tick_data}')
    return live_price


def extract_order_id(order_response: Any) -> str | None:
    if isinstance(order_response, dict):
        for key in ('orderId', 'order_id', 'clientOrderId', 'referenceId'):
            value = order_response.get(key)
            if value not in (None, ''):
                return str(value)
        for key in ('data', 'result', 'payload'):
            nested = order_response.get(key)
            nested_id = extract_order_id(nested)
            if nested_id:
                return nested_id
    elif isinstance(order_response, list):
        for item in order_response:
            nested_id = extract_order_id(item)
            if nested_id:
                return nested_id
    return None


def extract_order_status(order_details: Any) -> str | None:
    if isinstance(order_details, dict):
        for key in ('orderStatus', 'order_state', 'state'):
            value = order_details.get(key)
            if value not in (None, ''):
                return str(value)
        for key in ('data', 'result', 'payload'):
            nested = order_details.get(key)
            nested_status = extract_order_status(nested)
            if nested_status:
                return nested_status
        value = order_details.get('status')
        if value not in (None, ''):
            return str(value)
    elif isinstance(order_details, list):
        for item in order_details:
            nested_status = extract_order_status(item)
            if nested_status:
                return nested_status
    return None


def _flatten_records(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        records = []
        for key in ('data', 'result', 'payload', 'records', 'items', 'trades'):
            value = payload.get(key)
            if isinstance(value, list):
                records.extend(item for item in value if isinstance(item, dict))
        if records:
            return records
        return [payload]
    return []


def _extract_net_quantity(record: dict[str, Any]) -> int:
    for key in ('netQty', 'netqty', 'netQuantity', 'quantity', 'qty', 'openQty', 'openqty'):
        value = record.get(key)
        if value not in (None, ''):
            try:
                return int(float(str(value)))
            except Exception:
                continue
    buy_qty = sell_qty = None
    for key in ('buyQty', 'buyqty', 'buyQuantity'):
        value = record.get(key)
        if value not in (None, ''):
            try:
                buy_qty = int(float(str(value)))
                break
            except Exception:
                continue
    for key in ('sellQty', 'sellqty', 'sellQuantity'):
        value = record.get(key)
        if value not in (None, ''):
            try:
                sell_qty = int(float(str(value)))
                break
            except Exception:
                continue
    if buy_qty is not None or sell_qty is not None:
        return (buy_qty or 0) - (sell_qty or 0)
    return 0


def get_broker_open_quantity(connector, customer_id, instrument, access_token) -> int:
    positions_payload = connector.get_positions(customer_id=customer_id, access_token=access_token)
    records = _flatten_records(positions_payload)
    matched: list[int] = []
    for record in records:
        record_scrip = _to_int(record.get('scripCode'), default=-1)
        record_symbol = str(record.get('tradingSymbol') or '').strip().upper()
        if record_scrip == instrument.scrip_code or record_symbol == instrument.trading_symbol.upper():
            matched.append(_extract_net_quantity(record))
    if not matched:
        return 0
    return max(0, max(matched))


def select_atm_option(master_rows, spot_price, signal_side, strike_gap=STRIKE_GAP,
                       underlying="NIFTY") -> OptionInstrument:
    option_type = "CE" if signal_side == "BUY" else "PE"
    atm_strike = int(round(spot_price / strike_gap) * strike_gap)
    today = now_ist().date()
    target_underlying = underlying.upper().strip()
    candidates = []
    for row in master_rows:
        row_opt_type = str(row.get("optionType", "")).upper()
        if row_opt_type != option_type:
            continue
        row_underlying = str(row.get("tradingSymbol") or "").strip().upper()
        if row_underlying != target_underlying:
            continue
        strike = _to_int(row.get("strike"), default=-1)
        if strike <= 0:
            continue
        try:
            expiry_text = parse_expiry_for_order(row.get("expiry"))
            expiry_dt = datetime.strptime(expiry_text, "%d/%m/%Y").date()
        except Exception:
            continue
        if expiry_dt < today:
            continue
        candidates.append((datetime.combine(expiry_dt, datetime.min.time()), abs(strike - atm_strike), row))
    if not candidates:
        raise ValueError("No option candidates found in master for requested side")
    candidates.sort(key=lambda x: (x[0], x[1]))
    best = candidates[0][2]
    scrip_code = _to_int(best.get("scripCode"), default=0)
    trading_symbol = str(best.get("tradingSymbol") or "").strip()
    if scrip_code <= 0 or not trading_symbol:
        raise ValueError("Selected option instrument is missing scripCode/tradingSymbol")
    expiry = parse_expiry_for_order(best.get("expiry"))
    strike = _to_int(best.get("strike"))
    lot_size = _to_int(best.get("lotSize"), default=LOT_SIZE)
    return OptionInstrument(
        scrip_code=scrip_code, trading_symbol=trading_symbol,
        strike=strike, option_type=option_type, expiry=expiry, lot_size=lot_size,
    )


def should_live(args_live: bool) -> bool:
    if args_live:
        return True
    return os.getenv("ENABLE_LIVE_ORDERS", "0") == "1"


def build_order_params(instrument, customer_id, channel_user, rms_code,
                        quantity, transaction_type, option_price: float | None = None) -> dict[str, Any]:
    tx = transaction_type.upper()
    if tx not in {"B", "S"}:
        raise ValueError(f"Unsupported transaction_type: {transaction_type}")
    return {
        "customerId": customer_id,
        "scripCode": instrument.scrip_code,
        "tradingSymbol": instrument.trading_symbol,
        "exchange": os.getenv("SHAREKHAN_ORDER_EXCHANGE", DEFAULT_EXCHANGE),
        "transactionType": tx,
        "quantity": int(quantity),
        "disclosedQty": 0,
        "price": (f"{option_price + 1:.2f}" if option_price and option_price > 0 else "0"),
        "triggerPrice": "0",
        "rmsCode": rms_code,
        "afterHour": "N",
        "orderType": os.getenv("SHAREKHAN_ORDER_TYPE", DEFAULT_ORDER_TYPE),
        "channelUser": channel_user,
        "validity": os.getenv("SHAREKHAN_ORDER_VALIDITY", DEFAULT_VALIDITY),
        "requestType": os.getenv("SHAREKHAN_REQUEST_TYPE", DEFAULT_REQUEST_TYPE),
        "productType": os.getenv("SHAREKHAN_PRODUCT_TYPE", DEFAULT_PRODUCT_TYPE),
        "instrumentType": os.getenv("SHAREKHAN_INSTRUMENT_TYPE", DEFAULT_INSTRUMENT_TYPE),
        "strikePrice": instrument.strike,
        "optionType": instrument.option_type,
        "expiry": instrument.expiry,
    }


def append_history(state, event, details):
    history = state.setdefault("history", [])
    history.append({"timestamp": now_ist().isoformat(), "event": event, **details})
    if len(history) > 200:
        del history[:-200]


def _is_dry_run_open_position(open_position):
    if not isinstance(open_position, dict):
        return False
    response = open_position.get("entry_order_response")
    return isinstance(response, dict) and response.get("dry_run") is True


def clear_stale_dry_run_state_if_needed(state, live):
    if not live:
        return False
    open_position = state.get("open_position")
    if not _is_dry_run_open_position(open_position):
        return False
    logger.warning("Clearing stale dry-run position before live entry.")
    state["open_position"] = None
    state["last_entry_date"] = None
    append_history(state, "cleared_stale_dry_run_state", {"date": today_ist()})
    return True


def execute_entry(args, state_store, live):
    state = state_store.load()
    today = today_ist()
    if clear_stale_dry_run_state_if_needed(state, live):
        state_store.save(state)
    if state.get("last_entry_date") == today:
        logger.info("Entry already executed today ({}). Skipping.", today)
        return 0
    if state.get("open_position"):
        logger.warning("Open position already tracked. Skipping entry.")
        return 0

    reader = FuturesSignalReader(
        creds_file=Path(args.creds_file), sheet_id=args.sheet_id, tab_name=args.sheet_tab,
    )
    signal_row = reader.read()
    logger.info("Signal read: {} (raw='{}')", signal_row.signal, signal_row.source_cell)

    if signal_row.signal == "NO_TRADE":
        state["last_no_trade_date"] = today
        append_history(state, "no_trade", {"date": today, "signal_date": signal_row.signal_date})
        state_store.save(state)
        logger.info("NO_TRADE signal. Nothing to execute today.")
        return 0

    token_data = load_token_data(Path(args.token_file))
    access_token = get_access_token(token_data)
    customer_id = os.getenv("SHAREKHAN_CUSTOMER_ID") or get_customer_id(token_data)
    if not customer_id:
        raise ValueError("Missing customer id. Set SHAREKHAN_CUSTOMER_ID or include it in token file")
    channel_user = resolve_channel_user(token_data, customer_id)
    rms_code = os.getenv("SHAREKHAN_RMS_CODE", "ANY")

    master_rows = load_latest_master(Path(args.master_cache_dir))
    live_spot_price = get_live_nifty_spot_price(
        access_token, master_rows, timeout_seconds=int(os.getenv('NIFTY_LIVE_PRICE_TIMEOUT', '10')),
    )
    order_underlying = os.getenv("ORDER_UNDERLYING", "NIFTY")
    instrument = select_atm_option(master_rows, live_spot_price, signal_row.signal, underlying=order_underlying)
    lot_multiplier = int(os.getenv("ORDER_LOTS", "1"))
    order_lot_qty = instrument.lot_size
    quantity = order_lot_qty * lot_multiplier

    option_price = get_option_latest_price(access_token, instrument.trading_symbol, instrument.scrip_code, timeout_seconds=5)
    if option_price is None:
        logger.warning("Could not fetch option price for %s (scrip %s); order will use price=0", instrument.trading_symbol, instrument.scrip_code)

    order_params = build_order_params(
        instrument=instrument, customer_id=customer_id, channel_user=channel_user,
        rms_code=rms_code, quantity=quantity, transaction_type="B",
        option_price=option_price,
    )
    logger.info("Prepared entry: signal={} spot={} symbol={} strike={} qty={}",
                signal_row.signal, live_spot_price, instrument.trading_symbol, instrument.strike, quantity)

    if live:
        connector = SharekhanConnector(session_token=access_token)
        response = connector.place_market_order(
            order_params=order_params, access_token=access_token,
            api_key=os.getenv("SHAREKHAN_API_KEY", SHAREKHAN_API_KEY),
            order_url=os.getenv("SHAREKHAN_ORDER_URL", DEFAULT_ORDER_URL),
            vendor_key=os.getenv("SHAREKHAN_VENDOR_KEY"),
        )
        logger.info("Live order placed successfully.")
    else:
        response = {"dry_run": True, "order_params": order_params}
        logger.info("DRY RUN mode. No live order sent.")

    state["last_entry_date"] = today
    state["open_position"] = {
        "signal": signal_row.signal, "signal_date": signal_row.signal_date,
        "entry_date": today, "entry_order_id": extract_order_id(response),
        "instrument": {
            "scrip_code": instrument.scrip_code, "trading_symbol": instrument.trading_symbol,
            "strike": instrument.strike, "option_type": instrument.option_type,
            "expiry": instrument.expiry, "lot_size": instrument.lot_size, "order_lot_qty": order_lot_qty,
        },
        "quantity": quantity, "entry_order_response": response,
    }
    append_history(state, "entry", {
        "date": today, "signal": signal_row.signal,
        "trading_symbol": instrument.trading_symbol, "quantity": quantity, "live": live,
    })
    state_store.save(state)
    return 0


def execute_exit(args, state_store, live):
    state = state_store.load()
    open_pos = state.get("open_position")
    if not open_pos:
        logger.info("No open position in state. Nothing to exit.")
        return 0

    token_data = load_token_data(Path(args.token_file))
    access_token = get_access_token(token_data)
    customer_id = os.getenv("SHAREKHAN_CUSTOMER_ID") or get_customer_id(token_data)
    if not customer_id:
        raise ValueError("Missing customer id. Set SHAREKHAN_CUSTOMER_ID or include it in token file")
    channel_user = resolve_channel_user(token_data, customer_id)
    rms_code = os.getenv("SHAREKHAN_RMS_CODE", "ANY")

    inst = open_pos["instrument"]
    instrument = OptionInstrument(
        scrip_code=int(inst["scrip_code"]), trading_symbol=str(inst["trading_symbol"]),
        strike=int(inst["strike"]), option_type=str(inst["option_type"]),
        expiry=str(inst["expiry"]), lot_size=int(inst.get("lot_size", LOT_SIZE)),
    )
    quantity = int(open_pos["quantity"])
    entry_order_id = str(open_pos.get("entry_order_id") or "").strip()

    connector = SharekhanConnector(session_token=access_token)
    entry_order_status = None
    if entry_order_id:
        try:
            order_details = connector.get_order_details(
                exchange=os.getenv("SHAREKHAN_ORDER_EXCHANGE", DEFAULT_EXCHANGE),
                customer_id=customer_id, order_id=entry_order_id, access_token=access_token,
            )
            entry_order_status = extract_order_status(order_details)
        except Exception as exc:
            logger.warning("Could not fetch entry order details for {}: {}", entry_order_id, exc)

    broker_open_qty = get_broker_open_quantity(
        connector=connector, customer_id=customer_id, instrument=instrument, access_token=access_token,
    )
    if broker_open_qty <= 0:
        logger.warning("Broker shows no open qty for {}. Skipping exit.", instrument.trading_symbol)
        today = today_ist()
        append_history(state, "exit_skipped_broker_flat", {
            "date": today, "trading_symbol": instrument.trading_symbol,
            "entry_order_id": entry_order_id or None, "entry_order_status": entry_order_status,
        })
        state["open_position"] = None
        state["last_exit_date"] = today
        state["last_exit_response"] = {
            "skipped": True, "reason": "broker_flat_or_manually_closed",
            "entry_order_status": entry_order_status,
        }
        state_store.save(state)
        return 0

    if broker_open_qty < quantity:
        logger.warning("Broker open qty {} < tracked qty {}. Reducing.", broker_open_qty, quantity)
        quantity = broker_open_qty

    option_price = get_option_latest_price(access_token, instrument.trading_symbol, instrument.scrip_code, timeout_seconds=5)
    if option_price is None:
        logger.warning("Could not fetch option price for %s (scrip %s); order will use price=0", instrument.trading_symbol, instrument.scrip_code)

    order_params = build_order_params(
        instrument=instrument, customer_id=customer_id, channel_user=channel_user,
        rms_code=rms_code, quantity=quantity, transaction_type="S",
        option_price=option_price,
    )

    if live:
        connector = SharekhanConnector(session_token=access_token)
        response = connector.place_market_order(
            order_params=order_params, access_token=access_token,
            api_key=os.getenv("SHAREKHAN_API_KEY", SHAREKHAN_API_KEY),
            order_url=os.getenv("SHAREKHAN_ORDER_URL", DEFAULT_ORDER_URL),
            vendor_key=os.getenv("SHAREKHAN_VENDOR_KEY"),
        )
        logger.info("Live exit order placed successfully.")
    else:
        response = {"dry_run": True, "order_params": order_params}
        logger.info("DRY RUN mode. No live exit order sent.")

    today = today_ist()
    state["open_position"] = None
    state["last_exit_date"] = today
    append_history(state, "exit", {
        "date": today, "trading_symbol": instrument.trading_symbol,
        "quantity": quantity, "live": live,
    })
    state["last_exit_response"] = response
    state_store.save(state)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Futures signal options order executor")
    parser.add_argument("--mode", choices=["entry", "exit"], required=True)
    parser.add_argument("--live", action="store_true", help="Enable live order placement")
    parser.add_argument("--sheet-id", default=os.getenv("FUTURES_SIGNAL_SHEET_ID", DEFAULT_SHEET_ID))
    parser.add_argument("--sheet-tab", default=os.getenv("FUTURES_SIGNAL_SHEET_TAB", DEFAULT_TAB_NAME))
    parser.add_argument("--creds-file", default=os.getenv("GOOGLE_APPLICATION_CREDENTIALS", str(DEFAULT_CREDS_FILE)))
    parser.add_argument("--token-file", default=os.getenv("SHAREKHAN_TOKEN_FILE", str(DEFAULT_TOKEN_FILE)))
    parser.add_argument("--master-cache-dir", default=os.getenv("SHAREKHAN_MASTER_CACHE_DIR", str(DEFAULT_MASTER_CACHE_DIR)))
    parser.add_argument("--state-file", default=os.getenv("FUTURES_EXECUTOR_STATE_FILE", str(DEFAULT_STATE_FILE)))
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    state_store = StateStore(Path(args.state_file))
    live = should_live(args.live)
    logger.info("Executor mode={} live={}", args.mode, live)
    if args.mode == "entry":
        return execute_entry(args, state_store, live)
    return execute_exit(args, state_store, live)


if __name__ == "__main__":
    raise SystemExit(main())
