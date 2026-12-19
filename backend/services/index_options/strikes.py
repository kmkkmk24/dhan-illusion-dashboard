"""
Strike selection for option buying.

For every liquid strike in the delta band, re-price the option (Black-Scholes, its own IV) at:
  - the spot target, after the expected holding time (gamma helps, theta hurts), and
  - the spot stop, after half the holding time (stops tend to hit sooner).
Fills are modelled at the ask on entry and the bid on exit. Strikes are ranked by reward per
rupee risked, discounted for wide spreads and for theta eating the move. The cheapest
out-of-the-money strike rarely wins once decay and the chance of getting there are counted.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from backend.services.index_options import greeks as G
from backend.services.index_options.chain import Chain, OptionQuote


def delta_band(settings: dict, mode: str, expiry_day: bool) -> tuple[float, float]:
    if expiry_day and mode == "intraday":
        return settings["delta_min_expiry_day"], settings["delta_max_expiry_day"]
    if mode == "positional":
        return settings["delta_min_positional"], settings["delta_max_positional"]
    return settings["delta_min_intraday"], settings["delta_max_intraday"]


def hold_minutes(settings: dict, mode: str) -> float:
    if mode == "positional":
        return float(settings["positional_hold_days"]) * 24 * 60
    return float(settings["intraday_hold_minutes"])


def _evaluate(
    q: OptionQuote, *, chain: Chain, direction: str, spot_target: float, spot_sl: float,
    now: datetime, hold: float, r: float, settings: dict,
) -> dict:
    out: dict = {
        "strike": q.strike, "side": q.side, "security_id": q.security_id, "ltp": q.ltp,
        "bid": q.bid, "ask": q.ask, "oi": q.oi, "oi_change": q.oi_change, "volume": q.volume,
        "iv": round(q.iv * 100, 2) if q.iv else None,
        "delta": round(q.delta, 3) if q.delta is not None else None,
        "gamma": round(q.gamma, 5) if q.gamma is not None else None,
        "theta": round(q.theta, 2) if q.theta is not None else None,
        "vega": round(q.vega, 2) if q.vega is not None else None,
        "spread_pct": round(q.spread_pct, 2) if q.spread_pct is not None else None,
        "greeks_source": q.greeks_source,
    }
    if q.iv is None:
        return {**out, "rejected": "no IV (could not solve from price)"}

    half = q.spread / 2.0
    entry = q.ask if q.ask > 0 else q.ltp
    t_now = G.years_to_expiry(now, chain.expiry)
    model_now = G.price(q.side, chain.spot, q.strike, t_now, r, q.iv)
    # anchor the model to the market: shift by the gap between market mid and theoretical value
    basis = q.mid - model_now

    def at(spot: float, minutes: float) -> float:
        return max(0.05, G.reprice(q.side, q.strike, q.iv, r, now=now, expiry=chain.expiry,
                                   new_spot=spot, minutes_ahead=minutes) + basis)

    prem_target = at(spot_target, hold)
    prem_sl = at(spot_sl, hold / 2.0)
    prem_flat = at(chain.spot, hold)          # spot unchanged: pure time decay
    exit_target, exit_sl = prem_target - half, prem_sl - half
    reward, risk = exit_target - entry, entry - exit_sl
    theta_cost = max(0.0, q.mid - prem_flat)
    gross_move = max(1e-9, prem_target - q.mid)
    theta_share = theta_cost / gross_move * 100.0

    out.update({
        "entry": round(entry, 2),
        "premium_target": round(prem_target, 2),
        "premium_sl": round(prem_sl, 2),
        "reward": round(reward, 2),
        "risk": round(risk, 2),
        "theta_cost_hold": round(theta_cost, 2),
        "theta_share_pct": round(theta_share, 1),
        "premium_sl_pct": round(risk / entry * 100.0, 1) if entry > 0 else None,
        "return_pct": round(reward / entry * 100.0, 1) if entry > 0 else None,
    })
    if reward <= 0:
        return {**out, "rejected": "target does not pay after spread and decay"}
    if risk <= 0:
        return {**out, "rejected": "stop is not below entry after re-pricing"}
    if theta_share > settings["theta_budget_pct"]:
        return {**out, "rejected": f"decay eats {theta_share:.0f}% of the move (limit {settings['theta_budget_pct']:.0f}%)"}
    if out["premium_sl_pct"] and out["premium_sl_pct"] > settings["max_premium_sl_pct"]:
        return {**out, "rejected": f"stop costs {out['premium_sl_pct']:.0f}% of premium (limit {settings['max_premium_sl_pct']:.0f}%)"}

    rr = reward / risk
    spread_pen = 1.0 - 0.3 * min(1.0, (q.spread_pct or 0.0) / max(0.1, settings["max_spread_pct"]))
    theta_pen = 1.0 - 0.5 * (theta_share / 100.0)
    out.update({"rr": round(rr, 2), "score": round(rr * spread_pen * theta_pen, 3)})
    return out


def rank_strikes(
    chain: Chain,
    *,
    direction: str,
    spot_target: float,
    spot_sl: float,
    now: datetime,
    settings: dict,
    mode: str = "intraday",
    expiry_day: bool = False,
) -> dict:
    """
    direction: 'CE' (bullish) or 'PE' (bearish). Returns {"best", "ranked", "rejected"}; every
    entry explains its numbers so the UI can show why a strike won or lost.
    """
    if direction not in ("CE", "PE"):
        raise ValueError("direction must be CE or PE")
    if direction == "CE" and not (spot_sl < chain.spot < spot_target):
        raise ValueError("CE needs spot_sl < spot < spot_target")
    if direction == "PE" and not (spot_target < chain.spot < spot_sl):
        raise ValueError("PE needs spot_target < spot < spot_sl")

    lo, hi = delta_band(settings, mode, expiry_day)
    hold = hold_minutes(settings, mode)
    r = settings["risk_free_rate"]
    ranked, rejected = [], []
    for q in chain.quotes(direction):
        reason = None
        if q.ltp < settings["min_premium"]:
            reason = f"premium below ₹{settings['min_premium']:.0f}"
        elif q.oi < settings["min_oi"]:
            reason = "open interest too low"
        elif q.spread_pct is not None and q.spread_pct > settings["max_spread_pct"]:
            reason = f"spread {q.spread_pct:.1f}% too wide"
        elif q.delta is None:
            reason = "no delta"
        elif not (lo <= abs(q.delta) <= hi):
            continue  # outside the band: not a candidate, not worth listing
        if reason:
            if q.delta is not None and lo <= abs(q.delta) <= hi:
                rejected.append({"strike": q.strike, "side": q.side, "rejected": reason})
            continue
        ev = _evaluate(q, chain=chain, direction=direction, spot_target=spot_target,
                       spot_sl=spot_sl, now=now, hold=hold, r=r, settings=settings)
        (rejected if ev.get("rejected") else ranked).append(ev)

    ranked.sort(key=lambda e: e["score"], reverse=True)
    return {
        "best": ranked[0] if ranked else None,
        "ranked": ranked,
        "rejected": rejected,
        "delta_band": [lo, hi],
        "hold_minutes": hold,
        "mode": mode,
        "expiry_day": expiry_day,
    }


def premium_levels(
    q: OptionQuote, chain: Chain, *, spot_levels: dict[str, float], now: datetime,
    settings: dict, minutes_ahead: Optional[float] = None, mode: str = "intraday",
) -> dict[str, float]:
    """Translate named spot levels (e.g. t1/t2/sl) into premiums for an already chosen strike."""
    if q.iv is None:
        return {}
    r = settings["risk_free_rate"]
    hold = hold_minutes(settings, mode) if minutes_ahead is None else minutes_ahead
    basis = q.mid - G.price(q.side, chain.spot, q.strike, G.years_to_expiry(now, chain.expiry), r, q.iv)
    out = {}
    for name, spot in spot_levels.items():
        mins = hold / 2.0 if name == "sl" else hold
        out[name] = round(max(0.05, G.reprice(q.side, q.strike, q.iv, r, now=now, expiry=chain.expiry,
                                              new_spot=spot, minutes_ahead=mins) + basis), 2)
    return out
