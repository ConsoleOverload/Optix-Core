"""Closing prices of every listed option, from the daily files NSE and BSE publish after the market closes
("bhavcopy", UDiFF format). They come from other servers than the live option chain, so they are at hand
when the live chain is not, and they are the only free source of real SENSEX option prices.

They are never shown as quotes. surface.py works out volatilities from them, which is a far better start for
an estimate than a guess made from the underlying's own history.
"""
import csv
import datetime as dt
import io
import zipfile
from typing import Dict, List, NamedTuple, Optional

from .. import config, expiry, net
from ..instruments import ALL, Instrument
from ..net import CACHE, UpstreamError, breaker

URLS = {
    "NSE": "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{day}_F_0000.csv.zip",
    "BSE": "https://www.bseindia.com/download/BhavCopy/Derivative/BhavCopy_BSE_FO_0_0_0_{day}_F_0000.CSV",
}
OUT_BY = dt.time(16, 30)        # today's file is not worth asking for before this
MAX_BYTES = 60_000_000
_br = {x: breaker(f"{x.lower()}-closes", threshold=2, cooldown=600) for x in URLS}


class Book(NamedTuple):
    spot: float
    exps: Dict[dt.date, Dict[float, Dict[str, float]]]      # expiry -> strike -> {'C': close, 'P': close}


class Day(NamedTuple):
    day: dt.date
    books: Dict[str, Book]


def _num(x) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    return v if 0 < v < 1e12 else 0.0


def parse(text: str, keep: set) -> Dict[str, Book]:
    """The options of the symbols in `keep`. An option that did not trade that day has only the exchange's
    settlement price; one that did has a close."""
    out: Dict[str, Book] = {}
    for r in csv.DictReader(io.StringIO(text)):
        sym, cp = r.get("TckrSymb"), {"CE": "C", "PE": "P"}.get(r.get("OptnTp") or "")
        if sym not in keep or not cp:
            continue
        k, spot = _num(r.get("StrkPric")), _num(r.get("UndrlygPric"))
        px = _num(r.get("ClsPric")) if _num(r.get("TtlTradgVol")) else _num(r.get("SttlmPric"))
        try:
            day = dt.date.fromisoformat(r.get("FininstrmActlXpryDt") or r.get("XpryDt") or "")
        except ValueError:
            continue
        if k and spot and px:
            out.setdefault(sym, Book(spot, {})).exps.setdefault(day, {}).setdefault(k, {})[cp] = px
    return out


def _download(exchange: str, day: dt.date) -> Optional[str]:
    """The file's text, or None when there is none for that day."""
    def go():
        r = net.get(URLS[exchange].format(day=day.strftime("%Y%m%d")), timeout=(4, 12))
        if r.status_code == 404:
            return None
        r.raise_for_status()
        if not r.content.startswith(b"PK"):
            return r.text if r.text.startswith("TradDt") else None      # a web page: no file for that day
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            f = z.infolist()[0]
            if f.file_size > MAX_BYTES:
                raise UpstreamError(f"{exchange}: daily file is too large")
            return z.read(f).decode("utf-8", "replace")
    return _br[exchange].call(go)


def _name(inst: Instrument) -> str:
    return inst.nse or inst.sym


def latest(exchange: str) -> Optional[Day]:
    """The newest daily file, kept for some hours. None when it cannot be had."""
    if not config.DAILY_CLOSES or (exchange == "NSE" and config.DISABLE_NSE):
        return None

    def fetch():
        now = dt.datetime.now(expiry.IST)
        day = now.date() if now.time() >= OUT_BY else now.date() - dt.timedelta(days=1)
        keep = {_name(i) for i in ALL if i.desk == "IN" and bool(i.nse) == (exchange == "NSE")}
        for _ in range(4):      # an exchange holiday, or a file that is late: the one before
            day = expiry.prev_trading_day(day)
            text = _download(exchange, day)
            books = parse(text, keep) if text else None
            if books:
                return Day(day, books)
            day -= dt.timedelta(days=1)
        raise UpstreamError(f"{exchange}: no daily file found")
    try:
        return CACHE.get(("closes", exchange), 2 * 3600, fetch, stale_ttl=5 * 86_400)[0]
    except Exception:  # noqa: BLE001 - only ever a help
        return None


def book(inst: Instrument) -> Optional[tuple]:
    """(day, Book) for an instrument traded on NSE or BSE."""
    d = latest("NSE" if inst.nse else "BSE") if inst.desk == "IN" else None
    b = d.books.get(_name(inst)) if d else None
    return (d.day, b) if b else None


def expiries(inst: Instrument) -> List[dt.date]:
    """Expiry dates that were listed on the day of the file: exact, holidays included."""
    b = book(inst)
    return sorted(b[1].exps) if b else []
