"""Paper portfolio state per user per desk, with server-side expiry settlement.

This module stores desks and settles expired contracts. What users do to a desk is in desk.py; stops,
targets, limit orders and alerts are in engine.py.

A desk in memory is its present state plus two lists, `journal` and `equity`. While a desk is being
changed those lists hold only what the change adds: the history itself stays in the database, so no
command ever has to read it. `load` is the exception and returns everything.

The server is the authority on expiry: each option's expiry timestamp is derived here from its expiry
code (15:30 IST for NSE/BSE indices, 08:00 UTC for crypto and gold, see expiry.py), never taken from the browser's clock, and
any option whose expiry has passed is settled at intrinsic value against the underlying's price at that
timestamp (one price per contract, kept in settlement_prices), whenever the desk is opened and from a
background loop, so positions settle correctly even if nobody had the app open.

A desk imported from an old version is rebuilt field by field (`validate`): unknown fields are dropped,
numbers must be finite and in range, text is trimmed. Changes to a desk are made one at a time, under a
lock, and stored only if the desk is still at the revision that was read, so no update can be lost.
Settlement prices need network calls, so they are looked up before the lock is taken: a slow provider
can never hold up anybody's orders.
"""
import datetime as dt
import json
import logging
import math
import threading
from typing import Callable, Iterable, List, Optional, Tuple

from . import bs, config, costs, db, expiry, ledger, market
from .instruments import resolve

log = logging.getLogger("paperdesk.portfolio")

DESKS = ("IN", "GL")
MAX_POS, MAX_ORDERS, MAX_NOTICES, MAX_EQUITY, MAX_ALERTS = 500, 500, 50, 3000, 50


class StateError(ValueError):
    pass


_locks = [threading.Lock() for _ in range(64)]


def _lock(user_id: int, desk: str) -> threading.Lock:
    """One writer per desk: read-check-write must not interleave. Striped, so memory is fixed."""
    return _locks[hash((user_id, desk)) % len(_locks)]


def fresh_state(desk: str) -> dict:
    cap = config.START_CAPITAL[desk]
    return {"cash": cap, "start": cap, "real": 0.0, "pos": [], "pendingOrders": [], "journal": [],
            "uid": 0, "notices": [], "equity": [], "alerts": [], "costs": True, "rev": 0, "limits": {},
            "jn": 0, "en": 0, "et": 0,      # closed trades and equity points stored, and the time of the last point
            "jv": 0, "ev": 0,               # raised when that history changes other than by growing
            "ln": 0, "lh": ""}              # entries in the ledger, and the hash of the last one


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


def _on_share(item: dict) -> bool:
    inst = resolve(str(item.get("u") or "")[:32])
    return bool(inst and inst.kind == "stock")


def _contract_ts(item: dict, desk: str):
    """Authoritative expiry timestamp for a position/order, derived from its expiry code.
    A stored expTs is only used for legacy records whose code cannot be parsed."""
    ts = expiry.code_to_ts(str(item.get("exp") or ""), desk, _on_share(item))
    if ts is not None:
        return ts
    legacy = item.get("expTs")
    if isinstance(legacy, (int, float)) and not isinstance(legacy, bool) and 0 < legacy <= MAX_TS:
        return int(legacy)
    return None


def _expiry_fields(raw: dict, desk: str) -> dict:
    """exp / expLabel / expTs of an option. Records from old versions that only carry a timestamp
    get the expiry code of that date, so every stored option has an expiry the server can check."""
    code, stock = str(raw.get("exp") or ""), _on_share(raw)
    ts = expiry.code_to_ts(code, desk, stock)
    if ts is None:
        legacy = _contract_ts({"expTs": raw.get("expTs")}, desk)
        if legacy is not None:
            try:
                tz = expiry.IST if desk == "IN" else expiry.UTC
                code = dt.datetime.fromtimestamp(legacy / 1000, tz).date().isoformat()
                ts = expiry.code_to_ts(code, desk, stock)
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


def _entry_facts(raw: dict, out: dict, fields=("fee", "s0", "f0", "iv0", "g", "pop")) -> None:
    """Optional facts recorded when a trade opens or closes, used for charges and the trade coach:
    fee paid, underlying price (s0, s1), where the options saw it if that was elsewhere (f0, f1; see
    surface.seen_spot), implied volatility in % (iv0, iv1), order group and the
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
    if raw.get("trail") is not None:
        out["trail"] = _level(raw["trail"], "trailing distance")
    _entry_facts(raw, out)
    return out


def _order(raw: dict, desk: str) -> dict:
    out = _contract(raw, desk)
    out["targetPx"] = _level(raw.get("targetPx"), "limit price")
    if out["targetPx"] is None:
        raise StateError("limit price must be positive")
    out["type"] = "LIMIT"
    out["sl"], out["tp"] = _level(raw.get("sl"), "stop-loss"), _level(raw.get("tp"), "target")
    _entry_facts(raw, out, ("g", "pop"))
    return out


def _limits(raw) -> dict:
    """The user's own risk rules: most to lose on one trade and in one day; orders a day (count); minutes to
    wait after a losing trade (pause); and lock: rules can be tightened at once but loosened only from tomorrow."""
    raw = raw if isinstance(raw, dict) else {}
    out = {k: v for k in ("trade", "day") if (v := _level(raw.get(k), "limit")) is not None}
    out.update({k: v for k, hi in (("count", 1000), ("pause", 1440)) if (v := _int(raw.get(k), k, hi))})
    if raw.get("lock") is True:
        out["lock"] = True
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
    _entry_facts(raw, out, ("fee", "s0", "f0", "iv0", "s1", "f1", "iv1", "g", "pop"))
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
    """Equity points of an imported or older desk: [{t, eq, real, upl}], in order of time."""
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
                            ("journal", MAX_INT, _journal_entry), ("notices", MAX_NOTICES, _notice_entry),
                            ("alerts", MAX_ALERTS, _alert)):
        val = state.get(key, [])
        if not isinstance(val, list):
            raise StateError(f"{key} must be a list")
        out[key] = [build(v, desk) for v in val[-cap:] if isinstance(v, dict)]
    out["equity"] = _equity_points(state.get("equity"))
    out["costs"] = state.get("costs") is not False
    out["jv"], out["ev"] = _int(state.get("jv"), "jv"), _int(state.get("ev"), "ev")
    out["limits"] = _limits(state.get("limits"))
    return out


def next_expiry(desk: str, state: dict) -> int:
    """Earliest expiry held or on order, so the settlement loop only opens desks that are due."""
    ts = [_contract_ts(p, desk) for p in (state.get("pos") or []) + (state.get("pendingOrders") or [])
          if p.get("c") in ("C", "P")]
    return min((t for t in ts if t is not None), default=db.NEVER)


def index(desk: str, state: dict) -> Tuple[int, str, int]:
    """What the background loops look for without opening the desk: next expiry, what the order engine
    must watch, and the number of open positions."""
    from . import engine   # engine imports this module
    w = engine.watch(state)
    return next_expiry(desk, state), db.dumps(w) if w else "", len(state["pos"])


# ------------------------------------------------------------------ reading and storing
def _open(user_id: int, desk: str) -> Optional[dict]:
    """The stored desk without its history, or None if there is none yet."""
    text = db.desk(user_id, desk)
    return None if text is None else {**json.loads(text), "journal": [], "equity": []}


def split(state: dict) -> Tuple[dict, List[dict], List[dict], dict]:
    """A changed desk as (what it is now, trades closed, equity points added, what else to do with its history)."""
    journal, equity = state["journal"], state["equity"]
    state["jn"] += len(journal)
    if equity:
        state["en"] += len(equity)
        state["et"] = equity[-1]["t"]
    todo = state.pop("todo", {})
    return {k: v for k, v in state.items() if k not in ("journal", "equity", "log")}, journal, equity, todo


def _store(user_id: int, desk: str, state: dict, was: Optional[int], entries: Iterable[tuple] = ()) -> bool:
    """Write a desk and what its history gained. False if the stored desk is no longer at revision `was`."""
    core, journal, equity, todo = split(state)
    return db.commit_desk(user_id, desk, was, core, index(desk, core), journal, equity, todo, entries)


def forget(state: dict, what: str) -> None:
    """Clear the `journal` or `equity` history once the change is stored."""
    state.setdefault("todo", {}).setdefault("clear", []).append(what)
    state[what] = []
    if what == "journal":
        state.update(jn=0, jv=state["jv"] + 1)
    else:
        state.update(en=0, et=0, ev=state["ev"] + 1)


def thin_equity(state: dict) -> None:
    """Keep the recent detail of a long equity history and drop every other point of the older half."""
    state.setdefault("todo", {})["thin"] = True
    state.update(en=state["en"] - state["en"] // 2 // 2, ev=state["ev"] + 1)


def notice(state: dict, kind: str, text: str, ts: int, **more) -> None:
    old = state.get("notices") or []
    ts = max(ts, old[-1]["ts"] + 1) if old else ts    # strictly rising: the browser shows what is newer than it has seen
    state["notices"] = (state.get("notices") or [])[-(MAX_NOTICES - 1):] + [{"kind": kind, "text": text, "ts": ts, **more}]


def update(user_id: int, desk: str, change: Callable) -> Tuple[Optional[dict], List[dict]]:
    """Apply `change(state) -> events` to a stored desk, and store it if that did something. Returns the
    desk as it now is, and the events. Should another process change the desk meanwhile, `change` runs
    again on the newer one."""
    with _lock(user_id, desk):
        for _ in range(8):
            st = _open(user_id, desk)
            if st is None:
                return None, []
            opening = ledger.before(st)
            events = change(st)
            if not events:
                return st, []
            entries = ledger.seal(st, opening)
            was = st["rev"]
            st["rev"] = was + 1
            if _store(user_id, desk, st, was, entries):
                return st, events
    raise StateError("This desk is being changed by something else. Try again.")


def current(user_id: int, desk: str) -> dict:
    """The desk as it now is, without its history: created if it is new, anything expired settled."""
    st = _open(user_id, desk)
    if st is None:
        st = fresh_state(desk)
        if not _store(user_id, desk, st, None):      # another request made it meanwhile
            st = _open(user_id, desk)
        return st
    if next_expiry(desk, st) <= expiry.now_ms():
        st, _ = _settle_stored(user_id, desk, st)
    return st


def load(user_id: int, desk: str) -> dict:
    """A whole desk, history included."""
    st = current(user_id, desk)
    for key, rows in (("journal", db.journal_rows), ("equity", db.equity_rows)):
        st[key] = [json.loads(x) for x in rows(user_id, desk)]
    return st


# ------------------------------------------------------------------ settlement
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
        ledger.note(state, "settle", id=p.get("id"), g=p.get("g"), u=p["u"], K=K, c=cp, exp=p.get("exp"), q=q, e=e, px=x, fee=fee, pl=pl, r=pl / state["start"] * 100 if state.get("start") else None,
                    spot=S, src=src, at=ts)
        state.setdefault("journal", []).append({
            "id": p.get("id"), "u": p["u"], "K": K, "c": cp, "q": q, "e": e, "x": x, "pl": pl,
            "t0": p.get("t", 0), "t1": ts, "n": note, "exp": p.get("exp", ""), "expLabel": exp_label,
            "settled": True, "settleSpot": S, "s1": S, "fee": paid,
            **{k: p[k] for k in ("s0", "f0", "iv0", "g", "pop") if p.get(k) is not None},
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
    return state, events


def _settle_stored(user_id: int, desk: str, st: Optional[dict], known: Optional[dict] = None) -> Tuple[Optional[dict], List[dict]]:
    """Settle what has expired in a stored desk (`st` is a copy just read). Prices come first, unlocked."""
    price = _lookup(_due(desk, st, expiry.now_ms()), known)
    return update(user_id, desk, lambda s: settle(desk, s, price=price)[1])


def settle_all() -> int:
    """Background pass over every desk with something expired. Returns number of events."""
    n, known = 0, {}  # one price lookup per contract per pass, however many desks hold it
    for user_id, desk in db.portfolios_due(expiry.now_ms()):
        try:
            n += len(_settle_stored(user_id, desk, _open(user_id, desk), known)[1])
        except Exception as e:  # one bad portfolio must not stop the loop
            log.warning("settlement failed for user %s desk %s: %s", user_id, desk, e)
    return n
