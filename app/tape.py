"""The tape: option chains as the exchange published them, kept so that a past session can be replayed with
its real quotes (replay.py). At most one snapshot a minute per expiry, of the strikes around spot.

During market hours every NSE chain somebody looks at is kept on the way, which costs no extra request;
the server also asks for TAPE_SYMBOLS once a minute itself. The tape is a file of its own (data/tape.db).
It holds nothing about users and can be deleted at any time.
"""
import datetime as dt
import json
import logging
import threading
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, NamedTuple, Optional, Tuple

from . import config, db, expiry
from .instruments import Instrument, resolve

log = logging.getLogger("paperdesk.tape")

FIELDS = ("mark", "ltp", "bid", "ask", "iv", "oi", "oi_chg", "volume", "chg_pct", "delta", "gamma", "theta", "vega")
SIDE = 30              # strikes kept on each side of spot
EXPIRIES = 2           # of each TAPE_SYMBOLS entry
SCHEMA = """
CREATE TABLE IF NOT EXISTS snaps (
    sym  TEXT NOT NULL, exp TEXT NOT NULL,
    t    INTEGER NOT NULL,              -- the exchange's time of the data, ms
    day  TEXT NOT NULL,                 -- trading day (IST for NSE and BSE, UTC otherwise)
    spot REAL NOT NULL, lot REAL NOT NULL,
    oi   TEXT,                          -- open interest summary of the whole expiry, as JSON
    data BLOB NOT NULL,                 -- zlib(JSON {f: fields, k: strikes, C: rows, P: rows})
    UNIQUE (sym, exp, t)
);
CREATE INDEX IF NOT EXISTS snaps_day ON snaps(sym, day, t);
"""

_pool = db.Pool(lambda: config.TAPE_DB, keep=3)
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tape")
_last: Dict[Tuple[str, str], int] = {}      # newest minute kept of each expiry
_ready: set = set()
_lock = threading.Lock()


def _tx():
    path = str(config.TAPE_DB)
    if path not in _ready:
        with _lock:
            config.TAPE_DB.parent.mkdir(parents=True, exist_ok=True)
            with _pool.tx() as c:
                c.execute("PRAGMA journal_mode = WAL")
                c.executescript(SCHEMA)
            _ready.add(path)
    return _pool.tx()


def pack(rows: Dict[float, dict], spot: float) -> bytes:
    ks = sorted(rows)
    i = min(range(len(ks)), key=lambda j: abs(ks[j] - spot))
    ks = ks[max(0, i - SIDE): i + SIDE + 1]
    used = [f for f in FIELDS if any((rows[k].get(s) or {}).get(f) is not None for k in ks for s in "CP")]
    side = lambda s: [[q.get(f) for f in used] if (q := rows[k].get(s)) else None for k in ks]
    return zlib.compress(db.dumps({"f": used, "k": ks, "C": side("C"), "P": side("P")}).encode(), 6)


def unpack(data: bytes) -> Dict[float, dict]:
    d = json.loads(zlib.decompress(data))
    return {k: {s: dict(zip(d["f"], q)) for s, q in (("C", d["C"][i]), ("P", d["P"][i])) if q} for i, k in enumerate(d["k"])}


def offer(inst: Instrument, code: str, t: Optional[int], spot: float, rows: Dict[float, dict], lot: float, oi: Optional[dict]) -> None:
    """Keep this chain if it is the first of its minute. Called for every fresh chain, so it must be quick:
    the writing is done by another thread."""
    if not config.TAPE or not t or _last.get((inst.sym, code), 0) >= t // 60_000:
        return
    when = dt.datetime.fromtimestamp(t / 1000, expiry.IST if inst.desk == "IN" else expiry.UTC)
    if inst.desk == "IN" and not (expiry.is_nse_trading_day(when.date()) and expiry.NSE_OPEN <= when.time() <= expiry.NSE_CUTOFF):
        return
    if inst.desk != "IN" and inst.sym not in config.TAPE_SYMBOLS:      # trades day and night: only when asked for
        return
    _last[inst.sym, code] = t // 60_000
    _writer.submit(_write, (inst.sym, code, t, when.date().isoformat(), spot, lot, db.dumps(oi) if oi else None), rows)


def _write(head: tuple, rows: Dict[float, dict]) -> None:
    try:
        with _tx() as c:
            c.execute("INSERT OR IGNORE INTO snaps(sym, exp, t, day, spot, lot, oi, data) VALUES (?,?,?,?,?,?,?,?)", (*head, pack(rows, head[4])))
    except Exception as e:  # noqa: BLE001 - recording must never disturb the app
        log.warning("could not record %s %s: %s", head[0], head[1], e)


def record_once() -> int:
    """Once a minute: fetch what TAPE_SYMBOLS asks for (the chain is kept on its way through market.py)."""
    from . import market      # which imports this module
    if not config.TAPE:
        return 0
    for inst in filter(None, map(resolve, config.TAPE_SYMBOLS)):
        if inst.desk == "IN" and expiry.session("IN", inst.kind)["state"] != "open":
            continue
        try:
            codes = [e["code"] for e in market.get_chain(inst, None, 5)["expiries"][1:EXPIRIES]]
            for code in codes:
                market.get_chain(inst, code, 5)
        except Exception as e:  # noqa: BLE001 - try again in a minute
            log.info("nothing recorded for %s: %s", inst.sym, e)
    return 0


def purge() -> int:
    if not config.TAPE_DB.exists():
        return 0
    old = (dt.datetime.now(expiry.IST).date() - dt.timedelta(days=int(config.TAPE_DAYS))).isoformat()
    with _tx() as c:
        return c.execute("DELETE FROM snaps WHERE day < ?", (old,)).rowcount


# ------------------------------------------------------------------ reading
class Snap(NamedTuple):
    t: int
    spot: float
    lot: float
    oi: Optional[dict]
    rows: Dict[float, dict]


def days(sym: str, least: int = 30) -> List[str]:
    """Days with at least `least` recorded minutes of one expiry."""
    if not config.TAPE_DB.exists():
        return []
    with _tx() as c:
        return [r[0] for r in c.execute("SELECT DISTINCT day FROM snaps WHERE sym=? GROUP BY day, exp HAVING COUNT(*) >= ?", (sym, least))]


def path(sym: str, day: str) -> Tuple[List[Tuple[int, float]], List[str]]:
    """([(time, spot)], [expiry codes]) recorded on a day. Expiries seen only in passing are left out."""
    with _tx() as c:
        rows = c.execute("SELECT t, spot, exp FROM snaps WHERE sym=? AND day=? ORDER BY t", (sym, day)).fetchall()
    n = Counter(r["exp"] for r in rows)
    return [(r["t"], r["spot"]) for r in rows], sorted(k for k, v in n.items() if v >= 10)


def latest(sym: str, code: str) -> Optional[Snap]:
    """The newest snapshot of an expiry, whatever its day."""
    if not config.TAPE_DB.exists():
        return None
    try:
        with _tx() as c:
            r = c.execute("SELECT * FROM snaps WHERE sym=? AND exp=? ORDER BY t DESC LIMIT 1", (sym, code)).fetchone()
        return Snap(r["t"], r["spot"], r["lot"], None, unpack(r["data"])) if r else None
    except Exception as e:  # noqa: BLE001 - only ever a help
        log.warning("could not read the tape for %s: %s", sym, e)
        return None


def at(sym: str, code: str, day: str, t: int) -> Optional[Snap]:
    """The last snapshot of an expiry taken by time t on that day."""
    with _tx() as c:
        r = c.execute("SELECT * FROM snaps WHERE sym=? AND exp=? AND t<=? AND day=? ORDER BY t DESC LIMIT 1", (sym, code, t, day)).fetchone()
    return Snap(r["t"], r["spot"], r["lot"], json.loads(r["oi"]) if r["oi"] else None, unpack(r["data"])) if r else None
