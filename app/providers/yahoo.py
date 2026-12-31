"""Yahoo Finance v8 chart endpoint (no key, no crumb). Used for NSE/BSE spot, India VIX,
gold futures, CBOE Gold VIX and as a last-resort crypto spot."""
import math
import threading
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

from ..net import CACHE, Breaker, breaker, get_json

BASE = "https://query1.finance.yahoo.com/v8/finance/chart/"
_br = breaker("yahoo", threshold=3, cooldown=45)
_past = breaker("yahoo-history", threshold=6, cooldown=45)      # its own: a date Yahoo no longer has must not pause live prices


def _chart(ticker: str, br: Breaker = _br, **params) -> dict:
    def go():
        j = get_json(BASE + quote(ticker, safe=""), params=params, timeout=8)
        res = (j.get("chart") or {}).get("result")
        return res[0] if res else (j.get("chart") or {}).get("error") or {}
    r = br.call(go)
    if "meta" not in r:      # Yahoo answered, but has nothing for this ticker: no reason to pause the others
        raise ValueError(f"yahoo {ticker}: {r.get('description') or 'no data'}")
    return r


# Prices asked for at about the same time travel in one request: a page with ten stocks makes one, not ten.
SPARK = "https://query1.finance.yahoo.com/v8/finance/spark"
_batch = threading.Lock()
_asked: Dict[str, float] = {}              # ticker -> last asked for
_got: Dict[str, Tuple[float, dict]] = {}   # ticker -> (received, price)
SHARE, RECENT, MOST = 2.0, 20.0, 20


def _together(ticker: str) -> Optional[dict]:
    """The ticker's price from a shared request, or None if Yahoo left it out of the answer."""
    _asked[ticker] = time.time()
    with _batch:
        now = time.time()
        if now - _got.get(ticker, (0, None))[0] < SHARE:
            return _got[ticker][1]
        for t in [t for t, at in _asked.items() if now - at > RECENT]:
            _asked.pop(t, None), _got.pop(t, None)
        names = [ticker, *sorted((t for t in list(_asked) if t != ticker), key=lambda t: -_asked.get(t, 0))[:MOST - 1]]
        j = _br.call(lambda: get_json(SPARK, params={"symbols": ",".join(names), "range": "1d", "interval": "5m"}, timeout=6))
        now = time.time()
        for t in names:
            r = j.get(t) if isinstance(j, dict) else None
            px = (r or {}).get("fulldayPrice")
            if px:
                times = r.get("timestamp") or []
                _got[t] = (now, {"price": float(px), "time": int((times[-1] if times else now) * 1000)})
        return _got[ticker][1] if _got.get(ticker, (0, None))[0] == now else None


def quote_price(ticker: str, ttl: float = 8) -> dict:
    """{'price', 'time' (last trade, ms), 'fetched' (ms), 'stale'}"""
    def fetch():
        got = _together(ticker)
        if got:
            return got
        r = _chart(ticker, range="1d", interval="5m")
        m = r.get("meta") or {}
        px = m.get("regularMarketPrice")
        if px is None:
            raise ValueError(f"yahoo {ticker}: no price")
        return {"price": float(px), "time": int((m.get("regularMarketTime") or time.time()) * 1000)}
    hit = CACHE.fetch(("yq", ticker), ttl, fetch)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}


def prev_close(ticker: str, opened: Optional[int] = None) -> Optional[float]:
    """The close before the current session. It changes once a day, so it is kept for a quarter of an hour,
    or for half a minute after the open (`opened`, ms) until Yahoo has moved on to the new day."""
    def fetch():
        # From the daily closes: the "previousClose" Yahoo reports for Indian indices is a session late.
        r = _chart(ticker, range="5d", interval="1d")
        m = r.get("meta") or {}
        last, zone = int(m.get("regularMarketTime") or 0), int(m.get("gmtoffset") or 0)
        day = lambda t: (t + zone) // 86_400
        closes = (((r.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
        before = [(t, c) for t, c in zip(r.get("timestamp") or [], closes) if day(t) < day(last)]
        if not before:
            raise ValueError(f"yahoo {ticker}: no previous close")
        t, px = before[-1]
        if px is None:      # filled in only hours after the close: take that day's last minute
            px = next((c for _, c in reversed(minutes(ticker, t * 1000, (t + 86_400) * 1000))), None)
        if px is None:
            raise ValueError(f"yahoo {ticker}: no previous close")
        return _clean(px), last * 1000
    key = ("yprev", ticker)
    have = CACHE.peek(key)
    ttl = 30 if have and opened and have[1][1] < opened else 900
    return CACHE.fetch(key, ttl, fetch, stale_ttl=86_400).value[0]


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
        return volatility(daily_closes(ticker))
    except Exception:
        return None


def volatility(c: List[float]) -> Optional[float]:
    """Annualised volatility of a series of daily closes."""
    rets = [math.log(b / a) for a, b in zip(c, c[1:]) if a > 0 and b > 0]
    if len(rets) < 15:
        return None
    mu = sum(rets) / len(rets)
    var = sum((x - mu) ** 2 for x in rets) / (len(rets) - 1)
    return math.sqrt(var * 252)


def _clean(px: float) -> float:
    """Bars come with the noise of a 32-bit float: 1237.4000244140625."""
    return round(float(px), 2 if abs(px) >= 10 else 6)


def _bars(ticker: str, start_ms: int, end_ms: int, interval: str) -> List[Tuple[int, Optional[float]]]:
    """[(start of the bar, ms; close or None)] of a past period. Yahoo adds a bar with the present price to
    every answer, whatever period was asked for: anything outside the period is dropped."""
    r = _chart(ticker, _past, period1=start_ms // 1000, period2=end_ms // 1000, interval=interval)
    closes = (((r.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
    return [(t * 1000, None if c is None else _clean(c)) for t, c in zip(r.get("timestamp") or [], closes) if start_ms <= t * 1000 < end_ms]


def minutes(ticker: str, start_ms: int, end_ms: int) -> List[Tuple[int, float]]:
    """[(time the bar ended, ms; close)] of a past session, in the finest bars Yahoo still has: one minute
    for about 29 days, two or five minutes for about 58."""
    age, error = (time.time() * 1000 - start_ms) / 86_400_000, None
    for interval, size, days in (("1m", 60_000, 29), ("2m", 120_000, 58), ("5m", 300_000, 58)):
        if age < days:
            try:
                bars = [b for b in _bars(ticker, start_ms, end_ms, interval) if b[1] is not None]
            except Exception as e:  # noqa: BLE001 - try coarser bars
                error = e
                continue
            if bars:
                return [(min(t + size, end_ms), c) for t, c in bars]      # the last bar is cut short by the close
    if error:
        raise error
    return []


def closes_before(ticker: str, start_ms: int) -> List[float]:
    """Daily closes of about three months before a session, oldest first."""
    days = _bars(ticker, start_ms - 100 * 86_400_000, start_ms, "1d")
    if days and days[-1][1] is None:      # the newest day's close is filled in only hours later: take its last minute
        t = days[-1][0]
        days[-1] = (t, next((c for _, c in reversed(minutes(ticker, t, min(start_ms, t + 86_400_000)))), None))
    return [c for _, c in days if c is not None]


def sessions(ticker: str, days: int = 58) -> List[int]:
    """Start (ms) of each session of the last `days` days, oldest first. Knows every exchange holiday."""
    def fetch():
        now = int(time.time() * 1000)
        return [t for t, _ in _bars(ticker, now - days * 86_400_000, now, "1d")]
    return CACHE.get(("yahoo_sessions", ticker, days), 1800, fetch, stale_ttl=86_400)[0]


NSE_DAY = 22_500      # seconds from the NSE/BSE open (09:15) to the close (15:30)
_BAR = {"1m": 60, "5m": 300}


def price_at(ticker: str, ts_ms: int, day_length: int = 86_400) -> Optional[float]:
    """Last traded price at or before ts_ms (used to settle expired contracts).

    A bar is stamped with its start, so only bars that had finished by ts_ms count: anything later
    would be a price from after the expiry. Yahoo keeps intraday bars for about two months; for older
    dates a day's bar is used only if that session (day_length seconds) had ended by then."""
    now_ms = time.time() * 1000
    age_days = (now_ms - ts_ms) / 86400_000
    interval = "1m" if age_days < 6 else ("5m" if age_days < 55 else "1d")
    pad = 86400 * (4 if interval != "1d" else 10)
    r = _chart(ticker, period1=int(ts_ms / 1000) - pad, period2=int(ts_ms / 1000) + 60, interval=interval)
    ts = r.get("timestamp") or []
    closes = (((r.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
    length, best, end = _BAR.get(interval, day_length), None, 0
    for t, c in zip(ts, closes):
        if c is not None and (t + length) * 1000 <= ts_ms:
            best, end = float(c), (t + length) * 1000
    if best is not None and ts_ms - end > 5 * 60_000 and now_ms - ts_ms < 30 * 60_000:
        return None      # just expired and Yahoo has not published the final minutes yet: ask again
    return best
