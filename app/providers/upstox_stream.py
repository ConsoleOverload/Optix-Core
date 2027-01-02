"""Upstox's live feed: one WebSocket that sends every price the moment it changes, for the option chains in use.

  chain()    lays the newest prices over a chain that upstox.py has fetched
  price()    the newest price of an index or share
  version()  a number that changes with the prices of a chain, or None while the feed cannot be relied on for it

The feed is an addition, never the only source. Whatever is doubtful (no connection, silence, a closed segment, a chain
whose prices have not all arrived) makes these answer None, and upstox.py goes on asking for whole chains as before.

It is opened when a chain is first asked for while the market is open, and closed when nobody asks any more. Messages
are in Google's Protobuf format (https://assets.upstox.com/feed/market-data-feed/v3/MarketDataFeed.proto); the few fields
used here are read by `decode`. Mode "option_greeks" brings the best bid and ask, last trade, volume and open interest.
"""
import datetime as dt
import json
import logging
import struct
import threading
import time
import uuid
from typing import Dict, List, NamedTuple, Optional, Tuple

from websockets.sync.client import connect

from .. import config, expiry, net
from ..instruments import Instrument
from ..net import UpstreamError, breaker, safe_error

log = logging.getLogger("paperdesk.upstox")
AUTHORIZE = "https://api.upstox.com/v3/feed/market-data-feed/authorize"
MOST = 1900            # contracts at once. Published: 2,000 for each mode when two modes are used together
QUIET = 8.0            # seconds without a message about a chain after which it is fetched the ordinary way again
DEAD = 20.0            # seconds without any message after which the connection is given up
UNUSED = 90.0          # seconds after which a chain nobody asks for is dropped (the recorder asks once a minute)
OPEN = 2               # MarketStatus.NORMAL_OPEN
SETTLED = 3.0          # seconds after which prices that have still not arrived are not waited for
PROVEN = 60.0          # seconds a connection must work before earlier failures are forgotten
OVERLAP = 3.0          # a fetched chain may be this much older than the moment it arrived

_br = breaker("upstox-stream", threshold=1, cooldown=300)


# ------------------------------------------------------------------ the format
def _fields(buf: bytes):
    """(number, value) of each field of a message: int, float, or bytes for text and for a message inside."""
    i, n = 0, len(buf)

    def varint():
        nonlocal i
        out = shift = 0
        while True:
            b = buf[i]
            i += 1
            out |= (b & 127) << shift
            if b < 128:
                return out
            shift += 7
            if shift > 63:
                raise ValueError("number too long")
    while i < n:
        tag = varint()
        kind = tag & 7
        if kind == 0:
            v = varint()
        elif kind in (1, 5):
            size = 8 if kind == 1 else 4
            v = struct.unpack_from("<d" if kind == 1 else "<f", buf, i)[0]
            i += size
        elif kind == 2:
            size = varint()
            v = buf[i:i + size]
            i += size
        else:
            raise ValueError(f"unknown field type {kind}")
        if i > n:
            raise ValueError("message cut short")
        yield tag >> 3, v


def _tick(buf: bytes) -> dict:
    """One instrument's news. Only what was sent is in it: zeros are left out by the format, so a side of the book
    that is empty comes as None, and a missing volume or open interest as no entry."""
    out: dict = {}
    for n, v in _fields(buf):
        if n == 1:
            _trade(v, out)
        elif n == 3:
            for m, w in _fields(v):
                if m == 1:
                    _trade(w, out)
                elif m == 2:
                    q = dict(_fields(w))
                    out["bid"], out["ask"] = q.get(2) or None, q.get(4) or None
                elif m in (4, 5, 6):
                    out[{4: "volume", 5: "oi", 6: "iv"}[m]] = w
    return out


def _trade(buf: bytes, out: dict) -> None:
    x = dict(_fields(buf))
    out["ltp"], out["close"] = x.get(1) or None, x.get(4) or None


def decode(buf: bytes) -> Tuple[Dict[str, dict], Dict[str, int]]:
    """({instrument: what is new}, {segment of the exchange: its status}) of one message."""
    ticks, status = {}, {}
    for n, v in _fields(buf):
        if n == 2:
            x = dict(_fields(v))
            ticks[x[1].decode()] = _tick(x.get(2, b""))
        elif n == 4:
            for m, w in _fields(v):
                if m == 1:
                    x = dict(_fields(w))
                    status[x[1].decode()] = x.get(2, 0)
    return ticks, status


# ------------------------------------------------------------------ what is known
class Book:
    """The option chain of one expiry."""

    def __init__(self, spot: str, legs: Dict[Tuple[float, str], str]):
        self.spot, self.legs = spot, legs
        self.keys = frozenset(legs.values())
        self.asked = time.time()
        self.at = 0.0          # when one of its prices last arrived
        self.n = 0             # how often that has happened
        self.first = 0.0       # when the first of them arrived
        self.ready = False     # what was asked for has arrived


class Tick(NamedTuple):
    at: float
    q: dict


_lock = threading.Lock()                  # for the books and the thread; prices are replaced whole, and read without it
_books: Dict[Tuple[str, str], Book] = {}
_ticks: Dict[str, Tick] = {}
_status: Dict[str, int] = {}
_thread: Optional[threading.Thread] = None
_stop = threading.Event()


def _reset() -> None:
    """Forget every price: after a pause in the connection none of them can be relied on."""
    _ticks.clear()
    _status.clear()
    for b in list(_books.values()):
        b.ready, b.at, b.first = False, 0.0, 0.0


def _session_open() -> bool:
    return expiry.session("IN", "index")["state"] == "open"


def enabled() -> bool:
    return config.STREAM and bool(config.UPSTOX_TOKEN)


def watch(inst: Instrument, day: dt.date, spot: str, legs: Dict[Tuple[float, str], str]) -> None:
    """Have this chain sent from now on, if there is room for it."""
    if not enabled() or not legs or not _session_open():
        return
    at = (inst.sym, day.isoformat())
    with _lock:
        b = _books.get(at)
        if b is None or b.keys != frozenset(legs.values()):      # new, or strikes were added
            if len(legs) + sum(len(x.legs) for k, x in _books.items() if k != at) > MOST:
                return
            _books[at] = b = Book(spot, legs)
        b.asked = time.time()
        _start()


def _start() -> None:
    global _thread
    if not (_thread and _thread.is_alive()) and _br.available() and not _stop.is_set():
        _thread = threading.Thread(target=_run, name="upstox-stream", daemon=True)
        _thread.start()


def _live(inst: Instrument, code: str) -> Optional[Book]:
    b = _books.get((inst.sym, code))
    if not b or not b.ready or time.time() - b.at > QUIET or not enabled() or not _session_open():
        return None
    return b if _status.get("NSE_FO" if inst.nse else "BSE_FO", OPEN) == OPEN else None


def version(inst: Instrument, code: str) -> Optional[int]:
    b = _live(inst, code)
    return b.n if b else None


def running() -> bool:
    """Whether prices are arriving right now."""
    now = time.time()
    return any(b.ready and now - b.at < QUIET for b in list(_books.values()))


def price(key: str) -> Optional[dict]:
    """{'price', 'prev'} of an index or share whose options are being sent."""
    t = _ticks.get(key)
    if not t or not t.q.get("ltp") or time.time() - t.at > QUIET or not _session_open():
        return None
    return {"price": t.q["ltp"], "prev": t.q.get("close")}


def chain(inst: Instrument, day: dt.date, base: dict, lot: float) -> Optional[dict]:
    """`base`, a chain as upstox.chain gives it, with every price that has arrived since."""
    b = _live(inst, day.isoformat())
    spot = price(b.spot) if b else None
    if not b or not spot:
        return None
    at, since = b.at, base["fetched"] / 1000 - OVERLAP
    rows = {k: dict(row) for k, row in base["rows"].items()}
    for (k, cp), key in b.legs.items():
        t = _ticks.get(key)
        if t and t.at >= since and k in rows:
            rows[k][cp] = _leg(t.q, rows[k].get(cp) or {}, lot)
    return {**base, "spot": spot["price"], "rows": rows, "fetched": int(max(at * 1000, base["fetched"])), "stale": False, "streamed": True}


def _leg(t: dict, was: dict, lot: float) -> dict:
    """A quote as upstox._leg makes it. Open interest of the day before is not sent: it is in the fetched chain."""
    ltp, close, oi = t.get("ltp"), t.get("close"), t["oi"] / lot if "oi" in t else was.get("oi")
    volume = t["volume"] / lot if "volume" in t else was.get("volume")
    before = was["oi"] - was["oi_chg"] if was.get("oi") is not None and was.get("oi_chg") is not None else None
    return {"ltp": ltp, "bid": t.get("bid"), "ask": t.get("ask"), "iv": t["iv"] * 100 if t.get("iv") else was.get("iv"),
            "oi": oi, "oi_chg": None if oi is None or before is None else oi - before, "volume": volume,
            "chg_pct": (ltp / close - 1) * 100 if ltp and close and volume else None}


def _take(message: bytes, now: float) -> None:
    ticks, status = decode(message)
    _status.update(status)
    for key, q in ticks.items():
        old = _ticks.get(key)
        _ticks[key] = Tick(now, {**old.q, **q} if old else q)
    if not ticks:
        return
    for b in list(_books.values()):
        if b.spot in ticks or not b.keys.isdisjoint(ticks):
            b.at, b.n = now, b.n + 1
            b.first = b.first or now
            if not b.ready and b.spot in _ticks:      # contracts that never traded may not be sent at all: the fetched chain has them
                have = sum(k in _ticks for k in b.keys)
                b.ready = have == len(b.keys) or (now - b.first > SETTLED and have * 2 >= len(b.keys))


# ------------------------------------------------------------------ the connection
def _request(method: str, keys: List[str], mode: str) -> bytes:
    data = {"instrumentKeys": keys, **({"mode": mode} if method == "sub" else {})}
    return json.dumps({"guid": uuid.uuid4().hex, "method": method, "data": data}).encode()      # sent as binary, or it is ignored


def _address() -> str:
    """The address of today's feed. It holds a code that works once, so the token itself is sent only to the API."""
    r = net.get(AUTHORIZE, headers={"Accept": "application/json", "Authorization": f"Bearer {config.UPSTOX_TOKEN}"}, timeout=(4, 10))
    r.raise_for_status()
    url = str((r.json().get("data") or {}).get("authorized_redirect_uri") or "")
    if not url.startswith("wss://"):
        raise UpstreamError("Upstox gave no address for its live feed")
    return url


def _wanted() -> Dict[str, str]:
    """{instrument: mode} of every chain in use."""
    now = time.time()
    with _lock:
        for k in [k for k, b in _books.items() if now - b.asked > UNUSED]:
            del _books[k]
        books = list(_books.values())
    return {**{k: "option_greeks" for b in books for k in b.keys}, **{b.spot: "ltpc" for b in books}}


def _follow(ws) -> None:
    """Keep the prices up to date until nothing is wanted any more. Raises when the connection is of no more use."""
    have: Dict[str, str] = {}
    began = last = time.time()
    while not _stop.is_set() and _session_open():
        want = _wanted()
        if not want:
            return
        if want != have:
            gone = [k for k in have if k not in want]
            if gone:
                ws.send(_request("unsub", gone, ""))
            for mode in ("ltpc", "option_greeks"):
                new = [k for k, m in want.items() if m == mode and k not in have]
                if new:
                    ws.send(_request("sub", new, mode))
            for k in gone:
                _ticks.pop(k, None)
            have = want
        try:
            message = ws.recv(timeout=0.25)
        except TimeoutError:
            if time.time() - last > DEAD:
                raise UpstreamError(f"Upstox's live feed has been silent for {DEAD:g} s") from None
            continue
        last = time.time()
        if isinstance(message, bytes):
            _take(message, last)
            if last - began > PROVEN and _br.fails:
                _br.ok()      # only now: a feed that connects and then falls silent must be tried less and less often


def _run() -> None:
    try:
        with connect(_address(), open_timeout=10, close_timeout=2, max_size=16 * 1024 * 1024) as ws:
            log.info("Upstox's live feed is connected")
            _follow(ws)
        log.info("Upstox's live feed is closed: %s", "the server stops" if _stop.is_set() else "nobody needs it" if _session_open() else "the market is closed")
    except Exception as e:  # noqa: BLE001 - chains are fetched the ordinary way meanwhile, and the next one asked for tries again
        _br.fail(e)
        log.warning("Upstox's live feed ended: %s", safe_error(e))
    finally:
        _reset()


def close() -> None:
    """The server stops."""
    _stop.set()
    t = _thread
    if t and t.is_alive():
        t.join(3)
