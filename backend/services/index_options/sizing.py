"""
Position sizing and the reverse calculator ("I want ₹10,000 -> how many lots?").

Exit plan: book `t1_fraction` of the lots at T1, move the stop to cost, trail the rest towards
T2. With a single lot nothing can be split, so the whole lot moves its stop to cost at T1 and
trails. Size is the smaller of: lots for the goal, lots the per-trade risk allows, lots the
remaining daily loss allows, and lots the capital cap allows. If that falls short of the goal the
plan says so and shows what would have to change; it never sizes past your limits.
"""

from __future__ import annotations

import math
from typing import Optional

MAX_LOTS = 500


def split_lots(lots: int, fraction: float) -> tuple[int, int]:
    """(lots booked at T1, runner lots)."""
    if lots < 2:
        return 0, lots
    t1 = max(1, min(lots - 1, int(lots * fraction + 0.5)))
    return t1, lots - t1


def default_targets(entry: float, sl: float, settings: dict) -> tuple[float, float]:
    r = entry - sl
    return entry + settings["t1_r"] * r, entry + settings["t2_r"] * r


def _profit(lots: int, lot_size: int, g1: float, g2: float, fraction: float) -> tuple[float, float]:
    """(profit if T1 then runner stopped at cost, profit if T1 then T2)."""
    t1_lots, runner = split_lots(lots, fraction)
    at_t1 = t1_lots * g1 * lot_size
    return at_t1, at_t1 + runner * g2 * lot_size


def plan_trade(
    *,
    entry: float,
    sl: float,
    settings: dict,
    t1: Optional[float] = None,
    t2: Optional[float] = None,
    lot_size: Optional[int] = None,
    goal: Optional[float] = None,
    daily_pnl: float = 0.0,
    open_risk: float = 0.0,
) -> dict:
    """
    All prices are option premiums. daily_pnl is today's realised P&L (negative = loss);
    open_risk is what open trades would lose if every stop hit.
    """
    lot_size = int(lot_size or settings["lot_size"])
    fraction = float(settings["t1_fraction"])
    if entry <= 0 or sl <= 0 or sl >= entry:
        return {"ok": False, "lots": 0, "reason": "Stop must be below entry for an option buy"}
    stop_note = None
    min_pct = float(settings.get("min_premium_sl_pct") or 0)
    if min_pct and (entry - sl) / entry * 100 < min_pct:
        # a stop inside normal option noise gets hit by noise and over-sizes the position
        widened = round(entry * (1 - min_pct / 100), 2)
        stop_note = f"Stop widened from ₹{sl:.2f} to ₹{widened:.2f} (minimum {min_pct:.0f}% of premium)"
        sl = widened
        if t1 and t1 > entry and t1 - entry < (entry - sl) * settings["t1_r"]:
            t1 = None   # keep T1 at least 1R away from the wider stop
            t2 = None
    d1, d2 = default_targets(entry, sl, settings)
    t1 = t1 if t1 and t1 > entry else d1
    t2 = t2 if t2 and t2 > t1 else max(d2, t1 + (t1 - entry))
    risk_unit, g1, g2 = entry - sl, t1 - entry, t2 - entry
    risk_per_lot = risk_unit * lot_size

    loss_used = max(0.0, -daily_pnl)
    daily_left = settings["daily_max_loss"] - loss_used - max(0.0, open_risk)
    budget = min(settings["risk_per_trade"], daily_left)
    caps = {
        "risk_per_trade": math.floor(settings["risk_per_trade"] / risk_per_lot),
        "daily_loss_left": math.floor(max(0.0, daily_left) / risk_per_lot),
    }
    if settings.get("capital"):
        caps["capital"] = math.floor(settings["capital"] / (entry * lot_size))
    max_lots = max(0, min(min(caps.values()), MAX_LOTS))
    binding = min(caps, key=caps.get)

    lots_for_goal = None
    if goal and goal > 0:
        for n in range(1, MAX_LOTS + 1):
            if _profit(n, lot_size, g1, g2, fraction)[1] >= goal:
                lots_for_goal = n
                break

    base = {
        "entry": round(entry, 2), "sl": round(sl, 2), "t1": round(t1, 2), "t2": round(t2, 2),
        "lot_size": lot_size, "risk_per_lot": round(risk_per_lot, 2),
        "rr_t1": round(g1 / risk_unit, 2), "rr_t2": round(g2 / risk_unit, 2),
        "risk_budget": round(budget, 2), "daily_loss_left": round(daily_left, 2),
        "max_lots": max_lots, "limited_by": binding, "goal": goal, "lots_for_goal": lots_for_goal,
        "stop_note": stop_note,
    }

    if daily_left <= 0:
        return {**base, "ok": False, "lots": 0,
                "reason": f"Daily loss limit of ₹{settings['daily_max_loss']:,.0f} reached: no new trades today"}
    if max_lots < 1:
        why = {
            "risk_per_trade": f"One lot risks ₹{risk_per_lot:,.0f}, over your ₹{settings['risk_per_trade']:,.0f} per-trade limit",
            "daily_loss_left": f"One lot risks ₹{risk_per_lot:,.0f} but only ₹{daily_left:,.0f} of today's loss limit is left",
            "capital": f"One lot needs ₹{entry * lot_size:,.0f}, over the ₹{settings.get('capital', 0):,.0f} capital cap",
        }[binding]
        return {**base, "ok": False, "lots": 0,
                "reason": why + ". Use a tighter stop or a cheaper strike."}

    lots = min(lots_for_goal, max_lots) if lots_for_goal else max_lots
    if goal and lots_for_goal is None:
        lots = max_lots  # goal out of reach even at MAX_LOTS: size to limits
    t1_lots, runner = split_lots(lots, fraction)
    at_t1, at_t2 = _profit(lots, lot_size, g1, g2, fraction)
    goal_met = bool(goal) and at_t2 >= goal

    out = {
        **base, "ok": True, "lots": lots, "quantity": lots * lot_size,
        "t1_lots": t1_lots, "runner_lots": runner,
        "t1_quantity": t1_lots * lot_size, "runner_quantity": runner * lot_size,
        "amount_required": round(entry * lots * lot_size, 2),
        "loss_at_sl": round(risk_unit * lots * lot_size, 2),
        "profit_t1_then_cost": round(at_t1, 2),
        "profit_t1_t2": round(at_t2, 2),
        "goal_met": goal_met if goal else None,
        "exit_plan": (
            f"Book {t1_lots} lot(s) at ₹{t1:.2f}, move stop to cost, trail {runner} lot(s) towards ₹{t2:.2f}"
            if t1_lots else f"Single lot: at ₹{t1:.2f} move stop to cost, trail towards ₹{t2:.2f}"
        ),
    }
    if goal and not goal_met:
        need_lots = lots_for_goal
        tips = []
        if need_lots:
            tips.append(f"{need_lots} lots would reach the goal but risk ₹{need_lots * risk_per_lot:,.0f}")
        if runner:
            g2_needed = (goal / lot_size - t1_lots * g1) / runner
            tips.append(f"with {lots} lots, T2 would need to be ₹{entry + g2_needed:.2f}")
        out["goal_note"] = (
            f"Capped at {lots} lot(s) by your {binding.replace('_', ' ')} limit: realistic profit ₹{at_t2:,.0f} "
            f"vs goal ₹{goal:,.0f}. " + "; ".join(tips)
        ).strip()
    return out


def plan_scalp(
    *,
    entry: float,
    settings: dict,
    lot_size: Optional[int] = None,
    goal: Optional[float] = None,
    daily_pnl: float = 0.0,
    open_risk: float = 0.0,
    target_pts: Optional[float] = None,
    sl_pts: Optional[float] = None,
) -> dict:
    """
    Scalp exit profile: fixed premium points. Everything is sold at entry + target or entry - stop
    (no partial booking, no trailing), with a time stop. Same risk caps as plan_trade.
    """
    lot_size = int(lot_size or settings["lot_size"])
    tgt = float(target_pts or settings["scalp_target_pts"])
    stp = float(sl_pts or settings["scalp_sl_pts"])
    if entry <= 0:
        return {"ok": False, "lots": 0, "reason": "No option price"}
    if stp >= entry:
        return {"ok": False, "lots": 0, "reason": f"A {stp:.0f}-point stop is more than the ₹{entry:.2f} premium"}
    sl, t1 = round(entry - stp, 2), round(entry + tgt, 2)
    risk_per_lot = stp * lot_size
    loss_used = max(0.0, -daily_pnl)
    daily_left = settings["daily_max_loss"] - loss_used - max(0.0, open_risk)
    caps = {
        "risk_per_trade": math.floor(settings["risk_per_trade"] / risk_per_lot),
        "daily_loss_left": math.floor(max(0.0, daily_left) / risk_per_lot),
    }
    if settings.get("capital"):
        caps["capital"] = math.floor(settings["capital"] / (entry * lot_size))
    max_lots = max(0, min(min(caps.values()), MAX_LOTS))
    binding = min(caps, key=caps.get)
    lots_for_goal = math.ceil(goal / (tgt * lot_size)) if goal and goal > 0 else None
    minutes = int(settings.get("scalp_time_stop_min") or 0)
    base = {
        "exit_style": "scalp", "entry": round(entry, 2), "sl": sl, "t1": t1, "t2": t1,
        "target_pts": tgt, "sl_pts": stp, "time_stop_min": minutes,
        "lot_size": lot_size, "risk_per_lot": round(risk_per_lot, 2), "rr_t1": round(tgt / stp, 2),
        "rr_t2": round(tgt / stp, 2), "risk_budget": round(min(settings["risk_per_trade"], daily_left), 2),
        "daily_loss_left": round(daily_left, 2), "max_lots": max_lots, "limited_by": binding,
        "goal": goal, "lots_for_goal": lots_for_goal, "stop_note": None,
    }
    if daily_left <= 0:
        return {**base, "ok": False, "lots": 0,
                "reason": f"Daily loss limit of ₹{settings['daily_max_loss']:,.0f} reached: no new trades today"}
    if max_lots < 1:
        why = {
            "risk_per_trade": f"One lot risks ₹{risk_per_lot:,.0f}, over your ₹{settings['risk_per_trade']:,.0f} per-trade limit",
            "daily_loss_left": f"One lot risks ₹{risk_per_lot:,.0f} but only ₹{daily_left:,.0f} of today's loss limit is left",
            "capital": f"One lot needs ₹{entry * lot_size:,.0f}, over the ₹{settings.get('capital', 0):,.0f} capital cap",
        }[binding]
        return {**base, "ok": False, "lots": 0, "reason": why + ". Use a smaller scalp stop."}
    lots = min(lots_for_goal, max_lots) if lots_for_goal else max_lots
    profit = lots * tgt * lot_size
    out = {
        **base, "ok": True, "lots": lots, "quantity": lots * lot_size,
        "t1_lots": lots, "runner_lots": 0, "t1_quantity": lots * lot_size, "runner_quantity": 0,
        "amount_required": round(entry * lots * lot_size, 2),
        "loss_at_sl": round(stp * lots * lot_size, 2),
        "profit_t1_then_cost": round(profit, 2), "profit_t1_t2": round(profit, 2),
        "goal_met": (profit >= goal) if goal else None,
        "exit_plan": (f"Scalp: sell all {lots} lot(s) at ₹{t1:.2f} (+{tgt:g}) or ₹{sl:.2f} (−{stp:g})"
                      + (f", or after {minutes} min" if minutes else "") + ", square-off by the session cut-off"),
    }
    if goal and profit < goal:
        out["goal_note"] = (f"Capped at {lots} lot(s) by your {binding.replace('_', ' ')} limit: realistic profit "
                            f"₹{profit:,.0f} vs goal ₹{goal:,.0f}. {lots_for_goal} lots would need ₹"
                            f"{lots_for_goal * risk_per_lot:,.0f} of risk")
    return out
