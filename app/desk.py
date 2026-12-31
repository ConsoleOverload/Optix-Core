"""What a signed-in user can do to a desk. The browser sends an intention; the server prices it, checks
funds, market hours and the user's own risk rules, and records the result. Balances, fills and
positions are never taken from the browser.

Every command acts on a "book": `Live` here, or a practice session (replay.py), which keeps its desk and
its prices elsewhere. The answer is JSON text holding the desk as it now is. The trade journal and equity
history can be long, so only what the browser does not have yet is sent (see `view`).
"""
import datetime as dt
import json
from typing import Callable, Dict, List, Optional

from . import costs, db, engine, expiry, ledger, market, portfolio
from .instruments import resolve
from .portfolio import StateError, _int, _num, _text

MAX_LEGS, MAX_LOTS = 20, 1000
HOURS = "NSE and BSE options trade from 09:15 to 15:45 IST"


class Refused(StateError):
    """The command was understood but cannot be done. The message is shown to the user."""


class Live:
    """A user's own desks, stored in the database and priced by the market as it is now."""

    def __init__(self, user_id: int):
        self.user_id = user_id

    def now(self) -> int:
        return expiry.now_ms()

    def state(self, desk: str) -> dict:
        return portfolio.current(self.user_id, desk)

    def update(self, desk: str, change: Callable) -> dict:
        return portfolio.update(self.user_id, desk, change)[0]

    def rows(self, desk: str, what: str, after: int = 0) -> List[str]:
        """Closed trades numbered above `after`, or equity points later than it, each as JSON text."""
        return (db.journal_rows if what == "journal" else db.equity_rows)(self.user_id, desk, after)

    def trade(self, desk: str, trade_id: int, t1: int) -> Optional[tuple]:
        return db.journal_find(self.user_id, desk, trade_id, t1)

    def trades_since(self, desk: str, t: int) -> List[dict]:
        return db.trades_since(self.user_id, desk, t)

    def closed_since(self, desk: str, t: int) -> float:
        return db.closed_since(self.user_id, desk, t)

    def prices(self, pos: List[dict], legs: List[dict], everything: bool = False) -> engine.Prices:
        """What is needed to value these positions and contracts. While NSE and BSE are closed only `legs`
        are looked up, unless `everything` is wanted. Network, so called before locking."""
        must = {(x["u"], x["exp"]) for x in (pos + legs if everything else legs) if x["c"] != "F"}
        return engine.fetch([("", {"pos": _slim(pos), "pendingOrders": _slim(legs), "alerts": []})], self.now(), must)

    def last_spot(self, sym: str) -> Optional[float]:
        row = db.get_last_price(sym)
        return row["price"] if row and row["price"] and row["price"] > 0 else None


def _slim(items: List[dict]) -> List[dict]:
    return [{k: p.get(k) for k in ("u", "K", "c", "exp", "expTs")} for p in items]


# ------------------------------------------------------------------ sending a desk to the browser
PRIVATE = ("journal", "equity", "keys", "jn", "en", "et", "ln", "lh", "gap", "log", "today")      # not part of what the browser is sent as such


def token(st: dict) -> str:
    """How much of the long lists a browser holds: version and length of the journal, version and last
    time of the equity history."""
    return f"{st['jv']}.{st['jn']}.{st['ev']}.{st['et']}"


def view(book, desk: str, st: dict, have: str = "", edits: Optional[list] = None) -> str:
    """The desk as JSON text, without history the browser already has (`have`: the "h" it was last sent).
    New entries go under "append", changed ones under "edit" as [number, entry]."""
    core = {k: v for k, v in st.items() if k not in PRIVATE}
    core["h"] = token(st)
    if edits:
        core["edit"] = edits
    try:
        jv, jn, ev, et = (int(x) for x in have.split("."))
    except ValueError:
        jv = jn = ev = et = -1
    out, more = [db.dumps(core)[1:-1]], []
    for key, same, held, last in (("journal", jv == st["jv"], jn, st["jn"]), ("equity", ev == st["ev"], et, st["et"])):
        if not (same and 0 <= held <= last):
            out.append(f'"{key}":[{",".join(book.rows(desk, key))}]')
        elif held < last:
            more.append(f'"{key}":[{",".join(book.rows(desk, key, held))}]')
    if more:
        out.append(f'"append":{{{",".join(more)}}}')
    return "{" + ",".join(out) + "}"


def views(book, have: Dict[str, str]) -> str:
    """Several desks at once, as {"portfolios": {...}, "server_time": ...}."""
    desks = ",".join(f'"{d}":{view(book, d, book.state(d), h)}' for d, h in have.items())
    return f'{{"portfolios":{{{desks}}},"server_time":{expiry.now_ms()}}}'


def run(book, desk: str, body: dict, change: Callable[[dict], Optional[dict]], opened: bool = False) -> str:
    """Apply `change` to the desk under its lock and answer with the result. A repeated `key` (the same
    click sent twice) does nothing. opened: the caller has just opened the desk, so it exists and
    whatever had expired is settled."""
    if desk not in portfolio.DESKS:
        raise Refused("Unknown desk.")
    if not opened:
        book.state(desk)
    key, have, extra = _text(body.get("key"), 40), str(body.get("h") or "")[:60], {}

    def apply(st):
        extra.clear()      # this can run twice, see portfolio.update
        if key and key in st.get("keys", ()):
            extra["repeated"] = True
            return []
        extra["was"] = token(st)
        extra.update(change(st) or {})
        if key:
            st["keys"] = (st.get("keys") or [])[-19:] + [key]
        return [{"kind": "command", "text": extra.get("message", "")}]
    st = book.update(desk, apply)
    was, edits = extra.pop("was", None), extra.pop("edits", None)
    if edits and have == was:      # the browser has everything but this edit
        have = token(st)
    else:
        edits = None
    return f'{db.dumps({"desk": desk, "server_time": expiry.now_ms(), **extra})[:-1]},"state":{view(book, desk, st, have, edits)}}}'


# ------------------------------------------------------------------ prices
def _spots(book, px: engine.Prices, pos: List[dict]) -> dict:
    out = {k[0]: ch["spot"] for k, ch in px.raw.items()}
    for u in {p["u"] for p in pos if p["c"] != "F"} - set(out):
        last = book.last_spot(u)
        if last:
            out[u] = last
    return out


def _why_no_price(p: dict, px: engine.Prices) -> str:
    inst, name = resolve(p["u"]), engine._name(p)
    if inst and inst.desk == "IN":
        s = expiry.session("IN", inst.kind, px.now)
        if s["state"] != "open":
            when = dt.datetime.fromtimestamp(s["next_ts"] / 1000, expiry.IST).strftime("%a %d %b, %H:%M IST") if s["next_ts"] else "the next trading day"
            return f"{HOURS}. The market opens {when}."
        ch = px.raw.get((p["u"], p["exp"]))
        if ch and px.now - (ch.get("data_time") or 0) >= engine.MAX_AGE_MS:
            return "NSE and BSE prices are not updating right now, so orders are on hold. The exchange may be on holiday."
    return f"There is no live price for {name} right now. Try again in a moment."


# ------------------------------------------------------------------ orders
def _leg(raw: dict, desk: str, now: int) -> dict:
    if not isinstance(raw, dict):
        raise Refused("That order is not valid.")
    inst, c = resolve(str(raw.get("u", ""))[:32]), raw.get("c")
    if not inst or inst.desk != desk:
        raise Refused("That instrument is not on this desk.")
    if c not in ("C", "P", "F") or raw.get("s") not in (1, -1):
        raise Refused("That order is not valid.")
    lots = _num(raw.get("lots"), "lots", 1, 1_000_000 if c == "F" else MAX_LOTS)
    if lots != int(lots):
        raise Refused("Lots must be a whole number.")
    leg = {"u": inst.sym, "c": c, "s": raw["s"], "lots": int(lots), "K": 0, "exp": "perpetual", "expLabel": "Perpetual",
           "sl": portfolio._level(raw.get("sl"), "stop-loss"), "tp": portfolio._level(raw.get("tp"), "target"),
           "limit": portfolio._level(raw.get("limit"), "limit price")}
    if c == "F":
        if not inst.perp:
            raise Refused(f"{inst.sym} has no perpetual.")
        leg["lev"] = _num(raw.get("lev", 5), "leverage", 1, 50)
        return leg
    leg["K"], leg["exp"] = _num(raw.get("K"), "strike", 0), str(raw.get("exp") or "")
    ts = expiry.code_to_ts(leg["exp"], desk, inst.kind == "stock")
    if ts is None or ts <= now:
        raise Refused("A leg is on an expiry that has closed. Remove it first.")
    leg["expTs"] = ts
    return leg


def _listed(leg: dict, px: engine.Prices) -> dict:
    """The leg with its real quantity, provided the contract exists."""
    inst = resolve(leg["u"])
    if leg["c"] == "F":
        return {**leg, "q": leg["s"] * leg["lots"] * market._lot(inst)}
    ch = px.raw.get((leg["u"], leg["exp"]))
    if not ch:
        raise Refused(f"The {leg['u']} option chain could not be loaded. Try again in a moment.")
    ok = px.row(leg) is not None
    if ok and not ch["live"]:      # the model prices any strike asked for: accept only the instrument's own grid
        step = inst.step or ch.get("grid")
        if not step:
            raise Refused(f"There is no live price for {engine._name(leg)} right now. Try again in a moment.")
        n = leg["K"] / step
        ok = abs(n - round(n)) < 1e-6 and abs(leg["K"] - ch["spot"]) <= 60 * step
    if not ok:
        raise Refused(f"{engine._name(leg)} is not listed for that expiry.")
    return {**leg, "q": leg["s"] * leg["lots"] * ch["lot"], "expLabel": ch["expiry_label"]}


def worst_case(legs: List[dict]) -> float:
    """Largest loss at expiry of these fills, before charges (inf if unlimited). Mixed expiries are
    judged as if they expired together."""
    if any(p["c"] == "F" for p in legs):
        return float("inf")

    def pl(x):
        return sum(p["q"] * ((max(0, x - p["K"]) if p["c"] == "C" else max(0, p["K"] - x)) - p["e"]) for p in legs)
    far = 3 * max(p["K"] for p in legs)
    if pl(far) - pl(far - 1) < -1e-6:
        return float("inf")
    return max(0.0, -min(pl(x) for x in [0, far] + [p["K"] for p in legs]))


def day_start(desk: str, now: int) -> int:
    t = dt.datetime.fromtimestamp(now / 1000, expiry.IST if desk == "IN" else expiry.UTC)
    return int(t.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def day_result(book, desk: str, st: dict, px: engine.Prices) -> float:
    """Closed today plus open positions as they stand, at their last known price if there is no live one."""
    total = book.closed_since(desk, day_start(desk, px.now)) + sum(j["pl"] for j in st["journal"])
    for p in st["pos"]:
        q = px.quote(p)
        mark = q.mark if q else px.any_mark(p)
        if mark:
            total += (mark - p["e"]) * p["q"] - p.get("fee", 0)
    return total


def _rules(book, desk: str, st: dict, px: engine.Prices, new: List[dict]) -> None:
    """The user's own limits. They stop new trades, never exits."""
    lim = _roll(desk, st, px.now)
    money = lambda v: engine._pl(desk, abs(v))[1:]
    if lim.get("trade"):
        worst = worst_case(new)
        if worst > lim["trade"]:
            much = "has unlimited risk" if worst == float("inf") else f"could lose {money(worst)}"
            raise Refused(f"Your rule: risk at most {money(lim['trade'])} on one trade. This order {much}. Make it smaller, add protection, or change the rule under Risk rules in the account menu.")
    if lim.get("day"):
        now = day_result(book, desk, st, px)
        if now <= -lim["day"]:
            raise Refused(f"Your rule: stop for the day after losing {money(lim['day'])}. You are at {engine._pl(desk, now)} today, so new trades wait until tomorrow. You can still exit.")
    if lim.get("count") and st["today"][1] >= lim["count"]:
        raise Refused(f"Your rule: at most {lim['count']} order{'s' if lim['count'] > 1 else ''} a day. You have placed them all, so new trades wait until tomorrow. You can still exit.")
    if lim.get("pause"):
        last = _last_loss(book.trades_since(desk, px.now - lim["pause"] * 60_000))
        if last:
            left = max(1, -(-(last + lim["pause"] * 60_000 - px.now) // 60_000))
            raise Refused(f"Your rule: pause for {lim['pause']} minutes after a losing trade. {left} minute{'s' if left > 1 else ''} to go. You can still exit.")


def _last_loss(trades: List[dict]) -> int:
    """When the last losing trade closed, 0 if none. Legs closed together are one trade."""
    pl: Dict[tuple, float] = {}
    for j in trades:
        k = (j["t1"], j.get("g") or j["id"])
        pl[k] = pl.get(k, 0) + j["pl"]
    return max((t for (t, _), v in pl.items() if v < 0), default=0)


def _roll(desk: str, st: dict, now: int) -> dict:
    """The rules in force now: loosened ones take over, and the count of orders starts again, on a new day."""
    today = day_start(desk, now)
    if st.get("next") and today >= st["next"]["from"]:
        st["limits"] = st.pop("next")["limits"]
    if (st.get("today") or [0])[0] != today:
        st["today"] = [today, 0]
    return st.get("limits") or {}


def _looser(old: dict, new: dict) -> bool:
    return any((new.get(k) or float("inf")) > (old.get(k) or float("inf")) for k in ("trade", "day", "count")) or new.get("pause", 0) < old.get("pause", 0) or bool(old.get("lock") and not new.get("lock"))


def order(book, body: dict) -> str:
    desk = str(body.get("desk"))
    raw, limit = body.get("legs"), body.get("type") == "LMT"
    if desk not in portfolio.DESKS or not isinstance(raw, list) or not 1 <= len(raw) <= MAX_LEGS:
        raise Refused(f"An order needs 1 to {MAX_LEGS} legs.")
    legs = [_leg(x, desk, book.now()) for x in raw]
    if limit and any(x["limit"] is None for x in legs):
        raise Refused("Enter a limit price for each leg.")
    pop = _num(body["pop"], "pop", 0, 1) if body.get("pop") is not None else None
    st = book.state(desk)
    px = book.prices(st["pos"], legs, everything=bool(st["limits"].get("day")))
    legs = [_listed(x, px) for x in legs]

    def place(st):
        now, on = px.now, st.get("costs", True)
        base = {"t": now, **({} if pop is None else {"pop": pop})}

        def new(x, **more):
            st["uid"] += 1
            base.setdefault("g", st["uid"])
            return {"id": st["uid"], **{k: x[k] for k in ("u", "K", "c", "q", "exp", "expLabel", "expTs", "lev") if k in x}, **base, **more}
        if limit:
            if len(st["pendingOrders"]) + len(legs) > portfolio.MAX_ORDERS:
                raise Refused("You have too many resting orders. Cancel some first.")
            _rules(book, desk, st, px, [{**x, "e": x["limit"]} for x in legs])
            st["today"][1] += 1
            for x in legs:
                st["pendingOrders"].append(new(x, targetPx=x["limit"], type="LIMIT", sl=x["sl"], tp=x["tp"]))
            return {"message": f"{len(legs)} limit orders placed." if len(legs) > 1 else "Limit order placed."}
        if len(st["pos"]) + len(legs) > portfolio.MAX_POS:
            raise Refused("You have too many open positions. Close some first.")
        cost = fees = 0.0
        fills = []
        for x in legs:
            q = px.quote(x)
            if q is None:
                why = _why_no_price(x, px)
                raise Refused(why + (" You can place a limit order now; it will wait for the open." if why.startswith(HOURS) else ""))
            e = engine.fill_price(x["q"], q, on, desk)
            fee = costs.order_fee(desk, x["u"], x["c"], x["q"], e, q.spot) if on else 0.0
            _check_levels(x, q.mark)
            basis = ("ask" if q.ask else "mark") if x["q"] > 0 else ("bid" if q.bid else "mark")
            fills.append(new(x, e=e, fill=basis, fee=fee, sl=x["sl"], tp=x["tp"],
                             **({"s0": q.spot} if q.spot and x["c"] != "F" else {}), **({"f0": q.seen} if q.seen else {}), **({"iv0": q.iv} if q.iv else {})))
            cost += 0 if x["c"] == "F" else x["q"] * e
            fees += fee
        _rules(book, desk, st, px, fills)
        perps = {u: t["mark"] for u, t in px.perps.items()}
        after = st["pos"] + fills
        spots = _spots(book, px, after)
        held, need = engine.margin(st["pos"], spots, perps, now), engine.margin(after, spots, perps, now)
        if st["cash"] - cost - fees - need < 0:
            money = lambda v: engine._px(desk, v)
            raise Refused(f"Not enough virtual funds: this order needs about {money(cost + fees + need - held)} (premium, charges and margin) and {money(st['cash'] - held)} is available.")
        st["cash"] -= cost + fees
        st["pos"] = after
        st["today"][1] += 1
        for p in fills:
            ledger.note(st, "open", id=p["id"], g=p.get("g"), u=p["u"], K=p["K"], c=p["c"], exp=p.get("exp"), q=p["q"], px=p["e"], fee=p["fee"], order="market", **ledger.receipt(px, p))
        snapshot(st, px)
        done = f"{len(fills)}-leg order filled" if len(fills) > 1 else f"{'Bought' if fills[0]['q'] > 0 else 'Sold'} {engine._name(fills[0])} at {engine._px(desk, fills[0]['e'])}"
        return {"message": f"{done}, charges {engine._px(desk, fees)}." if on else done + "."}
    return run(book, desk, body, place, opened=True)


def cancel(book, body: dict) -> str:
    ids = {_int(i, "id") for i in body.get("ids") or []}

    def go(st):
        n = len(st["pendingOrders"])
        st["pendingOrders"] = [o for o in st["pendingOrders"] if o["id"] not in ids]
        n -= len(st["pendingOrders"])
        return {"count": n, "message": f"{n} order{'s' if n != 1 else ''} cancelled." if n else "Those orders are no longer open."}
    return run(book, str(body.get("desk")), body, go)


# ------------------------------------------------------------------ positions
def exit_positions(book, body: dict) -> str:
    """Close positions at the bid or ask. `lots` closes part of a single position."""
    desk, ids = str(body.get("desk")), {_int(i, "id") for i in body.get("ids") or []}
    st = book.state(desk) if desk in portfolio.DESKS else None
    if not st or not ids:
        raise Refused("Choose a position to exit.")
    wanted = [p for p in st["pos"] if p["id"] in ids]
    px = book.prices(st["pos"], wanted)
    lots = None if body.get("lots") is None else _num(body["lots"], "lots", 1, 1e6)
    if lots is not None and (len(ids) != 1 or lots != int(lots)):
        raise Refused("Enter a whole number of lots for one position.")

    def go(st):
        closed, why = [], ""
        for p in [p for p in st["pos"] if p["id"] in ids]:
            if p["c"] != "F" and p.get("expTs", 0) <= px.now:
                why = "This contract has expired and is being settled at intrinsic value."
                continue
            q = px.quote(p)
            if q is None:
                why = _why_no_price(p, px)
                continue
            part = None
            if lots is not None:
                lot = (px.raw.get((p["u"], p["exp"])) or {}).get("lot") or market._lot(resolve(p["u"]))
                part = lots * lot
                if part >= abs(p["q"]) - 1e-9:
                    part = None
            many = len(ids) > 1
            closed.append(engine.close(desk, st, p, q, "exit_all" if many else "manual", "Exit all" if many else "Manual exit" if part is None else "Partial exit", px.now, part, ledger.receipt(px, p)))
        if not closed:
            raise Refused(why or "That position is no longer open.")
        snapshot(st, px)
        pl = sum(j["pl"] for j in closed)
        name = f"{engine._name(closed[0])} at {engine._px(desk, closed[0]['x'])}" if len(closed) == 1 else f"{len(closed)} positions"
        left = len(ids) - len(closed)
        return {"closed": [[j["id"], j["t1"]] for j in closed], "pl": pl,
                "message": f"Closed {name}: {engine._pl(desk, pl)} after charges." + (f" {left} could not be closed: {why}" if left and why else "")}
    return run(book, desk, body, go)


def _check_levels(p: dict, mark: Optional[float]) -> None:
    """A stop or target on the wrong side of the price would trigger at once."""
    if not mark:
        return
    long, side = p["q"] > 0, None
    if p.get("sl") and (p["sl"] >= mark if long else p["sl"] <= mark):
        side = ("stop-loss", "below" if long else "above")
    elif p.get("tp") and (p["tp"] <= mark if long else p["tp"] >= mark):
        side = ("target", "above" if long else "below")
    if side:
        raise Refused(f"The {side[0]} for {engine._name(p)} must be {side[1]} its current price of {engine._px('IN' if resolve(p['u']).desk == 'IN' else 'GL', mark)}.")


def levels(book, body: dict) -> str:
    """Set stop-loss, target or trailing distance on a position. Only the fields sent are changed."""
    desk, pid = str(body.get("desk")), _int(body.get("id"), "id")
    new = {k: portfolio._level(body[k], n) for k, n in (("sl", "stop-loss"), ("tp", "target"), ("trail", "trailing distance")) if k in body}
    st = book.state(desk) if desk in portfolio.DESKS else {"pos": []}
    px = book.prices([], [p for p in st["pos"] if p["id"] == pid]) if any(new.values()) else None

    def go(st):
        p = next((p for p in st["pos"] if p["id"] == pid), None)
        if not p or not new:
            raise Refused("That position is no longer open.")
        mark = px.any_mark(p) if px else None
        if any(new.values()) and mark is None:
            raise Refused(f"There is no price for {engine._name(p)} right now. Try again in a moment.")
        t = {**p, **new}
        if new.get("trail"):
            if t["trail"] >= mark and p["q"] > 0:
                raise Refused("The trailing distance must be smaller than the current price.")
            t["sl"] = engine.trailed(t, mark) or t.get("sl")
        _check_levels({**t, "sl": t["sl"] if "sl" in new or new.get("trail") else None, "tp": t["tp"] if "tp" in new else None}, mark)
        if t.get("trail") is None:
            t.pop("trail", None)
        if "sl" in new and not new["sl"]:
            t.pop("trail", None)
        p.clear()
        p.update(t)
        return {"message": "Saved."}
    return run(book, desk, body, go)


# ------------------------------------------------------------------ alerts, journal, settings
def alert(book, body: dict) -> str:
    desk = str(body.get("desk"))

    def go(st):
        if body.get("delete") is not None:
            st["alerts"] = [a for a in st["alerts"] if a["id"] != _int(body["delete"], "id")]
            return {"message": "Alert deleted."}
        if len(st["alerts"]) >= portfolio.MAX_ALERTS:
            raise Refused(f"You can have up to {portfolio.MAX_ALERTS} alerts on a desk. Delete one first.")
        st["uid"] += 1
        st["alerts"].append(portfolio._alert({**(body.get("alert") or {}), "id": st["uid"], "t": book.now()}, desk))
        return {"message": "Alert set."}
    return run(book, desk, body, go)


def journal(book, body: dict) -> str:
    """Edit the note or tag of one trade, or clear the journal."""
    desk = str(body.get("desk"))

    def go(st):
        if body.get("clear") is True:
            _unlocked(desk, st, book.now(), "The journal can be cleared")
            portfolio.forget(st, "journal")
            return {"message": "Journal cleared."}
        found = book.trade(desk, _int(body.get("id"), "id"), _int(body.get("t1"), "time"))
        if not found:
            raise Refused("That trade is no longer in the journal.")
        n, j = found
        note = _text(body.get("note"), 200)
        j.pop("note", None)
        if note:
            j["note"] = note
        st.setdefault("todo", {})["notes"] = [(n, j)]
        st["jv"] += 1
        return {"edits": [[n, j]]}
    return run(book, desk, body, go)


def _unlocked(desk: str, st: dict, now: int, what: str) -> None:
    """Clearing the record would be a way round a locked rule."""
    if _roll(desk, st, now).get("lock"):
        raise Refused(f"Your rules are locked. {what} the day after you switch the lock off, under Risk rules in the account menu.")


def settings(book, body: dict) -> str:
    """reset | start (starting capital) | costs (include charges) | limits {trade, day}"""
    desk = str(body.get("desk"))

    def go(st):
        if body.get("reset") is True:
            _unlocked(desk, st, book.now(), "The desk can be reset")
            st.update(cash=st["start"], real=0.0, pos=[], pendingOrders=[], alerts=[])
            portfolio.forget(st, "equity")
            ledger.note(st, "reset")
            return {"message": "Desk reset."}
        if "start" in body:
            v = _num(body["start"], "starting capital", 1, 1e12)
            if st["cash"] + v - st["start"] < 0:
                raise Refused("That would make the desk's cash negative.")
            st["cash"] += v - st["start"]
            st["start"] = v
            ledger.note(st, "capital", to=v)
        if "costs" in body:
            st["costs"] = body["costs"] is not False
        if isinstance(body.get("limits"), dict):
            old, new = _roll(desk, st, book.now()), portfolio._limits(body["limits"])
            if old.get("lock") and _looser(old, new):
                st["next"] = {"from": day_start(desk, book.now() + 86_400_000), "limits": new}
                return {"message": "Your rules are locked, so the looser ones apply from tomorrow. Until then the present ones stay."}
            st["limits"] = new
            st.pop("next", None)
        return {"message": "Saved."}
    return run(book, desk, body, go)


def import_old(book, body: dict) -> str:
    """Trades kept in the browser by the first version. Only into a desk that has not been used."""
    desk = str(body.get("desk"))
    data = portfolio.validate(desk, body.get("data") if isinstance(body.get("data"), dict) else {})

    def go(st):
        if st["pos"] or st["jn"] or st["pendingOrders"]:
            raise Refused("This desk already has trades, so the old ones cannot be imported into it.")
        for k in ("cash", "start", "real", "pos", "pendingOrders", "journal"):
            st[k] = data[k]
        ids = [x["id"] for k in ("pos", "pendingOrders", "journal") for x in st[k]]
        st["uid"] = max([data["uid"], st["uid"], *ids])
        st["jv"] += 1
        st["imported"] = True
        ledger.note(st, "import", **ledger._books(st))
        return {"message": "Imported."}
    return run(book, desk, body, go)


# ------------------------------------------------------------------ equity history
def equity_point(st: dict, px: engine.Prices) -> Optional[dict]:
    """What the desk is worth, or None unless every position has a live price."""
    eq, upl = st["cash"], 0.0
    for p in st["pos"]:
        q = px.quote(p)
        if q is None:
            return None
        eq += (q.mark - p["e"]) * p["q"] if p["c"] == "F" else p["q"] * q.mark
        upl += (q.mark - p["e"]) * p["q"] - p.get("fee", 0)
    return {"t": px.now, "eq": round(eq, 2), "real": round(st["real"], 2), "upl": round(upl, 2)}


def snapshot(st: dict, px: engine.Prices, every: int = 30_000) -> None:
    """Add a point to the desk's equity history, unless the last one is very recent."""
    if px.now - st["et"] < every:
        return
    point = equity_point(st, px)
    if point:
        if st["en"] >= portfolio.MAX_EQUITY:
            portfolio.thin_equity(st)
        st["equity"].append(point)


def record_all() -> int:
    """Every few minutes: the equity of each desk with open positions, whether or not anybody is looking."""
    rows = [(u, d, json.loads(text)) for u, d, text in db.desks_with_positions()]
    if not rows:
        return 0
    px, points = engine.fetch([(d, {"pos": _slim(st["pos"]), "pendingOrders": [], "alerts": []}) for _, d, st in rows], expiry.now_ms()), []
    for u, d, st in rows:
        point = equity_point(st, px) if px.now - st["et"] >= 240_000 else None
        if not point:
            continue
        if st["en"] >= portfolio.MAX_EQUITY:      # rare: the older half is thinned out on the way
            portfolio.update(u, d, lambda st: snapshot(st, px) or [{"kind": "equity"}])
        else:
            points.append((u, d, st["rev"], point["t"], point["eq"], point["real"], point["upl"]))
    if points:
        db.add_equity(points)
    return 0
