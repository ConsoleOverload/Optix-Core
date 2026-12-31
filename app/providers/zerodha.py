"""Zerodha's Kite Connect: live quotes of NSE and BSE options, bid and ask included.

Needs the owner's paid Connect plan. The free Personal plan has no prices at all ("No historical or real-time data
included": https://support.zerodha.com, "What are the charges for Kite APIs"). Credentials:
  KITE_API_KEY + KITE_API_SECRET     sign in once each morning: open /connect/zerodha on the server's own computer
  KITE_API_KEY + KITE_ACCESS_TOKEN   a token obtained elsewhere, valid until 06:00 the next day
Kite has no option chain: it is put together from the quotes of its contracts, up to 500 in one request. It gives no
volatility and no Greeks either; market.py works those out from the prices. Only quotes are read, never the account.
"""
import csv
import datetime as dt
import hashlib
import io
import secrets
import time
from typing import Dict, List, NamedTuple, Optional
from urllib.parse import quote, urlencode

from .. import config, expiry, net
from ..instruments import ALL, Instrument
from ..net import CACHE, Pace, UpstreamError, breaker

NAME = "Zerodha"
API = "https://api.kite.trade/"
LOGIN = "https://kite.zerodha.com/connect/login"
INDEX = {"NIFTY": "NSE:NIFTY 50", "BANKNIFTY": "NSE:NIFTY BANK", "FINNIFTY": "NSE:NIFTY FIN SERVICE", "SENSEX": "BSE:SENSEX"}
MOST = 498             # quotes in one request, the underlying not counted
_br = breaker("zerodha", threshold=3, cooldown=60)
_pace = Pace((1, 1.05))      # published: one request for quotes a second
_token, _until, _state = "", 0.0, ""


class Contracts(NamedTuple):
    exps: Dict[dt.date, Dict[float, Dict[str, str]]]      # expiry -> strike -> {'C': name, 'P': name}
    lots: Dict[dt.date, float]


def _access() -> str:
    if config.KITE_ACCESS_TOKEN:
        return config.KITE_ACCESS_TOKEN
    return _token if time.time() < _until else ""


def enabled() -> bool:
    """Signed in for today."""
    return bool(config.KITE_API_KEY and _access())


def can_sign_in() -> bool:
    return bool(config.KITE_API_KEY and config.KITE_API_SECRET and not config.KITE_ACCESS_TOKEN)


# ------------------------------------------------------------------ signing in, once a day, on Zerodha's own page
def login_url() -> str:
    """Where to send the owner. `state` comes back with the answer and proves that this sign-in was started here."""
    global _state
    _state = secrets.token_urlsafe(16)
    return f"{LOGIN}?{urlencode({'v': 3, 'api_key': config.KITE_API_KEY, 'redirect_params': urlencode({'state': _state})})}"


def finish_login(request_token: str, state: str) -> float:
    """Exchange the one-time token Zerodha sent back. Returns until when the sign-in lasts (epoch seconds)."""
    global _token, _until, _state
    if not _state or not secrets.compare_digest(state.encode(), _state.encode()):
        raise UpstreamError("This sign-in was not started here, or was used already. Start again.")
    _state = ""
    check = hashlib.sha256((config.KITE_API_KEY + request_token + config.KITE_API_SECRET).encode()).hexdigest()
    r = net.post(API + "session/token", data={"api_key": config.KITE_API_KEY, "request_token": request_token, "checksum": check},
                 timeout=(4, 10), headers={"X-Kite-Version": "3"})
    if r.status_code != 200:
        raise UpstreamError("Zerodha did not accept the sign-in. Check KITE_API_KEY and KITE_API_SECRET.")
    token = (r.json().get("data") or {}).get("access_token")
    if not token:
        raise UpstreamError("Zerodha did not accept the sign-in.")
    net.SECRETS.add(token)
    now = dt.datetime.now(expiry.IST)
    end = now.replace(hour=6, minute=0, second=0, microsecond=0)
    _token, _until = token, (end if now < end else end + dt.timedelta(days=1)).timestamp()
    _br.ok()
    return _until


def _get(path: str):
    if not enabled():
        raise UpstreamError("Zerodha is not signed in today")
    _pace.take(1.5)

    def go():
        r = net.get(API + path, timeout=(4, 10), headers={"X-Kite-Version": "3", "Authorization": f"token {config.KITE_API_KEY}:{_access()}"})
        r.raise_for_status()
        return r
    return _br.call(go)


# ------------------------------------------------------------------ contracts
def parse_contracts(text: str) -> Dict[str, Contracts]:
    names, out = {i.nse or i.sym for i in ALL if i.desk == "IN"}, {}
    for r in csv.DictReader(io.StringIO(text)):
        cp = {"CE": "C", "PE": "P"}.get(r.get("instrument_type") or "")
        if not cp or r.get("name") not in names:
            continue
        try:
            day, k, lot = dt.date.fromisoformat(r["expiry"]), float(r["strike"]), float(r["lot_size"])
        except (KeyError, ValueError):
            continue
        c = out.setdefault(r["name"], Contracts({}, {}))
        c.exps.setdefault(day, {}).setdefault(k, {})[cp] = r["tradingsymbol"]
        c.lots[day] = lot
    return out


def _contracts(inst: Instrument) -> Contracts:
    """Every listed option of an instrument, from the list Zerodha publishes each morning."""
    book = "NFO" if inst.nse else "BFO"

    def fetch():
        out = parse_contracts(_get(f"instruments/{book}").text)
        if not out:
            raise UpstreamError("Zerodha: empty contract list")
        return out
    today = dt.datetime.now(expiry.IST).date().isoformat()
    c = CACHE.get(("kite_list", book, today), 12 * 3600, fetch, stale_ttl=86_400)[0].get(inst.nse or inst.sym)
    if not c:
        raise UpstreamError(f"Zerodha lists no options for {inst.sym}")
    return c


def expiries(inst: Instrument) -> List[dt.date]:
    return sorted(_contracts(inst).exps)


# ------------------------------------------------------------------ live
def _f(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) < 1e15 else None


def _when(s) -> Optional[int]:
    try:
        return int(dt.datetime.fromisoformat(str(s)).replace(tzinfo=expiry.IST).timestamp() * 1000)
    except ValueError:
        return None


def _quote(q: dict, lot: float) -> dict:
    top = lambda side: _f(((q.get("depth") or {}).get(side) or [{}])[0].get("price")) or None
    ltp, close, oi, volume = _f(q.get("last_price")) or None, _f((q.get("ohlc") or {}).get("close")), _f(q.get("oi")), _f(q.get("volume"))
    return {"ltp": ltp, "bid": top("buy"), "ask": top("sell"), "oi": None if oi is None else oi / lot, "volume": None if volume is None else volume / lot,
            "chg_pct": (ltp / close - 1) * 100 if ltp and close and volume else None}


def _underlying(inst: Instrument) -> str:
    return INDEX.get(inst.sym) or f"NSE:{inst.sym}"


def chain(inst: Instrument, day: dt.date, ttl: float, _lot: float = 1) -> Dict:
    book = "NFO" if inst.nse else "BFO"

    def fetch():
        c = _contracts(inst)
        strikes = c.exps.get(day)
        if not strikes:
            raise UpstreamError(f"Zerodha does not list {inst.sym} options for {day}")
        near = CACHE.peek(("zerodha", inst.sym, day.isoformat()))
        mid = near[1]["spot"] if near else sorted(strikes)[len(strikes) // 2]
        ks = sorted(sorted(strikes, key=lambda k: abs(k - mid))[:MOST // 2])
        names = {f"{book}:{name}": (k, cp) for k in ks for cp, name in strikes[k].items()}
        und = _underlying(inst)
        data = _get("quote?" + "&".join("i=" + quote(n, safe=":") for n in [und, *names])).json().get("data") or {}
        spot, rows = _f((data.get(und) or {}).get("last_price")), {}
        for n, (k, cp) in names.items():
            if n in data:
                rows.setdefault(k, {})[cp] = _quote(data[n], c.lots[day])
        if not spot or not rows:
            raise UpstreamError("Zerodha: no quotes")
        return {"spot": spot, "rows": rows, "as_of": max((t for n in names if n in data and (t := _when(data[n].get("timestamp")))), default=None)}
    hit = CACHE.fetch(("zerodha", inst.sym, day.isoformat()), ttl, fetch, stale_ttl=60)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}


def prices(insts: List[Instrument]) -> Dict[str, dict]:
    """{symbol: {'price', 'prev'}} of indices and shares, in one request."""
    names = {_underlying(i): i.sym for i in insts}
    data = _get("quote/ohlc?" + "&".join("i=" + quote(n, safe=":") for n in names)).json().get("data") or {}
    return {names[n]: {"price": px, "prev": _f((q.get("ohlc") or {}).get("close"))} for n, q in data.items() if n in names and (px := _f(q.get("last_price")))}
