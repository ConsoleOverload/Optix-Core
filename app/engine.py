"""Order engine: stop-losses, targets, limit orders and alerts, checked on the server every few
seconds, so they work with the app closed.

A pass reads only a small "watch" extract of each desk, fetches the prices it needs once for all
desks (network, no locks held), and opens a full desk only when something has actually triggered.
The trigger is then checked again under the desk's lock before anything changes.

Nothing fires on doubtful prices: not on stale data, not on model prices standing in for an exchange
that is down, and for NSE/BSE not outside market hours or on a day the exchange is not updating.
Gold, and SENSEX without a broker on the server, have no option feed at all: their model prices are the
prices they trade at here, so those do trigger.
"""
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, NamedTuple, Optional, Tuple

from . import brokers, costs, db, expiry, ledger, market, portfolio
from .instruments import ALL, Instrument, resolve

log = logging.getLogger("paperdesk.engine")

_INDIAN = {i.sym for i in ALL if i.desk == "IN"}
MAX_AGE_MS = 15 * 60_000      # an NSE/BSE price older than this during market hours: exchange holiday or halt
# separate threads per market, so an exchange that hangs does not hold up the other desk
_pools = {d: ThreadPoolExecutor(max_workers=8, thread_name_prefix=f"engine-{d}") for d in portfolio.DESKS}


class Quote(NamedTuple):
    mark: float
    bid: Optional[float]
    ask: Optional[float]
    iv: Optional[float]
    spot: Optional[float]
    seen: Optional[float] = None      # where the options see the underlying, if not at `spot`: what `iv` goes by


class Prices:
    """Prices for one pass. A missing or doubtful price is None, and nothing triggers on it."""

    def __init__(self, now: int):
        self.now = now
        self.chains: Dict[tuple, dict] = {}
        self.perps: Dict[str, dict] = {}
        self.raw: Dict[tuple, dict] = {}      # every chain fetched, also those nothing may trade on now
        self._rows: Dict[tuple, Dict[float, dict]] = {}

    def usable(self, inst: Instrument, ch: Optional[dict]) -> bool:
        has_feed = inst.nse or inst.kind == "crypto" or (inst.desk == "IN" and bool(brokers.enabled()))
        if not ch or ch["stale"] or (has_feed and not ch["live"]):
            return False
        if inst.desk == "IN":
            return (expiry.session("IN", inst.kind, self.now)["state"] == "open"
                    and self.now - (ch.get("data_time") or 0) < MAX_AGE_MS)
        return True

    def row(self, p: dict) -> Optional[dict]:
        """The chain row of an option's strike, whether or not it may be traded on now."""
        key = (p["u"], p["exp"])
        rows = self._rows.get(key)
        if rows is None:
            ch = self.raw.get(key)
            if not ch:
                return None
            rows = self._rows[key] = {r["k"]: r for r in ch["rows"]}
        return rows.get(p["K"])

    def quote(self, p: dict) -> Optional[Quote]:
        if p["c"] == "F":
            t = self.perps.get(p["u"])
            return Quote(t["mark"], None, None, None, t["mark"]) if t and not t["stale"] else None
        ch = self.chains.get((p["u"], p["exp"]))
        r = self.row(p) if ch else None
        q = r[p["c"]] if r else None
        return Quote(q["mark"], q["bid"], q["ask"], q["iv"], ch["spot"], ch.get("seen")) if q and q["mark"] else None

    def any_mark(self, p: dict) -> Optional[float]:
        """Latest known price, even while the market is closed. For checking levels, not for trading."""
        if p["c"] == "F":
            return (self.perps.get(p["u"]) or {}).get("mark")
        r = self.row(p)
        return r[p["c"]]["mark"] if r else None

    def level(self, a: dict, desk: str, st: dict) -> Optional[float]:
        """Current value of what an alert watches."""
        if a["kind"] == "upl":
            total = 0.0
            for p in st["pos"]:
                q = self.quote(p)
                if q is None:
                    return None
                total += (q.mark - p["e"]) * p["q"] - p.get("fee", 0)
            return total if st["pos"] else None
        ch = self.chains.get((a["u"], None))
        return None if not ch else ch["spot"] if a["kind"] == "spot" else ch["atm_iv"]

    def spots(self) -> Dict[str, float]:
        return {k[0]: ch["spot"] for k, ch in self.chains.items()}


def watch(st: dict) -> Optional[dict]:
    """The part of a desk the engine has to look at, or None when nothing is armed."""
    alerts = st.get("alerts") or []
    whole = any(a["kind"] == "upl" for a in alerts)
    pos = [p for p in st.get("pos") or [] if whole or p.get("sl") or p.get("tp")]
    orders = st.get("pendingOrders") or []
    if not (pos or orders or alerts):
        return None
    keep = ("u", "K", "c", "q", "e", "exp", "expTs", "sl", "tp", "trail", "fee", "targetPx")
    slim = lambda xs: [{k: x[k] for k in keep if x.get(k) is not None} for x in xs]
    # a limit order needs a margin check when it fills, and that needs the mark of every perpetual held
    perps = sorted({p["u"] for p in st.get("pos") or [] if p["c"] == "F"}) if orders else []
    return {"pos": slim(pos), "pendingOrders": slim(orders), "alerts": alerts, "perps": perps}


def fetch(desks: List[Tuple[str, dict]], now: int, must=frozenset()) -> Prices:
    """Get every price the watched desks need, each contract once, in parallel. `must`: chains to load
    even while NSE and BSE are closed."""
    px, want, perps = Prices(now), {}, set()
    for _desk, w in desks:
        perps.update(w.get("perps") or ())
        for p in w["pos"] + w["pendingOrders"]:
            if p["c"] == "F":
                perps.add(p["u"])
            elif (p.get("expTs") or 0) > now:
                want.setdefault((p["u"], p["exp"]), set()).add(p["K"])
        for a in w["alerts"]:
            if a["kind"] != "upl":
                want.setdefault((a["u"], None), set())
    open_now = expiry.session("IN", "index", now)["state"] == "open"

    def chain(item):
        (sym, code), strikes = item
        inst = resolve(sym)
        if not inst or (inst.desk == "IN" and not open_now and (sym, code) not in must):
            return
        try:
            ch = market.get_chain(inst, code, 5, extra=strikes)
            if code is not None and ch["expiry"] != code:
                return
            px.raw[sym, code] = ch
            if px.usable(inst, ch):
                px.chains[sym, code] = ch
        except Exception as e:  # noqa: BLE001 - one missing price must not stop the others
            log.info("no price for %s %s: %s", sym, code, e)

    def perp(sym):
        inst = resolve(sym)
        t = market.perp_info(inst) if inst else None
        if t:
            px.perps[sym] = t
    jobs = [(chain, i, i[0][0]) for i in want.items()] + [(perp, s, s) for s in perps]
    if len(jobs) == 1:      # the usual case for an order: no need for another thread
        jobs[0][0](jobs[0][1])
        return px
    for j in [_pools["GL" if (inst := resolve(sym)) and inst.desk == "GL" else "IN"].submit(fn, arg) for fn, arg, sym in jobs]:
        j.result()
    return px


# ------------------------------------------------------------------ triggers
def exit_reason(p: dict, mark: float) -> Optional[str]:
    long = p["q"] > 0
    if p.get("sl") and (mark <= p["sl"] if long else mark >= p["sl"]):
        return "stop"
    if p.get("tp") and (mark >= p["tp"] if long else mark <= p["tp"]):
        return "target"
    return None


def trailed(p: dict, mark: float) -> Optional[float]:
    """Where a trailing stop belongs at this price, or None if the present stop is already tighter."""
    long, step = p["q"] > 0, max(0.05 if (inst := resolve(p["u"])) and inst.desk == "IN" else 0.0001, p["trail"] * 0.02)
    new = mark - p["trail"] if long else mark + p["trail"]
    if p.get("sl") is not None and (new < p["sl"] + step if long else new > p["sl"] - step):
        return None
    return round(new, 6) if new > 0 else None


def fill_price(side: float, q: Quote, slippage: bool, desk: str = "GL") -> float:
    """Buys at the ask, sells at the bid. With no quote: the mark, less an assumed slippage."""
    best = q.ask if side > 0 else q.bid
    if best:
        return best
    if not slippage or q.iv is None:     # perpetuals trade at the mark
        return q.mark
    s = costs.RATES["slippage_unquoted"]
    return market.to_tick("INR" if desk == "IN" else "USD", q.mark * (1 + s if side > 0 else 1 - s))


def limit_fill(o: dict, q: Quote) -> Optional[float]:
    """Price at which a resting order fills now, or None."""
    x = (q.ask if o["q"] > 0 else q.bid) or q.mark
    return x if (x <= o["targetPx"] if o["q"] > 0 else x >= o["targetPx"]) else None


def alert_hit(a: dict, v: Optional[float]) -> bool:
    return v is not None and (v >= a["level"] if a["op"] == "ge" else v <= a["level"])


def triggered(desk: str, w: dict, px: Prices) -> bool:
    for p in w["pos"]:
        if (p.get("sl") or p.get("tp")) and (q := px.quote(p)) and (exit_reason(p, q.mark) or (p.get("trail") and trailed(p, q.mark))):
            return True
    for o in w["pendingOrders"]:
        if (q := px.quote(o)) and limit_fill(o, q) is not None:
            return True
    return any(alert_hit(a, px.level(a, desk, w)) for a in w["alerts"])


# ------------------------------------------------------------------ acting on a desk
def _expires_today(p: dict, now: int) -> bool:
    ist = 19_800_000
    return bool(now and p.get("expTs")) and (p["expTs"] + ist) // 86_400_000 == (now + ist) // 86_400_000 and p["u"] in _INDIAN


def margin(pos: List[dict], spots: Dict[str, float], perps: Optional[Dict[str, float]] = None, now: int = 0) -> float:
    """Same estimate as the browser's (static/js/pricing.js). Perpetuals: current value / leverage
    (entry value while the mark is unknown). On their expiry day NSE and BSE give options no relief for a
    position in a later expiry (SEBI, since February 2025), so those are margined on their own."""
    m = sum(abs(p["q"]) * ((perps or {}).get(p["u"]) or p["e"]) / (p.get("lev") or 5) for p in pos if p["c"] == "F")
    groups: Dict[tuple, List[dict]] = {}
    for p in pos:
        if p["c"] != "F":
            groups.setdefault((p["u"], _expires_today(p, now)), []).append(p)
    for (u, _), ps in groups.items():
        if not any(p["q"] < 0 for p in ps):
            continue
        S = spots.get(u) or max(p["K"] for p in ps)
        span = 0.15 * sum(-p["q"] * max(p["K"], S) for p in ps if p["q"] < 0)

        def pay(x):
            return sum(p["q"] * (max(0, x - p["K"]) if p["c"] == "C" else max(0, p["K"] - x)) for p in ps)
        far = S * 3
        if pay(far) - pay(far - 1) < -1e-6:
            m += span
        else:
            m += min(span, max(0.0, -min(pay(x) for x in [0, far] + [p["K"] for p in ps])))
    return m


def _name(p: dict) -> str:
    return f"{p['u']} PERP" if p["c"] == "F" else f"{p['u']} {p['K']:g} {'CE' if p['c'] == 'C' else 'PE'}"


def _px(desk: str, v: float) -> str:
    return f"{'₹' if desk == 'IN' else '$'}{v:,.{4 if desk == 'GL' and 0 < abs(v) < 1 else 2}f}"


def _pl(desk: str, v: float) -> str:
    """Signed amount of money: whole rupees (with paise below 100), or dollars and cents."""
    return f"{'-' if v < 0 else '+'}{'₹' if desk == 'IN' else '$'}{abs(v):,.{0 if desk == 'IN' and abs(v) >= 100 else 2}f}"


def close(desk: str, st: dict, p: dict, q: Quote, kind: str, why: str, now: int, part: Optional[float] = None, seen: Optional[dict] = None) -> dict:
    """Close a position at the bid or ask and write the journal entry. part: quantity, to close only some.
    seen: what the market showed, for the ledger."""
    if part:
        share = part / abs(p["q"])
        gone = {**p, "q": part if p["q"] > 0 else -part, "fee": p.get("fee", 0) * share}
        p["q"] = round(p["q"] - gone["q"], 8)
        p["fee"] = p.get("fee", 0) - gone["fee"]
        p = gone
    on = st.get("costs", True)
    x = fill_price(-p["q"], q, on, desk)
    fee = costs.order_fee(desk, p["u"], p["c"], -p["q"], x, q.spot) if on else 0.0
    total = p.get("fee", 0) + fee
    pl = (x - p["e"]) * p["q"] - total
    st["cash"] += ((x - p["e"]) * p["q"] if p["c"] == "F" else p["q"] * x) - fee
    st["real"] += pl
    st["pos"] = [y for y in st["pos"] if y is not p]
    j = {"id": p["id"], "u": p["u"], "K": p["K"], "c": p["c"], "q": p["q"], "e": p["e"], "x": x, "pl": pl, "fee": total,
         "t0": p.get("t", 0), "t1": now, "n": why, "kind": kind, "exp": p.get("exp", ""), "expLabel": p.get("expLabel", "")}
    for k in ("lev", "s0", "f0", "iv0", "g", "pop"):
        if p.get(k) is not None:
            j[k] = p[k]
    if q.spot:
        j["s1"] = q.spot
    if q.seen:
        j["f1"] = q.seen
    if q.iv:
        j["iv1"] = q.iv
    st["journal"].append(j)
    ledger.note(st, "close", id=p["id"], g=p.get("g"), u=p["u"], K=p["K"], c=p["c"], exp=p.get("exp"), q=p["q"], e=p["e"], px=x, fee=fee, pl=pl, r=pl / st["start"] * 100, why=kind, **(seen or {}))
    return j


def act(desk: str, st: dict, px: Prices) -> List[dict]:
    """Carry out everything that has triggered. Returns the events; mutates st."""
    now, events = px.now, []

    def note(kind, text, **more):
        portfolio.notice(st, kind, text, now, **more)
        events.append({"kind": kind, "text": text, **more})
    # alerts first: they describe the desk as it stood when the level was reached
    keep = []
    for a in st.get("alerts") or []:
        v = px.level(a, desk, st)
        if not alert_hit(a, v):
            keep.append(a)
            continue
        way = "rose to" if a["op"] == "ge" else "fell to"
        if a["kind"] == "spot":
            note("alert", f"Alert: {a['u']} {way} {v:,.2f} (your level: {a['level']:,.2f}).")
        elif a["kind"] == "iv":
            note("alert", f"Alert: {a['u']} implied volatility {way} {v:.1f}% (your level: {a['level']:g}%).")
        else:
            note("alert", f"Alert: open P&L {way} {_pl(desk, v)} (your level: {_pl(desk, a['level'])}).")
    st["alerts"] = keep

    for p in list(st["pos"]):
        if not (p.get("sl") or p.get("tp")) or (p["c"] != "F" and p.get("expTs", 0) <= now):
            continue
        q = px.quote(p)
        kind = exit_reason(p, q.mark) if q else None
        if not kind:
            if q and p.get("trail") and (sl := trailed(p, q.mark)):
                p["sl"] = sl
                events.append({"kind": "trail"})
            continue
        label = "Stop-loss" if kind == "stop" else "Target"
        j = close(desk, st, p, q, kind, f"{label} hit at {_px(desk, q.mark)}", now, seen=ledger.receipt(px, p))
        note(kind, f"{label} hit: {_name(p)} closed at {_px(desk, j['x'])}, {_pl(desk, j['pl'])} after charges.",
             pl=j["pl"], ref=p["id"])

    for o in list(st["pendingOrders"]):
        if o["c"] != "F" and o.get("expTs", 0) <= now:
            continue
        q = px.quote(o)
        x = limit_fill(o, q) if q else None
        if x is None:
            continue
        st["pendingOrders"].remove(o)
        fee = costs.order_fee(desk, o["u"], o["c"], o["q"], x, q.spot, maker=True) if st.get("costs", True) else 0.0
        np = {k: o[k] for k in ("id", "u", "K", "c", "q", "exp", "expLabel", "expTs", "lev", "g", "pop") if o.get(k) is not None}
        np.update(e=x, fill="limit", t=now, sl=o.get("sl"), tp=o.get("tp"), fee=fee)
        if q.spot:
            np["s0"] = q.spot
        if q.seen:
            np["f0"] = q.seen
        if q.iv:
            np["iv0"] = q.iv
        cost = 0.0 if o["c"] == "F" else o["q"] * x
        if st["cash"] - cost - fee - margin(st["pos"] + [np], px.spots(), {u: t["mark"] for u, t in px.perps.items()}, now) < 0:
            note("rejected", f"Limit order for {_name(o)} cancelled: not enough virtual funds when it triggered.")
            continue
        st["cash"] -= cost + fee
        st["pos"].append(np)
        ledger.note(st, "open", id=np["id"], g=np.get("g"), u=np["u"], K=np["K"], c=np["c"], exp=np.get("exp"), q=np["q"], px=x, fee=fee, order="limit", **ledger.receipt(px, np))
        note("filled", f"Limit order filled: {_name(o)} at {_px(desk, x)}.", ref=o["id"])
    return events


_watching: Dict[Tuple[int, str], Tuple[int, dict]] = {}      # desk -> (revision, what to watch), so unchanged desks are not parsed again


def _watched() -> List[Tuple[int, str, dict]]:
    global _watching
    now = {}
    for user_id, desk, rev, text in db.watched():
        old = _watching.get((user_id, desk))
        now[user_id, desk] = old if old and old[0] == rev else (rev, json.loads(text))
    _watching = now
    return [(u, d, w) for (u, d), (_, w) in now.items()]


def run_once(now: Optional[int] = None) -> int:
    """One pass over every armed desk. Returns the number of events."""
    now, rows = now or expiry.now_ms(), _watched()
    if not rows:
        return 0
    px, n = fetch([(d, w) for _, d, w in rows], now), 0
    for user_id, desk, w in rows:
        try:
            if triggered(desk, w, px):
                events = portfolio.update(user_id, desk, lambda st, d=desk: act(d, st, px))[1]
                n += sum(e["kind"] != "trail" for e in events)
        except Exception as e:  # noqa: BLE001 - one bad desk must not stop the loop
            log.warning("order check failed for user %s desk %s: %s", user_id, desk, e)
    return n
