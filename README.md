# RS DEMO — Local crypto trading demo

An independent educational exchange-style interface with its own RS DEMO branding. It reads live public spot prices and can read balances from a Bitget demo account. It is not affiliated with Bitget. The order form is a separate local simulator and never sends orders to Bitget.

## Run

Requires Python 3.8 or newer. From this folder, run:

```powershell
py -3 server.py
```

Open [http://localhost:8000](http://localhost:8000). If `py` is unavailable, run `python server.py`.
Do not open `public/index.html` directly with a `file://` URL; the app's API routes require the local server.

The server creates `bitget_demo.sqlite3` in this folder on first start. It stores local account emails, salted password hashes (not raw passwords), demo balances, and simulated order history. Remove that specific database file while the server is stopped to reset the local demo data.

The navbar switches destinations in the same tab. Public market data first uses the local API and falls back to Bitget's public REST API, so prices, candles, and order flow can work without starting the local server when browser/network access permits. Local sign-in, portfolios, and simulated orders still require the server. Markets and Trade include a live price line that updates from Bitget's public WebSocket ticker and a candlestick view with REST candle history. SMA 20 and RSI 14 readings and an order-flow estimate (buyer- vs. seller-initiated volume across recent public spot trades) are included for education, not investment advice or order signals. If data is unavailable, the chart displays clearly labeled illustrative candles; sample data is never used for indicators or order flow. Select a cryptocurrency and timeframe above the chart to change the market.

## Local demo accounts

Use **Sign up** to create an RS DEMO app-local account, then **Log in** on later visits. New accounts start with their own simulated 10,000 USDT balance and separate order history. Passwords are stored as salted PBKDF2-HMAC-SHA256 hashes; the browser receives only an HttpOnly, SameSite session cookie. Passwords are never sent to Bitget.

This is a local demo login, not a Bitget account login. It has no email verification or password reset. The optional Bitget demo API connection is server-wide and read-only; it is not an individual user's exchange credential. The RS DEMO simulator works without these API credentials.

Signed-in users can open **Demo assets** to edit their display name, phone number, and date of birth, upload or remove a PNG/JPEG profile photo (up to 20 MB), and change their password. These profile details stay in the local SQLite database and are not sent to Bitget. Password changes require the current password and sign out other active sessions; accounts that use only a connected identity provider can set an initial password without a current one.

## Featured song

A compact music button is available at the lower-left of the site. Hover or focus it to reveal the YouTube player and volume control. Playback starts only after clicking **Play**, and the default volume is 15%. Internal page navigation keeps the player running; reloading the page or leaving the site stops it. The track can also be opened directly on YouTube. The embedded player loads YouTube's IFrame API only when the song control is opened.

## Change the site logo

The built-in RS DEMO logo is in `public/assets/rs-demo-brand.svg`. A configured site owner can upload a replacement PNG (up to 1 MB) from **Demo assets**; the image is stored in the local SQLite database and shown to all visitors. To designate the owner, set `SITE_ADMIN_EMAIL` to the owner's RS DEMO account email before starting the server:

```powershell
$env:SITE_ADMIN_EMAIL = "your-account@example.com"
py -3 server.py
```

Only the signed-in account matching this setting can upload a logo. If the setting is empty or does not match an account, the upload control stays hidden and uploads are rejected.

## Demo profit/loss and stop-losses

The portfolio shows realized P&L using average-cost accounting and open P&L using the latest available public spot price. Recent sell orders also show their realized profit or loss in USDT; buy rows have no realized P&L until the position is sold. The chart marks recent demo buys, sells, stop-losses, and take-profits when their timestamps are in the visible candle range.

Set a stop-loss or take-profit under an asset in **Demo portfolio**. Either applies to the full remaining long demo position: a stop-loss triggers at or below its price, and a take-profit at or above its price. When triggered, the local server closes the position at the next observed price and removes the other exit. Use **Close [asset] position** to close it immediately with a simulated market sell. Automatic exits are checked every 15 seconds while the server is running. These are local simulations—not exchange orders, guaranteed fills, or reliable risk-management services.

## Simulated isolated leverage

The order form offers 1x, 2x, 5x, and 10x isolated leverage for demo buys. Enter a USDT margin amount; the simulated position exposure is that amount multiplied by the selected leverage. Available balance is reduced by the margin, and closing all or part of a position returns the corresponding margin plus or minus its average-cost P&L. Existing quantity-based buy requests remain supported at 1x. Leverage magnifies losses as well as gains; when the simulated price reaches the position's liquidation price, the demo closes the full position and the allocated margin can be lost. Liquidation is a simplified educational rule, not a real exchange margin model. This feature never sends live orders.

## Connect Google, Facebook, or Apple sign-in

You can create a local demo account with a verified Google email from **Create account**. If that email already has a local account, sign in with email first, then connect Google under **Connected accounts**; accounts are never merged automatically. After email signup, use **Demo assets** from the account avatar to link Google, Facebook, or Apple for future sign-ins. Facebook and Apple sign in only after they have been linked. A Google-only account cannot disconnect its only sign-in method.

OAuth credentials are optional. Set the following in the server process environment to enable a provider; never put client secrets in browser code or commit them:

```powershell
$env:PUBLIC_BASE_URL = "http://localhost:8000"
$env:GOOGLE_CLIENT_ID = "..."
$env:GOOGLE_CLIENT_SECRET = "..."
$env:FACEBOOK_APP_ID = "..."
$env:FACEBOOK_APP_SECRET = "..."
$env:APPLE_CLIENT_ID = "..."
$env:APPLE_CLIENT_SECRET = "..."
python server.py
```

For local Google testing, HTTPS is not required: Google permits localhost redirect URIs. Open the app at `http://localhost:8000` and set `PUBLIC_BASE_URL` to the same origin. Register `http://localhost:8000/auth/oauth/google/callback` as an authorized redirect URI. For a public deployment, use an HTTPS origin and register the matching callback URL:

- Google: `https://your-public-host/auth/oauth/google/callback`
- Facebook: `https://your-public-host/auth/oauth/facebook/callback`
- Apple: `https://your-public-host/auth/oauth/apple/callback`

For Apple, `APPLE_CLIENT_ID` is the Services ID and `APPLE_CLIENT_SECRET` is a valid ES256 client-secret JWT generated using your Apple Team ID, key ID, and Sign in with Apple private key. Keep the private key offline and rotate the JWT before it expires. Apple sign-in needs the `PyJWT[crypto]` dependency from `requirements.txt`; install dependencies with `python -m pip install -r requirements.txt`.

Use the provider's development/test configuration. For public deployment, this app requires a registered HTTPS callback host; local Google testing uses Google's localhost exception. Local demo accounts remain local; no provider credentials or access tokens are stored in the browser.

## Connect a Bitget demo account (read-only)

1. Create an API key in Bitget's **demo** environment with read-only spot account permissions. Do not enable withdrawal or trading permissions.
2. Set the credentials in the same PowerShell window you will use to start the server:

   ```powershell
   $env:BITGET_API_KEY = "your-demo-api-key"
   $env:BITGET_API_SECRET = "your-demo-api-secret"
   $env:BITGET_API_PASSPHRASE = "your-api-passphrase"
   py -3 server.py
   ```

   If Python is invoked as `python`, use `python server.py` instead.

The credentials stay in the server process environment and are never sent to the browser. The server sends Bitget's demo-trading header for the private account request. Public prices are live market data. If the optional read-only account panel says it is not connected, check that the key is for the demo environment and has account-read permission, then restart the local server. Simulated RS DEMO orders do not need Bitget credentials. Never paste API secrets into chat or commit them to source control.

## API

- `GET /api/markets` — live Bitget spot prices and 24-hour market data
- `GET /api/market/candles?symbol=BTCUSDT&granularity=1H` — public spot candles for charting and indicators
- `GET /api/market/orderflow?symbol=BTCUSDT` — recent public spot trade-flow summary
- `POST /api/auth/signup` and `POST /api/auth/login` — create an app account or start a session
- `POST /api/auth/logout` and `GET /api/auth/me` — end or inspect the app session
- `GET /api/bitget/account/assets` — signed-in, read-only demo spot balances
- `GET /api/account` — signed-in user's demo balance, holdings, and recent orders
- `POST /api/orders` — signed-in user's simulated market order. Buy with margin and leverage using `{"symbol":"BTCUSDT","side":"buy","marginAmount":100,"leverage":5}`; legacy quantity-based buys work at 1x, and sells use `{"symbol":"BTCUSDT","side":"sell","quantity":0.001}`.
- `POST /api/stop-losses` and `POST /api/stop-losses/cancel` — set or remove a full-position simulated stop-loss
- `POST /api/take-profits` and `POST /api/take-profits/cancel` — set or remove a full-position simulated take-profit

The app is intended for local use only, not production or public-internet deployment. If you terminate HTTPS at a trusted reverse proxy, set `COOKIE_SECURE=1` in the server environment so session cookies require HTTPS. The Bitget connection is read-only and demo-only; no live orders are supported.
