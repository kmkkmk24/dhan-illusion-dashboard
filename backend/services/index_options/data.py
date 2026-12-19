"""
Market data for the index options engine: NIFTY 5m candles, current-month futures 5m candles
(real volume for VWAP), daily candles, India VIX and the option chain.

Instruments come from config.yaml `index_options.underlyings` with NIFTY defaults. The futures
contract and the live lot size come from Dhan's scrip master (cached for the day).
"""

from __future__ import annotations

import asyncio
import logging
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

import pandas as pd

from backend.services.index_options.chain import Chain, fill_greeks, parse_chain

logger = logging.getLogger(__name__)

BAR_MINUTES = 5


@dataclass
class Underlying:
    key: str = "nifty"
    name: str = "NIFTY 50"
    symbol: str = "NIFTY"                # scrip-master UNDERLYING_SYMBOL
    security_id: str = "13"
    segment: str = "IDX_I"               # index candles + option chain underlying segment
    fno_segment: str = "NSE_FNO"         # option / futures orders and quotes
    vix_security_id: str = "21"
    lot_size: int = 65


def get_underlying(key: str = "nifty") -> Underlying:
    from backend.config import get_config

    cfg = ((get_config().get("index_options") or {}).get("underlyings") or {}).get(key) or {}
    base = Underlying()
    return Underlying(**{**base.__dict__, **{k: v for k, v in cfg.items() if k in base.__dict__}, "key": key})


# ── scrip master: futures contract + lot size ────────────────────────────

_master_cache: dict[str, object] = {}


async def _master_rows(symbol: str) -> pd.DataFrame:
    """NSE index derivative rows (FUTIDX + OPTIDX) for `symbol`, cached per day."""
    key = f"{date.today().isoformat()}:{symbol}"
    if key in _master_cache:
        return _master_cache[key]  # type: ignore[return-value]
    from backend.services.dhan_client import download_scrip_master

    df = await download_scrip_master()
    rows = df[(df["EXCH_ID"] == "NSE") & (df["SEGMENT"] == "D")
              & (df["INSTRUMENT"].isin(["FUTIDX", "OPTIDX"]))
              & (df["UNDERLYING_SYMBOL"].astype(str).str.upper() == symbol.upper())].copy()
    rows["_exp"] = pd.to_datetime(rows["SM_EXPIRY_DATE"], errors="coerce").dt.date
    _master_cache.clear()
    _master_cache[key] = rows
    return rows


async def current_future(u: Underlying) -> Optional[dict]:
    """Nearest live futures contract: {"security_id", "expiry", "lot_size"}."""
    try:
        rows = await _master_rows(u.symbol)
    except Exception as e:
        logger.warning("Scrip master unavailable for futures lookup: %s", e)
        return None
    fut = rows[(rows["INSTRUMENT"] == "FUTIDX") & (rows["_exp"] >= date.today())].sort_values("_exp")
    if fut.empty:
        return None
    r = fut.iloc[0]
    lot = int(float(r.get("LOT_SIZE") or 0)) or u.lot_size
    return {"security_id": str(int(r["SECURITY_ID"])), "expiry": r["_exp"], "lot_size": lot}


async def live_lot_size(u: Underlying) -> int:
    fut = await current_future(u)
    return int(fut["lot_size"]) if fut else u.lot_size


# ── candles ───────────────────────────────────────────────────────────────

def drop_open_bar(df: Optional[pd.DataFrame], now: datetime, minutes: int = BAR_MINUTES) -> Optional[pd.DataFrame]:
    """Remove the still-forming last bar so signals only use closed candles."""
    if df is None or df.empty:
        return df
    last = pd.to_datetime(df["timestamp"].iloc[-1])
    if last + timedelta(minutes=minutes) > now:
        return df.iloc[:-1].reset_index(drop=True)
    return df


async def intraday(client, *, security_id: str, segment: str, instrument: str, days: int,
                   now: datetime, interval: int = BAR_MINUTES) -> Optional[pd.DataFrame]:
    df = await client.get_intraday_data(
        security_id=security_id, exchange_segment=segment, instrument=instrument,
        interval=interval, from_date=(now - timedelta(days=days)).strftime("%Y-%m-%d 09:15:00"),
        to_date=now.strftime("%Y-%m-%d %H:%M:00"),
    )
    return drop_open_bar(df, now, interval)


async def daily(client, *, security_id: str, segment: str, instrument: str, days: int) -> Optional[pd.DataFrame]:
    today = date.today()
    return await client.get_historical_daily_data(
        security_id=security_id, exchange_segment=segment, instrument=instrument,
        from_date=today - timedelta(days=days), to_date=today,
    )


async def vix_now(client, u: Underlying) -> Optional[float]:
    try:
        res = await client.get_market_quote_ltp([u.vix_security_id], u.segment)
        row = ((res or {}).get("data") or {}).get(u.segment, {}).get(str(u.vix_security_id)) or {}
        v = float(row.get("last_price") or 0)
        return v or None
    except Exception:
        return None


# ── expiries + chain ──────────────────────────────────────────────────────

def pick_expiry(expiries: list[str] | None, mode: str, today: Optional[date] = None,
                min_days_positional: int = 7) -> Optional[str]:
    """
    intraday   -> nearest weekly expiry (today on expiry day)
    positional -> current monthly expiry (last expiry of the month), rolled to next month when
                  fewer than `min_days_positional` calendar days remain
    """
    today = today or date.today()
    ds = sorted(d for d in (_d(x) for x in (expiries or [])) if d and d >= today)
    if not ds:
        return None
    if mode != "positional":
        return ds[0].isoformat()
    monthly = []
    for d in ds:
        same = [x for x in ds if (x.year, x.month) == (d.year, d.month)]
        if d == max(same):
            monthly.append(d)
    for d in monthly:
        if (d - today).days >= min_days_positional:
            return d.isoformat()
    return (monthly or ds)[-1].isoformat()


def _d(x) -> Optional[date]:
    try:
        return datetime.strptime(str(x)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def is_expiry_day(expiries: list[str] | None, today: Optional[date] = None) -> bool:
    today = today or date.today()
    return any(_d(x) == today for x in (expiries or []))


_chain_cache: dict[tuple, tuple[float, dict]] = {}
_chain_lock: Optional[asyncio.Lock] = None
CHAIN_TTL_S = 5.0          # Dhan allows one option-chain request per 3 s: share recent responses


async def _raw_chain(client, u: Underlying, expiry: str) -> Optional[dict]:
    global _chain_lock
    if _chain_lock is None:
        _chain_lock = asyncio.Lock()
    key = (u.security_id, u.segment, expiry)
    async with _chain_lock:
        hit = _chain_cache.get(key)
        if hit and _time.monotonic() - hit[0] < CHAIN_TTL_S:
            return hit[1]
        raw = await client.get_option_chain(u.security_id, u.segment, expiry)
        if not raw or not isinstance(raw, dict) or not raw.get("data"):
            await asyncio.sleep(3.1)            # rate-limited or a blip: one retry after the window
            raw = await client.get_option_chain(u.security_id, u.segment, expiry)
        if raw and isinstance(raw, dict) and raw.get("data"):
            _chain_cache[key] = (_time.monotonic(), raw)
            return raw
        return None


async def option_chain(client, u: Underlying, expiry: str, now: datetime, r: float) -> Optional[Chain]:
    raw = await _raw_chain(client, u, expiry)
    if not raw:
        return None
    chain = parse_chain(raw, expiry)
    return fill_greeks(chain, now, r) if chain else None


# ── one snapshot for the scanner ──────────────────────────────────────────

@dataclass
class Snapshot:
    now: datetime
    underlying: Underlying
    bars: Optional[pd.DataFrame]             # index 5m, last few sessions, closed bars only
    futures_bars: Optional[pd.DataFrame]
    daily: Optional[pd.DataFrame]
    vix: Optional[float]
    expiries: list[str]
    chain: Optional[Chain]
    expiry: Optional[str]
    expiry_day: bool
    lot_size: int
    errors: list[str]


async def load_snapshot(client, u: Underlying, *, mode: str, now: datetime, r: float) -> Snapshot:
    errors: list[str] = []
    bars = await intraday(client, security_id=u.security_id, segment=u.segment, instrument="INDEX",
                          days=6, now=now)
    if bars is None or bars.empty:
        errors.append("no index intraday candles")
    fut = await current_future(u)
    fut_bars = None
    if fut:
        fut_bars = await intraday(client, security_id=fut["security_id"], segment=u.fno_segment,
                                  instrument="FUTIDX", days=2, now=now)
    else:
        errors.append("futures contract not found: VWAP falls back to time-weighted")
    dly = await daily(client, security_id=u.security_id, segment=u.segment, instrument="INDEX", days=200)
    if dly is None or dly.empty:
        errors.append("no daily candles")
    vix = await vix_now(client, u)
    expiries = await client.get_expiry_list(u.security_id, u.segment) or []
    expiry = pick_expiry(expiries, mode, now.date())
    chain = await option_chain(client, u, expiry, now, r) if expiry else None
    if chain is None:
        errors.append("option chain unavailable")
    return Snapshot(
        now=now, underlying=u, bars=bars, futures_bars=fut_bars, daily=dly, vix=vix,
        expiries=list(expiries), chain=chain, expiry=expiry,
        expiry_day=is_expiry_day(expiries, now.date()),
        lot_size=int(fut["lot_size"]) if fut else u.lot_size, errors=errors,
    )
