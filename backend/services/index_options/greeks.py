"""
Black-Scholes pricing for European index options (NIFTY options are European, cash-settled).

Time is calendar time to the 15:30 IST expiry, in years, matching how Dhan quotes IV.
Units: theta is INR per calendar day, vega is INR per 1 IV point, IV is a decimal (0.12 = 12%).
"""

from __future__ import annotations

import math
from datetime import date, datetime, time
from typing import Optional

EXPIRY_TIME = time(15, 30)
MINUTES_PER_YEAR = 365.0 * 24 * 60
MIN_T = 1.0 / MINUTES_PER_YEAR  # one minute, avoids division by zero at expiry


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _npdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def parse_expiry(expiry: str | date | datetime) -> datetime:
    if isinstance(expiry, datetime):
        return expiry
    if isinstance(expiry, date):
        return datetime.combine(expiry, EXPIRY_TIME)
    return datetime.combine(datetime.strptime(str(expiry)[:10], "%Y-%m-%d").date(), EXPIRY_TIME)


def years_to_expiry(now: datetime, expiry: str | date | datetime, minutes_ahead: float = 0.0) -> float:
    """Calendar years from `now + minutes_ahead` to the expiry close (never below one minute)."""
    minutes = (parse_expiry(expiry) - now).total_seconds() / 60.0 - minutes_ahead
    return max(MIN_T, minutes / MINUTES_PER_YEAR)


def _d1d2(spot: float, strike: float, t: float, r: float, iv: float) -> tuple[float, float]:
    vol_t = iv * math.sqrt(t)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t) / vol_t
    return d1, d1 - vol_t


def price(side: str, spot: float, strike: float, t: float, r: float, iv: float) -> float:
    """Theoretical premium. side is 'CE' or 'PE'."""
    if spot <= 0 or strike <= 0:
        return 0.0
    intrinsic = max(0.0, spot - strike) if side == "CE" else max(0.0, strike - spot)
    if iv <= 0 or t <= MIN_T:
        return intrinsic
    d1, d2 = _d1d2(spot, strike, t, r, iv)
    disc = math.exp(-r * t)
    if side == "CE":
        val = spot * _ncdf(d1) - strike * disc * _ncdf(d2)
    else:
        val = strike * disc * _ncdf(-d2) - spot * _ncdf(-d1)
    return max(intrinsic * disc, val)


def greeks(side: str, spot: float, strike: float, t: float, r: float, iv: float) -> dict:
    """delta, gamma, theta (INR/day), vega (INR per IV point)."""
    if spot <= 0 or strike <= 0 or iv <= 0:
        return {"delta": None, "gamma": None, "theta": None, "vega": None}
    t = max(t, MIN_T)
    d1, d2 = _d1d2(spot, strike, t, r, iv)
    disc = math.exp(-r * t)
    pdf = _npdf(d1)
    gamma = pdf / (spot * iv * math.sqrt(t))
    vega = spot * pdf * math.sqrt(t) / 100.0
    decay = -spot * pdf * iv / (2.0 * math.sqrt(t))
    if side == "CE":
        delta = _ncdf(d1)
        theta_y = decay - r * strike * disc * _ncdf(d2)
    else:
        delta = _ncdf(d1) - 1.0
        theta_y = decay + r * strike * disc * _ncdf(-d2)
    return {"delta": delta, "gamma": gamma, "theta": theta_y / 365.0, "vega": vega}


def implied_vol(
    side: str, premium: float, spot: float, strike: float, t: float, r: float,
    lo: float = 0.01, hi: float = 3.0,
) -> Optional[float]:
    """IV by bisection (robust for deep ITM/OTM where Newton wanders). None if not solvable."""
    if premium <= 0 or spot <= 0 or strike <= 0:
        return None
    intrinsic = max(0.0, spot - strike) if side == "CE" else max(0.0, strike - spot)
    if premium < intrinsic * math.exp(-r * t) - 0.01:
        return None
    if price(side, spot, strike, t, r, hi) < premium:
        return None
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if price(side, spot, strike, t, r, mid) > premium:
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-5:
            break
    return 0.5 * (lo + hi)


def reprice(
    side: str, strike: float, iv: float, r: float, *,
    now: datetime, expiry: str | date | datetime,
    new_spot: float, minutes_ahead: float = 0.0, iv_change: float = 0.0,
) -> float:
    """Premium if spot moves to `new_spot` after `minutes_ahead`, with IV shifted by `iv_change`."""
    t = years_to_expiry(now, expiry, minutes_ahead)
    return price(side, new_spot, strike, t, r, max(0.005, iv + iv_change))
