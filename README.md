# Optix-Core
Multi-asset virtual options trading terminal and analytics engine. Features real-time &amp; Black-Scholes synthetic option chains, live Greeks, automated expiry settlement/rollover, and simulated execution across Indian equities (Nifty 50), crypto (SOL), and commodities (XAUUSD).

The app's screens still use the working name **Paper Desk**. It paper-trades options and perpetual futures with live market data and virtual money:

- **Indian markets:** NIFTY, BANKNIFTY, FINNIFTY, SENSEX and all 50 Nifty 50 stocks
- **Global assets:** SOL, XAUUSD (gold), BTC and ETH
- **Expiry handling:** contracts expire at their real cutoff (15:30 IST for NSE/BSE indices, 15:45 for stocks, 17:30 IST for BTC and ETH, 08:00 UTC for SOL and gold), settle automatically at the exchange's official value, and the chain rolls to the next expiry
- **Accounts:** sign-up, two-step sign-in, password reset by recovery code, device list and account deletion, plus a one-click **Demo Trader** with ₹10,00,000 and $10,000 virtual capital

No API keys are needed. For Indian prices without delay, connect your own broker account: [Live Indian prices](#live-indian-prices), free with Upstox.

**New here?** The [complete manual (PDF)](docs/Paper-Desk-Manual.pdf) covers installation from an empty computer, updating, a first trade, and every screen.

**Already have it?** See [Updating](#updating).

## Using it

The app has four views, reached from the top bar (or the bottom bar on a phone):

- **Terminal:** pick an instrument (press `/`), choose an expiry, read the option chain, and build an order.
  - Select **B**/**S**, or a bid/ask price, to add a leg; or start from a strategy preset grouped by market view.
  - Strikes you are buying or selling are coloured in the chain, green and red, with a **BUY** or **SELL** tag and the number of lots. What you hold is outlined, a waiting order is dotted, and strikes outside the window are added to it.
  - Filter the presets by **Buying** or **Selling** strategies. The ticket's **Expiry** selector moves the whole strategy to another expiry.
  - The ticket shows estimated fills, capital needed, net premium, max profit/loss, breakevens, estimated margin, a payoff chart, and the payoff in plain words.
  - **Probability of profit** estimates the chance of ending with any profit at expiry, assuming the underlying moves as its at-the-money implied volatility suggests.
  - The **What if** sliders under the payoff chart change the date, price and volatility, and show the estimated P&L in that scenario.
  - The chain's **OI** view shows open interest by strike, the put-call ratio, max pain, and (for NSE) the day's change. The totals cover every listed strike.
  - The **Gamma** view estimates where option dealers' hedging would hold the price or push it: exposure by strike, flip level, call and put walls, plus skew and volatility by expiry. It assumes dealers hold the calls and are short the puts, which nobody can verify from public data.
  - Orders with more than one leg open a review before they are placed.
  - SOL, BTC, ETH and gold also have a separate **Perpetual** tab, with 2x to 50x leverage.
  - The **INR desk** / **USD desk** button jumps to the other desk and returns to the instrument you last used there.
  - The optional **Chart** panel has a few symbols per instrument and a box for any TradingView symbol. The mouse wheel scrolls the page across it; click the chart to zoom and move it instead, until the pointer leaves.
  - Below the chain: unrealised, realised and net P&L, open positions with stop-loss/target fields, pending limit orders, alerts, and recent activity.
  - **Stop-losses, targets, limit orders and alerts are checked on the server** every few seconds, so they work with the app closed, as long as the server is running. NSE and BSE ones wait for market hours.
  - **Alerts** watch an instrument's price, its implied volatility, or the desk's open P&L.
  - **More…** on a position: a trailing stop, exiting only some lots, or closing the whole strategy.
  - **Watchlist:** star an instrument to keep its price at the top of the Terminal.
  - Press `?` for keyboard shortcuts.
- **Portfolio:** balances, buying power, unrealised and realised P&L, recorded equity, positions with Greeks, and exposure by underlying.
- **Analytics:**
  - the **trade coach**: how much of your result came from price movement, time, volatility, the bid-ask gap and charges, and which habits are costing you
  - the **prediction score**: how often you won compared with the chance of profit shown when you placed each trade
  - closed-trade performance (cumulative P&L and drawdown, per-trade results, by instrument, by exit type)
  - mark-to-market equity
  - scenario analysis that reprices your open positions for price and volatility moves
- **Journal:** every closed, stopped, targeted or expiry-settled trade. **Review** explains one trade in plain words. You can search, filter, sort, add notes, and export the filtered rows to Excel.

**Risk rules** (account menu) are your own limits: the most to lose on one trade and in one day, orders a day, and a pause after a losing trade. The server refuses new trades that break them, never exits. **Lock** them and they can be tightened at once but loosened only from tomorrow; clearing the journal or resetting the desk is refused meanwhile.

**The bar at the top** stays with you on every page:
- **The box** (`/` or Ctrl K) finds instruments, pages, strategies and settings, and reads trades. `sell 25300 ce 2`, `buy banknifty atm pe` or `25300 ce 12 jan` go into the ticket for you to check; nothing is placed. An unlisted strike moves to the nearest one, and says so.
- The box shows the price whenever the page does not, and fills, stops, targets and alerts as they happen.
- **The line** under the bar is the trading day, with a dot for each trade. For crypto and gold it is the day in UTC. In the Time Machine it is the session, and you can drag it.
- **Today's result** counts trades closed today and open positions. The ring beside it fills as you use up the daily loss limit from your risk rules.
- Point at a page name for a preview of that page.
- **Animation** (account menu) is Auto, Full or Less. Auto does what the device asks for: if Windows has animation effects switched off, choose Full to see them here.

INR (NSE/BSE) and USD (crypto and gold) are separate desks with separate cash. They are never converted or added together.

## What sets it apart

Each of these can be switched off with an environment variable. Nothing stored is lost when you do.

**Time Machine** (`FEATURE_REPLAY`): practise on a past session, for example while the market is closed.
- Choose a day and a time, trade, and let the clock run at 1, 5 or 15 minutes a second. Stops, targets and limit orders trigger at the minute they would have.
- **Go back** to any moment and decide differently. Each attempt is kept, so you can compare them; the review also shows what each trade would have made had you waited for the close.
- *How it works:* the server holds the clock and never sends anything later than it (`app/replay.py`). Every minute runs through the same order engine as live trading, on a separate desk.
- *How far back:* four months (`REPLAY_DAYS`, never less than three). The underlying always moves as it really did, minute by minute.
- *Where option prices come from*, best first. The start dialog says which one each session has:

  | Shown as | What it is | Source |
  |---|---|---|
  | Recorded quotes | What the exchange showed, with bid and ask | This server, while it ran during the session (`app/tape.py`) |
  | Real trades | What each option really traded at, minute by minute | Options still listed: Upstox's open price history, no login. Expired ones: saved by this server on the evening of the session, or an Upstox token with its free Plus plan, or a Groww plan (`app/history.py`) |
  | Real open and close | Each option's real opening and closing price and range. The minutes between are estimated along the real path of the underlying | The daily file of NSE or BSE |
  | Estimated | Black-Scholes at India VIX or another volatility index | Crypto and gold, and Indian days without a daily file |

- *Kept for later:* recordings stay for 180 days (`TAPE_DAYS`, at least 92) in `data/tape.db`. After each close the server also saves the day's real trades of `TAPE_SYMBOLS`: Upstox's open history drops a contract the morning after it expires.
- *How good the estimates are:* on 28 to 30 December 2026, against 23,000 real minute prices, the open-and-close method was off by 3 to 5% (median), India VIX alone by 6 to 9%. On an expiry day it is less exact.
- *Limits:* bid and ask of past days exist only where this server recorded them. If it was off for part of a recorded day, quotes older than 5 minutes are shown but cannot be traded on.

**Strategy Finder** (`FEATURE_FINDER`): "Find one for my view" in the ticket turns a view into an order.
- State it in words ("between 25000 and 26000 by 29 Dec, risk 5000") or with the controls, and say how sure you are.
- It compares thousands of limited-risk strategies at the prices you would get now, after charges and sized to your limit, and shows the result by your odds and by the market's.
- *How it works:* all in the browser (`static/js/finder.js`). The market's odds are a lognormal spread as wide as at-the-money implied volatility says; your confidence changes them as little as possible.
- *Limits:* strategies are held to expiry, skew in volatility is ignored, and strikes without a quote are left out. It is arithmetic on your own view, not advice.

**Verified track record** (`FEATURE_PROOF`): on the Account page.
- Every fill is written to a ledger with the bid, ask, volatility and time it was priced at. Each entry is sealed with a hash over all entries before it, and the app checks that the entries add up to your balance and positions.
- You can share a read-only page with your results in percent. It shows neither your username nor your balance, counts desk resets, and can be switched off. Showing the trades too is your choice.
- *Limits:* it proves that a record was not edited, not that whoever runs the server left the software alone. If the feature is switched off and on, the ledger notes a new opening balance.

## Trading charges

New orders include brokerage, STT, exchange and SEBI charges, stamp duty and GST on the INR desk, and exchange fees on the USD desk. They are taken from cash and included in every P&L figure.

- **Rates.** Typical retail rates, checked in December 2026: [Zerodha](https://zerodha.com/charges) for India and [Bybit](https://www.bybit.com/en/help-center/article/Bybit-Option-Fees-Explained) for crypto. Gold uses the crypto rates, because no exchange lists these options. Edit `app/costs.py` when rates change.
- **Fills.** You buy at the ask and sell at the bid, when closing too. An option nobody is quoting fills 0.5% worse than its mark.
- **Market hours.** NSE and BSE market orders and exits work only from 09:15 to 15:45 IST on trading days (index options: until 15:30 on the day they expire), on live prices. Outside those hours you can place limit orders, stops and targets, which wait for the open. Crypto and gold trade around the clock.
- **Switching them off.** Use **Trading charges** in the account menu, separately for each desk.

## On a phone

The layout adapts to phones and tablets, and can be added to the home screen. A phone can't open `localhost` on your computer. To use it over your own Wi-Fi, start the server like this and open `http://<your computer's IP address>:8000` on the phone:

```powershell
py -m uvicorn server:app --host 0.0.0.0 --port 8000 --timeout-graceful-shutdown 3
```

Anyone on the same network can then reach the sign-in page, and the connection is not encrypted, so do this only on a network you trust. Windows may ask you to allow Python through the firewall.

## Data you can trust

- **Feed status.** The badge in the top bar says what you are looking at; select it for the provider, data timestamp, refresh rate and the health of each feed. The states are:
  - **Live:** exchange data
  - **Closed:** exchange data from the last session, while the market is shut
  - **Model:** Black-Scholes prices on a live spot
  - **Stale:** the feed is not refreshing, so the last good data is shown
  - **Practice:** a past session in the Time Machine
- **Streamed only with Upstox.** While its live feed works, changes to the chain on screen arrive within about a second, and stops and limit orders are checked every second instead of every 4. Positions in other contracts still refresh every 9 s. If the feed falls silent, whole chains are asked for again. It is used only if Upstox is the broker that answers first (`BROKERS`). With another broker, prices are fetched about every 1.5 s, less often if many chains are in view. From the public feeds the page asks every 4 s, with a server cache of about 8 s (longer while NSE is closed).
- **No invented quotes.** Bid, ask and last are shown only when an exchange quoted them.
- **Open interest is never estimated.** Chains priced by the model (SENSEX without a broker, and gold) have none, and the OI view says so.
- **Model values are marked.** In a live chain, any mark, IV or Greek that comes from the model instead of the exchange is shown in italics. The footer says how marks, IV and Greeks were produced.
- **Volatility comes from prices.** For NSE and BSE options, implied volatility and Greeks are worked out here from each option's own bid and ask, starting from the level at which the options themselves see the index. The volatility NSE and brokers send along is not used: NSE's puts the call and the put of one strike several points apart, where they have to agree. The chance of profit, the payoff and the Strategy Finder go by the same level.
- **Greek units.** Theta is per calendar day and vega per volatility point.
- **Equity history is real.** The server records it every 5 minutes while you hold positions and after each trade. Periods without live prices are left blank, not filled in.

## Run it

Needs Python 3.9 or newer.

```powershell
py -m pip install -r requirements.txt
py -m uvicorn server:app --port 8000 --timeout-graceful-shutdown 3
```

Then open http://localhost:8000. On Windows you can double-click `run.bat` instead, which installs the dependencies if they are missing and opens the browser once the server is ready.

The database is created on first start at `data/paperdesk.db` (SQLite, no setup). Delete that file to wipe all accounts.

Keep the default bind address (localhost only). If you expose it on a network:
- Put it behind HTTPS and set `COOKIE_SECURE=1`.
- Run a single worker process. Rate limits, desk locks and caches live in that process's memory.
- Behind a reverse proxy, start uvicorn with `--proxy-headers --forwarded-allow-ips=<proxy address>`, so that rate limits see each visitor's address. Name only a proxy you control: anyone else could fake the address.

### Updating

Your accounts, trades and settings are in the `data` folder and in `.env`. Git leaves both alone, so an update keeps them. Copy `data` somewhere safe first all the same.

1. Stop Paper Desk: close its window, or press Ctrl+C.
2. In the Optix-Core folder, run `git pull`.
3. Start it again: `run.bat` on Windows. On a Mac or Linux, install the requirements again and start the server as before.

If you downloaded a ZIP instead ("not a git repository"), download the new ZIP, extract it to a new folder, and copy `data` and `.env` from the old folder into it. If Git says that local changes would be overwritten, run `git stash`, then `git pull` again.

## Live Indian prices

Without an account, NIFTY, BANKNIFTY, FINNIFTY and stock options come from NSE's website. It was not made for this: it is often late, and at times refuses to answer. SENSEX options are not available live at all. A broker's API sends the exchange's own prices of this moment.

What the brokers offer, read on their own pages on 31 December 2026:

| API | Live prices | Past prices of expired options | Cost | Daily effort |
|---|---|---|---|---|
| **Upstox** ([docs](https://upstox.com/developer/api-documentation/analytics-token)) | Yes: whole chain in one request, bid, ask, open interest, Greeks | Yes, 6 months, with the "Plus" plan, which is free to switch on (it raises the brokerage on real orders from ₹20 to ₹30) | **Free** | None: a read-only token lasts a year |
| **Groww** ([docs](https://groww.in/trade-api/docs/curl)) | Yes: chain with Greeks, but no bid or ask | Yes, since 2020 | ₹499 a month + GST. The [free trial](https://groww.in/blog/api-trading-on-groww) has no live or past prices | None with a TOTP token |
| **Zerodha Kite Connect** ([docs](https://kite.trade/docs/connect/v3/)) | Yes: quotes with bid, ask and open interest | No | ₹500 a month. The free Personal plan has [no live or past prices](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/what-are-the-charges-for-kite-apis) | Sign in each morning |

Angel One and Fyers also give live prices for free, but need a new sign-in every day; Dhan charges ₹499 a month. They are not built in.

No API has *no* delay. With Groww or Zerodha the page is about 2 to 3 seconds behind the exchange. Upstox also sends each price the moment it changes, and the page passes that on twice a second ("refreshed live, as prices change" under the chain).

**Set up one of them.** Copy `.env.example` to `.env`, fill in the lines below, and restart Paper Desk. The data badge then says for example "NSE via Upstox".

- **Upstox (recommended).** Open [Developer Apps](https://account.upstox.com/developer/apps), choose the **Analytics** tab, then **Generate Token**. Put it after `UPSTOX_TOKEN=`. For real past prices of expired options, also switch on **Upstox Plus** in the Upstox app.
- **Groww.** On the [API keys page](https://groww.in/trade-api/api-keys), choose **Generate TOTP token**. Put the key after `GROWW_API_KEY=` and the secret after `GROWW_TOTP_SECRET=`.
- **Zerodha.** Create an app at [developers.kite.trade](https://developers.kite.trade) with the redirect URL `http://127.0.0.1:8000/connect/zerodha`. Fill in `KITE_API_KEY=` and `KITE_API_SECRET=`. Each morning open that address on the computer Paper Desk runs on and sign in at Zerodha.

`BROKERS` sets which is asked first. With `BROKER_ONLY=1` Indian prices come from the broker or not at all; otherwise the public feeds step in when it does not answer, and the page says so. The exchanges' daily files are used in either case, for settlement, lot sizes and the Time Machine.

**Safety and terms.** Paper Desk only reads prices and contains no address that could place an order. Keys stay in `.env` on your computer, which Git ignores, and are removed from logs and error messages. Upstox's token cannot place orders in the first place; a Groww or Zerodha key could, so guard it like a password. [Upstox](https://upstox.com/developer/api-documentation/api-usage-policy) allows paper trading with its prices for your own private use, and forbids showing them to others; Zerodha forbids that as well. Do not connect a broker on a server that other people use.

*Tested so far:* the broker connections follow the published documentation and pass tests built from its examples. They have not yet run against a real account.

## Accounts

The **Account and security** page (account menu) covers everything about an account:
- **Profile:** display name, and username or e-mail.
- **Password:** changing it signs out every other device. Common passwords are refused.
- **Forgotten password:** there is no e-mail service, so each account gets a **recovery code**, shown once at sign-up. It resets the password, works once, and is then replaced. Without the password and the code, an account cannot be recovered.
- **Two-step sign-in:** a code from an authenticator app (standard TOTP), as well as the password.
- **Devices and activity:** where you are signed in, with sign-out for each, and recent sign-ins and changes.
- **Your data:** download everything as JSON, or delete the account and all its data at once.

A **demo account** has no password. Once its session ends nobody can reach it, so it is deleted after 7 more days (`DEMO_KEEP_DAYS`).

## Security

- **The server decides.** The browser sends what you want to do. Prices, fills, charges, balances, market hours and risk rules are worked out on the server, and a desk cannot be written directly.
- **Your data only.** Every request acts on the account of its session, never on one named in the request.
- **Passwords** are stored as salted PBKDF2-SHA256 hashes (600,000 rounds). Session tokens and recovery codes are stored only as hashes. The two-step key has to be stored readable, so protect the database file.
- **Password again** for every sensitive change, so an unattended browser is not enough. Guessing is limited everywhere a password or code is asked for.

- **Requests from other sites are refused.** Every write is checked with `Sec-Fetch-Site`, `Origin` and `Referer`. The session cookie is HttpOnly and SameSite.
- **Content Security Policy.** Scripts may load only from the app itself, TradingView (the chart) and SheetJS (Excel export, pinned by version and checksum). Inline scripts are blocked.
- **Limits.** Request bodies are capped (64 KB, or 4 MB for the one-off import of old trades). Sign-in, sign-up and demo accounts are rate-limited per address, and repeated failed sign-ins are throttled.
- **Input is checked field by field.** Unknown fields are ignored, and impossible numbers are refused.
- **Exports are inert.** Text that a spreadsheet would run as a formula is exported as plain text.
- **Keys stay on the server.** They are removed from error messages. The interactive API docs are turned off.

## Tests

```powershell
py -m unittest discover -s tests -v
node --test tests/frontend.test.mjs
```

The second command needs Node 20 or newer, which the app itself does not use.

`py bench/run.py --compare bench/before.json` measures speed on synthetic data in about 40 seconds and compares it with December 2026, before the storage rewrite.

The tests run offline and cover:
- Black-Scholes pricing and Greeks
- NSE and global expiry calendars, holiday shifts and market-session state
- Expiry settlement: ITM, OTM, short positions, idempotency, expired-order cancellation, and that the server (not the browser) sets expiry times
- That no update is lost when two processes change a desk, and that old databases are upgraded completely or not at all
- The Time Machine: nothing later than the clock is sent, going back repeats exactly, and the real desks are never touched
- The ledger: books that balance after 250 random commands, and every kind of tampering
- The Strategy Finder's odds and risk limits, checked independently
- Validation of recorded equity history
- The chain fallbacks used when NSE or the crypto venues are down
- Brokers: reading their answers, their order, request budgets, signing in, and that no key is ever repeated
- Trading hours by date, official settlement values, lot sizes by expiry, and three months of sessions on offer
- Labelling of model values, and that no quote is ever invented
- The security rules above, including hostile and malformed input
- Charges, server-side stops, limit orders and alerts, syncing, and the coach's arithmetic
- Open interest totals and max pain, probability of profit against Black-Scholes, and the what-if values
- Frontend: escaping, export safety, saving (overlaps, failures, conflicts), polling and spread margin

## Environment variables

All variables are optional; see `.env.example`. Copy it to `.env` to use it.

| Variable | Default | Purpose |
|---|---|---|
| `TWELVE_DATA_API_KEY` | empty | Optional free-tier key, tried first for XAU/USD spot |
| `UPSTOX_TOKEN` | empty | Live Indian prices from Upstox (free) |
| `GROWW_API_KEY` with `GROWW_TOTP_SECRET` or `GROWW_API_SECRET`; or `GROWW_ACCESS_TOKEN` | empty | Live Indian prices from Groww (paid plan) |
| `KITE_API_KEY` with `KITE_API_SECRET` or `KITE_ACCESS_TOKEN` | empty | Live Indian prices from Zerodha (paid plan) |
| `BROKERS` / `BROKER_ONLY` / `BROKER_TTL` | `groww,zerodha,upstox` / 0 / 1.5 | Which broker first; 1 to use nothing else; seconds a chain is kept |
| `START_CAPITAL_INR` / `START_CAPITAL_USD` | 1000000 / 10000 | Starting capital for new accounts |
| `PAPERDESK_DB` | `data/paperdesk.db` | SQLite file location |
| `DEMO_KEEP_DAYS` | 7 | Days before an unreachable demo account is deleted; 0 keeps them |
| `SESSION_DAYS` | 30 | How long a login lasts |
| `COOKIE_SECURE` | 0 | Set to 1 when serving over HTTPS |
| `CHAIN_TTL` / `SPOT_TTL` | 8 / 5 | Server cache, in seconds |
| `SETTLE_LOOP_SECONDS` | 30 | How often the background expiry settlement runs |
| `ORDER_LOOP_SECONDS` | 4 | How often stops, targets, limit orders and alerts are checked; every second while prices stream in |
| `FEATURE_STREAM` | 1 | With Upstox, prices arrive the moment they change; 0 asks for whole chains instead |
| `FEATURE_REPLAY` / `FEATURE_FINDER` / `FEATURE_PROOF` | 1 | Set to 0 to switch off the Time Machine, the Strategy Finder or the track record |
| `FEATURE_TAPE` | 1 | Record option chains in market hours for the Time Machine |
| `TAPE_SYMBOLS` | `NIFTY,BANKNIFTY,SENSEX` | Recorded every minute even when nobody is looking (SENSEX only with a broker), and saved from the day's trades in the evening |
| `REPLAY_DAYS` | 125 | How many days back the Time Machine goes (at least 92) |
| `TAPE_DAYS` / `TAPE_DB` | 180 / `data/tape.db` | How long recordings are kept (at least 92 days), and where. Allow about 1.4 MB a day per expiry |
| `FEATURE_OPEN_HISTORY` | 1 | Upstox's open price history. Private use only: set to 0 on a server that other people use. The Time Machine then goes back 58 days |
| `FEATURE_CLOSES` | 1 | The daily files of NSE and BSE: settlement values, lot sizes, past prices (about 1.5 MB a day) |
| `WARM_SYMBOLS` | `NIFTY,BANKNIFTY,BTC` | Chains loaded when the server starts, so the first page opens at once |
| `DISABLE_NSE` / `DISABLE_BINANCE` | 0 | Skip an upstream that is blocked on your network |
| `EXTRA_NSE_HOLIDAYS` | empty | Extra holidays (YYYY-MM-DD) for the offline expiry calendar |

## Data sources

Without a broker, all data comes from free endpoints that need no key. The browser never calls them directly: the server proxies, caches and rate-limits every call. A circuit breaker backs off from a provider that is failing.

| Instrument | Spot | Option chain | Expiries |
|---|---|---|---|
| All Indian instruments, with a broker | The broker | **The broker, live** (Groww, Zerodha or Upstox) | The broker |
| NIFTY, BANKNIFTY, FINNIFTY, Nifty 50 stocks | Price from the NSE chain; fallbacks are the Yahoo Finance chart API (`^NSEI`, `RELIANCE.NS`, ...), NSE's index list and Upstox's open history | **NSE option-chain v3, live**, fetched through a server-side cookie session with a cache of 8 s | NSE contract-info, which already includes holiday shifts |
| SENSEX | Yahoo `^BSESN`; fallback is Upstox's open history | Estimate from what about 25 options near the price last traded at (Upstox's open history, every 45 s), else from BSE's closing prices, moved to the present price | BSE's daily file; fallback is BSE rules (weekly Thursday) |
| BTC, ETH | Delta India index; fallbacks are Bybit, Binance, then Yahoo | **Delta Exchange India options, live** (mark price, bid/ask, IV, Greeks); fallback is Bybit, Deribit, then the model | Exchange listing, 12:00 UTC (17:30 IST) |
| SOL | Bybit index; fallbacks are Binance, then Yahoo | **Bybit options, live** (mark price, bid/ask, IV, Greeks); fallback is Deribit, then the model | Exchange listing, 08:00 UTC |
| XAUUSD | Twelve Data (only if a key is set), then Bybit XAUTUSDT index (1 oz gold token), then Yahoo COMEX `GC=F` | Black-Scholes model; IV from the CBOE Gold VIX (`^GVZ`) | Weekly and monthly Fridays, 08:00 UTC |

How the model and fallbacks work:
- **Model chains.** Prices use Black-Scholes with a volatility smile. The at-the-money IV is anchored to a live volatility index or to 3-month realised volatility. Greeks (Delta, Gamma, Theta per day, Vega per vol point) are computed for every strike. Live chains also use the model to fill illiquid strikes that have no usable quote.
- **When NSE's option chain is missing.** Each option is estimated from its own last real price: the last chain received, else the newest recording, else today's last trades (Upstox's open history), else NSE's closing prices of the day before (`FEATURE_CLOSES`). That price is turned into a volatility and priced again at the present spot (`app/surface.py`). Such a chain is labelled **Model**, shows no bid or ask, and names the time of the prices it started from.
- **When a feed fails.** A provider that errors is paused, for seconds at first and longer if it keeps failing, and the next source is tried. A source that can only serve an old cached value is used last, and is labelled **Stale**. If nothing is reachable, the last-known spot price saved in the database is used, also labelled **Stale**.
- **Perpetuals.** The mark price comes from Bybit, or from Delta Exchange India when Bybit is down. The ticket names the venue.
- **Lot sizes.** These come from the exchanges' daily files, for each expiry on its own: SENSEX lots, for example, grow from 20 to 25 with the January 2027 contracts. NSE's `fo_mktlots.csv` is the fallback. If neither can be fetched, the values in `app/instruments.py` are used.
- **Nifty 50 membership.** This changes at the March and September rebalances. Update the `NIFTY50` list in `app/instruments.py` when it does.

## How expiry works

1. The server derives every contract's exact expiry timestamp from its expiry date, and that timestamp alone decides when settlement happens:
   - 15:30 IST for NSE/BSE index options and 15:45 IST for stock options. On other days both trade until 15:45 ([NSE's rules](https://nsearchives.nseindia.com/web/mediaattachment/2026-11/FAQs_for_CM_and_FO_FOR_CAS_2.0_20261109152618.pdf) since 7 December 2026)
   - 17:30 IST (12:00 UTC) for BTC and ETH, which are Delta Exchange India contracts
   - 08:00 UTC for SOL (Bybit) and gold
   - holiday-shifted expiries are flagged in the expiry selector

   A timestamp sent by the browser is ignored. Countdowns use the server's clock.
2. Once that moment passes, the contract stops accepting orders. If you are viewing it, the chain switches to the next expiry with a notice, and expired dates disappear from the expiry selector.
3. The server settles the position at **intrinsic value**, using the underlying's price at the expiry timestamp:
   - Indian instruments: the official settlement value in the exchange's daily file. Since 7 December 2026 it is an average over the last half hour of share trading, not the closing price: on 29 December NIFTY settled at 25,177.65 but closed at 25,274.85. The file comes out in the evening, so expired positions show as "settling" until then. If it is still missing five hours after expiry, the app works the average out itself
   - BTC and ETH: the Delta India index at 12:00 UTC, or the Bybit index if Delta has none
   - SOL and gold: the Bybit index at 08:00 UTC; for gold, Yahoo `GC=F` if Bybit has no price

   ITM options pay `max(0, S−K)` or `max(0, K−S)`; OTM options expire worthless. The settlement price is stored once per contract, so every position on that contract settles identically.
4. Settlement runs when you load your portfolio, whenever it is saved, and every 30 s in the background. A position therefore settles correctly even if nobody had the app open at expiry. On your next visit, a "while you were away" notice appears, and the trade shows in the journal marked as settled.

## Architecture

```
server.py               FastAPI routes, login gate, background settlement loop
app/security.py         cross-site and size checks, security headers, rate limiter
app/config.py           env / .env settings
app/instruments.py      indices, global assets, Nifty 50 (single source of truth for the picker)
app/market.py           unified chain/spot service, live-then-model fallback, settlement prices
app/brokers.py          live Indian prices from the owner's own broker, whichever is set up
app/surface.py          volatility from option prices: of live chains, and for estimates when one is missing
app/history.py          real past prices, minute by minute, for the Time Machine
app/desk.py             orders, exits, risk rules and desk settings, all priced and checked on the server
app/shared.py           finished chain answers, built once and shared by every viewer
app/replay.py tape.py   the Time Machine, and the recorder it can replay
app/gamma.py            dealer gamma, walls, skew and term structure
app/ledger.py           the sealed trade ledger, its audit and the public page
app/migrate.py          upgrades an older database, after copying it
app/engine.py           stop-losses, targets, limit orders and alerts, checked on the server
app/costs.py            brokerage, taxes and exchange fees
app/assets.py           static files, compressed once in memory, that browsers can cache for good
app/bs.py               Black-Scholes, Greeks, smile, implied vol
app/expiry.py           NSE/BSE/global expiry calendars and exact cutoff timestamps
app/providers/          yahoo.py, nse.py (cookie session), closes.py (daily files of NSE and BSE), crypto.py (Bybit / Deribit / Delta / Binance), upstox.py, groww.py, zerodha.py (brokers), upstox_stream.py (live feed)
app/net.py              pooled HTTP connections, TTL cache with stale fallback, circuit breakers
app/db.py               SQLite: a desk's present state, with trades, equity and ledger in tables of their own
app/auth.py             passwords, two-step sign-in, recovery codes, sessions, demo accounts, throttling
app/portfolio.py        state validation + expiry settlement
static/login.html       sign-in / sign-up / demo screen
static/index.html       app shell (top bar, views, icon sprite)
static/app.css          design tokens (light and dark), components, responsive layout
static/js/              native ES modules, no build step:
  theme.js login.js     saved theme before first paint; the sign-in screen
  main.js               boot, routing, menus and settings, timers
  bar.js picker.js command.js   the bar at the top, its box, and reading what was typed into it
  state.js api.js       shared state and preferences, JSON client and server clock
  market.js pricing.js  polling and feed status; marks, Greeks, margin, payoff maths
  persist.js trade.js   commands to the server and keeping in step with it; orders and exits
  terminal.js chain.js oi.js ticket.js positions.js   the Terminal view
  costs.js coach.js alerts.js   charges, the trade coach, the Alerts tab
  account.js manage.js watchlist.js   the Account page, "More…" on a position, the watchlist
  portfolio.js analytics.js journal.js charts.js          other views and the SVG charts
  replay.js finder.js proof.js gamma.js   Time Machine, Strategy Finder, track record, Gamma view
deploy/                 set-up script for a server, and a check that the exchanges answer from it
bench/                  speed measurements on synthetic data
tests/                  offline tests, test_*.py and frontend.test.mjs; run on GitHub by .github/workflows/tests.yml
```

API endpoints:
- **Market data (public, no login):** `GET /api/config`, `GET /api/instruments`, `GET /api/chain?sym=RELIANCE&expiry=2026-12-29`, `GET /api/quote?sym=SOL`, `GET /api/gamma?sym=NIFTY&expiry=2026-12-29`, `GET /api/term?sym=NIFTY`, `GET /api/health` (also says who gives the Indian prices)
- **Live chain (login):** `GET /api/stream?sym=NIFTY&expiry=2026-12-29`, server-sent events `chain`, `change`, `beat` and `end`; only while Upstox's live feed serves that chain
  - A chain response carries `feed` (`live`/`model`/`stale`), `data_time`, `session` and `methods`.
  - Each cell carries a `src` that says whether its mark, IV and Greeks came from the exchange or from the model; an IV worked out from the option's own price says `price`.
  - `seen` is the level at which the options see the underlying, or null if that is the spot price.
- **Accounts:** `POST /api/auth/{signup,login,guest,reset,logout,upgrade}`, `GET /api/auth/me`, `GET /api/account`, `GET /api/account/export`, `POST /api/account/{profile,password,recovery,two-step/start,two-step/enable,two-step/disable,sessions/end,delete}`
- **Trading (login required):** `GET /api/portfolio`, `GET /api/sync`, `POST /api/orders`, `/api/orders/cancel`, `/api/positions/exit`, `/api/positions/levels`, `/api/alerts`, `/api/journal`, `/api/desk`, `/api/import`
- **Time Machine (login required):** `GET /api/replay/choices`, `POST /api/replay/{start,advance,rewind,show,next-day,look,finish,open,delete}`, and the trading commands under `/api/replay/`
- **Track record:** `GET`/`POST /api/proof` (login required), and the shared page `GET /p/<token>`

Each account has two desks:
- **INR desk:** NSE/BSE instruments
- **USD desk:** crypto and gold

The desk switches automatically with the instrument you pick. Market orders and exits are priced and recorded by the server when you place them. Stop-losses, targets, limit orders, alerts and expiry settlement are done by the server, never on stale prices or on model prices standing in for an exchange that is down.

Every command carries a one-time key, so a click sent twice because of a bad connection is carried out once. The answer holds the desk as it now is; long lists such as the journal are sent only as far as the browser does not have them.

### Upgrading

The first start after an update brings an older database up to date. It is copied to `paperdesk-before-v1.db` next to it first; to go back, stop the server and put that copy in its place.

Run one server process per database. Trades stay correct with more than one, but each would run its own background checks.

### Putting it online

It needs a machine that is always on and keeps its disk: the server checks stops around the clock and stores accounts in SQLite. Hosts that sleep or wipe the disk (Render's free plan) or run only during requests (Vercel) do not fit. Front end and back end belong together: the page is about 93 KB once, then cached for good.

On a fresh Ubuntu server with a domain name pointing at it (free ones: duckdns.org), with ports 80 and 443 open:

```bash
git clone https://github.com/ConsoleOverload/Optix-Core.git
sudo bash Optix-Core/deploy/setup.sh your-name.duckdns.org
```

This sets up HTTPS, automatic restarts and nightly backups on the same machine: the accounts of the last 14 nights, and one checked copy of the recordings, which itself covers 180 days. Run it again to update. If only you use the server, write `sudo PRIVATE=1 bash ...`, which lets the Time Machine use Upstox's open history. `deploy/check_feeds.py` shows whether the exchanges answer from there: NSE refuses some cloud providers, and then its instruments show model prices.

Before opening it to the public, read NSE's terms: its website data is not licensed for redistribution. The same holds for every broker.

## Limitations

- Charges are estimates. Order size against the available quantity, perpetual funding, income tax and physical settlement of stock options are not modelled.
- Margin is an approximation of SPAN-style margin, not exchange-exact. On expiry day, NSE and BSE options get no relief for a position in a later expiry, as SEBI requires.
- NSE may block automated access at times. When it does, NSE names fall back to model prices, which are clearly labelled.
- Market sessions are judged by the regular schedule (09:15 to 15:45 IST, Monday to Friday) and NSE's list of holidays for the current year, fetched twice a day. Special sessions such as Muhurat trading are not reflected.
- The optional chart panel is TradingView's third-party widget. Its prices can differ from the desk's feed. TradingView does not allow NSE or Gift Nifty charts on other sites, so those open on tradingview.com; BSE charts show daily or longer candles only.
- Stops and alerts need the server to be running. Notifications appear only while the app is open in a tab, even in the background; otherwise you see what happened on your next visit.
