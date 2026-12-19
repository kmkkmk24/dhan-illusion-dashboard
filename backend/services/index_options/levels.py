"""
Price-action levels for an index session: previous day H/L/C, CPR and floor pivots, previous
week H/L, opening range, session VWAP, intraday swing points, round numbers and OI walls.
Close levels are merged; a level touched by several methods carries more weight.

Inputs are plain DataFrames with columns timestamp, open, high, low, close[, volume].
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Optional

import pandas as pd

MARKET_OPEN = time(9, 15)

# How much each method counts for when levels merge (a judgement call; tune with the backtest).
WEIGHTS = {
    "PDH": 3, "PDL": 3, "PDC": 1, "PWH": 3, "PWL": 3,
    "ORH": 2, "ORL": 2, "TC": 2, "BC": 2, "P": 2,
    "R1": 1, "S1": 1, "R2": 1, "S2": 1,
    "VWAP": 2, "SWH": 2, "SWL": 2, "RN": 1,
    "CALL_WALL": 3, "PUT_WALL": 3,
}


@dataclass
class Level:
    price: float
    tags: list[str]
    strength: int

    def to_dict(self) -> dict:
        return {"price": round(self.price, 2), "tags": self.tags, "strength": self.strength}


@dataclass
class SessionLevels:
    session: date
    prev_high: Optional[float] = None
    prev_low: Optional[float] = None
    prev_close: Optional[float] = None
    pivot: Optional[float] = None
    tc: Optional[float] = None
    bc: Optional[float] = None
    cpr_width_pct: Optional[float] = None
    r1: Optional[float] = None
    s1: Optional[float] = None
    r2: Optional[float] = None
    s2: Optional[float] = None
    week_high: Optional[float] = None
    week_low: Optional[float] = None
    or_high: Optional[float] = None
    or_low: Optional[float] = None
    or_complete: bool = False
    vwap: Optional[float] = None
    vwap_source: str = "none"          # "futures" | "index_volume" | "twap" | "none"
    swing_highs: list[float] = field(default_factory=list)
    swing_lows: list[float] = field(default_factory=list)
    levels: list[Level] = field(default_factory=list)

    def resistance_above(self, px: float, min_strength: int = 1) -> Optional[Level]:
        ups = [lv for lv in self.levels if lv.price > px and lv.strength >= min_strength]
        return min(ups, key=lambda lv: lv.price) if ups else None

    def support_below(self, px: float, min_strength: int = 1) -> Optional[Level]:
        downs = [lv for lv in self.levels if lv.price < px and lv.strength >= min_strength]
        return max(downs, key=lambda lv: lv.price) if downs else None

    def to_dict(self) -> dict:
        out = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in self.__dict__.items()
               if k not in ("levels", "session", "swing_highs", "swing_lows")}
        out["session"] = self.session.isoformat()
        out["swing_highs"] = [round(x, 2) for x in self.swing_highs]
        out["swing_lows"] = [round(x, 2) for x in self.swing_lows]
        out["levels"] = [lv.to_dict() for lv in self.levels]
        return out


def _ts(df: pd.DataFrame) -> pd.Series:
    return pd.to_datetime(df["timestamp"])


def session_bars(df: Optional[pd.DataFrame], session: date) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    ts = _ts(df)
    return df.loc[ts.dt.date == session].reset_index(drop=True)


def cpr(high: float, low: float, close: float) -> dict:
    pivot = (high + low + close) / 3.0
    bc = (high + low) / 2.0
    tc = 2.0 * pivot - bc
    tc, bc = max(tc, bc), min(tc, bc)
    return {
        "pivot": pivot, "tc": tc, "bc": bc,
        "width_pct": (tc - bc) / pivot * 100.0 if pivot else None,
        "r1": 2 * pivot - low, "s1": 2 * pivot - high,
        "r2": pivot + (high - low), "s2": pivot - (high - low),
    }


def opening_range(bars: pd.DataFrame, minutes: int) -> tuple[Optional[float], Optional[float], bool]:
    """High/low of the first `minutes` of the session and whether that window has closed."""
    if bars.empty:
        return None, None, False
    ts = _ts(bars)
    day = ts.iloc[0].date()
    start = datetime.combine(day, MARKET_OPEN)
    end = start + timedelta(minutes=minutes)
    win = bars.loc[ts < end]
    if win.empty:
        return None, None, False
    # complete once a bar starting at/after the window end exists
    complete = bool((ts >= end).any())
    return float(win["high"].max()), float(win["low"].min()), complete


def session_vwap(bars: pd.DataFrame, futures_bars: Optional[pd.DataFrame] = None) -> tuple[Optional[float], str]:
    """
    VWAP needs real volume. The NIFTY index has none, so prefer futures bars of the same session;
    otherwise use index volume if present, else a time-weighted average of typical price (flagged).
    """
    for src, frame in (("futures", futures_bars), ("index_volume", bars)):
        if frame is None or frame.empty or "volume" not in frame:
            continue
        vol = frame["volume"].astype(float)
        if vol.sum() <= 0:
            continue
        tp = (frame["high"] + frame["low"] + frame["close"]).astype(float) / 3.0
        return float((tp * vol).sum() / vol.sum()), src
    if bars.empty:
        return None, "none"
    tp = (bars["high"] + bars["low"] + bars["close"]).astype(float) / 3.0
    return float(tp.mean()), "twap"


def running_vwap(bars: pd.DataFrame, futures_bars: Optional[pd.DataFrame] = None) -> tuple[pd.Series, str]:
    """VWAP as it stood at each bar of `bars` (same source preference as session_vwap)."""
    def cum(frame: pd.DataFrame) -> pd.Series:
        tp = (frame["high"] + frame["low"] + frame["close"]).astype(float) / 3.0
        vol = frame["volume"].astype(float)
        return (tp * vol).cumsum() / vol.cumsum().replace(0, float("nan"))

    if futures_bars is not None and not futures_bars.empty and futures_bars["volume"].astype(float).sum() > 0:
        f = futures_bars.assign(timestamp=_ts(futures_bars))
        series = pd.Series(cum(f).values, index=f["timestamp"])
        aligned = series.reindex(_ts(bars), method="ffill")
        return pd.Series(aligned.values, index=bars.index), "futures"
    if "volume" in bars and bars["volume"].astype(float).sum() > 0:
        return cum(bars), "index_volume"
    tp = (bars["high"] + bars["low"] + bars["close"]).astype(float) / 3.0
    return tp.expanding().mean(), "twap"


def swing_points(bars: pd.DataFrame, k: int = 3, lookback: int = 60) -> tuple[list[float], list[float]]:
    """Confirmed pivots: a high (low) that is the extreme of k bars on each side."""
    df = bars.tail(lookback).reset_index(drop=True)
    highs, lows = [], []
    for i in range(k, len(df) - k):
        win = df.iloc[i - k: i + k + 1]
        if df["high"].iloc[i] >= win["high"].max():
            highs.append(float(df["high"].iloc[i]))
        if df["low"].iloc[i] <= win["low"].min():
            lows.append(float(df["low"].iloc[i]))
    return highs, lows


def round_numbers(spot: float, step: float = 100.0, count: int = 2) -> list[float]:
    base = round(spot / step) * step
    return [base + i * step for i in range(-count, count + 1)]


def merge_levels(raw: list[tuple[float, str]], tolerance: float) -> list[Level]:
    """Cluster levels closer than `tolerance` points; cluster price is the strength-weighted mean."""
    out: list[Level] = []
    for px, tag in sorted((p, t) for p, t in raw if p is not None and p > 0):
        w = WEIGHTS.get(tag, 1)
        if out and px - out[-1].price <= tolerance:
            lv = out[-1]
            lv.price = (lv.price * lv.strength + px * w) / (lv.strength + w)
            if tag not in lv.tags:
                lv.tags.append(tag)
            lv.strength += w
        else:
            out.append(Level(price=px, tags=[tag], strength=w))
    return out


def _prev_week(daily: pd.DataFrame, session: date) -> tuple[Optional[float], Optional[float]]:
    ts = _ts(daily)
    this_monday = session - timedelta(days=session.weekday())
    last_monday = this_monday - timedelta(days=7)
    wk = daily.loc[(ts.dt.date >= last_monday) & (ts.dt.date < this_monday)]
    if wk.empty:
        return None, None
    return float(wk["high"].max()), float(wk["low"].min())


def build_levels(
    *,
    session: date,
    daily: pd.DataFrame,
    intraday: Optional[pd.DataFrame] = None,
    futures_intraday: Optional[pd.DataFrame] = None,
    spot: Optional[float] = None,
    orb_minutes: int = 15,
    oi: Optional[dict] = None,
    tolerance_pct: float = 0.05,
) -> SessionLevels:
    """All levels for `session`. `daily` may include a partial row for the session; it is ignored."""
    lv = SessionLevels(session=session)
    raw: list[tuple[float, str]] = []

    prior = daily.loc[_ts(daily).dt.date < session] if daily is not None and not daily.empty else None
    if prior is not None and not prior.empty:
        p = prior.iloc[-1]
        lv.prev_high, lv.prev_low, lv.prev_close = float(p["high"]), float(p["low"]), float(p["close"])
        c = cpr(lv.prev_high, lv.prev_low, lv.prev_close)
        lv.pivot, lv.tc, lv.bc, lv.cpr_width_pct = c["pivot"], c["tc"], c["bc"], c["width_pct"]
        lv.r1, lv.s1, lv.r2, lv.s2 = c["r1"], c["s1"], c["r2"], c["s2"]
        lv.week_high, lv.week_low = _prev_week(prior, session)
        raw += [(lv.prev_high, "PDH"), (lv.prev_low, "PDL"), (lv.prev_close, "PDC"),
                (lv.pivot, "P"), (lv.tc, "TC"), (lv.bc, "BC"),
                (lv.r1, "R1"), (lv.s1, "S1"), (lv.r2, "R2"), (lv.s2, "S2"),
                (lv.week_high, "PWH"), (lv.week_low, "PWL")]

    bars = session_bars(intraday, session)
    fut = session_bars(futures_intraday, session) if futures_intraday is not None else None
    if not bars.empty:
        lv.or_high, lv.or_low, lv.or_complete = opening_range(bars, orb_minutes)
        if lv.or_complete:
            raw += [(lv.or_high, "ORH"), (lv.or_low, "ORL")]
        lv.vwap, lv.vwap_source = session_vwap(bars, fut)
        if lv.vwap_source != "twap":
            raw.append((lv.vwap, "VWAP"))
        spot = spot or float(bars["close"].iloc[-1])
    if intraday is not None and not intraday.empty:
        lv.swing_highs, lv.swing_lows = swing_points(intraday)
        raw += [(h, "SWH") for h in lv.swing_highs] + [(lo, "SWL") for lo in lv.swing_lows]

    if spot:
        raw += [(x, "RN") for x in round_numbers(spot)]
    if oi:
        raw += [(oi.get("call_wall"), "CALL_WALL"), (oi.get("put_wall"), "PUT_WALL")]

    ref = spot or lv.prev_close or 0.0
    lv.levels = merge_levels(raw, tolerance=ref * tolerance_pct / 100.0 if ref else 0.0)
    return lv
