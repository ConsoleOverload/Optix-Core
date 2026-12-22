"""Bringing a database up to date, once, when the server starts.

The version is kept in the file itself (PRAGMA user_version). Each step runs in one transaction, so it
happens completely or not at all. Before the first step that rewrites anything, the database is copied to
<name>-before-v<N>.db next to it: to go back, stop the server and put that copy in its place.

  0 -> 1  Trade and equity history move out of each desk's JSON into the tables `journal` and `equity`.
          Desks saved by any older version get the fields they lack, and their index columns.
"""
import json
import logging
import sqlite3
from pathlib import Path

from . import db

log = logging.getLogger("paperdesk.migrate")

VERSION = 1

# columns added to tables that already existed in earlier versions
COLUMNS = {
    "portfolios": {"next_expiry": "INTEGER", "rev": "INTEGER", "watch": "TEXT", "held": "INTEGER"},
    "users": {"pw_iter": "INTEGER", "pw_changed_at": "INTEGER", "recovery_hash": "TEXT", "totp_secret": "TEXT",
              "totp_on": "INTEGER NOT NULL DEFAULT 0", "totp_step": "INTEGER NOT NULL DEFAULT 0"},
    "sessions": {"last_seen": "INTEGER", "ip": "TEXT NOT NULL DEFAULT ''", "device": "TEXT NOT NULL DEFAULT ''"},
}


def run(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > VERSION:
        raise SystemExit("This database was used by a newer version of Paper Desk. Update the app, or restore an older copy of the database.")
    conn.executescript(db.SCHEMA)
    for table, columns in COLUMNS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, kind in columns.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    conn.execute("CREATE INDEX IF NOT EXISTS portfolios_next_expiry ON portfolios(next_expiry)")
    conn.execute("DROP INDEX IF EXISTS portfolios_armed")
    conn.execute("CREATE INDEX IF NOT EXISTS portfolios_watched ON portfolios(user_id, desk) WHERE watch <> ''")
    conn.execute("CREATE INDEX IF NOT EXISTS portfolios_held ON portfolios(user_id, desk) WHERE held > 0")
    conn.commit()
    if version < 1:
        if conn.execute("SELECT 1 FROM portfolios LIMIT 1").fetchone():
            _backup(conn, 1)
            n = _split_history(conn)
            log.info("database upgraded to version 1: %d desk(s)", n)
        conn.execute("PRAGMA user_version = 1")
        conn.commit()


def _backup(conn: sqlite3.Connection, version: int) -> None:
    here = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    copy = here.with_name(f"{here.stem}-before-v{version}{here.suffix}")
    if copy.exists():      # an earlier attempt already kept the original
        return
    out = sqlite3.connect(copy)
    try:
        conn.backup(out)
    finally:
        out.close()
    log.info("database copied to %s before upgrading it", copy.name)


def _split_history(conn: sqlite3.Connection) -> int:
    from . import portfolio      # imports db, which starts this
    conn.execute("BEGIN IMMEDIATE")
    n = 0
    try:
        rows = conn.execute("SELECT user_id, desk, state_json FROM portfolios WHERE user_id IN (SELECT id FROM users)").fetchall()
        for user_id, desk, text in rows:
            st = upgrade(desk, json.loads(text))
            journal, equity = st.pop("journal"), {e["t"]: e for e in st.pop("equity")}
            st.update(jn=len(journal), en=len(equity), et=max(equity, default=0))
            conn.executemany("INSERT OR REPLACE INTO journal(user_id, desk, seq, id, t1, pl, data) VALUES (?,?,?,?,?,?,?)",
                             [(user_id, desk, i, int(j.get("id") or 0), int(j.get("t1") or 0), float(j.get("pl") or 0), db.dumps(j))
                              for i, j in enumerate(journal, 1)])
            conn.executemany("INSERT OR REPLACE INTO equity(user_id, desk, t, eq, real, upl) VALUES (?,?,?,?,?,?)",
                             [(user_id, desk, e["t"], e["eq"], e.get("real", 0), e.get("upl", 0)) for e in equity.values()])
            due, watch, held = portfolio.index(desk, st)
            conn.execute("UPDATE portfolios SET state_json=?, next_expiry=?, rev=?, watch=?, held=? WHERE user_id=? AND desk=?",
                         (db.dumps(st), due, st["rev"], watch, held, user_id, desk))
            n += 1
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return n


def upgrade(desk: str, st: dict) -> dict:
    """A desk stored by any earlier version, with every field of a current one. Records are checked;
    should one not pass, the desk is still returned with everything in it."""
    from . import portfolio
    try:
        out = portfolio.validate(desk, st)
    except portfolio.StateError as e:
        log.warning("stored %s desk kept as it is: %s", desk, e)
        out = {k: st.get(k) if _fits(st.get(k), v) else v for k, v in portfolio.fresh_state(desk).items()}
        for key, need in (("pos", ("u", "c", "q", "e")), ("pendingOrders", ("u", "c", "q", "targetPx")), ("alerts", ("kind", "level"))):
            out[key] = [x for x in out[key] if isinstance(x, dict) and all(k in x for k in need)]
        out["journal"] = [x for x in out["journal"] if isinstance(x, dict)]
        out["equity"] = portfolio._equity_points(out["equity"])
    for k in ("keys", "imported"):
        if st.get(k):
            out[k] = st[k]
    return out


def _fits(value, like) -> bool:
    return isinstance(value, type(like)) or (isinstance(like, float) and isinstance(value, int) and not isinstance(value, bool))
