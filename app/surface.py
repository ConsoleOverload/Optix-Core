"""Volatility by strike from the last real option prices: what an estimate starts from while an exchange is
not answering, and for SENSEX as long as no broker is set up on the server.

An option's price goes out of date within seconds, because the underlying moves. The volatility in that price
changes much more slowly. So the last real price of each option is turned into its volatility, and that is
priced again at the underlying's price of now. At an unchanged price and time this gives the last real price.

When the underlying moves, the curve of volatilities moves along with it: a strike gets the volatility that the
strike equally far from the price had before. Tried on the closes of four pairs of days in December 2026 (3,300
options within 6% of the price), that was off by 20-26% (median) a whole day later, against 22-38% with the
volatilities left where they were, and 68-112% with a volatility guessed from the underlying's own history.

Options do not see the underlying quite where the index stands (see seen_spot). Volatilities are worked out from where
they see it. The gap between the two belongs to its day: tried on 14 days of closes in December 2026 (7,600 options of
8 names), estimates for the day after were off by 5.6% (median) without it, 6.6% with it, and 6.7% with volatilities
worked out from the index itself.
"""
import bisect
import datetime as dt
import math
import statistics
from typing import Dict, NamedTuple, Optional, Tuple

from . import bs, expiry, tape
from .instruments import Instrument
from .net import CACHE
from .providers import closes

LOW, HIGH = 0.03, 3.0          # volatilities outside this come from a price that means nothing
FIRM = 0.10                    # a gap between bid and ask wider than this share of the price says little about the price
_done: Dict[tuple, tuple] = {}
_solved: Dict[tuple, Tuple[int, tuple]] = {}


class Anchor(NamedTuple):
    rows: Dict[float, dict]      # strike -> {'C': {'iv': %}, 'P': {'iv': %}}
    spot: float                  # the underlying's price at that time
    at: int                      # when the prices were real, ms
    what: str                    # e.g. "NSE prices of 11:21 IST"
    premium: float = 1.0         # where the options saw the underlying, as a multiple of `spot`; 1 once that day is over

    def moved(self, S: float) -> Dict[float, dict]:
        """The rows for an underlying that now stands at S."""
        if S == self.spot:
            return self.rows
        ks, out = sorted(self.rows), {}
        for K in ks:
            x = K * self.spot / S
            i = bisect.bisect_left(ks, x)
            lo, hi = ks[max(0, i - 1)], ks[min(i, len(ks) - 1)]
            w = min(1.0, max(0.0, (x - lo) / (hi - lo))) if hi > lo else 0.0
            out[K] = {s: {"iv": self.rows[lo][s]["iv"] * (1 - w) + self.rows[hi][s]["iv"] * w} for s in "CP"}
        return out


def price_of(q: Optional[dict]) -> Optional[float]:
    """What an option is worth going by its quote: the middle of bid and ask, else the last trade."""
    q = q or {}
    bid, ask = q.get("bid"), q.get("ask")
    return (bid + ask) / 2 if bid and ask and ask >= bid else q.get("ltp") or q.get("mark")


def seen_spot(px: Dict[float, Dict[str, float]], S: float, T: float, r: float) -> float:
    """What the underlying must stand at for calls and puts to be worth what they are (put-call parity). It differs a
    little from the index: options follow the futures, which carry a premium and trade a quarter of an hour longer.
    Volatilities worked out with it are the same for the call and the put of a strike."""
    ks = sorted((k for k, x in px.items() if x.get("C") and x.get("P")), key=lambda k: abs(k - S))[:5]
    v = statistics.median(k * math.exp(-r * T) + px[k]["C"] - px[k]["P"] for k in ks) if len(ks) > 1 else S
    return v if abs(v / S - 1) < 0.02 else S


def _iv(px: Optional[float], S: float, K: float, T: float, cp: str, r: float) -> Optional[float]:
    if not px or px - bs.intrinsic(S, K, cp) < max(0.05, S * 1e-6):      # nothing but intrinsic value left in it
        return None
    v = bs.implied_vol(px, S, K, T, cp, r)
    return v if v and LOW < v < HIGH else None


def vols(prices: Dict[float, Dict[str, float]], S: float, T: float, r: float) -> Dict[float, dict]:
    """Volatility of both options at every strike. The one out of the money leads: it is the one that trades.
    The other keeps its own only if the two roughly agree. Gaps are filled from the strikes on either side (`fill`)."""
    own = {}
    for K, px in prices.items():
        c, p = (_iv(px.get(s), S, K, T, s, r) for s in "CP")
        lead, other = (c, p) if K >= S else (p, c)
        if not lead and abs(K / S - 1) > 0.05:
            continue                                  # deep in the money without a counterpart: often an old trade
        lead = lead or other
        if lead:
            other = other if other and abs(other / lead - 1) < 0.4 else lead
            own[K] = (lead, other) if K >= S else (other, lead)
    if len(own) < 3:
        return {}
    known, out = sorted(own), {}
    for K in prices:
        if K in own:
            c, p = own[K]
        else:
            lo, hi = max((k for k in known if k < K), default=None), min((k for k in known if k > K), default=None)
            if lo is None or hi is None:
                c = p = sum(own[known[0] if lo is None else known[-1]]) / 2
            else:
                w = (K - lo) / (hi - lo)
                c, p = (a + (b - a) * w for a, b in zip(own[lo], own[hi]))
        fill = {} if K in own else {"fill": True}
        out[K] = {"C": {"iv": c * 100, **fill}, "P": {"iv": p * 100, **fill}}
    return out


def _firm(q: Optional[dict]) -> Optional[float]:
    """The middle of bid and ask, if they are close enough together to say what the option is worth."""
    bid, ask = (q or {}).get("bid"), (q or {}).get("ask")
    return (bid + ask) / 2 if bid and ask and 0 <= ask - bid <= FIRM * ask else None


def solve(rows: Dict[float, dict], S: float, T: float, r: float) -> Tuple[Dict[float, dict], Optional[float]]:
    """(a live chain with the volatility that each option's own price implies; the underlying as the options see it).

    The volatilities and Greeks that come with a chain are left aside. NSE works them out from the index, but options
    follow the futures: on 14 chains of 31 December 2026 the call and the put of one strike came out 3.1 points apart on
    average, up to 6.2, where they have to agree. Worked out from where the options see the underlying, it was 0.07.

    Marked in the rows: `calc`, worked out from the prices at that strike; `fill`, taken from the strikes around it, because
    it has no price that tells. With too few prices the chain is returned as it is, and None."""
    quoted = {k: {s: v for s, q in row.items() if (v := _firm(q))} for k, row in rows.items()}
    prices = {k: {s: v for s, q in row.items() if (v := price_of(q))} for k, row in rows.items()}
    if sum(len(x) == 2 for x in quoted.values()) >= 2:
        seen = seen_spot(quoted, S, T, r)
    elif any((q or {}).get("bid") or (q or {}).get("ask") for row in rows.values() for q in row.values()):
        seen = S      # quoted, but so loosely that last trades from different hours would be compared
    else:
        seen = seen_spot(prices, S, T, r)      # a source without bid and ask
    v = vols(prices, seen, T, r)
    if not v:
        return rows, None
    none = dict.fromkeys(("delta", "gamma", "theta", "vega"))      # they belonged to the other volatility
    return {k: {s: {**q, **none, "calc" if prices[k].get(s) and "fill" not in v[k][s] else "fill": True, "iv": v[k][s]["iv"]}
                for s, q in row.items()} for k, row in rows.items()}, seen


def solved(key: tuple, stamp: int, rows: Dict[float, dict], S: float, ts: int, r: float) -> Tuple[Dict[float, dict], Optional[float]]:
    """`solve` for a contract that expires at ts, done once for each chain received. stamp: when that was."""
    done = _solved.get(key)
    if not done or done[0] != stamp:
        if len(_solved) > 200:
            _solved.clear()
        done = _solved[key] = (stamp, solve(rows, S, bs.years_to(ts, expiry.now_ms()), r))
    return done[1]


def _clock(ms: int) -> str:
    t = dt.datetime.fromtimestamp(ms / 1000, expiry.IST)
    return t.strftime("%H:%M IST") if t.date() == dt.datetime.now(expiry.IST).date() else f"{t.day} {t:%b, %H:%M IST}"


def _day(ms: int) -> dt.date:
    return dt.datetime.fromtimestamp(ms / 1000, expiry.IST).date()


def _candidates(inst: Instrument, code: str):
    """(when, where from, spot then, {strike: {'C': price, 'P': price}}), newest first."""
    from . import brokers, history      # which import this module
    day, seen = dt.date.fromisoformat(code), brokers.last_seen(inst, code)
    hit = CACHE.peek(("nse_chain", inst.nse, code)) if inst.nse else None
    if hit:
        seen.append((hit[1]["as_of"] or int(hit[0] * 1000), hit[1]["spot"], hit[1]["rows"], "NSE"))
    snap = tape.latest(inst.sym, code)
    if snap:
        seen.append((snap.t, snap.spot, snap.rows, snap.src))
    traded = history.last_trades(inst, day)
    if traded:
        seen.append(traded)
    for t, spot, rows, who in sorted(seen, key=lambda x: -x[0]):
        yield t, f"{who} prices of {_clock(t)}", spot, {k: {s: px for s in "CP" if (px := price_of(q.get(s)))} for k, q in rows.items()}
    found = closes.book(inst)
    if found and day in found[1].exps:
        t = expiry.nse_close(found[0])
        yield t, f"{'NSE' if inst.nse else 'BSE'} closing prices of {found[0].day} {found[0]:%b}", found[1].spot, found[1].exps[day]


def anchor(inst: Instrument, code: str, ts: int, r: float) -> Optional[Anchor]:
    """The newest usable volatilities of one NSE or BSE expiry."""
    if inst.desk != "IN":
        return None
    for t, what, spot, prices in sorted(_candidates(inst, code), key=lambda c: -c[0]):
        key = (inst.sym, code, t)
        done = _done.get(key)
        if done is None:
            T = bs.years_to(ts, t)
            seen = seen_spot(prices, spot, T, r)
            if len(_done) > 300:
                _done.clear()
            done = _done[key] = (vols(prices, seen, T, r), seen / spot)
        rows, premium = done
        if rows:
            return Anchor(rows, spot, t, what, premium if _day(t) == _day(expiry.now_ms()) else 1.0)
    return None
