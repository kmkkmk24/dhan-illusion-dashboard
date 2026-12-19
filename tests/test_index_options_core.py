"""Index options engine, Phase 1: Greeks, chain parsing, levels, day type, strike ranking, sizing."""

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

import backend.config as config_mod
from backend.services.index_options import chain as C
from backend.services.index_options import greeks as G
from backend.services.index_options import levels as L
from backend.services.index_options.daytype import classify_day, cpr_expectation, efficiency_ratio, vix_regime
from backend.services.index_options.settings import DEFAULTS, get_settings, save_settings
from backend.services.index_options.sizing import plan_trade, split_lots
from backend.services.index_options.strikes import rank_strikes

R = 0.065
NOW = datetime(2026, 11, 30, 10, 30)          # Monday
EXPIRY = "2026-12-01"                          # Tuesday weekly expiry
SPOT = 24000.0


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setattr(config_mod, "DATA_DIR", d)
    return d


def S(**over):
    s = dict(DEFAULTS)
    s['min_premium_sl_pct'] = 0.0   # sizing arithmetic tests use tight stops on purpose
    s.update(over)
    return s


def dhan_chain(spot=SPOT, expiry=EXPIRY, now=NOW, iv=0.13, with_greeks=True, step=50, n=12,
               oi=500000, spread=0.5, oi_overrides=None):
    """A Dhan-shaped /optionchain response priced with Black-Scholes."""
    t = G.years_to_expiry(now, expiry)
    oc = {}
    atm = round(spot / step) * step
    for i in range(-n, n + 1):
        k = atm + i * step
        row = {}
        for side in ("CE", "PE"):
            px = G.price(side, spot, k, t, R, iv)
            g = G.greeks(side, spot, k, t, R, iv)
            this_oi = (oi_overrides or {}).get((k, side), oi)
            row[side.lower()] = {
                "last_price": round(px, 2),
                "top_bid_price": round(max(0.05, px - spread / 2), 2),
                "top_ask_price": round(px + spread / 2, 2),
                "oi": this_oi, "previous_oi": int(this_oi * 0.9), "volume": 100000,
                "implied_volatility": iv * 100 if with_greeks else 0,
                "greeks": ({"delta": g["delta"], "gamma": g["gamma"], "theta": g["theta"], "vega": g["vega"]}
                           if with_greeks else {}),
                "security_id": f"{int(k)}{side}",
            }
        oc[f"{k:.6f}"] = row
    return {"data": {"last_price": spot, "oc": oc}, "status": "success"}


def parsed(**kw):
    ch = C.parse_chain(dhan_chain(**kw), EXPIRY)
    return C.fill_greeks(ch, NOW, R)


# ── greeks ────────────────────────────────────────────────────────────────

def test_put_call_parity_and_delta_signs():
    t = 3 / 365
    ce = G.price("CE", SPOT, 24000, t, R, 0.13)
    pe = G.price("PE", SPOT, 24000, t, R, 0.13)
    assert ce - pe == pytest.approx(SPOT - 24000 * np.exp(-R * t), abs=0.01)
    gc, gp = G.greeks("CE", SPOT, 24000, t, R, 0.13), G.greeks("PE", SPOT, 24000, t, R, 0.13)
    assert 0.45 < gc["delta"] < 0.6 and -0.55 < gp["delta"] < -0.4
    assert gc["delta"] - gp["delta"] == pytest.approx(1.0, abs=1e-9)
    assert gc["theta"] < 0 and gc["gamma"] > 0 and gc["vega"] > 0


def test_implied_vol_round_trip():
    t = 5 / 365
    for side, k in (("CE", 24200), ("PE", 23800), ("CE", 23900)):
        px = G.price(side, SPOT, k, t, R, 0.155)
        assert G.implied_vol(side, px, SPOT, k, t, R) == pytest.approx(0.155, abs=1e-3)
    assert G.implied_vol("CE", 0.0, SPOT, 24000, t, R) is None


def test_years_to_expiry_and_reprice_at_expiry_is_intrinsic():
    t = G.years_to_expiry(datetime(2026, 12, 1, 15, 29), EXPIRY)
    assert t == pytest.approx(1 / G.MINUTES_PER_YEAR)
    px = G.reprice("CE", 24000, 0.13, R, now=datetime(2026, 12, 1, 15, 0), expiry=EXPIRY,
                   new_spot=24100, minutes_ahead=30)
    assert px == pytest.approx(100, abs=0.5)


# ── chain ─────────────────────────────────────────────────────────────────

def test_parse_chain_and_model_greeks_fill():
    ch = parsed(with_greeks=False)
    assert ch.spot == SPOT and ch.atm_strike() == 24000
    q = ch.get(24000, "CE")
    assert q.greeks_source == "model"
    assert q.iv == pytest.approx(0.13, abs=0.01)
    assert 0.45 < q.delta < 0.6 and q.theta < 0
    assert q.spread_pct == pytest.approx(0.5 / q.mid * 100, rel=1e-6)


def test_oi_profile_walls_pcr_and_buildup():
    ov = {(24200.0, "CE"): 3_000_000, (23800.0, "PE"): 2_500_000}
    ch = parsed(oi_overrides=ov)
    p = C.oi_profile(ch)
    assert p["call_wall"] == 24200 and p["put_wall"] == 23800
    assert p["max_call_writing"] == 24200 and p["pcr"] is not None
    assert C.buildup(+10, +1000) == "long_buildup"
    assert C.buildup(-10, +1000) == "short_buildup"
    assert C.buildup(+10, -1000) == "short_covering"
    assert C.buildup(-10, -1000) == "long_unwinding"


def test_parse_chain_rejects_garbage():
    assert C.parse_chain({}, EXPIRY) is None
    assert C.parse_chain({"data": {"last_price": 0, "oc": {}}}, EXPIRY) is None


# ── levels ────────────────────────────────────────────────────────────────

def _daily(n=30, end=date(2026, 11, 27), base=23800.0):
    days = pd.bdate_range(end=end, periods=n)
    rng = np.random.default_rng(1)
    close = base + np.cumsum(rng.normal(0, 40, n))
    return pd.DataFrame({"timestamp": days, "open": close - 10, "high": close + 80,
                         "low": close - 80, "close": close})


def _bars(session: date, closes, volume=0, start="09:15"):
    t0 = datetime.combine(session, datetime.strptime(start, "%H:%M").time())
    ts = [t0 + timedelta(minutes=5 * i) for i in range(len(closes))]
    c = np.asarray(closes, dtype=float)
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"timestamp": ts, "open": o, "high": np.maximum(o, c) + 5,
                         "low": np.minimum(o, c) - 5, "close": c, "volume": volume})


def test_cpr_math():
    c = L.cpr(24100, 23900, 24050)
    assert c["pivot"] == pytest.approx(24016.667, abs=1e-3)
    assert c["tc"] >= c["bc"] and c["r1"] > c["pivot"] > c["s1"]


def test_build_levels_prev_day_orb_and_vwap_sources():
    session = date(2026, 11, 30)
    daily = _daily()
    bars = _bars(session, np.linspace(24000, 24100, 12))
    lv = L.build_levels(session=session, daily=daily, intraday=bars, orb_minutes=15)
    prev = daily.iloc[-1]
    assert lv.prev_high == pytest.approx(prev["high"]) and lv.prev_low == pytest.approx(prev["low"])
    assert lv.or_complete and lv.or_high is not None
    assert lv.vwap_source == "twap"                     # index has no volume
    assert lv.week_high is not None
    tags = {t for lev in lv.levels for t in lev.tags}
    assert {"PDH", "PDL", "ORH", "ORL"} <= tags and "VWAP" not in tags

    fut = _bars(session, np.linspace(24050, 24150, 12), volume=1000)
    lv2 = L.build_levels(session=session, daily=daily, intraday=bars, futures_intraday=fut)
    assert lv2.vwap_source == "futures"
    assert lv2.resistance_above(24050) is not None and lv2.support_below(24050) is not None


def test_opening_range_incomplete_early():
    session = date(2026, 11, 30)
    h, lo, done = L.opening_range(_bars(session, [24000, 24010]), 15)
    assert h is not None and not done


def test_merge_levels_clusters_and_adds_strength():
    out = L.merge_levels([(24000, "PDH"), (24005, "RN"), (24300, "R1")], tolerance=12)
    assert len(out) == 2
    assert set(out[0].tags) == {"PDH", "RN"} and out[0].strength == 4


# ── day type ──────────────────────────────────────────────────────────────

def _levels_for(session, bars, fut=None):
    return L.build_levels(session=session, daily=_daily(), intraday=bars, futures_intraday=fut)


def test_trend_day_up_and_range_day():
    session = date(2026, 11, 30)
    s = S()
    up = _bars(session, np.linspace(24000, 24200, 20))
    fut_up = _bars(session, np.linspace(24000, 24200, 20), volume=1000)
    d = classify_day(up, _levels_for(session, up, fut_up), s, atr=200, futures_bars=fut_up)
    assert d["day_type"] == "trend_up" and d["allowed"] == ["trend"]
    down = _bars(session, np.linspace(24200, 24000, 20))
    fut_dn = down.assign(volume=1000)
    assert classify_day(down, _levels_for(session, down, fut_dn), s, atr=200,
                        futures_bars=fut_dn)["day_type"] == "trend_down"

    chop = _bars(session, [24000 + (15 if i % 2 else -15) for i in range(20)])
    fut_chop = chop.assign(volume=1000)
    d2 = classify_day(chop, _levels_for(session, chop, fut_chop), s, atr=200, futures_bars=fut_chop)
    assert d2["day_type"] == "range" and d2["allowed"] == ["reversal"]


def test_forming_cpr_expectation_vix():
    s = S()
    assert cpr_expectation(0.05, s) == "trend_likely"
    assert cpr_expectation(0.5, s) == "range_likely"
    assert vix_regime(26, s)["label"] == "extreme" and vix_regime(11, s)["label"] == "low"
    session = date(2026, 11, 30)
    few = _bars(session, [24000, 24010])
    assert classify_day(few, _levels_for(session, few), s)["day_type"] == "forming"
    assert efficiency_ratio(pd.Series([1, 2, 3, 4])) == pytest.approx(1.0)


# ── strike ranking ────────────────────────────────────────────────────────

def test_rank_strikes_picks_liquid_in_band_strike():
    ch = parsed()
    res = rank_strikes(ch, direction="CE", spot_target=24120, spot_sl=23960, now=NOW, settings=S())
    best = res["best"]
    assert best is not None
    lo, hi = res["delta_band"]
    assert lo <= abs(best["delta"]) <= hi
    assert best["reward"] > 0 and best["risk"] > 0 and best["rr"] > 0
    assert best["premium_target"] > best["entry"] > best["premium_sl"]
    scores = [e["score"] for e in res["ranked"]]
    assert scores == sorted(scores, reverse=True)


def test_rank_strikes_put_side_and_validation():
    ch = parsed()
    res = rank_strikes(ch, direction="PE", spot_target=23880, spot_sl=24040, now=NOW, settings=S())
    assert res["best"] and res["best"]["side"] == "PE"
    with pytest.raises(ValueError):
        rank_strikes(ch, direction="CE", spot_target=23900, spot_sl=23800, now=NOW, settings=S())


def test_theta_budget_rejects_slow_trades():
    ch = parsed()
    res = rank_strikes(ch, direction="CE", spot_target=24030, spot_sl=23990, now=NOW,
                       settings=S(intraday_hold_minutes=600, theta_budget_pct=10))
    assert res["best"] is None
    assert any("decay" in r["rejected"] or "pay" in r["rejected"] for r in res["rejected"])


def test_illiquid_strikes_are_rejected():
    ch = parsed(oi=1000)
    res = rank_strikes(ch, direction="CE", spot_target=24120, spot_sl=23960, now=NOW, settings=S())
    assert res["best"] is None and all("open interest" in r["rejected"] for r in res["rejected"])


# ── sizing / reverse calculator ───────────────────────────────────────────

def test_split_lots():
    assert split_lots(1, 0.5) == (0, 1)
    assert split_lots(2, 0.5) == (1, 1)
    assert split_lots(3, 0.5) == (2, 1)
    assert split_lots(4, 0.5) == (2, 2)


def test_goal_reached_within_limits():
    p = plan_trade(entry=150, sl=140, settings=S(), goal=2000)  # risk ₹650/lot, T1 160, T2 170
    assert p["ok"] and p["lots"] == 3 and p["goal_met"]
    assert p["t1_lots"] == 2 and p["runner_lots"] == 1
    assert p["profit_t1_t2"] == pytest.approx(2 * 10 * 65 + 1 * 20 * 65)
    assert p["loss_at_sl"] == pytest.approx(3 * 650)


def test_goal_capped_by_risk_shows_realistic_profit():
    p = plan_trade(entry=150, sl=120, t1=180, t2=210, settings=S(), goal=10000)
    assert p["ok"] and p["lots"] == 1 and not p["goal_met"]
    assert p["limited_by"] == "risk_per_trade"
    assert p["profit_t1_t2"] == pytest.approx(60 * 65)
    assert "realistic profit" in p["goal_note"]


def test_blocked_by_daily_loss_and_oversized_lot():
    assert not plan_trade(entry=150, sl=140, settings=S(), daily_pnl=-8000)["ok"]
    big = plan_trade(entry=200, sl=100, settings=S())
    assert not big["ok"] and "per-trade limit" in big["reason"]
    left = plan_trade(entry=150, sl=140, settings=S(), daily_pnl=-7000)   # ₹1,000 left -> 1 lot
    assert left["ok"] and left["lots"] == 1 and left["limited_by"] == "daily_loss_left"


def test_capital_cap_and_bad_inputs():
    p = plan_trade(entry=150, sl=145, settings=S(capital=20000))  # 1 lot = ₹9,750
    assert p["lots"] == 2 and p["limited_by"] == "capital"
    assert not plan_trade(entry=150, sl=160, settings=S())["ok"]


# ── settings ──────────────────────────────────────────────────────────────

def test_settings_override_and_clamp():
    assert get_settings()["risk_per_trade"] == 3000.0
    s = save_settings({"risk_per_trade": 5000, "t1_fraction": 5, "bogus": 1})
    assert s["risk_per_trade"] == 5000.0 and s["t1_fraction"] == 0.9 and "bogus" not in s


def test_tight_stop_is_widened_to_the_noise_floor():
    p = plan_trade(entry=129.2, sl=124.45, settings=S(min_premium_sl_pct=12))
    assert p['sl'] == pytest.approx(round(129.2 * 0.88, 2)) and p['stop_note']
    assert p['lots'] == 2 and p['loss_at_sl'] <= 3000          # ₹1,007/lot; 9 lots before the floor
    assert plan_trade(entry=129.2, sl=124.45, settings=S())['lots'] == 9
