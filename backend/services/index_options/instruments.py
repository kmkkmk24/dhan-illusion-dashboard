"""
The indices the trade controller manages (Nifty on NSE, Sensex on BSE) and how a Dhan position row
maps to one of them.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Index:
    name: str                 # NIFTY | SENSEX (root of Dhan's tradingSymbol)
    label: str
    index_sid: str            # IDX_I security id (spot, candles, option-chain underlying)
    fno_segment: str          # option orders / quotes
    lot_size: int             # fallback when the scrip master is unavailable
    strike_step: int


INDICES: dict[str, Index] = {
    "NIFTY": Index("NIFTY", "Nifty 50", "13", "NSE_FNO", 65, 50),
    "SENSEX": Index("SENSEX", "Sensex", "51", "BSE_FNO", 25, 100),
}
INDEX_SEGMENT = "IDX_I"


def get_index(name: str) -> Optional[Index]:
    return INDICES.get(str(name or "").upper())


def enabled(settings: dict) -> list[Index]:
    names = [str(x).upper() for x in (settings.get("underlyings") or [])]
    return [INDICES[n] for n in names if n in INDICES]


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


@dataclass
class PositionRow:
    """One Dhan position, normalised."""
    index: Index
    security_id: str
    trading_symbol: str
    segment: str
    product: str              # INTRADAY | MARGIN | ...
    side: str                 # CE | PE
    strike: float
    expiry: Optional[date]
    net_qty: int
    avg: float
    realized: float
    unrealized: float

    @property
    def label(self) -> str:
        return f"{self.index.name} {self.strike:.0f} {self.side}"


def parse_position(row: dict, allowed: list[Index]) -> Optional[PositionRow]:
    """A Dhan /positions row -> PositionRow, or None if it is not an option on a managed index."""
    seg = str(row.get("exchangeSegment") or "")
    sym = str(row.get("tradingSymbol") or "")
    root = sym.split("-")[0].strip().upper()
    idx = next((i for i in allowed if i.name == root and i.fno_segment == seg), None)
    if idx is None:
        return None
    opt = str(row.get("drvOptionType") or "").upper()
    side = "CE" if opt in ("CALL", "CE") else "PE" if opt in ("PUT", "PE") else None
    if side is None:
        return None                       # futures etc.
    exp = None
    try:
        exp = datetime.strptime(str(row.get("drvExpiryDate"))[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        pass
    net = int(_f(row.get("netQty")))
    avg = _f(row.get("costPrice")) or _f(row.get("buyAvg"))
    return PositionRow(index=idx, security_id=str(row.get("securityId")), trading_symbol=sym, segment=seg,
                       product=str(row.get("productType") or "INTRADAY").upper(), side=side,
                       strike=_f(row.get("drvStrikePrice")), expiry=exp, net_qty=net, avg=avg,
                       realized=_f(row.get("realizedProfit")), unrealized=_f(row.get("unrealizedProfit")))


# ── lot sizes from the scrip master (one table per day) ──────────────────
# The scrip master is a big CSV: it is downloaded and parsed at most once a day (parsing runs off the
# event loop), reduced to {security id: lot} for Nifty / Sensex options, and saved to disk so restarts
# and reloads reuse it instead of downloading again.

_lots: dict = {"day": None, "by_sid": {}, "by_index": {}}
_lots_lock: Optional[asyncio.Lock] = None


def _lots_path():
    from backend.config import DATA_DIR

    p = DATA_DIR / "index_options"
    p.mkdir(parents=True, exist_ok=True)
    return p / "lot_sizes.json"


def _parse_master(text: str) -> dict:
    import io

    import pandas as pd

    df = pd.read_csv(io.StringIO(text), usecols=lambda c: c in ("SECURITY_ID", "INSTRUMENT", "UNDERLYING_SYMBOL",
                                                                 "LOT_SIZE", "EXCH_ID"), low_memory=False)
    df = df[(df["INSTRUMENT"] == "OPTIDX") & (df["UNDERLYING_SYMBOL"].astype(str).str.upper().isin(list(INDICES)))]
    by_sid, by_index = {}, {}
    for sid, lot, und in zip(df["SECURITY_ID"], df["LOT_SIZE"], df["UNDERLYING_SYMBOL"].astype(str).str.upper()):
        n = int(_f(lot))
        if n > 0:
            by_sid[str(sid).split(".")[0]] = n
            by_index.setdefault(und, {}).setdefault(n, 0)
            by_index[und][n] += 1
    return {"by_sid": by_sid, "by_index": {k: max(v, key=v.get) for k, v in by_index.items()}}


async def _load_lots() -> None:
    import asyncio
    import json

    global _lots_lock
    today = date.today().isoformat()
    if _lots["day"] == today:
        return
    if _lots_lock is None:
        _lots_lock = asyncio.Lock()
    async with _lots_lock:
        if _lots["day"] == today:
            return
        try:
            saved = json.loads(_lots_path().read_text(encoding="utf-8"))
            if saved.get("day") == today and saved.get("by_sid"):
                _lots.update(saved)
                return
        except (OSError, ValueError):
            pass
        import httpx

        from backend.services.dhan_client import INSTRUMENT_SCRIP_MASTER_URL

        try:
            async with httpx.AsyncClient(timeout=60.0) as http:
                r = await http.get(INSTRUMENT_SCRIP_MASTER_URL)
                r.raise_for_status()
            parsed = await asyncio.to_thread(_parse_master, r.text)
        except Exception as e:
            logger.warning("Lot sizes from the scrip master unavailable: %s", e)
            return
        _lots.update(day=today, **parsed)
        try:
            _lots_path().write_text(json.dumps(_lots), encoding="utf-8")
        except OSError:
            pass
        logger.info("Index option lot sizes loaded: %d contracts", len(parsed["by_sid"]))


async def lot_size(security_id: str, idx: Index) -> int:
    await _load_lots()
    lot = _lots["by_sid"].get(str(security_id))
    return int(lot or _lots["by_index"].get(idx.name) or idx.lot_size)


def lot_size_now(security_id: str, idx: Index) -> int:
    """Without waiting: today's table, else the index's usual lot (the table loads in the background)."""
    lot = _lots["by_sid"].get(str(security_id)) if _lots["day"] == date.today().isoformat() else None
    if lot is None:
        import asyncio

        try:
            asyncio.get_running_loop().create_task(warm_up())
        except RuntimeError:
            pass
    return int(lot or _lots["by_index"].get(idx.name) or idx.lot_size)


async def warm_up() -> None:
    """Load today's lot sizes in the background (server start / controller start)."""
    try:
        await _load_lots()
    except Exception as e:
        logger.debug("lot size warm-up failed: %s", e)
