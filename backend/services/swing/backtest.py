"""
Full-pipeline historical backtest of the swing engine.

Replays the live pipeline on past sessions, using only data up to each replay day D:
  universe   liquid at D (20-day traded value, price floor)
  RS rating  percentile of the 12-month weighted return across that day's universe
  regime     Nifty trend + breadth of the universe at D (same function as the live scan)
  sector     proxy: average RS rating of the sector's stocks at D (historical sector scores were
             not stored); rank among sectors feeds the same sector_factor
  setups     the live VCP / Flag / IPO detectors
  score      the live SwingEngine._score (same weights, tiers, warnings)
  picks      the live Top-picks rules (regime gate, RS >= 60, not wide, sector cap, top N)
  outcome    each plan replayed on the following candles with the live evaluator

Each pattern episode (stock, setup, entry) is evaluated once, the first day it qualifies.
Not available historically (neutral in the score): delivery %, bulk/block deals, results
calendar. The universe is today's stock list (survivorship bias): treat results as relative
(Top picks vs all patterns), not as a promise of absolute returns.
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Callable, Optional

import numpy as np
import pandas as pd

from backend.services.swing import indicators as ind
from backend.services.swing.candles import CandleStore
from backend.services.swing.evaluator import edge_verdict, evaluate_plan, summarize
from backend.services.swing.regime import compute_regime
from backend.services.swing.setups import detect_flag, detect_ipo, detect_vcp

logger = logging.getLogger(__name__)

status: dict[str, Any] = {"running": False, "phase": "idle", "done": 0, "total": 0, "error": None,
                          "started_at": None, "finished_at": None}


class _Stock:
    """Per-stock arrays computed once, so each replay day is an O(1) lookup."""

    def __init__(self, sid: str, df: pd.DataFrame):
        self.sid, self.df = sid, df.reset_index(drop=True)
        c = self.df["close"].astype(float)
        v = self.df["volume"].astype(float)
        self.dates = self.df["timestamp"].dt.date.to_numpy()
        self.pos = {d: i for i, d in enumerate(self.dates)}
        self.close = c.to_numpy()
        self.sma50 = c.rolling(50, min_periods=50).mean().to_numpy()
        self.sma200 = c.rolling(200, min_periods=200).mean().to_numpy()
        self.hi252 = self.df["high"].rolling(252, min_periods=60).max().to_numpy()
        self.lo252 = self.df["low"].rolling(252, min_periods=60).min().to_numpy()
        self.turn20 = (c * v).rolling(20, min_periods=20).mean().to_numpy()
        r = {n: (c / c.shift(n) - 1) * 100 for n in (63, 126, 189, 252)}
        r126 = r[126].fillna(r[63])
        r189 = r[189].fillna(r126)
        r252 = r[252].fillna(r189)
        self.rs_raw = (0.4 * r[63] + 0.2 * r126 + 0.2 * r189 + 0.2 * r252).to_numpy()


def _pick(scored: list[dict], regime: dict, settings: dict) -> list[dict]:
    """The live Top-picks rules on one replay day (no incumbency: each day is judged on its own)."""
    allowed = {"uptrend": {"A+", "A"}, "caution": {"A+"}, "downtrend": set()}[regime["label"]]
    pool = [s for s in scored if s["status"] in ("ready", "triggered") and s["tier"] in allowed
            and not s["wide"] and not s["event_blocked"] and (s["rs"] or 0) >= 60]
    pool.sort(key=lambda s: (-s["score"], s["status"] != "triggered"))
    picks, seen, per_sector = [], set(), {}
    for s in pool:
        sec = s["sector"] or "?"
        if s["sid"] in seen or per_sector.get(sec, 0) >= int(settings["max_per_sector"]):
            continue
        picks.append(s)
        seen.add(s["sid"])
        per_sector[sec] = per_sector.get(sec, 0) + 1
        if len(picks) >= int(settings["top_picks"]):
            break
    return picks


def run_backtest(db, *, years: float = 2.0, step: int = 5, store: Optional[CandleStore] = None,
                 max_wait: int = 10, max_hold: int = 30, progress: Optional[Callable] = None) -> dict:
    """Replay the swing pipeline every `step` sessions over the last `years`. Returns the result dict."""
    from backend.models.tables import Instrument
    from backend.services.sector_mapping import sectors_for_instrument
    from backend.services.swing import nse_data
    from backend.services.swing.engine import NIFTY_KEY, SwingEngine

    t0 = time.perf_counter()
    store = store or CandleStore()
    eng = SwingEngine(db, store=store)
    settings, params = eng.settings, eng.params
    bench = store.load(NIFTY_KEY)
    if bench is None or len(bench) < 300:
        raise RuntimeError("Nifty history missing: run a swing scan first so the candle store is filled")
    bench = bench.reset_index(drop=True)
    bench_close = bench.set_index("timestamp")["close"]

    insts = {str(i.security_id): i for i in db.query(Instrument).filter(Instrument.exchange == "NSE").all()}
    stocks: dict[str, _Stock] = {}
    sym_of, sector_of = {}, {}
    for sid, rec in store.meta.get("stocks", {}).items():
        if sid.startswith("IDX_") or sid not in insts:
            continue
        df = store.load(sid)
        if df is None or len(df) < 30:
            continue
        stocks[sid] = _Stock(sid, df)
        inst = insts[sid]
        sym_of[sid] = rec.get("symbol") or inst.trading_symbol or inst.symbol
        sec = inst.sector or (sectors_for_instrument(inst) or [None])[0]
        sector_of[sid] = sec
    master = (nse_data._read_json(nse_data.cache_dir() / "equity_list.json") or {}).get("data") or {}
    ipo_info = eng._ipo_lookup(master)

    bdates = list(bench["timestamp"].dt.date)
    end_i = len(bdates) - 1 - 15                       # leave room for outcomes to develop
    start_i = max(260, end_i - int(years * 248))
    replay = [bdates[i] for i in range(start_i, end_i + 1, max(1, step))]
    min_turn = float(settings["min_turnover_cr"]) * 1e7
    min_px = float(settings["min_price"])

    evaluated: dict[tuple, dict] = {}                  # episode key -> record
    pick_keys: list[tuple] = []
    days_out = []
    for n, D in enumerate(replay, start=1):
        if progress:
            progress(n, len(replay), D)
        bpos = bench.index[bench["timestamp"].dt.date == D]
        if not len(bpos):
            continue
        bsub = bench.iloc[: int(bpos[0]) + 1]
        # universe + cheap cross-sectional stats
        uni, rs_vals = [], {}
        b = {"n": 0, "above50": 0, "above200": 0, "new_highs": 0, "new_lows": 0}
        for sid, s in stocks.items():
            i = s.pos.get(D)
            if i is None or i < 25:
                continue
            px = s.close[i]
            if px < min_px or not (s.turn20[i] >= min_turn):
                continue
            uni.append((sid, i))
            if not np.isnan(s.rs_raw[i]):
                rs_vals[sid] = float(s.rs_raw[i])
            b["n"] += 1
            b["above50"] += int(not np.isnan(s.sma50[i]) and px > s.sma50[i])
            b["above200"] += int(not np.isnan(s.sma200[i]) and px > s.sma200[i])
            if i >= 251:
                b["new_highs"] += int(px >= s.hi252[i] * 0.995)
                b["new_lows"] += int(px <= s.lo252[i] * 1.005)
        if not uni:
            continue
        k = max(1, b["n"])
        breadth = {"stocks": b["n"], "above50_pct": round(b["above50"] / k * 100, 1),
                   "above200_pct": round(b["above200"] / k * 100, 1),
                   "new_highs": b["new_highs"], "new_lows": b["new_lows"]}
        regime = compute_regime(bsub, breadth)
        ranks = ind.percentile_ranks(rs_vals)
        # sector proxy: mean RS rating of the sector's stocks today, ranked
        sec_rs = defaultdict(list)
        for sid, _ in uni:
            if sector_of.get(sid) and sid in ranks:
                sec_rs[sector_of[sid]].append(ranks[sid])
        order = sorted(((np.mean(v), name) for name, v in sec_rs.items() if len(v) >= 3), reverse=True)
        sectors = {name: {"rank": r + 1, "of": len(order)} for r, (_, name) in enumerate(order)}

        scored = []
        for sid, i in uni:
            s = stocks[sid]
            sym = sym_of[sid]
            info = ipo_info.get(sym)
            age = None
            if info and info.get("listed"):
                try:
                    age = (D - date.fromisoformat(str(info["listed"])[:10])).days
                except ValueError:
                    age = None
            young = age is not None and 0 <= age <= params.ipo_max_age_days
            # cheap pre-gate: every VCP / Flag needs price above the 50-DMA; IPO bases may be young
            if not young and (np.isnan(s.sma50[i]) or s.close[i] <= s.sma50[i]):
                continue
            sub = s.df.iloc[: i + 1]
            try:
                f = ind.features(sub, bench_close)
            except Exception:
                continue
            cands = []
            for fn in (detect_vcp, detect_flag):
                try:
                    c = fn(sub, f, params)
                    if c:
                        cands.append(c)
                except Exception:
                    pass
            if young:
                try:
                    c = detect_ipo(sub, f, params, listing_age_days=age, issue_price=info.get("issue_price"))
                    if c:
                        cands.append(c)
                except Exception:
                    pass
            for c in cands:
                if c.status not in ("ready", "triggered"):
                    continue
                raw = {"sid": sid, "u": {"symbol": sym, "inst": insts[sid]}, "f": f, "cand": c, "chart": [],
                       "overhead": ind.overhead_resistance(sub, c.entry)}
                try:
                    sc = eng._score(raw, ranks, sectors, {"events": {}, "deals": {}}, regime, D)
                except Exception as e:
                    logger.debug("backtest score failed %s: %s", sym, e)
                    continue
                sc["_i"] = i
                scored.append(sc)

        picks = _pick(scored, regime, settings)
        pick_ids = {(p["sid"], p["setup"]) for p in picks}
        for sc in scored:
            key = (sc["sid"], sc["setup"], round(sc["entry"], 1))
            is_pick = (sc["sid"], sc["setup"]) in pick_ids
            if key in evaluated:
                if is_pick and not evaluated[key]["pick"]:
                    evaluated[key]["pick"] = True          # first selected on a later day: count as a pick
                    pick_keys.append(key)
                continue
            s = stocks[sc["sid"]]
            after = s.df.iloc[sc["_i"] + 1: sc["_i"] + 1 + max_wait + max_hold + 5]
            res = evaluate_plan({"entry": sc["entry"], "stop": sc["stop"], "target1": sc["target1"],
                                 "target2": sc["target2"]}, after, max_wait=max_wait, max_hold=max_hold)
            evaluated[key] = {"date": D.isoformat(), "symbol": sc["symbol"], "setup": sc["setup"], "tier": sc["tier"],
                              "score": sc["score"], "status_at_signal": sc["status"], "regime": regime["label"],
                              "wide": sc["wide"], "rs": sc["rs"], "pick": is_pick, "res": res}
            if is_pick:
                pick_keys.append(key)
        days_out.append({"date": D.isoformat(), "regime": regime["label"], "universe": b["n"],
                         "patterns": len(scored), "picks": len(picks)})

    rows = list(evaluated.values())

    def summ(sel: list[dict]) -> dict:
        s = summarize([r["res"] for r in sel])
        return {**s, "edge": edge_verdict(s)}

    picks_rows = [evaluated[k] for k in dict.fromkeys(pick_keys)]
    groups = {
        "All patterns (ready / breakout)": summ(rows),
        "Not wide, RS ≥ 60": summ([r for r in rows if not r["wide"] and (r["rs"] or 0) >= 60]),
        "Grade A+ / A": summ([r for r in rows if r["tier"] in ("A+", "A")]),
        "Grade A+": summ([r for r in rows if r["tier"] == "A+"]),
        "Top picks": summ(picks_rows),
    }
    by_setup = {f"{st} — all": summ([r for r in rows if r["setup"] == st]) for st in ("VCP", "FLAG", "IPO")}
    by_setup.update({f"{st} — top picks": summ([r for r in picks_rows if r["setup"] == st]) for st in ("VCP", "FLAG", "IPO")})
    by_regime = {f"{g} — all": summ([r for r in rows if r["regime"] == g]) for g in ("uptrend", "caution", "downtrend")}
    by_regime.update({f"{g} — top picks": summ([r for r in picks_rows if r["regime"] == g]) for g in ("uptrend", "caution")})
    by_entry = {f"{st} — {'all' if w == 'all' else 'top picks'}": summ([r for r in (rows if w == "all" else picks_rows)
                                                                        if r["status_at_signal"] == st])
                for st in ("ready", "triggered") for w in ("all", "picks")}
    years_ = sorted({r["date"][:4] for r in rows})
    by_year = {y: {"all": summ([r for r in rows if r["date"].startswith(y)]),
                   "picks": summ([r for r in picks_rows if r["date"].startswith(y)])} for y in years_}
    closed = sorted([r for r in picks_rows if r["res"]["status"] in ("win", "loss", "breakeven", "timeout")],
                    key=lambda r: r["res"]["exit_on"] or r["date"])
    curve, cum = [], 0.0
    for r in closed:
        cum += r["res"]["r"]
        curve.append({"date": r["res"]["exit_on"], "r": round(cum, 2), "symbol": r["symbol"]})
    regimes = defaultdict(int)
    for d in days_out:
        regimes[d["regime"]] += 1
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "seconds": round(time.perf_counter() - t0, 1),
        "params": {"years": years, "step_sessions": step, "max_wait": max_wait, "max_hold": max_hold,
                   "top_picks": settings["top_picks"], "max_per_sector": settings["max_per_sector"],
                   "min_turnover_cr": settings["min_turnover_cr"]},
        "period": {"from": replay[0].isoformat() if replay else None, "to": replay[-1].isoformat() if replay else None,
                   "replay_days": len(days_out), "stocks": len(stocks),
                   "avg_universe": round(float(np.mean([d["universe"] for d in days_out])), 0) if days_out else 0,
                   "regime_days": dict(regimes)},
        "groups": groups, "by_setup": by_setup, "by_regime": by_regime, "by_entry": by_entry, "by_year": by_year,
        "curve": curve,
        "recent_picks": [{k: v for k, v in r.items() if k != "res"} | {"outcome": r["res"]["status"], "r": r["res"]["r"]}
                         for r in sorted(picks_rows, key=lambda r: r["date"], reverse=True)[:60]],
        "caveats": [
            "Universe is today's stock list: delisted / collapsed stocks are missing (survivorship bias, flatters results).",
            "Sector strength is a proxy (average RS rating of the sector's stocks); historical sector scores were not stored.",
            "Delivery %, bulk/block deals and the results calendar were not available historically (neutral in the score).",
            "Each pattern episode is counted once, on the first day it qualified; fills, gaps and stops follow the Scorecard rules.",
        ],
    }


def _path():
    from backend.config import DATA_DIR

    p = DATA_DIR / "swing"
    p.mkdir(parents=True, exist_ok=True)
    return p / "backtest.json"


def save(result: dict) -> None:
    """Atomic write: a crash mid-save never leaves a truncated result behind."""
    import os
    import tempfile

    path = _path()
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(result, f, default=str)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
