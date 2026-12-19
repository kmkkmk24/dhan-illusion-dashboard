"""
Exit rules for one managed option position (pure functions, no I/O).

Money rules (checked on every price):
  * loss stop: exit when the open loss reaches min(loss_per_lot x lots, loss_cap) (either may be 0 = off)
  * profit lock (step lock): once the peak open profit reaches trail_start, lock trail_lock; every further
    trail_step of peak profit raises the lock by trail_step; exit when the open profit falls to the lock.
    The lock only ever rises. "Stop to cost" sets the lock to at least 0.
Index-level rule (checked on each closed 15-minute candle of the index):
  * long CE exits when the candle closes below the level; long PE when it closes above it.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Optional

TICK = 0.05

RULE_KEYS = ("loss_per_lot", "loss_cap", "trail_start", "trail_lock", "trail_step", "level", "level_on",
             "level_auto", "backup_premium", "backup_level", "expiry_tight", "expiry_trail_start",
             "expiry_trail_lock", "expiry_trail_step")


@dataclass
class Rules:
    loss_per_lot: float = 1500.0
    loss_cap: float = 3000.0
    trail_start: float = 2000.0
    trail_lock: float = 1000.0
    trail_step: float = 1000.0
    level: Optional[float] = None          # index level for the 15-minute close stop
    level_on: bool = True
    level_auto: bool = True                # level set by the auto calculation (False once you edit it)
    level_reason: str = ""
    backup_premium: bool = True
    backup_level: bool = True
    # on the option's expiry day the step lock uses these instead (gamma: gains vanish fast)
    expiry_tight: bool = True
    expiry_trail_start: float = 1000.0
    expiry_trail_lock: float = 500.0
    expiry_trail_step: float = 500.0

    @classmethod
    def from_settings(cls, s: dict) -> "Rules":
        return cls(loss_per_lot=float(s.get("loss_per_lot") or 0), loss_cap=float(s.get("loss_cap") or 0),
                   trail_start=float(s.get("trail_start") or 0), trail_lock=float(s.get("trail_lock") or 0),
                   trail_step=float(s.get("trail_step") or 0), level_on=bool(s.get("level_stop", True)),
                   backup_premium=bool(s.get("backup_premium", True)),
                   backup_level=bool(s.get("backup_level", True)),
                   expiry_tight=bool(s.get("expiry_tight_lock", True)),
                   expiry_trail_start=float(s.get("expiry_trail_start") or 0),
                   expiry_trail_lock=float(s.get("expiry_trail_lock") or 0),
                   expiry_trail_step=float(s.get("expiry_trail_step") or 0))

    def for_day(self, is_expiry_day: bool) -> "Rules":
        """The rules in force today: on expiry day (when on) the tighter step lock replaces the normal one."""
        if not (is_expiry_day and self.expiry_tight):
            return self
        r = Rules.from_dict(self.to_dict())
        r.trail_start, r.trail_lock, r.trail_step = self.expiry_trail_start, self.expiry_trail_lock, self.expiry_trail_step
        return r

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "Rules":
        base = cls()
        for k, v in (d or {}).items():
            if hasattr(base, k):
                setattr(base, k, v)
        return base

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class State:
    peak_profit: float = 0.0
    lock: Optional[float] = None           # locked open profit in rupees (None = no lock yet)
    notes: list = field(default_factory=list)
    # a lock you set by hand (lock tile): the step lock then rises from it, counting peak profit made after it
    manual_lock: Optional[float] = None
    manual_peak: Optional[float] = None

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "State":
        d = d or {}

        def f(k):
            return None if d.get(k) is None else float(d[k])

        return cls(peak_profit=float(d.get("peak_profit") or 0.0), lock=f("lock"), notes=list(d.get("notes") or []),
                   manual_lock=f("manual_lock"), manual_peak=f("manual_peak"))

    def to_dict(self) -> dict:
        return asdict(self)


def round_tick(x: float) -> float:
    return round(max(TICK, round(float(x) / TICK) * TICK), 2)


def loss_limit(r: Rules, lots: float) -> Optional[float]:
    """Rupee loss that triggers the stop (the smaller of the two that are on), None if both are off."""
    opts = [x for x in ((r.loss_per_lot or 0) * lots, r.loss_cap or 0) if x > 0]
    return min(opts) if opts else None


def lock_for_peak(r: Rules, peak: float) -> Optional[float]:
    if not r.trail_start or r.trail_start <= 0 or peak < r.trail_start:
        return None
    steps = math.floor((peak - r.trail_start) / r.trail_step) if r.trail_step and r.trail_step > 0 else 0
    return float(r.trail_lock or 0) + steps * float(r.trail_step or 0)


@dataclass
class Decision:
    exit: bool = False
    reason: str = ""
    pnl: float = 0.0
    lock_changed: bool = False


def check_money(r: Rules, st: State, *, avg: float, qty: int, lot_size: int, ltp: float) -> Decision:
    """Update peak/lock with this price and say whether to exit. Mutates `st`."""
    pnl = (ltp - avg) * qty
    d = Decision(pnl=pnl)
    lots = qty / lot_size if lot_size else 0
    lim = loss_limit(r, lots)
    if lim is not None and pnl <= -lim:
        d.exit, d.reason = True, f"loss stop ₹{lim:,.0f}"
        return d
    st.peak_profit = max(st.peak_profit, pnl)
    if st.manual_lock is not None and st.manual_peak is not None:
        steps = math.floor((st.peak_profit - st.manual_peak) / r.trail_step) if r.trail_step and r.trail_step > 0 else 0
        new_lock = st.manual_lock + max(0, steps) * float(r.trail_step or 0)
    else:
        new_lock = lock_for_peak(r, st.peak_profit)
    if new_lock is not None and (st.lock is None or new_lock > st.lock):
        st.lock = new_lock
        d.lock_changed = True
    if st.lock is not None and pnl <= st.lock:
        d.exit, d.reason = True, f"profit lock ₹{st.lock:,.0f}" if st.lock > 0 else "stop at cost"
    return d


def level_hit(side: str, level: Optional[float], close: Optional[float]) -> bool:
    if level is None or close is None:
        return False
    return close < level if side == "CE" else close > level


def backup_trigger(r: Rules, st: State, *, avg: float, qty: int, lot_size: int) -> Optional[float]:
    """Premium price for the Dhan stop order: the higher of the loss-stop price and the profit-lock price."""
    if qty <= 0:
        return None
    prices = []
    lim = loss_limit(r, qty / lot_size if lot_size else 0)
    if lim is not None:
        prices.append(avg - lim / qty)
    if st.lock is not None:
        prices.append(avg + st.lock / qty)
    prices = [p for p in prices if p > TICK]
    return round_tick(max(prices)) if prices else None
