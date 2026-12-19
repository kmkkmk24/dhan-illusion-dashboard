"""
Index Trading settings: defaults <- config.yaml `index_options:` <- user overrides saved from the
dashboard (data/index_options/settings.json).

The first block is the trade controller (take / manage / exit Nifty and Sensex option positions).
The rest feeds the hidden backtester (signal research only; nothing live uses it).
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    # ── trade controller ──
    "controller_enabled": False,     # master switch: nothing is picked up, changed or sold while off
    "underlyings": ["NIFTY", "SENSEX"],   # option positions on these indices are managed
    # default rules applied to every position the moment it is picked up (editable per position)
    "loss_per_lot": 1500.0,          # exit when the open loss reaches this per lot ...
    "loss_cap": 3000.0,              # ... or this for the whole position, whichever comes first (0 = off)
    "trail_start": 2000.0,           # profit lock starts when open profit reaches this (0 = off)
    "trail_lock": 1000.0,            # first locked profit
    "trail_step": 1000.0,            # every further +step of peak profit raises the lock by step
    "expiry_tight_lock": True,       # on the option's expiry day use a tighter step lock (gamma)
    "expiry_trail_start": 1000.0,    # ... starts at this profit
    "expiry_trail_lock": 500.0,      # ... locks this first
    "expiry_trail_step": 500.0,      # ... and steps by this
    "level_stop": True,              # index-level stop on a 15-minute close beyond the level
    "level_atr_buffer": 0.25,        # auto level: swing +/- this x ATR(14, 15m)
    "level_wall_atr": 1.0,           # an OI wall within this x ATR beyond the swing moves the level past it
    "level_min_atr": 0.5,            # auto level kept at least this x ATR from the index ...
    "level_max_atr": 1.5,            # ... and at most this (beyond it the rupee stops are the real limit)
    # backups at Dhan (work even when this app is down)
    "backup_premium": True,          # premium stop order at the rupee stop / profit lock
    "backup_level": True,            # Dhan conditional order on the index level (emergency, see docs)
    "backup_level_extra_atr": 0.5,   # the Dhan level backup sits this x ATR beyond the app's level
    # exits
    "exit_limit_wait_s": 3.0,        # sell at the bid first; market for what is left after this
    "expiry_day_exit": True,         # exit every position on its expiry day at the square-off time
    "desk_product": "INTRADAY",      # default product for buys from the desk (INTRADAY | MARGIN)
    "telegram_buttons": False,       # Exit / Stop to cost / Book half buttons on Telegram alerts
    # ── money management ──
    "risk_per_trade": 3000.0,        # max INR lost if the premium SL is hit
    "daily_max_loss": 8000.0,        # no new entries once realised loss + open risk reaches this
    "capital": 0.0,                  # premium outlay cap per trade in INR (0 = no cap)
    "lot_size": 65,                  # NIFTY lot size; refreshed from the instrument master later
    "strike_step": 50,
    # exits
    "t1_r": 1.0,                     # T1 at 1R when the setup has no level-based target
    "t2_r": 2.0,
    "t1_fraction": 0.5,              # book this share of lots at T1, SL to cost, trail the rest
    "max_premium_sl_pct": 40.0,      # reject strikes whose SL would cost more than this % of premium
    "min_premium_sl_pct": 12.0,      # stops tighter than this % of premium sit inside option noise: widened
    # greeks / pricing
    "risk_free_rate": 0.065,
    "intraday_hold_minutes": 45,     # expected time for an intraday move to play out
    "positional_hold_days": 7,
    "theta_budget_pct": 25.0,        # decay over the hold may eat at most this % of the expected gain
    # strike filters
    "delta_min_intraday": 0.45,
    "delta_max_intraday": 0.62,
    "delta_min_positional": 0.55,
    "delta_max_positional": 0.72,
    "delta_min_expiry_day": 0.40,
    "delta_max_expiry_day": 0.65,
    "min_premium": 5.0,
    "min_oi": 100000,
    "max_spread_pct": 3.0,
    # session rules
    "orb_minutes": 15,
    "no_entry_before": "09:30",
    "no_entry_after": "14:45",
    "expiry_no_entry_after": "14:30",
    "expiry_time_stop_minutes": 15,  # expiry day: exit if the move has not come within this time
    "squareoff_time": "15:15",
    # day type
    "cpr_narrow_pct": 0.10,          # CPR width as % of pivot: narrow -> trend day more likely
    "cpr_wide_pct": 0.30,            # wide -> sideways day more likely
    "trend_er_min": 0.35,            # efficiency ratio of today's 5m closes for a trend day
    "range_er_max": 0.20,
    "vix_low": 12.0,
    "vix_high": 18.0,
    "vix_extreme": 24.0,
    # trade selection (quality over quantity). Defaults from the 61-session real-premium backtest
    # (Aug-Nov 2026): TRAP lost heavily on range/mixed days and BRK_RT was flat, so they start off.
    "min_score": 65.0,               # triggers below this confluence score are skipped
    "min_score_expiry": 70.0,        # stricter on expiry day
    "enabled_setups": ["ORB", "VWAP_PB"],   # available: ORB, VWAP_PB, BRK_RT, TRAP
    "alignment": "bias",             # off | bias (trend setups only with the day's VWAP side) | trend_day
    "max_trades_per_day": 2,         # 0 = no cap; counts intraday triggers per session
    # intraday exit style: "levels" = premium SL/T1/T2 from spot levels, 50% at T1, trail the rest;
    # "scalp" = ATM strike, fixed premium points: exit everything at +target or -stop, time stop
    "exit_style": "levels",
    "scalp_target_pts": 30.0,
    "scalp_sl_pts": 25.0,
    "scalp_time_stop_min": 60,       # exit a scalp that has not reached target or stop by then (0 = off)
    # monitoring
    "monitor_seconds": 5,           # open trades are checked this often (stops also sit at the broker)
    # alerts
    "telegram_alerts": True,
    "alert_forming": True,           # also alert "setup forming" (watch the level), not only triggers
    # positional: exit the day before these (RBI policy, Budget, ...), "YYYY-MM-DD label"
    "event_dates": [],
    # default profit goal used for the suggested lots on alerts (0 = size to the risk limit)
    "default_goal": 0.0,
}

_LIMITS = {
    "risk_per_trade": (100.0, 1_000_000.0),
    "daily_max_loss": (100.0, 5_000_000.0),
    "capital": (0.0, 100_000_000.0),
    "t1_fraction": (0.1, 0.9),
    "theta_budget_pct": (1.0, 100.0),
    "max_premium_sl_pct": (5.0, 90.0),
    "min_premium_sl_pct": (0.0, 50.0),
    "monitor_seconds": (3, 60),
    "min_score": (0.0, 100.0),
    "min_score_expiry": (0.0, 100.0),
    "max_trades_per_day": (0, 20),
    "scalp_target_pts": (2.0, 500.0),
    "scalp_sl_pts": (2.0, 500.0),
    "scalp_time_stop_min": (0, 375),
    "loss_per_lot": (0.0, 1_000_000.0),
    "loss_cap": (0.0, 5_000_000.0),
    "trail_start": (0.0, 5_000_000.0),
    "trail_lock": (0.0, 5_000_000.0),
    "trail_step": (0.0, 5_000_000.0),
    "expiry_trail_start": (0.0, 5_000_000.0),
    "expiry_trail_lock": (0.0, 5_000_000.0),
    "expiry_trail_step": (0.0, 5_000_000.0),
    "level_atr_buffer": (0.0, 3.0),
    "level_wall_atr": (0.0, 5.0),
    "level_min_atr": (0.0, 5.0),
    "level_max_atr": (0.1, 10.0),
    "backup_level_extra_atr": (0.0, 5.0),
    "exit_limit_wait_s": (0.5, 15.0),
}
_CHOICES = {"exit_style": ("levels", "scalp"), "alignment": ("off", "bias", "trend_day"),
            "desk_product": ("INTRADAY", "MARGIN")}


def _path() -> Path:
    from backend.config import DATA_DIR

    p = DATA_DIR / "index_options"
    p.mkdir(parents=True, exist_ok=True)
    return p / "settings.json"


def _user() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def get_settings() -> dict:
    from backend.config import get_config

    cfg = get_config().get("index_options") or {}
    out = dict(DEFAULTS)
    out.update({k: v for k, v in cfg.items() if k in DEFAULTS})
    out.update({k: v for k, v in _user().items() if k in DEFAULTS})
    return out


def save_settings(changes: dict) -> dict:
    """Validate and persist user overrides; unknown keys are ignored, numbers are clamped."""
    current = _user()
    for key, value in (changes or {}).items():
        if key not in DEFAULTS:
            continue
        default = DEFAULTS[key]
        if isinstance(default, list):
            items = value if isinstance(value, list) else str(value or "").replace(",", "\n").splitlines()
            value = [str(x).strip() for x in items if str(x).strip()]
        elif isinstance(default, bool):
            value = bool(value)
        elif isinstance(default, (int, float)):
            value = type(default)(float(value)) if isinstance(default, float) else int(float(value))
            lo, hi = _LIMITS.get(key, (None, None))
            if lo is not None:
                value = max(lo, min(hi, value))
        else:
            value = str(value).strip()
            if key in _CHOICES and value not in _CHOICES[key]:
                continue
        current[key] = value

    path = _path()
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(current, fh, indent=2)
    os.replace(tmp, path)
    return get_settings()
