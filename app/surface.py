"""Volatility by strike from the last real option prices: what an estimate starts from while an exchange is
not answering, and always for SENSEX, whose live option prices nobody offers for free.

An option's price goes out of date within seconds, because the underlying moves. The volatility in that price
changes much more slowly. So the last real price of each option is turned into its volatility, and that is
priced again at the underlying's price of now. At an unchanged price and time this gives the last real price.

When the underlying moves, the curve of volatilities moves along with it: a strike gets the volatility that the
strike equally far from the price had before. Tried on the closes of four pairs of days in December 2026 (3,300
options within 6% of the price), that was off by 20-26% (median) a whole day later, against 22-38% with the
volatilities left where they were, and 68-112% with a volatility guessed from the underlying's own history.
"""
import bisect
import datetime as dt
from typing import Dict, NamedTuple, Optional

from . import bs, expiry, tape
from .instruments import Instrument
from .net import CACHE
from .providers import closes

LOW, HIGH = 0.03, 3.0          # volatilities outside this come from a price that means nothing
_done: Dict[tuple, dict] = {}


class Anchor(NamedTuple):
    rows: Dict[float, dict]      # strike -> {'C': {'iv': %}, 'P': {'iv': %}}
    spot: float                  # the underlying's price at that time
    at: int                      # when the prices were real, ms
    what: str                    # e.g. "NSE prices of 11:21 IST"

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


def _price(q: Optional[dict]) -> Optional[float]:
    q = q or {}
    bid, ask = q.get("bid"), q.get("ask")
    return (bid + ask) / 2 if bid and ask and ask >= bid else q.get("ltp") or q.get("mark")


def _iv(px: Optional[float], S: float, K: float, T: float, cp: str, r: float) -> Optional[float]:
    if not px or px - bs.intrinsic(S, K, cp) < max(0.05, S * 1e-6):      # nothing but intrinsic value left in it
        return None
    v = bs.implied_vol(px, S, K, T, cp, r)
    return v if v and LOW < v < HIGH else None


def vols(prices: Dict[float, Dict[str, float]], S: float, T: float, r: float) -> Dict[float, dict]:
    """Volatility of both options at every strike. The one out of the money leads: it is the one that trades.
    The other keeps its own only if the two roughly agree. Gaps are filled from the strikes on either side."""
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
        out[K] = {"C": {"iv": c * 100}, "P": {"iv": p * 100}}
    return out


def _clock(ms: int) -> str:
    t = dt.datetime.fromtimestamp(ms / 1000, expiry.IST)
    return t.strftime("%H:%M IST") if t.date() == dt.datetime.now(expiry.IST).date() else f"{t.day} {t:%b, %H:%M IST}"


def _candidates(inst: Instrument, code: str):
    """(when, where from, spot then, {strike: {'C': price, 'P': price}}), newest first."""
    day = dt.date.fromisoformat(code)
    if inst.nse:
        seen = []
        hit = CACHE.peek(("nse_chain", inst.nse, code))
        if hit:
            seen.append((hit[1]["as_of"] or int(hit[0] * 1000), hit[1]["spot"], hit[1]["rows"]))
        snap = tape.latest(inst.sym, code)
        if snap:
            seen.append((snap.t, snap.spot, snap.rows))
        for t, spot, rows in sorted(seen, key=lambda x: -x[0]):
            yield t, f"NSE prices of {_clock(t)}", spot, {k: {s: px for s in "CP" if (px := _price(q.get(s)))} for k, q in rows.items()}
    found = closes.book(inst)
    if found and day in found[1].exps:
        t = expiry.nse_ts(found[0])
        yield t, f"{'NSE' if inst.nse else 'BSE'} closing prices of {found[0].day} {found[0]:%b}", found[1].spot, found[1].exps[day]


def anchor(inst: Instrument, code: str, ts: int, r: float) -> Optional[Anchor]:
    """The newest usable volatilities of one NSE or BSE expiry."""
    if inst.desk != "IN":
        return None
    for t, what, spot, prices in sorted(_candidates(inst, code), key=lambda c: -c[0]):
        key = (inst.sym, code, t)
        rows = _done.get(key)
        if rows is None:
            rows = vols(prices, spot, bs.years_to(ts, t), r)
            if len(_done) > 300:
                _done.clear()
            _done[key] = rows
        if rows:
            return Anchor(rows, spot, t, what)
    return None
