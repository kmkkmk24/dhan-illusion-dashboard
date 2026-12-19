"""
Price-action setups for index option buying. Each detector looks at CLOSED candles only and
returns Setup objects with spot levels; the scanner turns them into option trades.

Intraday (5m bars, 15m-style bias from the day type):
  ORB      opening-range breakout (first 15 min range breaks with a strong close)
  VWAP_PB  pullback to VWAP / EMA20 that holds in a trending day
  BRK_RT   break of a strong level, retest from the other side, then continuation
  TRAP     liquidity sweep beyond a strong level that is reclaimed (failed breakout)
Positional (daily bars, 1-3 weeks):
  D_PB     pullback to the daily EMA20 in an established trend that resumes
  D_BRK    close beyond the 20-day range with expansion

status "trigger" = entry now at market; "forming" = watch this level (alert only).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from typing import Optional

import pandas as pd

from backend.services.index_options.levels import SessionLevels

INTRADAY_SETUPS = ("ORB", "VWAP_PB", "BRK_RT", "TRAP")
POSITIONAL_SETUPS = ("D_PB", "D_BRK")
FAMILY = {"ORB": "trend", "VWAP_PB": "trend", "BRK_RT": "trend", "TRAP": "reversal",
          "D_PB": "trend", "D_BRK": "trend"}
LABELS = {
    "ORB": "Opening-range breakout", "VWAP_PB": "VWAP pullback", "BRK_RT": "Break & retest",
    "TRAP": "Trap reversal", "D_PB": "Daily trend pullback", "D_BRK": "Daily range breakout",
}
ORB_VALID_UNTIL = time(11, 30)


@dataclass
class Setup:
    setup_type: str
    direction: str                 # CE | PE
    status: str                    # trigger | forming
    trigger: float                 # spot entry (trigger) or level to watch (forming)
    spot_sl: float
    spot_t1: float
    spot_t2: float
    bar_time: str
    level: Optional[float] = None  # the price-action level the setup is built on
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)

    @property
    def family(self) -> str:
        return FAMILY[self.setup_type]

    @property
    def risk_points(self) -> float:
        return abs(self.trigger - self.spot_sl)

    def to_dict(self) -> dict:
        return {
            "setup_type": self.setup_type, "label": LABELS[self.setup_type], "family": self.family,
            "direction": self.direction, "status": self.status, "trigger": round(self.trigger, 2),
            "spot_sl": round(self.spot_sl, 2), "spot_t1": round(self.spot_t1, 2),
            "spot_t2": round(self.spot_t2, 2), "level": round(self.level, 2) if self.level else None,
            "bar_time": self.bar_time, "score": round(self.score, 1), "reasons": self.reasons,
            "risk_points": round(self.risk_points, 2),
        }


# ── helpers ───────────────────────────────────────────────────────────────

def atr(df: pd.DataFrame, period: int = 14) -> Optional[float]:
    if df is None or len(df) < 3:
        return None
    h, lo, c = df["high"].astype(float), df["low"].astype(float), df["close"].astype(float)
    tr = pd.concat([h - lo, (h - c.shift()).abs(), (lo - c.shift()).abs()], axis=1).max(axis=1)
    return float(tr.ewm(alpha=1 / period, adjust=False).mean().iloc[-1])


def ema(series: pd.Series, span: int) -> pd.Series:
    return series.astype(float).ewm(span=span, adjust=False).mean()


def _bull(bar) -> bool:
    return float(bar["close"]) > float(bar["open"])


def _bear(bar) -> bool:
    return float(bar["close"]) < float(bar["open"])


def _close_pos(bar) -> float:
    """Where the close sits in the bar's range: 1 = at the high, 0 = at the low."""
    rng = float(bar["high"]) - float(bar["low"])
    return (float(bar["close"]) - float(bar["low"])) / rng if rng > 0 else 0.5


def _t(bar) -> str:
    return pd.to_datetime(bar["timestamp"]).strftime("%Y-%m-%d %H:%M")


def choose_targets(direction: str, entry: float, sl: float, lv: Optional[SessionLevels],
                   min_t1_r: float = 0.8) -> tuple[float, float, list[str]]:
    """T1/T2 at the next strong levels in the trade direction, bounded by R multiples."""
    r = abs(entry - sl)
    sign = 1 if direction == "CE" else -1
    notes: list[str] = []
    levels = []
    if lv:
        levels = sorted(
            (x for x in lv.levels if x.strength >= 2 and sign * (x.price - entry) > 0),
            key=lambda x: sign * (x.price - entry),
        )
    t1 = t2 = None
    for x in levels:
        d = sign * (x.price - entry)
        if t1 is None and d >= min_t1_r * r:
            t1 = x.price
            notes.append(f"T1 at {'/'.join(x.tags)} {x.price:.0f}")
        elif t1 is not None and d >= max(1.6 * r, sign * (t1 - entry) + 0.5 * r):
            t2 = x.price
            notes.append(f"T2 at {'/'.join(x.tags)} {x.price:.0f}")
            break
    t1 = t1 if t1 is not None else entry + sign * r
    t2 = t2 if t2 is not None else entry + sign * 2 * r
    cap = entry + sign * 3.5 * r
    t2 = min(t2, cap) if sign > 0 else max(t2, cap)
    return t1, t2, notes


def _mk(setup_type, direction, status, trigger, sl, bar, lv, level=None, reasons=None) -> Setup:
    t1, t2, notes = choose_targets(direction, trigger, sl, lv)
    return Setup(setup_type=setup_type, direction=direction, status=status, trigger=trigger,
                 spot_sl=sl, spot_t1=t1, spot_t2=t2, bar_time=_t(bar), level=level,
                 reasons=list(reasons or []) + notes)


# ── intraday detectors ────────────────────────────────────────────────────

def detect_orb(bars: pd.DataFrame, lv: SessionLevels, a: float) -> list[Setup]:
    if not lv.or_complete or lv.or_high is None or len(bars) < 2:
        return []
    last, prev = bars.iloc[-1], bars.iloc[-2]
    if pd.to_datetime(last["timestamp"]).time() > ORB_VALID_UNTIL:
        return []
    hi, lo = lv.or_high, lv.or_low
    width = hi - lo
    mid = (hi + lo) / 2
    c, pc = float(last["close"]), float(prev["close"])
    out = []
    if c > hi >= pc and _close_pos(last) >= 0.6:
        sl = (mid if width > 1.2 * a else lo) - 0.1 * a
        out.append(_mk("ORB", "CE", "trigger", c, sl, last, lv, hi,
                       [f"Closed above opening-range high {hi:.0f} with a strong candle"]))
    elif c < lo <= pc and _close_pos(last) <= 0.4:
        sl = (mid if width > 1.2 * a else hi) + 0.1 * a
        out.append(_mk("ORB", "PE", "trigger", c, sl, last, lv, lo,
                       [f"Closed below opening-range low {lo:.0f} with a strong candle"]))
    else:
        if 0 <= hi - c <= 0.3 * a:
            out.append(_mk("ORB", "CE", "forming", hi, (mid if width > 1.2 * a else lo) - 0.1 * a,
                           last, lv, hi, [f"Pressing the opening-range high {hi:.0f}"]))
        if 0 <= c - lo <= 0.3 * a:
            out.append(_mk("ORB", "PE", "forming", lo, (mid if width > 1.2 * a else hi) + 0.1 * a,
                           last, lv, lo, [f"Pressing the opening-range low {lo:.0f}"]))
    return out


def detect_vwap_pullback(bars: pd.DataFrame, vwap: pd.Series, ema20: pd.Series, a: float,
                         day: dict, lv: SessionLevels) -> list[Setup]:
    if len(bars) < 6 or vwap.isna().iloc[-1]:
        return []
    last, prev = bars.iloc[-1], bars.iloc[-2]
    v, e = float(vwap.iloc[-1]), float(ema20.iloc[-1])
    c = float(last["close"])
    recent = bars.iloc[-3:]
    out = []
    bullish_day = day.get("day_type") == "trend_up" or (day.get("bias") == "bullish" and (day.get("er") or 0) >= 0.25)
    bearish_day = day.get("day_type") == "trend_down" or (day.get("bias") == "bearish" and (day.get("er") or 0) >= 0.25)
    if bullish_day and c > v and c > e:
        low = float(recent["low"].min())
        if low <= max(v, e) + 0.15 * a and low >= v - 0.5 * a and _bull(last) and c > float(prev["high"]):
            out.append(_mk("VWAP_PB", "CE", "trigger", c, low - 0.1 * a, last, lv, v,
                           [f"Pulled back to VWAP {v:.0f} / EMA20 {e:.0f} and resumed up"]))
    if bearish_day and c < v and c < e:
        high = float(recent["high"].max())
        if high >= min(v, e) - 0.15 * a and high <= v + 0.5 * a and _bear(last) and c < float(prev["low"]):
            out.append(_mk("VWAP_PB", "PE", "trigger", c, high + 0.1 * a, last, lv, v,
                           [f"Pulled back to VWAP {v:.0f} / EMA20 {e:.0f} and resumed down"]))
    return out


def detect_break_retest(bars: pd.DataFrame, lv: SessionLevels, a: float, min_strength: int = 3) -> list[Setup]:
    if len(bars) < 6:
        return []
    last, prev = bars.iloc[-1], bars.iloc[-2]
    c = float(last["close"])
    closes = bars["close"].astype(float).tolist()
    out = []
    for L in (x for x in lv.levels if x.strength >= min_strength and abs(x.price - c) <= 2.5 * a):
        p = L.price
        window = range(max(1, len(bars) - 12), len(bars) - 2)
        broke_up = any(closes[i] > p + 0.05 * a and closes[i - 1] <= p for i in window)
        broke_dn = any(closes[i] < p - 0.05 * a and closes[i - 1] >= p for i in window)
        recent = bars.iloc[-3:]
        tag = "/".join(L.tags)
        if broke_up and c > p:
            retest = float(recent["low"].min()) <= p + 0.15 * a and float(recent["close"].min()) > p - 0.05 * a
            if retest and _bull(last) and c > float(prev["high"]):
                sl = min(float(recent["low"].min()), p) - 0.15 * a
                out.append(_mk("BRK_RT", "CE", "trigger", c, sl, last, lv, p,
                               [f"Broke {tag} {p:.0f}, retested it as support and turned up"]))
            elif not retest and c - p <= 0.3 * a:
                out.append(_mk("BRK_RT", "CE", "forming", p, p - 0.3 * a, last, lv, p,
                               [f"Broke {tag} {p:.0f}; watch for a retest that holds"]))
        if broke_dn and c < p:
            retest = float(recent["high"].max()) >= p - 0.15 * a and float(recent["close"].max()) < p + 0.05 * a
            if retest and _bear(last) and c < float(prev["low"]):
                sl = max(float(recent["high"].max()), p) + 0.15 * a
                out.append(_mk("BRK_RT", "PE", "trigger", c, sl, last, lv, p,
                               [f"Broke {tag} {p:.0f}, retested it as resistance and turned down"]))
            elif not retest and p - c <= 0.3 * a:
                out.append(_mk("BRK_RT", "PE", "forming", p, p + 0.3 * a, last, lv, p,
                               [f"Broke {tag} {p:.0f}; watch for a retest that fails"]))
    return out


def detect_trap(bars: pd.DataFrame, lv: SessionLevels, a: float, min_strength: int = 3) -> list[Setup]:
    if len(bars) < 5:
        return []
    last = bars.iloc[-1]
    c = float(last["close"])
    recent = bars.iloc[-3:]
    before = bars.iloc[:-3]
    out = []
    for L in (x for x in lv.levels if x.strength >= min_strength and abs(x.price - c) <= 2.0 * a):
        p, tag = L.price, "/".join(L.tags)
        sweep_low = float(recent["low"].min())
        if (sweep_low < p - 0.1 * a and c > p + 0.05 * a and _bull(last) and _close_pos(last) >= 0.6
                and (before.empty or float(before["close"].iloc[-1]) > p)):
            out.append(_mk("TRAP", "CE", "trigger", c, sweep_low - 0.1 * a, last, lv, p,
                           [f"Swept below {tag} {p:.0f} to {sweep_low:.0f} and reclaimed it (bear trap)"]))
        sweep_high = float(recent["high"].max())
        if (sweep_high > p + 0.1 * a and c < p - 0.05 * a and _bear(last) and _close_pos(last) <= 0.4
                and (before.empty or float(before["close"].iloc[-1]) < p)):
            out.append(_mk("TRAP", "PE", "trigger", c, sweep_high + 0.1 * a, last, lv, p,
                           [f"Swept above {tag} {p:.0f} to {sweep_high:.0f} and lost it (bull trap)"]))
    return out


# ── positional detectors (daily) ──────────────────────────────────────────

def detect_daily(daily: pd.DataFrame) -> list[Setup]:
    if daily is None or len(daily) < 60:
        return []
    df = daily.reset_index(drop=True)
    close = df["close"].astype(float)
    e20, e50 = ema(close, 20), ema(close, 50)
    a = atr(df) or 0.0
    if a <= 0:
        return []
    last, prev = df.iloc[-1], df.iloc[-2]
    c = float(last["close"])
    slope50 = float(e50.iloc[-1] - e50.iloc[-6])
    out: list[Setup] = []
    recent = df.iloc[-4:]

    up = float(e20.iloc[-1]) > float(e50.iloc[-1]) and slope50 > 0 and c > float(e50.iloc[-1])
    dn = float(e20.iloc[-1]) < float(e50.iloc[-1]) and slope50 < 0 and c < float(e50.iloc[-1])
    if up and float(recent["low"].min()) <= float(e20.iloc[-1]) + 0.25 * a and _bull(last) and c > float(prev["high"]):
        sl = max(float(recent["low"].min()) - 0.2 * a, c - 1.8 * a)
        out.append(_daily_setup("D_PB", "CE", c, sl, last, df, [f"Daily uptrend pulled back to EMA20 {e20.iloc[-1]:.0f} and resumed"]))
    if dn and float(recent["high"].max()) >= float(e20.iloc[-1]) - 0.25 * a and _bear(last) and c < float(prev["low"]):
        sl = min(float(recent["high"].max()) + 0.2 * a, c + 1.8 * a)
        out.append(_daily_setup("D_PB", "PE", c, sl, last, df, [f"Daily downtrend rallied to EMA20 {e20.iloc[-1]:.0f} and resumed down"]))

    hi20 = float(df["high"].iloc[-21:-1].max())
    lo20 = float(df["low"].iloc[-21:-1].min())
    rng = float(last["high"] - last["low"])
    if c > hi20 and rng >= 1.1 * a and _close_pos(last) >= 0.7:
        sl = max(float(last["low"]) - 0.1 * a, c - 1.8 * a)
        out.append(_daily_setup("D_BRK", "CE", c, sl, last, df, [f"Closed above the 20-day high {hi20:.0f} on a wide-range day"]))
    if c < lo20 and rng >= 1.1 * a and _close_pos(last) <= 0.3:
        sl = min(float(last["high"]) + 0.1 * a, c + 1.8 * a)
        out.append(_daily_setup("D_BRK", "PE", c, sl, last, df, [f"Closed below the 20-day low {lo20:.0f} on a wide-range day"]))
    return out


def _daily_setup(kind, direction, entry, sl, bar, df, reasons) -> Setup:
    r = abs(entry - sl)
    sign = 1 if direction == "CE" else -1
    # T1 at the last 20-day swing extreme if it is at least 1R away, else 1.5R; T2 at 3R
    ext = float(df["high"].iloc[-21:-1].max()) if sign > 0 else float(df["low"].iloc[-21:-1].min())
    t1 = ext if sign * (ext - entry) >= r else entry + sign * 1.5 * r
    t2 = entry + sign * max(3.0 * r, 1.5 * abs(t1 - entry))
    return Setup(setup_type=kind, direction=direction, status="trigger", trigger=entry, spot_sl=sl,
                 spot_t1=t1, spot_t2=t2, bar_time=pd.to_datetime(bar["timestamp"]).strftime("%Y-%m-%d"),
                 reasons=reasons)


# ── scoring ───────────────────────────────────────────────────────────────

def score_setup(s: Setup, *, day: Optional[dict], oi: Optional[dict], lv: Optional[SessionLevels],
                bar_time: Optional[time] = None) -> Setup:
    """0-100 confluence score; also appends the reasons (and warnings) that moved it."""
    score = 50.0
    bull = s.direction == "CE"
    if day:
        dt = day.get("day_type")
        if (bull and dt == "trend_up") or (not bull and dt == "trend_down"):
            score += 12
            s.reasons.append("Day type agrees")
        elif (bull and dt == "trend_down") or (not bull and dt == "trend_up"):
            score -= 15 if s.family == "trend" else 5
            s.reasons.append("Against the day's trend")
        exp = day.get("expectation")
        if (exp == "trend_likely" and s.family == "trend") or (exp == "range_likely" and s.family == "reversal"):
            score += 5
        vix = (day.get("vix") or {}).get("label")
        if vix == "extreme":
            score -= 5
            s.reasons.append("India VIX extreme: premiums expensive")
    if oi:
        tilt = oi.get("tilt")
        if (bull and tilt == "bullish") or (not bull and tilt == "bearish"):
            score += 8
            s.reasons.append(f"OI tilt {tilt} (PCR {oi.get('pcr')})")
        elif tilt in ("bullish", "bearish"):
            score -= 8
            s.reasons.append(f"OI tilt against (PCR {oi.get('pcr')})")
        wall = oi.get("call_wall") if bull else oi.get("put_wall")
        if wall and s.status == "trigger":
            between = (s.trigger < wall < s.spot_t1) if bull else (s.spot_t1 < wall < s.trigger)
            if between:
                score -= 12
                s.reasons.append(f"{'Call' if bull else 'Put'} wall {wall:.0f} before T1")
    if lv and s.level:
        near = [x for x in lv.levels if abs(x.price - s.level) <= max(1.0, 0.0005 * s.level)]
        if near:
            score += min(12, 2 * max(x.strength for x in near))
    r = s.risk_points
    if r > 0 and abs(s.spot_t1 - s.trigger) / r >= 1.0:
        score += 5
    if bar_time and bar_time >= time(14, 0):
        score -= 5
    s.score = max(0.0, min(100.0, score))
    return s
