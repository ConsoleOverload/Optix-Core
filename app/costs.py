"""Trading charges, estimated from published retail rates (checked December 2026).

India: Zerodha's list of charges (zerodha.com/charges). Statutory rates are the same at every broker;
the flat brokerage is typical of discount brokers. STT is charged per trade here without the
day-end rounding to whole rupees.
Crypto and gold: Bybit's non-VIP rates. No venue lists gold options, so gold uses the same schedule.

The browser works out charges for market orders with the same formulas (static/js/costs.js) and gets
these rates from the server, so a rate only ever changes here. tests/costs.json holds worked
examples that both implementations must reproduce.
"""
import datetime as dt
from typing import Optional

RATES = {
    "IN": {
        "brokerage": 20.0,           # per executed order; also on expired and exercised contracts
        "gst": 0.18,                 # on brokerage, exchange and SEBI charges
        "sebi": 0.000001,            # Rs 10 per crore of premium
        "stamp_buy": 0.00003,        # buy side
        "stt_sell": 0.0015,          # sell side, on premium (from 1 April 2026)
        "stt_exercise": 0.0015,      # on intrinsic value, paid by the option buyer
        "exchange": {"NSE": 0.0003553, "BSE": 0.000325},   # on premium
    },
    "GL": {
        "option_taker": 0.0003, "option_maker": 0.0002,    # of the index price
        "option_cap": 0.07,                                # at most 7% of the option's price
        "delivery": {"BTC": 0.00015, "ETH": 0.00015}, "delivery_other": 0.0002,  # both sides, if exercised
        "delivery_cap": 0.125,                             # at most 12.5% of the option's value
        "perp_taker": 0.00055, "perp_maker": 0.0002,       # of notional
    },
    # assumed cost of trading an option nobody is quoting, as a share of the model price
    "slippage_unquoted": 0.005,
}


def order_fee(desk: str, sym: str, c: str, q: float, px: float, spot: Optional[float] = None, maker: bool = False) -> float:
    """Charges for one executed order of signed quantity q at price px."""
    n = abs(q)
    if desk == "IN":
        r = RATES["IN"]
        premium = n * px
        exch = premium * r["exchange"]["BSE" if sym == "SENSEX" else "NSE"]
        sebi = premium * r["sebi"]
        tax = premium * (r["stamp_buy"] if q > 0 else r["stt_sell"])
        return round((r["brokerage"] + exch + sebi) * (1 + r["gst"]) + tax, 6)
    r = RATES["GL"]
    if c == "F":
        return round(n * px * r["perp_maker" if maker else "perp_taker"], 6)
    rate = r["option_maker" if maker else "option_taker"]
    return round(n * min(rate * (spot or 0) if spot else px * r["option_cap"], px * r["option_cap"]), 6)


def expiry_fee(desk: str, sym: str, q: float, value: float, settle: float, code: str = "") -> float:
    """Charges when an option expires. value = intrinsic value per unit, settle = settlement price."""
    n = abs(q)
    if desk == "IN":
        r = RATES["IN"]
        stt = n * value * r["stt_exercise"] if q > 0 else 0.0
        return round(r["brokerage"] * (1 + r["gst"]) + stt, 6)
    if value <= 0 or _is_daily(code):
        return 0.0
    r = RATES["GL"]
    return round(n * min(settle * r["delivery"].get(sym, r["delivery_other"]), value * r["delivery_cap"]), 6)


def _is_daily(code: str) -> bool:
    """Bybit charges no delivery fee on daily options; weekly and longer ones expire on Fridays."""
    try:
        return dt.date.fromisoformat(code[:10]).weekday() != 4
    except ValueError:
        return False
