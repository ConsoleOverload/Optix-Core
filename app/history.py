"""Real prices of the recent past on NSE and BSE, minute by minute: what the Time Machine replays (replay.py).

The underlying: Upstox's open history (every minute since 2022, no login), else Yahoo (up to 58 days).
Its options, best source first:
  trades  what each option really traded at, minute by minute. Options that are still listed: Upstox's open history.
          Options that have expired since: with UPSTOX_TOKEN and the account's free Plus plan, or a Groww API plan
  daily   the exchange's own file of that day (providers/closes.py): the real opening and closing price of every option
          and the range it traded in. The minutes between are worked out from those, along the real path of the
          underlying. Tried on 28 to 30 December 2026 against the real minutes of 23,000 option prices, that was off by
          3 to 5% (median); an estimate from India VIX alone was off by 6 to 9%
Everything fetched is kept in the tape's file, so a session looks the same when it is opened again.

The same history helps estimates of live prices along: last_trades() is what surface.py starts from while no live
option chain is to be had.
"""
import bisect
import datetime as dt
import json
import logging
import statistics
import threading
import time
import zlib
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

from . import bs, config, db, expiry, surface, tape
from .instruments import BY_SYM, Instrument
from .net import CACHE, UpstreamError, ahead, safe_error
from .providers import Bar, closes, groww, upstox, yahoo

log = logging.getLogger("paperdesk.history")

MINUTE = 60_000
RATE = 0.065                 # as market.RATE["INR"]
FRESH = 2 * MINUTE           # a trade up to this old says what the option is worth now
LIQUID = 200                 # contracts traded in a day before an opening or closing price is relied on
PATIENCE = 2.5               # seconds a chain waits for strikes that are only looked at
RULE_SINCE = dt.date(2026, 12, 7)      # options settle at the average of the last half hour of share trading since then
_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="history")


def _today() -> dt.date:
    return dt.datetime.fromtimestamp(expiry.now_ms() / 1000, expiry.IST).date()


# ------------------------------------------------------------------ kept in the tape's file
class Minutes(NamedTuple):
    """One contract through one session."""
    t: List[int]          # end of each bar, ms
    px: List[float]
    vol: List[float]      # lots traded since the open
    oi: List[float]       # lots


def _save(key: str, day: dt.date, src: str, start: int, m: Minutes) -> None:
    data = zlib.compress(db.dumps([start, [(t - start) // MINUTE for t in m.t], m.px, m.vol, m.oi]).encode(), 6)
    try:
        with tape.tx() as c:
            c.execute("INSERT OR REPLACE INTO bars(key, day, src, data) VALUES (?,?,?,?)", (key, day.isoformat(), src, data))
    except Exception as e:  # noqa: BLE001 - it can be fetched again
        log.warning("could not keep %s of %s: %s", key, day, e)


def _load(key: str, day: dt.date) -> Optional[Tuple[Minutes, str]]:
    with tape.tx() as c:
        r = c.execute("SELECT src, data FROM bars WHERE key=? AND day=?", (key, day.isoformat())).fetchone()
    if not r:
        return None
    start, n, px, vol, oi = json.loads(zlib.decompress(r["data"]))
    return Minutes([start + x * MINUTE for x in n], px, vol, oi), r["src"]


# ------------------------------------------------------------------ the underlying
def sessions(inst: Instrument) -> List[dt.date]:
    """Days on which the exchange was open, oldest first, as far back as the Time Machine goes."""
    base = BY_SYM["NIFTY" if inst.nse else "SENSEX"]

    def fetch():
        today = _today()
        try:
            days = [dt.datetime.fromtimestamp(b.t / 1000, expiry.IST).date() for b in upstox.days(upstox.key(base), today - dt.timedelta(days=config.REPLAY_DAYS), today)]
        except Exception as e:  # noqa: BLE001 - Yahoo knows them too
            log.info("Upstox history: %s", safe_error(e))
            days = []
        if len(days) < 20:
            days = [dt.datetime.fromtimestamp(t / 1000, expiry.IST).date() for t in yahoo.sessions(base.yahoo, config.REPLAY_DAYS)]
        return sorted({d for d in days if d.weekday() < 5})      # not the hour of trading on a holiday evening
    days = CACHE.get(("sessions", base.sym, _today()), 6 * 3600, fetch, stale_ttl=86_400)[0]
    today = _today()
    if not upstox.has_history():
        days = [d for d in days if d >= today - dt.timedelta(days=57)]      # Yahoo keeps the minutes no longer
    return days if days[-1:] == [today] or not expiry.is_nse_trading_day(today) else [*days, today]


def _fetch_path(inst: Instrument, day: dt.date) -> Tuple[Minutes, str]:
    try:
        bars = upstox.share(inst, lambda k: upstox.minutes(k, day))
        if len(bars) >= 10:
            return Minutes([b.t + MINUTE for b in bars], [b.close for b in bars], [], []), "Upstox"
        error: object = "no prices"
    except Exception as e:  # noqa: BLE001 - try Yahoo
        error = safe_error(e)
    log.info("Upstox history of %s on %s: %s", inst.sym, day, error)
    points = yahoo.minutes(inst.yahoo, expiry.nse_open(day), expiry.nse_close(day))
    if len(points) < 10:
        raise UpstreamError(f"no prices of {inst.sym} on {day} ({error})")
    return Minutes([t for t, _ in points], [c for _, c in points], [], []), "Yahoo Finance"


def underlying(inst: Instrument, day: dt.date) -> Tuple[List[Tuple[int, float]], str]:
    """([(end of the minute, price)], where from) of a session that is over."""
    got = _load(inst.sym, day)
    if not got:
        got = _fetch_path(inst, day)
        if expiry.now_ms() > expiry.nse_close(day) + 20 * MINUTE:
            _save(inst.sym, day, got[1], expiry.nse_open(day), got[0])
    return list(zip(got[0].t, got[0].px)), got[1]


def close_before(inst: Instrument, day: dt.date) -> Optional[float]:
    """The official close of the session before."""
    def fetch():
        try:
            bars = upstox.share(inst, lambda k: upstox.days(k, day - dt.timedelta(days=12), day - dt.timedelta(days=1)))
            if bars:
                return bars[-1].close
        except Exception:  # noqa: BLE001
            pass
        return yahoo.closes_before(inst.yahoo, expiry.nse_open(day))[-1]
    try:
        return CACHE.get(("close_before", inst.sym, day), 6 * 3600, fetch, stale_ttl=86_400)[0]
    except Exception:  # noqa: BLE001 - then the day's change is not shown
        return None


def vix(day: dt.date) -> List[Tuple[int, float]]:
    """India VIX through a session, for days whose option prices cannot be had."""
    return [(b.t + MINUTE, b.close) for b in upstox.minutes(upstox.INDEX["VIX"], day)]


def last_price(inst: Instrument, ttl: float) -> dict:
    """The underlying now, by its last trade."""
    def fetch():
        b = upstox.share(inst, upstox.so_far)
        if not b:
            raise UpstreamError(f"Upstox history: nothing today for {inst.sym}")
        return b.close
    hit = CACHE.fetch(("upstox_last", inst.sym), max(5.0, ttl), fetch, stale_ttl=120)
    return {"price": hit.value, "fetched": hit.at_ms, "stale": hit.stale, "time": min(hit.at_ms, expiry.ts_ms(_today(), expiry.NSE_CUTOFF, expiry.IST))}


def averages(day: dt.date) -> bool:
    return day >= RULE_SINCE


def average(inst: Instrument, day: dt.date) -> Optional[float]:
    """The underlying over the last half hour of share trading (15:00 to 15:30), which is what options settle at:
    shares weighted by volume, an index by time. Within 0.01% of NSE's official value on four expiry days in December
    2026, within 0.04% of BSE's: good enough only when the official value cannot be had."""
    a, z = expiry.ts_ms(day, dt.time(15, 0), expiry.IST), expiry.ts_ms(day, expiry.NSE_CUTOFF, expiry.IST)
    try:
        bars = [b for b in upstox.share(inst, lambda k: upstox.minutes(k, day)) if a <= b.t < z]
    except Exception:  # noqa: BLE001
        bars = [Bar(t - MINUTE, c, c, c, c) for t, c in yahoo.minutes(inst.yahoo, a, z)]
    if len(bars) < 25 or bars[-1].t < z - 2 * MINUTE:
        return None
    weights = [b.volume for b in bars] if inst.kind == "stock" and all(b.volume for b in bars) else [1.0] * len(bars)
    return round(sum((b.high + b.low + b.close) / 3 * w for b, w in zip(bars, weights)) / sum(weights), 2)


# ------------------------------------------------------------------ the options of one past session
class Curve(NamedTuple):
    """Volatility by strike at one moment."""
    ks: List[float]
    vs: List[float]
    at: float             # what the underlying stood at, as the options saw it

    def vol(self, K: float, S: float) -> float:
        """The curve moves along with the price (see surface.py)."""
        x = K * self.at / S
        i = bisect.bisect_left(self.ks, x)
        if i == 0 or i == len(self.ks):
            return self.vs[min(i, len(self.ks) - 1)]
        a, b = self.ks[i - 1], self.ks[i]
        return self.vs[i - 1] + (self.vs[i] - self.vs[i - 1]) * (x - a) / (b - a)


def _curve(px: Dict[float, dict], S: float, T: float) -> Optional[Curve]:
    seen, out = surface.seen_spot(px, S, T, RATE), {}
    for k, x in px.items():
        c, p = (bs.implied_vol(x.get(s), seen, k, T, s, RATE) if x.get(s) else None for s in "CP")
        v = (c + p) / 2 if c and p and abs(k / S - 1) < 0.004 else ((c if k >= S else p) or c or p)
        if v and 0.03 < v < 3:
            out[k] = v
    ks = sorted(out)
    return Curve(ks, [out[k] for k in ks], seen) if len(ks) >= 5 else None


class Options:
    """What was known about the options of an instrument during a past session. It is always asked for a time, and answers
    with what had happened by then."""

    def __init__(self, inst: Instrument, day: dt.date, path: List[Tuple[int, float]]):
        self.inst, self.day, self.path = inst, day, path
        self.times = [t for t, _ in path]
        self.file = closes.listing(inst, day)
        # On the day itself the file comes out in the evening. Until then the contracts of the day before will do.
        before = [d for d in sessions(inst) if d < day][-1:]
        self.listing = self.file or (closes.listing(inst, before[0]) if before and day == _today() else None)
        if not self.listing:
            raise UpstreamError(f"the {'NSE' if inst.nse else 'BSE'} file of {day} is not to be had")
        self.lot = self.listing.lots[min(d for d in self.listing.lots if d >= day)]
        self.plus = False                                     # Upstox could show more with its free Plus plan
        self._have: Dict[tuple, Optional[Minutes]] = {}       # (expiry, strike, side) -> its session; None: nothing to be had
        self._jobs: Dict[tuple, Future] = {}
        self._from: Dict[dt.date, str] = {}
        self._curves: Dict[dt.date, tuple] = {}
        self._evening: Dict[dt.date, dict] = {}
        self._lock = threading.Lock()
        self._kept = _kept(inst, day)

    def dates(self) -> List[dt.date]:
        return [d for d in sorted(self.listing.exps) if d >= self.day]

    def spot(self, t: int) -> float:
        return self.path[max(0, bisect.bisect_right(self.times, t) - 1)][1]

    def settle(self, day: dt.date) -> Optional[float]:
        """What contracts expiring that day were settled at."""
        return closes.settled(self.inst, day) or (average(self.inst, day) if averages(day) else None)

    # ---- real trades
    def _source(self, exp: dt.date, patience: float = 8) -> Optional[Tuple[str, Callable[[tuple, int], List[Bar]]]]:
        """(who, how) to ask for the minutes of a contract of this expiry. patience: seconds to wait for a turn."""
        inst, day, seg = self.inst, self.day, "NSE_FO" if self.inst.nse else "BSE_FO"
        if exp >= _today() and upstox.has_history():
            return "Upstox", lambda _k, num: upstox.minutes(f"{seg}|{num}", day, patience)
        if upstox.has_expired():
            return "Upstox", lambda _k, num: upstox.expired_minutes(f"{seg}|{num}", exp, day, patience)
        if groww.enabled():
            return "Groww", lambda k, _num: groww.option_minutes(inst, exp, k[1], k[2], day, patience)
        return None

    def _key(self, k: tuple) -> str:
        return f"{self.inst.sym}|{k[0].isoformat()}|{k[1]:g}|{k[2]}"

    def _get(self, k: tuple, patience: float = 8) -> Optional[Minutes]:
        """The session of one contract: from the tape's file, else from a provider."""
        got = _load(self._key(k), self.day)
        if got:
            self._from.setdefault(k[0], got[1])
            return got[0] if got[0].t else None
        num = self.listing.exps[k[0]][k[1]][k[2]].id
        for _ in range(2):
            source = self._source(k[0], patience)
            if not source:
                return None
            who, ask = source
            try:
                bars = ask(k, num)
            except upstox.NeedsPlus:
                self.plus = True
                continue      # the next best source
            except upstox.Unknown:
                bars = []
            lots, total, vol = self.listing.lots.get(k[0]) or self.lot, 0.0, []
            for b in bars:
                total += b.volume / lots
                vol.append(round(total, 2))
            m = Minutes([b.t + MINUTE for b in bars], [b.close for b in bars], vol, [round(b.oi / lots, 2) for b in bars])
            if expiry.now_ms() > expiry.nse_close(self.day) + 20 * MINUTE:
                _save(self._key(k), self.day, who, expiry.nse_open(self.day), m)
            self._from.setdefault(k[0], who)
            return m if m.t else None
        return None

    def _run(self, k: tuple) -> None:
        m = self._get(k)
        with self._lock:
            self._have[k] = m
            self._jobs.pop(k, None)

    def _need(self, keys: Iterable[tuple], must: Iterable[tuple]) -> None:
        """Start fetching what is missing. `must` is waited for, and its failure is reported: a trade is not to be made at
        an estimate when the real price is known somewhere. The rest gets a moment."""
        jobs, urgent = [], set(must)
        with self._lock:
            for k in [*urgent, *(k for k in keys if k not in urgent)]:
                if k in self._have:
                    continue
                if k not in self._jobs:
                    self._jobs[k] = _pool.submit(self._run, k)
                jobs.append((k, self._jobs[k]))
        late = [j for k, j in jobs if k in urgent]
        if late:
            done, open_ = wait(late, timeout=25)
            failed = next((j.exception() for j in done if j.exception()), None)
            if open_ or failed:
                self._clear_failed()
                raise UpstreamError(f"the real price of this option could not be loaded ({safe_error(failed) if failed else 'it took too long'})")
        if len(jobs) > len(late):
            wait([j for _, j in jobs], timeout=PATIENCE)
        self._clear_failed()

    def _clear_failed(self) -> None:
        with self._lock:      # so that they are asked for again
            for k in [k for k, j in self._jobs.items() if j.done() and j.exception()]:
                del self._jobs[k]

    def how(self, exp: dt.date) -> str:
        return "trades" if self._from.get(exp) or exp in self._kept or self._source(exp) else "daily"

    def who(self, exp: dt.date) -> str:
        return self._from.get(exp) or self._kept.get(exp) or (self._source(exp) or ("",))[0]

    # ---- the exchange's file
    def _both(self, exp: dt.date) -> tuple:
        """(curve at the open, curve at the close, premium of the options' view of the underlying over its price)."""
        got = self._curves.get(exp)
        if got is None:
            got = self._curves[exp] = self._work_out(exp) if self.file else (None, None, 0.0)
        return got

    def _work_out(self, exp: dt.date) -> tuple:
        ts, a, z = expiry.nse_ts(exp, self.inst.kind == "stock"), expiry.nse_open(self.day), expiry.nse_close(self.day)
        rows, S0 = self.file.exps.get(exp) or {}, self.path[0][1]
        near = [k for k in rows if abs(k / S0 - 1) < 0.12]
        px = lambda f: {k: x for k in near if (x := {s: v for s, o in rows[k].items() if o.volume >= LIQUID and (v := getattr(o, f))})}
        first = _curve(px("open"), S0, bs.years_to(ts, a + MINUTE // 2))
        if exp == self.day:      # by the evening these are worth what they are settled at: no volatility left to see
            return first, None, 0.0
        # closing prices of options are averages over their last half hour, of which shares trade only a part
        last = [p for t, p in self.path if z - 30 * MINUTE < t <= min(z, expiry.ts_ms(self.day, expiry.NSE_CUTOFF, expiry.IST))] or [self.path[-1][1]]
        S1 = statistics.fmean(last)
        end = _curve(px("close"), S1, bs.years_to(ts, z - 15 * MINUTE))
        return first, end, (end.at - S1) / 2 if end else 0.0      # half: the rest is the two averages covering different minutes

    def _estimate(self, exp: dt.date, K: float, s: str, t: int, S: float, ts: int) -> Optional[Tuple[float, float]]:
        """(price, volatility) of an option at time t, between its real opening and closing price."""
        first, end, premium = self._both(exp)
        if not first and not end:
            return None
        a, z, seen = expiry.nse_open(self.day), expiry.nse_close(self.day), S + premium
        w = min(1.0, max(0.0, (t - a) / (z - a)))
        v = (first or end).vol(K, seen) * (1 - w) + (end or first).vol(K, seen) * w
        px, o = bs.greeks(seen, K, bs.years_to(ts, t), v, s, RATE)["price"], self.file.exps[exp][K][s]
        return (min(max(px, o.low), o.high) if o.volume >= LIQUID else px), v

    # ---- what a chain is made of
    def oi(self, exp: dt.date) -> Dict[float, dict]:
        """Open interest of every strike on the evening before: what was known during the session."""
        got = self._evening.get(exp)
        if got is None:      # the file of the day before already holds that evening's
            got = self._evening[exp] = {k: {s: {"oi": o.oi - (o.oi_chg if self.file else 0)} for s, o in row.items()} for k, row in self.listing.exps.get(exp, {}).items()}
        return got

    def quotes(self, exp: dt.date, t: int, n_side: int, extra: Iterable[float] = ()) -> Tuple[Dict[float, dict], float]:
        """(the strikes around the price at time t, in the shape market._assemble takes; the underlying as the options see
        it). An option that traded within the last two minutes shows that trade. Any other gets a price worked out from its
        own last trade, else from the file."""
        rows, S, ts = self.listing.exps.get(exp) or {}, self.spot(t), expiry.nse_ts(exp, self.inst.kind == "stock")
        ks = sorted(rows)
        if not ks:
            return {}, S
        i = min(range(len(ks)), key=lambda j: abs(ks[j] - S))
        pick = lambda n: set(ks[max(0, i - n): i + n + 1])
        held = {k for k in extra if k in rows}
        window = pick(n_side) | held
        if self.how(exp) == "trades":
            keys = lambda some: [(exp, k, s) for k in sorted(some, key=lambda k: abs(k - S)) for s, o in rows[k].items() if o.volume or not self.file]
            self._need(keys(window), keys(held | pick(2)))
        own, evening = {k: {s: self._now(exp, k, s, t, S, ts) for s in rows[k]} for k in sorted(window)}, self.oi(exp)
        fresh = {k: x for k, row in own.items() if (x := {s: q["ltp"] for s, q in row.items() if q.get("calc")})}
        T = bs.years_to(ts, t)
        seen = surface.seen_spot(fresh, S, T, RATE) if fresh else S + self._both(exp)[2]
        for k, x in fresh.items():
            iv = {s: v for s, px in x.items() if (v := bs.implied_vol(px, seen, k, T, s, RATE)) and 0.03 < v < 3}
            lead = iv.get("C" if k >= seen else "P") or next(iter(iv.values()), None)      # out of the money, it is known best
            for s in x:
                own[k][s]["iv"] = (iv[s] if s in iv and abs(iv[s] / lead - 1) < 0.4 else lead) * 100 if lead else None
        return {k: {s: {**q, "oi": evening[k][s]["oi"]} for s, q in row.items()} for k, row in own.items()}, seen

    def _now(self, exp: dt.date, K: float, s: str, t: int, S: float, ts: int) -> dict:
        m, o = self._have.get((exp, K, s)), self.listing.exps[exp][K][s]
        before = o.prev if self.file else o.close      # yesterday's close
        change = lambda px: (px / before - 1) * 100 if before else None
        i = bisect.bisect_right(m.t, t) - 1 if m else -1
        if i >= 0:
            px, at = m.px[i], m.t[i]
            q = {"ltp": px, "volume": m.vol[i], "chg_pct": change(px)}
            if t - at <= FRESH:
                return {**q, "calc": True}      # its volatility is worked out in quotes()
            iv = bs.implied_vol(px, self.spot(at), K, bs.years_to(ts, at), s, RATE)
            if iv and 0.03 < iv < 3:      # its last trade, moved to the present price of the underlying
                return {**q, "old": True, "iv": iv * 100, "est": bs.greeks(S, K, bs.years_to(ts, t), iv, s, RATE)["price"]}
        known = self._estimate(exp, K, s, t, S, ts)
        q = {"est": known[0], "iv": known[1] * 100, "chg_pct": change(known[0])} if known else {}
        return {**q, **({"ltp": m.px[i], "volume": m.vol[i], "old": True} if i >= 0 else {})}


def _kept(inst: Instrument, day: Optional[dt.date] = None) -> dict:
    """Expiries of which the tape's file holds real minutes: {expiry: source} for one day, or {day: {expiry, ...}}."""
    first = f"{inst.sym}|"
    n, last = len(first) + 1, inst.sym + "}"      # "}" comes right after "|"
    with tape.tx() as c:
        if day:
            return {dt.date.fromisoformat(r["exp"]): r["src"] for r in c.execute(
                "SELECT substr(key, ?, 10) AS exp, MIN(src) AS src FROM bars WHERE day=? AND key>? AND key<? GROUP BY exp HAVING COUNT(*) >= 20", (n, day.isoformat(), first, last))}
        out: Dict[str, set] = {}
        for r in c.execute("SELECT day, substr(key, ?, 10) AS exp FROM bars INDEXED BY bars_day WHERE key>? AND key<? GROUP BY day, exp HAVING COUNT(*) >= 20", (n, first, last)):
            out.setdefault(r["day"], set()).add(r["exp"])
        return out


def how(inst: Instrument, days: List[dt.date]) -> Dict[dt.date, str]:
    """What the options nearest to expiry on each of these days can be replayed from, without loading anything."""
    today, kept, out = _today(), _kept(inst), {}
    more = upstox.has_expired() or groww.enabled()
    for day in days:
        exp = next((d for d in expiry.calendar_dates(inst.calendar, day) if d >= day), day)
        out[day] = "trades" if more or (exp >= today and upstox.has_history()) or exp.isoformat() in kept.get(day.isoformat(), ()) else "daily"
    return out


def trades_from() -> str:
    """Who gives the real trades, for the start dialog."""
    return " or ".join(x for x, on in (("Upstox", upstox.has_history()), ("Groww", groww.enabled())) if on) or "kept by this server"


def keep_trades() -> int:
    """After the close: save what the options of TAPE_SYMBOLS nearest to expiry traded at, minute by minute. Upstox drops
    a contract from its open history the morning after it has expired, so this is the last chance without an account."""
    today, now = _today(), expiry.now_ms()
    if not (config.TAPE and upstox.has_history() and config.DAILY_CLOSES) or not expiry.is_nse_trading_day(today) or now < expiry.nse_close(today) + 25 * MINUTE:
        return 0
    new = 0
    for inst in (i for i in map(BY_SYM.get, config.TAPE_SYMBOLS) if i and i.desk == "IN"):
        try:
            path, _ = underlying(inst, today)
            o = Options(inst, today, path)
            lo, hi = min(p for _, p in path), max(p for _, p in path)
            for exp in o.dates()[:1 if inst.calendar == "nse_monthly" else 2]:
                ks = sorted(o.listing.exps[exp])
                a, z = bisect.bisect_left(ks, lo), bisect.bisect_right(ks, hi)
                for k in ks[max(0, a - 12): z + 12]:
                    for s in o.listing.exps[exp][k]:
                        if o.listing.exps[exp][k][s].volume and not _load(o._key((exp, k, s)), today):
                            new += o._get((exp, k, s), 90) is not None
                            time.sleep(0.35)      # leaves most of the request budget to whoever is using the app
        except Exception as e:  # noqa: BLE001 - what is missing is asked for again in half an hour
            log.info("trades of %s not saved yet: %s", inst.sym, safe_error(e))
    return new


# ------------------------------------------------------------------ today's trades, as a start for live estimates
def _some_strikes(ks: List[float], S: float) -> List[Tuple[float, str]]:
    """About two dozen options out of the money, close together near the price and further apart away from it."""
    out = []
    near = min(range(len(ks)), key=lambda j: abs(ks[j] - S))
    for i, k in enumerate(ks):
        far = abs(i - near)
        if abs(k / S - 1) < 0.06 and (far <= 5 or (far <= 13 and far % 2 == 0) or far % 5 == 0):
            out.append((k, "C" if k >= S else "P"))
            if far <= 1:
                out.append((k, "P" if k >= S else "C"))
    return sorted(out, key=lambda x: abs(x[0] - S))[:28]


def last_trades(inst: Instrument, exp: dt.date) -> Optional[tuple]:
    """(when, spot, {strike: {side: {'ltp'}}}, exchange): what about two dozen options around the price last traded at today;
    the other strikes are there without a price. Fetched in the background, about every 45 seconds while somebody is looking, so the first call finds nothing."""
    now, today = expiry.now_ms(), _today()
    if not upstox.has_history() or inst.desk != "IN" or not expiry.is_nse_trading_day(today) or now < expiry.nse_open(today) + 2 * MINUTE:
        return None
    shut, exchange = now > expiry.nse_close(today) + 5 * MINUTE, "NSE" if inst.nse else "BSE"
    key, ttl = ("traded", inst.sym, exp), 3600.0 if shut else 45.0

    def fetch():
        before = [d for d in sessions(inst) if d < today][-1:]
        book = closes.listing(inst, before[0]) if before else None
        rows = (book.exps.get(exp) if book else None) or {}
        if len(rows) < 5:
            raise UpstreamError(f"no contracts known for {inst.sym} {exp}")
        a = upstox.share(inst, upstox.so_far).close
        want = [(k, s) for k, s in _some_strikes(sorted(rows), a) if s in rows[k]]
        bars = list(_pool.map(lambda x: _quietly(lambda: upstox.so_far(f"{exchange}_FO|{rows[x[0]][x[1]].id}")), want))
        z = upstox.share(inst, upstox.so_far).close
        out: Dict[float, dict] = {k: {} for k in rows if abs(k / a - 1) < 0.15}      # every strike; surface.vols fills the gaps
        for (k, s), b in zip(want, bars):
            if b and b.volume >= 20 * book.lots.get(exp, 1):
                out.setdefault(k, {})[s] = {"ltp": b.close}
        if sum(map(bool, out.values())) < 5:
            raise UpstreamError(f"too few trades today in {inst.sym} {exp}")
        return min(expiry.now_ms(), expiry.nse_close(today)), (a + z) / 2, out, exchange
    if CACHE.waits(key, ttl):
        ahead(lambda: CACHE.fetch(key, ttl, fetch, stale_ttl=900))
        hit = CACHE.peek(key)
        return hit[1] if hit and min(now, expiry.nse_close(today)) - hit[1][0] < 900_000 else None
    return CACHE.fetch(key, ttl, fetch, stale_ttl=900).value


def _quietly(fn):
    try:
        return fn()
    except Exception:  # noqa: BLE001 - one option less
        return None
