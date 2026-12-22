"""Can this machine reach the exchanges? Run it on a server before you decide to stay there: NSE is known to
refuse some cloud providers.   python deploy/check_feeds.py"""
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update(PAPERDESK_DB=str(Path(tempfile.mkdtemp()) / "check.db"), WARM_SYMBOLS="", FEATURE_TAPE="0")
from app import db, market  # noqa: E402
from app.instruments import resolve  # noqa: E402

db.init()
bad = 0
for sym, need in (("NIFTY", "NSE"), ("RELIANCE", "NSE"), ("BTC", "Bybit")):
    t = time.perf_counter()
    try:
        ch = market.get_chain(resolve(sym))
        ok, what = ch["live"], ch["source"]
    except market.NoData as e:
        ok, what = False, str(e)[:120]
    bad += not ok
    print(f"{'ok ' if ok else 'NO '} {sym:9} {(time.perf_counter() - t) * 1000:5.0f} ms  {what}")
print("Every feed works from here." if not bad else "Some exchanges refuse this machine. Those instruments would show model prices, marked as such. Try another region, or run the app at home with a tunnel.")
sys.stdout.flush()
os._exit(bool(bad))
