"""
connector/sharekhan_connector.py – Sharekhan WebSocket + REST connector.
Forked from nifty_options/sharekhan_connector.py for client deployment.
All config references point to connector.config (env-var based).
"""

import json
import os
import struct
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path
from queue import Empty, Queue
from requests import HTTPError

import pandas as pd
import requests
import websocket
from loguru import logger

from connector import config as cfg
from connector.config import SHAREKHAN_API_KEY

ROOT_DIR = Path(os.environ.get("APP_DIR", Path(__file__).resolve().parent.parent))
CACHE_DIR = cfg.CACHE_DIR
TOKEN_FILE = cfg.SHAREKHAN_TOKEN_FILE


def _load_token(token_file: Path | None = None) -> dict | None:
    path = Path(token_file) if token_file else TOKEN_FILE
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except Exception as exc:
        logger.warning(f"Could not read Sharekhan token cache {path}: {exc}")
        return None
    return data if isinstance(data, dict) else None


def _extract_access_token(token_data: dict | None) -> str | None:
    if not isinstance(token_data, dict):
        return None
    for key in ('access_token', 'accessToken', 'sessionToken', 'session_token', 'token'):
        value = token_data.get(key)
        if value:
            return str(value)
    return None


def _extract_master_rows(payload) -> list[dict]:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return []
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        for key in ('data', 'Data', 'records', 'master', 'items'):
            value = payload.get(key)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
    return []


def _master_cache_file(exchange: str) -> Path:
    return CACHE_DIR / f'sharekhan_master_{exchange}_{date.today().isoformat()}.json'


def _fallback_tick_for_symbols(symbols: list[str]) -> dict | None:
    normalized = {str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()}
    if not normalized.intersection({'NIFTY', 'NIFTY50', 'NIFTY 50'}):
        return None
    ticker = cfg.YF_NIFTY
    try:
        import yfinance as yf
        history = yf.Ticker(ticker).history(period='1d', interval='1m')
        if history.empty:
            history = yf.Ticker(ticker).history(period='1d')
        if history.empty:
            return None
        last_row = history.iloc[-1]
        return {
            'ltp': float(last_row.get('Close')),
            'close': float(last_row.get('Close')),
            'open': float(last_row.get('Open', last_row.get('Close'))),
            'high': float(last_row.get('High', last_row.get('Close'))),
            'low': float(last_row.get('Low', last_row.get('Close'))),
            'source': 'yfinance_fallback',
        }
    except Exception as exc:
        logger.warning(f'Fallback Nifty spot lookup failed: {exc}')
        return None


class SharekhanClient:
    """Used by morning script for token refresh and master cache."""

    def __init__(self, access_token: str | None = None):
        self.access_token = access_token
        self.conn = None
        if access_token:
            self._connect(access_token)

    def _connect(self, access_token: str):
        from SharekhanApi.sharekhanConnect import SharekhanConnect
        self.conn = SharekhanConnect(api_key=cfg.SHAREKHAN_API_KEY, access_token=access_token)
        self.access_token = access_token
        return self.conn

    def login(self, auto_open_browser: bool = False) -> bool:
        del auto_open_browser
        cached = _load_token()
        token = _extract_access_token(cached)
        if token:
            self._connect(token)
            logger.info('Using cached Sharekhan token.')
            return True

        refresh_candidates = [
            ROOT_DIR / 'refresh_token.py',
            ROOT_DIR / 'scripts' / 'refresh_token.py',
        ]
        refresh_script = next((path for path in refresh_candidates if path.exists()), None)
        if refresh_script is None:
            logger.error('No refresh_token.py script found.')
            return False

        result = subprocess.run(
            [sys.executable, str(refresh_script)],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            logger.error('Token refresh failed: {}', result.stderr or result.stdout)
            return False

        cached = _load_token()
        token = _extract_access_token(cached)
        if not token:
            logger.error('Token refresh completed but no token was cached.')
            return False

        self._connect(token)
        return True

    def get_master(self, exchange: str = 'NF', force_refresh: bool = False) -> list[dict]:
        cache_file = _master_cache_file(exchange)
        if not force_refresh and cache_file.exists():
            try:
                rows = _extract_master_rows(json.loads(cache_file.read_text()))
            except Exception as exc:
                logger.warning(f'Could not parse master cache {cache_file}: {exc}')
                rows = []
            if rows:
                logger.info(f'Loading master from cache: {cache_file.name}')
                return rows

        if self.conn is None:
            if not self.login():
                return []

        payload = self.conn.master(exchange)
        rows = _extract_master_rows(payload)
        if rows:
            cache_file.write_text(json.dumps(rows))
            logger.info(f'Master cached: {len(rows)} instruments')
        return rows

    def get_nifty_option_scrips(
        self,
        spot: float,
        strike_range: int,
        weekly_only: bool = True,
    ) -> pd.DataFrame:
        rows = self.get_master('NF')
        if not rows:
            return pd.DataFrame()

        df = pd.DataFrame(rows)
        if df.empty or 'tradingSymbol' not in df.columns:
            return pd.DataFrame()

        symbol_series = df['tradingSymbol'].astype(str).str.upper().str.strip()
        option_col = 'optionType' if 'optionType' in df.columns else 'opt_type'
        if option_col not in df.columns:
            return pd.DataFrame()

        df = df[symbol_series.isin({'NIFTY', 'NIFTY50', 'NIFTY 50'})].copy()
        df[option_col] = df[option_col].astype(str).str.upper().str.strip()
        df = df[df[option_col].isin({'CE', 'PE'})]
        if df.empty:
            return pd.DataFrame()

        df['strike'] = pd.to_numeric(df.get('strike'), errors='coerce')
        df = df[df['strike'].notna()]
        if df.empty:
            return pd.DataFrame()

        strike_gap = cfg.STRIKE_GAP
        atm_strike = round(float(spot) / strike_gap) * strike_gap
        df = df[(df['strike'] >= atm_strike - strike_range) & (df['strike'] <= atm_strike + strike_range)].copy()
        if df.empty:
            return pd.DataFrame()

        df['expiry_dt'] = pd.to_datetime(df.get('expiry'), format='%d/%m/%Y', errors='coerce')
        df = df[df['expiry_dt'].notna()]
        if df.empty:
            return pd.DataFrame()

        if weekly_only:
            nearest_expiry = df['expiry_dt'].min()
            df = df[df['expiry_dt'] == nearest_expiry].copy()

        if 'opt_type' not in df.columns:
            df['opt_type'] = df[option_col]

        return df.sort_values(['expiry_dt', 'strike', 'opt_type']).reset_index(drop=True)


class SharekhanConnector:
    """WebSocket connector for real-time Sharekhan data + REST order placement."""

    def __init__(self, session_token: str):
        self.session_token = session_token
        self.ws = None
        self.callbacks = []
        self._running = False

    def connect(self):
        ws_url = f"wss://api.sharekhan.com/skstream?sessionToken={self.session_token}"
        self.ws = websocket.WebSocketApp(
            ws_url,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
            on_open=self._on_open,
        )
        self._running = True
        thread = threading.Thread(target=self.ws.run_forever, daemon=True)
        thread.start()
        logger.info("Sharekhan WebSocket connected.")

    def subscribe(self, symbols: list):
        if self.ws:
            payload = {'action': 'subscribe', 'symbols': symbols}
            self.ws.send(json.dumps(payload))
            logger.info(f"Subscribed to {len(symbols)} symbols.")

    def on_tick(self, callback):
        self.callbacks.append(callback)

    def disconnect(self):
        self._running = False
        if self.ws:
            self.ws.close()
            logger.info("Sharekhan WebSocket disconnected.")

    def get_first_tick(self, symbols: list[str], timeout: int = 10) -> dict:
        if not symbols:
            raise ValueError('symbols must not be empty')
        feed_symbols = self._normalize_feed_symbols(symbols)
        tick_queue: Queue = Queue(maxsize=1)
        try:
            return self._get_first_tick_via_sdk(feed_symbols, tick_queue, timeout)
        except Exception as exc:
            fallback_tick = _fallback_tick_for_symbols(symbols)
            if fallback_tick is not None:
                logger.warning(f'WebSocket tick failed for {symbols}: {exc}. Using fallback.')
                return fallback_tick
            raise

    def _normalize_feed_symbols(self, symbols: list[str]) -> list[str]:
        normalized: list[str] = []
        for symbol in symbols:
            cleaned = str(symbol).strip().upper()
            if not cleaned:
                continue
            if cleaned.startswith(('NF', 'NC', 'BS', 'MX')):
                normalized.append(cleaned)
            elif cleaned.isdigit():
                normalized.append(f'NF{cleaned}')
            else:
                normalized.append(cleaned)
        return normalized

    def _get_first_tick_via_sdk(self, feed_symbols: list[str], tick_queue: Queue, timeout: int) -> dict:
        from SharekhanApi.sharekhanWebsocket import SharekhanWebSocket
        expected_tokens = {s for s in feed_symbols if s.startswith(('NF', 'NC', 'BS', 'MX'))}
        expected_symbols = {s for s in feed_symbols if s not in expected_tokens}
        ws = SharekhanWebSocket(self.session_token)
        stop_event = threading.Event()

        def _maybe_capture(token, payload):
            trading_symbol = str(payload.get('tradingSymbol') or payload.get('symbol') or '').strip().upper()
            has_price = any(payload.get(k) not in (None, '') for k in ('ltp', 'LTP', 'last_traded_price', 'price', 'lastPrice', 'close'))
            if expected_tokens and token not in expected_tokens:
                return
            elif expected_symbols and trading_symbol not in expected_symbols:
                return
            if not has_price:
                return
            if tick_queue.empty():
                tick_queue.put(payload)
                stop_event.set()

        def _process_json_tick(message):
            exchange = str(message.get('exchangeCode') or '').strip().upper()
            scrip_code = str(message.get('scripCode') or message.get('token') or '').strip()
            token = None
            if exchange and scrip_code:
                token = f'{exchange}{scrip_code}'
            elif scrip_code:
                token = f'NF{scrip_code}' if scrip_code.isdigit() else scrip_code.upper()
            _maybe_capture(token, message)

        def _parse_binary_tick(data):
            try:
                tick_size = 28
                for i in range(len(data) // tick_size):
                    chunk = data[i * tick_size:(i + 1) * tick_size]
                    if len(chunk) < tick_size:
                        continue
                    values = struct.unpack('>iiiiiii', chunk)
                    payload = {
                        'token': f'NF{values[0]}',
                        'ltp': values[1] / 100.0,
                        'open': values[2] / 100.0,
                        'high': values[3] / 100.0,
                        'low': values[4] / 100.0,
                        'volume': values[5],
                        'oi': values[6],
                    }
                    _maybe_capture(payload['token'], payload)
                    if stop_event.is_set():
                        return
            except Exception as exc:
                logger.debug(f'Binary tick parse failed: {exc}')

        def _on_open(wsapp):
            ack = json.dumps({'action': 'subscribe', 'key': ['feed', 'ack'], 'value': [' ']})
            wsapp.send(ack)

            def _send_feed():
                time.sleep(0.5)
                if stop_event.is_set():
                    return
                wsapp.send(json.dumps({'action': 'feed', 'key': ['full'], 'value': feed_symbols}))

            threading.Thread(target=_send_feed, daemon=True).start()

        def _on_data(wsapp, data, data_type, continue_flag):
            del wsapp, continue_flag
            if stop_event.is_set():
                return
            if data_type == 2:
                _parse_binary_tick(data)
                return
            if data_type != 1:
                return
            text = data if isinstance(data, str) else data.decode('utf-8', errors='ignore')
            if not text or text.strip().lower() == 'heartbeat':
                return
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                return
            tick_data = message.get('data') if isinstance(message.get('data'), dict) else None
            if tick_data is not None:
                _process_json_tick(tick_data)
            elif isinstance(message.get('data'), list):
                for item in message['data']:
                    if isinstance(item, dict):
                        _process_json_tick(item)
                        if stop_event.is_set():
                            return
            else:
                _process_json_tick(message)

        def _on_error(wsapp, error):
            del wsapp
            logger.error(f'WebSocket error: {error}')

        def _on_close(wsapp, close_code=None, close_msg=None):
            del wsapp, close_msg
            logger.info(f'WebSocket closed: {close_code}')

        ws.on_open = _on_open
        ws.on_data = lambda wsapp, message: None
        ws.on_error = _on_error
        ws.on_close = lambda wsapp: None
        ws._on_data = _on_data
        ws._on_close = _on_close
        ws._on_error = _on_error

        worker = threading.Thread(target=ws.connect, daemon=True)
        worker.start()

        try:
            return tick_queue.get(timeout=timeout)
        except Empty as exc:
            raise TimeoutError(f'No tick received for {feed_symbols} within {timeout}s') from exc
        finally:
            stop_event.set()
            try:
                ws.close_connection()
            except Exception:
                pass

    def place_market_order(self, order_params, access_token=None, api_key=None,
                           order_url=None, timeout=30, vendor_key=None) -> dict:
        if not isinstance(order_params, dict):
            raise ValueError('order_params must be a dict')

        target_url = order_url or os.getenv('SHAREKHAN_ORDER_URL', 'https://api.sharekhan.com/skapi/services/orders')
        auth_token = access_token or self.session_token
        header_api_key = api_key or os.getenv('SHAREKHAN_API_KEY') or SHAREKHAN_API_KEY
        if not auth_token:
            raise ValueError('No access token available for order placement')
        if not header_api_key:
            raise ValueError('No Sharekhan api key available for order placement')

        payload = {k: v for k, v in order_params.items() if v is not None}
        headers = {
            'api-key': header_api_key,
            'access-token': auth_token,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'Authorization': auth_token,
        }
        if vendor_key:
            headers['vendor-key'] = vendor_key

        resp = requests.post(target_url, json=payload, headers=headers, timeout=timeout)
        try:
            resp.raise_for_status()
        except HTTPError as exc:
            logger.error('Order request failed: status={} body={}', resp.status_code, resp.text[:2000])
            raise exc
        data = resp.json()
        logger.info("Order API response received for requestType=%s", payload.get('requestType'))
        return data

    def get_positions(self, customer_id, access_token=None, api_key=None, timeout=30) -> dict:
        auth_token = access_token or self.session_token
        header_api_key = api_key or os.getenv('SHAREKHAN_API_KEY') or SHAREKHAN_API_KEY
        if not auth_token:
            raise ValueError('No access token available')
        if not header_api_key:
            raise ValueError('No Sharekhan api key available')

        url = f"https://api.sharekhan.com/skapi/services/trades/{customer_id}"
        headers = {
            'api-key': header_api_key,
            'access-token': auth_token,
            'Accept': 'application/json',
            'Authorization': auth_token,
        }
        resp = requests.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    def get_order_details(self, exchange, customer_id, order_id, access_token=None,
                          api_key=None, timeout=30) -> dict:
        auth_token = access_token or self.session_token
        header_api_key = api_key or os.getenv('SHAREKHAN_API_KEY') or SHAREKHAN_API_KEY
        if not auth_token:
            raise ValueError('No access token available')
        if not header_api_key:
            raise ValueError('No Sharekhan api key available')

        url = f"https://api.sharekhan.com/skapi/services/reports/{exchange}/{customer_id}/{order_id}"
        headers = {
            'api-key': header_api_key,
            'access-token': auth_token,
            'Accept': 'application/json',
            'Authorization': auth_token,
        }
        resp = requests.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    def _on_message(self, ws, message):
        try:
            data = json.loads(message)
            for cb in self.callbacks:
                cb(data)
        except Exception as e:
            logger.error(f"WebSocket message error: {e}")

    def _on_error(self, ws, error):
        logger.error(f"WebSocket error: {error}")

    def _on_close(self, ws, close_status_code, close_msg):
        logger.info(f"WebSocket closed: {close_status_code}")

    def _on_open(self, ws):
        logger.info("WebSocket opened.")
