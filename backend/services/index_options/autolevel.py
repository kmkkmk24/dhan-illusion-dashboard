"""
Automatic index-level stop for a position: price action + ATR + option-chain OI.

  1. Structure: the nearest confirmed 15-minute swing beyond the index (swing high above it for a long PE,
     swing low below it for a long CE). A swing needs 2 lower highs (higher lows) on each side.
  2. Buffer: push the level out by `level_atr_buffer` x ATR(14) of the 15-minute candles.
  3. OI: if the heaviest call-OI strike (PE) / put-OI strike (CE) sits within `level_wall_atr` x ATR beyond
     the swing, writers defend it: move the level beyond the wall.
  4. Distance: keep it `level_min_atr` .. `level_max_atr` x ATR from the index. Further than that the rupee
     stops are the real limit.
"""

from __future__ import annotations

from typing import Optional

import pandas as pd


def atr(df: pd.DataFrame, n: int = 14) -> Optional[float]:
    if df is None or len(df) < n + 1:
        return None
    h, lo, c = df["high"].astype(float), df["low"].astype(float), df["close"].astype(float)
    tr = pd.concat([h - lo, (h - c.shift()).abs(), (lo - c.shift()).abs()], axis=1).max(axis=1).iloc[1:]
    a = float(tr.iloc[:n].mean())
    for x in tr.iloc[n:]:
        a = (a * (n - 1) + float(x)) / n          # Wilder smoothing
    return a


def swings(df: pd.DataFrame, k: int = 2) -> tuple[list[float], list[float]]:
    """(swing highs, swing lows), newest last."""
    hs, ls = [], []
    h, lo = df["high"].astype(float).tolist(), df["low"].astype(float).tolist()
    for i in range(k, len(df) - k):
        if all(h[i] > h[i - j] for j in range(1, k + 1)) and all(h[i] >= h[i + j] for j in range(1, k + 1)):
            hs.append(h[i])
        if all(lo[i] < lo[i - j] for j in range(1, k + 1)) and all(lo[i] <= lo[i + j] for j in range(1, k + 1)):
            ls.append(lo[i])
    return hs, ls


def compute(side: str, spot: float, candles: Optional[pd.DataFrame], settings: dict,
            walls: Optional[dict] = None) -> dict:
    """{"level": float|None, "atr": float|None, "reason": str}. side is the option held (CE or PE)."""
    a = atr(candles) if candles is not None else None
    if not a or not spot:
        return {"level": None, "atr": a, "reason": "Not enough 15-minute candles for an automatic level"}
    sign = 1 if side == "PE" else -1                 # PE: stop above the index, CE: below
    hs, ls = swings(candles)
    beyond = [x for x in (hs if side == "PE" else ls) if (x - spot) * sign > 0]
    if beyond:
        swing = beyond[-1]                           # the most recent one still beyond the index
        why = [f"15-min swing {'high' if side == 'PE' else 'low'} {swing:,.0f}"]
    else:
        tail = candles.tail(26)                      # about the last two sessions
        swing = float(tail["high"].max() if side == "PE" else tail["low"].min())
        if (swing - spot) * sign <= 0:
            swing = spot
        why = [f"recent {'high' if side == 'PE' else 'low'} {swing:,.0f} (no clean swing)"]
    buf = float(settings.get("level_atr_buffer", 0.25)) * a
    level = swing + sign * buf
    why.append(f"+ {settings.get('level_atr_buffer', 0.25):g} ATR buffer ({buf:,.0f})")
    wall = (walls or {}).get("call_wall" if side == "PE" else "put_wall")
    if wall:
        reach = float(settings.get("level_wall_atr", 1.0)) * a
        if 0 <= (float(wall) - swing) * sign <= reach:
            level = float(wall) + sign * buf
            why.append(f"moved beyond the {'call' if side == 'PE' else 'put'} OI wall {float(wall):,.0f}")
    lo_d, hi_d = float(settings.get("level_min_atr", 0.5)) * a, float(settings.get("level_max_atr", 1.5)) * a
    dist = (level - spot) * sign
    if dist < lo_d:
        level = spot + sign * lo_d
        why.append(f"widened to the {settings.get('level_min_atr', 0.5):g} ATR minimum")
    elif dist > hi_d:
        level = spot + sign * hi_d
        why.append(f"capped at {settings.get('level_max_atr', 1.5):g} ATR; the rupee stops limit the loss")
    return {"level": round(level), "atr": round(a, 1), "reason": "; ".join(why) + f" (ATR {a:,.0f})"}
