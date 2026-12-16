# Optix-Core
Multi-asset virtual options trading terminal and analytics engine. Features real-time &amp; Black-Scholes synthetic option chains, live Greeks, automated expiry settlement/rollover, and simulated execution across Indian equities (Nifty 50), crypto (SOL), and commodities (XAUUSD).

The app's screens still use the working name **Paper Desk**. It paper-trades options and perpetual futures with live market data and virtual money:

- **Indian markets:** NIFTY, BANKNIFTY, FINNIFTY, SENSEX and all 50 Nifty 50 stocks
- **Global assets:** SOL, XAUUSD (gold), BTC and ETH
- **Expiry handling:** contracts expire at their real cutoff (15:30 IST for NSE/BSE, 08:00 UTC for crypto and gold), settle automatically at intrinsic value, and the chain rolls to the next expiry
- **Accounts:** sign-in / sign-up plus a one-click **Demo Trader** with ₹10,00,000 and $10,000 virtual capital

No API keys are needed.

## Run it

Needs Python 3.9 or newer.

```powershell
py -m pip install -r requirements.txt
py -m uvicorn server:app --port 8000
```

Then open http://localhost:8000. On Windows you can double-click `run.bat` instead, which also installs the dependencies.

The database is created on first start at `data/paperdesk.db` (SQLite, no setup). Delete that file to wipe all accounts.

Keep the default bind address (localhost only). If you expose it on a network, put it behind HTTPS and set `COOKIE_SECURE=1`.

## Tests

```powershell
py -m unittest discover -s tests -v
```

The tests run offline and cover:
- Black-Scholes pricing and Greeks
- NSE and global expiry calendars, including holiday shifts
- Expiry settlement (ITM, OTM, short positions, idempotency, expired-order cancellation)
- The chain fallbacks used when NSE or the crypto venues are down

## Environment variables

All variables are optional; see `.env.example`. Copy it to `.env` to use it.

| Variable | Default | Purpose |
|---|---|---|
| `TWELVE_DATA_API_KEY` | empty | Optional free-tier key, tried first for XAU/USD spot |
| `START_CAPITAL_INR` / `START_CAPITAL_USD` | 1000000 / 10000 | Starting capital for new accounts |
| `PAPERDESK_DB` | `data/paperdesk.db` | SQLite file location |
| `SESSION_DAYS` | 30 | How long a login lasts |
| `COOKIE_SECURE` | 0 | Set to 1 when serving over HTTPS |
| `CHAIN_TTL` / `SPOT_TTL` | 8 / 5 | Server cache, in seconds |
| `SETTLE_LOOP_SECONDS` | 30 | How often the background expiry settlement runs |
| `DISABLE_NSE` / `DISABLE_BINANCE` | 0 | Skip an upstream that is blocked on your network |
| `EXTRA_NSE_HOLIDAYS` | empty | Extra holidays (YYYY-MM-DD) for the offline expiry calendar |

## Data sources

All data comes from free, public, key-less endpoints. The browser never calls them directly: the server proxies, caches and rate-limits every call. A circuit breaker backs off from a provider that is failing.

| Instrument | Spot | Option chain | Expiries |
|---|---|---|---|
| NIFTY, BANKNIFTY, FINNIFTY, Nifty 50 stocks | Price from the NSE chain; fallback is the Yahoo Finance chart API (`^NSEI`, `RELIANCE.NS`, ...) | **NSE option-chain v3, live**, fetched through a server-side cookie session with a 10 s cache | NSE contract-info, which already includes holiday shifts |
| SENSEX | Yahoo `^BSESN` | Black-Scholes model; IV from India VIX | BSE rules (weekly Thursday) |
| SOL, BTC, ETH | Bybit index; fallbacks are Binance, then Yahoo | **Bybit options, live** (mark price, bid/ask, IV, Greeks); fallback is Deribit, then the model | Exchange listing, 08:00 UTC |
| XAUUSD | Twelve Data (only if a key is set), then Bybit XAUTUSDT index (1 oz gold token), then Yahoo COMEX `GC=F` | Black-Scholes model; IV from the CBOE Gold VIX (`^GVZ`) | Weekly and monthly Fridays, 08:00 UTC |

How the model and fallbacks work:
- **Model chains.** Prices use Black-Scholes with a volatility smile. The at-the-money IV is anchored to a live volatility index or to 3-month realised volatility. Greeks (Delta, Gamma, Theta per day, Vega per vol point) are computed for every strike. Live chains also use the model to fill illiquid strikes that have no usable quote.
- **When nothing is reachable.** The chain uses the last-known spot price saved in the database. The header badge shows **Live**, **Model** or **Stale**; hover over it to see the exact source.
- **Lot sizes.** These come from NSE's official `fo_mktlots.csv`, refreshed every 12 hours. If that file can't be fetched, the values in `app/instruments.py` are used.
- **Nifty 50 membership.** This changes at the March and September rebalances. Update the `NIFTY50` list in `app/instruments.py` when it does.

## How expiry works

1. Every position stores its contract's exact expiry timestamp (`expTs`).
2. Once that moment passes, the contract stops accepting orders. If you are viewing it, the chain switches to the next expiry with a notice, and expired dates disappear from the expiry selector.
3. The server settles the position at **intrinsic value**, using the underlying's price at the expiry timestamp:
   - Indian instruments: the Yahoo 1-minute close at 15:30 IST
   - Crypto and gold: the Bybit index at 08:00 UTC

   ITM options pay `max(0, S−K)` or `max(0, K−S)`; OTM options expire worthless. The settlement price is stored once per contract, so every position on that contract settles identically.
4. Settlement runs when you load your portfolio, whenever it is saved, and every 30 s in the background. A position therefore settles correctly even if nobody had the app open at expiry. On your next visit, a "while you were away" notice appears, and the trade shows in the journal marked as settled.

To try it, hold an option, then run this in the browser console:

```js
PF[desk].pos.forEach(p => p.expTs = Date.now() - 1000); save()
```

The position settles within a second.

## Architecture

```
server.py               FastAPI routes, login gate, CSRF origin check, background settlement loop
app/config.py           env / .env settings
app/instruments.py      indices, global assets, Nifty 50 (single source of truth for the picker)
app/market.py           unified chain/spot service, live-then-model fallback, settlement prices
app/bs.py               Black-Scholes, Greeks, smile, implied vol
app/expiry.py           NSE/BSE/global expiry calendars and exact cutoff timestamps
app/providers/          yahoo.py, nse.py (cookie session), crypto.py (Bybit / Deribit / Binance)
app/net.py              shared HTTP session, TTL cache with stale fallback, circuit breakers
app/db.py               SQLite schema: users, sessions, portfolios, settlement_prices, last_prices
app/auth.py             PBKDF2 passwords, hashed session tokens, guest accounts, login throttling
app/portfolio.py        state validation + expiry settlement
static/login.html       sign-in / sign-up / demo screen
static/index.html, app.js, app.css   trading UI
tests/test_core.py      offline unit tests
```

API endpoints:
- **Market data (public, no login):** `GET /api/instruments`, `GET /api/chain?sym=RELIANCE&expiry=2026-12-29`, `GET /api/quote?sym=SOL`, `GET /api/health`
- **Accounts:** `POST /api/auth/{signup,login,guest,logout,upgrade}`, `GET /api/auth/me`
- **Portfolio (login required):** `GET /api/portfolio`, `PUT /api/portfolio/{IN|GL}`, `POST /api/portfolio/settle`

Each account has two desks:
- **INR desk:** NSE/BSE instruments
- **USD desk:** crypto and gold

The desk switches automatically with the instrument you pick. Market and limit order matching, stop-losses and targets run in the browser, and the result is saved to your account. Expiry settlement is always done by the server.

## Limitations

- Paper fills use the quoted ask (buy) or bid (sell), or the mark price when no quote exists. Slippage, brokerage, taxes and funding fees are not modelled.
- Margin is an approximation of SPAN-style margin, not exchange-exact.
- NSE may block automated access at times. When it does, NSE names fall back to model prices, which are clearly labelled.
- Trading logic runs client-side, so this is a practice tool, not a tamper-proof competition platform.
