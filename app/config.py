"""Runtime configuration. Everything works with zero keys; every value below is optional."""
import math
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "static"


def _env_value(val: str) -> str:
    """The value of one .env line. Quoted: everything between the quotes, # included. Unquoted: up to
    a # that starts the value or follows a space or tab."""
    if val[:1] in ("'", '"') and val.find(val[0], 1) > 0:
        return val[1:val.find(val[0], 1)]
    return re.split(r"(?:^|\s)#", val, maxsplit=1)[0].strip()


def _load_dotenv() -> None:
    """Minimal .env loader (no extra dependency). Real environment variables win."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip().removeprefix("export ").strip(), _env_value(val.strip()))


_load_dotenv()


def env_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def env_num(name: str, default: float, lo: float, hi: float) -> float:
    """A number from the environment. An unusable value stops the server with a clear message, rather
    than breaking logins or a background loop later."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        v = math.nan
    if not lo <= v <= hi:      # also false for NaN
        raise SystemExit(f"Setting {name}={raw!r} is not usable: it must be a number from {lo:g} to {hi:g}.")
    return v


DB_PATH = Path(os.getenv("PAPERDESK_DB", str(ROOT / "data" / "paperdesk.db")))
COOKIE_SECURE = env_bool("COOKIE_SECURE", False)  # set to 1 when served over HTTPS
SESSION_DAYS = int(env_num("SESSION_DAYS", 30, 1, 3650))

# A demo account nobody can sign in to any more (it has no password, and its session has ended) is deleted
# this many days later. 0 keeps them for ever.
DEMO_KEEP_DAYS = env_num("DEMO_KEEP_DAYS", 7, 0, 3650)

# Starting virtual capital per desk (INR desk for NSE/BSE, USD desk for crypto & gold)
START_CAPITAL = {
    "IN": env_num("START_CAPITAL_INR", 1000000, 1, 1e+12),
    "GL": env_num("START_CAPITAL_USD", 10000, 1, 1e+12),
}

# Request limits. An old desk being imported with 5,000 trades is about 2.5 MB of JSON.
MAX_BODY_BYTES = int(env_num("MAX_BODY_BYTES", 64 * 1024, 1024, 1e9))
MAX_STATE_BYTES = int(env_num("MAX_STATE_BYTES", 4 * 1024 * 1024, 65536, 1e9))

# Cache TTLs (seconds)
CHAIN_TTL = env_num("CHAIN_TTL", 8, 1, 600)
SPOT_TTL = env_num("SPOT_TTL", 5, 1, 600)

# Optional free-tier key (not required). If set, Twelve Data is tried for XAU/USD spot first.
TWELVE_DATA_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()

# Optional Groww market data (needs `pip install growwapi` and a Groww Live Data plan). Used only to
# read option chains: SENSEX first, and NSE names when NSE itself is unreachable.
GROWW_API_KEY = os.getenv("GROWW_API_KEY", "").strip()
GROWW_API_SECRET = os.getenv("GROWW_API_SECRET", "").strip()
GROWW_ACCESS_TOKEN = os.getenv("GROWW_ACCESS_TOKEN", "").strip()

# Turn individual upstreams off (e.g. if blocked on your network)
DISABLE_NSE = env_bool("DISABLE_NSE", False)
DISABLE_BINANCE = env_bool("DISABLE_BINANCE", False)

# Closing prices of all options, from the files NSE and BSE publish every evening (about 1.5 MB a day).
# Estimates start from them when a live chain is missing. 0 to do without.
DAILY_CLOSES = env_bool("FEATURE_CLOSES", True)

# Extra NSE holidays (comma separated YYYY-MM-DD). Used only by the offline expiry
# calendar; when NSE is reachable its own expiry list (which already handles holidays) wins.
EXTRA_NSE_HOLIDAYS = [d.strip() for d in os.getenv("EXTRA_NSE_HOLIDAYS", "").split(",") if d.strip()]

SETTLE_LOOP_SECONDS = env_num("SETTLE_LOOP_SECONDS", 30, 5, 3600)
ORDER_LOOP_SECONDS = env_num("ORDER_LOOP_SECONDS", 4, 1, 600)   # stops, targets, limit orders, alerts

# Features that can be switched off by setting the variable to 0.
FEATURES = {
    "replay": env_bool("FEATURE_REPLAY", True),      # Time Machine: practise on past sessions
    "finder": env_bool("FEATURE_FINDER", True),      # Strategy Finder: from a view to an order
    "proof": env_bool("FEATURE_PROOF", True),        # tamper-evident trade ledger, public track record
}

# The tape: option chains kept once a minute during market hours, so that a session can be replayed later
# with its real quotes. TAPE_SYMBOLS are fetched for it even when nobody is looking; every other NSE chain
# that somebody looks at is kept on the way. About 1.4 MB a day per expiry.
TAPE = env_bool("FEATURE_TAPE", True)
TAPE_DB = Path(os.getenv("TAPE_DB", str(DB_PATH.with_name("tape.db"))))
TAPE_SYMBOLS = [s.strip() for s in os.getenv("TAPE_SYMBOLS", "NIFTY,BANKNIFTY").split(",") if s.strip()]
TAPE_DAYS = env_num("TAPE_DAYS", 45, 1, 3650)

# Chains fetched when the server starts, so the first visitor does not wait for them. Empty for none.
WARM_SYMBOLS = [s.strip() for s in os.getenv("WARM_SYMBOLS", "NIFTY,BANKNIFTY,BTC").split(",") if s.strip()]
