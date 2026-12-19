"""
Index options signal analysis (research only): one snapshot -> levels -> day type -> setups -> plan.

Used by the hidden backtester. Nothing live scans or alerts on these setups any more: the Index
Trading tab is a trade controller (see controller.py).
"""

from __future__ import annotations

import logging
from datetime import datetime, time
from typing import Optional

import pandas as pd

from backend.services.index_options import setups as SU
from backend.services.index_options.chain import oi_profile
from backend.services.index_options.daytype import classify_day, daily_atr
from backend.services.index_options.levels import build_levels, running_vwap, session_bars
from backend.services.index_options.sizing import plan_trade
from backend.services.index_options.strikes import premium_levels, rank_strikes

logger = logging.getLogger(__name__)

def _hm(s: str, fallback: time) -> time:
    try:
        h, m = str(s).split(":")
        return time(int(h), int(m))
    except (TypeError, ValueError):
        return fallback


def entry_window_open(now: datetime, settings: dict, expiry_day: bool) -> tuple[bool, str]:
    t = now.time()
    start = _hm(settings["no_entry_before"], time(9, 30))
    end = _hm(settings["expiry_no_entry_after"] if expiry_day else settings["no_entry_after"], time(14, 45))
    if t < start:
        return False, f"No new entries before {start:%H:%M}"
    if t > end:
        return False, f"No new entries after {end:%H:%M}" + (" on expiry day" if expiry_day else "")
    return True, ""


def alignment_block(s: SU.Setup, day: dict, mode: str) -> Optional[str]:
    """Trend setups only in the day's direction. Reversal (trap) setups are exempt by nature."""
    if mode == "off" or s.family != "trend":
        return None
    bull = s.direction == "CE"
    if mode == "trend_day":
        want = "trend_up" if bull else "trend_down"
        return None if day.get("day_type") == want else f"needs a {want.replace('_', ' ')} day"
    bias = day.get("bias")
    if (bull and bias == "bearish") or (not bull and bias == "bullish"):
        return f"against the day's bias ({bias})"
    return None


# ── pure analysis ─────────────────────────────────────────────────────────

def analyse_intraday(
    *, now: datetime, bars: pd.DataFrame, futures_bars: Optional[pd.DataFrame], daily: pd.DataFrame,
    chain, vix: Optional[float], settings: dict, expiry_day: bool,
) -> dict:
    """Context + candidate setups (scored) for the latest closed 5m bar. No I/O."""
    session = now.date()
    today = session_bars(bars, session)
    fut_today = session_bars(futures_bars, session) if futures_bars is not None else None
    oi = oi_profile(chain) if chain else {}
    lv = build_levels(session=session, daily=daily, intraday=bars, futures_intraday=futures_bars,
                      spot=chain.spot if chain else None, orb_minutes=settings["orb_minutes"], oi=oi)
    datr = daily_atr(daily)
    day = classify_day(today, lv, settings, atr=datr, vix=vix, futures_bars=fut_today)
    out = {"session": session.isoformat(), "levels": lv.to_dict(), "day": day, "oi": oi,
           "daily_atr": round(datr, 2) if datr else None, "setups": [], "skipped": []}
    if today.empty or len(today) < 3:
        out["skipped"].append("Not enough bars yet today")
        return out

    a = SU.atr(bars.tail(60)) or 0.0
    if a <= 0:
        out["skipped"].append("ATR unavailable")
        return out
    vw, _ = running_vwap(today, fut_today)
    e20 = SU.ema(bars["close"], 20).iloc[-len(today):].reset_index(drop=True)
    found: list[SU.Setup] = []
    found += SU.detect_orb(today, lv, a)
    found += SU.detect_vwap_pullback(today, vw.reset_index(drop=True), e20, a, day, lv)
    found += SU.detect_break_retest(today, lv, a)
    found += SU.detect_trap(today, lv, a)

    allowed = set(day.get("allowed") or [])
    enabled = set(settings.get("enabled_setups") or SU.INTRADAY_SETUPS)
    bar_t = pd.to_datetime(today["timestamp"].iloc[-1]).time()
    for s in found:
        if s.setup_type not in enabled:
            continue
        if s.family not in allowed:
            out["skipped"].append(f"{s.setup_type} {s.direction}: {s.family} setups not allowed on a {day['day_type']} day")
            continue
        if expiry_day and s.family == "reversal":
            out["skipped"].append(f"{s.setup_type} {s.direction}: expiry day allows breakouts only")
            continue
        why = alignment_block(s, day, settings.get("alignment", "off"))
        if why:
            out["skipped"].append(f"{s.setup_type} {s.direction}: {why}")
            continue
        SU.score_setup(s, day=day, oi=oi, lv=lv, bar_time=bar_t)
        min_score = float(settings.get("min_score_expiry", 70) if expiry_day else settings.get("min_score", 55))
        if s.status == "trigger" and s.score < min_score:
            out["skipped"].append(f"{s.setup_type} {s.direction}: score {s.score:.0f} below {min_score}")
            continue
        out["setups"].append(s)
    return out


def analyse_positional(*, now: datetime, daily: pd.DataFrame, chain, vix: Optional[float], settings: dict) -> dict:
    oi = oi_profile(chain) if chain else {}
    found = SU.detect_daily(daily)
    out = {"session": now.date().isoformat(), "oi": oi, "setups": [], "skipped": []}
    for s in found:
        SU.score_setup(s, day={"vix": {"label": None}}, oi=oi, lv=None)
        out["setups"].append(s)
    return out


def build_option_plan(s: SU.Setup, chain, *, now: datetime, settings: dict, mode: str,
                      expiry_day: bool, lot_size: int, daily_pnl: float = 0.0,
                      open_risk: float = 0.0, goal: Optional[float] = None) -> dict:
    """Best strike for a spot setup and the sized plan. {'ok': False, 'reason'} when nothing fits."""
    spot = chain.spot
    if mode == "intraday" and settings.get("exit_style") == "scalp":
        return scalp_option_plan(chain, s.direction, settings=settings, lot_size=lot_size,
                                 daily_pnl=daily_pnl, open_risk=open_risk, goal=goal)
    tgt, sl = s.spot_t1 if mode == "intraday" else s.spot_t2, s.spot_sl
    # rank against the T1 move for intraday (most trades exit half there), T2 for positional
    if (s.direction == "CE" and not (sl < spot < tgt)) or (s.direction == "PE" and not (tgt < spot < sl)):
        return {"ok": False, "reason": "Spot already beyond the setup's stop or target"}
    ranking = rank_strikes(chain, direction=s.direction, spot_target=tgt, spot_sl=sl, now=now,
                           settings=settings, mode=mode, expiry_day=expiry_day)
    best = ranking["best"]
    if not best:
        reasons = sorted({r["rejected"] for r in ranking["rejected"]})[:3]
        return {"ok": False, "reason": "No strike passes: " + ("; ".join(reasons) or "none in the delta band"),
                "ranking": ranking}
    q = chain.get(best["strike"], s.direction)
    prem = premium_levels(q, chain, spot_levels={"sl": s.spot_sl, "t1": s.spot_t1, "t2": s.spot_t2},
                          now=now, settings=settings, mode=mode)
    entry = best["entry"]
    p_sl = min(prem.get("sl", best["premium_sl"]), entry - 0.05)
    plan = plan_trade(entry=entry, sl=p_sl, t1=prem.get("t1"), t2=prem.get("t2"), settings=settings,
                      lot_size=lot_size, goal=goal, daily_pnl=daily_pnl, open_risk=open_risk)
    return {"ok": plan.get("ok", False), "reason": plan.get("reason"), "strike": best, "plan": plan,
            "ranking": {"delta_band": ranking["delta_band"], "top": ranking["ranked"][:3],
                        "rejected": ranking["rejected"][:6]}}


def atm_quote(chain, side: str, settings: dict, strike: Optional[float] = None) -> tuple[Optional[object], str]:
    """The ATM option (or `strike`) if it is tradable; otherwise the nearest liquid neighbour."""
    atm = float(strike) if strike else chain.atm_strike()
    if atm is None:
        return None, "Empty option chain"
    ks = sorted(chain.strikes(), key=lambda k: (abs(k - atm), k))[:3]
    why = "ATM option not quoted"
    for k in ks:
        q = chain.get(k, side)
        if not q:
            continue
        if q.ltp < float(settings["min_premium"]):
            why = f"{k:.0f} {side} premium below ₹{settings['min_premium']}"
            continue
        if q.spread_pct is not None and q.spread_pct > float(settings["max_spread_pct"]):
            why = f"{k:.0f} {side} spread {q.spread_pct:.1f}% over {settings['max_spread_pct']}%"
            continue
        return q, ""
    return None, why


def scalp_option_plan(chain, side: str, *, settings: dict, lot_size: int, daily_pnl: float = 0.0,
                      open_risk: float = 0.0, goal: Optional[float] = None,
                      strike: Optional[float] = None) -> dict:
    """Scalp exit profile: ATM strike, fixed premium target/stop sized on the same risk limits."""
    from backend.services.index_options.sizing import plan_scalp

    q, why = atm_quote(chain, side, settings, strike)
    if q is None:
        return {"ok": False, "reason": why}
    entry = q.ask if q.ask > 0 else q.ltp
    plan = plan_scalp(entry=entry, settings=settings, lot_size=lot_size, goal=goal,
                      daily_pnl=daily_pnl, open_risk=open_risk)
    best = {
        "strike": q.strike, "side": q.side, "security_id": q.security_id, "ltp": q.ltp, "bid": q.bid,
        "ask": q.ask, "oi": q.oi, "entry": round(entry, 2),
        "iv": round(q.iv * 100, 2) if q.iv else None,
        "delta": round(q.delta, 3) if q.delta is not None else None,
        "theta": round(q.theta, 2) if q.theta is not None else None,
        "spread_pct": round(q.spread_pct, 2) if q.spread_pct is not None else None,
        "premium_sl": plan.get("sl"), "premium_target": plan.get("t1"),
    }
    return {"ok": plan.get("ok", False), "reason": plan.get("reason"), "strike": best, "plan": plan,
            "exit_style": "scalp", "ranking": {"delta_band": None, "top": [best], "rejected": []}}
