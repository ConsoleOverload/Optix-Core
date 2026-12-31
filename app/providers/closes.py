"""The daily files NSE and BSE publish every evening ("bhavcopy", UDiFF format): for every option its opening,
highest, lowest and closing price, open interest, and what expiring contracts were settled at. Official, free, without
a login, and kept online for years. They come from other servers than the live option chain.

  latest()    closing prices of the last session: what surface.py works out volatilities from
  listing()   everything about one instrument on one day, for the Time Machine (history.py)
  settled()   the official settlement value of the contracts that expired on a day
None of it is ever shown as a live quote.
"""
import csv
import datetime as dt
import io
import json
import threading
import time
import zipfile
import zlib
from typing import Dict, List, NamedTuple, Optional

from .. import config, db, expiry, net, tape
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
    lots: Dict[str, Dict[dt.date, float]] = {}


class Option(NamedTuple):
    """One option on one day. Prices are 0 if it did not trade. oi in lots, at the end of the day; oi_chg: against the
    day before. prev: the close of the day before."""
    id: int                      # the exchange's contract number
    open: float
    high: float
    low: float
    close: float
    settle: float                # of a contract that expired that day: the final value of the underlying
    oi: float
    oi_chg: float
    volume: float
    prev: float


class Listing(NamedTuple):
    """The options of one instrument that were listed on a day."""
    spot: float                                                # closing value of the underlying
    lots: Dict[dt.date, float]                                 # expiry -> contract size: a new size starts with a new expiry
    exps: Dict[dt.date, Dict[float, Dict[str, Option]]]        # expiry -> strike -> {'C': Option, 'P': Option}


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


def details(text: str, keep: set) -> Dict[str, Listing]:
    """Everything the file says about the options of the symbols in `keep`."""
    out: Dict[str, Listing] = {}
    for r in csv.DictReader(io.StringIO(text)):
        sym, cp = r.get("TckrSymb"), {"CE": "C", "PE": "P"}.get(r.get("OptnTp") or "")
        if sym not in keep or not cp:
            continue
        k, spot, lot = _num(r.get("StrkPric")), _num(r.get("UndrlygPric")), _num(r.get("NewBrdLotQty")) or 1.0
        try:
            exp, num = dt.date.fromisoformat(r.get("FininstrmActlXpryDt") or r.get("XpryDt") or ""), int(r.get("FinInstrmId") or 0)
            chg = float(r.get("ChngInOpnIntrst") or 0)
        except ValueError:
            continue
        if not k or not spot:
            continue
        n = _num(r.get("TtlTradgVol")) / (lot if r.get("Src") == "BSE" else 1)      # BSE counts shares, NSE lots
        px = [_num(r.get(f)) if n else 0.0 for f in ("OpnPric", "HghPric", "LwPric", "ClsPric")]
        b = out.setdefault(sym, Listing(spot, {}, {}))
        b.lots[exp] = lot
        b.exps.setdefault(exp, {}).setdefault(k, {})[cp] = Option(
            num, *px, _num(r.get("SttlmPric")), _num(r.get("OpnIntrst")) / lot, chg / lot, n, _num(r.get("PrvsClsgPric")))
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


def _exchange(inst: Instrument) -> str:
    return "NSE" if inst.nse else "BSE"


def _ours(exchange: str) -> set:
    return {_name(i) for i in ALL if i.desk == "IN" and bool(i.nse) == (exchange == "NSE")}


# ---- one day, kept in the tape's file: a file of the past never changes
_loading = {x: threading.Lock() for x in URLS}
_missing: Dict[tuple, float] = {}      # (exchange, day) -> do not ask again before


def _pack(b: Listing) -> bytes:
    rows = [[e.isoformat(), k, s, *o] for e, ks in b.exps.items() for k, row in ks.items() for s, o in row.items()]
    return zlib.compress(db.dumps({"spot": b.spot, "lots": {e.isoformat(): n for e, n in b.lots.items()}, "rows": rows}).encode(), 6)


def _unpack(data: bytes) -> Listing:
    d, exps = json.loads(zlib.decompress(data)), {}
    for e, k, s, *o in d["rows"]:
        exps.setdefault(dt.date.fromisoformat(e), {}).setdefault(k, {})[s] = Option(*o)
    return Listing(d["spot"], {dt.date.fromisoformat(e): n for e, n in d["lots"].items()}, exps)


def _keep(exchange: str, day: dt.date, books: Dict[str, Listing]) -> None:
    rows = [(sym, day.isoformat(), exchange, _pack(b)) for sym, b in books.items()]
    with tape.tx() as c:
        c.executemany("INSERT OR REPLACE INTO files(sym, day, src, data) VALUES (?,?,?,?)", rows)


def _kept(sym: str, day: dt.date) -> Optional[Listing]:
    with tape.tx() as c:
        r = c.execute("SELECT data FROM files WHERE sym=? AND day=?", (sym, day.isoformat())).fetchone()
    return _unpack(r["data"]) if r else None


def listing(inst: Instrument, day: dt.date) -> Optional[Listing]:
    """Every option of an instrument on a day that is over, or None: a holiday, or the file is not out yet."""
    if inst.desk != "IN" or not config.DAILY_CLOSES:
        return None
    sym, x = _name(inst), _exchange(inst)
    got = _kept(sym, day)
    if got or (x == "NSE" and config.DISABLE_NSE):
        return got
    with _loading[x]:      # one file holds every instrument: whoever comes second finds it stored
        got = _kept(sym, day)
        if got or time.time() < _missing.get((x, day), 0):
            return got
        text = _download(x, day)
        if not text:
            _missing[x, day] = time.time() + 300
            return None
        _keep(x, day, details(text, _ours(x)))
    return _kept(sym, day)


def settled(inst: Instrument, day: dt.date) -> Optional[float]:
    """What the exchange settled the contracts of an instrument at that expired on that day: the value of the underlying
    over the last half hour of share trading. Published in the evening."""
    now = dt.datetime.fromtimestamp(expiry.now_ms() / 1000, expiry.IST)
    if day > now.date() or (day == now.date() and now.time() < OUT_BY):
        return None
    b = listing(inst, day)
    values = [o.settle for row in (b.exps.get(day) or {}).values() for o in row.values()] if b else []
    v = max(set(values), key=values.count) if values else None      # the same number in every row
    return v if v and abs(v / b.spot - 1) < 0.1 else None


def latest(exchange: str) -> Optional[Day]:
    """The newest daily file, kept for some hours. None when it cannot be had."""
    if not config.DAILY_CLOSES or (exchange == "NSE" and config.DISABLE_NSE):
        return None

    def fetch():
        now = dt.datetime.now(expiry.IST)
        day = now.date() if now.time() >= OUT_BY else now.date() - dt.timedelta(days=1)
        for _ in range(4):      # an exchange holiday, or a file that is late: the one before
            day = expiry.prev_trading_day(day)
            text = _download(exchange, day)
            books = parse(text, _ours(exchange)) if text else None
            if books:
                full = details(text, _ours(exchange))
                try:
                    _keep(exchange, day, full)      # so that the Time Machine need not fetch it again
                except Exception:  # noqa: BLE001 - only ever a help
                    pass
                return Day(day, books, {sym: b.lots for sym, b in full.items()})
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


def lot(inst: Instrument, day: dt.date) -> Optional[float]:
    """Contract size of an expiry by the newest file, if that is at hand: it is not fetched just for this."""
    hit = CACHE.peek(("closes", _exchange(inst))) if inst.desk == "IN" else None
    lots = hit[1].lots.get(_name(inst)) if hit else None
    return (lots.get(day) or lots[max(lots)]) if lots else None
