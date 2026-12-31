"""Black-Scholes pricing, Greeks, a simple volatility smile, and implied-vol solving."""
import math
from typing import Dict, Optional

YEAR_MS = 365.0 * 86400_000
MIN_T = 1.0 / (365 * 24 * 12)  # five minutes, avoids division by zero right at expiry


def _cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def years_to(expiry_ms: float, now_ms: float) -> float:
    return max(MIN_T, (expiry_ms - now_ms) / YEAR_MS)


def greeks(S: float, K: float, T: float, sigma: float, cp: str, r: float = 0.0) -> Dict[str, float]:
    """Price and Greeks. theta = per calendar day, vega = per 1 vol point (1%)."""
    sigma = max(1e-4, sigma)
    T = max(MIN_T, T)
    sq = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sq)
    d2 = d1 - sigma * sq
    disc = math.exp(-r * T)
    if cp == "C":
        price = S * _cdf(d1) - K * disc * _cdf(d2)
        delta = _cdf(d1)
        theta = (-S * _pdf(d1) * sigma / (2 * sq) - r * K * disc * _cdf(d2)) / 365.0
    else:
        price = K * disc * _cdf(-d2) - S * _cdf(-d1)
        delta = _cdf(d1) - 1.0
        theta = (-S * _pdf(d1) * sigma / (2 * sq) + r * K * disc * _cdf(-d2)) / 365.0
    gamma = _pdf(d1) / (S * sigma * sq)
    vega = S * _pdf(d1) * sq / 100.0
    return {"price": max(0.0, price), "delta": delta, "gamma": gamma, "theta": theta, "vega": vega,
            "iv": sigma * 100.0}


def smile_vol(atm: float, S: float, K: float, T: float, skew: float = 0.06, curve: float = 0.02) -> float:
    """Vol for strike K given ATM vol. z = log-moneyness in standard deviations, so the smile
    scales sensibly with time. Negative skew makes downside puts richer (equity-like)."""
    z = math.log(K / S) / max(1e-6, atm * math.sqrt(max(MIN_T, T)))
    z = max(-6.0, min(6.0, z))
    v = atm * (1.0 - skew * z + curve * z * z)
    return max(0.5 * atm, min(3.0 * atm, v))


def implied_vol(price: float, S: float, K: float, T: float, cp: str, r: float = 0.0) -> Optional[float]:
    """The volatility at which an option is worth `price`. None when the price is outside no-arbitrage bounds.
    Newton's method, kept inside a bracket that every step narrows, so it cannot run away where vega is tiny."""
    if price is None or price <= 0 or S <= 0 or K <= 0:
        return None
    T = max(MIN_T, T)
    sq, disc = math.sqrt(T), math.exp(-r * T)
    call = price if cp == "C" else price + S - K * disc      # the call of the same strike has the same volatility
    if price <= max(0.0, S - K * disc if cp == "C" else K * disc - S) + 1e-9:
        return None
    x = math.log(S / K) + r * T

    def off(v: float):
        d1 = (x + 0.5 * v * v * T) / (v * sq)
        return S * _cdf(d1) - K * disc * _cdf(d1 - v * sq) - call, S * _pdf(d1) * sq
    lo, hi = 1e-3, 5.0
    if off(hi)[0] < 0:
        return None
    v = min(hi, max(lo, math.sqrt(2 * abs(x) / T) if x else 0.2)) if abs(x) > 1e-12 else 0.2
    for _ in range(100):
        diff, vega = off(v)
        if diff > 0:
            hi = v
        else:
            lo = v
        step = v - diff / vega if vega > 1e-12 else 0.0
        new = step if lo < step < hi else 0.5 * (lo + hi)
        if abs(new - v) < 1e-11 or hi - lo < 1e-11:
            return new
        v = new
    return v


def intrinsic(S: float, K: float, cp: str) -> float:
    return max(0.0, S - K) if cp == "C" else max(0.0, K - S)


def nice_step(spot: float, frac: float = 0.0075) -> float:
    """Strike step close to `frac` of spot, snapped to 1/2/2.5/5 x 10^n."""
    raw = max(1e-6, spot * frac)
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def round_tick(x: float, tick: float) -> float:
    return round(round(x / tick) * tick, 6)
