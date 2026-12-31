"""Groww's Trading API: live option chains of NSE and BSE, and past prices of options that have expired (since 2020).

Needs the owner's Groww API plan (its free trial has no prices; https://groww.in/trade-api) and one of
  GROWW_API_KEY + GROWW_TOTP_SECRET   made with "Generate TOTP token": nothing to do each day
  GROWW_API_KEY + GROWW_API_SECRET    the key has to be approved on Groww's page every morning
  GROWW_ACCESS_TOKEN                  copied from Groww's page every morning
Only prices are read. This module knows no address that could place an order or show the account.
Its documented addresses are called directly (https://groww.in/trade-api/docs/curl), so no package is needed.
"""
import datetime as dt
import hashlib
import hmac
import struct
import threading
import time
from base64 import b32decode
from typing import Dict, List, Optional

from .. import config, expiry, net
from ..instruments import Instrument
from ..net import CACHE, Pace, UpstreamError, breaker
from . import Bar

NAME = "Groww"
API = "https://api.groww.in/v1/"
_br = breaker("groww", threshold=3, cooldown=60)
_past = breaker("groww-history", threshold=3, cooldown=120)
_pace = Pace((8, 1), (270, 60))      # published: 10 a second and 300 a minute
_lock = threading.Lock()
_token, _token_until = "", 0.0


def enabled() -> bool:
    return bool(config.GROWW_ACCESS_TOKEN or (config.GROWW_API_KEY and (config.GROWW_TOTP_SECRET or config.GROWW_API_SECRET)))


# ------------------------------------------------------------------ signing in
def _six_digits(secret: str, now: float) -> str:
    """The code an authenticator app would show now (RFC 6238)."""
    raw = b32decode(secret.replace(" ", "").upper() + "=" * (-len(secret.replace(" ", "")) % 8))
    h = hmac.new(raw, struct.pack(">Q", int(now) // 30), hashlib.sha1).digest()
    n = h[-1] & 15
    return f"{(struct.unpack('>I', h[n:n + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def _six_oclock(now: float) -> float:
    """The next 06:00 IST: every token ends then."""
    t = dt.datetime.fromtimestamp(now, expiry.IST)
    end = t.replace(hour=6, minute=0, second=0, microsecond=0)
    return (end if t < end else end + dt.timedelta(days=1)).timestamp()


def _sign_in() -> str:
    now = time.time()
    if config.GROWW_TOTP_SECRET:
        body = {"key_type": "totp", "totp": _six_digits(config.GROWW_TOTP_SECRET, now)}
    else:
        stamp = str(int(now))
        body = {"key_type": "approval", "timestamp": stamp, "checksum": hashlib.sha256((config.GROWW_API_SECRET + stamp).encode()).hexdigest()}
    r = net.post(API + "token/api/access", json=body, timeout=(4, 10), headers={"Authorization": f"Bearer {config.GROWW_API_KEY}", "Accept": "application/json"})
    r.raise_for_status()
    token = r.json().get("token")
    if not token:
        raise UpstreamError("Groww did not accept the API key. Is today's approval still missing?")
    return token


def _bearer(fresh: bool = False) -> str:
    global _token, _token_until
    if config.GROWW_ACCESS_TOKEN:
        return config.GROWW_ACCESS_TOKEN
    with _lock:
        if fresh or not _token or time.time() >= _token_until:
            _token, _token_until = _sign_in(), _six_oclock(time.time()) - 5
            net.SECRETS.add(_token)
        return _token


def _get(path: str, params: dict, br=_br, patience: float = 0.0) -> dict:
    if not enabled():
        raise UpstreamError("Groww is not configured")
    _pace.take(patience)

    def go():
        for again in (False, True):
            r = net.get(API + path, params=params, timeout=(4, 10),
                        headers={"Authorization": f"Bearer {_bearer(again)}", "Accept": "application/json", "X-API-VERSION": "1.0"})
            if r.status_code == 401 and not again and not config.GROWW_ACCESS_TOKEN:
                continue      # the token was ended early: sign in once more
            break
        r.raise_for_status()
        j = r.json()
        if j.get("status") != "SUCCESS":
            raise UpstreamError(f"Groww: {(j.get('error') or {}).get('message') or 'no answer'}")
        return j.get("payload") or {}
    return br.call(go)


# ------------------------------------------------------------------ live
def _name(inst: Instrument) -> str:
    return inst.nse or inst.sym


def _exchange(inst: Instrument) -> str:
    return "NSE" if inst.nse else "BSE"


def _f(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) < 1e15 else None


def parse_chain(raw: dict) -> Dict:
    """{'spot', 'rows': {strike: {'C': quote, 'P': quote}}}. Groww's chain has no bid and ask, so none is reported.
    Its volatility is in percent and its open interest in lots, as NSE's are."""
    rows: Dict[float, Dict] = {}
    for strike, sides in (raw.get("strikes") or {}).items():
        k, row = _f(strike), {}
        for key, cp in (("CE", "C"), ("PE", "P")):
            leg = (sides or {}).get(key) or {}
            if leg:
                g = leg.get("greeks") or {}
                iv = _f(g.get("iv")) or None
                row[cp] = {"ltp": _f(leg.get("ltp")) or None, "iv": iv, "oi": _f(leg.get("open_interest")), "volume": _f(leg.get("volume"))}
                if iv:
                    row[cp].update({x: _f(g.get(x)) for x in ("delta", "gamma", "theta", "vega")})
        if k and k > 0 and row:
            rows[k] = row
    spot = _f(raw.get("underlying_ltp"))
    if not rows or not spot:
        raise UpstreamError("Groww: empty option chain")
    return {"spot": spot, "rows": rows}


def chain(inst: Instrument, day: dt.date, ttl: float, _lot: float = 1) -> Dict:
    def fetch():
        return parse_chain(_get(f"option-chain/exchange/{_exchange(inst)}/underlying/{net.quoted(_name(inst))}", {"expiry_date": day.isoformat()}))
    hit = CACHE.fetch(("groww", inst.sym, day.isoformat()), ttl, fetch, stale_ttl=60)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}


def expiries(inst: Instrument) -> List[dt.date]:
    def fetch():
        today, days = dt.datetime.now(expiry.IST).date(), set()
        for year in {today.year, (today + dt.timedelta(days=120)).year}:
            got = _get("historical/expiries", {"exchange": _exchange(inst), "underlying_symbol": _name(inst), "year": year})
            days.update(map(dt.date.fromisoformat, got.get("expiries") or []))
        days = sorted(d for d in days if d >= today)
        if not days:
            raise UpstreamError(f"Groww: no expiries for {inst.sym}")
        return days
    return CACHE.get(("groww_exp", inst.sym), 6 * 3600, fetch, stale_ttl=2 * 86_400)[0]


def prices(insts: List[Instrument]) -> Dict[str, dict]:
    """{symbol: {'price', 'prev'}} of indices and shares, in one request. Groww does not say what the last close was."""
    names = {f"{_exchange(i)}_{_name(i)}": i.sym for i in insts[:50]}
    data = _get("live-data/ltp", {"segment": "CASH", "exchange_symbols": ",".join(names)})
    return {names[k]: {"price": px, "prev": None} for k, v in data.items() if k in names and (px := _f(v))}


# ------------------------------------------------------------------ history
def _bars(raw: dict) -> List[Bar]:
    out = []
    for c in raw.get("candles") or []:
        t = dt.datetime.fromisoformat(c[0])
        t = t if t.tzinfo else t.replace(tzinfo=expiry.IST)
        out.append(Bar(int(t.timestamp() * 1000), *(float(x or 0) for x in (list(c[1:7]) + [0] * 6)[:6])))
    return sorted(out)


def option_minutes(inst: Instrument, exp: dt.date, strike: float, cp: str, day: dt.date, patience: float = 8) -> List[Bar]:
    """Each minute of a session, of an option that may have expired since. No bars: it did not trade."""
    symbol = f"{_exchange(inst)}-{_name(inst)}-{exp:%d%b%y}-{strike:g}-{'CE' if cp == 'C' else 'PE'}"
    return _bars(_get("historical/candles", {"exchange": _exchange(inst), "segment": "FNO", "groww_symbol": symbol, "candle_interval": "1minute",
                                             "start_time": f"{day} 09:15:00", "end_time": f"{day} 15:45:00"}, _past, patience))
