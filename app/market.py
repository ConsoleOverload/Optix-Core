"""Unified market data: spot, option chains (live or Black-Scholes model) and settlement prices.

Every chain response has the same shape whatever the source. Each cell says where its mark, IV
and Greeks came from (exchange, bid/ask midpoint, last trade or Black-Scholes model), and the
chain reports when its data was produced and whether it is live, model or stale. Nothing that
was not quoted by an exchange is presented as a quote: missing bid/ask stay empty. Source order:
  NSE indices & stocks : NSE option-chain-v3 (live)      -> estimate from the last real option prices (surface.py)
  SENSEX (BSE)         : Groww, if configured (live)    -> estimate from BSE's closing prices and Yahoo ^BSESN
  (NSE names also try Groww, if configured, when NSE is unreachable)
  BTC / ETH            : Delta Exchange India options (live, with Greeks) -> Bybit -> Deribit -> model
  SOL                  : Bybit options (live, with Greeks) -> Deribit options -> model
  XAUUSD               : model anchored to live gold price, IV from CBOE Gold VIX (^GVZ)
"""
import datetime as dt
import logging
import math
import statistics
import threading
import time
from typing import Dict, Iterable, List, Optional, Tuple

from . import bs, config, db, expiry, surface, tape
from .instruments import Instrument
from .net import CACHE, ahead, safe_error
from .providers import closes, crypto, groww, nse, yahoo

log = logging.getLogger("paperdesk.market")

RATE = {"INR": 0.065, "USD": 0.0}
NSE_INDEX = {"NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK", "FINNIFTY": "NIFTY FIN SERVICE"}
VIX_MULT = {"BANKNIFTY": 1.2, "FINNIFTY": 1.1}      # India VIX is about NIFTY; these usually move more
_last_persist: Dict[str, float] = {}
_persist_lock = threading.Lock()


class NoData(Exception):
    """No live or cached price exists for the instrument."""


# ------------------------------------------------------------------ spot
def _remember(sym: str, price: float, source: str) -> None:
    with _persist_lock:
        if time.time() - _last_persist.get(sym, 0) < 60:
            return
        _last_persist[sym] = time.time()
    try:
        db.put_last_price(sym, price, source)
    except Exception as e:  # persistence must never break pricing
        log.warning("could not persist last price for %s: %s", sym, e)


def _perp_index(symbol: str, ttl: float) -> dict:
    t = crypto.perp_ticker(symbol, ttl)
    return {"price": t["index"], "fetched": t["fetched"], "stale": t["stale"]}


def _spot_sources(inst: Instrument):
    """Yields (name, fn) in priority order; fn returns {'price','fetched','stale'[, 'time']}."""
    ttl = config.SPOT_TTL
    if inst.kind == "crypto":
        yield "Bybit index", lambda: _perp_index(inst.perp, ttl)
        yield "Binance spot", lambda: crypto.binance_spot(f"{inst.sym}USDT", ttl)
        yield "Yahoo Finance", lambda: yahoo.quote_price(inst.yahoo, ttl)
    elif inst.kind == "metal":
        if config.TWELVE_DATA_KEY:
            yield "Twelve Data XAU/USD", lambda: crypto.twelvedata_xau(ttl)
        yield "Bybit XAUT index (1 oz gold token)", lambda: _perp_index("XAUTUSDT", ttl)
        yield "Yahoo COMEX gold futures (GC=F)", lambda: yahoo.quote_price(inst.yahoo, ttl)
    else:
        yield "Yahoo Finance", lambda: yahoo.quote_price(inst.yahoo, ttl)
        if inst.sym in NSE_INDEX:
            yield "NSE index list", lambda: nse.index_price(NSE_INDEX[inst.sym], ttl)


def get_spot(inst: Instrument) -> dict:
    """{'price', 'source', 'stale', 'time' (price as-of, ms), 'fetched' (ms)}.
    A source that can only serve an old cached value is used only if no source has fresh data."""
    errors, fallback = [], None
    for name, fn in _spot_sources(inst):
        try:
            r = fn()
        except Exception as e:
            errors.append(f"{name}: {safe_error(e)}")
            continue
        px = _pos(r.get("price"))
        if px is None:
            errors.append(f"{name}: no usable price")
            continue
        out = {"price": float(px), "source": name, "stale": bool(r.get("stale")),
               "time": int(r.get("time") or r.get("fetched") or time.time() * 1000),
               "fetched": int(r.get("fetched") or time.time() * 1000)}
        if not out["stale"]:
            _remember(inst.sym, out["price"], name)
            return out
        fallback = fallback or out
    if fallback:
        fallback["source"] += " (cached: feed unavailable)"
        return fallback
    row = db.get_last_price(inst.sym)
    if row and _pos(row["price"]):
        return {"price": row["price"], "source": f"last known price ({row['source']})", "stale": True,
                "time": row["ts"], "fetched": row["ts"], "errors": errors}
    raise NoData(f"No price available for {inst.sym}. " + "; ".join(errors)[:400])


_no_prev: Dict[str, float] = {}      # symbol -> do not ask for its previous close before


def prev_close(inst: Instrument) -> Optional[float]:
    """Reference for the day's change: previous close (NSE/BSE, gold) or price 24h ago (crypto). It is only
    for show, so after a failure it is left out for a minute instead of holding up every chain and order."""
    if time.time() < _no_prev.get(inst.sym, 0):
        return None
    try:
        if inst.kind == "crypto":
            return _pos(crypto.perp_ticker(inst.perp, config.SPOT_TTL).get("prev"))
        s = expiry.session(inst.desk, inst.kind)
        return _pos(yahoo.prev_close(inst.yahoo, s["next_ts"] - expiry.NSE_DAY_MS if s["state"] == "open" else None))
    except Exception:
        _no_prev[inst.sym] = time.time() + 60
        return None


def perp_info(inst: Instrument) -> Optional[dict]:
    """Perpetual mark price for instruments that have a perp ticket: Bybit, else Delta India. An old
    cached Bybit value is used only if Delta has nothing fresh."""
    if not inst.perp:
        return None
    fallback = None
    for venue, symbol, fn in (("Bybit", inst.perp, crypto.perp_ticker), ("Delta India", inst.perp_alt, crypto.delta_perp)):
        if not symbol:
            continue
        try:
            t = fn(symbol, config.SPOT_TTL)
        except Exception:
            continue
        if not _pos(t.get("mark")):
            continue
        out = {"mark": t["mark"], "symbol": symbol, "venue": venue, "fetched": t["fetched"], "stale": t["stale"]}
        if not t["stale"]:
            return out
        fallback = fallback or out
    return fallback


def perp_price(inst: Instrument) -> Optional[float]:
    info = perp_info(inst)
    return info["mark"] if info else None


# ------------------------------------------------------------------ volatility anchors
def _vix() -> Optional[float]:
    try:
        return yahoo.quote_price("^INDIAVIX", 60)["price"] / 100.0
    except Exception:
        return None


def model_atm_vol(inst: Instrument) -> Tuple[float, str]:
    if inst.kind == "index":
        v = _vix()
        mult = VIX_MULT.get(inst.sym, 1.0)
        return (v * mult, "India VIX") if v else (0.14 * mult, "default 14%")
    if inst.kind == "stock":
        rv = yahoo.realized_vol(inst.yahoo)
        if rv:
            return max(0.12, min(0.9, rv * 1.1)), "3M realised vol"
        v = _vix()
        return ((v * 1.6) if v else 0.28), "India VIX x1.6" if v else "default 28%"
    if inst.kind == "metal":
        try:
            return yahoo.quote_price("^GVZ", 300)["price"] / 100.0, "CBOE Gold VIX"
        except Exception:
            return 0.16, "default 16%"
    rv = yahoo.realized_vol(inst.yahoo)
    return (max(0.3, min(1.5, rv)), "3M realised vol") if rv else (0.6, "default 60%")


# ------------------------------------------------------------------ assembly helpers
def _tick(currency: str, price: float) -> float:
    if currency == "INR":
        return 0.05
    return 0.01 if price >= 10 else 0.0001


def _round(currency: str, x: Optional[float]) -> Optional[float]:
    if x is None:
        return None
    return bs.round_tick(x, _tick(currency, x))


def to_tick(currency: str, x: float) -> float:
    """A price on the tick grid, and never below one tick."""
    return max(_tick(currency, x), _round(currency, x))


def _pick_expiry(exps: List[dict], requested: Optional[str], desk: str, now: Optional[int] = None) -> Tuple[dict, Optional[str], Optional[str]]:
    """Returns (chosen expiry, rolled_from, notice)."""
    if not exps:
        raise NoData("no live expiries")
    by = {e["code"]: e for e in exps}
    if requested and requested in by:
        return by[requested], None, None
    if requested:
        ts = expiry.code_to_ts(requested, desk)
        if ts is not None and ts <= (now or expiry.now_ms()):
            return exps[0], requested, f"{requested} has expired - switched to next expiry {exps[0]['label']}"
        return exps[0], None, f"Expiry {requested} is not listed - showing {exps[0]['label']}"
    return exps[0], None, None


def _finite(x) -> Optional[float]:
    """A provider value as a finite float, or None. Feeds do send '-', '' and NaN."""
    try:
        v = float(x)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def _pos(x) -> Optional[float]:
    v = _finite(x)
    return v if v is not None and v > 0 else None


def oi_summary(quotes: Dict[float, dict]) -> Optional[dict]:
    """Open interest across every listed strike of one expiry (the chain sent to the browser is only a
    window around spot). None when no venue reports open interest: it is never estimated.
    Max pain is the listed strike at which option buyers would receive the least at expiry."""
    calls, puts, chg = {}, {}, {"C": None, "P": None}
    for k, row in quotes.items():
        for cp, side in (("C", calls), ("P", puts)):
            q = row.get(cp) or {}
            oi, d = _finite(q.get("oi")), _finite(q.get("oi_chg"))
            if oi is not None and oi >= 0:
                side[k] = oi
                if d is not None:
                    chg[cp] = (chg[cp] or 0) + d
    tc, tp = sum(calls.values()), sum(puts.values())
    if tc + tp <= 0:
        return None

    # what buyers would receive at each strike, in one sweep: moving up a step adds the step for every
    # call already in the money and takes it off for every put still in the money
    ks = sorted(set(calls) | set(puts))
    paid, best, max_pain = sum(oi * (k - ks[0]) for k, oi in puts.items()), None, ks[0]
    in_calls, in_puts, prev = 0.0, tp, ks[0]
    for k in ks:
        paid += (in_calls - in_puts) * (k - prev)
        if best is None or paid < best - 1e-9 * max(1.0, abs(best)):
            best, max_pain = paid, k
        in_calls += calls.get(k, 0)
        in_puts -= puts.get(k, 0)
        prev = k
    return {
        "calls": round(tc, 2), "puts": round(tp, 2), "pcr": round(tp / tc, 3) if tc else None,
        "max_pain": max_pain,
        "top_call": max(calls, key=calls.get) if tc else None, "top_put": max(puts, key=puts.get) if tp else None,
        "calls_chg": None if chg["C"] is None else round(chg["C"], 2),
        "puts_chg": None if chg["P"] is None else round(chg["P"], 2),
        "strikes": len(ks),
    }


def _assemble(inst: Instrument, S: float, exps: List[dict], chosen: dict, quotes: Dict[float, dict],
              atm_iv: Optional[float], step: float, n_side: int, fwd: Optional[float] = None,
              extra: Iterable[float] = (), now: Optional[int] = None, estimated: bool = False) -> dict:
    """Merge exchange quotes with the model. `estimated`: `quotes` holds only volatilities worked out from
    earlier prices (surface.py), so nothing in the result may be called an exchange's. Every strike gets a mark, IV and Greeks; each cell's
    `src` says which values are exchange-reported and which are Black-Scholes. Bid/ask/last are
    only ever exchange values (None when the exchange did not quote them)."""
    # time to expiry in whole minutes (5 s on the last day): the model's values then change only when
    # that matters, so an unchanged chain can be recognised as unchanged
    now = now or expiry.now_ms()
    step_ms = 60_000 if chosen["ts"] - now > 86_400_000 else 5_000
    T = bs.years_to(chosen["ts"], now - now % step_ms)
    r = RATE[inst.currency]
    F = fwd or S
    if quotes:
        strikes = sorted(quotes)
        i = min(range(len(strikes)), key=lambda j: abs(strikes[j] - S))
        strikes = strikes[max(0, i - n_side): i + n_side + 1]
        near = sorted(strikes, key=lambda k: abs(k - S))[:5]
        strikes = sorted({*strikes, *(k for k in extra if k in quotes or (estimated and k > 0))})
    else:
        atm_k = round(S / step) * step
        strikes = [round(atm_k + j * step, 6) for j in range(-n_side, n_side + 1) if atm_k + j * step > 0]
        strikes = sorted({*strikes, *(k for k in extra if k > 0)})
    # ATM IV from live data when we have it (median of the 5 nearest strikes)
    if quotes:
        ivs = [v for k in near for q in quotes.get(k, {}).values() if (v := _pos(q.get("iv")))]
        if ivs:
            atm_iv = statistics.median(ivs) / 100.0
    atm_iv = atm_iv or 0.2
    skew = 0.08 if inst.kind in ("index", "stock") else 0.02
    rows = []
    counts = {"mark": {}, "iv": {}, "greeks": {}}
    for K in strikes:
        row = {"k": K}
        for cp in ("C", "P"):
            q = dict((quotes.get(K) or {}).get(cp) or {})
            iv_x = _pos(q.get("iv"))
            sigma = iv_x / 100.0 if iv_x else bs.smile_vol(atm_iv, F, K, T, skew=skew)
            g = bs.greeks(F, K, T, sigma, cp, r)
            bid, ask, ltp = _pos(q.get("bid")), _pos(q.get("ask")), _pos(q.get("ltp"))
            if bid and ask and ask < bid:
                bid = ask = None  # crossed book: not a usable quote
            mark, msrc = _pos(q.get("mark")), "exchange"
            if mark is None:
                if bid and ask:
                    mark, msrc = (bid + ask) / 2, "mid"
                elif ltp:
                    mark, msrc = ltp, "last"
            if mark is None or mark < bs.intrinsic(S, K, cp) * 0.97:
                mark, msrc = g["price"], "model"
            # floor at one tick so a buy is never free
            mark = max(_tick(inst.currency, mark), mark)
            xq = {x: _finite(q.get(x)) for x in ("delta", "gamma", "theta", "vega")}
            xg = all(v is not None for v in xq.values())
            chg = _finite(q.get("chg_pct"))
            src = {"mark": msrc, "iv": "exchange" if iv_x and not estimated else "model", "greeks": "exchange" if xg else "model"}
            for k_, v_ in src.items():
                counts[k_][v_] = counts[k_].get(v_, 0) + 1
            row[cp] = {
                "mark": _round(inst.currency, mark),
                "bid": _round(inst.currency, bid),
                "ask": _round(inst.currency, ask),
                "ltp": _round(inst.currency, ltp),
                "iv": round(sigma * 100, 2),
                "delta": round((xq if xg else g)["delta"], 4),
                "gamma": round((xq if xg else g)["gamma"], 6),
                "theta": round((xq if xg else g)["theta"], 4),
                "vega": round((xq if xg else g)["vega"], 4),
                "oi": _finite(q.get("oi")),
                "oi_chg": _finite(q.get("oi_chg")),
                "volume": _finite(q.get("volume")),
                "chg_pct": round(chg, 2) if chg is not None else None,
                "quoted": bool(bid or ask or ltp or msrc == "exchange"),
                "src": src,
            }
        rows.append(row)
    atm_k = min(strikes, key=lambda k: abs(k - S)) if strikes else None
    return {"rows": rows, "atm_strike": atm_k, "atm_iv": round(atm_iv * 100, 2),
            "oi": oi_summary(quotes),
            "model_cells": counts["mark"].get("model", 0), "counts": counts}


def _methods(counts: dict, venue: Optional[str], iv_anchor: Optional[str]) -> dict:
    """Plain-language description of how marks, IV and Greeks in a chain were produced."""
    def only(kind, v):
        c = counts.get(kind, {})
        return bool(c) and set(c) == {v}
    if venue and only("greeks", "exchange"):
        greeks = f"Exchange-reported ({venue})"
    elif only("greeks", "model") and only("iv", "exchange"):
        greeks = f"Black-Scholes, from {venue or 'exchange'} implied volatility"
    elif only("greeks", "model"):
        greeks = "Black-Scholes model" + (f" (IV anchored to {iv_anchor})" if iv_anchor else "")
    else:
        greeks = f"{venue or 'Exchange'} where reported, Black-Scholes elsewhere"
    marks = counts.get("mark", {})
    if set(marks) == {"model"}:
        mark = "Black-Scholes model price"
    else:
        parts = {"exchange": f"{venue} mark price", "mid": "bid/ask midpoint", "last": "last traded price",
                 "model": "Black-Scholes where no usable quote"}
        mark = ", ".join(parts[k] for k in ("exchange", "mid", "last", "model") if k in marks)
    iv = (f"{venue} implied volatility" if only("iv", "exchange") else
          ("Model smile" + (f" anchored to {iv_anchor}" if iv_anchor else "")) if only("iv", "model") else
          f"{venue} where reported, model smile elsewhere")
    return {"mark": mark, "iv": iv, "greeks": greeks}


# ------------------------------------------------------------------ per-venue chains
def _lot(inst: Instrument) -> float:
    if inst.nse:
        lots = nse.lot_sizes()
        if inst.nse in lots:
            return lots[inst.nse]
    return inst.lot


def _std_weekday(inst: Instrument) -> Optional[int]:
    """Weekday contracts normally expire on (NSE: Tuesday, BSE SENSEX: Thursday)."""
    if inst.desk != "IN":
        return None
    return 3 if inst.calendar == "bse_sensex" else 1


def _calendar_expiries(inst: Instrument) -> List[dict]:
    if inst.desk == "IN":      # what the exchange listed at the last close: right about holidays, unlike the rules
        listed = expiry.build_expiries(closes.expiries(inst), "IN", limit=8, std_weekday=_std_weekday(inst))
        if listed:
            return listed
    today = dt.datetime.now(expiry.IST if inst.desk == "IN" else expiry.UTC).date()
    return expiry.build_expiries(expiry.calendar_dates(inst.calendar, today), inst.desk, limit=8,
                                 std_weekday=_std_weekday(inst))


def _nse_expiries(inst: Instrument, shared: bool) -> Tuple[List[dict], str]:
    """(expiries, where they come from): "listed" by NSE for this name, "shared" with the other stocks
    (allowed only when asked for), or the "rules" calendar."""
    stock = inst.kind == "stock"
    months = nse.stock_months() if shared and stock and not CACHE.peek(("nse_ci", inst.nse)) else []
    if months:
        exps = expiry.build_expiries(months, "IN", limit=8, std_weekday=_std_weekday(inst))
        if exps:
            return exps, "shared"
    try:
        ci = nse.contract_info(inst.nse, stock)
        exps = expiry.build_expiries(ci["expiries"], "IN", limit=8, std_weekday=_std_weekday(inst))
        if exps:
            return exps, "listed"
    except Exception as e:
        log.info("NSE expiries unavailable for %s: %s", inst.sym, e)
    return _calendar_expiries(inst), "rules"


def _estimate(inst, S, spot, exps, chosen, rows, what, notes, n_side, extra) -> dict:
    """A chain from volatilities that were real a while ago, at the underlying's price of now."""
    body = _assemble(inst, S, exps, chosen, rows, None, inst.step or bs.nice_step(S), n_side, extra=extra, estimated=True)
    return {"S": S, "spot": spot, "body": body, "notes": notes, "venue": None, "iv_anchor": what,
            "source": f"Estimate from {what} (underlying: {spot['source']})", "live": False, "stale": spot["stale"],
            "data_time": spot.get("time") or expiry.now_ms()}


def _model_chain(inst, exps, chosen, notes, n_side, extra, step_frac=0.0075) -> dict:
    past = surface.anchor(inst, chosen["code"], chosen["ts"], RATE[inst.currency])
    if past:
        spot = get_spot(inst)
        if not inst.nse:
            notes.append(f"BSE does not offer its live option prices for free. These are estimated from {past.what}, moved to the present SENSEX")
        return _estimate(inst, spot["price"], spot, exps, chosen, past.moved(spot["price"]), past.what, notes, n_side, extra)
    if inst.desk == "IN" and CACHE.waits(("yq", inst.yahoo), config.SPOT_TTL):
        ahead(lambda: model_atm_vol(inst))      # while the spot price is fetched
    spot = get_spot(inst)
    iv, ivsrc = model_atm_vol(inst)
    S = spot["price"]
    body = _assemble(inst, S, exps, chosen, {}, iv, inst.step or bs.nice_step(S, step_frac), n_side, extra=extra)
    return {"S": S, "spot": spot, "body": body, "notes": notes, "venue": None, "iv_anchor": ivsrc,
            "source": f"Black-Scholes model (spot: {spot['source']}; volatility: {ivsrc})",
            "live": False, "stale": spot["stale"], "data_time": spot.get("time") or expiry.now_ms()}


def _groww_chain(inst, exps, chosen, notes, n_side, extra) -> Optional[dict]:
    """Live chain from Groww, or None when it is not configured or not answering."""
    if not groww.enabled():
        return None
    try:
        c = groww.chain(inst.nse or inst.sym, "NSE" if inst.nse else "BSE",
                        dt.date.fromisoformat(chosen["code"]), config.CHAIN_TTL)
    except Exception as e:
        log.info("Groww chain failed for %s: %s", inst.sym, safe_error(e))
        notes.append("The Groww feed is configured but not answering right now")
        return None
    S = c["spot"]
    if not c["stale"]:
        _remember(inst.sym, S, "Groww option chain")
    body = _assemble(inst, S, exps, chosen, c["rows"], None, inst.step or bs.nice_step(S), n_side, extra=extra)
    spot = {"price": S, "source": "Groww option chain (underlying value)", "stale": c["stale"],
            "time": c["fetched"], "fetched": c["fetched"]}
    return {"S": S, "spot": spot, "body": body, "notes": notes, "venue": "Groww", "iv_anchor": None,
            "source": "Groww option chain", "live": True, "stale": c["stale"], "data_time": c["fetched"]}


def _chain_nse(inst, requested, n_side, extra=(), shared=True):
    if CACHE.waits(("yprev", inst.yahoo), 900):
        ahead(lambda: prev_close(inst), nse.lot_sizes)      # needed below: fetched while NSE answers
    exps, origin = _nse_expiries(inst, shared)
    chosen, rolled, notice = _pick_expiry(exps, requested, "IN")
    notes = [notice] if notice else []
    if origin == "rules":
        notes.append("Expiry dates come from the NSE rules calendar (NSE's own list was unreachable)")
    try:
        shut = expiry.session("IN", inst.kind)["state"] == "closed"      # nothing moves: ask NSE less often
        c = nse.chain(inst.nse, inst.nse_type, dt.date.fromisoformat(chosen["code"]), max(config.CHAIN_TTL, 60) if shut else config.CHAIN_TTL)
        S = c["spot"]
        if origin == "shared":
            ahead(lambda: nse.contract_info(inst.nse, True))      # now its own list, for next time
        if not c["stale"]:
            _remember(inst.sym, S, "NSE option chain")
        body = _assemble(inst, S, exps, chosen, c["rows"], None, inst.step or bs.nice_step(S), n_side, extra=extra)
        if not c["stale"]:
            tape.offer(inst, chosen["code"], c.get("as_of"), S, c["rows"], _lot(inst), body["oi"])
        spot = {"price": S, "source": "NSE option chain (underlying value)", "stale": c["stale"],
                "time": c.get("as_of") or c["fetched"], "fetched": c["fetched"]}
        return {"S": S, "spot": spot, "body": body, "notes": notes, "venue": "NSE", "iv_anchor": None,
                "source": "NSE option chain", "live": True, "stale": c["stale"],
                "data_time": c.get("as_of") or c["fetched"], "exps": exps, "chosen": chosen, "rolled": rolled}
    except Exception as e:
        log.info("NSE chain failed for %s: %s", inst.sym, e)
        if origin == "shared":
            return _chain_nse(inst, requested, n_side, extra, shared=False)
    res = _groww_chain(inst, exps, chosen, notes, n_side, extra)
    if not res:
        res = _model_chain(inst, exps, chosen, notes, n_side, extra)
        real = surface.anchor(inst, chosen["code"], chosen["ts"], RATE[inst.currency])
        notes.append(f"NSE's option prices are not arriving right now. These are estimated from {real.what}, moved to the present price of {inst.sym}" if real else
                     "NSE's option prices are not arriving right now; these come from the Black-Scholes model alone and can be far off")
    res.update(exps=exps, chosen=chosen, rolled=rolled)
    return res


def _delta_expiries(data: Optional[dict]) -> List[dict]:
    return expiry.build_expiries(data["chains"], "GL", limit=10, delta=True) if data else []


def _chain_delta(inst, requested, n_side, extra=()) -> Optional[dict]:
    """BTC and ETH options of Delta Exchange India, which expire at 17:30 IST. None when Delta is not answering
    and no contract of its own was asked for: another venue's live prices then serve better."""
    try:
        data = crypto.delta_options(inst.sym, config.CHAIN_TTL)
    except Exception as e:
        log.info("Delta options failed for %s: %s", inst.sym, e)
        return _delta_estimate(inst, requested, n_side, extra)
    exps = _delta_expiries(data)
    if not exps:
        return None
    chosen, rolled, notice = _pick_expiry(exps, requested, "GL")
    quotes, S = data["chains"][expiry.code_date(chosen["code"])], _pos(data["underlying"])
    spot = {"price": S, "source": "Delta India index", "stale": data["stale"], "time": data["fetched"], "fetched": data["fetched"]} if S else get_spot(inst)
    S = spot["price"]
    body = _assemble(inst, S, exps, chosen, quotes, None, 0, n_side, extra=extra)
    if not data["stale"]:
        _remember(inst.sym, S, spot["source"])
        tape.offer(inst, chosen["code"], data["fetched"], S, quotes, inst.lot, body["oi"])
    return {"S": S, "spot": spot, "body": body, "notes": [notice] if notice else [], "venue": "Delta India", "iv_anchor": None,
            "source": "Delta Exchange India options", "live": True, "stale": bool(data["stale"] or spot["stale"]),
            "data_time": data["fetched"], "exps": exps, "chosen": chosen, "rolled": rolled}


def _delta_estimate(inst, requested, n_side, extra) -> Optional[dict]:
    """A Delta contract while Delta is not answering: from its own last volatilities, else from those of the
    nearest expiry on Bybit or Deribit."""
    ts = expiry.code_to_ts(requested, "GL") if requested and requested.endswith(expiry.DELTA) else None
    if not ts or ts <= expiry.now_ms():
        return None
    day, seen = expiry.code_date(requested), CACHE.peek(("delta_opt", inst.sym))
    rows, what = (seen[1]["chains"].get(day), "Delta's last volatilities") if seen else (None, "")
    for venue, fn in (("Bybit", crypto.bybit_options), ("Deribit", crypto.deribit_options)):
        if rows:
            break
        try:
            chains = fn(inst.sym, config.CHAIN_TTL)["chains"]
            rows, what = chains[min(chains, key=lambda d: abs((d - day).days))], f"{venue} volatilities"
        except Exception:  # noqa: BLE001 - try the next venue
            continue
    exps = _delta_expiries(seen[1] if seen else None)
    if not any(e["code"] == requested for e in exps):
        exps = sorted([*exps, *expiry.build_expiries([day], "GL", delta=True)], key=lambda e: e["ts"])
    chosen = next(e for e in exps if e["code"] == requested)
    notes = ["Delta India is not answering right now, so these prices are estimates"]
    if rows:
        spot = get_spot(inst)
        vols = {k: {s: {"iv": q["iv"]} for s, q in row.items() if q.get("iv")} for k, row in rows.items()}
        res = _estimate(inst, spot["price"], spot, exps, chosen, vols, what, notes, n_side, extra)
    else:
        res = _model_chain(inst, exps, chosen, notes, n_side, extra, step_frac=0.02)
    res.update(exps=exps, chosen=chosen, rolled=None)
    return res


def _chain_crypto(inst, requested, n_side, extra=()):
    if inst.sym not in crypto.DELTA_INDEX:
        return _chain_utc(inst, requested, n_side, extra)
    ts = expiry.code_to_ts(requested, "GL") if requested and not requested.endswith(expiry.DELTA) else None
    if not ts or ts <= expiry.now_ms():
        return _chain_delta(inst, requested, n_side, extra) or _chain_utc(inst, requested, n_side, extra)
    # a contract of the other kind (08:00 UTC), bought earlier or while Delta was away: valued by its own venue,
    # while new trades are offered on Delta's expiries
    res = _chain_utc(inst, requested, n_side, extra)
    try:
        res["exps"] = _delta_expiries(crypto.delta_options(inst.sym, config.CHAIN_TTL)) or res["exps"]
    except Exception:  # noqa: BLE001 - Delta is away: go on with the other venue's
        pass
    return res


def _chain_utc(inst, requested, n_side, extra=()):
    """Crypto options that expire at 08:00 UTC, from Bybit or Deribit."""
    if CACHE.waits(("by_opt", inst.sym), config.CHAIN_TTL):
        ahead(lambda: crypto.bybit_options(inst.sym, config.CHAIN_TTL))      # while the spot price is fetched
    spot = get_spot(inst)
    S = spot["price"]
    notes = []
    for venue, fn in (("Bybit", crypto.bybit_options), ("Deribit", crypto.deribit_options)):
        try:
            data = fn(inst.sym, config.CHAIN_TTL)
        except Exception as e:
            notes.append(f"{venue} options unavailable")
            log.info("%s options failed for %s: %s", venue, inst.sym, e)
            continue
        chains = data["chains"]
        exps = expiry.build_expiries(chains.keys(), "GL", limit=10)
        if not exps:
            continue
        chosen, rolled, notice = _pick_expiry(exps, requested, "GL")
        if notice:
            notes.append(notice)
        quotes = chains[dt.date.fromisoformat(chosen["code"])]
        fwds = [q.get("fwd") for row in quotes.values() for q in row.values() if q.get("fwd")]
        fwd = statistics.median(fwds) if fwds else None
        body = _assemble(inst, S, exps, chosen, quotes, None, 0, n_side, fwd=fwd, extra=extra)
        if not data["stale"]:
            tape.offer(inst, chosen["code"], data["fetched"], S, quotes, inst.lot, body["oi"])
        return {"S": S, "spot": spot, "body": body, "notes": notes, "venue": venue, "iv_anchor": None,
                "source": f"{venue} options", "live": True, "stale": bool(data["stale"] or spot["stale"]),
                "data_time": data["fetched"], "exps": exps, "chosen": chosen, "rolled": rolled}
    exps = _calendar_expiries(inst)
    chosen, rolled, notice = _pick_expiry(exps, requested, "GL")
    if notice:
        notes.append(notice)
    notes.append("Expiry dates follow a standard crypto calendar because no option venue was reachable")
    res = _model_chain(inst, exps, chosen, notes, n_side, extra, step_frac=0.02)
    res.update(exps=exps, chosen=chosen, rolled=rolled)
    return res


def _chain_calendar_model(inst, requested, n_side, extra=()):
    exps = _calendar_expiries(inst)
    chosen, rolled, notice = _pick_expiry(exps, requested, inst.desk)
    notes = [notice] if notice else []
    res = _groww_chain(inst, exps, chosen, notes, n_side, extra) if inst.desk == "IN" else None
    res = res or _model_chain(inst, exps, chosen, notes, n_side, extra)
    res.update(exps=exps, chosen=chosen, rolled=rolled)
    return res


def _feed(live: bool, stale: bool) -> str:
    return "stale" if stale else ("live" if live else "model")


def get_chain(inst: Instrument, requested: Optional[str] = None, n_side: int = 20,
              extra: Iterable[float] = ()) -> dict:
    """Chain around spot. `extra` adds strikes held outside that window, so they are valued from the
    exchange's own quote rather than an estimate."""
    if inst.nse:
        res = _chain_nse(inst, requested, n_side, extra)
    elif inst.kind == "crypto":
        res = _chain_crypto(inst, requested, n_side, extra)
    else:
        res = _chain_calendar_model(inst, requested, n_side, extra)
    return present(inst, res, expiry.now_ms(), perp_info(inst), prev_close(inst), expiry.session(inst.desk, inst.kind))


def present(inst: Instrument, res: dict, now: int, perp: Optional[dict], prev: Optional[float], session: dict) -> dict:
    """A chain in the one shape the browser knows, whatever it was made from."""
    spot, body, chosen = res["spot"], dict(res["body"]), res["chosen"]
    counts = body.pop("counts")
    return {
        "sym": inst.sym, "name": inst.name, "desk": inst.desk, "currency": inst.currency, "kind": inst.kind,
        "lot": _lot(inst), "spot": res["S"], "spot_source": spot["source"], "spot_time": spot.get("time"),
        "prev_close": prev,
        "perp": perp["mark"] if perp else None, "perp_symbol": perp["symbol"] if perp else None,
        "perp_stale": perp["stale"] if perp else None, "perp_venue": perp["venue"] if perp else None,
        "expiries": res["exps"], "expiry": chosen["code"], "expiry_ts": chosen["ts"],
        "expiry_label": chosen["label"], "rolled_from": res["rolled"],
        **body,
        "methods": _methods(counts, res["venue"], res["iv_anchor"]),
        "source": res["source"], "venue": res["venue"], "live": res["live"], "stale": res["stale"],
        "feed": _feed(res["live"], res["stale"]), "data_time": res["data_time"],
        "session": session,
        "notes": [n for n in res["notes"] if n],
        "server_time": now,
    }


def get_quote(inst: Instrument) -> dict:
    spot = get_spot(inst)
    perp = perp_info(inst)
    now = expiry.now_ms()
    return {"sym": inst.sym, "spot": spot["price"], "source": spot["source"], "stale": spot["stale"],
            "spot_time": spot.get("time"), "perp": perp["mark"] if perp else None,
            "perp_stale": perp["stale"] if perp else None, "perp_venue": perp["venue"] if perp else None,
            "prev_close": prev_close(inst),
            "session": expiry.session(inst.desk, inst.kind, now), "server_time": now}


# ------------------------------------------------------------------ settlement
FALLBACK_AFTER_MS = 6 * 3600_000  # if no historical print after 6h, settle at last known spot
_retry: Dict[tuple, Tuple[int, int]] = {}      # (symbol, expiry) -> (failed lookups, do not ask again before)


def _expiry_sources(inst: Instrument, ts: int):
    """(source label, lookup) for the underlying's price at `ts`, in priority order."""
    if inst.kind == "crypto":
        if inst.sym in crypto.DELTA_INDEX and ts % 86_400_000 == 12 * 3_600_000:
            yield "Delta India index at expiry", lambda: crypto.delta_index_at(inst.sym, ts)
        yield "Bybit index at expiry", lambda: crypto.index_price_at(f"{inst.sym}USDT", ts)
    elif inst.kind == "metal":
        yield "Bybit XAUT index at expiry", lambda: crypto.index_price_at("XAUTUSDT", ts)
        yield "Yahoo GC=F at expiry", lambda: yahoo.price_at(inst.yahoo, ts)
    else:
        yield "Yahoo close at 15:30 IST", lambda: yahoo.price_at(inst.yahoo, ts, day_length=yahoo.NSE_DAY)


def settlement_price(inst: Instrument, expiry_ts: int) -> Optional[Tuple[float, str]]:
    """Underlying price at the expiry timestamp; cached forever once found. Until it is known the
    contract stays open ("settling"): the current price is never used in its place, except as a clearly
    labelled last resort when no source has a print six hours later."""
    row = db.get_settlement(inst.sym, expiry_ts)
    if row:
        return row["price"], row["source"]
    now = expiry.now_ms()
    key = (inst.sym, expiry_ts)
    fails, wait_until = _retry.get(key, (0, 0))
    if now < expiry_ts or now < wait_until:
        return None
    price, source = None, ""
    for source, lookup in _expiry_sources(inst, expiry_ts):
        try:
            price = _pos(lookup())
        except Exception as e:  # noqa: BLE001 - this source is down: try the next one
            log.info("settlement lookup (%s) failed for %s @%s: %s", source, inst.sym, expiry_ts, e)
        if price:
            break
    if price is None and now - expiry_ts > FALLBACK_AFTER_MS:
        try:
            spot = get_spot(inst)
            price, source = _pos(spot["price"]), f"spot when settled ({spot['source']})"
        except NoData:
            price = None
    if price is None:      # ask again after 20 s, 40 s, 80 s ... at most every 10 minutes
        if len(_retry) > 2000:
            _retry.clear()
        _retry[key] = (fails + 1, now + min(600_000, 20_000 * 2 ** min(fails, 6)))
        return None
    _retry.pop(key, None)
    db.put_settlement(inst.sym, expiry_ts, price, source)
    row = db.get_settlement(inst.sym, expiry_ts)  # if another thread stored one first, use that one
    return row["price"], row["source"]
