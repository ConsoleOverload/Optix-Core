"""SQLite persistence (stdlib only). The file lives in data/paperdesk.db by default."""
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Iterator, Optional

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
    created_at   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS sessions_expires ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS portfolios (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    desk       TEXT NOT NULL,
    state_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    next_expiry INTEGER,               -- earliest expiry (ms) held or on order; NEVER if none
    rev        INTEGER,                -- copy of the state's revision, so a sync check reads no JSON
    watch      TEXT,                   -- what the order engine must check; '' if nothing
    PRIMARY KEY (user_id, desk)
);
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


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(config.DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init() -> None:
    global _ready
    with _init_lock:
        if _ready:
            return
        config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = _connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(portfolios)")}
            for col, kind in (("next_expiry", "INTEGER"), ("rev", "INTEGER"), ("watch", "TEXT")):
                if col not in cols:  # database from an older version: NULL = not worked out yet
                    conn.execute(f"ALTER TABLE portfolios ADD COLUMN {col} {kind}")
            conn.execute("CREATE INDEX IF NOT EXISTS portfolios_next_expiry ON portfolios(next_expiry)")
            conn.execute("CREATE INDEX IF NOT EXISTS portfolios_armed ON portfolios(user_id, desk) "
                         "WHERE watch IS NULL OR watch <> ''")
            conn.commit()
        finally:
            conn.close()
        _ready = True


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    init()
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def now() -> int:
    return int(time.time() * 1000)


# ---------- portfolios ----------
def get_portfolio(user_id: int, desk: str) -> Optional[dict]:
    with tx() as c:
        row = c.execute("SELECT state_json FROM portfolios WHERE user_id=? AND desk=?", (user_id, desk)).fetchone()
    return json.loads(row["state_json"]) if row else None


def put_portfolio(user_id: int, desk: str, state: dict, next_expiry: Optional[int] = None,
                  watch: Optional[str] = None) -> None:
    blob = json.dumps(state, separators=(",", ":"), allow_nan=False)  # NaN/Infinity is not JSON
    with tx() as c:
        c.execute(
            "INSERT INTO portfolios(user_id, desk, state_json, updated_at, next_expiry, rev, watch) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(user_id, desk) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at, "
            "next_expiry=excluded.next_expiry, rev=excluded.rev, watch=excluded.watch",
            (user_id, desk, blob, now(), next_expiry, int(state.get("rev") or 0), watch))


def set_index(user_id: int, desk: str, next_expiry: int, rev: int, watch: str) -> None:
    with tx() as c:
        c.execute("UPDATE portfolios SET next_expiry=?, rev=?, watch=? WHERE user_id=? AND desk=?",
                  (next_expiry, rev, watch, user_id, desk))


def revisions(user_id: int) -> dict:
    """{desk: revision}; None for a desk saved by an older version and not indexed yet."""
    with tx() as c:
        return {r["desk"]: r["rev"] for r in c.execute("SELECT desk, rev FROM portfolios WHERE user_id=?", (user_id,))}


def watched() -> list:
    """(user_id, desk, watch) of every desk with orders, stops or alerts; watch is None if not indexed yet."""
    with tx() as c:
        rows = c.execute("SELECT user_id, desk, watch FROM portfolios WHERE watch IS NULL OR watch <> ''").fetchall()
    return [(r["user_id"], r["desk"], json.loads(r["watch"]) if r["watch"] else None) for r in rows]


def portfolios_due(now_ms: int) -> list:
    """(user_id, desk) of every desk holding something that has expired, or not yet indexed."""
    with tx() as c:
        rows = c.execute("SELECT user_id, desk FROM portfolios WHERE next_expiry IS NULL OR next_expiry <= ?",
                         (now_ms,)).fetchall()
    return [(r["user_id"], r["desk"]) for r in rows]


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
