"""One module per source of market data. All of them return plain numbers; market.py and history.py decide what is used."""
from typing import NamedTuple


class Bar(NamedTuple):
    """One candle. t: when it began, ms. volume and oi in the units of the provider (shares, for Indian brokers)."""
    t: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    oi: float = 0.0
