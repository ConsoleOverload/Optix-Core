"""Can this machine reach the exchanges? Run it on a server before you decide to stay there: NSE is known to
refuse some cloud providers.   python deploy/check_feeds.py"""
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update(PAPERDESK_DB=str(Path(tempfile.mkdtemp()) / "check.db"), WARM_SYMBOLS="", FEATURE_TAPE="0")
from app import brokers, config, db, history, market  # noqa: E402
from app.instruments import resolve  # noqa: E402

db.init()
bad = 0
print("Indian prices:", " then ".join(brokers.names()) or "public feeds (no broker is set up)", "- and nothing else" if config.BROKER_ONLY else "")
for sym in ("NIFTY", "RELIANCE", "BTC", *(["SENSEX"] if brokers.enabled() else [])):
    t = time.perf_counter()
    try:
        ch = market.get_chain(resolve(sym))
        ok, what = ch["live"], ch["source"]
    except market.NoData as e:
        ok, what = False, str(e)[:120]
    bad += not ok
    print(f"{'ok ' if ok else 'NO '} {sym:9} {(time.perf_counter() - t) * 1000:5.0f} ms  {what}")
try:
    t, days = time.perf_counter(), history.sessions(resolve("NIFTY"))
    day = days[-2]
    options = history.Options(resolve("NIFTY"), day, history.underlying(resolve("NIFTY"), day)[0])
    kind = {"trades": "real trades", "daily": "real open and close"}[options.how(options.dates()[0])]
    print(f"ok  Time Machine {(time.perf_counter() - t) * 1000:.0f} ms  {len(days)} NSE sessions back to {days[0]}; option prices of {day}: {kind}")
except Exception as e:  # noqa: BLE001
    bad += 1
    print("NO  Time Machine", str(e)[:120])
print("Every feed works from here." if not bad else "Some exchanges refuse this machine. Those instruments would show model prices, marked as such. Try another region, or run the app at home with a tunnel.")
sys.stdout.flush()
os._exit(bool(bad))
