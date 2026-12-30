import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import struct
import threading
import time
import zlib
from datetime import date
from http.cookies import CookieError, SimpleCookie
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse, urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).parent
PUBLIC = ROOT / "public"
DATABASE = ROOT / "bitget_demo.sqlite3"

MARKETS = [
    {"symbol": "BTCUSDT", "base": "BTC", "name": "Bitcoin", "color": "#f7931a"},
    {"symbol": "ETHUSDT", "base": "ETH", "name": "Ethereum", "color": "#8294ff"},
    {"symbol": "SOLUSDT", "base": "SOL", "name": "Solana", "color": "#a68cff"},
    {"symbol": "BNBUSDT", "base": "BNB", "name": "BNB", "color": "#f3ba2f"},
    {"symbol": "XRPUSDT", "base": "XRP", "name": "XRP", "color": "#607d9b"},
    {"symbol": "XAUTUSDT", "base": "XAU", "name": "Gold", "color": "#d4af37"},
]
MARKET_BY_SYMBOL = {market["symbol"]: market for market in MARKETS}
LIVE_MARKET_PRICES = {}
BITGET_API = "https://api.bitget.com"
VALID_GRANULARITIES = {"1min", "5min", "15min", "30min", "1H", "4H", "1D"}
PASSWORD_ITERATIONS = 310000
SESSION_LIFETIME = 7 * 24 * 60 * 60
MAX_SITE_LOGO_BYTES = 1024 * 1024
MAX_PROFILE_PHOTO_BYTES = 20 * 1024 * 1024
LEVERAGE_OPTIONS = (1, 2, 5, 10)
DUMMY_PASSWORD_SALT = b"bitget-demo-login-check"
DUMMY_PASSWORD_HASH = hashlib.pbkdf2_hmac(
    "sha256", b"invalid-password", DUMMY_PASSWORD_SALT, PASSWORD_ITERATIONS
)


class BitgetAPIError(Exception):
    pass


def bitget_request(path, signed=False):
    url = BITGET_API + path
    headers = {"Accept": "application/json"}
    if signed:
        key = os.environ.get("BITGET_API_KEY")
        secret = os.environ.get("BITGET_API_SECRET")
        passphrase = os.environ.get("BITGET_API_PASSPHRASE")
        if not key or not secret or not passphrase:
            raise BitgetAPIError(
                "Set BITGET_API_KEY, BITGET_API_SECRET, and BITGET_API_PASSPHRASE in the local server environment to show optional read-only Bitget demo balances. RS DEMO simulated trading works without these keys."
            )
        timestamp = str(int(time.time() * 1000))
        prehash = timestamp + "GET" + path
        signature = base64.b64encode(
            hmac.new(secret.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256).digest()
        ).decode("ascii")
        headers.update({
            "ACCESS-KEY": key,
            "ACCESS-SIGN": signature,
            "ACCESS-TIMESTAMP": timestamp,
            "ACCESS-PASSPHRASE": passphrase,
            "paptrading": "1",
        })

    request = Request(url, headers=headers, method="GET")
    try:
        with urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise BitgetAPIError("Bitget returned HTTP %s." % error.code) from error
    except URLError as error:
        raise BitgetAPIError("Could not reach Bitget. Check your internet connection.") from error
    except OSError as error:
        raise BitgetAPIError("Could not reach Bitget. Check your internet connection.") from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BitgetAPIError("Bitget returned an unreadable response.") from error

    if not isinstance(payload, dict) or payload.get("code") != "00000":
        raise BitgetAPIError(
            "Bitget rejected the request. Check the demo key, read-only permission, and account mode."
        )
    return payload.get("data")


def get_live_markets():
    rows = bitget_request("/api/v2/spot/market/tickers")
    if not isinstance(rows, list):
        raise BitgetAPIError("Bitget returned an unexpected market response.")
    by_symbol = {row.get("symbol"): row for row in rows if isinstance(row, dict)}
    markets = []
    prices = {}
    for metadata in MARKETS:
        row = by_symbol.get(metadata["symbol"])
        if row is None:
            if metadata["base"] == "XAU":
                continue
            raise BitgetAPIError("Bitget did not return the %s market." % metadata["symbol"])
        try:
            price = float(row["lastPr"])
            opened = float(row["open"])
            volume = float(row.get("usdtVolume") or row.get("quoteVolume") or 0)
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise BitgetAPIError("Bitget returned invalid data for %s." % metadata["symbol"]) from error
        if not all(math.isfinite(value) for value in (price, opened, volume)) or price <= 0 or opened <= 0:
            raise BitgetAPIError("Bitget returned invalid prices for %s." % metadata["symbol"])
        prices[metadata["symbol"]] = price
        markets.append({
            **metadata,
            "price": price,
            "change": (price - opened) / opened * 100,
            "volume": volume,
        })
    return markets, prices


def get_live_candles(symbol, granularity):
    if symbol not in MARKET_BY_SYMBOL:
        raise ValueError("Choose a supported spot market.")
    if granularity not in VALID_GRANULARITIES:
        raise ValueError("Choose a supported candle timeframe.")
    query = urlencode({"symbol": symbol, "granularity": granularity, "limit": 100})
    rows = bitget_request("/api/v2/spot/market/candles?" + query)
    if not isinstance(rows, list) or not rows:
        raise BitgetAPIError("Bitget returned no candle data for %s." % symbol)
    candles = []
    try:
        for row in rows:
            if not isinstance(row, list) or len(row) < 5:
                raise ValueError("Invalid candle shape.")
            timestamp = int(row[0])
            opened, high, low, close = (float(row[index]) for index in range(1, 5))
            if not all(math.isfinite(value) for value in (opened, high, low, close)):
                raise ValueError("Invalid candle values.")
            if min(opened, high, low, close) <= 0 or high < max(opened, close, low) or low > min(opened, close, high):
                raise ValueError("Invalid candle range.")
            candles.append({
                "time": timestamp,
                "open": opened,
                "high": high,
                "low": low,
                "close": close,
            })
    except (TypeError, ValueError, OverflowError) as error:
        raise BitgetAPIError("Bitget returned invalid candle data for %s." % symbol) from error
    candles.sort(key=lambda candle: candle["time"])
    return candles


def get_live_orderflow(symbol):
    if symbol not in MARKET_BY_SYMBOL:
        raise ValueError("Choose a supported spot market.")
    query = urlencode({"symbol": symbol, "limit": 100})
    rows = bitget_request("/api/v2/spot/market/fills?" + query)
    if not isinstance(rows, list) or not rows:
        raise BitgetAPIError("Bitget returned no recent trades for %s." % symbol)
    buy_volume = 0.0
    sell_volume = 0.0
    buy_trades = 0
    sell_trades = 0
    try:
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid trade shape.")
            price = float(row["price"])
            size = float(row["size"])
            side = row["side"]
            if not math.isfinite(price) or not math.isfinite(size) or price <= 0 or size <= 0:
                raise ValueError("Invalid trade values.")
            notional = price * size
            if not math.isfinite(notional):
                raise ValueError("Invalid trade notional.")
            if side == "buy":
                buy_volume += notional
                buy_trades += 1
            elif side == "sell":
                sell_volume += notional
                sell_trades += 1
            else:
                raise ValueError("Invalid trade side.")
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise BitgetAPIError("Bitget returned invalid recent trade data for %s." % symbol) from error
    total_volume = buy_volume + sell_volume
    if total_volume <= 0 or not math.isfinite(total_volume):
        raise BitgetAPIError("Bitget returned an empty order-flow sample for %s." % symbol)
    return {
        "symbol": symbol,
        "tradeCount": buy_trades + sell_trades,
        "buyTrades": buy_trades,
        "sellTrades": sell_trades,
        "buyVolume": buy_volume,
        "sellVolume": sell_volume,
        "buySharePercent": buy_volume / total_volume * 100,
    }


def get_bitget_assets():
    rows = bitget_request("/api/v2/spot/account/assets", signed=True)
    if not isinstance(rows, list):
        raise BitgetAPIError("Bitget returned an unexpected account response.")
    assets = []
    for row in rows:
        if not isinstance(row, dict):
            raise BitgetAPIError("Bitget returned an invalid account asset.")
        try:
            available = float(row.get("available", 0))
            frozen = float(row.get("frozen", 0))
        except (TypeError, ValueError, OverflowError) as error:
            raise BitgetAPIError("Bitget returned an invalid balance.") from error
        if not math.isfinite(available) or not math.isfinite(frozen):
            raise BitgetAPIError("Bitget returned an invalid balance.")
        assets.append({
            "coin": row.get("coin", ""),
            "available": available,
            "frozen": frozen,
            "total": available + frozen,
        })
    return assets


def connect():
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


@contextmanager
def database():
    connection = connect()
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def normalized_email(value):
    if not isinstance(value, str):
        return None
    email = value.strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^@\s]{1,64}@[^@\s.]+(?:\.[^@\s.]+)+", email):
        return None
    return email


def is_site_admin(user):
    admin_email = normalized_email(os.environ.get("SITE_ADMIN_EMAIL"))
    return user is not None and admin_email is not None and user["email"] == admin_email


def valid_site_logo_png(data):
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False

    offset = 8
    has_header = False
    has_image_data = False
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        chunk_end = offset + 12 + length
        if chunk_end > len(data):
            return False
        chunk_type = data[offset + 4:offset + 8]
        chunk_data = data[offset + 8:offset + 8 + length]
        chunk_crc = int.from_bytes(data[offset + 8 + length:chunk_end], "big")
        if zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF != chunk_crc:
            return False
        if not has_header:
            if chunk_type != b"IHDR" or length != 13:
                return False
            width, height = struct.unpack(">II", chunk_data[:8])
            if not (1 <= width <= 4096 and 1 <= height <= 4096):
                return False
            has_header = True
        elif chunk_type == b"IHDR":
            return False
        if chunk_type == b"IDAT":
            has_image_data = True
        if chunk_type == b"IEND":
            return length == 0 and has_image_data and chunk_end == len(data)
        offset = chunk_end
    return False


def valid_profile_photo(data, content_type):
    if content_type == "image/png":
        return valid_site_logo_png(data)
    if content_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
    return False


def password_digest(password, salt):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS
    )


def create_session(db, user_id):
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    expires_at = int(time.time()) + SESSION_LIFETIME
    db.execute(
        "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
        (token_hash, user_id, expires_at),
    )
    db.execute("DELETE FROM sessions WHERE expires_at <= ?", (int(time.time()),))
    return token


OAUTH_PROVIDERS = {
    "google": {
        "client_id": "GOOGLE_CLIENT_ID",
        "client_secret": "GOOGLE_CLIENT_SECRET",
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "scopes": "openid email profile",
    },
    "facebook": {
        "client_id": "FACEBOOK_APP_ID",
        "client_secret": "FACEBOOK_APP_SECRET",
        "authorize_url": "https://www.facebook.com/v23.0/dialog/oauth",
        "token_url": "https://graph.facebook.com/v23.0/oauth/access_token",
        "scopes": "email public_profile",
    },
    "apple": {
        "client_id": "APPLE_CLIENT_ID",
        "client_secret": "APPLE_CLIENT_SECRET",
        "authorize_url": "https://appleid.apple.com/auth/authorize",
        "token_url": "https://appleid.apple.com/auth/token",
        "scopes": "name email",
    },
}
OAUTH_STATE_LIFETIME = 10 * 60


def oauth_callback_url(provider):
    base_url = os.environ.get("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
    return "%s/auth/oauth/%s/callback" % (base_url, provider)


def oauth_configuration(provider):
    settings = OAUTH_PROVIDERS[provider]
    client_id = os.environ.get(settings["client_id"], "").strip()
    client_secret = os.environ.get(settings["client_secret"], "").strip()
    configured = bool(client_id and client_secret)
    return settings, client_id, client_secret, configured


def oauth_json_request(url, data=None, headers=None):
    body = None
    request_headers = {"Accept": "application/json"}
    if data is not None:
        body = urlencode(data).encode("utf-8")
        request_headers["Content-Type"] = "application/x-www-form-urlencoded"
    if headers:
        request_headers.update(headers)
    request = Request(url, data=body, headers=request_headers, method="POST" if body else "GET")
    try:
        with urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
        raise ValueError("The identity provider could not complete sign-in.") from error
    if not isinstance(payload, dict):
        raise ValueError("The identity provider returned an invalid response.")
    return payload


def oauth_profile(provider, token_payload, client_id):
    access_token = token_payload.get("access_token")
    if provider in ("google", "facebook"):
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("The identity provider did not return an access token.")
        if provider == "google":
            profile = oauth_json_request(
                "https://openidconnect.googleapis.com/v1/userinfo",
                headers={"Authorization": "Bearer " + access_token},
            )
            if profile.get("email_verified") is not True:
                raise ValueError("Verify your Google email before linking this account.")
        else:
            profile = oauth_json_request(
                "https://graph.facebook.com/me?fields=id,email",
                headers={"Authorization": "Bearer " + access_token},
            )
        subject = profile.get("sub") if provider == "google" else profile.get("id")
        email = profile.get("email")
    else:
        identity_token = token_payload.get("id_token")
        if not isinstance(identity_token, str) or not identity_token:
            raise ValueError("Apple did not return an identity token.")
        try:
            import jwt
            from jwt import PyJWKClient
        except ImportError as error:
            raise ValueError("Apple sign-in needs the PyJWT crypto dependency; install requirements.txt.") from error
        try:
            signing_key = PyJWKClient("https://appleid.apple.com/auth/keys").get_signing_key_from_jwt(identity_token)
            profile = jwt.decode(
                identity_token,
                signing_key.key,
                algorithms=["RS256"],
                audience=client_id,
                issuer="https://appleid.apple.com",
            )
        except (jwt.PyJWTError, jwt.PyJWKClientError, URLError, TimeoutError, OSError) as error:
            raise ValueError("Apple returned an invalid identity token.") from error
        subject = profile.get("sub")
        email = profile.get("email")
    if not isinstance(subject, str) or not subject or len(subject) > 255:
        raise ValueError("The identity provider returned an invalid account identifier.")
    return subject, normalized_email(email) if isinstance(email, str) else None


def initialize_database():
    with database() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                password_salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                password_enabled INTEGER NOT NULL DEFAULT 1,
                display_name TEXT NOT NULL DEFAULT '',
                phone_number TEXT NOT NULL DEFAULT '',
                date_of_birth TEXT NOT NULL DEFAULT '',
                profile_photo BLOB,
                profile_photo_mime TEXT,
                usdt_balance REAL NOT NULL DEFAULT 10000,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS sessions_expiry_idx ON sessions (expires_at);
            CREATE TABLE IF NOT EXISTS linked_identities (
                provider TEXT NOT NULL,
                subject TEXT NOT NULL,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                linked_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                PRIMARY KEY (provider, subject),
                UNIQUE (user_id, provider)
            );
            CREATE TABLE IF NOT EXISTS oauth_states (
                state_hash TEXT PRIMARY KEY,
                browser_hash TEXT NOT NULL,
                provider TEXT NOT NULL,
                mode TEXT NOT NULL CHECK (mode IN ('link', 'login')),
                create_account INTEGER NOT NULL DEFAULT 0,
                user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS oauth_states_expiry_idx ON oauth_states (expires_at);
            CREATE TABLE IF NOT EXISTS site_branding (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                logo_png BLOB NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );
            CREATE TABLE IF NOT EXISTS account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                usdt_balance REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                symbol TEXT NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
                quantity REAL NOT NULL CHECK (quantity > 0),
                price REAL NOT NULL,
                execution_type TEXT NOT NULL DEFAULT 'market',
                leverage REAL NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );
            CREATE TABLE IF NOT EXISTS stop_losses (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                symbol TEXT NOT NULL,
                trigger_price REAL NOT NULL CHECK (trigger_price > 0),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                PRIMARY KEY (user_id, symbol)
            );
            CREATE TABLE IF NOT EXISTS take_profits (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                symbol TEXT NOT NULL,
                trigger_price REAL NOT NULL CHECK (trigger_price > 0),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                PRIMARY KEY (user_id, symbol)
            );
            INSERT OR IGNORE INTO account (id, usdt_balance) VALUES (1, 10000);
            """
        )
        order_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(orders)").fetchall()
        }
        if "user_id" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN user_id INTEGER REFERENCES users(id)")
        if "execution_type" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN execution_type TEXT NOT NULL DEFAULT 'market'")
        if "leverage" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN leverage REAL NOT NULL DEFAULT 1")
        user_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(users)").fetchall()
        }
        if "password_enabled" not in user_columns:
            db.execute("ALTER TABLE users ADD COLUMN password_enabled INTEGER NOT NULL DEFAULT 1")
        for column, definition in (
            ("display_name", "TEXT NOT NULL DEFAULT ''"),
            ("phone_number", "TEXT NOT NULL DEFAULT ''"),
            ("date_of_birth", "TEXT NOT NULL DEFAULT ''"),
            ("profile_photo", "BLOB"),
            ("profile_photo_mime", "TEXT"),
        ):
            if column not in user_columns:
                db.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
        oauth_state_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(oauth_states)").fetchall()
        }
        if "browser_hash" not in oauth_state_columns:
            db.execute("ALTER TABLE oauth_states ADD COLUMN browser_hash TEXT")
        if "create_account" not in oauth_state_columns:
            db.execute("ALTER TABLE oauth_states ADD COLUMN create_account INTEGER NOT NULL DEFAULT 0")


def positions_for_user(db, user_id):
    history = db.execute(
        "SELECT id, symbol, side, quantity, price, leverage FROM orders "
        "WHERE user_id = ? ORDER BY id",
        (user_id,),
    ).fetchall()
    positions = {}
    realized_pnl = 0.0
    order_pnls = {}
    for order in history:
        position = positions.setdefault(
            order["symbol"], {"quantity": 0.0, "cost": 0.0, "margin": 0.0}
        )
        quantity = order["quantity"]
        if order["side"] == "buy":
            position["quantity"] += quantity
            position["cost"] += quantity * order["price"]
            position["margin"] += quantity * order["price"] / max(1.0, order["leverage"])
            order_pnls[order["id"]] = None
            continue
        if position["quantity"] <= 0:
            order_pnls[order["id"]] = None
            continue
        sold = min(quantity, position["quantity"])
        average_cost = position["cost"] / position["quantity"]
        order_pnl = (order["price"] - average_cost) * sold
        order_pnls[order["id"]] = order_pnl
        realized_pnl += order_pnl
        released_margin = position["margin"] * sold / position["quantity"]
        position["quantity"] -= sold
        position["cost"] = max(0.0, position["cost"] - average_cost * sold)
        position["margin"] = max(0.0, position["margin"] - released_margin)
    return positions, realized_pnl, order_pnls


def account_snapshot(db, user_id):
    account = db.execute("SELECT usdt_balance FROM users WHERE id = ?", (user_id,)).fetchone()
    if account is None:
        raise ValueError("Account not found.")
    orders = db.execute(
        "SELECT id, symbol, side, quantity, price, execution_type, leverage, created_at FROM orders "
        "WHERE user_id = ? ORDER BY id DESC LIMIT 20",
        (user_id,),
    ).fetchall()
    positions, realized_pnl, order_pnls = positions_for_user(db, user_id)

    stop_losses = {
        row["symbol"]: row["trigger_price"]
        for row in db.execute(
            "SELECT symbol, trigger_price FROM stop_losses WHERE user_id = ?", (user_id,)
        ).fetchall()
    }
    take_profits = {
        row["symbol"]: row["trigger_price"]
        for row in db.execute(
            "SELECT symbol, trigger_price FROM take_profits WHERE user_id = ?", (user_id,)
        ).fetchall()
    }
    holding_details = {}
    for symbol, position in positions.items():
        if position["quantity"] <= 0.00000001:
            continue
        average_cost = position["cost"] / position["quantity"]
        margin = position["margin"]
        effective_leverage = position["cost"] / margin if margin > 0 else 1.0
        holding_details[symbol] = {
            "quantity": position["quantity"],
            "averageCost": average_cost,
            "margin": margin,
            "leverage": effective_leverage,
            "liquidationPrice": max(0.0, average_cost - margin / position["quantity"])
            if effective_leverage > 1.000001 else None,
            "stopLossPrice": stop_losses.get(symbol),
            "takeProfitPrice": take_profits.get(symbol),
        }
    return {
        "usdtBalance": account["usdt_balance"],
        "marginUsed": sum(detail["margin"] for detail in holding_details.values()),
        "holdings": {symbol: detail["quantity"] for symbol, detail in holding_details.items()},
        "holdingDetails": holding_details,
        "realizedPnl": realized_pnl,
        "orders": [
            {**dict(row), "realizedPnl": order_pnls.get(row["id"])}
            for row in orders
        ],
    }


def process_position_exits(prices):
    triggered = []
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        exits = db.execute(
            "SELECT user_id, symbol, trigger_price, 'stop_loss' AS execution_type FROM stop_losses "
            "UNION ALL "
            "SELECT user_id, symbol, trigger_price, 'take_profit' AS execution_type FROM take_profits"
        ).fetchall()
        exits_by_position = {}
        for position_exit in exits:
            key = (position_exit["user_id"], position_exit["symbol"])
            exits_by_position.setdefault(key, []).append(position_exit)

        active_positions = set()
        users = db.execute("SELECT DISTINCT user_id FROM orders WHERE user_id IS NOT NULL").fetchall()
        for user_row in users:
            user_id = user_row["user_id"]
            positions, _, _ = positions_for_user(db, user_id)
            for symbol, position in positions.items():
                quantity = position["quantity"]
                if quantity <= 0.00000001:
                    continue
                key = (user_id, symbol)
                active_positions.add(key)
                price = prices.get(symbol)
                if price is None:
                    continue

                average_cost = position["cost"] / quantity
                margin = position["margin"]
                effective_leverage = position["cost"] / margin if margin > 0 else 1.0
                liquidation_price = max(0.0, average_cost - margin / quantity)
                execution_type = None
                execution_price = price
                if effective_leverage > 1.000001 and price <= liquidation_price:
                    execution_type = "liquidation"
                    execution_price = liquidation_price
                else:
                    for position_exit in exits_by_position.get(key, []):
                        if (
                            position_exit["execution_type"] == "stop_loss"
                            and price <= position_exit["trigger_price"]
                        ) or (
                            position_exit["execution_type"] == "take_profit"
                            and price >= position_exit["trigger_price"]
                        ):
                            execution_type = position_exit["execution_type"]
                            break
                if execution_type is None:
                    continue

                realized_pnl = (execution_price - average_cost) * quantity
                returned_margin = max(0.0, margin + realized_pnl)
                db.execute(
                    "UPDATE users SET usdt_balance = usdt_balance + ? WHERE id = ?",
                    (returned_margin, user_id),
                )
                db.execute(
                    "INSERT INTO orders (user_id, symbol, side, quantity, price, execution_type, leverage) "
                    "VALUES (?, ?, 'sell', ?, ?, ?, ?)",
                    (
                        user_id,
                        symbol,
                        quantity,
                        execution_price,
                        execution_type,
                        effective_leverage,
                    ),
                )
                for table in ("stop_losses", "take_profits"):
                    db.execute(
                        "DELETE FROM %s WHERE user_id = ? AND symbol = ?" % table,
                        (user_id, symbol),
                    )
                triggered.append({
                    "userId": user_id,
                    "symbol": symbol,
                    "executionType": execution_type,
                })

        for user_id, symbol in exits_by_position:
            if (user_id, symbol) not in active_positions:
                for table in ("stop_losses", "take_profits"):
                    db.execute(
                        "DELETE FROM %s WHERE user_id = ? AND symbol = ?" % table,
                        (user_id, symbol),
                    )
    return triggered


def monitor_position_exits():
    global LIVE_MARKET_PRICES
    while True:
        try:
            with database() as db:
                active = db.execute(
                    "SELECT 1 FROM stop_losses UNION ALL SELECT 1 FROM take_profits LIMIT 1"
                ).fetchone()
                if active is None:
                    active = db.execute(
                        "SELECT 1 FROM orders GROUP BY user_id, symbol "
                        "HAVING SUM(CASE WHEN side = 'buy' THEN quantity ELSE -quantity END) > 0.00000001 "
                        "AND MAX(CASE WHEN side = 'buy' THEN leverage ELSE 1 END) > 1 LIMIT 1"
                    ).fetchone()
            if active:
                _, prices = get_live_markets()
                LIVE_MARKET_PRICES = prices
                process_position_exits(prices)
        except (BitgetAPIError, sqlite3.Error) as error:
            print("Position-exit monitor could not check live prices: %s" % error)
        time.sleep(15)


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, payload, headers=None):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def send_image(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def has_same_origin(self):
        origin = self.headers.get("Origin")
        if not origin:
            return False
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        return parsed.scheme in ("http", "https") and parsed.netloc == self.headers.get("Host")

    def current_user(self, db):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        session_cookie = cookie.get("session")
        if session_cookie is None:
            return None
        token_hash = hashlib.sha256(session_cookie.value.encode("utf-8")).hexdigest()
        return db.execute(
            "SELECT users.id, users.email FROM sessions "
            "JOIN users ON users.id = sessions.user_id "
            "WHERE sessions.token_hash = ? AND sessions.expires_at > ?",
            (token_hash, int(time.time())),
        ).fetchone()

    def session_cookie(self, token, max_age):
        secure = "; Secure" if os.environ.get("COOKIE_SECURE") == "1" else ""
        return "session=%s; Path=/; Max-Age=%s; HttpOnly; SameSite=Strict%s" % (
            token,
            max_age,
            secure,
        )

    def redirect(self, location, cookie=None):
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        if cookie:
            cookies = cookie if isinstance(cookie, (list, tuple)) else [cookie]
            for value in cookies:
                self.send_header("Set-Cookie", value)
        self.end_headers()

    def oauth_flow_cookie(self, provider, token, max_age):
        secure = provider == "apple" or os.environ.get("COOKIE_SECURE") == "1"
        same_site = "None" if secure else "Lax"
        secure_attribute = "; Secure" if secure else ""
        return "oauth_flow_%s=%s; Path=/auth/oauth/%s; Max-Age=%s; HttpOnly; SameSite=%s%s" % (
            provider,
            token,
            provider,
            max_age,
            same_site,
            secure_attribute,
        )

    def clear_oauth_flow_cookie(self, provider):
        return self.oauth_flow_cookie(provider, "", 0)

    def oauth_result_url(self, result, provider):
        return "/index.html?page=%s&oauth=%s&provider=%s" % (
            "assets" if result in ("linked", "unlinked") else "login",
            result,
            provider,
        )

    def oauth_start(self, provider, query):
        requested_mode = query.get("mode", ["login"])[0]
        if provider not in OAUTH_PROVIDERS or requested_mode not in ("login", "link", "signup"):
            self.send_error(404)
            return
        if requested_mode == "signup" and provider != "google":
            self.redirect(self.oauth_result_url("not_supported", provider))
            return
        create_account = requested_mode == "signup"
        mode = "link" if requested_mode == "link" else "login"
        settings, client_id, _, configured = oauth_configuration(provider)
        if not configured:
            self.redirect(self.oauth_result_url("not_configured", provider))
            return
        user_id = None
        if mode == "link":
            with database() as db:
                user = self.current_user(db)
            if user is None:
                self.redirect("/index.html?page=login&oauth=sign_in_required")
                return
            user_id = user["id"]
        state = secrets.token_urlsafe(32)
        browser_token = secrets.token_urlsafe(32)
        state_hash = hashlib.sha256(state.encode("ascii")).hexdigest()
        browser_hash = hashlib.sha256(browser_token.encode("ascii")).hexdigest()
        with database() as db:
            db.execute(
                "INSERT INTO oauth_states "
                "(state_hash, browser_hash, provider, mode, create_account, user_id, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    state_hash,
                    browser_hash,
                    provider,
                    mode,
                    int(create_account),
                    user_id,
                    int(time.time()) + OAUTH_STATE_LIFETIME,
                ),
            )
            db.execute("DELETE FROM oauth_states WHERE expires_at <= ?", (int(time.time()),))
        params = {
            "client_id": client_id,
            "redirect_uri": oauth_callback_url(provider),
            "response_type": "code",
            "scope": settings["scopes"],
            "state": state,
        }
        if provider == "google":
            params["include_granted_scopes"] = "true"
        elif provider == "apple":
            params["response_mode"] = "form_post"
        self.redirect(
            settings["authorize_url"] + "?" + urlencode(params),
            self.oauth_flow_cookie(provider, browser_token, OAUTH_STATE_LIFETIME),
        )

    def oauth_callback(self, provider, query):
        if provider not in OAUTH_PROVIDERS:
            self.send_error(404)
            return
        state = query.get("state", [""])[0]
        code = query.get("code", [""])[0]
        if not isinstance(state, str) or not state or len(state) > 256:
            self.redirect(self.oauth_result_url("failed", provider))
            return
        state_hash = hashlib.sha256(state.encode("ascii", errors="ignore")).hexdigest()
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except CookieError:
            cookie = SimpleCookie()
        browser_cookie = cookie.get("oauth_flow_%s" % provider)
        browser_token = browser_cookie.value if browser_cookie else ""
        browser_hash = hashlib.sha256(browser_token.encode("ascii", errors="ignore")).hexdigest()
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute(
                "SELECT provider, mode, create_account, user_id, browser_hash FROM oauth_states "
                "WHERE state_hash = ? AND expires_at > ?",
                (state_hash, int(time.time())),
            ).fetchone()
            if (
                pending is None
                or pending["provider"] != provider
                or not pending["browser_hash"]
                or not hmac.compare_digest(pending["browser_hash"], browser_hash)
            ):
                pending = None
            else:
                db.execute("DELETE FROM oauth_states WHERE state_hash = ?", (state_hash,))
        if pending is None:
            self.redirect(self.oauth_result_url("failed", provider))
            return
        if query.get("error") or not code:
            self.redirect(self.oauth_result_url("cancelled", provider), self.clear_oauth_flow_cookie(provider))
            return
        settings, client_id, client_secret, configured = oauth_configuration(provider)
        if not configured:
            self.redirect(self.oauth_result_url("not_configured", provider))
            return
        try:
            token_payload = oauth_json_request(
                settings["token_url"],
                {
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": oauth_callback_url(provider),
                },
            )
            subject, provider_email = oauth_profile(provider, token_payload, client_id)
        except ValueError as error:
            print("OAuth profile validation failed for %s: %s" % (provider, error))
            self.redirect(self.oauth_result_url("failed", provider), self.clear_oauth_flow_cookie(provider))
            return

        if pending["mode"] == "link":
            try:
                with database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    existing = db.execute(
                        "SELECT user_id FROM linked_identities WHERE provider = ? AND subject = ?",
                        (provider, subject),
                    ).fetchone()
                    if existing and existing["user_id"] != pending["user_id"]:
                        self.redirect(self.oauth_result_url("already_linked", provider), self.clear_oauth_flow_cookie(provider))
                        return
                    db.execute(
                        "INSERT INTO linked_identities (provider, subject, user_id) VALUES (?, ?, ?) "
                        "ON CONFLICT(provider, subject) DO NOTHING",
                        (provider, subject, pending["user_id"]),
                    )
                    linked = db.execute(
                        "SELECT user_id FROM linked_identities WHERE provider = ? AND subject = ?",
                        (provider, subject),
                    ).fetchone()
                    if linked is None or linked["user_id"] != pending["user_id"]:
                        self.redirect(self.oauth_result_url("already_linked", provider), self.clear_oauth_flow_cookie(provider))
                        return
                self.redirect(self.oauth_result_url("linked", provider), self.clear_oauth_flow_cookie(provider))
            except sqlite3.IntegrityError:
                self.redirect(self.oauth_result_url("already_linked", provider), self.clear_oauth_flow_cookie(provider))
            return

        if pending["create_account"]:
            if provider != "google" or not provider_email:
                self.redirect(self.oauth_result_url("failed", provider), self.clear_oauth_flow_cookie(provider))
                return
            try:
                with database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    identity = db.execute(
                        "SELECT user_id FROM linked_identities WHERE provider = ? AND subject = ?",
                        (provider, subject),
                    ).fetchone()
                    if identity:
                        token = create_session(db, identity["user_id"])
                        created = False
                    else:
                        existing_email = db.execute(
                            "SELECT id FROM users WHERE email = ?", (provider_email,)
                        ).fetchone()
                        if existing_email:
                            token = None
                            created = False
                        else:
                            salt = secrets.token_bytes(16)
                            initial_password = secrets.token_urlsafe(32)
                            password_hash = password_digest(initial_password, salt)
                            cursor = db.execute(
                                "INSERT INTO users "
                                "(email, password_salt, password_hash, password_enabled) "
                                "VALUES (?, ?, ?, 0)",
                                (provider_email, salt.hex(), password_hash.hex()),
                            )
                            user_id = cursor.lastrowid
                            db.execute(
                                "INSERT INTO linked_identities (provider, subject, user_id) VALUES (?, ?, ?)",
                                (provider, subject, user_id),
                            )
                            token = create_session(db, user_id)
                            created = True
            except sqlite3.IntegrityError:
                token = None
                created = False
            if token is None:
                self.redirect(self.oauth_result_url("email_exists", provider), self.clear_oauth_flow_cookie(provider))
                return
            destination = (
                "/index.html?page=assets&oauth=created&provider=google"
                if created else "/index.html"
            )
            self.redirect(
                destination,
                [
                    self.session_cookie(token, SESSION_LIFETIME),
                    self.clear_oauth_flow_cookie(provider),
                ],
            )
            return

        with database() as db:
            identity = db.execute(
                "SELECT user_id FROM linked_identities WHERE provider = ? AND subject = ?",
                (provider, subject),
            ).fetchone()
            if identity is None:
                self.redirect(self.oauth_result_url("not_linked", provider), self.clear_oauth_flow_cookie(provider))
                return
            token = create_session(db, identity["user_id"])
        self.redirect(
            "/index.html",
            [
                self.session_cookie(token, SESSION_LIFETIME),
                self.clear_oauth_flow_cookie(provider),
            ],
        )

    def handle_provider_status(self):
        with database() as db:
            user = self.current_user(db)
            if user is None:
                self.send_json(401, {"error": "Sign in to manage connected accounts."})
                return
            account = db.execute(
                "SELECT password_enabled FROM users WHERE id = ?", (user["id"],)
            ).fetchone()
            linked = {
                row["provider"] for row in db.execute(
                    "SELECT provider FROM linked_identities WHERE user_id = ?", (user["id"],)
                ).fetchall()
            }
        providers = []
        for provider in OAUTH_PROVIDERS:
            _, _, _, configured = oauth_configuration(provider)
            linked_provider = provider in linked
            can_disconnect = bool(account["password_enabled"]) or len(linked) > 1
            providers.append({
                "provider": provider,
                "configured": configured,
                "linked": linked_provider,
                "canDisconnect": can_disconnect,
            })
        self.send_json(200, {"providers": providers})

    def handle_site_logo(self):
        try:
            with database() as db:
                logo = db.execute(
                    "SELECT logo_png FROM site_branding WHERE id = 1"
                ).fetchone()
            if logo is not None:
                self.send_image(bytes(logo["logo_png"]), "image/png")
                return
        except sqlite3.Error:
            self.send_json(500, {"error": "Could not load the site logo."})
            return

        try:
            default_logo = (PUBLIC / "assets" / "rs-demo-brand.svg").read_bytes()
        except OSError:
            self.send_json(500, {"error": "Could not load the default site logo."})
            return
        self.send_image(default_logo, "image/svg+xml")

    def handle_site_logo_upload(self):
        with database() as db:
            user = self.current_user(db)
        if user is None:
            self.send_json(401, {"error": "Sign in to change the site logo."})
            return
        if not is_site_admin(user):
            self.send_json(403, {"error": "Only the configured site owner can change the logo."})
            return
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "image/png":
            self.send_json(415, {"error": "Upload a PNG image."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "Send a valid PNG image."})
            return
        if length <= 0:
            self.send_json(400, {"error": "Choose a PNG image to upload."})
            return
        if length > MAX_SITE_LOGO_BYTES:
            self.send_json(413, {"error": "The PNG must be 1 MB or smaller."})
            return
        image = self.rfile.read(length)
        if len(image) != length or not valid_site_logo_png(image):
            self.send_json(400, {"error": "The uploaded file is not a valid PNG image."})
            return
        try:
            with database() as db:
                db.execute(
                    "INSERT INTO site_branding (id, logo_png) VALUES (1, ?) "
                    "ON CONFLICT(id) DO UPDATE SET logo_png = excluded.logo_png, "
                    "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
                    (image,),
                )
        except sqlite3.Error:
            self.send_json(500, {"error": "Could not save the site logo."})
            return
        self.send_json(200, {"saved": True})

    def handle_position_exit_set(self, execution_type):
        table, label, comparison = {
            "stop_loss": ("stop_losses", "stop-loss", "below"),
            "take_profit": ("take_profits", "take-profit", "above"),
        }[execution_type]
        try:
            payload = self.read_json_body()
            symbol = payload.get("symbol")
            raw_price = payload.get("triggerPrice")
            if symbol not in MARKET_BY_SYMBOL or isinstance(raw_price, bool):
                self.send_json(400, {"error": "Choose a supported market and %s price." % label})
                return
            trigger_price = float(raw_price)
            if not math.isfinite(trigger_price) or trigger_price <= 0:
                self.send_json(400, {"error": "Enter a %s price greater than zero." % label})
                return
            current_price = LIVE_MARKET_PRICES.get(symbol)
            if current_price is None:
                self.send_json(503, {"error": "Wait for a live market price before setting a %s." % label})
                return
            invalid_trigger = (
                trigger_price >= current_price if comparison == "below"
                else trigger_price <= current_price
            )
            if invalid_trigger:
                self.send_json(
                    400,
                    {"error": "For a long demo position, the %s price must be %s the current price." % (
                        label, comparison,
                    )},
                )
                return
            with database() as db:
                user = self.current_user(db)
                if user is None:
                    self.send_json(401, {"error": "Sign in to set a %s." % label})
                    return
                position = db.execute(
                    "SELECT COALESCE(SUM(CASE WHEN side = 'buy' THEN quantity ELSE -quantity END), 0) "
                    "AS quantity FROM orders WHERE user_id = ? AND symbol = ?",
                    (user["id"], symbol),
                ).fetchone()
                if position["quantity"] <= 0.00000001:
                    self.send_json(400, {"error": "Buy this demo asset before setting its %s." % label})
                    return
                db.execute(
                    "INSERT INTO " + table + " (user_id, symbol, trigger_price) VALUES (?, ?, ?) "
                    "ON CONFLICT(user_id, symbol) DO UPDATE SET trigger_price = excluded.trigger_price, "
                    "created_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
                    (user["id"], symbol, trigger_price),
                )
                snapshot = account_snapshot(db, user["id"])
            self.send_json(200, snapshot)
        except OverflowError as error:
            self.send_json(413, {"error": str(error)})
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Send a valid %s price." % label})
        except sqlite3.Error:
            self.send_json(500, {"error": "Could not save this %s." % label})

    def handle_stop_loss_set(self):
        self.handle_position_exit_set("stop_loss")

    def handle_take_profit_set(self):
        self.handle_position_exit_set("take_profit")

    def handle_position_exit_cancel(self, execution_type):
        table, label, _ = {
            "stop_loss": ("stop_losses", "stop-loss", "below"),
            "take_profit": ("take_profits", "take-profit", "above"),
        }[execution_type]
        try:
            payload = self.read_json_body()
            symbol = payload.get("symbol")
            if symbol not in MARKET_BY_SYMBOL:
                self.send_json(400, {"error": "Choose a supported market."})
                return
            with database() as db:
                user = self.current_user(db)
                if user is None:
                    self.send_json(401, {"error": "Sign in to remove a %s." % label})
                    return
                db.execute(
                    "DELETE FROM %s WHERE user_id = ? AND symbol = ?" % table,
                    (user["id"], symbol),
                )
                snapshot = account_snapshot(db, user["id"])
            self.send_json(200, snapshot)
        except OverflowError as error:
            self.send_json(413, {"error": str(error)})
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Send a valid market symbol."})
        except sqlite3.Error:
            self.send_json(500, {"error": "Could not remove this %s." % label})

    def handle_stop_loss_cancel(self):
        self.handle_position_exit_cancel("stop_loss")

    def handle_take_profit_cancel(self):
        self.handle_position_exit_cancel("take_profit")

    def handle_provider_unlink(self):
        try:
            payload = self.read_json_body()
            provider = payload.get("provider")
            if provider not in OAUTH_PROVIDERS:
                self.send_json(400, {"error": "Choose a supported sign-in provider."})
                return
            with database() as db:
                user = self.current_user(db)
                if user is None:
                    self.send_json(401, {"error": "Sign in to manage connected accounts."})
                    return
                account = db.execute(
                    "SELECT password_enabled FROM users WHERE id = ?", (user["id"],)
                ).fetchone()
                linked_count = db.execute(
                    "SELECT COUNT(*) FROM linked_identities WHERE user_id = ?", (user["id"],)
                ).fetchone()[0]
                if not account["password_enabled"] and linked_count <= 1:
                    self.send_json(409, {"error": "Connect another sign-in method before disconnecting this one."})
                    return
                db.execute(
                    "DELETE FROM linked_identities WHERE user_id = ? AND provider = ?",
                    (user["id"], provider),
                )
            self.send_json(200, {"provider": provider, "linked": False})
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Send a valid provider name."})

    def read_json_body(self, max_length=4096):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            raise ValueError("Send a request body.")
        if length > max_length:
            raise OverflowError("Request is too large.")
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError("Send a JSON object.")
        return payload

    def handle_signup(self):
        try:
            payload = self.read_json_body()
            email = normalized_email(payload.get("email"))
            password = payload.get("password")
            if not email:
                self.send_json(400, {"error": "Enter a valid email address."})
                return
            if not isinstance(password, str) or not 12 <= len(password) <= 128:
                self.send_json(400, {"error": "Password must be between 12 and 128 characters."})
                return

            salt = secrets.token_bytes(16)
            password_hash = password_digest(password, salt)
            with database() as db:
                cursor = db.execute(
                    "INSERT INTO users (email, password_salt, password_hash) VALUES (?, ?, ?)",
                    (email, salt.hex(), password_hash.hex()),
                )
                token = create_session(db, cursor.lastrowid)
            self.send_json(
                201,
                {"authenticated": True, "email": email},
                {"Set-Cookie": self.session_cookie(token, SESSION_LIFETIME)},
            )
        except OverflowError as error:
            self.send_json(413, {"error": str(error)})
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Send valid sign-up details."})
        except sqlite3.IntegrityError:
            self.send_json(409, {"error": "An account with this email already exists."})
        except sqlite3.Error:
            self.send_json(500, {"error": "Could not create your account."})

    def handle_login(self):
        try:
            payload = self.read_json_body()
            email = normalized_email(payload.get("email"))
            password = payload.get("password")
            if not email or not isinstance(password, str) or len(password) > 128:
                self.send_json(401, {"error": "Invalid email or password."})
                return
            with database() as db:
                user = db.execute(
                    "SELECT id, email, password_salt, password_hash, password_enabled "
                    "FROM users WHERE email = ?",
                    (email,),
                ).fetchone()
                salt = bytes.fromhex(user["password_salt"]) if user else DUMMY_PASSWORD_SALT
                expected_hash = bytes.fromhex(user["password_hash"]) if user else DUMMY_PASSWORD_HASH
                submitted_hash = password_digest(password, salt)
                if (
                    user is None
                    or not user["password_enabled"]
                    or not hmac.compare_digest(submitted_hash, expected_hash)
                ):
                    self.send_json(401, {"error": "Invalid email or password."})
                    return
                token = create_session(db, user["id"])
            self.send_json(
                200,
                {"authenticated": True, "email": email},
                {"Set-Cookie": self.session_cookie(token, SESSION_LIFETIME)},
            )
        except OverflowError as error:
            self.send_json(413, {"error": str(error)})
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Send valid login details."})
        except sqlite3.Error:
            self.send_json(500, {"error": "Could not sign you in."})

    def handle_logout(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except CookieError:
            cookie = SimpleCookie()
        session_cookie = cookie.get("session")
        if session_cookie:
            token_hash = hashlib.sha256(session_cookie.value.encode("utf-8")).hexdigest()
            with database() as db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        self.send_json(
            200,
            {"authenticated": False},
            {"Set-Cookie": self.session_cookie("", 0)},
        )

    def handle_auth_me(self):
        with database() as db:
            user = self.current_user(db)
            profile = None
            if user is not None:
                profile = db.execute(
                    "SELECT display_name, phone_number, date_of_birth, password_enabled, "
                    "profile_photo FROM users WHERE id = ?",
                    (user["id"],),
                ).fetchone()
        self.send_json(
            200,
            {
                "authenticated": bool(user),
                "email": user["email"] if user else None,
                "siteAdmin": is_site_admin(user),
                "displayName": profile["display_name"] if profile else "",
                "phoneNumber": profile["phone_number"] if profile else "",
                "dateOfBirth": profile["date_of_birth"] if profile else "",
                "passwordEnabled": bool(profile["password_enabled"]) if profile else False,
                "hasProfilePhoto": bool(profile and profile["profile_photo"] is not None),
            },
        )

    def handle_account_profile(self):
        try:
            payload = self.read_json_body()
            display_name = payload.get("displayName")
            phone_number = payload.get("phoneNumber")
            date_of_birth = payload.get("dateOfBirth")
            if not all(isinstance(value, str) for value in (display_name, phone_number, date_of_birth)):
                self.send_json(400, {"error": "Enter valid profile details."})
                return
            display_name = display_name.strip()
            phone_number = phone_number.strip()
            date_of_birth = date_of_birth.strip()
            if len(display_name) > 80 or any(ord(character) < 32 for character in display_name):
                self.send_json(400, {"error": "Your name must be 80 characters or fewer."})
                return
            if len(phone_number) > 32 or not re.fullmatch(r"[+()0-9 .-]*", phone_number):
                self.send_json(400, {"error": "Enter a valid phone number."})
                return
            if date_of_birth:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_of_birth):
                    self.send_json(400, {"error": "Enter a valid date of birth."})
                    return
                try:
                    birth_date = date.fromisoformat(date_of_birth)
                except ValueError:
                    self.send_json(400, {"error": "Enter a valid date of birth."})
                    return
                if birth_date > date.today() or birth_date.year < 1900:
                    self.send_json(400, {"error": "Date of birth must be between 1900 and today."})
                    return

            with database() as db:
                user = self.current_user(db)
                if user is None:
                    self.send_json(401, {"error": "Sign in to update your profile."})
                    return
                db.execute(
                    "UPDATE users SET display_name = ?, phone_number = ?, date_of_birth = ? "
                    "WHERE id = ?",
                    (display_name, phone_number, date_of_birth, user["id"]),
                )
            self.send_json(
                200,
                {
                    "displayName": display_name,
                    "phoneNumber": phone_number,
                    "dateOfBirth": date_of_birth,
                },
            )
        except OverflowError as error:
            self.send_json(413, {"error": str(error)})
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Send valid profile details."})
        except sqlite3.Error:
            self.send_json(500, {"error": "Could not save your profile."})

    def handle_account_password(self):
        try:
            payload = self.read_json_body()
            current_password = payload.get("currentPassword", "")
            new_password = payload.get("newPassword")
            if not isinstance(current_password, str) or not isinstance(new_password, str):
                self.send_json(400, {"error": "Enter valid password details."})
                return
            if not 12 <= len(new_password) <= 128:
                self.send_json(400, {"error": "New password must be between 12 and 128 characters."})
                return

            with database() as db:
                user = self.current_user(db)
                if user is None:
                    self.send_json(401, {"error": "Sign in to change your password."})
                    return
                account = db.execute(
                    "SELECT password_salt, password_hash, password_enabled FROM users WHERE id = ?",
                    (user["id"],),
                ).fetchone()
                if account["password_enabled"]:
                    if not current_password or len(current_password) > 128:
                        self.send_json(400, {"error": "Enter your current password."})
                        return
                    current_salt = bytes.fromhex(account["password_salt"])
                    current_hash = bytes.fromhex(account["password_hash"])
                    if not hmac.compare_digest(
                        password_digest(current_password, current_salt), current_hash
                    ):
                        self.send_json(400, {"error": "Your current password is incorrect."})
                        return
                    if hmac.compare_digest(
                        password_digest(new_password, current_salt), current_hash
                    ):
                        self.send_json(
                            400, {"error": "Choose a new password different from your current password."}
                        )
                        return

                new_salt = secrets.token_bytes(16)
                new_hash = password_digest(new_password, new_salt)
                db.execute(
                    "UPDATE users SET password_salt = ?, password_hash = ?, password_enabled = 1 "
                    "WHERE id = ?",
                    (new_salt.hex(), new_hash.hex(), user["id"]),
                )
                cookie = SimpleCookie()
                cookie.load(self.headers.get("Cookie", ""))
                session_cookie = cookie.get("session")
                if session_cookie is not None:
                    current_session_hash = hashlib.sha256(
                        session_cookie.value.encode("utf-8")
                    ).hexdigest()
                    db.execute(
                        "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                        (user["id"], current_session_hash),
                    )
            self.send_json(200, {"passwordEnabled": True})
        except OverflowError as error:
            self.send_json(413, {"error": str(error)})
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Send valid password details."})
        except sqlite3.Error:
            self.send_json(500, {"error": "Could not update your password."})

    def handle_profile_photo_upload(self):
        with database() as db:
            user = self.current_user(db)
        if user is None:
            self.send_json(401, {"error": "Sign in to update your profile photo."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "Send a valid profile photo."})
            return
        if length <= 0:
            self.send_json(400, {"error": "Choose a profile photo to upload."})
            return
        if length > MAX_PROFILE_PHOTO_BYTES:
            self.send_json(413, {"error": "Profile photos must be 20 MB or smaller."})
            return
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type not in ("image/png", "image/jpeg"):
            self.send_json(415, {"error": "Choose a PNG or JPEG profile photo."})
            return
        image = self.rfile.read(length)
        if len(image) != length or not valid_profile_photo(image, content_type):
            self.send_json(400, {"error": "The selected profile photo is not a valid image."})
            return
        try:
            with database() as db:
                db.execute(
                    "UPDATE users SET profile_photo = ?, profile_photo_mime = ? WHERE id = ?",
                    (image, content_type, user["id"]),
                )
            self.send_json(200, {"hasProfilePhoto": True})
        except sqlite3.Error:
            self.send_json(500, {"error": "Could not save your profile photo."})

    def handle_profile_photo_remove(self):
        with database() as db:
            user = self.current_user(db)
            if user is None:
                self.send_json(401, {"error": "Sign in to update your profile photo."})
                return
            db.execute(
                "UPDATE users SET profile_photo = NULL, profile_photo_mime = NULL WHERE id = ?",
                (user["id"],),
            )
        self.send_json(200, {"hasProfilePhoto": False})

    def serve_file(self, path):
        try:
            body = path.read_bytes()
        except FileNotFoundError:
            self.send_error(404)
            return
        content_types = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
        }
        self.send_response(200)
        self.send_header("Content-Type", content_types.get(path.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        if path.startswith("/auth/oauth/"):
            parts = path.strip("/").split("/")
            if len(parts) != 4 or parts[0:2] != ["auth", "oauth"]:
                self.send_error(404)
            elif parts[3] == "start":
                self.oauth_start(parts[2], parse_qs(parsed_url.query))
            elif parts[3] == "callback":
                self.oauth_callback(parts[2], parse_qs(parsed_url.query))
            else:
                self.send_error(404)
        elif path == "/api/branding/logo":
            self.handle_site_logo()
        elif path == "/api/auth/providers":
            self.handle_provider_status()
        elif path == "/api/auth/me":
            self.handle_auth_me()
        elif path == "/api/account/profile-photo":
            with database() as db:
                user = self.current_user(db)
                photo = None
                if user is not None:
                    photo = db.execute(
                        "SELECT profile_photo, profile_photo_mime FROM users WHERE id = ?",
                        (user["id"],),
                    ).fetchone()
            if user is None:
                self.send_json(401, {"error": "Sign in to view your profile photo."})
            elif photo is None or photo["profile_photo"] is None:
                self.send_json(404, {"error": "No profile photo has been uploaded."})
            else:
                self.send_image(bytes(photo["profile_photo"]), photo["profile_photo_mime"])
        elif path == "/api/markets":
            try:
                markets, prices = get_live_markets()
                global LIVE_MARKET_PRICES
                LIVE_MARKET_PRICES = prices
                process_position_exits(prices)
                self.send_json(200, {"markets": markets})
            except BitgetAPIError as error:
                self.send_json(502, {"error": str(error)})
            except sqlite3.Error:
                self.send_json(500, {"error": "Could not process demo position exits."})
        elif path == "/api/market/candles":
            params = parse_qs(parsed_url.query)
            symbol = params.get("symbol", ["BTCUSDT"])[0]
            granularity = params.get("granularity", ["1H"])[0]
            try:
                candles = get_live_candles(symbol, granularity)
                self.send_json(200, {"symbol": symbol, "granularity": granularity, "candles": candles})
            except ValueError as error:
                self.send_json(400, {"error": str(error)})
            except BitgetAPIError as error:
                self.send_json(502, {"error": str(error)})
        elif path == "/api/market/orderflow":
            params = parse_qs(parsed_url.query)
            symbol = params.get("symbol", ["BTCUSDT"])[0]
            try:
                orderflow = get_live_orderflow(symbol)
                self.send_json(200, orderflow)
            except ValueError as error:
                self.send_json(400, {"error": str(error)})
            except BitgetAPIError as error:
                self.send_json(502, {"error": str(error)})
        elif path == "/api/bitget/account/assets":
            with database() as db:
                if self.current_user(db) is None:
                    self.send_json(401, {"error": "Sign in to view account balances."})
                    return
            try:
                self.send_json(200, {"environment": "demo", "assets": get_bitget_assets()})
            except BitgetAPIError as error:
                status = 503 if "Set BITGET_API_KEY" in str(error) else 502
                self.send_json(status, {"error": str(error)})
        elif path == "/api/account":
            with database() as db:
                user = self.current_user(db)
                if user is None:
                    self.send_json(401, {"error": "Sign in to view your demo portfolio."})
                    return
                self.send_json(200, account_snapshot(db, user["id"]))
        elif path == "/" or path == "/index.html":
            self.serve_file(PUBLIC / "index.html")
        elif path in ("/app.js", "/styles.css"):
            self.serve_file(PUBLIC / path.lstrip("/"))
        elif path.startswith("/assets/"):
            relative_path = path[len("/assets/"):]
            asset_path = (PUBLIC / "assets" / relative_path).resolve()
            assets_dir = (PUBLIC / "assets").resolve()
            if assets_dir not in asset_path.parents:
                self.send_error(404)
            else:
                self.serve_file(asset_path)
        else:
            self.send_error(404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/auth/oauth/apple/callback":
            content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/x-www-form-urlencoded":
                self.send_error(415)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 16384:
                    self.send_error(413)
                    return
                query = parse_qs(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self.send_error(400)
                return
            self.oauth_callback("apple", query)
            return
        if path not in (
            "/api/auth/signup",
            "/api/auth/login",
            "/api/auth/logout",
            "/api/auth/providers/unlink",
            "/api/account/profile",
            "/api/account/password",
            "/api/account/profile-photo",
            "/api/account/profile-photo/remove",
            "/api/branding/logo",
            "/api/stop-losses",
            "/api/stop-losses/cancel",
            "/api/take-profits",
            "/api/take-profits/cancel",
            "/api/orders",
        ):
            self.send_json(404, {"error": "Endpoint not found."})
            return
        if not self.has_same_origin():
            self.send_json(403, {"error": "Request origin was not accepted."})
            return
        if path == "/api/auth/signup":
            self.handle_signup()
            return
        if path == "/api/auth/login":
            self.handle_login()
            return
        if path == "/api/auth/logout":
            self.handle_logout()
            return
        if path == "/api/auth/providers/unlink":
            self.handle_provider_unlink()
            return
        if path == "/api/account/profile":
            self.handle_account_profile()
            return
        if path == "/api/account/password":
            self.handle_account_password()
            return
        if path == "/api/account/profile-photo":
            self.handle_profile_photo_upload()
            return
        if path == "/api/account/profile-photo/remove":
            self.handle_profile_photo_remove()
            return
        if path == "/api/branding/logo":
            self.handle_site_logo_upload()
            return
        if path == "/api/stop-losses":
            self.handle_stop_loss_set()
            return
        if path == "/api/stop-losses/cancel":
            self.handle_stop_loss_cancel()
            return
        if path == "/api/take-profits":
            self.handle_take_profit_set()
            return
        if path == "/api/take-profits/cancel":
            self.handle_take_profit_cancel()
            return
        try:
            payload = self.read_json_body()
            symbol = payload.get("symbol")
            side = payload.get("side")
            if symbol not in MARKET_BY_SYMBOL or side not in ("buy", "sell"):
                self.send_json(400, {"error": "Choose a supported market and buy or sell."})
                return
            leverage = 1.0
            margin_amount = None
            if side == "buy" and "marginAmount" in payload:
                raw_margin = payload.get("marginAmount")
                raw_leverage = payload.get("leverage", 1)
                if isinstance(raw_margin, bool) or isinstance(raw_leverage, bool):
                    self.send_json(400, {"error": "Enter a valid margin amount and leverage."})
                    return
                margin_amount = float(raw_margin)
                leverage_value = float(raw_leverage)
                if (
                    not math.isfinite(margin_amount)
                    or not (0 < margin_amount < 1e12)
                    or not math.isfinite(leverage_value)
                    or not leverage_value.is_integer()
                    or int(leverage_value) not in LEVERAGE_OPTIONS
                ):
                    self.send_json(400, {"error": "Choose a valid margin amount and demo leverage."})
                    return
                leverage = int(leverage_value)
                quantity = None
            else:
                if side == "buy" and "leverage" in payload and payload["leverage"] != 1:
                    self.send_json(400, {"error": "Leveraged buys must include a marginAmount in USDT."})
                    return
                raw_quantity = payload.get("quantity", 0)
                quantity_error = (
                    "Enter a margin amount in USDT to buy."
                    if side == "buy" and "quantity" not in payload
                    else "Enter an asset quantity greater than zero."
                    if side == "sell"
                    else "Enter a quantity greater than zero."
                )
                if isinstance(raw_quantity, bool):
                    self.send_json(400, {"error": quantity_error})
                    return
                quantity = float(raw_quantity)
                if not math.isfinite(quantity) or not (0 < quantity < 1e12):
                    self.send_json(400, {"error": quantity_error})
                    return
            with database() as db:
                user = self.current_user(db)
            if user is None:
                self.send_json(401, {"error": "Sign in before placing demo orders."})
                return

            price = LIVE_MARKET_PRICES.get(symbol)
            if price is None:
                self.send_json(503, {"error": "Live Bitget prices are not available. Refresh markets before placing a demo order."})
                return
            if margin_amount is not None:
                quantity = margin_amount * leverage / price
                if not math.isfinite(quantity) or not (0 < quantity < 1e12):
                    self.send_json(400, {"error": "This margin amount and leverage produce an invalid position size."})
                    return
            with database() as db:
                db.execute("BEGIN IMMEDIATE")
                account = db.execute(
                    "SELECT usdt_balance FROM users WHERE id = ?", (user["id"],)
                ).fetchone()
                if account is None:
                    self.send_json(401, {"error": "Your account is no longer available. Sign in again."})
                    return
                if side == "buy":
                    margin_required = margin_amount if margin_amount is not None else price * quantity
                    if margin_required > account["usdt_balance"]:
                        self.send_json(400, {"error": "Insufficient demo USDT balance."})
                        return
                    db.execute(
                        "UPDATE users SET usdt_balance = usdt_balance - ? WHERE id = ?",
                        (margin_required, user["id"]),
                    )
                    execution_type = "market"
                else:
                    positions, _, _ = positions_for_user(db, user["id"])
                    position = positions.get(symbol, {"quantity": 0.0, "cost": 0.0, "margin": 0.0})
                    owned = position["quantity"]
                    if quantity > owned + 1e-10:
                        self.send_json(400, {"error": "Not enough of this asset in your demo portfolio."})
                        return
                    quantity = min(quantity, owned)
                    average_cost = position["cost"] / owned if owned > 0 else 0.0
                    position_margin = position["margin"]
                    effective_leverage = (
                        position["cost"] / position_margin if position_margin > 0 else 1.0
                    )
                    liquidation_price = max(
                        0.0, average_cost - position_margin / owned
                    ) if owned > 0 else 0.0
                    execution_type = "market"
                    if effective_leverage > 1.000001 and price <= liquidation_price:
                        quantity = owned
                        execution_type = "liquidation"
                        price = liquidation_price
                    released_margin = position_margin * quantity / owned
                    pnl = (price - average_cost) * quantity
                    db.execute(
                        "UPDATE users SET usdt_balance = usdt_balance + ? WHERE id = ?",
                        (max(0.0, released_margin + pnl), user["id"]),
                    )
                    if quantity >= owned - 1e-10:
                        for table in ("stop_losses", "take_profits"):
                            db.execute(
                                "DELETE FROM %s WHERE user_id = ? AND symbol = ?" % table,
                                (user["id"], symbol),
                            )
                cursor = db.execute(
                    "INSERT INTO orders (user_id, symbol, side, quantity, price, execution_type, leverage) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        user["id"],
                        symbol,
                        side,
                        quantity,
                        price,
                        execution_type,
                        leverage if side == "buy" else effective_leverage,
                    ),
                )
                order_id = cursor.lastrowid
                snapshot = account_snapshot(db, user["id"])
            self.send_json(201, {"orderId": order_id, **snapshot})
        except OverflowError as error:
            self.send_json(413, {"error": str(error)})
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Send a valid order with a numeric quantity."})
        except sqlite3.Error:
            self.send_json(500, {"error": "The demo database could not save this order."})

    def log_message(self, format, *args):
        print("%s - %s" % (self.address_string(), format % args))


if __name__ == "__main__":
    initialize_database()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    threading.Thread(target=monitor_position_exits, name="position-exit-monitor", daemon=True).start()
    print("RS DEMO running at http://%s:%s" % (host, port))
    ThreadingHTTPServer((host, port), Handler).serve_forever()
