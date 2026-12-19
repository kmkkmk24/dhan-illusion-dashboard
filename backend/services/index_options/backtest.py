"""
Historical backtest of the index option setups, using the SAME detectors as the live scanner.

Intraday: replays NIFTY 5m candles bar by bar (only data up to each bar is visible), takes the
first trigger of each setup per day, one trade at a time, entry at the trigger bar close, exits on
the spot levels with the live exit plan (half at T1, stop to cost, runner to T2, square-off 15:15,
expiry-day time stop). Premiums come from Dhan's expired-options data (rolling ATM±3 strikes,
rebuilt into fixed-strike series) when available; otherwise results are spot-only in R.

Limits (stated in the result): no OI/VIX history, so those confirmations are off; VWAP uses the
time-weighted fallback (no historical futures volume); fills at bar closes, no slippage beyond that.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Optional

import pandas as pd

from backend.services.index_options import setups as SU
from backend.services.index_options.engine import analyse_intraday
from backend.services.index_options.evaluate import _stats, simulate_spot
from backend.services.index_options.settings import get_settings

logger = logging.getLogger(__name__)

STRIKE_OFFSETS = ["ATM-3", "ATM-2", "ATM-1", "ATM", "ATM+1", "ATM+2", "ATM+3"]


def _path():
    from backend.config import DATA_DIR

    p = DATA_DIR / "index_options"
    p.mkdir(parents=True, exist_ok=True)
    return p / "backtest.json"


def load_last() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def weekly_expiry(d: date) -> date:
    """NIFTY weekly expiry for the week of `d`: Tuesday, or the trading day before if a holiday."""
    from backend.services.market_calendar import is_trading_day

    tue = d + timedelta(days=(1 - d.weekday()) % 7)
    while not is_trading_day(tue):
        tue -= timedelta(days=1)
    return tue


# ── premium series from rolling option data ──────────────────────────────

def rebuild_strike_series(chunks: list[dict]) -> dict[float, pd.DataFrame]:
    """[{"timestamp": [...], "open": [...], "strike": [...], ...}] -> {strike: DataFrame indexed by time}."""
    from backend.services.dhan_client import _ist_naive

    rows = defaultdict(list)
    for ch in chunks:
        if not ch or not ch.get("timestamp"):
            continue
        n = len(ch["timestamp"])
        for i in range(n):
            try:
                k = float(ch["strike"][i])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            row = {
                "timestamp": _ist_naive(ch["timestamp"][i]),
                "open": ch["open"][i], "high": ch["high"][i], "low": ch["low"][i], "close": ch["close"][i],
            }
            for extra in ("iv", "spot"):
                vals = ch.get(extra)
                if isinstance(vals, list) and i < len(vals):
                    row[extra] = vals[i]
            rows[k].append(row)
    out = {}
    for k, rs in rows.items():
        df = pd.DataFrame(rs).drop_duplicates("timestamp").sort_values("timestamp").set_index("timestamp")
        out[k] = clean_series(df)
    return out


def clean_series(df: pd.DataFrame, max_gap: float = 5.0) -> pd.DataFrame:
    """
    Dhan's rolling data labels each bar with the strike that was at the offset, but on roughly one bar
    in five the open (and with it the high/low) belongs to the neighbouring strike: the open jumps by a
    strike's worth of premium from the previous close while the closes stay consistent with spot.
    For such bars the open is reset to the previous close and the wicks are limited to the clean
    prices, so stops and targets are never hit by another strike's price.
    """
    if df.empty:
        return df
    df = df.copy()
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    idx = pd.Series(df.index, index=df.index)
    prev_close = df["close"].shift()
    same = (idx.dt.date == idx.shift().dt.date) & ((idx - idx.shift()) <= pd.Timedelta(minutes=15))
    jump = (df["open"] - prev_close).abs()
    limit = (prev_close.abs() * 0.04).clip(lower=max_gap)
    bad = same & (jump > limit)
    if bad.any():
        df.loc[bad, "open"] = prev_close[bad]
        clean_hi = df.loc[bad, ["open", "close"]].max(axis=1)
        clean_lo = df.loc[bad, ["open", "close"]].min(axis=1)
        df.loc[bad, "high"] = clean_hi
        df.loc[bad, "low"] = clean_lo
    df["dirty"] = bad
    return df


async def fetch_premiums(client, *, security_id: str, sessions: list[date], interval: int = 5,
                         expiry_code: int = 1) -> dict[str, dict[float, pd.DataFrame]]:
    """{"CE": {strike: df}, "PE": {...}} for the sessions (Dhan serves one day per call, ATM±3)."""
    out: dict[str, dict] = {}
    for side, opt in (("CE", "CALL"), ("PE", "PUT")):
        chunks = []
        for day in sessions:
            for off in STRIKE_OFFSETS:
                data = await client.get_rolling_option_data(
                    security_id=security_id, exchange_segment="NSE_FNO", instrument="OPTIDX",
                    expiry_flag="WEEK", expiry_code=expiry_code, strike=off, option_type=opt,
                    interval=interval, from_date=day.isoformat(), to_date=(day + timedelta(days=1)).isoformat())
                part = (data or {}).get(side.lower()) if isinstance(data, dict) else None
                if part:
                    chunks.append(part)
                await asyncio.sleep(0.25)
        out[side] = rebuild_strike_series(chunks)
    return out


def premium_at(series: dict[float, pd.DataFrame], strike: float, ts: datetime) -> Optional[float]:
    df = series.get(float(strike))
    if df is None or df.empty:
        return None
    sub = df.loc[:ts]
    if sub.empty:
        return None
    if ts - sub.index[-1] > timedelta(minutes=15):
        return None
    return float(sub["close"].iloc[-1])


# ── intraday replay ───────────────────────────────────────────────────────

def replay_intraday(bars: pd.DataFrame, daily: pd.DataFrame, settings: dict, *,
                    sessions: list[date], premiums: Optional[dict] = None, lot_size: int = 65,
                    strike_step: int = 50) -> dict:
    bars = bars.reset_index(drop=True)
    ts_all = pd.to_datetime(bars["timestamp"])
    cutoff = time(14, 45)
    trades, skipped = [], defaultdict(int)
    for session in sessions:
        day_idx = bars.index[ts_all.dt.date == session].tolist()
        if len(day_idx) < 6:
            continue
        exp_day = weekly_expiry(session) == session
        taken: set = set()
        cap = int(settings.get("max_trades_per_day") or 0)
        n_day = 0
        busy_until: Optional[pd.Timestamp] = None
        end_cut = time(14, 30) if exp_day else cutoff
        for i in day_idx[3:]:
            t_bar = ts_all.iloc[i]
            if t_bar.time() < time(9, 30) or t_bar.time() > end_cut:
                continue
            if busy_until is not None and t_bar <= busy_until:
                continue
            if cap and n_day >= cap:
                break
            upto = bars.iloc[: i + 1]
            now = t_bar.to_pydatetime() + timedelta(minutes=5)
            ana = analyse_intraday(now=now, bars=upto, futures_bars=None, daily=daily, chain=None,
                                   vix=None, settings=settings, expiry_day=exp_day)
            for s in ana["setups"]:
                if s.status != "trigger":
                    continue
                key = (s.setup_type, s.direction, round((s.level or s.trigger) / 25))
                if key in taken:
                    continue
                taken.add(key)
                after = bars.iloc[i + 1:][ts_all.iloc[i + 1:].dt.date == session]
                ts_bars = int(settings["expiry_time_stop_minutes"]) // 5 if exp_day else None
                res = simulate_spot(s.direction, s.trigger, s.spot_sl, s.spot_t1, s.spot_t2, after,
                                    t1_fraction=settings["t1_fraction"], time_stop_bars=ts_bars)
                if res.get("result_r") is None:
                    skipped["no_data"] += 1
                    continue
                tr = {
                    "date": session.isoformat(), "time": t_bar.strftime("%H:%M"), "setup": s.setup_type,
                    "direction": s.direction, "day_type": (ana.get("day") or {}).get("day_type"),
                    "expiry_day": exp_day, "score": round(s.score, 1), "entry_spot": round(s.trigger, 2),
                    "spot_sl": round(s.spot_sl, 2), "spot_t1": round(s.spot_t1, 2), "spot_t2": round(s.spot_t2, 2),
                    "result_r": res["result_r"], "exit_reason": res["exit_reason"],
                    "exit_time": res["exit_time"].strftime("%H:%M") if res.get("exit_time") else None,
                }
                if premiums:
                    _price_trade(tr, s, res, t_bar, premiums, settings, lot_size, strike_step,
                                 expiry=weekly_expiry(session), exp_day=exp_day)
                trades.append(tr)
                n_day += 1
                busy_until = pd.Timestamp(res["exit_time"]) if res.get("exit_time") else t_bar
                if tr.get("premium_exit_time"):
                    # the option trade, not the spot replay, decides when we are flat again
                    busy_until = pd.Timestamp(f"{session.isoformat()} {tr['premium_exit_time']}")
                break
    return {"trades": trades, "skipped": dict(skipped)}


def premium_plan_levels(side: str, k: float, p_in: float, iv: Optional[float], *, entry_ts: datetime,
                        expiry: date, trigger: float, spot_levels: dict[str, float], settings: dict) -> dict:
    """Spot SL/T1/T2 -> premium levels the way the live scanner does (BS re-pricing + market basis)."""
    from backend.services.index_options import greeks as G

    r = settings["risk_free_rate"]
    vol = (iv / 100.0) if iv and iv > 1 else (iv if iv and iv < 1 else 0.13)
    hold = float(settings["intraday_hold_minutes"])
    t_now = G.years_to_expiry(entry_ts, expiry)
    basis = p_in - G.price(side, trigger, k, t_now, r, vol)
    out = {}
    for name, spot in spot_levels.items():
        mins = hold / 2.0 if name == "sl" else hold
        out[name] = max(0.05, G.reprice(side, k, vol, r, now=entry_ts, expiry=expiry, new_spot=spot,
                                        minutes_ahead=mins) + basis)
    return out


def simulate_premium(bars: pd.DataFrame, *, entry: float, sl: float, t1: float, t2: float, lots: int,
                     lot_size: int, t1_fraction: float, squareoff: time = time(15, 15),
                     time_stop_bars: Optional[int] = None) -> dict:
    """
    Manage an option trade on its own 5m candles exactly like the live monitor: stop first (fill at the
    stop, or the open if it gapped through), T1 books t1 lots and moves the stop to cost, the runner
    trails the lowest low of the last 3 bars, T2 books the rest, square-off at 15:15.
    """
    t1_lots = 0 if lots < 2 else max(1, min(lots - 1, int(lots * t1_fraction + 0.5)))
    open_qty, pnl, stop, t1_done, peak = lots * lot_size, 0.0, sl, False, entry
    lows: list[float] = []
    reason, exit_ts = "open", None
    for i, (ts, b) in enumerate(bars.iterrows()):
        o, hi, lo, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        peak = max(peak, hi)
        if lo <= stop:
            fill = min(stop, o)
            pnl += (fill - entry) * open_qty
            reason = "stop at cost" if t1_done and abs(stop - entry) < 0.06 else ("trailing stop" if t1_done else "stop")
            open_qty, exit_ts = 0, ts
            break
        if not t1_done and hi >= t1:
            t1_done = True
            q = t1_lots * lot_size
            pnl += (max(t1, o) - entry) * q
            open_qty -= q
            stop = entry
        if t1_done and hi >= t2:
            pnl += (max(t2, o) - entry) * open_qty
            open_qty, reason, exit_ts = 0, "T2", ts
            break
        lows.append(lo)
        if t1_done and len(lows) >= 3:
            stop = max(stop, min(lows[-3:]) - 0.05)
        if time_stop_bars and not t1_done and i + 1 >= time_stop_bars and peak < entry + 0.5 * (t1 - entry):
            pnl += (c - entry) * open_qty
            open_qty, reason, exit_ts = 0, "time stop", ts
            break
        if ts.time() >= squareoff:
            pnl += (c - entry) * open_qty
            open_qty, reason, exit_ts = 0, "square-off", ts
            break
    if open_qty and len(bars):
        pnl += (float(bars["close"].iloc[-1]) - entry) * open_qty
        exit_ts = bars.index[-1]
    risk = (entry - sl) * lots * lot_size
    return {"pnl": round(pnl, 2), "reason": reason, "t1_hit": t1_done,
            "exit_time": exit_ts.strftime("%H:%M") if exit_ts is not None else None,
            "r": round(pnl / risk, 3) if risk > 0 else None}


def simulate_scalp(bars: pd.DataFrame, *, entry: float, sl: float, target: float, lots: int, lot_size: int,
                   time_stop_min: int = 0, squareoff: time = time(15, 15)) -> dict:
    """
    Scalp exit profile on the option's own 5m candles, like the live monitor: stop first when a candle
    reaches both (conservative), fill at the level or the open if it gapped through, everything out at
    the target, time stop at the close of the bar where it expires, square-off at 15:15.
    """
    qty = lots * lot_size
    start = bars.index[0] if len(bars) else None
    for ts, b in bars.iterrows():
        o, hi, lo, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        if lo <= sl:
            px, why = min(sl, o), "stop"
        elif hi >= target:
            px, why = max(target, o), "target"
        elif time_stop_min and start is not None and ts + timedelta(minutes=5) - start >= timedelta(minutes=time_stop_min):
            px, why = c, "time stop"
        elif ts.time() >= squareoff:
            px, why = c, "square-off"
        else:
            continue
        pnl = (px - entry) * qty
        return {"pnl": round(pnl, 2), "reason": why, "t1_hit": why == "target",
                "exit_time": ts.strftime("%H:%M"), "r": round(pnl / ((entry - sl) * qty), 3)}
    if len(bars):
        pnl = (float(bars["close"].iloc[-1]) - entry) * qty
        return {"pnl": round(pnl, 2), "reason": "end of data", "t1_hit": False,
                "exit_time": bars.index[-1].strftime("%H:%M"), "r": round(pnl / ((entry - sl) * qty), 3)}
    return {"pnl": 0.0, "reason": "no data", "t1_hit": False, "exit_time": None, "r": 0.0}


def _price_trade(tr: dict, s: SU.Setup, res: dict, t_bar, premiums: dict, settings: dict,
                 lot_size: int, step: int, expiry: Optional[date] = None, exp_day: bool = False) -> None:
    """Real-premium trade managed on premium levels, sized with the live sizing rules."""
    from backend.services.index_options.sizing import plan_scalp, plan_trade

    side = s.direction
    k = round(s.trigger / step) * step
    series = premiums.get(side, {}).get(float(k))
    entry_ts = t_bar.to_pydatetime() + timedelta(minutes=5)
    # fill at the close of the option's signal bar (the bar starting at t_bar closes at entry_ts);
    # the bar starting at entry_ts closes 5 minutes later and is not known yet
    p_in = premium_at(premiums.get(side, {}), k, t_bar.to_pydatetime())
    if not p_in or series is None:
        tr["premium_note"] = "premium data missing"
        return
    if settings.get("exit_style") == "scalp":
        plan = plan_scalp(entry=p_in, settings=settings, lot_size=lot_size)
        tr.update({"strike": k, "premium_in": round(p_in, 2), "premium_sl": plan.get("sl"),
                   "premium_t1": plan.get("t1"), "premium_t2": plan.get("t2"), "exit_style": "scalp"})
        if not plan.get("ok"):
            tr.update({"premium_note": plan.get("reason", "not sized"), "lots": 0, "pnl": 0.0})
            return
        after = series.loc[series.index > entry_ts - timedelta(minutes=1)]
        after = after[after.index.date == entry_ts.date()]
        sim = simulate_scalp(after, entry=p_in, sl=plan["sl"], target=plan["t1"], lots=plan["lots"],
                             lot_size=lot_size, time_stop_min=int(settings.get("scalp_time_stop_min") or 0))
        tr.update({"lots": plan["lots"], "pnl": sim["pnl"], "premium_r": sim["r"], "premium_exit": sim["reason"],
                   "premium_exit_time": sim["exit_time"]})
        return
    sub = series.loc[:entry_ts]
    iv = float(sub["iv"].iloc[-1]) if "iv" in sub and len(sub) and pd.notna(sub["iv"].iloc[-1]) else None
    lv = premium_plan_levels(side, k, p_in, iv, entry_ts=entry_ts, expiry=expiry or weekly_expiry(entry_ts.date()),
                             trigger=s.trigger, spot_levels={"sl": s.spot_sl, "t1": s.spot_t1, "t2": s.spot_t2},
                             settings=settings)
    p_sl = min(lv["sl"], p_in - 0.05)
    plan = plan_trade(entry=p_in, sl=p_sl, t1=lv["t1"], t2=lv["t2"], settings=settings, lot_size=lot_size)
    tr.update({"strike": k, "premium_in": round(p_in, 2), "premium_sl": round(plan.get("sl", p_sl), 2),
               "premium_t1": plan.get("t1"), "premium_t2": plan.get("t2")})
    if not plan.get("ok"):
        tr.update({"premium_note": plan.get("reason", "not sized"), "lots": 0, "pnl": 0.0})
        return
    after = series.loc[series.index > entry_ts - timedelta(minutes=1)]
    after = after[after.index.date == entry_ts.date()]
    ts_bars = int(settings["expiry_time_stop_minutes"]) // 5 if exp_day else None
    sim = simulate_premium(after, entry=p_in, sl=plan["sl"], t1=plan["t1"], t2=plan["t2"], lots=plan["lots"],
                           lot_size=lot_size, t1_fraction=settings["t1_fraction"], time_stop_bars=ts_bars)
    tr.update({"lots": plan["lots"], "pnl": sim["pnl"], "premium_r": sim["r"], "premium_exit": sim["reason"],
               "premium_exit_time": sim["exit_time"]})


def summarise(trades: list[dict]) -> dict:
    rs = [t["result_r"] for t in trades if t.get("result_r") is not None]
    by_setup, by_day = defaultdict(list), defaultdict(list)
    for t in trades:
        by_setup[f"{t['setup']} {t['direction']}"].append(t["result_r"])
        by_day[t.get("day_type") or "unknown"].append(t["result_r"])
    pnl = [t["pnl"] for t in trades if t.get("pnl") is not None and t.get("lots")]
    equity, peak, dd = [], 0.0, 0.0
    run = 0.0
    for t in trades:
        if t.get("pnl") is not None and t.get("lots"):
            run += t["pnl"]
            peak = max(peak, run)
            dd = min(dd, run - peak)
            equity.append({"date": t["date"], "equity": round(run, 2)})
    return {
        "overall": _stats(rs),
        "by_setup": {k: _stats(v) for k, v in sorted(by_setup.items())},
        "by_day_type": {k: _stats(v) for k, v in sorted(by_day.items())},
        "expiry_day": _stats([t["result_r"] for t in trades if t.get("expiry_day")]),
        "other_days": _stats([t["result_r"] for t in trades if not t.get("expiry_day")]),
        "premium_r": _stats([t["premium_r"] for t in trades if t.get("premium_r") is not None]),
        "rupees": {"trades": len(pnl), "net_pnl": round(sum(pnl), 2) if pnl else 0.0,
                   "win_rate": round(sum(1 for p in pnl if p > 0) / len(pnl) * 100, 1) if pnl else None,
                   "max_drawdown": round(dd, 2), "equity": equity},
    }


def exit_description(settings: dict) -> str:
    if settings.get("exit_style") == "scalp":
        ts = int(settings.get("scalp_time_stop_min") or 0)
        return (f"scalp ATM +{settings['scalp_target_pts']:g} / −{settings['scalp_sl_pts']:g} pts"
                + (f", {ts} min time stop" if ts else ""))
    return f"levels ({settings['t1_fraction']:.0%} at T1, stop to cost, trail)"


async def run_backtest(client, *, days: int = 30, mode: str = "intraday", use_premiums: bool = True,
                       exit_style: Optional[str] = None) -> dict:
    from backend.services.index_options import data

    settings = get_settings()
    if exit_style in ("levels", "scalp"):
        settings = {**settings, "exit_style": exit_style}
    u = data.get_underlying("nifty")
    end = date.today()
    start = end - timedelta(days=days)
    started = datetime.now()
    result: dict = {"ok": False, "mode": mode, "days": days, "from": start.isoformat(), "to": end.isoformat(),
                    "run_at": started.isoformat(timespec="seconds"),
                    "exit_style": settings.get("exit_style") if mode == "intraday" else "levels",
                    "exit_desc": exit_description(settings) if mode == "intraday" else "spot levels",
                    "limits": ["No historical OI or VIX: those confirmations are off",
                               "VWAP uses the time-weighted fallback (no historical futures volume)",
                               "Entries fill at the option's signal-bar close; stop assumed first when a 5m "
                               "candle reaches both stop and target",
                               "Option candles whose open belongs to a neighbouring strike are cleaned "
                               "(open reset, wicks dropped)"]}
    dly = await data.daily(client, security_id=u.security_id, segment=u.segment, instrument="INDEX",
                           days=days + 400)
    if dly is None or dly.empty:
        result["error"] = "No daily candles"
        return _save(result)

    if mode == "positional":
        dly = dly.reset_index(drop=True)
        trades = []
        ts = pd.to_datetime(dly["timestamp"]).dt.date
        last_by_type: dict = {}
        for i in range(len(dly)):
            if ts.iloc[i] < start or i < 60:
                continue
            for s in SU.detect_daily(dly.iloc[: i + 1]):
                key = (s.setup_type, s.direction)
                if last_by_type.get(key) and (ts.iloc[i] - last_by_type[key]).days < 10:
                    continue
                last_by_type[key] = ts.iloc[i]
                after = dly.iloc[i + 1: i + 16]
                res = simulate_spot(s.direction, s.trigger, s.spot_sl, s.spot_t1, s.spot_t2, after,
                                    t1_fraction=settings["t1_fraction"], squareoff=None)
                if res.get("result_r") is None:
                    continue
                trades.append({"date": ts.iloc[i].isoformat(), "time": "close", "setup": s.setup_type,
                               "direction": s.direction, "day_type": None, "expiry_day": False,
                               "score": None, "entry_spot": round(s.trigger, 2), "spot_sl": round(s.spot_sl, 2),
                               "spot_t1": round(s.spot_t1, 2), "spot_t2": round(s.spot_t2, 2),
                               "result_r": res["result_r"], "exit_reason": res["exit_reason"],
                               "exit_time": res["exit_time"].strftime("%Y-%m-%d") if res.get("exit_time") else None})
        result.update({"ok": True, "data_source": "spot only (R multiples)", "trades": trades, **summarise(trades)})
        result["seconds"] = round((datetime.now() - started).total_seconds(), 1)
        return _save(result)

    bars_parts = []
    cur = start - timedelta(days=7)
    while cur <= end:
        to = min(end, cur + timedelta(days=80))
        part = await client.get_intraday_data(
            security_id=u.security_id, exchange_segment=u.segment, instrument="INDEX", interval=5,
            from_date=cur.strftime("%Y-%m-%d 09:15:00"), to_date=to.strftime("%Y-%m-%d 15:30:00"))
        if part is not None and not part.empty:
            bars_parts.append(part)
        cur = to + timedelta(days=1)
    if not bars_parts:
        result["error"] = "No intraday candles (Data API needed)"
        return _save(result)
    bars = pd.concat(bars_parts).drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
    sessions = sorted({d for d in pd.to_datetime(bars["timestamp"]).dt.date if d >= start})

    premiums = None
    source = "spot only (R multiples)"
    if use_premiums:
        try:
            premiums = await fetch_premiums(client, security_id=u.security_id, sessions=sessions)
            if any(premiums.get(sd) for sd in ("CE", "PE")):
                source = "real expired-option premiums (Dhan rolling ATM±3)"
            else:
                premiums = None
        except Exception as e:
            logger.warning("Rolling option data unavailable: %s", e)
            premiums = None
    lot = await data.live_lot_size(u)
    # replay is CPU-bound: keep the event loop responsive
    rep = await asyncio.to_thread(replay_intraday, bars, dly, settings, sessions=sessions,
                                  premiums=premiums, lot_size=lot, strike_step=int(settings["strike_step"]))
    result.update({"ok": True, "data_source": source, "sessions": len(sessions), "lot_size": lot,
                   "trades": rep["trades"], "skipped": rep["skipped"], **summarise(rep["trades"])})
    result["seconds"] = round((datetime.now() - started).total_seconds(), 1)
    return _save(result)


def _save(result: dict) -> dict:
    try:
        _path().write_text(json.dumps(result, default=str), encoding="utf-8")
    except OSError as e:
        logger.warning("Could not save backtest result: %s", e)
    return result
