"""Paper portfolio state per user per desk, with server-side expiry settlement.

The browser runs the order ticket (market/limit fills, SL/TP) and saves the whole desk state.
The server is the authority on expiry: each option's expiry timestamp is derived here from its
expiry code (15:30 IST for NSE/BSE, 08:00 UTC for crypto and gold), never taken from the browser's
clock, and any option whose expiry has passed on the server clock is settled
at intrinsic value against the underlying's price at that timestamp (cached per contract in
settlement_prices), on every read, on every write and from a background loop - so positions
settle correctly even if nobody had the app open at expiry.
"""
import logging
import math
import threading
from typing import List, Tuple

from . import bs, config, db, expiry, market
from .instruments import resolve

log = logging.getLogger("paperdesk.portfolio")

DESKS = ("IN", "GL")
MAX_POS, MAX_ORDERS, MAX_JOURNAL, MAX_NOTICES, MAX_EQUITY = 500, 500, 5000, 50, 3000


class StateError(ValueError):
    pass


class Conflict(Exception):
    """The desk changed on the server (another window, or an expiry settlement) since the
    client last loaded it. Carries the current state so the client can adopt it."""
    def __init__(self, state: dict):
        super().__init__("This desk was changed elsewhere since it was loaded.")
        self.state = state


_write_lock = threading.Lock()  # one writer at a time: read-check-write must not interleave


def fresh_state(desk: str) -> dict:
    cap = config.START_CAPITAL[desk]
    return {"cash": cap, "start": cap, "real": 0.0, "pos": [], "pendingOrders": [], "journal": [],
            "uid": 0, "notices": [], "equity": [], "rev": 0}


def _num(x, name: str) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise StateError(f"{name} must be a number")
    if math.isnan(v) or math.isinf(v):
        raise StateError(f"{name} must be finite")
    return v


def _contract_ts(item: dict, desk: str):
    """Authoritative expiry timestamp for a position/order, derived from its expiry code.
    A stored expTs is only used for legacy records whose code cannot be parsed."""
    ts = expiry.code_to_ts(str(item.get("exp") or ""), desk)
    if ts is not None:
        return ts
    legacy = item.get("expTs")
    if isinstance(legacy, (int, float)) and legacy > 0:
        return int(legacy)
    return None


def _equity_points(raw) -> list:
    """Equity snapshots recorded by the browser while the desk is open: [{t, eq, real, upl}]."""
    if not isinstance(raw, list):
        return []
    out = []
    for e in raw[-MAX_EQUITY:]:
        if not isinstance(e, dict):
            continue
        try:
            pt = {"t": int(_num(e.get("t"), "t")), "eq": _num(e.get("eq"), "eq"),
                  "real": _num(e.get("real", 0), "real"), "upl": _num(e.get("upl", 0), "upl")}
        except StateError:
            continue
        if pt["t"] > 0:
            out.append(pt)
    out.sort(key=lambda x: x["t"])
    return out


def validate(desk: str, state: dict) -> dict:
    if desk not in DESKS:
        raise StateError("unknown desk")
    if not isinstance(state, dict):
        raise StateError("state must be an object")
    out = fresh_state(desk)
    for k in ("cash", "start", "real"):
        if k in state:
            out[k] = _num(state[k], k)
    if out["start"] <= 0:
        raise StateError("start capital must be positive")
    out["uid"] = int(_num(state.get("uid", 0), "uid"))
    out["rev"] = int(_num(state.get("rev", 0), "rev"))
    for key, cap in (("pos", MAX_POS), ("pendingOrders", MAX_ORDERS), ("journal", MAX_JOURNAL),
                     ("notices", MAX_NOTICES)):
        val = state.get(key, [])
        if not isinstance(val, list):
            raise StateError(f"{key} must be a list")
        if len(val) > cap:
            val = val[-cap:]
        out[key] = [v for v in val if isinstance(v, dict)]
    for p in out["pos"] + out["pendingOrders"]:
        for f in ("q", "K"):
            p[f] = _num(p.get(f, 0), f)
        if p.get("c") not in ("C", "P", "F"):
            raise StateError("contract type must be C, P or F")
        inst = resolve(str(p.get("u", "")))
        if not inst or inst.desk != desk:
            raise StateError(f"instrument {p.get('u')} does not belong to desk {desk}")
        p["u"] = inst.sym
        if p["c"] != "F":
            ts = _contract_ts(p, desk)
            if ts:
                p["expTs"] = ts  # overwrite whatever the browser sent
    for p in out["pos"]:
        p["e"] = _num(p.get("e", 0), "entry price")
    out["equity"] = _equity_points(state.get("equity"))
    return out


def _notice(state: dict, kind: str, text: str, ts: int) -> None:
    state["notices"] = (state.get("notices") or [])[-(MAX_NOTICES - 1):] + [{"kind": kind, "text": text, "ts": ts}]


def settle(desk: str, state: dict, now: int = None) -> Tuple[dict, List[dict]]:
    """Settle expired option positions and cancel orders on expired contracts.
    Returns (state, events). Positions whose settlement price is not yet known stay open."""
    now = now if now is not None else expiry.now_ms()
    events = []
    cur = "₹" if desk == "IN" else "$"
    keep = []
    for p in state.get("pos", []):
        ts = _contract_ts(p, desk) if p.get("c") in ("C", "P") else None
        if ts is None or now < ts:
            keep.append(p)
            continue
        inst = resolve(p["u"])
        sp = market.settlement_price(inst, ts) if inst else None
        if sp is None:
            keep.append(p)  # try again on the next pass
            continue
        S, src = sp
        K, cp, q, e = float(p["K"]), p["c"], float(p["q"]), float(p["e"])
        x = bs.intrinsic(S, K, cp)
        pl = (x - e) * q
        state["cash"] = state.get("cash", 0) + q * x
        state["real"] = state.get("real", 0) + pl
        label = f"{p['u']} {K:g} {'CE' if cp == 'C' else 'PE'}"
        exp_label = p.get("expLabel") or p.get("exp") or ""
        note = (f"Expired ITM - settled at intrinsic {cur}{x:,.2f} (underlying {S:,.2f}, {src})" if x > 0
                else f"Expired worthless OTM (underlying {S:,.2f}, {src})")
        state.setdefault("journal", []).append({
            "id": p.get("id"), "u": p["u"], "K": K, "c": cp, "q": q, "e": e, "x": x, "pl": pl,
            "t0": p.get("t", 0), "t1": ts, "n": note, "exp": p.get("exp", ""), "expLabel": exp_label,
            "settled": True, "settleSpot": S,
        })
        text = f"{label} ({exp_label}) expired: " + (f"ITM, settled at {cur}{x:,.2f}" if x > 0 else "worthless")
        _notice(state, "settled", text, now)
        events.append({"kind": "settled", "text": text, "pl": pl})
    state["pos"] = keep

    orders = []
    for o in state.get("pendingOrders", []):
        ts = _contract_ts(o, desk) if o.get("c") in ("C", "P") else None
        if ts is not None and now >= ts:
            text = f"Limit order {o.get('u')} {float(o.get('K', 0)):g} {'CE' if o.get('c') == 'C' else 'PE'} cancelled: contract expired"
            _notice(state, "cancelled", text, now)
            events.append({"kind": "cancelled", "text": text})
        else:
            orders.append(o)
    state["pendingOrders"] = orders
    if events:
        state["rev"] = int(state.get("rev", 0)) + 1
    return state, events


def load(user_id: int, desk: str) -> Tuple[dict, List[dict]]:
    with _write_lock:
        st = db.get_portfolio(user_id, desk)
        if st is None:
            st = fresh_state(desk)
            db.put_portfolio(user_id, desk, st)
            return st, []
        st, events = settle(desk, st)
        if events:
            db.put_portfolio(user_id, desk, st)
        return st, events


def save(user_id: int, desk: str, incoming: dict) -> Tuple[dict, List[dict]]:
    """Optimistic concurrency: the client sends the `rev` it last received. If the stored desk
    has moved on (another window saved, or the server settled an expiry), the save is refused
    with Conflict instead of silently overwriting newer data."""
    st = validate(desk, incoming)
    with _write_lock:
        stored = db.get_portfolio(user_id, desk)
        stored_rev = int(stored.get("rev", 0)) if stored else 0
        if stored is not None and st["rev"] < stored_rev:
            cur, events = settle(desk, stored)
            if events:
                db.put_portfolio(user_id, desk, cur)
            raise Conflict(cur)
        st["rev"] = stored_rev + 1
        st, events = settle(desk, st)
        db.put_portfolio(user_id, desk, st)
        return st, events


def settle_all() -> int:
    """Background pass over every stored portfolio. Returns number of events."""
    n = 0
    for user_id, desk, _ in db.portfolios_with_open_options():
        try:
            with _write_lock:
                st = db.get_portfolio(user_id, desk)   # re-read under the lock
                st, events = settle(desk, st)
                if events:
                    db.put_portfolio(user_id, desk, st)
            n += len(events)
        except Exception as e:  # one bad portfolio must not stop the loop
            log.warning("settlement failed for user %s desk %s: %s", user_id, desk, e)
    return n
