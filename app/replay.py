"""Time Machine: practise on a past session, minute by minute, and go back to try another decision.

A practice session has a desk, a clock and prices of its own, and never touches the real desks. The clock is
kept here: the browser asks to move it forward and is given the desk, the chain and the price path as they
stood at that minute, never anything later. Each minute goes through the order engine, so stops, targets,
limit orders and alerts trigger when they would have, however fast the clock runs.

Where the prices come from, best first:
  recorded  the tape (tape.py): what the exchange really showed, bid and ask included
  market    NSE and BSE, four months back (history.py): the real price of the underlying minute by minute, with what
            each option really traded at, or prices between its real opening and closing price of that day
  model     the real price of the underlying, minute by minute, with Black-Scholes option prices at the
            volatility index of that minute. Bid, ask, volume and open interest stay empty: they are unknown

Going back starts a new attempt at that moment and keeps the old one, so that decisions can be compared.
A session is one JSON document per user (table `replays`), changed by one request at a time.
"""
import copy
import datetime as dt
import json
import logging
import threading
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from . import bs, config, costs, db, desk, engine, expiry, history, market, portfolio, surface, tape
from .instruments import Instrument, resolve
from .net import CACHE, UpstreamError, safe_error
from .providers import closes, crypto, yahoo
from .security import RateLimiter

log = logging.getLogger("paperdesk.replay")
MINUTE, DAY = 60_000, 86_400_000
MAX_TRIES, MAX_SAVES, KEEP_SESSIONS = 8, 80, 12
OLD_QUOTE = 5 * MINUTE      # a recorded quote older than this (the server was off) is shown but not traded on
STARTS = RateLimiter(40, 600)      # per user: each new day costs requests to Upstox, NSE, Yahoo or Bybit
_locks = [threading.Lock() for _ in range(32)]


# ------------------------------------------------------------------ one past session
def bounds(inst: Instrument, day: dt.date) -> Tuple[int, int]:
    """Start and end of a session, ms: the hours of NSE and BSE options that day, or a UTC day."""
    if inst.desk == "IN":
        return expiry.nse_open(day), expiry.nse_close(day)
    start = expiry.ts_ms(day, dt.time(0), expiry.UTC)
    return start, start + DAY


def available(inst: Instrument) -> List[dict]:
    """Sessions that can be replayed, newest first: [{day, src, how, expiry}]. src: which kind of prices, as above.
    how: what the options nearest to expiry are priced from: recorded quotes, real trades, the exchange's daily file or
    a model."""
    now, out = expiry.now_ms(), {}
    if inst.desk == "IN":
        try:
            days = history.sessions(inst)
        except Exception:  # noqa: BLE001 - then only what was recorded
            days = []
        kind = "market" if config.DAILY_CLOSES else "model"
    else:
        today, kind = dt.datetime.now(expiry.UTC).date(), "model"
        days = [today - dt.timedelta(days=i) for i in range(1, config.REPLAY_DAYS + 1)]
    days = [d for d in days if bounds(inst, d)[1] + 20 * MINUTE < now]
    known = history.how(inst, days) if kind == "market" else {}
    for d in days:
        out[d] = (kind, known.get(d, "model"))
    for code in tape.days(inst.sym):
        d = dt.date.fromisoformat(code)
        if bounds(inst, d)[1] + MINUTE < now:
            out[d] = ("recorded", "recorded")
    return [{"day": d.isoformat(), "src": out[d][0], "how": out[d][1], "expiry": d in expiry.calendar_dates(inst.calendar, d)} for d in sorted(out, reverse=True)]


def _last_before(points: List[Tuple[int, float]], t: int) -> Optional[float]:
    i = bisect_right(points, (t, float("inf"))) - 1
    return points[i][1] if i >= 0 else None


class Day:
    """What was known about one instrument during one past session. It is always asked for a time, and
    answers with what had happened by then."""

    def __init__(self, inst: Instrument, day: dt.date, src: str):
        self.inst, self.day, self.src = inst, day, src
        self.start, self.end = bounds(inst, day)
        self.path: List[Tuple[int, float]] = []      # (time, price of the underlying)
        self.vol: List[Tuple[int, float]] = []       # (time, at-the-money volatility)
        self.prior: List[Tuple[int, float]] = []     # what the day's change is measured from
        self.lot = market._lot(inst)
        self.options: Optional[history.Options] = None
        self.oi: Dict[dt.date, Optional[dict]] = {}
        if src == "market":
            try:
                self._real()
            except Exception as e:  # noqa: BLE001 - an exchange that is away must not stop the practice
                log.info("no real option prices of %s for %s: %s", day, inst.sym, safe_error(e))
                self.src = "model"
        if self.src != "market":
            (self._recorded if src == "recorded" else self._modelled)()
        if len(self.path) < 10:
            raise market.NoData(f"There are no prices for {inst.sym} on that day.")
        self.first = self.path[0][0]
        self.step = inst.step or bs.nice_step(self.path[0][1], 0.02 if inst.kind == "crypto" else 0.0075)

    def _dates(self, dates: Iterable[dt.date]) -> List[dict]:
        return expiry.build_expiries(dates, self.inst.desk, now=self.start, limit=10, std_weekday=market._std_weekday(self.inst), stock=self.inst.kind == "stock")

    def _real(self) -> None:
        inst = self.inst
        self.path, who = history.underlying(inst, self.day)
        self.options = history.Options(inst, self.day, self.path)
        self.lot, self.exps, self.notes = self.options.lot, self._dates(self.options.dates()), []
        close = history.close_before(inst, self.day)
        self.prior = [(0, close)] if close else []
        self.about = f"Real prices of {inst.sym} minute by minute ({who}), and of its options ({self._options_from(self.options.dates()[0])})"

    def _options_from(self, exp: dt.date) -> str:
        """Where the option prices of an expiry come from, in a few words."""
        file = f"{'NSE' if self.inst.nse else 'BSE'}'s file of the day"
        return f"trades, {self.options.who(exp)}" if self.options.how(exp) == "trades" else f"opening and closing prices, {file}"

    def _recorded(self) -> None:
        self.path, codes, who = tape.path(self.inst.sym, self.day.isoformat())
        self.exps = self._dates(map(expiry.code_date, codes))
        self.about = f"Quotes this server recorded on the day ({who})"
        self.notes: List[str] = []
        try:
            self.prior = [(0, yahoo.closes_before(self.inst.yahoo, self.start)[-1])]
        except Exception:  # noqa: BLE001 - then the day's change is not shown
            pass

    def _modelled(self) -> None:
        inst = self.inst
        self.exps = self._dates(expiry.calendar_dates(inst.calendar, self.day))
        self.notes = [f"Option prices here are estimates: Black-Scholes on the real price of {inst.sym}, minute by minute. Real quotes for past days exist only where this server recorded them."]
        with ThreadPoolExecutor(3) as ex:
            if inst.desk == "IN":
                path = ex.submit(history.underlying, inst, self.day)
                before = ex.submit(yahoo.closes_before, inst.yahoo, self.start)
                index = ex.submit(self._vix) if inst.kind == "index" else None
                self.path, closes = path.result()[0], [] if before.exception() else before.result()
                self.prior = [(0, closes[-1])] if closes else []
                if index:
                    self.vol, self.vol_src = index.result(), "India VIX"
            else:
                full = ex.submit(crypto.index_path, "XAUTUSDT" if inst.kind == "metal" else f"{inst.sym}USDT", self.start - DAY, self.end)
                before = ex.submit(yahoo.closes_before, "^GVZ" if inst.kind == "metal" else inst.yahoo, self.start)
                dvol = ex.submit(crypto.dvol_path, inst.sym, self.start, self.end) if inst.sym in ("BTC", "ETH") else None
                points = full.result()
                self.path, self.prior = [p for p in points if p[0] > self.start], [(t + DAY, c) for t, c in points]      # the price 24 hours earlier
                closes = [] if before.exception() else before.result()
                if dvol and not dvol.exception():
                    self.vol, self.vol_src = [(t, v / 100) for t, v in dvol.result()], "Deribit volatility index"
                elif inst.kind == "metal" and closes:
                    self.vol, self.vol_src = [(0, closes[-1] / 100)], "CBOE Gold VIX"
        if not self.vol:
            rv = yahoo.volatility(closes)
            lo, hi, k = (0.12, 0.9, 1.1) if inst.desk == "IN" else (0.3, 1.5, 1.0)      # as market.model_atm_vol
            self.vol, self.vol_src = [(0, min(hi, max(lo, (rv or (0.25 if inst.desk == "IN" else 0.6)) * k)))], "3-month realised volatility"
        self.about = f"Real prices of {inst.sym}; option prices estimated from {self.vol_src}"

    def _vix(self) -> List[Tuple[int, float]]:
        k = market.VIX_MULT.get(self.inst.sym, 1.0) / 100
        points = []
        for ask in (lambda: yahoo.minutes("^INDIAVIX", self.start, self.end), lambda: history.vix(self.day)):
            try:
                points = ask()
            except Exception:  # noqa: BLE001 - the close before the session is the next best thing known at the time
                continue
            if points:
                break
        before = yahoo.closes_before("^INDIAVIX", self.start)[-1:]
        return [(0, v * k) for v in before] + [(t, v * k) for t, v in points]

    def spot(self, t: int) -> Optional[float]:
        return _last_before(self.path, t)

    def settle(self, ts: int) -> Tuple[Optional[float], str]:
        """What a contract that expires at ts is settled at, and what that is."""
        if self.inst.desk == "IN":
            v = CACHE.get(("settle", self.inst.sym, self.day), 21_600, lambda: _settle(self.inst, self.day), stale_ttl=43_200)[0]
            if v:
                return v
        return self.spot(ts), "last price before the cutoff"

    def chain(self, code: Optional[str], t: int, n_side: int = 20, extra: Iterable[float] = ()) -> dict:
        """The option chain as it stood at time t, in the shape of market.get_chain."""
        inst, exps = self.inst, [e for e in self.exps if e["ts"] > t]
        if not exps:
            raise market.NoData("Every expiry of this session has passed.")
        chosen, rolled, notice = market._pick_expiry(exps, code, inst, now=t)
        res = {"exps": exps, "chosen": chosen, "rolled": rolled, "notes": [notice, *self.notes]}
        lot = self.lot
        if self.src == "recorded":
            snap = tape.at(inst.sym, chosen["code"], self.day.isoformat(), t)
            if not snap:
                raise market.NoData(f"Nothing was recorded for the {chosen['label']} expiry by this time.")
            venue, lot = snap.src, snap.lot
            rows, seen = surface.solve(snap.rows, snap.spot, bs.years_to(chosen["ts"], t), market.RATE["INR"]) if inst.desk == "IN" else (snap.rows, None)
            body = market._assemble(inst, snap.spot, exps, chosen, rows, None, self.step, n_side, fwd=seen, extra=extra, now=t)
            body["oi"] = snap.oi
            res.update(S=snap.spot, body=body, venue=venue, iv_anchor=None, live=True, stale=t - snap.t > OLD_QUOTE, data_time=snap.t,
                       source=f"{venue} option chain, recorded on the day", spot={"source": f"{venue} option chain, recorded on the day", "time": snap.t})
        elif self.src == "market":
            exp, S, o = expiry.code_date(chosen["code"]), self.spot(t), self.options
            try:
                rows, seen = o.quotes(exp, t, n_side, extra)
            except UpstreamError as e:
                raise market.NoData(f"This is not possible right now: {e}. Try again in a moment.") from None
            if not rows:
                raise market.NoData(f"The {chosen['label']} expiry was not listed on that day.")
            body, x, trades = market._assemble(inst, S, exps, chosen, rows, None, self.step, n_side, fwd=seen, extra=extra, now=t), "NSE" if inst.nse else "BSE", o.how(exp) == "trades"
            if exp not in self.oi:
                self.oi[exp] = market.oi_summary(o.oi(exp))
            body["oi"] = self.oi[exp]
            source = f"{x} trades of the day ({o.who(exp)})" if trades else f"{x} opening and closing prices of the day"
            res["notes"].append(None if trades else f"The opening and closing prices of these options are real, from {x}'s file of the day. The minutes between are estimated along the real path of {inst.sym}." +
                                (" The real minutes would be here if the free Plus plan were switched on in the server's Upstox account." if o.plus else ""))
            res.update(S=S, body=body, venue=x, iv_anchor=f"{x}'s prices of the day", live=True, stale=False, data_time=t, source=source, spot={"source": self.about.split(", and")[0], "time": t})
        else:
            S = self.spot(t)
            body = market._assemble(inst, S, exps, chosen, {}, _last_before(self.vol, t), self.step, n_side, extra=extra, now=t)
            res.update(S=S, body=body, venue=None, iv_anchor=self.vol_src, live=False, stale=False, data_time=t,
                       source=f"Black-Scholes model (volatility: {self.vol_src})", spot={"source": "Bybit index" if inst.desk == "GL" else "Yahoo Finance", "time": t})
        out = market.present(inst, res, t, None, _last_before(self.prior, t), expiry.session(inst.desk, inst.kind, t))
        out.update(lot=lot, grid=self.step)
        if not res["stale"]:
            out["feed"] = self.src
        return out

    def prices(self, t: int, items: List[dict], alerts: Iterable[dict] = (), trade: bool = True) -> engine.Prices:
        """Prices of these positions, orders or legs at time t, for the order engine and the commands."""
        px, want = engine.Prices(t), {}
        for p in items:
            if p["u"] == self.inst.sym and p["c"] != "F" and (p.get("expTs") or 0) > t:
                want.setdefault(p["exp"], set()).add(p["K"])
        if any(a["kind"] != "upl" for a in alerts):
            want.setdefault(None, set())
        for code, strikes in want.items():
            try:
                ch = self.chain(code, t, 2, strikes)
            except market.NoData:
                continue
            if code is None or ch["expiry"] == code:
                px.raw[self.inst.sym, code] = ch
                if trade and not ch["stale"]:
                    px.chains[self.inst.sym, code] = ch
        return px


def _settle(inst: Instrument, day: dt.date) -> Optional[Tuple[float, str]]:
    try:
        official = closes.settled(inst, day)
        v = official or (history.average(inst, day) if history.averages(day) else None)
        return (v, "the exchange's settlement value" if official else "average of the last half hour") if v else None
    except Exception:  # noqa: BLE001 - the last price is close to it
        return None


def load_day(sym: str, day: str, src: str) -> Day:
    """A session, kept in memory while somebody is in it. The past does not change."""
    try:
        return CACHE.fetch(("replay", sym, day, src), 21_600, lambda: Day(resolve(sym), dt.date.fromisoformat(day), src), stale_ttl=43_200).value
    except market.NoData:
        raise
    except Exception as e:
        raise market.NoData(f"The prices of that day could not be loaded: {safe_error(e)}") from None


# ------------------------------------------------------------------ a practice session
class Book:
    """A practice session, as the commands in desk.py see it (compare desk.Live)."""

    def __init__(self, s: dict):
        self.s, self.changed = s, False
        self.a: dict = s["tries"][s["cur"]]      # the attempt on screen

    @property
    def desk(self) -> str:
        return self.s["desk"]

    def day(self) -> Day:
        return load_day(self.s["sym"], *self.s["days"][self.a["d"]])

    # ---- what desk.py needs
    def now(self) -> int:
        return self.a["now"]

    def state(self, desk_id: str) -> dict:
        if desk_id != self.desk:
            raise desk.Refused(f"This practice session is on the {'INR' if self.desk == 'IN' else 'USD'} desk.")
        return {**self.a["st"], "journal": [], "equity": []}

    def update(self, desk_id: str, change: Callable) -> dict:
        st = self.state(desk_id)
        events = change(st)
        if events:
            self._keep(st, events, 1)
        return st

    def rows(self, _desk: str, what: str, after: int = 0) -> List[str]:
        items = self.a["journal"][after:] if what == "journal" else [e for e in self.a["equity"] if e["t"] > after]
        return [db.dumps(x) for x in items]

    def trade(self, _desk: str, trade_id: int, t1: int) -> Optional[tuple]:
        return next(((n, dict(j)) for n, j in enumerate(self.a["journal"], 1) if j["id"] == trade_id and j["t1"] == t1), None)

    def trades_since(self, _desk: str, t: int) -> List[dict]:
        return [j for j in self.a["journal"] if j["t1"] >= t]

    def closed_since(self, _desk: str, t: int) -> float:
        return sum(j["pl"] for j in self.a["journal"] if j["t1"] >= t)

    def prices(self, pos: List[dict], legs: List[dict], everything: bool = False) -> engine.Prices:
        day = self.day()
        return day.prices(self.now(), pos + legs, trade=self.now() < day.end or self.desk == "GL")

    def last_spot(self, sym: str) -> Optional[float]:
        return self.day().spot(self.now()) if sym == self.s["sym"] else None

    # ---- keeping track
    def _keep(self, st: dict, events: List[dict], order: int) -> None:
        """Take over a changed desk. order: 0 for the order engine, 1 for a command; at the same minute the
        engine comes first."""
        a, now = self.a, self.a["now"]
        st["rev"] += 1
        core, journal, equity, todo = portfolio.split(st)
        for what in todo.get("clear", ()):
            a[what] = []
        for n, j in todo.get("notes", ()):
            a["journal"][n - 1] = j
        a["journal"] += journal
        a["equity"] += equity
        a["st"], self.changed = core, True
        a["acts"] += [[now, order, e["kind"], e["text"]] for e in events if e.get("text")]
        if any(e["kind"] != "trail" for e in events):
            self._save(order)

    def _save(self, order: int) -> None:
        """A point to come back to. order -1: the start of a day."""
        a = self.a
        a["saves"].append([a["now"], order, copy.deepcopy({k: v for k, v in a["st"].items() if k not in ("notices", "keys")}), len(a["journal"]), a["d"]])
        if len(a["saves"]) > MAX_SAVES:
            del a["saves"][next(i for i, x in enumerate(a["saves"]) if x[1] >= 0)]

    def value(self) -> float:
        """Equity of the attempt on screen, at the last known prices."""
        st = self.a["st"]
        if st["pos"]:
            point = desk.equity_point(st, self.day().prices(self.now(), st["pos"]))
            self.a["eq"] = point["eq"] if point else self.a["eq"]
        else:
            self.a["eq"] = round(st["cash"], 2)
        return self.a["eq"]

    # ---- the clock
    def advance(self, to: int, stop: bool = True) -> List[dict]:
        """Move the clock, one minute at a time, to `to` or the end of the day. stop: halt at the first
        minute in which something triggered, so that the user can react to it. Returns what happened."""
        a, day, out = self.a, self.day(), []
        to = min(to, day.end)
        while a["now"] < to and not (stop and out):
            t = a["now"] = min(a["now"] + MINUTE - a["now"] % MINUTE, to)
            self.changed = True
            st = {**a["st"], "journal": [], "equity": []}
            busy = st["pos"] or st["pendingOrders"] or st["alerts"]
            if not busy and not a["equity"]:
                continue
            px = day.prices(t, st["pos"] + st["pendingOrders"], st["alerts"]) if busy else engine.Prices(t)
            trading = t < day.end or self.desk == "GL"      # nothing trades at the closing bell itself
            events = engine.act(self.desk, st, px) if busy and trading else []
            if portfolio.next_expiry(self.desk, st) <= t:
                events += portfolio.settle(self.desk, st, now=t, price=lambda _inst, ts: day.settle(ts))[1]
            point = desk.equity_point(st, px)
            if point and t > st["et"]:
                st["equity"].append(point)
            if events:
                self._keep(st, events, 0)
                out += [e for e in events if e["kind"] != "trail"]
            else:
                a["st"], _, equity, _ = portfolio.split(st)
                a["equity"] += equity
        return out

    def next_day(self) -> List[dict]:
        """Carry the attempt over to the next session. The first prices can be far from the last ones: a
        stop then fills at the opening price, as it would have."""
        if self.now() < self.day().end:
            raise desk.Refused("This day is not over yet.")
        nxt = self._following()
        if not nxt:
            raise desk.Refused("There is no later session yet.")
        if nxt[0] not in [d for d, _ in self.s["days"]]:
            self.s["days"].append([nxt[0], load_day(self.s["sym"], *nxt).src])      # which kind of prices there really are
        else:
            nxt = next(x for x in self.s["days"] if x[0] == nxt[0])
        a, a["d"] = self.a, self.s["days"].index(nxt)
        day = self.day()
        a["now"] = day.first - MINUTE      # older sessions have coarser bars: the first price can come minutes after the open
        self._save(-1)
        return self.advance(day.first)

    def _following(self) -> Optional[list]:
        this = self.s["days"][self.a["d"]][0]
        later = [d for d in available(resolve(self.s["sym"])) if d["day"] > this]
        return [later[-1]["day"], later[-1]["src"]] if later else None

    # ---- going back
    def rewind(self, t: int) -> None:
        """A new attempt from time t of the present one, before anything the user did at t. The desk is
        taken from the last point kept before then; from there the clock runs again, which leads to the
        same place because the prices are the same."""
        a, s = self.a, self.s
        if len(s["tries"]) >= MAX_TRIES:
            raise desk.Refused(f"A session holds up to {MAX_TRIES} attempts. Start a new one to go on.")
        before = lambda x: (x[0], x[1]) < (t, 1)
        saves = [x for x in a["saves"] if before(x)] or a["saves"][:1]
        at, _, core, n, d = saves[-1]
        number = len(s["tries"])
        new = {"now": at, "d": d, "from": [s["cur"], max(t, at)], "eq": a["eq"], "saves": saves,
               "st": {**copy.deepcopy(core), "notices": [x for x in a["st"]["notices"] if x["ts"] <= at], "jv": number * 1_000_000, "ev": number * 1_000_000},
               "journal": copy.deepcopy(a["journal"][:n]), "equity": [e for e in a["equity"] if e["t"] <= at], "acts": [x for x in a["acts"] if before(x)]}
        new["st"].update(jn=len(new["journal"]), en=len(new["equity"]), et=new["equity"][-1]["t"] if new["equity"] else 0)
        s["tries"].append(new)
        self.show(number)
        self.advance(t, stop=False)

    def show(self, i: int) -> None:
        if not 0 <= i < len(self.s["tries"]):
            raise desk.Refused("There is no such attempt.")
        self.s["cur"], self.a, self.changed = i, self.s["tries"][i], True

    # ---- what the browser sees
    def path(self, after: int = 0) -> List[Tuple[int, float]]:
        """The price so far."""
        days = [load_day(self.s["sym"], *d) for d in self.s["days"][:self.a["d"] + 1]]
        return [p for day in days for p in day.path if after < p[0] <= self.now()]

    def info(self, after: int = 0) -> dict:
        s, a, day, value = self.s, self.a, self.day(), self.value()
        over = a["now"] >= day.end
        return {"sym": s["sym"], "desk": s["desk"], "src": day.src, "about": day.about, "day": day.day.isoformat(), "start": day.first, "end": day.end, "now": a["now"],
                "cur": s["cur"], "done": s["done"], "over": over, "next": bool(over and self._following()), "value": value, "path": self.path(after),
                "acts": [[t, kind, text] for t, _, kind, text in a["acts"]],
                "tries": [{"now": x["now"], "from": x["from"], "result": round(x["eq"] - x["st"]["start"], 2), "trades": len(x["journal"]), "open": len(x["st"]["pos"])} for x in s["tries"]]}

    def answer(self, body: dict, events: Iterable[dict] = ()) -> str:
        """Everything a tick changes, in one answer: the clock, the desk, the chain on screen (`expiry`) and
        those of other expiries that are held (`more`). ks: {expiry: strikes wanted besides those near spot}."""
        day, ks = self.day(), body.get("ks") if isinstance(body.get("ks"), dict) else {}

        def chain(code: str, n: int) -> dict:
            try:
                return day.chain(code, self.now(), n, _strikes(ks.get(code)))
            except market.NoData as e:
                return {"error": str(e)}
        code = str(body.get("expiry") or "")[:16] or next((e["code"] for e in day.exps if e["ts"] > self.now()), "")
        more = [str(x)[:16] for x in body["more"][:6]] if isinstance(body.get("more"), list) else []
        parts = {"replay": self.info(portfolio._int(body.get("p"), "time")), "events": list(events), "chain": chain(code, 20),
                 "more": [c for c in (chain(x, 5) for x in more) if "error" not in c], "server_time": expiry.now_ms()}
        return f'{db.dumps(parts)[:-1]},"state":{desk.view(self, self.desk, self.state(self.desk), str(body.get("h") or "")[:60])}}}'

    # ---- looking back
    def finish(self) -> str:
        """How each attempt went. What came later may be shown now."""
        self.s["done"] = self.changed = True
        self.value()
        cur, scores = self.s["cur"], []
        for i in range(len(self.s["tries"])):
            self.show(i)
            scores.append(self._score())
        self.show(cur)
        path = [p for d in self.s["days"] for p in load_day(self.s["sym"], *d).path]
        return db.dumps({"scores": scores, "path": path, "replay": self.info(), "server_time": expiry.now_ms()})

    def _score(self) -> dict:
        a, st = self.a, self.a["st"]
        base = peak = st["start"]
        worst = 0.0
        for e in a["equity"]:
            peak = max(peak, e["eq"])
            worst = min(worst, e["eq"] - peak)
        held: Dict[tuple, dict] = {}      # legs closed together count as one trade
        for j in a["journal"]:
            alt = self._if_held(j)
            if alt is not None:
                x = held.setdefault((j.get("g") or j["id"], j["t1"]), {"id": j["id"], "t1": j["t1"], "name": "", "pl": 0.0, "held": 0.0})
                x["name"] += f" and {j['K']:g} {'CE' if j['c'] == 'C' else 'PE'}" if x["name"] else engine._name(j)
                x["pl"], x["held"] = round(x["pl"] + j["pl"], 2), round(x["held"] + alt, 2)
        return {"result": round(a["eq"] - base, 2), "fees": round(sum(j.get("fee", 0) for j in a["journal"]) + sum(p.get("fee", 0) for p in st["pos"]), 2),
                "trades": len(a["journal"]), "wins": sum(j["pl"] > 0 for j in a["journal"]), "worst": round(worst, 2), "open": len(st["pos"]), "now": a["now"],
                "from": a["from"], "curve": [[e["t"], round(e["eq"] - base, 2)] for e in a["equity"]], "held": list(held.values())}

    def _if_held(self, j: dict) -> Optional[float]:
        """What a trade would have made had it been kept until the close of the day it was closed on."""
        spec = next((d for d in self.s["days"] if bounds(resolve(self.s["sym"]), dt.date.fromisoformat(d[0]))[0] <= j["t1"] <= load_day(self.s["sym"], *d).end), None)
        if not spec or j.get("settled") or j["c"] == "F":
            return None
        day, on, q, u = load_day(self.s["sym"], *spec), self.a["st"].get("costs", True), j["q"], j["u"]
        ts = market.expiry_ts(resolve(u), j["exp"])
        if j["t1"] >= day.end or not ts:
            return None
        paid = costs.order_fee(self.desk, u, j["c"], q, j["e"], j.get("s0")) if on else 0.0
        if ts <= day.end:
            S = day.settle(ts)[0]
            x = bs.intrinsic(S, j["K"], j["c"])
            return (x - j["e"]) * q - paid - (costs.expiry_fee(self.desk, u, q, x, S, j["exp"]) if on else 0.0)
        quote = day.prices(day.end, [{**j, "expTs": ts}]).quote(j)
        if not quote:
            return None
        x = engine.fill_price(-q, quote, on, self.desk)
        return (x - j["e"]) * q - paid - (costs.order_fee(self.desk, u, j["c"], -q, x, quote.spot) if on else 0.0)


def _strikes(ks: object) -> List[float]:
    return [float(k) for k in ks[:60] if isinstance(k, (int, float)) and not isinstance(k, bool) and 0 < k < 1e9] if isinstance(ks, list) else []


# ------------------------------------------------------------------ storage
def _title(s: dict) -> str:
    best = max(x["eq"] - x["st"]["start"] for x in s["tries"])
    return db.dumps({"sym": s["sym"], "desk": s["desk"], "day": s["days"][0][0], "src": s["days"][0][1], "days": len(s["days"]), "tries": len(s["tries"]),
                     "trades": sum(len(x["journal"]) for x in s["tries"]), "best": round(best, 2), "done": s["done"]})


@contextmanager
def opened(user_id: int) -> Iterator[Book]:
    """The practice session the user is in, one request at a time, stored again if it changed. Nothing is
    stored when a command is refused."""
    with _locks[user_id % len(_locks)]:
        with db.tx() as c:
            row = c.execute("SELECT id, data FROM replays WHERE user_id=? AND open=1 ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
        if not row:
            raise desk.Refused("This practice session is no longer open. Start a new one.")
        book = Book(json.loads(row["data"]))
        yield book
        if book.changed:
            with db.tx() as c:
                c.execute("UPDATE replays SET data=?, title=?, updated_at=? WHERE id=?", (db.dumps(book.s), _title(book.s), db.now(), row["id"]))


def start(user_id: int, body: dict) -> str:
    """{sym, day, at: "HH:MM"} begins a session with the starting capital, charges and risk rules of the
    user's own desk."""
    inst = resolve(str(body.get("sym") or "")[:32])
    if not inst:
        raise desk.Refused("Choose an instrument.")
    if STARTS.hit(str(user_id)):
        raise desk.Refused("You have started many sessions in a short time. Wait a few minutes.")
    pick = next((d for d in available(inst) if d["day"] == body.get("day")), None)
    if not pick:
        raise desk.Refused("That day cannot be replayed. Choose another one.")
    day = load_day(inst.sym, pick["day"], pick["src"])
    now = day.first
    try:
        t = dt.datetime.combine(day.day, dt.time.fromisoformat(str(body.get("at"))), expiry.IST if inst.desk == "IN" else expiry.UTC)
        now = min(max(now, int(t.timestamp() * 1000)), day.end - MINUTE)
    except ValueError:
        pass
    own = portfolio.current(user_id, inst.desk)
    st = {k: v for k, v in portfolio.fresh_state(inst.desk).items() if k not in ("journal", "equity")}
    st.update(cash=own["start"], start=own["start"], costs=own["costs"], limits={k: v for k, v in own["limits"].items() if k != "lock"})
    s = {"sym": inst.sym, "desk": inst.desk, "days": [[pick["day"], day.src]], "cur": 0, "done": False,
         "tries": [{"now": now, "d": 0, "from": None, "eq": st["cash"], "st": st, "journal": [], "equity": [], "saves": [], "acts": []}]}
    book = Book(s)
    book._save(-1)
    with db.tx() as c:
        c.execute("UPDATE replays SET open=0 WHERE user_id=?", (user_id,))
        c.execute("INSERT INTO replays(user_id, updated_at, open, title, data) VALUES (?,?,1,?,?)", (user_id, db.now(), _title(s), db.dumps(s)))
        c.execute("DELETE FROM replays WHERE user_id=? AND id NOT IN (SELECT id FROM replays WHERE user_id=? ORDER BY id DESC LIMIT ?)", (user_id, user_id, KEEP_SESSIONS))
    return book.answer(body)


def sessions(user_id: int) -> List[dict]:
    """The user's practice sessions, newest first: [{id, open, updated_at, sym, day, ...}]."""
    with db.tx() as c:
        return [{"id": r["id"], "open": bool(r["open"]), "updated_at": r["updated_at"], **json.loads(r["title"])}
                for r in c.execute("SELECT id, open, updated_at, title FROM replays WHERE user_id=? ORDER BY id DESC", (user_id,))]


def reopen(user_id: int, session_id: Optional[int]) -> None:
    """Enter one of the user's sessions again, or (None) leave the present one."""
    with db.tx() as c:
        c.execute("UPDATE replays SET open = (id = ?) WHERE user_id=?", (session_id or 0, user_id))


def delete(user_id: int, session_id: int) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM replays WHERE user_id=? AND id=?", (user_id, session_id))


def export(user_id: int) -> List[dict]:
    with db.tx() as c:
        return [json.loads(r["data"]) for r in c.execute("SELECT data FROM replays WHERE user_id=? ORDER BY id", (user_id,))]


# ------------------------------------------------------------------ what the clock buttons do
def act(user_id: int, what: str, body: dict) -> str:
    """advance {by: minutes} | rewind {t} | show {i} | next-day | look (nothing changes: another expiry, or
    a page that was reloaded)"""
    with opened(user_id) as book:
        events: List[dict] = []
        if what == "advance":
            events = book.advance(book.now() + portfolio._int(body.get("by") or 1, "minutes", 24 * 60) * MINUTE)
        elif what == "rewind":
            book.rewind(portfolio._int(body.get("t"), "time"))
        elif what == "show":
            book.show(portfolio._int(body.get("i"), "attempt"))
        elif what == "next-day":
            events = book.next_day()
        return book.answer(body, events)


def command(user_id: int, fn: Callable, body: dict) -> str:
    """One of the commands of desk.py, on the practice desk."""
    with opened(user_id) as book:
        text = fn(book, body)
        return f'{text[:-1]},"replay":{db.dumps(book.info(portfolio._int(body.get("p"), "time")))}}}'


def finish(user_id: int) -> str:
    with opened(user_id) as book:
        return book.finish()


def choices(user_id: int, sym: str) -> dict:
    """What the start dialog shows."""
    inst = resolve(sym)
    if not inst:
        raise desk.Refused("Choose an instrument.")
    kept = [i.sym for i in filter(None, map(resolve, config.TAPE_SYMBOLS)) if i.desk == "IN"] if config.TAPE else []
    return {"sym": inst.sym, "desk": inst.desk, "days": available(inst), "sessions": sessions(user_id), "who": history.trades_from(), "kept": kept, "keep": int(config.TAPE_DAYS)}
