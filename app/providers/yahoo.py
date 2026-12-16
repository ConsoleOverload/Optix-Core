"""Yahoo Finance v8 chart endpoint (no key, no crumb). Used for NSE/BSE spot, India VIX,
gold futures, CBOE Gold VIX and as a last-resort crypto spot."""
import math
import time
from typing import List, Optional
from urllib.parse import quote

from ..net import CACHE, breaker, get_json

BASE = "https://query1.finance.yahoo.com/v8/finance/chart/"
_br = breaker("yahoo", threshold=3, cooldown=45)


def _chart(ticker: str, **params) -> dict:
    def go():
        j = get_json(BASE + quote(ticker, safe=""), params=params, timeout=8)
        res = (j.get("chart") or {}).get("result")
        if not res:
            err = (j.get("chart") or {}).get("error") or {}
            raise ValueError(f"yahoo {ticker}: {err.get('description') or 'no data'}")
        return res[0]
    return _br.call(go)


def quote_price(ticker: str, ttl: float = 8) -> dict:
    """{'price', 'prev_close', 'time' (last trade, ms), 'currency', 'fetched' (ms), 'stale'}"""
    def fetch():
        r = _chart(ticker, range="1d", interval="5m")
        m = r.get("meta") or {}
        px = m.get("regularMarketPrice")
        if px is None:
            raise ValueError(f"yahoo {ticker}: no price")
        return {"price": float(px), "prev_close": m.get("chartPreviousClose") or m.get("previousClose"),
                "time": int((m.get("regularMarketTime") or time.time()) * 1000),
                "currency": m.get("currency")}
    hit = CACHE.fetch(("yq", ticker), ttl, fetch)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}


def daily_closes(ticker: str, rng: str = "3mo") -> List[float]:
    def fetch():
        r = _chart(ticker, range=rng, interval="1d")
        closes = (((r.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
        return [float(c) for c in closes if c is not None]
    val, _ = CACHE.get(("yd", ticker, rng), 3600, fetch, stale_ttl=86400)
    return val


def realized_vol(ticker: str) -> Optional[float]:
    """Annualised close-to-close volatility over ~3 months."""
    try:
        c = daily_closes(ticker)
    except Exception:
        return None
    rets = [math.log(b / a) for a, b in zip(c, c[1:]) if a > 0 and b > 0]
    if len(rets) < 15:
        return None
    mu = sum(rets) / len(rets)
    var = sum((x - mu) ** 2 for x in rets) / (len(rets) - 1)
    return math.sqrt(var * 252)


def price_at(ticker: str, ts_ms: int) -> Optional[float]:
    """Last traded price at or before ts_ms (used to settle expired contracts)."""
    age_days = (time.time() * 1000 - ts_ms) / 86400_000
    interval = "1m" if age_days < 6 else ("5m" if age_days < 55 else "1d")
    pad = 86400 * (4 if interval != "1d" else 10)
    r = _chart(ticker, period1=int(ts_ms / 1000) - pad, period2=int(ts_ms / 1000) + 60, interval=interval)
    ts = r.get("timestamp") or []
    closes = (((r.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
    best = None
    for t, c in zip(ts, closes):
        if c is not None and t * 1000 <= ts_ms:
            best = float(c)
    return best
