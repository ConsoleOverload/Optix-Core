"""Instrument registry: Indian indices, Nifty 50 constituents and global assets.

Lot sizes here are fallbacks only. At runtime the official NSE file
(fo_mktlots.csv) overrides them for every NSE symbol it lists, see providers/nse.py.
Nifty 50 membership changes at the semi-annual rebalance: edit NIFTY50 below if needed.
"""
from dataclasses import dataclass, asdict, field
from typing import Optional


@dataclass
class Instrument:
    sym: str                 # our id, e.g. "NIFTY", "RELIANCE", "SOL"
    name: str
    group: str               # "Indices" | "Global" | "Nifty 50"
    desk: str                # "IN" (INR) | "GL" (USD)
    currency: str            # "INR" | "USD"
    kind: str                # "index" | "stock" | "crypto" | "metal"
    lot: float
    step: float              # strike step used for synthetic chains (0 = auto from price)
    yahoo: Optional[str] = None
    nse: Optional[str] = None        # NSE F&O symbol (None = not on NSE, e.g. SENSEX)
    nse_type: str = "Equity"         # "Indices" | "Equity" (option-chain-v3 'type' param)
    calendar: str = "nse_monthly"    # expiry calendar used when no live expiry list exists
    tv: str = ""                     # TradingView symbol for the chart
    perp: Optional[str] = None       # Bybit linear perp symbol (enables futures ticket)
    perp_alt: Optional[str] = None   # the same perp on Delta India, used when Bybit is down
    aliases: list = field(default_factory=list)
    charts: list = field(default_factory=list)  # other TradingView charts to offer: [symbol, label]

    def public(self) -> dict:
        d = asdict(self)
        d.pop("aliases", None)
        d["has_perp"] = bool(self.perp)
        return d


INDICES = [
    Instrument("NIFTY", "Nifty 50", "Indices", "IN", "INR", "index", 65, 50, "^NSEI", "NIFTY", "Indices",
               "nse_nifty", "NSE:NIFTY", aliases=["NIFTY 50", "NIFTY50"],
               charts=[["NSEIX:NIFTY1!", "Gift Nifty futures"], ["BSE:NIFTYBEES", "Nifty ETF (BSE)"]]),
    Instrument("BANKNIFTY", "Nifty Bank", "Indices", "IN", "INR", "index", 30, 100, "^NSEBANK", "BANKNIFTY",
               "Indices", "nse_monthly", "NSE:BANKNIFTY", aliases=["BANK NIFTY"],
               charts=[["NSEIX:BANKNIFTY1!", "Gift Bank Nifty futures"], ["BSE:BANKBEES", "Bank ETF (BSE)"]]),
    Instrument("FINNIFTY", "Nifty Financial Services", "Indices", "IN", "INR", "index", 60, 50,
               "NIFTY_FIN_SERVICE.NS", "FINNIFTY", "Indices", "nse_monthly", "NSE:CNXFINANCE",
               aliases=["FIN NIFTY"]),
    Instrument("SENSEX", "BSE Sensex", "Indices", "IN", "INR", "index", 20, 100, "^BSESN", None, "Indices",
               "bse_sensex", "BSE:SENSEX", charts=[["BSE:BANKEX", "BSE Bankex"], ["BSE:SENSEXBEES", "Sensex ETF"]]),
]

GLOBAL = [
    Instrument("SOL", "Solana / USD", "Global", "GL", "USD", "crypto", 1, 0, "SOL-USD", calendar="crypto",
               tv="BYBIT:SOLUSDT", perp="SOLUSDT", perp_alt="SOLUSD", aliases=["SOLANA", "SOLUSD"],
               charts=[["BINANCE:SOLUSDT", "Binance SOL/USDT"], ["COINBASE:SOLUSD", "Coinbase SOL/USD"]]),
    Instrument("XAUUSD", "Gold spot / USD (per troy oz)", "Global", "GL", "USD", "metal", 1, 25, "GC=F",
               calendar="gold", tv="OANDA:XAUUSD", perp="XAUTUSDT", perp_alt="XAUTUSD", aliases=["GOLD", "XAU"],
               charts=[["TVC:GOLD", "Gold spot (TVC)"], ["COMEX:GC1!", "Gold futures"]]),
    Instrument("BTC", "Bitcoin / USD", "Global", "GL", "USD", "crypto", 0.01, 0, "BTC-USD", calendar="crypto",
               tv="BYBIT:BTCUSDT", perp="BTCUSDT", perp_alt="BTCUSD", aliases=["BITCOIN"],
               charts=[["COINBASE:BTCUSD", "Coinbase BTC/USD"], ["INDEX:BTCUSD", "BTC index"]]),
    Instrument("ETH", "Ethereum / USD", "Global", "GL", "USD", "crypto", 0.1, 0, "ETH-USD", calendar="crypto",
               tv="BYBIT:ETHUSDT", perp="ETHUSDT", perp_alt="ETHUSD", aliases=["ETHEREUM"],
               charts=[["COINBASE:ETHUSD", "Coinbase ETH/USD"], ["BINANCE:ETHUSDT", "Binance ETH/USDT"]]),
]

# (NSE symbol, company name, fallback lot size)
NIFTY50 = [
    ("ADANIENT", "Adani Enterprises", 300), ("ADANIPORTS", "Adani Ports & SEZ", 475),
    ("APOLLOHOSP", "Apollo Hospitals", 125), ("ASIANPAINT", "Asian Paints", 250),
    ("AXISBANK", "Axis Bank", 625), ("BAJAJ-AUTO", "Bajaj Auto", 75),
    ("BAJFINANCE", "Bajaj Finance", 750), ("BAJAJFINSV", "Bajaj Finserv", 250),
    ("BEL", "Bharat Electronics", 1425), ("BHARTIARTL", "Bharti Airtel", 475),
    ("CIPLA", "Cipla", 375), ("COALINDIA", "Coal India", 1350),
    ("DRREDDY", "Dr. Reddy's Laboratories", 625), ("EICHERMOT", "Eicher Motors", 175),
    ("ETERNAL", "Eternal (Zomato)", 2425), ("GRASIM", "Grasim Industries", 250),
    ("HCLTECH", "HCL Technologies", 350), ("HDFCBANK", "HDFC Bank", 550),
    ("HDFCLIFE", "HDFC Life Insurance", 1100), ("HINDALCO", "Hindalco Industries", 1400),
    ("HINDUNILVR", "Hindustan Unilever", 300), ("ICICIBANK", "ICICI Bank", 700),
    ("INDIGO", "InterGlobe Aviation", 150), ("INFY", "Infosys", 400),
    ("ITC", "ITC", 1600), ("JIOFIN", "Jio Financial Services", 2350),
    ("JSWSTEEL", "JSW Steel", 675), ("KOTAKBANK", "Kotak Mahindra Bank", 400),
    ("LT", "Larsen & Toubro", 175), ("M&M", "Mahindra & Mahindra", 200),
    ("MARUTI", "Maruti Suzuki", 50), ("MAXHEALTH", "Max Healthcare", 525),
    ("NESTLEIND", "Nestle India", 500), ("NTPC", "NTPC", 1500),
    ("ONGC", "ONGC", 2250), ("POWERGRID", "Power Grid Corp", 1900),
    ("RELIANCE", "Reliance Industries", 500), ("SBILIFE", "SBI Life Insurance", 375),
    ("SBIN", "State Bank of India", 750), ("SHRIRAMFIN", "Shriram Finance", 825),
    ("SUNPHARMA", "Sun Pharmaceutical", 350), ("TATACONSUM", "Tata Consumer Products", 550),
    ("TMPV", "Tata Motors Passenger Vehicles", 1600), ("TATASTEEL", "Tata Steel", 5500),
    ("TCS", "Tata Consultancy Services", 175), ("TECHM", "Tech Mahindra", 600),
    ("TITAN", "Titan Company", 175), ("TRENT", "Trent", 100),
    ("ULTRACEMCO", "UltraTech Cement", 50), ("WIPRO", "Wipro", 3000),
]

STOCKS = [
    Instrument(s, n, "Nifty 50", "IN", "INR", "stock", lot, 0, f"{s}.NS", s, "Equity", "nse_monthly",
               f"NSE:{s.replace('&', '_').replace('-', '_')}",
               aliases=[f"{s}.NS"], charts=[[f"BSE:{s.replace('&', '_').replace('-', '_')}", f"{s} on BSE"]])
    for s, n, lot in NIFTY50
]

ALL = INDICES + GLOBAL + STOCKS
BY_SYM = {i.sym: i for i in ALL}
_ALIAS = {}
for _i in ALL:
    _ALIAS[_i.sym.upper()] = _i.sym
    for _a in _i.aliases:
        _ALIAS[_a.upper()] = _i.sym


def resolve(sym: str) -> Optional[Instrument]:
    """Accepts 'RELIANCE', 'RELIANCE.NS', 'nifty', 'SOLUSD', 'gold' ..."""
    if not sym:
        return None
    key = _ALIAS.get(sym.strip().upper())
    return BY_SYM.get(key) if key else None


assert len(STOCKS) == 50, "Nifty 50 list must have 50 names"
