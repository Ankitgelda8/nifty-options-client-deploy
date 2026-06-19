#!/usr/bin/env python3
"""
refresh_token.py — Automated Sharekhan token refresh (no browser needed).

Logs in via Sharekhan API using credentials + TOTP, obtains request_token,
exchanges it for access_token, and caches it.
"""

import json
import sys
import os
import base64
import urllib.parse
from datetime import date, datetime

import requests as http_requests
import pyotp
from Crypto.Cipher import AES
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_script_dir = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.environ.get('APP_DIR', os.path.dirname(_script_dir))
sys.path.insert(0, APP_DIR)

from connector import config as cfg

LOGIN_ID     = os.environ.get('SK_LOGIN_ID', '')
MEMBER_PWD   = os.environ.get('SK_MEMBER_PWD', '')
TOTP_SECRET  = os.environ.get('SK_TOTP_SECRET', '')
API_KEY      = cfg.SHAREKHAN_API_KEY
SECRET_KEY   = cfg.SHAREKHAN_SECRET_KEY

BASE_URL = 'https://api.sharekhan.com'


def auto_login():
    session = http_requests.Session()
    headers = {'Content-Type': 'application/json'}

    login_payload = {
        'loginId': LOGIN_ID,
        'membershipPwd': MEMBER_PWD,
        'apiKey': API_KEY,
        'vendorKey': '',
        'userId': '',
        'versionId': '',
        'state': '12345',
        'isLoginAfterActivation': '0',
    }
    print(f'[1/3] Logging in as {LOGIN_ID}...')
    r1 = session.post(
        f'{BASE_URL}/skapi/auth/login',
        json=login_payload, headers=headers, timeout=15,
    )
    resp1 = r1.json()
    print(f'  Status: {resp1.get("statusCode")} -- {(resp1.get("responseMsg") or "")[:80]}')

    if resp1.get('statusCode') not in (100, 200, 408):
        print(f'  ERROR: Login failed -- {resp1}')
        return None

    if resp1.get('statusCode') == 408:
        url = resp1.get('responseUrl', '')
        token = _extract_request_token(url)
        if token:
            print('  Direct redirect (no 2FA), got request_token')
            return token

    request_session_id = resp1.get('requestSessionId', '')

    totp_code = pyotp.TOTP(TOTP_SECRET).now()
    print(f'[2/3] Submitting TOTP ({totp_code})...')

    otp_payload = {
        'loginId': LOGIN_ID,
        'apiKey': API_KEY,
        'vendorKey': '',
        'userId': '',
        'versionId': '',
        'state': '12345',
        'otp': '',
        'totp': totp_code,
        'validateBy': 'TOTP',
        'requestSessionId': request_session_id,
    }
    r2 = session.post(
        f'{BASE_URL}/skapi/auth/verifyOTP',
        json=otp_payload, headers=headers, timeout=15,
    )
    resp2 = r2.json()
    print(f'  Status: {resp2.get("statusCode")} -- {(resp2.get("responseMsg") or "")[:80]}')

    if resp2.get('statusCode') not in (200, 408):
        print(f'  ERROR: TOTP verification failed -- {resp2}')
        return None

    redirect_url = resp2.get('responseUrl', '')
    token = _extract_request_token(redirect_url)
    if not token:
        print(f'  ERROR: No request_token in redirect URL: {redirect_url[:200]}')
        return None

    print(f'  Got request_token ({len(token)} chars)')
    return token


def _extract_request_token(url):
    parsed = urllib.parse.urlparse(url)
    for part in parsed.query.split('&'):
        if part.startswith('request_token=') or part.startswith('requestToken='):
            return part.split('=', 1)[1]
    return None


def exchange_token(request_token):
    key = SECRET_KEY.encode('utf-8')
    iv = base64.b64decode('AAAAAAAAAAAAAAAAAAAAAA==')

    token_raw = request_token
    padding_needed = (4 - len(token_raw) % 4) % 4
    token_padded = token_raw + '=' * padding_needed
    try:
        nonce = b'\x00' * 16
        skey = AES.new(key, AES.MODE_GCM, nonce=nonce)
        ed = base64.urlsafe_b64decode(token_padded)
        decrypted = skey.decrypt_and_verify(ed[:-16], ed[-16:]).decode('utf-8')
    except Exception as e:
        print(f'  ERROR decrypting request_token: {e}')
        return False

    parts = decrypted.split('|')
    manipulated = parts[1] + '|' + parts[0]
    print(f'[3/3] Exchanging token (customer_id: {parts[1]})...')

    encryptor = Cipher(
        algorithms.AES(key), modes.GCM(iv, None, 16), default_backend()
    ).encryptor()
    ct = encryptor.update(manipulated.encode('utf-8')) + encryptor.finalize()
    enc_token = base64.b64encode(ct + encryptor.tag).decode('utf-8').rstrip('=')

    url = f'{BASE_URL}/skapi/services/access/token'
    headers = {'Content-type': 'application/json', 'api-key': API_KEY}
    payload = {'apiKey': API_KEY, 'requestToken': enc_token, 'state': 12345}
    resp = http_requests.post(
        url, data=json.dumps(payload), headers=headers, timeout=15
    ).json()

    if not isinstance(resp, dict) or not resp.get('data', {}).get('token'):
        print(f'  ERROR: {resp}')
        return False

    token = resp['data']['token']
    cust_id = str(resp['data'].get('customerId', ''))

    data = {
        'access_token': token,
        'customer_id': cust_id,
        'timestamp': datetime.now().isoformat(),
        'date': date.today().isoformat(),
    }
    cfg.SHAREKHAN_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    cfg.SHAREKHAN_TOKEN_FILE.write_text(json.dumps(data, indent=2))
    print(f'  Token saved ({len(token)} chars) -> {cfg.SHAREKHAN_TOKEN_FILE}')
    print(f'  Customer ID: {cust_id}')
    return True


def main():
    if len(sys.argv) > 1:
        request_token = sys.argv[1].strip()
        print('Manual mode: using provided request_token')
    else:
        print('=' * 60)
        print('  SHAREKHAN AUTO TOKEN REFRESH')
        print('=' * 60)
        request_token = auto_login()
        if not request_token:
            print('\nAuto-login failed.')
            sys.exit(1)

    ok = exchange_token(request_token)
    if ok:
        print('\nSUCCESS -- Token refreshed!')
    else:
        print('\nFAILED -- Token exchange error.')
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
