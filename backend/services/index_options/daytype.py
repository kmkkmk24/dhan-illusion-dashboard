"""
Day-type read for an index session. Option buyers make money on trend days and bleed on
sideways days, so this decides which setups are allowed, not whether to buy calls or puts.

- Before the open: CPR width sets the expectation (narrow -> trend more likely, wide -> range).
- During the session: efficiency ratio of 5m closes, side of VWAP, and range used vs daily ATR.
- India VIX: how expensive premiums are.
"""

from __future__ import annotations

from typing import Optional

import pandas as pd

from backend.services.index_options.levels import SessionLevels, running_vwap


def efficiency_ratio(closes: pd.Series) -> Optional[float]:
    """|net move| / sum of |bar moves|: 1.0 = straight line, near 0 = chop."""
    c = closes.astype(float)
    if len(c) < 3:
        return None
    path = c.diff().abs().sum()
    return float(abs(c.iloc[-1] - c.iloc[0]) / path) if path > 0 else 0.0


def daily_atr(daily: pd.DataFrame, period: int = 14) -> Optional[float]:
    if daily is None or len(daily) < period + 1:
        return None
    h, lo, c = daily["high"].astype(float), daily["low"].astype(float), daily["close"].astype(float)
    tr = pd.concat([h - lo, (h - c.shift()).abs(), (lo - c.shift()).abs()], axis=1).max(axis=1)
    return float(tr.ewm(alpha=1 / period, adjust=False).mean().iloc[-1])


def cpr_expectation(width_pct: Optional[float], settings: dict) -> str:
    if width_pct is None:
        return "unknown"
    if width_pct <= settings["cpr_narrow_pct"]:
        return "trend_likely"
    if width_pct >= settings["cpr_wide_pct"]:
        return "range_likely"
    return "normal"


def vix_regime(vix: Optional[float], settings: dict) -> dict:
    if vix is None:
        return {"vix": None, "label": "unknown", "note": "India VIX unavailable"}
    if vix >= settings["vix_extreme"]:
        label, note = "extreme", "Premiums very expensive; buy only fast, clean breakouts with small size"
    elif vix >= settings["vix_high"]:
        label, note = "high", "Premiums rich; moves are big but IV can collapse after the event"
    elif vix <= settings["vix_low"]:
        label, note = "low", "Premiums cheap but moves are small; needs a trend day to pay"
    else:
        label, note = "normal", "Normal premium pricing"
    return {"vix": round(vix, 2), "label": label, "note": note}


def opening_type(open_px: Optional[float], lv: SessionLevels, atr: Optional[float]) -> str:
    if open_px is None or lv.prev_high is None or lv.prev_low is None:
        return "unknown"
    gap_ref = (atr or (lv.prev_high - lv.prev_low)) * 0.25
    if open_px > lv.prev_high + gap_ref:
        return "gap_up"
    if open_px < lv.prev_low - gap_ref:
        return "gap_down"
    if open_px > lv.prev_high:
        return "open_above_range"
    if open_px < lv.prev_low:
        return "open_below_range"
    return "inside_range"


def classify_day(
    session_bars: pd.DataFrame,
    lv: SessionLevels,
    settings: dict,
    *,
    atr: Optional[float] = None,
    vix: Optional[float] = None,
    futures_bars: Optional[pd.DataFrame] = None,
) -> dict:
    """
    day_type: forming | trend_up | trend_down | range | mixed
    allowed: which setup families the scanner may use today
      trend    -> breakouts, pullbacks in the trend direction
      reversal -> traps / failed breakouts at strong levels
    """
    expectation = cpr_expectation(lv.cpr_width_pct, settings)
    vix_info = vix_regime(vix, settings)
    reasons: list[str] = []
    if expectation != "unknown":
        reasons.append(f"CPR {lv.cpr_width_pct:.2f}% wide -> {expectation.replace('_', ' ')}")

    bars = session_bars
    if bars is None or len(bars) < 4:
        return {
            "day_type": "forming", "bias": "neutral", "expectation": expectation,
            "opening": opening_type(float(bars["open"].iloc[0]) if bars is not None and len(bars) else None, lv, atr),
            "er": None, "above_vwap_share": None, "range_vs_atr": None,
            "allowed": ["trend", "reversal"] if expectation != "range_likely" else ["reversal"],
            "vix": vix_info, "reasons": reasons + ["Fewer than 4 bars: day type still forming"],
        }

    close = bars["close"].astype(float)
    er = efficiency_ratio(close)
    last = float(close.iloc[-1])
    vwap = lv.vwap
    above_share = None
    if vwap:
        # compare each bar with the VWAP as it stood then, not with today's final value
        vw_series, _ = running_vwap(bars, futures_bars)
        valid = vw_series.notna()
        above_share = float((close[valid] > vw_series[valid]).mean()) if valid.any() else None
    day_range = float(bars["high"].max() - bars["low"].min())
    range_vs_atr = day_range / atr if atr else None
    opening = opening_type(float(bars["open"].iloc[0]), lv, atr)

    trend_er, range_er = settings["trend_er_min"], settings["range_er_max"]
    day_type, bias = "mixed", "neutral"
    if er is not None and er >= trend_er and vwap and above_share is not None:
        if last > vwap and above_share >= 0.7:
            day_type, bias = "trend_up", "bullish"
        elif last < vwap and above_share <= 0.3:
            day_type, bias = "trend_down", "bearish"
    if day_type == "mixed" and er is not None and er <= range_er:
        day_type = "range"
    if day_type == "mixed" and vwap:
        bias = "bullish" if last > vwap else "bearish"

    reasons.append(f"Efficiency {er:.2f} (trend >= {trend_er}, chop <= {range_er})")
    if above_share is not None:
        reasons.append(f"{above_share * 100:.0f}% of bars closed above VWAP ({lv.vwap_source})")
    if range_vs_atr is not None:
        reasons.append(f"Range so far {range_vs_atr:.0%} of daily ATR")

    if day_type in ("trend_up", "trend_down"):
        allowed = ["trend"]
    elif day_type == "range":
        allowed = ["reversal"]
    else:
        allowed = ["trend", "reversal"]

    return {
        "day_type": day_type, "bias": bias, "expectation": expectation, "opening": opening,
        "er": round(er, 3) if er is not None else None,
        "above_vwap_share": round(above_share, 2) if above_share is not None else None,
        "range_vs_atr": round(range_vs_atr, 2) if range_vs_atr is not None else None,
        "allowed": allowed, "vix": vix_info, "reasons": reasons,
    }
