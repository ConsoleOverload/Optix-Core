"""Live prices of NSE and BSE options from the owner's own broker account: Groww, Zerodha or Upstox, whichever has
credentials on the server, in the order of BROKERS. They are the exchange's prices of this moment, where NSE's website
is often late or refuses to answer.

Each provider module offers the same few functions: enabled(), expiries(inst), chain(inst, day, ttl, lot) and
prices([inst, ...]). What they do not all give is added here: when the prices last changed, and the volatility that
each option's own price implies.
"""
import datetime as dt
import threading
import time
from types import ModuleType
from typing import Dict, List, Optional, Tuple

from . import bs, config, expiry, surface
from .instruments import ALL, Instrument
from .net import CACHE, UpstreamError
from .providers import groww, upstox, zerodha

MODULES = {"groww": groww, "zerodha": zerodha, "upstox": upstox}
COST = {"groww": 0.3, "zerodha": 1.3, "upstox": 1.2}      # seconds that one more chain has to wait to stay within the budget
RECENT = 25.0                                             # a chain asked for within this many seconds is being watched
RATE = 0.065                                              # as market.RATE["INR"]
_watched: Dict[Tuple[str, str], float] = {}
_changed: Dict[tuple, Tuple[int, int]] = {}               # (broker, symbol, expiry) -> (what the prices were, since when)
_solved: Dict[tuple, Tuple[int, tuple]] = {}
_batch = threading.Lock()
_asked: Dict[str, float] = {}
_got: Dict[Tuple[str, str], Tuple[float, dict]] = {}
_BY_SYM = {i.sym: i for i in ALL}


def _name(b: ModuleType) -> str:
    return b.__name__.rsplit(".", 1)[1]


def enabled() -> List[ModuleType]:
    return [MODULES[n] for n in config.BROKERS if n in MODULES and MODULES[n].enabled()]


def names() -> List[str]:
    return [b.NAME for b in enabled()]


def venue(b: ModuleType, inst: Instrument) -> str:
    return f"{'NSE' if inst.nse else 'BSE'} via {b.NAME}"


def _shut() -> bool:
    return expiry.session("IN", "index")["state"] == "closed"


def ttl(b: ModuleType, inst: Instrument, day: dt.date) -> float:
    """How long a chain is kept: as short as the broker's limits allow for the number of chains being watched."""
    now = time.time()
    _watched[inst.sym, day.isoformat()] = now
    for k in [k for k, t in list(_watched.items()) if now - t > RECENT]:
        _watched.pop(k, None)
    return max(config.BROKER_TTL, 60.0) if _shut() else max(config.BROKER_TTL, COST[_name(b)] * len(_watched))


def _since(key: tuple, c: dict) -> int:
    """When these prices last changed. A broker without time stamps goes on answering on an exchange holiday, with the
    prices of the day before: they must not pass for new ones."""
    print_ = hash((c["spot"], tuple((k, s, q.get("ltp"), q.get("volume")) for k, row in c["rows"].items() for s, q in row.items())))
    was = _changed.get(key)
    if not was or was[0] != print_:
        if len(_changed) > 500:
            _changed.clear()
        was = _changed[key] = (print_, c["fetched"])
    return was[1]


def _with_vols(key: tuple, c: dict, ts: int) -> Tuple[dict, Optional[float]]:
    """(rows with the volatility each option's own price implies, marked `calc`; the underlying as the options see it),
    for a broker that gives none. Otherwise the rows as they are, and None."""
    rows = c["rows"]
    if any(q.get("iv") for row in rows.values() for q in row.values()):
        return rows, None
    done = _solved.get(key)
    if not done or done[0] != c["fetched"]:
        near = {k: {s: px for s, q in rows[k].items() if (px := surface.price_of(q))} for k in sorted(rows, key=lambda k: abs(k - c["spot"]))[:120]}
        T = bs.years_to(ts, expiry.now_ms())
        seen = surface.seen_spot(near, c["spot"], T, RATE)
        v = surface.vols(near, seen, T, RATE)
        out = {k: {s: {**q, "iv": v[k][s]["iv"], "calc": True} if k in v else q for s, q in row.items()} for k, row in rows.items()}
        if len(_solved) > 200:
            _solved.clear()
        done = _solved[key] = (c["fetched"], (out, seen))
    return done[1]


def expiries(b: ModuleType, inst: Instrument) -> List[dt.date]:
    return b.expiries(inst)


def chain(b: ModuleType, inst: Instrument, day: dt.date, lot: float) -> Dict:
    """{'spot', 'rows', 'seen' (see _with_vols), 'as_of' (when the prices are from, ms), 'fetched', 'stale'}. Raises when
    the broker is away."""
    c, key = b.chain(inst, day, ttl(b, inst, day), lot), (_name(b), inst.sym, day.isoformat())
    as_of, now = c.get("as_of") or _since(key, c), expiry.now_ms()
    if expiry.session("IN", inst.kind, now)["state"] != "open":
        as_of = min(as_of, expiry.last_close(now))
    rows, seen = _with_vols(key, c, expiry.nse_ts(day, inst.kind == "stock"))
    return {**c, "rows": rows, "seen": seen, "as_of": as_of}


def last_seen(inst: Instrument, code: str) -> List[tuple]:
    """[(when, spot, rows, where from)] of what is still in memory: a start for an estimate when everything is away."""
    out = []
    for n, b in MODULES.items():
        hit = CACHE.peek((n, inst.sym, code))
        if hit:
            out.append((int(hit[0] * 1000), hit[1]["spot"], hit[1]["rows"], venue(b, inst)))
    return out


def price(inst: Instrument) -> Optional[dict]:
    """{'price', 'prev' (close before, or None), 'fetched', 'source'} of an index or share. Prices asked for at about
    the same time travel in one request. None when no broker is set up."""
    error: Optional[Exception] = None
    for b in enabled():
        n = _name(b)
        _asked[inst.sym] = time.time()
        with _batch:
            now, keep = time.time(), max(config.SPOT_TTL / 2, COST[n]) if not _shut() else 60.0
            hit = _got.get((n, inst.sym))
            if not hit or now - hit[0] > keep:
                want = [inst, *(_BY_SYM[s] for s, t in list(_asked.items()) if now - t < RECENT and s != inst.sym)][:50]
                try:
                    for s, p in b.prices(want).items():
                        _got[n, s] = (now, p)
                except Exception as e:  # noqa: BLE001 - the next broker, or the caller's other sources
                    error = e
                    continue
                hit = _got.get((n, inst.sym))
            if hit:
                return {**hit[1], "fetched": int(hit[0] * 1000), "source": venue(b, inst)}
    if error:
        raise UpstreamError(str(error))
    return None
