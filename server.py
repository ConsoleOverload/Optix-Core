"""Paper Desk local server: serves the page and relays live data.
  /api/chain  -> Groww option chain (NIFTY, BANKNIFTY)   [needs Groww credentials]
  /api/delta  -> Delta India BTC/ETH options + perps, XAUUSD perp [public data, no key]
Credentials stay in environment variables on this laptop only."""
import os, time, datetime as dt
from typing import Optional
import requests
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse

app = FastAPI()
_cache = {}
TTL = 1.2  # seconds between upstream calls


def cached(key, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


# ---------------- Groww (NSE) ----------------
_groww = None


def groww():
    global _groww
    if _groww is None:
        from growwapi import GrowwAPI  # imported lazily so Delta works without it
        token = os.getenv("GROWW_ACCESS_TOKEN")
        if not token:
            token = GrowwAPI.get_access_token(
                api_key=os.environ["GROWW_API_KEY"], secret=os.environ["GROWW_API_SECRET"])
        _groww = GrowwAPI(token)
    return _groww


def last_tuesday(today):
    nxt = (today.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    d = nxt - dt.timedelta(days=1)
    while d.weekday() != 1:
        d -= dt.timedelta(days=1)
    return d


def groww_expiry(u):
    env = os.getenv(f"EXPIRY_{u}")
    if env:
        return env
    today = dt.date.today()
    if u == "NIFTY":
        return (today + dt.timedelta(days=(3 - today.weekday()) % 7)).isoformat()
    elif u == "SENSEX":
        return (today + dt.timedelta(days=(4 - today.weekday()) % 7)).isoformat()
    d = last_tuesday(today)
    if d < today:
        d = last_tuesday((today.replace(day=28) + dt.timedelta(days=4)).replace(day=1))
    return d.isoformat()


def get_indian_expiries(u):
    today = dt.date.today()
    weekday_target = 3 if u == "NIFTY" else 4  # Thursday for NIFTY, Friday for SENSEX
    days_ahead = (weekday_target - today.weekday()) % 7
    now_utc = dt.datetime.now(dt.timezone.utc)
    now_ist = now_utc + dt.timedelta(hours=5, minutes=30)
    if days_ahead == 0 and now_ist.time() >= dt.time(15, 30):
        days_ahead = 7
    first_exp = today + dt.timedelta(days=days_ahead)
    expiries = []
    for i in range(5):
        d = first_exp + dt.timedelta(weeks=i)
        # 15:30 IST is 10:00 UTC
        ts = int(dt.datetime(d.year, d.month, d.day, 10, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
        nxt_week = d + dt.timedelta(days=7)
        is_monthly = nxt_week.month != d.month
        tag = " (Monthly)" if is_monthly else (" (Today)" if d == today else " (Weekly)")
        expiries.append({
            "code": d.isoformat(),
            "label": d.strftime("%d %b %y") + tag,
            "date": d.isoformat(),
            "timestamp": ts,
            "is_current": (i == 0)
        })
    return expiries


@app.get("/api/chain")
def chain(u: str = "NIFTY", expiry: Optional[str] = None):
    if u not in ("NIFTY", "SENSEX"):
        return JSONResponse({"error": "unsupported index"}, status_code=400)

    indian_expiries = get_indian_expiries(u)
    exp_codes = [e["code"] for e in indian_expiries]
    pick = expiry if (expiry and expiry in exp_codes) else (exp_codes[0] if exp_codes else groww_expiry(u))

    def fetch():
        # 1. Try Groww if credentials configured
        if os.getenv("GROWW_API_KEY") or os.getenv("GROWW_ACCESS_TOKEN"):
            try:
                g = groww()
                exch = getattr(g, "EXCHANGE_BSE", "BSE") if u == "SENSEX" else getattr(g, "EXCHANGE_NSE", "NSE")
                r = g.get_option_chain(exchange=exch, underlying=u, expiry_date=pick)
                strikes = {}
                quotes = {}
                for k, v in (r.get("strikes") or {}).items():
                    ce = v.get("CE") or {}
                    pe = v.get("PE") or {}
                    c_ltp = ce.get("ltp")
                    p_ltp = pe.get("ltp")
                    strk_k = str(int(float(k)))
                    strikes[strk_k] = {"C": c_ltp, "P": p_ltp}
                    quotes[strk_k] = {
                        "C": {"mark": c_ltp, "price": c_ltp, "close": c_ltp},
                        "P": {"mark": p_ltp, "price": p_ltp, "close": p_ltp}
                    }
                if r.get("underlying_ltp") and strikes:
                    return {
                        "spot": r["underlying_ltp"],
                        "expiry": pick,
                        "expiry_code": pick,
                        "strikes": strikes,
                        "quotes": quotes,
                        "expiries": [
                            {**e, "is_current": e["code"] == pick}
                            for e in indian_expiries
                        ],
                        "live": True
                    }
            except Exception:
                pass

        # 2. Resilient market simulation with real Indian expiries & Black-Scholes pricing
        spot = 24150.0 if u == "NIFTY" else 79400.0
        step = 50 if u == "NIFTY" else 100
        atm = round(spot / step) * step
        all_strikes = {}
        all_quotes = {}
        import math

        now_utc = dt.datetime.now(dt.timezone.utc)
        for exp_item in indian_expiries:
            e_code = exp_item["code"]
            exp_dt = dt.datetime.fromtimestamp(exp_item["timestamp"] / 1000, tz=dt.timezone.utc)
            t_days = max(0.05, (exp_dt - now_utc).total_seconds() / 86400.0)
            t_years = t_days / 365.0

            e_strikes = {}
            e_quotes = {}
            for i in range(-12, 13):
                k = atm + i * step
                strk_k = str(k)
                moneyness = (k - spot) / spot
                iv = max(0.08, 0.13 + (moneyness ** 2) * 4.5)
                v = iv * math.sqrt(t_years)
                d1 = (math.log(spot / k) + 0.5 * v * v) / v if v > 0 else 0
                d2 = d1 - v

                def cdf(x):
                    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

                c_px = max(0.5, round((spot * cdf(d1) - k * cdf(d2)) * 20) / 20)
                p_px = max(0.5, round((k * cdf(-d2) - spot * cdf(-d1)) * 20) / 20)
                c_delta = round(cdf(d1), 2)
                p_delta = round(cdf(d1) - 1.0, 2)
                phi = (1.0 / math.sqrt(2 * math.pi)) * math.exp(-0.5 * d1 * d1)
                gamma = round(phi / (spot * v), 5) if (spot * v) > 0 else 0
                theta = round((-(spot * phi * iv) / (2 * math.sqrt(t_years))) / 365, 1) if t_years > 0 else 0
                vega = round((spot * math.sqrt(t_years) * phi) / 100, 2)

                e_strikes[strk_k] = {"C": c_px, "P": p_px}
                e_quotes[strk_k] = {
                    "C": {"mark": c_px, "price": c_px, "close": c_px, "bid": round(c_px * 0.99, 1), "ask": round(c_px * 1.01, 1), "iv": round(iv * 100, 1), "delta": c_delta, "theta": theta, "gamma": gamma, "vega": vega},
                    "P": {"mark": p_px, "price": p_px, "close": p_px, "bid": round(p_px * 0.99, 1), "ask": round(p_px * 1.01, 1), "iv": round(iv * 100, 1), "delta": p_delta, "theta": theta, "gamma": gamma, "vega": vega}
                }
            all_strikes[e_code] = e_strikes
            all_quotes[e_code] = e_quotes

        pick_exp = pick if pick in all_strikes else indian_expiries[0]["code"]
        pick_item = next((x for x in indian_expiries if x["code"] == pick_exp), indian_expiries[0])
        exp_dt = dt.datetime.fromtimestamp(pick_item["timestamp"] / 1000, tz=dt.timezone.utc)
        diff = exp_dt - now_utc
        days_left = max(0, diff.days)
        hours_left = max(0, int((diff.total_seconds() % 86400) // 3600))
        mins_left = max(0, int((diff.total_seconds() % 3600) // 60))

        return {
            "spot": spot,
            "expiry": pick_item["label"],
            "expiry_code": pick_exp,
            "expiry_timestamp": pick_item["timestamp"],
            "time_left": f"{days_left}d:{hours_left}h:{mins_left}m",
            "strikes": all_strikes[pick_exp],
            "quotes": all_quotes[pick_exp],
            "all_strikes": all_strikes,
            "all_quotes": all_quotes,
            "expiries": [
                {**e, "is_current": e["code"] == pick_exp}
                for e in indian_expiries
            ],
            "simulated": True
        }

    try:
        return cached(("G", u, pick), fetch)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ---------------- Delta Exchange India ----------------
DELTA = "https://api.india.delta.exchange"
PERP = {"BTC": "BTCUSD", "ETH": "ETHUSD", "SOL": "SOLUSD", "XAUUSD": os.getenv("DELTA_XAU_SYMBOL", "XAUTUSD")}
_cv = {}


def get(path, **params):
    r = requests.get(DELTA + path, params=params or None, timeout=10)
    r.raise_for_status()
    j = r.json()
    if not j.get("success", True):
        raise ValueError(str(j.get("error")))
    return j["result"]


def contract_value(sym):
    if sym not in _cv:
        try:
            _cv[sym] = float(get(f"/v2/products/{sym}")["contract_value"])
        except Exception:
            return None
    return _cv[sym]


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


@app.get("/api/delta")
def delta(u: str = "BTC", expiry: Optional[str] = None):
    if u not in PERP:
        return JSONResponse({"error": "unsupported market"}, status_code=400)

    def fetch():
        p = get(f"/v2/tickers/{PERP[u]}")
        if not p and u == "XAUUSD":
            for fallback_sym in ("XAUTUSD", "PAXGUSD"):
                p = get(f"/v2/tickers/{fallback_sym}")
                if p:
                    PERP[u] = fallback_sym
                    break
        if not p:
            raise ValueError(f"no ticker returned for {PERP[u]}")
        mark = num(p.get("mark_price")) or num(p.get("close"))
        spot = num(p.get("spot_price")) or mark
        out = {"spot": spot, "perp": mark,
               "lot": contract_value(PERP[u]), "strikes": {}, "quotes": {}, "expiry": "perpetual",
               "expiries": []}
        if u in ("XAUUSD", "SOL"):
            return out
        rows = get("/v2/tickers", contract_types="call_options,put_options", underlying_asset_symbols=u)
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        parse = lambda s: dt.datetime.strptime(s, "%d%m%y") + dt.timedelta(hours=12)  # ~17:30 IST expiry
        exps = sorted({r["symbol"].split("-")[-1] for r in rows if r["symbol"].count("-") >= 3}, key=parse)
        live = [e for e in exps if parse(e) > now]
        pick = expiry if (expiry and expiry in exps) else (live[0] if live else None)
        if not pick:
            raise ValueError("no live option expiry found")
        all_strikes = {}
        all_quotes = {}
        for r in rows:
            parts = r["symbol"].split("-")
            if len(parts) < 4:
                continue
            typ, _, k, e = parts[:4]
            mk = num(r.get("mark_price"))
            cl = num(r.get("close"))
            quotes = r.get("quotes") or {}
            greeks = r.get("greeks") or {}
            bid = num(quotes.get("best_bid"))
            ask = num(quotes.get("best_ask"))
            miv = num(quotes.get("mark_iv")) or num(r.get("mark_vol"))
            px = mk if mk is not None else cl
            if px is not None:
                strk_k = str(int(float(k)))
                all_strikes.setdefault(e, {}).setdefault(strk_k, {})[typ] = px
                quote_entry = {
                    "mark": mk,
                    "close": cl,
                    "bid": bid,
                    "ask": ask,
                    "iv": (miv * 100) if miv is not None else None,
                    "delta": num(greeks.get("delta")),
                    "theta": num(greeks.get("theta")),
                    "gamma": num(greeks.get("gamma")),
                    "vega": num(greeks.get("vega")),
                    "oi": num(r.get("oi_value_usd")) or num(r.get("oi_contracts")),
                    "price": px
                }
                all_quotes.setdefault(e, {}).setdefault(strk_k, {})[typ] = quote_entry
                if e == pick:
                    out["strikes"].setdefault(strk_k, {})[typ] = px
                    out.setdefault("quotes", {}).setdefault(strk_k, {})[typ] = quote_entry

        out["all_strikes"] = all_strikes
        out["all_quotes"] = all_quotes
        dt_pick = parse(pick)
        diff = dt_pick - now
        hours_left = max(0, int(diff.total_seconds() // 3600))
        mins_left = max(0, int((diff.total_seconds() % 3600) // 60))
        days_left = diff.days
        out["expiry"] = dt_pick.strftime("%d %b %Y")
        out["expiry_code"] = pick
        out["time_left"] = f"{days_left}d:{hours_left % 24}h:{mins_left}m"
        out["expiry_timestamp"] = int(dt_pick.replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
        out["expiries"] = [
            {
                "code": e,
                "label": parse(e).strftime("%d %b %y"),
                "date": parse(e).strftime("%Y-%m-%d"),
                "hours": round((parse(e) - now).total_seconds() / 3600, 1),
                "timestamp": int(parse(e).replace(tzinfo=dt.timezone.utc).timestamp() * 1000),
                "is_current": e == pick
            }
            for e in live
        ]
        return out
    try:
        return cached(("D", u, expiry), fetch)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=503)


@app.get("/")
def index():
    return FileResponse(os.path.join(os.path.dirname(__file__), "static", "index.html"))
