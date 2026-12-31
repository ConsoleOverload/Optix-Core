"""Gamma exposure: how much of the underlying option dealers would have to trade to stay hedged when its
price moves, by strike, for one expiry. Worked out only when somebody opens the view.

It rests on an assumption nobody can check from public data: that dealers hold the calls and are short the
puts. Open interest does not say who is on which side. The answer names the assumption, and the page shows it.

Values are money per 1% move: gamma x open interest x contract size x price squared x 1%.
"""
import math
import statistics
from typing import Dict, List, Optional, Tuple

from . import bs, config, expiry, market
from .instruments import Instrument
from .net import ahead
from .providers import crypto

REACH = 0.12           # strikes further than this from spot have next to no gamma
GRID = 48              # prices tried when looking for the level where the sign changes


def _quotes(inst: Instrument, code: str) -> Tuple[float, Dict[float, dict], int, str, Optional[float]]:
    """(spot, every listed strike, data time, venue, the underlying as the options see it if that is known) of an expiry,
    from the exchange. Raises without a live source."""
    if inst.desk == "IN":
        return market.live_quotes(inst, code)
    day, delta = expiry.code_date(code), code.endswith(expiry.DELTA)
    if inst.kind != "crypto":
        raise market.NoData(f"No exchange reports open interest for {inst.sym} on a free feed, so its gamma exposure is unknown.")
    c = (crypto.delta_options if delta else crypto.bybit_options)(inst.sym, config.CHAIN_TTL)
    if day not in c["chains"]:
        raise market.NoData("That expiry is not listed.")
    return market.get_spot(inst)["price"], c["chains"][day], c["fetched"], "Delta India" if delta else "Bybit", None


def _iv(row: dict, side: str) -> Optional[float]:
    """Of the option that is out of the money if it has one: that is where the market quotes volatility best."""
    for s in (side, "P" if side == "C" else "C"):
        v = market._pos((row.get(s) or {}).get("iv"))
        if v:
            return v / 100
    return None


def _book(spot: float, rows: Dict[float, dict], size: float) -> List[Tuple[float, float, float, float]]:
    """[(strike, volatility, calls, puts)] near spot; calls and puts in units of the underlying."""
    out = []
    for k in sorted(rows):
        if abs(k / spot - 1) > REACH:
            continue
        iv = _iv(rows[k], "C" if k >= spot else "P")
        c, p = (max(0.0, market._finite((rows[k].get(s) or {}).get("oi")) or 0.0) * size for s in "CP")
        if iv and (c or p):
            out.append((k, iv, c, p))
    return out


def _gamma(S: float, k: float, iv: float, root: float) -> float:
    v = iv * root
    return math.exp(-0.5 * (math.log(S / k) / v + 0.5 * v) ** 2) / (2.5066282746310002 * S * v)


def _net(S: float, book: list, root: float) -> float:
    return sum((c - p) * _gamma(S, k, iv, root) for k, iv, c, p in book) * S * S * 0.01


def _flip(spot: float, book: list, root: float) -> Optional[float]:
    """The price nearest to spot at which net exposure changes sign, or None within reach."""
    xs = [spot * (1 + REACH * 0.6 * (2 * i / GRID - 1)) for i in range(GRID + 1)]
    ys, found = [_net(x, book, root) for x in xs], []
    for a, b, x, y in zip(ys, ys[1:], xs, xs[1:]):
        if a * b < 0:
            found.append(x + (y - x) * a / (a - b))
    return round(min(found, key=lambda x: abs(x - spot)), 2) if found else None


def _at_delta(spot: float, rows: Dict[float, dict], T: float, side: str, r: float) -> Optional[float]:
    """Volatility (%) of the listed option whose delta is nearest to 0.25."""
    best = None
    for k, row in rows.items():
        if abs(k / spot - 1) > 0.4 or (k < spot if side == "C" else k > spot):
            continue
        v = market._pos((row.get(side) or {}).get("iv"))
        if v:
            d = abs(abs(bs.greeks(spot, k, T, v / 100, side, r)["delta"]) - 0.25)
            if d < 0.1 and (best is None or d < best[0]):
                best = (d, v)
    return best[1] if best else None


def exposure(inst: Instrument, code: str) -> dict:
    try:
        spot, rows, when, venue, seen = _quotes(inst, code)
    except (ValueError, market.NoData):
        raise
    except Exception:
        raise market.NoData("The exchange is not answering right now.") from None
    now, ts = expiry.now_ms(), market.expiry_ts(inst, code)
    if ts is None or ts <= now:
        raise market.NoData("That expiry has passed.")
    T = bs.years_to(ts, now)
    root = math.sqrt(T)
    # Indian open interest is counted in lots, that of Bybit and Delta in coins
    book = _book(spot, rows, market._lot(inst, code) if inst.desk == "IN" else 1.0)
    if len(book) < 3:
        raise market.NoData("Too few strikes have open interest and a volatility to work out gamma exposure.")
    # Prices here are those of the index. Options see it at `shift` times that, which is the same as strikes further away
    shift, r = (seen or spot) / spot, market.RATE[inst.currency]
    book = [(k / shift, iv, c, p) for k, iv, c, p in book]
    k100 = spot * spot * 0.01
    strikes = [{"k": round(k * shift, 6), "c": round(c * g * k100, 2), "p": round(-p * g * k100, 2)} for k, iv, c, p in book for g in [_gamma(spot, k, iv, root)]]
    top, low = max(strikes, key=lambda x: x["c"]), min(strikes, key=lambda x: x["p"])
    put, call = (_at_delta(spot * shift, rows, T, s, r) for s in "PC")
    return {"sym": inst.sym, "expiry": code, "spot": spot, "data_time": when, "venue": venue, "strikes": strikes,
            "net": round(sum(x["c"] + x["p"] for x in strikes), 2), "flip": _flip(spot, book, root), "call_wall": top["k"] if top["c"] else None, "put_wall": low["k"] if low["p"] else None,
            "skew": {"put": round(put, 2), "call": round(call, 2), "gap": round(put - call, 2)} if put and call else None,
            "smile": [[round(k * shift, 6), round(iv * 100, 2)] for k, iv, _, _ in book]}


def term(inst: Instrument) -> dict:
    """At-the-money volatility of the nearest expiries: [{code, label, ts, iv}]."""
    exps = market.get_chain(inst, None, 5)["expiries"][:5 if inst.kind == "crypto" else 4]
    ahead(*[lambda c=e["code"]: _quotes(inst, c) for e in exps[1:]])
    out = []
    for e in exps:
        try:
            spot, rows, *_ = _quotes(inst, e["code"])
        except Exception:  # noqa: BLE001 - one missing expiry leaves a gap, not an error
            continue
        ivs = [v for k in sorted(rows, key=lambda k: abs(k - spot))[:5] for s in "CP" if (v := market._pos((rows[k].get(s) or {}).get("iv")))]
        if ivs:
            out.append({"code": e["code"], "label": e["label"], "ts": e["ts"], "iv": round(statistics.median(ivs), 2)})
    return {"sym": inst.sym, "term": out}
