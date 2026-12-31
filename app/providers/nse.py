"""NSE India public option-chain API, proxied server-side.

The browser cannot call NSE directly (CORS + Akamai cookie checks). We keep one cookie session:
hit the option-chain HTML page first to receive cookies, then call the JSON API with a matching
Referer. Requests are spaced out, sessions are refreshed every few minutes, and a
circuit breaker stops hammering NSE when it blocks us (callers then fall back to the model).
"""
import csv
import datetime as dt
import io
import re
import threading
import time
from typing import Dict, List, Optional

import requests

from .. import config, net
from ..net import CACHE, UA, UpstreamError, breaker

HOME = "https://www.nseindia.com/option-chain"
API = "https://www.nseindia.com/api/"
LOTS_CSV = "https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv"

_br = breaker("nse", threshold=4, cooldown=120)
_archive = breaker("nse-archive", threshold=2, cooldown=600)  # separate host: must not pause the chains
_lock = threading.Lock()
_slots = threading.BoundedSemaphore(3)      # requests in flight at once
LANG = "en-US,en;q=0.9"
_sess: Optional[requests.Session] = None
_sess_at = 0.0
_last_call = 0.0
MIN_GAP = 0.35       # seconds between NSE requests
SESSION_AGE = 240    # refresh cookies every 4 minutes, in the background
TIMEOUT = (3, 6)     # NSE usually answers within a second; a request that hangs is better asked again
_renewing = threading.Lock()


def _new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept-Language": LANG,
        "Accept": "text/html,application/json,*/*",
    })
    r = s.get(HOME, timeout=(4, 10))
    r.raise_for_status()
    return s


def _renew() -> None:
    """Get new cookies while requests go on with the old ones."""
    global _sess, _sess_at
    if not _renewing.acquire(blocking=False):
        return
    try:
        _sess, _sess_at = _new_session(), time.time()
    except Exception:  # noqa: BLE001 - the old cookies are used up to twice their age, then _turn asks itself
        pass
    finally:
        _renewing.release()


def _turn(renew: bool = False):
    """Wait for this request's turn (they are spaced out) and return the current cookies. The lock is
    held only while waiting or renewing cookies, never while NSE prepares an answer."""
    global _sess, _sess_at, _last_call
    if not _lock.acquire(timeout=15):
        raise UpstreamError("NSE is not answering right now")
    try:
        age = time.time() - _sess_at
        if _sess is None or age > 2 * SESSION_AGE or (renew and age > 2):
            _sess, _sess_at = _new_session(), time.time()
        elif age > SESSION_AGE:
            net.ahead(_renew)
        gap = MIN_GAP - (time.time() - _last_call)
        if gap > 0:
            time.sleep(gap)
        _last_call = time.time()
        return _sess.cookies.copy()
    finally:
        _lock.release()


def _api(path: str, params: dict) -> dict:
    if config.DISABLE_NSE:
        raise UpstreamError("NSE disabled by DISABLE_NSE")

    def go():
        with _slots:      # a slow answer holds up its own caller, not everybody
            renew = False
            for attempt in (0, 1):
                cookies = _turn(renew)
                try:
                    r = net.get(API + path, params=params, timeout=TIMEOUT, cookies=cookies,
                                headers={"Referer": HOME, "Accept": "application/json", "Accept-Language": LANG})
                except (requests.Timeout, requests.ConnectionError):
                    if attempt == 0:
                        continue  # one lost request says little: ask once more
                    raise
                renew = True
                if r.status_code in (401, 403) and attempt == 0:
                    continue  # cookies rejected: new session, retry once
                r.raise_for_status()
                try:
                    return r.json()
                except ValueError:
                    if attempt == 0:
                        continue
                    raise UpstreamError("NSE returned non-JSON (blocked?)")
        raise UpstreamError("NSE unavailable")
    return _br.call(go)


def _parse_date(s: str) -> dt.date:
    return dt.datetime.strptime(s, "%d-%b-%Y").date()


_months: tuple = (0.0, [])      # when, and the expiry dates NSE last listed for a stock


def stock_months() -> List[dt.date]:
    """Expiry dates NSE listed for some stock in the last six hours. Every stock has the same monthly
    expiries, so this saves a request the first time another one is looked at."""
    return _months[1] if time.time() - _months[0] < 6 * 3600 else []


def contract_info(symbol: str, stock: bool = False) -> Dict:
    """{'expiries': [date...], 'strikes': [float...]} - cached 6h (stale up to 2 days)."""
    def fetch():
        j = _api("option-chain-contract-info", {"symbol": symbol})
        exps = [_parse_date(x) for x in j.get("expiryDates") or []]
        if not exps:
            raise UpstreamError(f"NSE: no expiries for {symbol}")
        if stock:
            global _months
            _months = (time.time(), exps)
        strikes = sorted({float(x) for x in j.get("strikePrice") or []})
        return {"expiries": exps, "strikes": strikes}
    val, _ = CACHE.get(("nse_ci", symbol), 6 * 3600, fetch, stale_ttl=2 * 86400)
    return val


def _parse_ts(s) -> Optional[int]:
    """NSE 'records.timestamp' ('16-Dec-2026 15:45:00', IST) -> epoch ms."""
    try:
        d = dt.datetime.strptime(str(s), "%d-%b-%Y %H:%M:%S")
    except (TypeError, ValueError):
        return None
    return int(d.replace(tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))).timestamp() * 1000)


def chain(symbol: str, kind: str, expiry: dt.date, ttl: float) -> Dict:
    """Returns {'spot', 'rows': {strike: {'C': {...}, 'P': {...}}}, 'as_of' (exchange time, ms),
    'fetched' (ms), 'stale'}."""
    def fetch():
        j = _api("option-chain-v3", {"type": kind, "symbol": symbol,
                                     "expiry": expiry.strftime("%d-%b-%Y")})
        rec = j.get("records") or {}
        spot = rec.get("underlyingValue")
        rows: Dict[float, Dict] = {}
        for item in rec.get("data") or []:
            k = item.get("strikePrice")
            if k is None:
                continue
            row = {}
            for side, key in (("CE", "C"), ("PE", "P")):
                leg = item.get(side) or {}
                if not leg.get("identifier"):
                    continue
                if spot is None and leg.get("underlyingValue"):
                    spot = leg["underlyingValue"]
                row[key] = {
                    "ltp": leg.get("lastPrice") or None,
                    "bid": leg.get("buyPrice1") or None,
                    "ask": leg.get("sellPrice1") or None,
                    "iv": leg.get("impliedVolatility") or None,
                    "oi": leg.get("openInterest"),
                    "oi_chg": leg.get("changeinOpenInterest"),  # vs previous close
                    "volume": leg.get("totalTradedVolume"),
                    "chg": leg.get("change"),
                    "chg_pct": leg.get("pChange"),  # vs previous close
                }
            if row:
                rows[float(k)] = row
        if not rows or not spot:
            raise UpstreamError(f"NSE: empty chain for {symbol} {expiry}")
        return {"spot": float(spot), "rows": rows, "as_of": _parse_ts(rec.get("timestamp"))}
    hit = CACHE.fetch(("nse_chain", symbol, expiry.isoformat()), ttl, fetch, stale_ttl=90)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}


_MONTH = re.compile(r"[A-Z]{3}-\d{2}")


def parse_lots(text: str) -> Dict[str, float]:
    """{symbol: lot} from fo_mktlots.csv. Its columns are UNDERLYING, SYMBOL, then one per contract
    month (DEC-26, JAN-27, ...), nearest first, blank where no contract is listed. Columns are found
    by their headings, which the file repeats between indices and stocks."""
    out: Dict[str, float] = {}
    sym_col, months = None, []
    for row in csv.reader(io.StringIO(text)):
        cells = [c.strip().upper() for c in row]
        if "SYMBOL" in cells:
            sym_col = cells.index("SYMBOL")
            months = [i for i, c in enumerate(cells) if _MONTH.fullmatch(c)]
            continue
        if sym_col is None or len(cells) <= sym_col or not cells[sym_col]:
            continue
        for i in months:
            lot = cells[i] if i < len(cells) else ""
            if lot.replace(".", "", 1).isdecimal() and float(lot) > 0:
                out[cells[sym_col]] = float(lot)
                break
    return out


def lot_sizes() -> Dict[str, float]:
    """Official F&O lot sizes for the nearest listed month, from NSE's public archive CSV."""
    def fetch():
        def go():
            r = net.get(LOTS_CSV, timeout=10)
            r.raise_for_status()
            out = parse_lots(r.text)
            if not out:
                raise UpstreamError("NSE lot file had no usable rows")
            return out
        return _archive.call(go)
    if config.DISABLE_NSE:
        return {}
    try:
        val, _ = CACHE.get(("nse_lots",), 12 * 3600, fetch, stale_ttl=7 * 86400)
        return val
    except Exception:
        return {}


def holidays() -> List[dt.date]:
    """Days of this year on which NSE options do not trade, as NSE lists them."""
    return [_parse_date(x["tradingDate"]) for x in _api("holiday-master", {"type": "trading"}).get("FO") or [] if x.get("tradingDate")]


def index_price(symbol: str, ttl: float) -> dict:
    """{'price', 'time', 'fetched', 'stale'} of an index, from NSE's list of all indices."""
    def fetch():
        j = _api("allIndices", {})
        out = {x.get("indexSymbol"): x.get("last") for x in j.get("data") or [] if x.get("last")}
        if not out:
            raise UpstreamError("NSE: empty index list")
        try:
            t = dt.datetime.strptime(str(j.get("timestamp")), "%d-%b-%Y %H:%M").replace(tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))
        except ValueError:
            t = None
        return {"last": out, "time": int(t.timestamp() * 1000) if t else None}
    hit = CACHE.fetch(("nse_indices",), ttl, fetch, stale_ttl=180)
    if symbol not in hit.value["last"]:
        raise UpstreamError(f"NSE: no index {symbol}")
    return {"price": float(hit.value["last"][symbol]), "time": hit.value["time"], "fetched": hit.at_ms, "stale": hit.stale}


def strikes_near(all_strikes: List[float], spot: float, n: int) -> List[float]:
    if not all_strikes:
        return []
    i = min(range(len(all_strikes)), key=lambda j: abs(all_strikes[j] - spot))
    lo = max(0, i - n)
    return all_strikes[lo:i + n + 1]
