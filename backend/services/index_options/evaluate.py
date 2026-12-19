"""
Spot-level trade simulation for the backtester: half at T1, stop to cost, runner to T2, square-off.
Results are in R (multiples of the spot risk). A bar that touches both the stop and a target counts
as the stop (conservative).
"""

from __future__ import annotations

import logging
from datetime import time
from typing import Optional

import pandas as pd

logger = logging.getLogger(__name__)


def simulate_spot(direction: str, entry: float, sl: float, t1: float, t2: float, bars: pd.DataFrame,
                  *, t1_fraction: float = 0.5, squareoff: Optional[time] = time(15, 15),
                  time_stop_bars: Optional[int] = None) -> dict:
    """Walk bars after entry. Returns result_r, t1_hit, mfe_r, mae_r, exit_reason, exit_time."""
    sign = 1 if direction == "CE" else -1
    r = abs(entry - sl)
    if r <= 0 or bars is None or bars.empty:
        return {"result_r": None, "eval_status": "no_data"}
    stop = sl
    t1_done = False
    booked = 0.0
    mfe = mae = 0.0
    for i, (_, b) in enumerate(bars.iterrows()):
        ts = pd.to_datetime(b["timestamp"])
        hi, lo = float(b["high"]), float(b["low"])
        fav = (hi - entry) * sign if sign > 0 else (entry - lo)
        adv = (entry - lo) if sign > 0 else (hi - entry)
        mfe, mae = max(mfe, fav / r), max(mae, adv / r)
        hit_stop = lo <= stop if sign > 0 else hi >= stop
        if hit_stop:
            res = booked + (1 - (t1_fraction if t1_done else 0)) * (stop - entry) * sign / r
            return _done(res, t1_done, mfe, mae, "stop at cost" if t1_done else "stop", ts)
        if not t1_done and ((hi >= t1) if sign > 0 else (lo <= t1)):
            t1_done = True
            booked = t1_fraction * abs(t1 - entry) / r
            stop = entry
        if t1_done and ((hi >= t2) if sign > 0 else (lo <= t2)):
            res = booked + (1 - t1_fraction) * abs(t2 - entry) / r
            return _done(res, True, mfe, mae, "T2", ts)
        if time_stop_bars and not t1_done and i + 1 >= time_stop_bars and mfe < 0.5:
            c = float(b["close"])
            return _done((c - entry) * sign / r, False, mfe, mae, "time stop", ts)
        if squareoff and ts.time() >= squareoff:
            c = float(b["close"])
            res = booked + (1 - (t1_fraction if t1_done else 0)) * (c - entry) * sign / r
            return _done(res, t1_done, mfe, mae, "square-off", ts)
    last = bars.iloc[-1]
    c = float(last["close"])
    res = booked + (1 - (t1_fraction if t1_done else 0)) * (c - entry) * sign / r
    out = _done(res, t1_done, mfe, mae, "open", pd.to_datetime(last["timestamp"]))
    out["eval_status"] = "open"
    return out


def _done(res: float, t1: bool, mfe: float, mae: float, reason: str, ts) -> dict:
    status = "win" if res > 0.05 else "loss" if res < -0.05 else "breakeven"
    return {"result_r": round(res, 3), "t1_hit": t1, "mfe_r": round(mfe, 2), "mae_r": round(mae, 2),
            "exit_reason": reason, "exit_time": ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts,
            "eval_status": status}


def _stats(rs: list[float]) -> dict:
    if not rs:
        return {"n": 0}
    wins = [x for x in rs if x > 0.05]
    losses = [x for x in rs if x < -0.05]
    gross_w, gross_l = sum(wins), -sum(losses)
    return {
        "n": len(rs), "win_rate": round(len(wins) / len(rs) * 100, 1), "avg_r": round(sum(rs) / len(rs), 3),
        "total_r": round(sum(rs), 2), "profit_factor": round(gross_w / gross_l, 2) if gross_l else None,
        "best_r": round(max(rs), 2), "worst_r": round(min(rs), 2),
    }
