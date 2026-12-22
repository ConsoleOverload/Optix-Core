"""The real app on synthetic, repeatable exchange data: no network, but the same payload shapes and
sizes as the live feeds (191 NIFTY strikes, ~700 BTC options). Used by bench/run.py.

  py bench/serve.py PORT [--armed N] [--trades N] [--latency SECONDS]

Extra routes, present only here: /__bench/stats (counters), /__bench/engine and /__bench/equity (time one
pass), /__bench/hang?seconds= (make NSE take that long to answer).
"""
import argparse
import ctypes
import datetime as dt
import json
import os
import random
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
ap = argparse.ArgumentParser()
ap.add_argument("port", type=int)
ap.add_argument("--armed", type=int, default=300)
ap.add_argument("--trades", type=int, default=2000)
ap.add_argument("--latency", type=float, default=0.12)
args = ap.parse_args()
os.environ.update(PAPERDESK_DB=str(Path(tempfile.mkdtemp()) / "bench.db"), ORDER_LOOP_SECONDS="600", SETTLE_LOOP_SECONDS="3600",
                  FEATURE_TAPE="0", WARM_SYMBOLS="", GROWW_ACCESS_TOKEN="", GROWW_API_KEY="", TWELVE_DATA_API_KEY="")

# ---- counters: every SQLite connection and statement, every simulated upstream call
COUNT = {"connects": 0, "statements": 0, "upstream": 0}
_connect = sqlite3.connect


def connect(*a, **k):
    COUNT["connects"] += 1
    c = _connect(*a, **k)

    def seen(_sql):
        COUNT["statements"] += 1
    c.set_trace_callback(seen)
    return c


sqlite3.connect = connect

from app import auth, db, desk, engine, expiry, net, portfolio  # noqa: E402
from app.providers import crypto, nse, yahoo  # noqa: E402

RND = random.Random(7)
SPOT = {"NIFTY": 25465.2, "BANKNIFTY": 57800.0, "BTC": 45100.0, "SOL": 57.0, "ETH": 3100.0, "XAUT": 3580.0}


HANG = {"nse": 0.0}


def lag(seconds=0.0):
    COUNT["upstream"] += 1
    time.sleep(seconds or args.latency)


# ---- NSE
def _spot(sym):
    return SPOT.setdefault(sym, 1000.0 + (sum(map(ord, sym)) % 40) * 50)


def _leg(s, k, call, i):
    intr = max(0.0, s - k if call else k - s)
    ltp = round(intr + 180 * 2.718 ** (-abs(s - k) / (s * 0.012)) + RND.random(), 2) or 0.05
    return {"strikePrice": k, "underlying": "X", "identifier": f"OPT{k}{'CE' if call else 'PE'}", "openInterest": 1000 + (i * 7919) % 90000 + RND.randint(0, 50),
            "changeinOpenInterest": (i * 101) % 4000 - 2000, "pchangeinOpenInterest": 3.2, "totalTradedVolume": (i * 7717) % 700000, "impliedVolatility": round(10 + abs(s - k) / s * 60, 2),
            "lastPrice": ltp, "change": -3.1, "pChange": -12.4, "totalBuyQuantity": 1, "totalSellQuantity": 1, "buyQuantity1": 65, "buyPrice1": round(ltp * 0.995, 2),
            "sellQuantity1": 65, "sellPrice1": round(ltp * 1.005, 2), "underlyingValue": s, "expiryDate": "x", "optionType": None}


def nse_api(path, params):
    lag(HANG["nse"])
    sym = params["symbol"]
    if path == "option-chain-contract-info":
        cal = "nse_nifty" if sym == "NIFTY" else "nse_monthly"
        days = [d for d in expiry.calendar_dates(cal, dt.date.today()) if expiry.nse_ts(d) > expiry.now_ms()]
        return {"expiryDates": [d.strftime("%d-%b-%Y") for d in days], "strikePrice": []}
    s = SPOT[sym] = round(_spot(sym) * (1 + RND.uniform(-2e-4, 2e-4)), 2)
    n, step = (95, 50) if sym in ("NIFTY", "BANKNIFTY") else (28, max(5, round(s * 0.01 / 5) * 5))
    atm = round(s / step) * step
    ks = [atm + j * step for j in range(-n, n + 1) if atm + j * step > 0]
    return {"records": {"timestamp": dt.datetime.now(expiry.IST).strftime("%d-%b-%Y %H:%M:%S"), "underlyingValue": s,
                        "data": [{"strikePrice": k, "CE": _leg(s, k, True, i), "PE": _leg(s, k, False, i)} for i, k in enumerate(ks)]}}


# ---- Bybit and Yahoo
def get_json(url, params=None, timeout=8, headers=None):
    lag()
    if "yahoo" in url:
        base = 14.0 if "VIX" in url or "GVZ" in url else 25465.2
        now = int(time.time())
        if (params or {}).get("interval") == "1d":
            return {"chart": {"result": [{"meta": {"regularMarketTime": now, "gmtoffset": 19800}, "timestamp": [now - 86400 * i for i in range(60, 0, -1)],
                                          "indicators": {"quote": [{"close": [base * (1 + RND.gauss(0, 0.01)) for _ in range(60)]}]}}]}}
        return {"chart": {"result": [{"meta": {"regularMarketPrice": base * (1 + RND.uniform(-1e-4, 1e-4)), "chartPreviousClose": base * 1.01,
                                               "regularMarketTime": now, "currency": "INR"}}]}}
    if "bybit" in url and (params or {}).get("category") == "linear":
        sym = params["symbol"].replace("USDT", "")
        s = SPOT[sym] = _spot(sym) * (1 + RND.uniform(-2e-4, 2e-4))
        return {"retCode": 0, "result": {"list": [{"markPrice": str(s), "indexPrice": str(s * 0.9999), "lastPrice": str(s), "prevPrice24h": str(s * 0.99)}]}}
    if "bybit" in url:
        sym = params["baseCoin"]
        s, out = _spot(sym), []
        step = 500 if sym == "BTC" else max(1, round(s * 0.02))
        for d in (1, 2, 3, 9, 16, 37, 65, 93, 184, 275):
            e = (dt.date.today() + dt.timedelta(days=d)).strftime("%d%b%y").upper().lstrip("0")
            for j in range(-17, 18):
                k = round(s / step) * step + j * step
                for cp in "CP":
                    m = max(0.0, s - k if cp == "C" else k - s) + s * 0.01
                    out.append({"symbol": f"{sym}-{e}-{k}-{cp}-USDT", "markPrice": f"{m:.4f}", "bid1Price": f"{m * .99:.2f}", "ask1Price": f"{m * 1.01:.2f}", "lastPrice": f"{m:.2f}",
                                "markIv": "0.5812", "delta": "0.51", "gamma": "0.0001", "theta": "-12.3", "vega": "8.1", "openInterest": "12.3", "volume24h": "4.5",
                                "change24h": "-0.03", "underlyingPrice": str(s), "indexPrice": str(s)})
        return {"retCode": 0, "result": {"list": out}}
    raise RuntimeError("no such upstream in the benchmark: " + url)


class Lots:
    text = "UNDERLYING,SYMBOL,DEC-26,JAN-27\nNIFTY 50,NIFTY,65,65\nNIFTY BANK,BANKNIFTY,30,30\n"

    def raise_for_status(self):
        pass


def get(_url, **_k):
    lag()
    return Lots()


nse._api, net.get = nse_api, get
crypto.get_json = yahoo.get_json = get_json
_session = expiry.session
expiry.session = lambda desk_, kind, now=None: {**_session(desk_, kind, now), "state": "open", "label": "Market open"} if desk_ == "IN" else _session(desk_, kind, now)

# ---- accounts: one light, one with a long history, and many with stops for the engine to watch
db.init()
EXP = min(d for d in expiry.calendar_dates("nse_nifty", dt.date.today()) if expiry.nse_ts(d) > expiry.now_ms() + 86_400_000).isoformat()


def user(token):
    uid = auth.create_guest()["id"]
    with db.tx() as c:
        c.execute("INSERT INTO sessions(token_hash, user_id, created_at, expires_at, last_seen) VALUES (?,?,?,?,?)", (auth._token_hash(token), uid, db.now(), db.now() + 10 ** 10, db.now()))
    return uid


def put(who, dk, **fields):
    """Fill a new desk."""
    portfolio.current(who, dk)
    portfolio.update(who, dk, lambda st: st.update(portfolio.validate(dk, {**portfolio.fresh_state(dk), **fields})) or [1])


def trade(i, now):
    return {"id": i, "u": "NIFTY", "K": 25000 + i % 40 * 50, "c": "CP"[i % 2], "q": 65 * (1 if i % 3 else -1), "e": 120.5, "x": 131.25, "pl": 650.75 - i % 7 * 200, "fee": 61.2,
            "t0": now - (3000 - i) * 3_600_000, "t1": now - (3000 - i) * 3_600_000 + 1_800_000, "n": "Manual exit", "kind": "manual", "exp": EXP, "expLabel": "29 Dec 26",
            "s0": 25400.1, "iv0": 11.2, "s1": 25433.7, "iv1": 11.0, "g": i, "pop": 0.42}


def pos(i, k, **kw):
    return {"id": i, "u": "NIFTY", "K": k, "c": "C", "q": 65, "e": 120.0, "t": 1, "exp": EXP, "fee": 26.0, "s0": 25400.0, "iv0": 11.0, "g": i, **kw}


now = expiry.now_ms()
light, heavy = user("light"), user("heavy")
for u, dk in ((light, "IN"), (light, "GL"), (heavy, "GL")):
    portfolio.current(u, dk)
put(heavy, "IN", cash=5e7, start=5e7, uid=9000, journal=[trade(i, now) for i in range(1, args.trades + 1)],
    equity=[{"t": now - (args.trades - i) * 300_000, "eq": 5e7 + i, "real": i, "upl": 0} for i in range(args.trades * 3 // 4)],
    pos=[pos(8000 + i, 25000 + i * 50) for i in range(6)])
for n in range(args.armed):
    put(auth.create_guest()["id"], "IN", pos=[pos(j, 25000 + (n + j) % 20 * 50, sl=0.05, tp=99999) for j in range(1, 5)])


# ---- measuring routes
class Mem(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32)] + [(n, ctypes.c_size_t) for n in ("peak", "rss", "a", "b", "c", "d", "pagefile", "e")]


def rss_mb():
    if os.name != "nt":
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6
    m = Mem()
    m.cb = ctypes.sizeof(m)
    k = ctypes.windll.kernel32
    k.GetCurrentProcess.restype = ctypes.c_void_p
    k.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
    k.K32GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(m), m.cb)
    return m.rss / 1e6


import server  # noqa: E402
import uvicorn  # noqa: E402


@server.app.get("/__bench/stats")
def stats():
    return {**COUNT, "cpu": time.process_time(), "rss_mb": round(rss_mb(), 1), "threads": threading.active_count()}


def timed(fn, n):
    out = []
    for _ in range(n):
        a = time.perf_counter()
        fn()
        out.append((time.perf_counter() - a) * 1000)
    return {"ms": out}


@server.app.get("/__bench/engine")
def bench_engine(n: int = 5):
    return timed(engine.run_once, n)


@server.app.get("/__bench/equity")
def bench_equity():
    """Ten minutes from now, so that every desk is due for a new point."""
    now = expiry.now_ms
    expiry.now_ms = lambda: now() + 600_000
    try:
        return timed(desk.record_all, 1)
    finally:
        expiry.now_ms = now


@server.app.get("/__bench/hang")
def bench_hang(seconds: float):
    HANG["nse"] = seconds
    return {}


if __name__ == "__main__":
    print(json.dumps({"exp": EXP, "ready": True}), flush=True)
    uvicorn.run(server.app, host="127.0.0.1", port=args.port, log_level="warning")
