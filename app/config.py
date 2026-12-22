"""Runtime configuration. Everything works with zero keys; every value below is optional."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "static"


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
        val = val.strip()
        val = "" if val.startswith("#") else val.split(" #")[0].strip()  # drop inline comments
        os.environ.setdefault(key.strip(), val.strip('"').strip("'"))


_load_dotenv()


def env_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


DB_PATH = Path(os.getenv("PAPERDESK_DB", str(ROOT / "data" / "paperdesk.db")))
COOKIE_SECURE = env_bool("COOKIE_SECURE", False)  # set to 1 when served over HTTPS
SESSION_DAYS = int(os.getenv("SESSION_DAYS", "30"))

# Starting virtual capital per desk (INR desk for NSE/BSE, USD desk for crypto & gold)
START_CAPITAL = {
    "IN": float(os.getenv("START_CAPITAL_INR", "1000000")),
    "GL": float(os.getenv("START_CAPITAL_USD", "10000")),
}

# Request limits. A desk with a full 5,000-trade journal is about 2.5 MB of JSON.
MAX_BODY_BYTES = int(os.getenv("MAX_BODY_BYTES", str(64 * 1024)))
MAX_STATE_BYTES = int(os.getenv("MAX_STATE_BYTES", str(4 * 1024 * 1024)))

# Cache TTLs (seconds)
CHAIN_TTL = float(os.getenv("CHAIN_TTL", "8"))
SPOT_TTL = float(os.getenv("SPOT_TTL", "5"))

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

# Extra NSE holidays (comma separated YYYY-MM-DD). Used only by the offline expiry
# calendar; when NSE is reachable its own expiry list (which already handles holidays) wins.
EXTRA_NSE_HOLIDAYS = [d.strip() for d in os.getenv("EXTRA_NSE_HOLIDAYS", "").split(",") if d.strip()]

SETTLE_LOOP_SECONDS = float(os.getenv("SETTLE_LOOP_SECONDS", "30"))
ORDER_LOOP_SECONDS = float(os.getenv("ORDER_LOOP_SECONDS", "4"))   # stops, targets, limit orders, alerts
