"""Crypto & gold venues: Delta Exchange India (BTC and ETH options, perpetual mark fallback), Bybit (spot,
perpetuals, SOL options), Deribit (option fallback), Binance (spot fallback).

Bybit v5 public market data gives live option chains for BTC, ETH and SOL with mark price,
bid/ask, mark IV and Greeks, plus linear perps (incl. XAUTUSDT, a 1-troy-oz gold token).
Bybit and Deribit options expire at 08:00 UTC, those of Delta India at 12:00 UTC (17:30 IST).
"""
import datetime as dt
import math
from typing import Dict, List, Optional, Tuple

from .. import config
from ..net import CACHE, UpstreamError, breaker, get_json

BYBIT = "https://api.bybit.com/v5/market/"
DERIBIT = "https://www.deribit.com/api/v2/public/"
DELTA = "https://api.india.delta.exchange/v2/"
BINANCE = "https://api.binance.com/api/v3/"

_bybit = breaker("bybit", threshold=2, cooldown=60)
_deribit = breaker("deribit", threshold=2, cooldown=120)
_delta = breaker("delta", threshold=2, cooldown=120)
_binance = breaker("binance", threshold=1, cooldown=600)  # often geo-blocked: back off long


def _f(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _bybit_get(path: str, params: dict) -> dict:
    def go():
        j = get_json(BYBIT + path, params=params, timeout=8)
        if j.get("retCode") != 0:
            raise UpstreamError(f"bybit {path}: {j.get('retMsg')}")
        return j["result"]
    return _bybit.call(go)


def _parse_exp(s: str) -> dt.date:
    return dt.datetime.strptime(s.upper(), "%d%b%y").date()


# ---------- spot / perp ----------
def perp_ticker(symbol: str, ttl: float) -> dict:
    """{'mark', 'index', 'last', 'prev', 'fetched' (ms), 'stale'} for a Bybit linear perp."""
    def fetch():
        lst = _bybit_get("tickers", {"category": "linear", "symbol": symbol}).get("list") or []
        if not lst:
            raise UpstreamError(f"bybit: no ticker {symbol}")
        t = lst[0]
        return {"mark": _f(t.get("markPrice")), "index": _f(t.get("indexPrice")), "last": _f(t.get("lastPrice")),
                "prev": _f(t.get("prevPrice24h"))}
    hit = CACHE.fetch(("by_perp", symbol), ttl, fetch, stale_ttl=300)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}


def delta_perp(symbol: str, ttl: float) -> dict:
    """{'mark', 'fetched' (ms), 'stale'} for a Delta Exchange India perpetual (public, no key)."""
    def fetch():
        j = _delta.call(lambda: get_json(DELTA + f"tickers/{symbol}", timeout=6))
        mark = _f((j.get("result") or {}).get("mark_price"))
        if not mark or mark <= 0:
            raise UpstreamError(f"delta: no mark price for {symbol}")
        return {"mark": mark}
    hit = CACHE.fetch(("delta_perp", symbol), ttl, fetch, stale_ttl=300)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}


def binance_spot(symbol: str, ttl: float) -> dict:
    if config.DISABLE_BINANCE:
        raise UpstreamError("binance disabled")

    def fetch():
        j = _binance.call(lambda: get_json(BINANCE + "ticker/price", {"symbol": symbol}, timeout=4))
        return float(j["price"])
    hit = CACHE.fetch(("bn_spot", symbol), ttl, fetch, stale_ttl=300)
    return {"price": hit.value, "fetched": hit.at_ms, "stale": hit.stale}


def twelvedata_xau(ttl: float) -> dict:
    if not config.TWELVE_DATA_KEY:
        raise UpstreamError("no Twelve Data key")

    def fetch():
        j = get_json("https://api.twelvedata.com/price",
                     {"symbol": "XAU/USD", "apikey": config.TWELVE_DATA_KEY}, timeout=6)
        if "price" not in j:
            raise UpstreamError(f"twelvedata: {j.get('message', 'no price')}")
        return float(j["price"])
    # free tier is 8 req/min: never refresh faster than every 10s
    hit = CACHE.fetch(("td_xau",), max(ttl, 10), fetch, stale_ttl=600)
    return {"price": hit.value, "fetched": hit.at_ms, "stale": hit.stale}


# ---------- options ----------
def bybit_options(base: str, ttl: float) -> Dict:
    """{'chains': {expiry_date: {strike: {'C': quote, 'P': quote}}}, 'underlying', 'fetched', 'stale'}."""
    def fetch():
        lst = _bybit_get("tickers", {"category": "option", "baseCoin": base}).get("list") or []
        out: Dict = {}
        und = None
        for t in lst:
            parts = t.get("symbol", "").split("-")
            if len(parts) < 4:
                continue
            try:
                exp = _parse_exp(parts[1])
                k = float(parts[2])
            except ValueError:
                continue
            cp = parts[3]
            if cp not in ("C", "P"):
                continue
            und = und or _f(t.get("underlyingPrice")) or _f(t.get("indexPrice"))
            iv = _f(t.get("markIv"))
            chg = _f(t.get("change24h"))
            out.setdefault(exp, {}).setdefault(k, {})[cp] = {
                "mark": _f(t.get("markPrice")),
                "bid": _f(t.get("bid1Price")) or None,
                "ask": _f(t.get("ask1Price")) or None,
                "ltp": _f(t.get("lastPrice")) or None,
                "iv": iv * 100 if iv is not None else None,
                "delta": _f(t.get("delta")), "gamma": _f(t.get("gamma")),
                "theta": _f(t.get("theta")), "vega": _f(t.get("vega")),
                "oi": _f(t.get("openInterest")), "volume": _f(t.get("volume24h")),
                "chg_pct": chg * 100 if chg is not None else None,  # rolling 24h
                "fwd": _f(t.get("underlyingPrice")),
            }
        if not out:
            raise UpstreamError(f"bybit: no options for {base}")
        return {"chains": out, "underlying": und}
    hit = CACHE.fetch(("by_opt", base), ttl, fetch, stale_ttl=120)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}


def delta_options(base: str, ttl: float) -> Dict:
    """Same shape as bybit_options, from Delta Exchange India (public, no key). Quoted in USD per coin."""
    def fetch():
        j = _delta.call(lambda: get_json(DELTA + "tickers", {"contract_types": "call_options,put_options",
                                                             "underlying_asset_symbols": base}, timeout=8))
        out: Dict = {}
        und = None
        for t in j.get("result") or []:
            parts = str(t.get("symbol", "")).split("-")      # C-BTC-53000-251226
            if len(parts) != 4 or parts[0] not in ("C", "P") or parts[1] != base:
                continue
            try:
                exp, k = dt.datetime.strptime(parts[3], "%d%m%y").date(), float(parts[2])
            except ValueError:
                continue
            q, g = t.get("quotes") or {}, t.get("greeks") or {}
            und = und or _f(t.get("spot_price"))
            iv = _f(q.get("mark_iv")) or _f(t.get("mark_vol"))
            out.setdefault(exp, {}).setdefault(k, {})[parts[0]] = {
                "mark": _f(t.get("mark_price")),
                "bid": _f(q.get("best_bid")) or None, "ask": _f(q.get("best_ask")) or None,
                "ltp": _f(t.get("close")) or None,
                "iv": iv * 100 if iv else None,
                "delta": _f(g.get("delta")), "gamma": _f(g.get("gamma")), "theta": _f(g.get("theta")), "vega": _f(g.get("vega")),
                "oi": _f(t.get("oi")), "volume": _f(t.get("volume")),
                "chg_pct": _f(t.get("ltp_change_24h")),  # rolling 24h, percent
            }
        if not out:
            raise UpstreamError(f"delta: no options for {base}")
        return {"chains": out, "underlying": und}
    hit = CACHE.fetch(("delta_opt", base), ttl, fetch, stale_ttl=90)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}


def deribit_options(base: str, ttl: float) -> Dict:
    """Same shape as bybit_options. BTC/ETH are inverse (priced in coin) -> converted to USD."""
    currency = base if base in ("BTC", "ETH") else "USDC"
    prefix = f"{base}-" if currency != "USDC" else f"{base}_USDC-"

    def fetch():
        def go():
            j = get_json(DERIBIT + "get_book_summary_by_currency",
                         {"currency": currency, "kind": "option"}, timeout=12)
            return j.get("result") or []
        rows = _deribit.call(go)
        out: Dict = {}
        und = None
        for r in rows:
            name = r.get("instrument_name", "")
            if not name.startswith(prefix):
                continue
            parts = name.split("-")
            try:
                exp = _parse_exp(parts[1])
                k = float(parts[2])
            except (ValueError, IndexError):
                continue
            cp = parts[3] if len(parts) > 3 else ""
            if cp not in ("C", "P"):
                continue
            u = _f(r.get("underlying_price"))
            und = und or _f(r.get("estimated_delivery_price")) or u
            mult = (u or 0) if currency != "USDC" else 1.0
            conv = (lambda v: v * mult if v is not None else None)
            out.setdefault(exp, {}).setdefault(k, {})[cp] = {
                "mark": conv(_f(r.get("mark_price"))),
                "bid": conv(_f(r.get("bid_price"))),
                "ask": conv(_f(r.get("ask_price"))),
                "ltp": conv(_f(r.get("last"))),
                "iv": _f(r.get("mark_iv")),
                "oi": _f(r.get("open_interest")), "volume": _f(r.get("volume")),
                "chg_pct": _f(r.get("price_change")),  # rolling 24h, percent
                "fwd": u,
            }
        if not out:
            raise UpstreamError(f"deribit: no options for {base}")
        return {"chains": out, "underlying": und}
    hit = CACHE.fetch(("der_opt", base), ttl, fetch, stale_ttl=180)
    return {**hit.value, "fetched": hit.at_ms, "stale": hit.stale}


# ---------- history ----------
def index_path(symbol: str, start_ms: int, end_ms: int) -> List[Tuple[int, float]]:
    """[(end of the minute, ms; Bybit index price)] of a past period."""
    out = {}
    for at in range(start_ms, end_ms, 1000 * 60_000):
        rows = _bybit_get("index-price-kline", {"category": "linear", "symbol": symbol, "interval": "1", "limit": 1000,
                                                "start": at, "end": min(end_ms, at + 1000 * 60_000) - 1}).get("list") or []
        out.update({int(r[0]) + 60_000: float(r[4]) for r in rows})
    return sorted((t, c) for t, c in out.items() if start_ms < t <= end_ms)


def dvol_path(currency: str, start_ms: int, end_ms: int) -> List[Tuple[int, float]]:
    """[(end of the hour, ms; Deribit's volatility index for BTC or ETH, %)]."""
    j = _deribit.call(lambda: get_json(DERIBIT + "get_volatility_index_data", {"currency": currency, "resolution": "3600",
                                                                               "start_timestamp": start_ms - 7_200_000, "end_timestamp": end_ms}, timeout=8))
    return sorted((int(r[0]) + 3_600_000, float(r[4])) for r in (j.get("result") or {}).get("data") or [])


# ---------- settlement ----------
DELTA_INDEX = {"BTC": ".DEXBTUSD", "ETH": ".DEETHUSD"}


def delta_index_at(base: str, ts_ms: int) -> Optional[float]:
    """Delta India's index at the end of the minute that ended at ts_ms."""
    j = _delta.call(lambda: get_json(DELTA + "history/candles", {"symbol": DELTA_INDEX[base], "resolution": "1m",
                                                                 "start": ts_ms // 1000 - 300, "end": ts_ms // 1000}, timeout=8))
    rows = [(int(r["time"]), _f(r.get("close"))) for r in j.get("result") or [] if (int(r["time"]) + 60) * 1000 <= ts_ms]
    return max(rows)[1] if rows else None


def index_price_at(symbol: str, ts_ms: int) -> Optional[float]:
    """Bybit index price (1-minute kline close) for the minute ending at ts_ms."""
    def go():
        res = _bybit_get("index-price-kline", {"category": "linear", "symbol": symbol, "interval": "1",
                                               "start": ts_ms - 5 * 60_000, "end": ts_ms})
        return res.get("list") or []
    rows = go()
    best = None
    for row in sorted(rows, key=lambda r: int(r[0])):
        start = int(row[0])
        if start + 60_000 <= ts_ms + 1:
            best = float(row[4])
    if best is None and rows:
        best = float(sorted(rows, key=lambda r: int(r[0]))[0][1])  # open of the expiry minute
    return best


