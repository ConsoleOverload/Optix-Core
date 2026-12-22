"""SQLite persistence (stdlib only). The file lives in data/paperdesk.db by default.

A desk is stored in parts. `portfolios.state_json` is what it is now (cash, positions, orders): a few
kilobytes, read and rewritten by every command. What only ever grows has its own table with one row per
entry: `journal` (closed trades) and `equity`. So a command costs the same after ten trades or after
ten thousand, and no trade ever has to be dropped.

Connections stay open and are reused, because opening one costs about 200 times as much as a query.
The database carries a version number (PRAGMA user_version); see migrate.py for how it is raised.
"""
import json
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import Callable, Iterable, Iterator, List, Optional, Tuple

from . import config

_init_lock = threading.Lock()
_ready = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    username     TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    pw_hash      TEXT,
    pw_salt      TEXT,
    is_guest     INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL,
    pw_iter       INTEGER,             -- hashing rounds used for pw_hash
    pw_changed_at INTEGER,
    recovery_hash TEXT,                -- one recovery code, hashed; replaced whenever it is used
    totp_secret   TEXT,                -- two-step sign-in key; in use only when totp_on = 1
    totp_on       INTEGER NOT NULL DEFAULT 0,
    totp_step     INTEGER NOT NULL DEFAULT 0   -- last code accepted, so a code works once
);
-- sign-ins and account changes, shown to the account's owner
CREATE TABLE IF NOT EXISTS account_events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ts      INTEGER NOT NULL,
    kind    TEXT NOT NULL,
    ip      TEXT NOT NULL DEFAULT '',
    device  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS account_events_user ON account_events(user_id, id);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    last_seen  INTEGER,
    ip         TEXT NOT NULL DEFAULT '',
    device     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS sessions_expires ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS portfolios (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    desk       TEXT NOT NULL,
    state_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    next_expiry INTEGER,               -- earliest expiry (ms) held or on order; NEVER if none
    rev        INTEGER,                -- the state's revision: compared when storing, and by sync checks
    held       INTEGER,                -- number of open positions
    watch      TEXT,                   -- what the order engine must check; '' if nothing
    PRIMARY KEY (user_id, desk)
);
-- closed trades, numbered 1, 2, 3 ... per desk in the order they closed
CREATE TABLE IF NOT EXISTS journal (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    desk    TEXT NOT NULL,
    seq     INTEGER NOT NULL,
    id      INTEGER NOT NULL,          -- the position's id
    t1      INTEGER NOT NULL,          -- when it closed
    pl      REAL NOT NULL,
    data    TEXT NOT NULL,             -- the whole entry, as JSON
    PRIMARY KEY (user_id, desk, seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS journal_time ON journal(user_id, desk, t1, pl);
CREATE TABLE IF NOT EXISTS equity (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    desk    TEXT NOT NULL,
    t       INTEGER NOT NULL,
    eq      REAL NOT NULL,
    real    REAL NOT NULL,
    upl     REAL NOT NULL,
    PRIMARY KEY (user_id, desk, t)
) WITHOUT ROWID;
-- what moved money on a desk, each entry sealed with a hash over all before it (ledger.py)
CREATE TABLE IF NOT EXISTS ledger (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    desk    TEXT NOT NULL,
    n       INTEGER NOT NULL,
    t       INTEGER NOT NULL,
    data    TEXT NOT NULL,
    hash    TEXT NOT NULL,
    PRIMARY KEY (user_id, desk, n)
) WITHOUT ROWID;
-- public track record pages
CREATE TABLE IF NOT EXISTS proofs (
    user_id    INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    token      TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    detail     INTEGER NOT NULL,       -- 1: the trades themselves are shown too
    created_at INTEGER NOT NULL
);
-- practice sessions (replay.py). Nothing in them ever reaches the tables above.
CREATE TABLE IF NOT EXISTS replays (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    updated_at INTEGER NOT NULL,
    open       INTEGER NOT NULL,       -- 1 while the user is in it
    title      TEXT NOT NULL,          -- JSON: what a list of sessions shows
    data       TEXT NOT NULL           -- JSON: the session
);
CREATE INDEX IF NOT EXISTS replays_user ON replays(user_id, id);
-- one settlement price per underlying per expiry timestamp, so every position on that
-- contract settles at exactly the same price no matter when or where it is processed
CREATE TABLE IF NOT EXISTS settlement_prices (
    symbol     TEXT NOT NULL,
    expiry_ts  INTEGER NOT NULL,
    price      REAL NOT NULL,
    source     TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (symbol, expiry_ts)
);
-- last known good spot per symbol, used as a clearly-flagged stale anchor if all feeds fail
CREATE TABLE IF NOT EXISTS last_prices (
    symbol TEXT PRIMARY KEY,
    price  REAL NOT NULL,
    source TEXT NOT NULL,
    ts     INTEGER NOT NULL
);
"""

NEVER = 2 ** 62  # next_expiry of a desk with nothing that can expire


# ---------- connections ----------
class Pool:
    """Open connections to one database file, most recently used first. A connection is used by one thread
    at a time: it is taken out while in use, and a nested or parallel transaction simply gets another."""

    def __init__(self, path: Callable[[], object], keep: int = 8):
        self.path, self.keep = path, keep
        self._idle: deque = deque()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path()), timeout=10, check_same_thread=False, cached_statements=256)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """A transaction: committed at the end of the block, rolled back if it raises."""
        path, conn = str(self.path()), None
        while conn is None:
            try:
                made_for, conn = self._idle.pop()
            except IndexError:
                conn = self.connect()
                break
            if made_for != path:      # the setting changed (tests do this)
                conn.close()
                conn = None
        try:
            yield conn
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:      # the connection itself is broken: do not keep it
                conn.close()
                raise
            self._give(path, conn)
            raise
        self._give(path, conn)

    def _give(self, path: str, conn: sqlite3.Connection) -> None:
        if len(self._idle) < self.keep:
            self._idle.append((path, conn))
        else:
            conn.close()

    def close(self) -> None:
        while self._idle:
            self._idle.pop()[1].close()


_pool = Pool(lambda: config.DB_PATH)
close = _pool.close


def init() -> None:
    global _ready
    with _init_lock:
        if _ready:
            return
        config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = _pool.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            from . import migrate      # needs the desk rules, which need this module
            migrate.run(conn)
        finally:
            conn.close()
        _ready = True


def tx():
    """`with tx() as c:` is a transaction on the main database."""
    if not _ready:
        init()
    return _pool.tx()


def now() -> int:
    return int(time.time() * 1000)


def dumps(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False)      # NaN/Infinity is not JSON


# ---------- desks ----------
def desk(user_id: int, desk_id: str) -> Optional[str]:
    """The stored state of a desk as JSON text, without its history."""
    with tx() as c:
        row = c.execute("SELECT state_json FROM portfolios WHERE user_id=? AND desk=?", (user_id, desk_id)).fetchone()
    return row[0] if row else None


def commit_desk(user_id: int, desk_id: str, was: Optional[int], state: dict, index: Tuple[int, str, int],
                journal: Iterable[dict] = (), equity: Iterable[dict] = (), todo: Optional[dict] = None, ledger: Iterable[tuple] = ()) -> bool:
    """Store a desk together with what its history gained, all or nothing.

    was: the revision the change was based on (None: a new desk). If the stored desk is at any other
    revision, somebody else changed it first: nothing is stored and the answer is False.
    index: (next expiry, what the engine must watch, open positions).
    todo: {"clear": {"journal", "equity"}, "notes": [(seq, entry)], "thin": True}, applied before adding.
    """
    todo, me = todo or {}, (user_id, desk_id)
    values = (dumps(state), now(), index[0], state["rev"], index[1], index[2], *me)
    with tx() as c:
        if was is None:
            done = c.execute("INSERT INTO portfolios(state_json, updated_at, next_expiry, rev, watch, held, user_id, desk) "
                             "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING", values).rowcount
        else:
            done = c.execute("UPDATE portfolios SET state_json=?, updated_at=?, next_expiry=?, rev=?, watch=?, held=? "
                             "WHERE user_id=? AND desk=? AND rev=?", (*values, was)).rowcount
        if done != 1:
            return False
        for table in todo.get("clear", ()):
            c.execute(f"DELETE FROM {'journal' if table == 'journal' else 'equity'} WHERE user_id=? AND desk=?", me)
        for seq, entry in todo.get("notes", ()):
            c.execute("UPDATE journal SET data=? WHERE user_id=? AND desk=? AND seq=?", (dumps(entry), *me, seq))
        if todo.get("thin"):      # drop every other point of the older half
            c.execute("DELETE FROM equity WHERE user_id=? AND desk=? AND t IN (SELECT t FROM (SELECT t, ROW_NUMBER() OVER (ORDER BY t) AS n, "
                      "COUNT(*) OVER () AS total FROM equity WHERE user_id=? AND desk=?) WHERE n <= total / 2 AND n % 2 = 0)", (*me, *me))
        journal = list(journal)
        if journal:
            first = state["jn"] - len(journal) + 1
            c.executemany("INSERT INTO journal(user_id, desk, seq, id, t1, pl, data) VALUES (?,?,?,?,?,?,?)",
                          [(*me, first + i, int(j.get("id") or 0), int(j.get("t1") or 0), float(j.get("pl") or 0), dumps(j)) for i, j in enumerate(journal)])
        c.executemany("INSERT OR REPLACE INTO equity(user_id, desk, t, eq, real, upl) VALUES (?,?,?,?,?,?)",
                      [(*me, e["t"], e["eq"], e.get("real", 0), e.get("upl", 0)) for e in equity])
        c.executemany("INSERT INTO ledger(user_id, desk, n, t, data, hash) VALUES (?,?,?,?,?,?)", [(*me, *row) for row in ledger])
    return True


def journal_rows(user_id: int, desk_id: str, after: int = 0) -> List[str]:
    """Closed trades numbered above `after`, each as JSON text."""
    with tx() as c:
        return [r[0] for r in c.execute("SELECT data FROM journal WHERE user_id=? AND desk=? AND seq>? ORDER BY seq", (user_id, desk_id, after))]


def journal_find(user_id: int, desk_id: str, trade_id: int, t1: int) -> Optional[Tuple[int, dict]]:
    with tx() as c:
        row = c.execute("SELECT seq, data FROM journal WHERE user_id=? AND desk=? AND t1=? AND id=?", (user_id, desk_id, t1, trade_id)).fetchone()
    return (row["seq"], json.loads(row["data"])) if row else None


def trades_since(user_id: int, desk_id: str, t: int) -> List[dict]:
    """Trades closed at or after t."""
    with tx() as c:
        return [json.loads(r[0]) for r in c.execute("SELECT data FROM journal WHERE user_id=? AND desk=? AND t1>=? ORDER BY t1", (user_id, desk_id, t))]


def closed_since(user_id: int, desk_id: str, t: int) -> float:
    """Total result of the trades closed at or after t."""
    with tx() as c:
        return c.execute("SELECT COALESCE(SUM(pl), 0) FROM journal WHERE user_id=? AND desk=? AND t1>=?", (user_id, desk_id, t)).fetchone()[0]


def equity_rows(user_id: int, desk_id: str, after: int = 0) -> List[str]:
    """Equity points later than `after`, each as JSON text."""
    with tx() as c:
        return [r[0] for r in c.execute("SELECT printf('{\"t\":%d,\"eq\":%.2f,\"real\":%.2f,\"upl\":%.2f}', t, eq, real, upl) FROM equity "
                                        "WHERE user_id=? AND desk=? AND t>? ORDER BY t", (user_id, desk_id, after))]


def add_equity(points: List[tuple]) -> None:
    """[(user, desk, revision it was worked out at, t, equity, realised, unrealised)]: one point for each
    of many desks, in one transaction. A desk that changed meanwhile is left out; the next pass has it."""
    with tx() as c:
        for user_id, desk_id, rev, t, eq, real, upl in points:
            if c.execute("UPDATE portfolios SET rev=rev+1, state_json=json_set(state_json, '$.rev', rev+1, '$.et', ?, '$.en', json_extract(state_json, '$.en')+1) "
                         "WHERE user_id=? AND desk=? AND rev=?", (t, user_id, desk_id, rev)).rowcount:
                c.execute("INSERT OR REPLACE INTO equity(user_id, desk, t, eq, real, upl) VALUES (?,?,?,?,?,?)", (user_id, desk_id, t, eq, real, upl))


def desks_with_positions() -> List[Tuple[int, str, str]]:
    """(user_id, desk, state as JSON text)"""
    with tx() as c:
        return [tuple(r) for r in c.execute("SELECT user_id, desk, state_json FROM portfolios WHERE held > 0")]


def revisions(user_id: int) -> dict:
    """{desk: revision}"""
    with tx() as c:
        return {r[0]: r[1] for r in c.execute("SELECT desk, rev FROM portfolios WHERE user_id=?", (user_id,))}


def watched() -> List[Tuple[int, str, int, str]]:
    """(user_id, desk, revision, watch as JSON text) of every desk with orders, stops or alerts."""
    with tx() as c:
        return [tuple(r) for r in c.execute("SELECT user_id, desk, rev, watch FROM portfolios WHERE watch <> ''")]


def portfolios_due(now_ms: int) -> List[Tuple[int, str]]:
    """(user_id, desk) of every desk holding something that has expired."""
    with tx() as c:
        return [tuple(r) for r in c.execute("SELECT user_id, desk FROM portfolios WHERE next_expiry <= ?", (now_ms,))]


def purge_sessions() -> int:
    """Remove sessions that have run out. They no longer work; this only frees the space."""
    with tx() as c:
        return c.execute("DELETE FROM sessions WHERE expires_at < ?", (now(),)).rowcount


# ---------- prices ----------
def get_settlement(symbol: str, expiry_ts: int) -> Optional[sqlite3.Row]:
    with tx() as c:
        return c.execute("SELECT price, source FROM settlement_prices WHERE symbol=? AND expiry_ts=?",
                         (symbol, expiry_ts)).fetchone()


def put_settlement(symbol: str, expiry_ts: int, price: float, source: str) -> None:
    with tx() as c:
        c.execute("INSERT OR IGNORE INTO settlement_prices VALUES (?,?,?,?,?)",
                  (symbol, expiry_ts, price, source, now()))


def put_last_price(symbol: str, price: float, source: str) -> None:
    with tx() as c:
        c.execute("INSERT INTO last_prices VALUES (?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET "
                  "price=excluded.price, source=excluded.source, ts=excluded.ts", (symbol, price, source, now()))


def get_last_price(symbol: str) -> Optional[sqlite3.Row]:
    with tx() as c:
        return c.execute("SELECT price, source, ts FROM last_prices WHERE symbol=?", (symbol,)).fetchone()
