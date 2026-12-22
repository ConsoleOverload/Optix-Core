"""Optional Groww market data (Indian option chains), for users who have a Groww Live Data plan.

Off unless GROWW_ACCESS_TOKEN, or GROWW_API_KEY and GROWW_API_SECRET, is set on the server and the
`growwapi` package is installed. Only option chains are read: this module never touches orders,
holdings or any other account endpoint. Groww is the one source here with a live SENSEX chain.
"""
import datetime as dt
import threading
import time
from typing import Dict, Optional

from .. import config
from ..net import CACHE, UpstreamError, breaker

_br = breaker("groww", threshold=2, cooldown=120)
_lock = threading.Lock()
_client = None
_client_at = 0.0
CLIENT_AGE = 3600  # sign in again hourly: Groww tokens end every morning


def enabled() -> bool:
    return bool(config.GROWW_ACCESS_TOKEN or (config.GROWW_API_KEY and config.GROWW_API_SECRET))


def _api():
    global _client, _client_at
    with _lock:
        if _client is None or time.time() - _client_at > CLIENT_AGE:
            try:
                from growwapi import GrowwAPI
            except ImportError:
                raise UpstreamError("Groww credentials are set but the growwapi package is not installed") from None
            token = config.GROWW_ACCESS_TOKEN or GrowwAPI.get_access_token(
                api_key=config.GROWW_API_KEY, secret=config.GROWW_API_SECRET)
            _client, _client_at = GrowwAPI(token), time.time()
        return _client


def _iv_percent(greeks: dict) -> Optional[float]:
    try:
        v = float(greeks.get("iv"))
    except (TypeError, ValueError):
        return None
    if not v > 0:
        return None
    return v * 100 if v < 3 else v  # accept a fraction (0.12) as well as percent (12.0)


def parse_chain(raw: dict) -> Dict:
    """{'spot', 'rows': {strike: {'C': quote, 'P': quote}}} from a get_option_chain response.
    Groww's chain has no bid/ask, so none is reported."""
    rows: Dict[float, Dict] = {}
    for strike, sides in (raw.get("strikes") or {}).items():
        row = {}
        for key, cp in (("CE", "C"), ("PE", "P")):
            leg = (sides or {}).get(key) or {}
            if leg:
                row[cp] = {"ltp": leg.get("ltp") or None, "iv": _iv_percent(leg.get("greeks") or {}),
                           "oi": leg.get("open_interest"), "volume": leg.get("volume")}
        if row:
            rows[float(strike)] = row
    spot = raw.get("underlying_ltp")
    if not rows or not spot:
        raise UpstreamError("Groww: empty option chain")
    return {"spot": float(spot), "rows": rows}


def chain(underlying: str, exchange: str, expiry: dt.date, ttl: float) -> Dict:
    """`exchange` is "NSE" or "BSE"."""
    if not enabled():
        raise UpstreamError("Groww is not configured")

    def fetch():
        def go():
            global _client
            api = _api()
            try:
                return api.get_option_chain(exchange=getattr(api, f"EXCHANGE_{exchange}", exchange),
                                            underlying=underlying, expiry_date=expiry.isoformat())
            except Exception:
                _client = None  # the token may have ended: sign in again next time
                raise
        return parse_chain(_br.call(go))
    hit = CACHE.fetch(("groww", underlying, expiry.isoformat()), ttl, fetch, stale_ttl=180)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}
