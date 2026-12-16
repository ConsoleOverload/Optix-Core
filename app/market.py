"""Unified market data: spot, option chains (live or Black-Scholes model) and settlement prices.

Every chain response has the same shape whatever the source, so the frontend never needs to
know where data came from. Source order:
  NSE indices & stocks : NSE option-chain-v3 (live)      -> model anchored to Yahoo spot + India VIX / realised vol
  SENSEX (BSE)         : model anchored to Yahoo ^BSESN + India VIX
  SOL / BTC / ETH      : Bybit options (live, with Greeks) -> Deribit options -> model
  XAUUSD               : model anchored to live gold price, IV from CBOE Gold VIX (^GVZ)
"""
import datetime as dt
import logging
import statistics
import threading
import time
from typing import Dict, List, Optional, Tuple

from . import bs, config, db, expiry
from .instruments import Instrument
from .providers import crypto, nse, yahoo

log = logging.getLogger("paperdesk.market")

RATE = {"INR": 0.065, "USD": 0.0}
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


def _spot_sources(inst: Instrument):
    ttl = config.SPOT_TTL
    if inst.kind == "crypto":
        yield "Bybit index", lambda: crypto.perp_ticker(inst.perp, ttl)["index"]
        yield "Binance spot", lambda: crypto.binance_spot(f"{inst.sym}USDT", ttl)
        yield "Yahoo Finance", lambda: yahoo.quote_price(inst.yahoo, ttl)[0]["price"]
    elif inst.kind == "metal":
        if config.TWELVE_DATA_KEY:
            yield "Twelve Data XAU/USD", lambda: crypto.twelvedata_xau(ttl)
        yield "Bybit XAUT index (1 oz gold)", lambda: crypto.perp_ticker("XAUTUSDT", ttl)["index"]
        yield "Yahoo COMEX gold (GC=F)", lambda: yahoo.quote_price(inst.yahoo, ttl)[0]["price"]
    else:
        yield "Yahoo Finance", lambda: yahoo.quote_price(inst.yahoo, ttl)[0]["price"]


def get_spot(inst: Instrument) -> dict:
    errors = []
    for name, fn in _spot_sources(inst):
        try:
            px = fn()
            if px and px > 0:
                _remember(inst.sym, float(px), name)
                return {"price": float(px), "source": name, "stale": False, "time": int(time.time() * 1000)}
        except Exception as e:
            errors.append(f"{name}: {e}")
    row = db.get_last_price(inst.sym)
    if row:
        return {"price": row["price"], "source": f"last known ({row['source']})", "stale": True, "time": row["ts"],
                "errors": errors}
    raise NoData(f"No price available for {inst.sym}. " + "; ".join(errors)[:400])


def prev_close(inst: Instrument) -> Optional[float]:
    try:
        if inst.kind == "crypto":
            return crypto.perp_ticker(inst.perp, config.SPOT_TTL).get("prev")
        return yahoo.quote_price(inst.yahoo, config.SPOT_TTL)[0].get("prev_close")
    except Exception:
        return None


def perp_price(inst: Instrument) -> Optional[float]:
    if not inst.perp:
        return None
    try:
        return crypto.perp_ticker(inst.perp, config.SPOT_TTL)["mark"]
    except Exception:
        return None


# ------------------------------------------------------------------ volatility anchors
def _vix() -> Optional[float]:
    try:
        return yahoo.quote_price("^INDIAVIX", 60)[0]["price"] / 100.0
    except Exception:
        return None


def model_atm_vol(inst: Instrument) -> Tuple[float, str]:
    if inst.kind == "index":
        v = _vix()
        mult = {"BANKNIFTY": 1.2, "FINNIFTY": 1.1}.get(inst.sym, 1.0)
        return (v * mult, "India VIX") if v else (0.14 * mult, "default 14%")
    if inst.kind == "stock":
        rv = yahoo.realized_vol(inst.yahoo)
        if rv:
            return max(0.12, min(0.9, rv * 1.1)), "3M realised vol"
        v = _vix()
        return ((v * 1.6) if v else 0.28), "India VIX x1.6" if v else "default 28%"
    if inst.kind == "metal":
        try:
            return yahoo.quote_price("^GVZ", 300)[0]["price"] / 100.0, "CBOE Gold VIX"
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


def _pick_expiry(exps: List[dict], requested: Optional[str], desk: str) -> Tuple[dict, Optional[str], Optional[str]]:
    """Returns (chosen expiry, rolled_from, notice)."""
    if not exps:
        raise NoData("no live expiries")
    by = {e["code"]: e for e in exps}
    if requested and requested in by:
        return by[requested], None, None
    if requested:
        ts = expiry.code_to_ts(requested, desk)
        if ts is not None and ts <= expiry.now_ms():
            return exps[0], requested, f"{requested} has expired - switched to next expiry {exps[0]['label']}"
        return exps[0], None, f"Expiry {requested} is not listed - showing {exps[0]['label']}"
    return exps[0], None, None


def _assemble(inst: Instrument, S: float, exps: List[dict], chosen: dict, quotes: Dict[float, dict],
              atm_iv: Optional[float], step: float, n_side: int, fwd: Optional[float] = None) -> dict:
    """Merge live quotes with the model: every strike gets mark, bid/ask, IV and Greeks."""
    now = expiry.now_ms()
    T = bs.years_to(chosen["ts"], now)
    r = RATE[inst.currency]
    F = fwd or S
    if quotes:
        strikes = sorted(quotes)
        i = min(range(len(strikes)), key=lambda j: abs(strikes[j] - S))
        strikes = strikes[max(0, i - n_side): i + n_side + 1]
    else:
        atm_k = round(S / step) * step
        strikes = [round(atm_k + j * step, 6) for j in range(-n_side, n_side + 1) if atm_k + j * step > 0]
    # ATM IV from live data when we have it (median of the 5 nearest strikes)
    if quotes:
        near = sorted(strikes, key=lambda k: abs(k - S))[:5]
        ivs = [q["iv"] for k in near for q in quotes.get(k, {}).values() if q.get("iv")]
        if ivs:
            atm_iv = statistics.median(ivs) / 100.0
    atm_iv = atm_iv or 0.2
    skew = 0.08 if inst.kind in ("index", "stock") else 0.02
    rows, modelled = [], 0
    for K in strikes:
        row = {"k": K}
        for cp in ("C", "P"):
            q = dict((quotes.get(K) or {}).get(cp) or {})
            iv = q.get("iv")
            sigma = iv / 100.0 if iv and iv > 0 else bs.smile_vol(atm_iv, F, K, T, skew=skew)
            g = bs.greeks(F, K, T, sigma, cp, r)
            mark = q.get("mark")
            if mark is None or mark <= 0:
                bid, ask = q.get("bid"), q.get("ask")
                if bid and ask and ask >= bid:
                    mark = (bid + ask) / 2
                elif q.get("ltp"):
                    mark = q["ltp"]
            if mark is None or mark <= 0 or mark < bs.intrinsic(S, K, cp) * 0.97:
                mark = g["price"]
                modelled += 1
            # floor at one tick so a buy is never free
            mark = max(_tick(inst.currency, mark), mark)
            spread = max(_tick(inst.currency, mark), mark * 0.01)
            row[cp] = {
                "mark": _round(inst.currency, mark),
                "bid": _round(inst.currency, q.get("bid") or max(0.0, mark - spread / 2)),
                "ask": _round(inst.currency, q.get("ask") or mark + spread / 2),
                "ltp": _round(inst.currency, q.get("ltp")),
                "iv": round(sigma * 100, 2),
                "delta": round(q["delta"] if q.get("delta") is not None else g["delta"], 4),
                "gamma": round(q["gamma"] if q.get("gamma") is not None else g["gamma"], 6),
                "theta": round(q["theta"] if q.get("theta") is not None else g["theta"], 4),
                "vega": round(q["vega"] if q.get("vega") is not None else g["vega"], 4),
                "oi": q.get("oi"),
                "quoted": bool(q.get("mark") or q.get("ltp") or q.get("bid")),
            }
        rows.append(row)
    atm_k = min(strikes, key=lambda k: abs(k - S)) if strikes else None
    return {"rows": rows, "atm_strike": atm_k, "atm_iv": round(atm_iv * 100, 2), "model_cells": modelled}


# ------------------------------------------------------------------ per-venue chains
def _lot(inst: Instrument) -> float:
    if inst.nse:
        lots = nse.lot_sizes()
        if inst.nse in lots:
            return lots[inst.nse]
    return inst.lot


def _calendar_expiries(inst: Instrument) -> List[dict]:
    today = dt.datetime.now(expiry.IST if inst.desk == "IN" else expiry.UTC).date()
    return expiry.build_expiries(expiry.calendar_dates(inst.calendar, today), inst.desk, limit=8)


def _nse_expiries(inst: Instrument) -> Tuple[List[dict], bool]:
    try:
        ci = nse.contract_info(inst.nse)
        exps = expiry.build_expiries(ci["expiries"], "IN", limit=8)
        if exps:
            return exps, True
    except Exception as e:
        log.info("NSE expiries unavailable for %s: %s", inst.sym, e)
    return _calendar_expiries(inst), False


def _chain_nse(inst, requested, n_side):
    exps, exps_live = _nse_expiries(inst)
    chosen, rolled, notice = _pick_expiry(exps, requested, "IN")
    notes = [notice] if notice else []
    try:
        c = nse.chain(inst.nse, inst.nse_type, dt.date.fromisoformat(chosen["code"]), config.CHAIN_TTL)
        S = c["spot"]
        _remember(inst.sym, S, "NSE")
        body = _assemble(inst, S, exps, chosen, c["rows"], None, inst.step or bs.nice_step(S), n_side)
        src = "NSE option chain (live)" + (" - cached" if c.get("stale") else "")
        return S, "NSE", exps, chosen, rolled, notes, body, src, True, c.get("stale", False)
    except Exception as e:
        log.info("NSE chain failed for %s: %s", inst.sym, e)
        notes.append("NSE live chain unavailable - prices from Black-Scholes model")
    spot = get_spot(inst)
    iv, ivsrc = model_atm_vol(inst)
    step = inst.step or bs.nice_step(spot["price"])
    body = _assemble(inst, spot["price"], exps, chosen, {}, iv, step, n_side)
    src = f"Black-Scholes model · spot {spot['source']} · IV {ivsrc}"
    if not exps_live:
        notes.append("Expiry dates from the NSE rules calendar")
    return spot["price"], spot["source"], exps, chosen, rolled, notes, body, src, False, spot["stale"]


def _chain_crypto(inst, requested, n_side):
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
        body = _assemble(inst, S, exps, chosen, quotes, None, 0, n_side, fwd=fwd)
        return S, spot["source"], exps, chosen, rolled, notes, body, f"{venue} options (live)", True, spot["stale"]
    exps = _calendar_expiries(inst)
    chosen, rolled, notice = _pick_expiry(exps, requested, "GL")
    if notice:
        notes.append(notice)
    iv, ivsrc = model_atm_vol(inst)
    body = _assemble(inst, S, exps, chosen, {}, iv, inst.step or bs.nice_step(S, 0.02), n_side)
    return (S, spot["source"], exps, chosen, rolled, notes, body,
            f"Black-Scholes model · spot {spot['source']} · IV {ivsrc}", False, spot["stale"])


def _chain_model(inst, requested, n_side):
    spot = get_spot(inst)
    S = spot["price"]
    exps = _calendar_expiries(inst)
    chosen, rolled, notice = _pick_expiry(exps, requested, inst.desk)
    iv, ivsrc = model_atm_vol(inst)
    body = _assemble(inst, S, exps, chosen, {}, iv, inst.step or bs.nice_step(S), n_side)
    return (S, spot["source"], exps, chosen, rolled, [notice] if notice else [], body,
            f"Black-Scholes model · spot {spot['source']} · IV {ivsrc}", False, spot["stale"])


def get_chain(inst: Instrument, requested: Optional[str] = None, n_side: int = 20) -> dict:
    if inst.nse:
        res = _chain_nse(inst, requested, n_side)
    elif inst.kind == "crypto":
        res = _chain_crypto(inst, requested, n_side)
    else:
        res = _chain_model(inst, requested, n_side)
    S, spot_src, exps, chosen, rolled, notes, body, src, live, stale = res
    return {
        "sym": inst.sym, "name": inst.name, "desk": inst.desk, "currency": inst.currency, "kind": inst.kind,
        "lot": _lot(inst), "spot": S, "spot_source": spot_src, "prev_close": prev_close(inst),
        "perp": perp_price(inst),
        "expiries": exps, "expiry": chosen["code"], "expiry_ts": chosen["ts"], "expiry_label": chosen["label"],
        "rolled_from": rolled,
        **body,
        "source": src, "live": live, "stale": stale, "notes": [n for n in notes if n],
        "server_time": expiry.now_ms(),
    }


def get_quote(inst: Instrument) -> dict:
    spot = get_spot(inst)
    return {"sym": inst.sym, "spot": spot["price"], "source": spot["source"], "stale": spot["stale"],
            "perp": perp_price(inst), "prev_close": prev_close(inst), "server_time": expiry.now_ms()}


# ------------------------------------------------------------------ settlement
FALLBACK_AFTER_MS = 6 * 3600_000  # if no historical print after 6h, settle at last known spot


def settlement_price(inst: Instrument, expiry_ts: int) -> Optional[Tuple[float, str]]:
    """Underlying price at the expiry timestamp; cached forever once found."""
    row = db.get_settlement(inst.sym, expiry_ts)
    if row:
        return row["price"], row["source"]
    now = expiry.now_ms()
    if now < expiry_ts:
        return None
    price, source = None, ""
    try:
        if inst.kind == "crypto":
            price, source = crypto.index_price_at(f"{inst.sym}USDT", expiry_ts), "Bybit index at expiry"
        elif inst.kind == "metal":
            price, source = crypto.index_price_at("XAUTUSDT", expiry_ts), "Bybit XAUT index at expiry"
            if price is None:
                price, source = yahoo.price_at(inst.yahoo, expiry_ts), "Yahoo GC=F at expiry"
        else:
            price, source = yahoo.price_at(inst.yahoo, expiry_ts), "Yahoo close at 15:30 IST"
    except Exception as e:  # noqa: BLE001 - any upstream failure just means "try later"
        log.info("historical settlement lookup failed for %s @%s: %s", inst.sym, expiry_ts, e)
        price = None
    if price is None and (now - expiry_ts < 15 * 60_000 or now - expiry_ts > FALLBACK_AFTER_MS):
        try:
            spot = get_spot(inst)
            price, source = spot["price"], f"spot when settled ({spot['source']})"
        except NoData:
            price = None
    if price is None or price <= 0:
        return None
    db.put_settlement(inst.sym, expiry_ts, float(price), source)
    return float(price), source
