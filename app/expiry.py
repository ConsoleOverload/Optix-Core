"""Expiry calendars and exact expiry timestamps.

NSE/BSE contracts expire at 15:30 IST. Crypto and gold (global desk) expire at 08:00 UTC,
except the contracts of Delta Exchange India (BTC and ETH), which expire at 12:00 UTC = 17:30 IST. An expiry
code is the date; Delta's carry the hour as well (2026-12-25T12), so both kinds can be held side by side.
When an exchange publishes its expiry list (NSE contract-info, Delta/Bybit/Deribit instrument lists)
that list is used; the rule-based calendar here is the offline fallback.

Current NSE rules (since Sep 2025): NIFTY weekly + monthly on Tuesday; BANKNIFTY, FINNIFTY and
single stocks monthly only, on the last Tuesday. BSE SENSEX: weekly on Thursday.
If the day is a holiday the expiry moves to the previous trading day.
"""
import datetime as dt
from typing import Iterable, List, Optional

from . import config

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UTC = dt.timezone.utc
NSE_CUTOFF = dt.time(15, 30)
GLOBAL_CUTOFF = dt.time(8, 0)
DELTA_CUTOFF, DELTA = dt.time(12, 0), "T12"      # DELTA ends the code of a Delta India contract

# Fixed-date exchange holidays that fall every year. Moving holidays (Holi, Diwali, ...) are
# handled by NSE's own expiry list when reachable, or via EXTRA_NSE_HOLIDAYS.
_FIXED_HOLIDAYS = {(1, 26), (5, 1), (8, 15), (10, 2), (12, 25)}


def _extra_holidays() -> set:
    out = set()
    for s in config.EXTRA_NSE_HOLIDAYS:
        try:
            out.add(dt.date.fromisoformat(s))
        except ValueError:
            pass
    return out


def is_nse_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and (d.month, d.day) not in _FIXED_HOLIDAYS and d not in _extra_holidays()


def prev_trading_day(d: dt.date) -> dt.date:
    while not is_nse_trading_day(d):
        d -= dt.timedelta(days=1)
    return d


def last_weekday(year: int, month: int, weekday: int) -> dt.date:
    nxt = dt.date(year + (month == 12), (month % 12) + 1, 1)
    d = nxt - dt.timedelta(days=1)
    while d.weekday() != weekday:
        d -= dt.timedelta(days=1)
    return d


def ts_ms(d: dt.date, cutoff: dt.time, tz: dt.tzinfo) -> int:
    return int(dt.datetime.combine(d, cutoff, tzinfo=tz).timestamp() * 1000)


def nse_ts(d: dt.date) -> int:
    return ts_ms(d, NSE_CUTOFF, IST)


def global_ts(d: dt.date) -> int:
    return ts_ms(d, GLOBAL_CUTOFF, UTC)


def ts_for(desk: str, d: dt.date) -> int:
    return nse_ts(d) if desk == "IN" else global_ts(d)


def now_ms() -> int:
    return int(dt.datetime.now(UTC).timestamp() * 1000)


def _months(start: dt.date, n: int):
    y, m = start.year, start.month
    for _ in range(n):
        yield y, m
        m += 1
        if m == 13:
            y, m = y + 1, 1


def calendar_dates(calendar: str, today: dt.date) -> List[dt.date]:
    """Raw (unfiltered) candidate expiry dates for a rule-based calendar."""
    out = set()
    if calendar in ("nse_nifty", "nse_monthly", "bse_sensex"):
        wd = 3 if calendar == "bse_sensex" else 1  # Thu for SENSEX, Tue for NSE
        for y, m in _months(today, 4):
            out.add(prev_trading_day(last_weekday(y, m, wd)))
        if calendar in ("nse_nifty", "bse_sensex"):
            d = today
            while d.weekday() != wd:
                d += dt.timedelta(days=1)
            for i in range(5):
                out.add(prev_trading_day(d + dt.timedelta(weeks=i)))
    elif calendar in ("crypto", "gold"):
        if calendar == "crypto":
            for i in range(3):
                out.add(today + dt.timedelta(days=i))
        d = today
        while d.weekday() != 4:
            d += dt.timedelta(days=1)
        for i in range(4):
            out.add(d + dt.timedelta(weeks=i))
        for y, m in _months(today, 4):
            out.add(last_weekday(y, m, 4))
    return sorted(out)


def _shifted_from(d: dt.date, std_weekday: Optional[int]) -> Optional[dt.date]:
    """For an exchange whose contracts normally expire on `std_weekday`, return the regular date
    an expiry was moved from (holiday shifts move it to the previous trading day)."""
    if std_weekday is None or d.weekday() == std_weekday:
        return None
    for i in range(1, 7):
        c = d + dt.timedelta(days=i)
        if c.weekday() == std_weekday:
            return c
    return None


def build_expiries(dates: Iterable[dt.date], desk: str, now: Optional[int] = None, limit: int = 10,
                   std_weekday: Optional[int] = None, delta: bool = False) -> List[dict]:
    """Turn dates into expiry dicts, dropping any whose expiry timestamp has passed.
    `std_weekday` (NSE: Tuesday, BSE: Thursday) marks holiday-shifted expiries.
    `delta`: contracts of Delta Exchange India."""
    at = (lambda d: ts_ms(d, DELTA_CUTOFF, UTC)) if delta else (lambda d: ts_for(desk, d))
    now = now if now is not None else now_ms()
    ds = sorted(set(dates))
    live = [d for d in ds if at(d) > now][:limit]
    last_in_month = {}
    for d in ds:
        last_in_month[(d.year, d.month)] = d
    out = []
    for d in live:
        if desk == "GL" and d.weekday() != 4:
            kind = "daily"  # crypto lists an expiry every day; weeklies are the Fridays, monthlies the last of them
        elif (d + dt.timedelta(days=7)).month != d.month if desk == "GL" else last_in_month[(d.year, d.month)] == d:
            kind = "monthly"
        else:
            kind = "weekly"
        ts = at(d)
        moved = _shifted_from(d, std_weekday) if desk == "IN" else None
        out.append({
            "code": d.isoformat() + (DELTA if delta else ""),
            "label": d.strftime("%d %b %y"),
            "kind": kind,
            "ts": ts,
            "tz": "15:30 IST" if desk == "IN" else "12:00 UTC" if delta else "08:00 UTC",
            "shifted_from": moved.isoformat() if moved else None,
        })
    return out


NSE_OPEN, NSE_PREOPEN = dt.time(9, 15), dt.time(9, 0)
NSE_DAY_MS = 22_500_000      # from the open to the close


def _next_nse_open(d: dt.date) -> int:
    while not is_nse_trading_day(d):
        d += dt.timedelta(days=1)
    return ts_ms(d, NSE_OPEN, IST)


def session(desk: str, kind: str, now: Optional[int] = None) -> dict:
    """Trading-session state by the regular schedule, judged on the server clock.
    NSE/BSE: 09:00 pre-open, 09:15-15:30 IST, Mon-Fri except known holidays."""
    now = now if now is not None else now_ms()
    if desk != "IN":
        if kind == "metal":
            return {"state": "24x7", "label": "24/7 reference",
                    "detail": "Gold is referenced to Bybit's XAUT index, which trades around the clock. "
                              "The over-the-counter gold market itself closes at weekends.",
                    "next_ts": None}
        return {"state": "24x7", "label": "Trades 24/7",
                "detail": "Crypto options and perpetuals trade around the clock.", "next_ts": None}
    t = dt.datetime.fromtimestamp(now / 1000, IST)
    d, tod = t.date(), t.time()
    detail = ("NSE/BSE regular hours: 09:15-15:30 IST, Monday to Friday. Judged by schedule: "
              "exchange holidays other than fixed national holidays may not be reflected.")
    if is_nse_trading_day(d):
        if NSE_PREOPEN <= tod < NSE_OPEN:
            return {"state": "pre_open", "label": "Pre-open", "detail": detail,
                    "next_ts": ts_ms(d, NSE_OPEN, IST)}
        if NSE_OPEN <= tod < NSE_CUTOFF:
            return {"state": "open", "label": "Market open", "detail": detail, "next_ts": nse_ts(d)}
        if tod < NSE_PREOPEN:
            return {"state": "closed", "label": "Market closed", "detail": detail,
                    "next_ts": ts_ms(d, NSE_OPEN, IST)}
    return {"state": "closed", "label": "Market closed", "detail": detail,
            "next_ts": _next_nse_open(d + dt.timedelta(days=1))}


def code_date(code: str) -> dt.date:
    """The date in an expiry code (either kind). Raises ValueError for anything else."""
    return dt.date.fromisoformat(code[:-len(DELTA)] if code.endswith(DELTA) else code)


def code_to_ts(code: str, desk: str) -> Optional[int]:
    """Expiry code -> timestamp. Accepts ISO dates plus legacy codes saved by older versions
    (Delta 'DDMMYY' = 12:00 UTC)."""
    if not isinstance(code, str) or not code.isascii():
        return None
    try:
        if len(code) == 10 and code[5:7].isdigit():  # not the ISO week form, e.g. 2026-W01-1
            return ts_for(desk, dt.date.fromisoformat(code))
        if desk != "IN" and len(code) == 13 and code.endswith(DELTA) and code[5:7].isdigit():
            return ts_ms(code_date(code), DELTA_CUTOFF, UTC)
        if len(code) == 6 and code.isdigit():
            d = dt.date(2000 + int(code[4:]), int(code[2:4]), int(code[:2]))
            return ts_ms(d, dt.time(12, 0), UTC)
    except (ValueError, OverflowError):
        pass
    return None
