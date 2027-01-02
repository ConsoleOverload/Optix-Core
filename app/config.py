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

# Live prices of NSE and BSE options from your own broker account, tried in the order of BROKERS before NSE's website.
# Only prices are read: nothing here places, changes or even looks at an order. A broker without credentials is skipped.
#   Upstox   UPSTOX_TOKEN: the read-only "Analytics Token", free, made once a year
#   Groww    GROWW_API_KEY with GROWW_TOTP_SECRET (nothing to do each day) or with GROWW_API_SECRET (approve the key
#            each morning), or a daily GROWW_ACCESS_TOKEN. Needs Groww's paid API plan: the free one has no prices
#   Zerodha  KITE_API_KEY and KITE_API_SECRET (sign in each morning at /connect/zerodha), or a daily KITE_ACCESS_TOKEN.
#            Needs the paid Connect plan: the free Personal one has no prices
_secret = lambda name: os.getenv(name, "").strip()
UPSTOX_TOKEN = _secret("UPSTOX_TOKEN")
GROWW_API_KEY, GROWW_API_SECRET = _secret("GROWW_API_KEY"), _secret("GROWW_API_SECRET")
GROWW_TOTP_SECRET, GROWW_ACCESS_TOKEN = _secret("GROWW_TOTP_SECRET"), _secret("GROWW_ACCESS_TOKEN")
KITE_API_KEY, KITE_API_SECRET, KITE_ACCESS_TOKEN = _secret("KITE_API_KEY"), _secret("KITE_API_SECRET"), _secret("KITE_ACCESS_TOKEN")
_CREDENTIALS = ("TWELVE_DATA_KEY", "UPSTOX_TOKEN", "GROWW_API_KEY", "GROWW_API_SECRET", "GROWW_TOTP_SECRET", "GROWW_ACCESS_TOKEN",
                "KITE_API_KEY", "KITE_API_SECRET", "KITE_ACCESS_TOKEN")


def credentials() -> set:
    """Every key and token from the settings, so that they can be kept out of logs and answers."""
    return {v for name in _CREDENTIALS if (v := globals()[name])}


BROKERS = [b.strip().lower() for b in os.getenv("BROKERS", "groww,zerodha,upstox").split(",") if b.strip()]
# 1 = prices of Indian instruments come from the broker or not at all: never from NSE's website, Yahoo or an estimate
BROKER_ONLY = env_bool("BROKER_ONLY", False)
BROKER_TTL = env_num("BROKER_TTL", 1.5, 1, 600)      # seconds a broker's chain is kept while the market is open
# Upstox also sends each price the moment it changes (app/providers/upstox_stream.py). 0 = only ask for whole chains
STREAM = env_bool("FEATURE_STREAM", True)

# Upstox lets everybody read its price history, without a login. The Time Machine uses it, and so do estimates of
# SENSEX options. Upstox allows private use only: set this to 0 on a server that other people use.
OPEN_HISTORY = env_bool("FEATURE_OPEN_HISTORY", True)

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
# with its real quotes. TAPE_SYMBOLS are fetched for it even when nobody is looking; every other NSE or BSE chain
# that somebody looks at is kept on the way. About 1.4 MB a day per expiry. In the evening the trades of the day in the
# same names are saved as well, minute by minute, before the exchange drops the contracts that expired (0.3 MB a day).
TAPE = env_bool("FEATURE_TAPE", True)
TAPE_DB = Path(os.getenv("TAPE_DB", str(DB_PATH.with_name("tape.db"))))
TAPE_SYMBOLS = [s.strip() for s in os.getenv("TAPE_SYMBOLS", "NIFTY,BANKNIFTY,SENSEX").split(",") if s.strip()]
TAPE_DAYS = max(92, env_num("TAPE_DAYS", 180, 1, 3650))      # never less than three months

# How many days back the Time Machine goes.
REPLAY_DAYS = int(max(92, env_num("REPLAY_DAYS", 125, 1, 400)))

# Chains fetched when the server starts, so the first visitor does not wait for them. Empty for none.
WARM_SYMBOLS = [s.strip() for s in os.getenv("WARM_SYMBOLS", "NIFTY,BANKNIFTY,BTC").split(",") if s.strip()]
