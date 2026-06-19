"""
Verify that the exit path is working correctly before market close.
Loads token, builds exit order params, and reports what would happen.
No actual orders are placed.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

APP_DIR = Path(os.environ.get("APP_DIR", Path(__file__).resolve().parents[1]))
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from executor.futures_signal_order_executor import (  # noqa: E402
    OptionInstrument,
    build_order_params,
    extract_order_status,
    get_access_token,
    get_broker_open_quantity,
    get_customer_id,
    load_token_data,
    resolve_channel_user,
)
from connector.config import LOT_SIZE, SHAREKHAN_API_KEY  # noqa: E402
from connector.sharekhan_connector import SharekhanConnector  # noqa: E402
from loguru import logger  # noqa: E402

DEFAULT_TOKEN_FILE = APP_DIR / "cache" / "sharekhan_token.json"
DEFAULT_STATE_FILE = APP_DIR / "state" / "futures_signal_order_state.json"
DEFAULT_EXCHANGE = "NF"


def main():
    token_file = Path(os.getenv("SHAREKHAN_TOKEN_FILE", str(DEFAULT_TOKEN_FILE)))
    state_file = Path(os.getenv("FUTURES_EXECUTOR_STATE_FILE", str(DEFAULT_STATE_FILE)))

    if not state_file.exists():
        logger.warning("No state file found at {}.", state_file)
        return

    state = json.loads(state_file.read_text())
    open_pos = state.get("open_position")
    if not open_pos:
        logger.info("No open position. Nothing to verify.")
        return

    inst_data = open_pos["instrument"]
    instrument = OptionInstrument(
        scrip_code=int(inst_data["scrip_code"]),
        trading_symbol=str(inst_data["trading_symbol"]),
        strike=int(inst_data["strike"]),
        option_type=str(inst_data["option_type"]),
        expiry=str(inst_data["expiry"]),
        lot_size=int(inst_data.get("lot_size", LOT_SIZE)),
    )

    token_data = load_token_data(token_file)
    access_token = get_access_token(token_data)
    customer_id = os.getenv("SHAREKHAN_CUSTOMER_ID") or get_customer_id(token_data)
    channel_user = resolve_channel_user(token_data, customer_id)
    rms_code = os.getenv("SHAREKHAN_RMS_CODE", "ANY")

    connector = SharekhanConnector(session_token=access_token)
    broker_open_qty = get_broker_open_quantity(
        connector=connector,
        customer_id=customer_id,
        instrument=instrument,
        access_token=access_token,
    )

    quantity = int(open_pos["quantity"])
    order_params = build_order_params(
        instrument=instrument,
        customer_id=customer_id,
        channel_user=channel_user,
        rms_code=rms_code,
        quantity=quantity,
        transaction_type="S",
    )

    logger.info("=== Exit Verification ===")
    logger.info("Instrument: {} {} {} exp {}", instrument.trading_symbol, instrument.strike,
                instrument.option_type, instrument.expiry)
    logger.info("Tracked qty: {}  Broker open qty: {}", quantity, broker_open_qty)
    logger.info("Order params that would be sent:\n{}", json.dumps(order_params, indent=2))

    entry_order_id = str(open_pos.get("entry_order_id") or "")
    if entry_order_id:
        try:
            order_details = connector.get_order_details(
                exchange=os.getenv("SHAREKHAN_ORDER_EXCHANGE", DEFAULT_EXCHANGE),
                customer_id=customer_id,
                order_id=entry_order_id,
                access_token=access_token,
            )
            logger.info("Entry order status: {}", extract_order_status(order_details))
        except Exception as exc:
            logger.warning("Could not fetch entry order details: {}", exc)

    if broker_open_qty > 0:
        logger.info("EXIT PATH OK: Broker shows open position.")
    else:
        logger.warning("EXIT PATH ISSUE: Broker shows no open position.")


if __name__ == "__main__":
    main()
