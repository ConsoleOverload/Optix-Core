"""Upstox: live option chains of NSE and BSE with the owner's own read-only token, and a price history that needs no
login at all.

  live     every strike of one expiry in one request, with bid, ask, volume, open interest and Greeks. Needs
           UPSTOX_TOKEN, the free "Analytics Token": it is valid for a year and cannot place orders
           While the market is open, upstox_stream.py adds each price the moment it changes
  history  candles of indices, shares and options that are still listed. Upstox leaves these open to everybody (its
           developers say so in community.upstox.com/t/14072). Options that have expired need the token, and the free
           "Plus" plan switched on in the Upstox account

Upstox allows all of this for private use only, so never on a server that shows prices to other people.
"""
import datetime as dt
import gzip
import json
import re
import time
from typing import Dict, List, Optional
from urllib.parse import quote

from .. import config, expiry, net
from ..instruments import Instrument
from ..net import CACHE, Pace, UpstreamError, breaker
from . import Bar, upstox_stream

NAME = "Upstox"
API = "https://api.upstox.com/"
FILE = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
INDEX = {"NIFTY": "NSE_INDEX|Nifty 50", "BANKNIFTY": "NSE_INDEX|Nifty Bank", "FINNIFTY": "NSE_INDEX|Nifty Fin Service",
         "SENSEX": "BSE_INDEX|SENSEX", "VIX": "NSE_INDEX|India VIX"}
# The international code (ISIN) of each share, which Upstox uses as its name. A code changes when a share is split:
# Upstox then rejects the old one, and the new one is looked up in its public list.
ISIN = {
    "ADANIENT": "INE423A01024", "ADANIPORTS": "INE742F01042", "APOLLOHOSP": "INE437A01024", "ASIANPAINT": "INE021A01026",
    "AXISBANK": "INE238A01034", "BAJAJ-AUTO": "INE917I01010", "BAJFINANCE": "INE296A01032", "BAJAJFINSV": "INE918I01026",
    "BEL": "INE263A01024", "BHARTIARTL": "INE397D01024", "CIPLA": "INE059A01026", "COALINDIA": "INE522F01014",
    "DRREDDY": "INE089A01031", "EICHERMOT": "INE066A01021", "ETERNAL": "INE758T01015", "GRASIM": "INE047A01021",
    "HCLTECH": "INE860A01027", "HDFCBANK": "INE040A01034", "HDFCLIFE": "INE795G01014", "HINDALCO": "INE038A01020",
    "HINDUNILVR": "INE030A01027", "ICICIBANK": "INE090A01021", "INDIGO": "INE646L01027", "INFY": "INE009A01021",
    "ITC": "INE154A01025", "JIOFIN": "INE758E01017", "JSWSTEEL": "INE019A01038", "KOTAKBANK": "INE237A01036",
    "LT": "INE018A01030", "M&M": "INE101A01026", "MARUTI": "INE585B01010", "MAXHEALTH": "INE027H01010",
    "NESTLEIND": "INE239A01024", "NTPC": "INE733E01010", "ONGC": "INE213A01029", "POWERGRID": "INE752E01010",
    "RELIANCE": "INE002A01018", "SBILIFE": "INE123W01016", "SBIN": "INE062A01020", "SHRIRAMFIN": "INE721A01047",
    "SUNPHARMA": "INE044A01036", "TATACONSUM": "INE192A01025", "TMPV": "INE155A01022", "TATASTEEL": "INE081A01020",
    "TCS": "INE467B01029", "TECHM": "INE669C01036", "TITAN": "INE280A01028", "TRENT": "INE849A01020",
    "ULTRACEMCO": "INE481G01011", "WIPRO": "INE075A01022",
}

_live = breaker("upstox", threshold=3, cooldown=60)
_past = breaker("upstox-history", threshold=3, cooldown=120)
# Published: 50 requests a second, 500 a minute and 2,000 in half an hour, for each kind of request
_live_pace = Pace((20, 1), (400, 60), (1800, 1800))
_past_pace = Pace((8, 1), (240, 60), (1500, 1800))
WHOLE = 30.0              # seconds after which a chain is fetched again although the live feed keeps it up to date
_no_plus_until = 0.0      # the account has no Plus plan: do not ask for expired options before this


class Unknown(UpstreamError):
    """Upstox does not know this contract (any more)."""


class NeedsPlus(UpstreamError):
    """Expired options are part of the free Plus plan, which is not switched on in the account."""


def enabled() -> bool:
    return bool(config.UPSTOX_TOKEN)


def has_history() -> bool:
    return config.OPEN_HISTORY or enabled()


def key(inst: Instrument) -> str:
    return INDEX.get(inst.sym) or f"NSE_EQ|{ISIN[inst.sym]}"


def _get(path: str, params: Optional[dict] = None, token: bool = False, patience: float = 0.0):
    """The `data` of an answer. A question Upstox understands but cannot answer is not a failure of Upstox."""
    br, pace = (_live, _live_pace) if token else (_past, _past_pace)
    head = {"Accept": "application/json", **({"Authorization": f"Bearer {config.UPSTOX_TOKEN}"} if token else {})}

    def go():
        r = net.get(API + path, params=params, headers=head, timeout=(4, 10))
        if r.status_code in (401, 403, 429) or r.status_code >= 500:
            code = _code(r)
            if code != "UDAPI1149":
                r.raise_for_status()
        return r
    pace.take(patience)
    r = br.call(go)
    if r.status_code != 200:
        code = _code(r)
        raise {"UDAPI100011": Unknown, "UDAPI1087": Unknown, "UDAPI1149": NeedsPlus}.get(code, UpstreamError)(f"Upstox: {code or r.status_code}")
    return r.json().get("data")


def _code(r) -> str:
    try:
        return str(r.json()["errors"][0].get("errorCode") or "")
    except (ValueError, LookupError, TypeError, AttributeError):
        return ""


# ------------------------------------------------------------------ live, with the token
def _f(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) < 1e15 else None


def _leg(side: Optional[dict], lot: float) -> Optional[dict]:
    m, g = (side or {}).get("market_data") or {}, (side or {}).get("option_greeks") or {}
    if not m:
        return None
    ltp, close, oi, before = _f(m.get("ltp")), _f(m.get("close_price")), _f(m.get("oi")), _f(m.get("prev_oi"))
    volume, iv = _f(m.get("volume")), _f(g.get("iv"))
    out = {"ltp": ltp or None, "bid": _f(m.get("bid_price")) or None, "ask": _f(m.get("ask_price")) or None, "iv": iv or None,
           # Upstox counts shares, NSE counts lots
           "oi": None if oi is None else oi / lot, "oi_chg": None if oi is None or before is None else (oi - before) / lot,
           "volume": None if volume is None else volume / lot,
           "chg_pct": (ltp / close - 1) * 100 if ltp and close and volume else None}
    if iv:      # without a volatility its Greeks are zeros
        out.update({x: _f(g.get(x)) for x in ("delta", "gamma", "theta", "vega")})
    return out


def parse_chain(data: list, lot: float) -> Dict:
    rows, spot, keys = {}, None, {}
    for x in data or []:
        k = _f(x.get("strike_price"))
        row = {cp: leg for cp, name in (("C", "call_options"), ("P", "put_options")) if (leg := _leg(x.get(name), lot))}
        if k and row:
            rows[k] = row
            keys.update({(k, cp): key for cp, name in (("C", "call_options"), ("P", "put_options")) if cp in row and (key := x[name].get("instrument_key"))})
            spot = spot or _f(x.get("underlying_spot_price"))
    if not rows or not spot:
        raise UpstreamError("Upstox: empty option chain")
    return {"spot": spot, "rows": rows, "keys": keys}


def chain(inst: Instrument, day: dt.date, ttl: float, lot: float) -> Dict:
    def fetch():
        return parse_chain(_get("v2/option/chain", {"instrument_key": key(inst), "expiry_date": day.isoformat()}, token=True), lot)
    def whole(seconds, keep=60):
        hit = CACHE.fetch(("upstox", inst.sym, day.isoformat()), seconds, fetch, stale_ttl=keep)
        return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}
    live = upstox_stream.version(inst, day.isoformat()) is not None
    c = whole(max(ttl, WHOLE), 900) if live else whole(ttl)      # with the live feed only for new strikes, and as a check on it
    upstox_stream.watch(inst, day, key(inst), c["keys"])
    return (upstox_stream.chain(inst, day, c, lot) or whole(ttl)) if live else c


def expiries(inst: Instrument) -> List[dt.date]:
    def fetch():
        days = sorted({dt.date.fromisoformat(x["expiry"]) for x in _get("v2/option/contract", {"instrument_key": key(inst)}, token=True) or [] if x.get("expiry")})
        if not days:
            raise UpstreamError(f"Upstox: no expiries for {inst.sym}")
        return days
    return CACHE.get(("upstox_exp", inst.sym), 6 * 3600, fetch, stale_ttl=2 * 86_400)[0]


def prices(insts: List[Instrument]) -> Dict[str, dict]:
    """{symbol: {'price', 'prev'}} of indices and shares: from the live feed, the others in one request."""
    live = {i.sym: p for i in insts if (p := upstox_stream.price(key(i)))}
    names = {key(i): i.sym for i in insts if i.sym not in live}
    if not names:
        return live
    data = _get("v3/market-quote/ltp", {"instrument_key": ",".join(names)}, token=True) or {}
    return {**live, **{names[x["instrument_token"]]: {"price": px, "prev": _f(x.get("cp"))} for x in data.values()
                       if x.get("instrument_token") in names and (px := _f(x.get("last_price")))}}


# ------------------------------------------------------------------ history
def _bars(data: Optional[dict]) -> List[Bar]:
    out = []
    for c in (data or {}).get("candles") or []:
        t = int(dt.datetime.fromisoformat(c[0]).timestamp() * 1000)
        out.append(Bar(t, *(float(x or 0) for x in c[1:7])))
    return sorted(out)


def _today() -> dt.date:
    return dt.datetime.fromtimestamp(expiry.now_ms() / 1000, expiry.IST).date()


def _candles(k: str, unit: str, start: dt.date, end: dt.date, patience: float) -> List[Bar]:
    if not has_history():
        raise UpstreamError("Upstox's open history is switched off (FEATURE_OPEN_HISTORY)")
    path = f"v3/historical-candle/intraday/{quote(k, safe='')}/{unit}/1" if start == end == _today() else \
        f"v3/historical-candle/{quote(k, safe='')}/{unit}/1/{end}/{start}"
    return _bars(_get(path, patience=patience))


def minutes(k: str, day: dt.date, patience: float = 8) -> List[Bar]:
    """Each minute of a session. Raises Unknown for a contract that has expired."""
    return _candles(k, "minutes", day, day, patience)


def days(k: str, start: dt.date, end: dt.date, patience: float = 8) -> List[Bar]:
    return _candles(k, "days", start, end, patience)


def so_far(k: str, patience: float = 4) -> Optional[Bar]:
    """Today's trading in one bar: its close is the last price."""
    bars = _candles(k, "days", _today(), _today(), patience)
    return bars[-1] if bars else None


def share(inst: Instrument, ask):
    """ask(key of the instrument), with its new key if a split has changed it."""
    try:
        return ask(key(inst))
    except Unknown:
        if inst.kind != "stock" or not _find_new_codes():
            raise
        return ask(key(inst))


_looked = 0.0


def _find_new_codes() -> bool:
    """Read the codes of our shares from Upstox's list, at most once an hour. True if one has changed."""
    global _looked
    if time.time() - _looked < 3600:
        return False
    _looked = time.time()
    r = net.get(FILE, timeout=(4, 30))
    r.raise_for_status()
    before = dict(ISIN)
    for x in re.findall(r'\{[^{}]*"NSE_EQ\|[^{}]*\}', gzip.decompress(r.content).decode("utf-8", "replace")):
        d = json.loads(x)
        if d.get("instrument_type") == "EQ" and d.get("trading_symbol") in ISIN:
            ISIN[d["trading_symbol"]] = d["instrument_key"].split("|")[1]
    return ISIN != before


def has_expired() -> bool:
    """Whether options that have expired can be asked for."""
    return enabled() and time.time() >= _no_plus_until


def expired_minutes(k: str, exp: dt.date, day: dt.date, patience: float = 8) -> List[Bar]:
    """Each minute of a session, of an option that has expired since."""
    global _no_plus_until
    try:
        return _bars(_get(f"v2/expired-instruments/historical-candle/{quote(f'{k}|{exp:%d-%m-%Y}', safe='')}/1minute/{day}/{day}", token=True, patience=patience))
    except NeedsPlus:
        _no_plus_until = time.time() + 1800      # it may be switched on meanwhile
        raise


def holidays() -> List[dt.date]:
    """Days of this year on which NSE options do not trade."""
    out = []
    for x in _get("v2/market/holidays") or []:
        if "NFO" in (x.get("closed_exchanges") or []):
            out.append(dt.date.fromisoformat(x["date"]))
    return out
