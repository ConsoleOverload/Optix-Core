"""What the tests share. Import it before anything from the app: it points the app at a throw-away
database and keeps it off the network."""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("PAPERDESK_DB", str(Path(tempfile.mkdtemp()) / "test.db"))
os.environ.update(WARM_SYMBOLS="", FEATURE_TAPE="0", FEATURE_CLOSES="0", FEATURE_OPEN_HISTORY="0", FEATURE_STREAM="0", BROKER_ONLY="0",
                  **{k: "" for k in ("UPSTOX_TOKEN", "GROWW_API_KEY", "GROWW_ACCESS_TOKEN", "KITE_API_KEY", "TWELVE_DATA_API_KEY")})

from app import db, portfolio  # noqa: E402


def stored(uid, dk):
    """A desk as it is in the database, history included. Unlike portfolio.load this settles nothing."""
    st = portfolio._open(uid, dk)
    if st is not None:
        st["journal"] = [json.loads(x) for x in db.journal_rows(uid, dk)]
        st["equity"] = [json.loads(x) for x in db.equity_rows(uid, dk)]
    return st


def put(uid, dk, **fields):
    """Fill an unused desk, checked like an imported one. Returns what was stored."""
    if portfolio._open(uid, dk) is None:
        portfolio._store(uid, dk, portfolio.fresh_state(dk), None)
    new = portfolio.validate(dk, {**portfolio.fresh_state(dk), **fields})
    kept = ("rev", "jn", "en", "et", "jv", "ev")
    portfolio.update(uid, dk, lambda st: st.update({k: v for k, v in new.items() if k not in kept}) or [{"kind": "test"}])
    return stored(uid, dk)
