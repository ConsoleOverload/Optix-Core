"""Paper portfolio state per user per desk, with server-side expiry settlement.

The browser runs the order ticket (market orders and manual exits) and saves the desk. Stop-losses,
targets, limit orders and alerts are the server's job (engine.py). The server is also the authority
on expiry: each option's expiry timestamp is derived here from its
expiry code (15:30 IST for NSE/BSE, 08:00 UTC for crypto and gold), never taken from the browser's
clock, and any option whose expiry has passed on the server clock is settled
at intrinsic value against the underlying's price at that timestamp (cached per contract in
settlement_prices), on every read, on every write and from a background loop - so positions
settle correctly even if nobody had the app open at expiry.

Everything the browser sends is rebuilt field by field (`validate`): unknown fields are dropped,
numbers must be finite and in range, text is trimmed. Read-check-write runs under a per-desk lock.
Settlement prices need network calls, so they are looked up before the lock is taken: a slow
provider can never hold up anybody's saves. The locks live in this process, so run one worker.
"""
import datetime as dt
import json
import logging
import math
import threading
from typing import Callable, List, Optional, Tuple

from . import bs, config, costs, db, expiry, market
from .instruments import resolve

log = logging.getLogger("paperdesk.portfolio")

DESKS = ("IN", "GL")
MAX_POS, MAX_ORDERS, MAX_JOURNAL, MAX_NOTICES, MAX_EQUITY, MAX_ALERTS = 500, 500, 5000, 50, 3000, 50


class StateError(ValueError):
    pass


class Conflict(Exception):
    """The desk changed on the server (another window, or an expiry settlement) since the
    client last loaded it. Carries the current state so the client can adopt it."""
    def __init__(self, state: dict):
        super().__init__("This desk was changed elsewhere since it was loaded.")
        self.state = state


_locks = [threading.Lock() for _ in range(64)]


def _lock(user_id: int, desk: str) -> threading.Lock:
    """One writer per desk: read-check-write must not interleave. Striped, so memory is fixed."""
    return _locks[hash((user_id, desk)) % len(_locks)]


def fresh_state(desk: str) -> dict:
    cap = config.START_CAPITAL[desk]
    return {"cash": cap, "start": cap, "real": 0.0, "pos": [], "pendingOrders": [], "journal": [],
            "uid": 0, "notices": [], "equity": [], "alerts": [], "costs": True, "rev": 0}


MAX_NUM = 1e15                 # far beyond any paper balance; keeps every sum finite
MAX_TS = 8_640_000_000_000_000  # largest time a JavaScript Date can hold
MAX_INT = 2 ** 53 - 1
FILLS = {"ask", "bid", "mark", "model", "limit"}
NOTICE_KINDS = {"settled", "cancelled", "stop", "target", "filled", "rejected", "alert"}
EXIT_KINDS = {"manual", "exit_all", "stop", "target", "expired_itm", "expired_otm"}


def _num(x, name: str, lo: float = -MAX_NUM, hi: float = MAX_NUM) -> float:
    if isinstance(x, bool):
        raise StateError(f"{name} must be a number")
    try:
        v = float(x)
    except (TypeError, ValueError, OverflowError):
        raise StateError(f"{name} must be a number") from None
    if not math.isfinite(v):
        raise StateError(f"{name} must be finite")
    if not lo <= v <= hi:
        raise StateError(f"{name} is out of range")
    return v


def _int(x, name: str, hi: int = MAX_INT) -> int:
    return int(_num(x or 0, name, 0, hi))


def _text(x, limit: int) -> str:
    """Plain text: control characters and broken surrogates (which cannot be sent back as UTF-8)
    are removed, and the length is capped."""
    if not isinstance(x, (str, int, float)) or isinstance(x, bool):
        return ""
    s = str(x)[:limit * 2].encode("utf-8", "ignore").decode()
    return "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in s)[:limit]


def _level(x, name: str) -> Optional[float]:
    """An optional price level (stop-loss, target): a positive number, or None when unset."""
    if x is None or x == "" or (x == 0 and not isinstance(x, bool)):
        return None
    v = _num(x, name, 0)
    if v <= 0:
        raise StateError(f"{name} must be positive")
    return v


def _contract_ts(item: dict, desk: str):
    """Authoritative expiry timestamp for a position/order, derived from its expiry code.
    A stored expTs is only used for legacy records whose code cannot be parsed."""
    ts = expiry.code_to_ts(str(item.get("exp") or ""), desk)
    if ts is not None:
        return ts
    legacy = item.get("expTs")
    if isinstance(legacy, (int, float)) and not isinstance(legacy, bool) and 0 < legacy <= MAX_TS:
        return int(legacy)
    return None


def _expiry_fields(raw: dict, desk: str) -> dict:
    """exp / expLabel / expTs of an option. Records from old versions that only carry a timestamp
    get the expiry code of that date, so every stored option has an expiry the server can check."""
    code = str(raw.get("exp") or "")
    ts = expiry.code_to_ts(code, desk)
    if ts is None:
        legacy = _contract_ts({"expTs": raw.get("expTs")}, desk)
        if legacy is not None:
            try:
                tz = expiry.IST if desk == "IN" else expiry.UTC
                code = dt.datetime.fromtimestamp(legacy / 1000, tz).date().isoformat()
                ts = expiry.code_to_ts(code, desk)
            except (ValueError, OverflowError, OSError):
                ts = None
    if ts is None:
        raise StateError("option contracts need a valid expiry date")
    return {"exp": code, "expLabel": _text(raw.get("expLabel"), 40), "expTs": ts}


def _contract(raw: dict, desk: str) -> dict:
    """Fields shared by positions and orders."""
    c = raw.get("c")
    if c not in ("C", "P", "F"):
        raise StateError("contract type must be C, P or F")
    inst = resolve(str(raw.get("u", ""))[:32])
    if not inst or inst.desk != desk:
        raise StateError(f"instrument {_text(raw.get('u'), 32)} does not belong to desk {desk}")
    q = _num(raw.get("q"), "quantity")
    if q == 0:
        raise StateError("quantity must not be zero")
    out = {"id": _int(raw.get("id"), "id"), "u": inst.sym, "K": 0, "c": c, "q": q, "t": _int(raw.get("t"), "time", MAX_TS)}
    if c == "F":
        out.update(exp="perpetual", expLabel="Perpetual")
        if raw.get("lev") is not None:
            out["lev"] = _num(raw["lev"], "leverage", 1, 1000)
    else:
        out["K"] = _num(raw.get("K"), "strike", 0)
        if out["K"] <= 0:
            raise StateError("strike must be positive")
        out.update(_expiry_fields(raw, desk))
    return out


def _entry_facts(raw: dict, out: dict, fields=("fee", "s0", "iv0", "g", "pop")) -> None:
    """Optional facts recorded when a trade opens or closes, used for charges and the trade coach:
    fee paid, underlying price (s0, s1), implied volatility in % (iv0, iv1), order group and the
    probability of profit shown at entry."""
    for f in fields:
        if raw.get(f) is None:
            continue
        if f == "g":
            out[f] = _int(raw[f], "group")
        else:
            out[f] = _num(raw[f], f, 0, 1 if f == "pop" else MAX_NUM)


def _position(raw: dict, desk: str) -> dict:
    out = _contract(raw, desk)
    out["e"] = _num(raw.get("e"), "entry price", 0)
    out["sl"], out["tp"] = _level(raw.get("sl"), "stop-loss"), _level(raw.get("tp"), "target")
    if raw.get("fill") in FILLS:
        out["fill"] = raw["fill"]
    _entry_facts(raw, out)
    return out


def _order(raw: dict, desk: str) -> dict:
    out = _contract(raw, desk)
    out["targetPx"] = _level(raw.get("targetPx"), "limit price")
    if out["targetPx"] is None:
        raise StateError("limit price must be positive")
    out["type"] = "LIMIT"
    _entry_facts(raw, out, ("g", "pop"))
    return out


def _alert(raw: dict, desk: str) -> dict:
    """{id, kind, op, level, t} plus u for alerts on an instrument. Kinds: spot = its price, iv = its
    at-the-money implied volatility in %, upl = the desk's open P&L."""
    kind, op = raw.get("kind"), raw.get("op")
    if kind not in ("spot", "iv", "upl") or op not in ("ge", "le"):
        raise StateError("unknown alert type")
    out = {"id": _int(raw.get("id"), "id"), "kind": kind, "op": op, "t": _int(raw.get("t"), "time", MAX_TS),
           "level": _num(raw.get("level"), "alert level")}
    if kind != "upl":
        inst = resolve(str(raw.get("u", ""))[:32])
        if not inst or inst.desk != desk:
            raise StateError("that alert is for an instrument on the other desk")
        if out["level"] <= 0:
            raise StateError("alert level must be positive")
        out["u"] = inst.sym
    return out


def _journal_entry(raw: dict, desk: str) -> dict:
    """History is kept even for instruments the app no longer lists."""
    c = raw.get("c")
    if c not in ("C", "P", "F"):
        raise StateError("contract type must be C, P or F")
    inst = resolve(str(raw.get("u", ""))[:32])
    out = {"id": _int(raw.get("id"), "id"), "u": inst.sym if inst else _text(raw.get("u"), 32), "c": c}
    for f in ("K", "q", "e", "x", "pl"):
        out[f] = _num(raw[f] if raw.get(f) is not None else 0, f)
    out["t0"], out["t1"] = _int(raw.get("t0"), "time", MAX_TS), _int(raw.get("t1"), "time", MAX_TS)
    out["n"] = _text(raw.get("n"), 300)
    out["exp"], out["expLabel"] = _text(raw.get("exp"), 16), _text(raw.get("expLabel"), 40)
    if raw.get("kind") in EXIT_KINDS:
        out["kind"] = raw["kind"]
    if raw.get("note"):
        out["note"] = _text(raw["note"], 200)
    if raw.get("lev") is not None:
        out["lev"] = _num(raw["lev"], "leverage", 1, 1000)
    _entry_facts(raw, out, ("fee", "s0", "iv0", "s1", "iv1", "g", "pop"))
    if raw.get("settled"):
        out["settled"] = True
        if raw.get("settleSpot") is not None:
            out["settleSpot"] = _num(raw["settleSpot"], "settlement price")
    return out


def _notice_entry(raw: dict, _desk: str) -> dict:
    kind = raw.get("kind") if raw.get("kind") in NOTICE_KINDS else "info"
    out = {"kind": kind, "text": _text(raw.get("text"), 300), "ts": _int(raw.get("ts"), "time", MAX_TS)}
    if raw.get("pl") is not None:
        out["pl"] = _num(raw["pl"], "pl")
    if raw.get("ref") is not None:
        out["ref"] = _int(raw["ref"], "ref")
    return out


def _equity_points(raw) -> list:
    """Equity snapshots recorded by the browser while the desk is open: [{t, eq, real, upl}]."""
    if not isinstance(raw, list):
        return []
    out = []
    for e in raw[-MAX_EQUITY:]:
        if not isinstance(e, dict):
            continue
        try:
            pt = {"t": _int(e.get("t"), "t", MAX_TS), "eq": _num(e.get("eq"), "eq"),
                  "real": _num(e.get("real", 0), "real"), "upl": _num(e.get("upl", 0), "upl")}
        except StateError:
            continue
        if pt["t"] > 0:
            out.append(pt)
    out.sort(key=lambda x: x["t"])
    return out


def validate(desk: str, state: dict) -> dict:
    """Rebuild a desk from untrusted JSON. The result holds only known fields with sane values."""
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
    out["uid"] = _int(state.get("uid"), "uid")
    out["rev"] = _int(state.get("rev"), "rev")
    for key, cap, build in (("pos", MAX_POS, _position), ("pendingOrders", MAX_ORDERS, _order),
                            ("journal", MAX_JOURNAL, _journal_entry), ("notices", MAX_NOTICES, _notice_entry),
                            ("alerts", MAX_ALERTS, _alert)):
        val = state.get(key, [])
        if not isinstance(val, list):
            raise StateError(f"{key} must be a list")
        out[key] = [build(v, desk) for v in val[-cap:] if isinstance(v, dict)]
    out["equity"] = _equity_points(state.get("equity"))
    out["costs"] = state.get("costs") is not False
    return out


def next_expiry(desk: str, state: dict) -> int:
    """Earliest expiry held or on order, so the settlement loop only opens desks that are due."""
    ts = [_contract_ts(p, desk) for p in (state.get("pos") or []) + (state.get("pendingOrders") or [])
          if p.get("c") in ("C", "P")]
    return min((t for t in ts if t is not None), default=db.NEVER)


def _watch(state: dict) -> str:
    from . import engine   # engine imports this module
    w = engine.watch(state)
    return json.dumps(w, separators=(",", ":"), allow_nan=False) if w else ""


def _store(user_id: int, desk: str, state: dict) -> None:
    db.put_portfolio(user_id, desk, state, next_expiry(desk, state), _watch(state))


def notice(state: dict, kind: str, text: str, ts: int, **more) -> None:
    old = state.get("notices") or []
    ts = max(ts, old[-1]["ts"] + 1) if old else ts    # strictly rising: the browser shows what is newer than it has seen
    state["notices"] = (state.get("notices") or [])[-(MAX_NOTICES - 1):] + [{"kind": kind, "text": text, "ts": ts, **more}]


def update(user_id: int, desk: str, change: Callable) -> List[dict]:
    """Apply `change(state) -> events` to a stored desk under its lock. Saved only if it did something."""
    with _lock(user_id, desk):
        st = db.get_portfolio(user_id, desk)
        if st is None:
            return []
        for k, v in fresh_state(desk).items():   # fields an older version did not store
            st.setdefault(k, v)
        events = change(st)
        if events:
            st["rev"] = int(st.get("rev", 0)) + 1
            _store(user_id, desk, st)
        return events


def _due(desk: str, state: Optional[dict], now: int) -> set:
    """{(symbol, expiry timestamp)} of the expired option positions in a desk."""
    out = set()
    for p in (state or {}).get("pos") or []:
        if p.get("c") in ("C", "P"):
            ts = _contract_ts(p, desk)
            if ts is not None and now >= ts:
                out.add((p["u"], ts))
    return out


def _lookup(due: set, known: Optional[dict] = None) -> Callable:
    """Fetch settlement prices (network) and return a price function that never does."""
    prices = known if known is not None else {}
    for sym, ts in due:
        if (sym, ts) not in prices:
            inst = resolve(sym)
            prices[sym, ts] = market.settlement_price(inst, ts) if inst else None
    return lambda inst, ts: prices.get((inst.sym, ts))


def settle(desk: str, state: dict, now: int = None, price: Callable = None) -> Tuple[dict, List[dict]]:
    """Settle expired option positions and cancel orders on expired contracts.
    Returns (state, events). Positions whose settlement price is not yet known stay open.
    `price(inst, ts)` supplies settlement prices; by default they are looked up here and now."""
    price = price or market.settlement_price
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
        sp = price(inst, ts) if inst else None
        if sp is None:
            keep.append(p)  # try again on the next pass
            continue
        S, src = sp
        K, cp, q, e = float(p["K"]), p["c"], float(p["q"]), float(p["e"])
        x = bs.intrinsic(S, K, cp)
        fee = costs.expiry_fee(desk, p["u"], q, x, S, str(p.get("exp") or "")) if state.get("costs", True) else 0.0
        paid = float(p.get("fee") or 0) + fee
        pl = (x - e) * q - paid
        state["cash"] = state.get("cash", 0) + q * x - fee
        state["real"] = state.get("real", 0) + pl
        label = f"{p['u']} {K:g} {'CE' if cp == 'C' else 'PE'}"
        exp_label = p.get("expLabel") or p.get("exp") or ""
        note = (f"Expired ITM - settled at intrinsic {cur}{x:,.2f} (underlying {S:,.2f}, {src})" if x > 0
                else f"Expired worthless OTM (underlying {S:,.2f}, {src})")
        state.setdefault("journal", []).append({
            "id": p.get("id"), "u": p["u"], "K": K, "c": cp, "q": q, "e": e, "x": x, "pl": pl,
            "t0": p.get("t", 0), "t1": ts, "n": note, "exp": p.get("exp", ""), "expLabel": exp_label,
            "settled": True, "settleSpot": S, "s1": S, "fee": paid,
            **{k: p[k] for k in ("s0", "iv0", "g", "pop") if p.get(k) is not None},
        })
        text = f"{label} ({exp_label}) expired: " + (f"ITM, settled at {cur}{x:,.2f}" if x > 0 else "worthless")
        notice(state, "settled", text, now, pl=pl, ref=p.get("id") or 0)
        events.append({"kind": "settled", "text": text, "pl": pl})
    state["pos"] = keep

    orders = []
    for o in state.get("pendingOrders", []):
        ts = _contract_ts(o, desk) if o.get("c") in ("C", "P") else None
        if ts is not None and now >= ts:
            text = f"Limit order {o.get('u')} {float(o.get('K', 0)):g} {'CE' if o.get('c') == 'C' else 'PE'} cancelled: contract expired"
            notice(state, "cancelled", text, now)
            events.append({"kind": "cancelled", "text": text})
        else:
            orders.append(o)
    state["pendingOrders"] = orders
    if events:
        state["rev"] = int(state.get("rev", 0)) + 1
    return state, events


def _settle_stored(user_id: int, desk: str, known: Optional[dict] = None) -> Tuple[Optional[dict], List[dict]]:
    """Settle a stored desk: prices first, then re-read and update under the lock."""
    price = _lookup(_due(desk, db.get_portfolio(user_id, desk), expiry.now_ms()), known)
    with _lock(user_id, desk):
        st = db.get_portfolio(user_id, desk)
        if st is None:
            return None, []
        st, events = settle(desk, st, price=price)
        if events:
            _store(user_id, desk, st)
        return st, events


def load(user_id: int, desk: str) -> Tuple[dict, List[dict]]:
    st, events = _settle_stored(user_id, desk)
    if st is not None:
        return st, events
    with _lock(user_id, desk):
        st = db.get_portfolio(user_id, desk)  # another request may have created it meanwhile
        if st is None:
            st = fresh_state(desk)
            _store(user_id, desk, st)
        return st, []


HISTORY = ("journal", "equity")   # the large, mostly append-only parts of a desk


def save(user_id: int, desk: str, incoming: dict, keep: tuple = ()) -> Tuple[dict, List[dict]]:
    """`keep` names history the client left out because it has not changed since the revision it
    sends: the stored copy is used, so a small edit does not carry thousands of old trades.

    Optimistic concurrency: the client sends the `rev` it last received. If the stored desk
    has moved on (another window saved, or the server settled an expiry), the save is refused
    with Conflict instead of silently overwriting newer data."""
    st = validate(desk, incoming)
    now = expiry.now_ms()
    price = _lookup(_due(desk, st, now) | _due(desk, db.get_portfolio(user_id, desk), now))
    with _lock(user_id, desk):
        stored = db.get_portfolio(user_id, desk)
        stored_rev = int(stored.get("rev", 0)) if stored else 0
        if stored is not None and st["rev"] < stored_rev:
            cur, events = settle(desk, stored, price=price)
            if events:
                _store(user_id, desk, cur)
            raise Conflict(cur)
        for k in keep:
            st[k] = (stored or {}).get(k) or []
        st["rev"] = stored_rev + 1
        st, events = settle(desk, st, price=price)
        _store(user_id, desk, st)
        return st, events


def settle_all() -> int:
    """Background pass over every desk with something expired. Returns number of events."""
    n, known = 0, {}  # one price lookup per contract per pass, however many desks hold it
    for user_id, desk in db.portfolios_due(expiry.now_ms()):
        try:
            st, events = _settle_stored(user_id, desk, known)
            n += len(events)
            if st is not None and not events:
                reindex(user_id, desk)
        except Exception as e:  # one bad portfolio must not stop the loop
            log.warning("settlement failed for user %s desk %s: %s", user_id, desk, e)
    return n


def reindex(user_id: int, desk: str) -> None:
    """Fill in the index columns of a desk stored by an older version."""
    with _lock(user_id, desk):
        st = db.get_portfolio(user_id, desk)
        if st is not None:
            db.set_index(user_id, desk, next_expiry(desk, st), int(st.get("rev") or 0), _watch(st))
