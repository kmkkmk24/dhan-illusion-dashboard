"""Index Trading API: the trade controller (take, manage and exit Nifty / Sensex option positions)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.models.database import get_db
from backend.models.tables import Trade
from backend.services import order_safety as osf
from backend.services.index_options import alerts, broker, controller as C, live, streams
from backend.services.index_options import backtest as BT
from backend.services.index_options import instruments as IX
from backend.services.index_options.settings import get_settings, save_settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/index-options", tags=["index-options"])


def _client():
    from backend.services.dhan_client import DhanClient

    return DhanClient()


# ── settings + status ─────────────────────────────────────────────────────

@router.get("/settings")
def read_settings():
    return get_settings()


@router.post("/settings")
async def write_settings(changes: dict):
    out = save_settings(changes)
    if out.get("controller_enabled"):
        await C.ensure_running()
    return out


_funds_cache: dict = {"at": 0.0, "value": None}
FUNDS_TTL_S = 10.0
_dhan_pos_cache: dict = {"at": 0.0, "value": None}
DHAN_POS_TTL_S = 5.0
_expiry_cache: dict[str, tuple[float, list]] = {}
EXPIRY_TTL_S = 600.0


async def _funds(client) -> Optional[dict]:
    now = time.monotonic()
    if _funds_cache["value"] is not None and now - _funds_cache["at"] <= FUNDS_TTL_S:
        return _funds_cache["value"]
    funds = await client.get_fund_limit()
    if isinstance(funds, dict):
        _funds_cache.update(at=now, value={"available": funds.get("availabelBalance", funds.get("availableBalance")),
                                           "utilized": funds.get("utilizedAmount")})
    return _funds_cache["value"]


async def _expiries(client, u) -> list:
    now = time.monotonic()
    hit = _expiry_cache.get(u.security_id)
    if hit and now - hit[0] <= EXPIRY_TTL_S:
        return hit[1]
    exps = await client.get_expiry_list(u.security_id, u.segment) or []
    if exps:
        _expiry_cache[u.security_id] = (now, list(exps))
    return list(exps)


@router.get("/status")
async def status():
    out = C.status()
    client = _client()
    try:
        funds, prices = await asyncio.gather(_funds(client), C.index_prices(client, IX.enabled(get_settings())),
                                             return_exceptions=True)
        if isinstance(funds, dict):
            out["funds"] = funds
        elif isinstance(funds, Exception):
            out["funds_error"] = str(funds)
        out["indices"] = prices if isinstance(prices, dict) else {}
        out["index_keys"] = {i.name: f"{IX.INDEX_SEGMENT}:{i.index_sid}" for i in IX.enabled(get_settings())}
    finally:
        await client.close()
    return out


# ── positions ─────────────────────────────────────────────────────────────

def _views(db: Session, rows: list[Trade], prices: dict, idx_px: dict) -> list[dict]:
    out = []
    for t in rows:
        c = C.ctl(t)
        out.append(C.trade_view(t, prices.get((c.get("segment"), t.security_id)), idx_px.get(c.get("index"))))
    return out


@router.get("/positions")
async def list_positions(db: Session = Depends(get_db)):
    s = get_settings()
    rows = C.open_trades(db)
    client = _client()
    prices, idx_px, unmanaged = {}, {}, []
    try:
        # one shared price request for the open positions and the indices
        want = {IX.INDEX_SEGMENT: [i.index_sid for i in IX.enabled(s)]}
        for t in rows:
            want.setdefault(C.ctl(t).get("segment"), []).append(t.security_id)
        got = await broker.ltps(client, want)
        prices = {k: v for k, v in got.items() if k[0] != IX.INDEX_SEGMENT}
        idx_px = {i.name: got.get((IX.INDEX_SEGMENT, i.index_sid)) for i in IX.enabled(s)}
        if not s.get("controller_enabled"):
            # show what would be picked up once the controller is switched on (cached briefly)
            if _dhan_pos_cache["value"] is not None and time.monotonic() - _dhan_pos_cache["at"] <= DHAN_POS_TTL_S:
                dh = _dhan_pos_cache["value"]
            else:
                dh = await C.positions(client, s) or []
                _dhan_pos_cache.update(at=time.monotonic(), value=dh)
            unmanaged = [{"label": p.label, "qty": p.net_qty, "avg": p.avg, "product": p.product,
                          "expiry": p.expiry.isoformat() if p.expiry else None,
                          "pnl": round(p.realized + p.unrealized, 2)} for p in dh if p.net_qty != 0]
    finally:
        await client.close()
    today = date.today()
    closed = (db.query(Trade).filter(Trade.notes == C.NOTE, Trade.status == "closed", Trade.exit_date == today)
              .order_by(Trade.exit_at.desc()).all())
    return {"open": _views(db, rows, prices, idx_px), "closed_today": [C.trade_view(t) for t in closed],
            "unmanaged": unmanaged, "indices": idx_px, "status": C.status()}


@router.post("/positions/sync")
async def sync_now(db: Session = Depends(get_db)):
    s = get_settings()
    if not s.get("controller_enabled"):
        raise HTTPException(400, "The trade controller is off")
    client = _client()
    try:
        return await C.sync(db, client, datetime.now(), s)
    finally:
        await client.close()


class RulesRequest(BaseModel):
    loss_per_lot: Optional[float] = None
    loss_cap: Optional[float] = None
    trail_start: Optional[float] = None
    trail_lock: Optional[float] = None
    trail_step: Optional[float] = None
    level: Optional[float] = None
    level_on: Optional[bool] = None
    backup_premium: Optional[bool] = None
    backup_level: Optional[bool] = None
    expiry_tight: Optional[bool] = None
    expiry_trail_start: Optional[float] = None
    expiry_trail_lock: Optional[float] = None
    expiry_trail_step: Optional[float] = None
    clear_level: bool = False


@router.post("/positions/{trade_id}/rules")
async def change_rules(trade_id: int, req: RulesRequest, db: Session = Depends(get_db)):
    changes = {k: v for k, v in req.model_dump().items() if v is not None and k != "clear_level"}
    if req.clear_level:
        changes["level"] = None
        changes["level_on"] = False
    client = _client()
    try:
        return await C.update_rules(db, client, trade_id, changes)
    finally:
        await client.close()


async def _act(fn, db: Session, trade_id: int, *args):
    client = _client()
    try:
        async with osf.single_flight(f"index-position:{trade_id}"):
            return await fn(db, client, trade_id, *args)
    finally:
        await client.close()


@router.post("/positions/{trade_id}/level")
async def recalc_level(trade_id: int, db: Session = Depends(get_db)):
    return await _act(C.recalc_level, db, trade_id)


@router.post("/positions/{trade_id}/cost")
async def stop_to_cost(trade_id: int, db: Session = Depends(get_db)):
    return await _act(C.stop_to_cost, db, trade_id)


class LockRequest(BaseModel):
    amount: float                              # +X lock profit at X, -X loss stop at X (rupees)


@router.post("/positions/{trade_id}/lock")
async def set_lock(trade_id: int, req: LockRequest, db: Session = Depends(get_db)):
    return await _act(C.set_lock, db, trade_id, req.amount)


@router.post("/positions/{trade_id}/half")
async def book_half(trade_id: int, db: Session = Depends(get_db)):
    return await _act(C.book_half, db, trade_id)


@router.post("/positions/{trade_id}/exit")
async def exit_position(trade_id: int, db: Session = Depends(get_db)):
    return await _act(C.exit_now, db, trade_id)


@router.post("/positions/{trade_id}/pause")
async def pause(trade_id: int, db: Session = Depends(get_db)):
    return await _act(C.set_managed, db, trade_id, False)


@router.post("/positions/{trade_id}/resume")
async def resume(trade_id: int, db: Session = Depends(get_db)):
    return await _act(C.set_managed, db, trade_id, True)


@router.post("/exit-all")
async def exit_all(db: Session = Depends(get_db)):
    client = _client()
    try:
        async with osf.single_flight("index-exit-all"):
            return await C.exit_all(db, client)
    finally:
        await client.close()


# ── desk (new trade ticket) ───────────────────────────────────────────────

@router.get("/desk/quote")
async def desk_quote(index: str = Query("NIFTY"), expiry: Optional[str] = Query(None),
                     width: int = Query(6, ge=2, le=15)):
    from backend.services.index_options import data

    s = get_settings()
    idx = IX.get_index(index)
    if idx is None:
        raise HTTPException(400, "Unknown index")
    now = datetime.now()
    client = _client()
    try:
        u = C._underlying(idx)
        expiries = await _expiries(client, u)
        exp = expiry or data.pick_expiry(expiries, "intraday", now.date())
        chain, candles = await asyncio.gather(
            data.option_chain(client, u, exp, now, s["risk_free_rate"]) if exp else asyncio.sleep(0),
            C.candles_15m(client, idx, now, fresh=False))
        if not chain:
            raise HTTPException(502, "Could not fetch the option chain")
        from backend.services.index_options import autolevel
        from backend.services.index_options.chain import oi_profile

        walls = oi_profile(chain)
        levels = {side: autolevel.compute(side, chain.spot, candles, s, walls) for side in ("CE", "PE")}
        atm = chain.atm_strike()
        ks = chain.strikes()
        i = ks.index(atm)
        rows = []
        for k in ks[max(0, i - width): i + width + 1]:
            row = {"strike": k}
            for side in ("CE", "PE"):
                q = chain.get(k, side)
                if q:
                    row[side] = {"ltp": q.ltp, "bid": q.bid, "ask": q.ask, "oi": q.oi,
                                 "delta": round(q.delta, 2) if q.delta is not None else None,
                                 "spread_pct": round(q.spread_pct, 2) if q.spread_pct is not None else None,
                                 "security_id": q.security_id}
            rows.append(row)
        sid = (chain.get(atm, "CE") or chain.get(atm, "PE"))
        lot = IX.lot_size_now(sid.security_id if sid else "", idx)
    finally:
        await client.close()
    return {"index": idx.name, "spot": chain.spot, "atm": atm, "expiry": exp,
            "expiries": [str(x)[:10] for x in expiries][:8], "lot_size": lot, "rows": rows,
            "levels": levels, "walls": {"call_wall": walls.get("call_wall"), "put_wall": walls.get("put_wall")},
            "defaults": {k: s.get(k) for k in ("loss_per_lot", "loss_cap", "trail_start", "trail_lock",
                                               "trail_step", "level_stop", "desk_product", "expiry_tight_lock",
                                               "expiry_trail_start", "expiry_trail_lock", "expiry_trail_step")},
            "locked": C.day_locked(), "enabled": bool(s.get("controller_enabled"))}


class BuyRequest(BaseModel):
    index: str = "NIFTY"
    side: str
    strike: float
    expiry: str
    lots: int = 1
    product: Optional[str] = None
    loss_per_lot: Optional[float] = None
    loss_cap: Optional[float] = None
    trail_start: Optional[float] = None
    trail_lock: Optional[float] = None
    trail_step: Optional[float] = None
    level: Optional[float] = None
    level_on: Optional[bool] = None


@router.post("/desk/buy")
async def desk_buy(req: BuyRequest, db: Session = Depends(get_db)):
    s = get_settings()
    rules = {k: getattr(req, k) for k in ("loss_per_lot", "loss_cap", "trail_start", "trail_lock", "trail_step",
                                           "level_on") if getattr(req, k) is not None}
    if req.level is not None:
        rules.update({"level": req.level, "level_auto": False})
    client = _client()
    try:
        async with osf.single_flight(f"index-desk:{req.index}:{req.strike}:{req.side}"):
            return await C.desk_buy(db, client, index=req.index, side=req.side, strike=req.strike,
                                    expiry=req.expiry, lots=req.lots, product=req.product or s["desk_product"],
                                    rules=rules)
    finally:
        await client.close()


# ── activity + journal ────────────────────────────────────────────────────

@router.get("/live")
async def live_stream(request: Request):
    """Server-Sent Events: stream prices, controller events and alerts as they happen (read-only)."""
    c = live.try_open()
    if c is None:
        raise HTTPException(429, "Too many live connections; the page keeps its normal refresh")
    return StreamingResponse(live.stream(c, request.is_disconnected), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/activity")
def activity(after: int = Query(0)):
    return {"alerts": alerts.feed_after(after), "orders": list(streams.ORDERS.events)[-30:]}


@router.get("/journal")
def journal(days: int = Query(30, ge=1, le=365), db: Session = Depends(get_db)):
    since = date.today() - timedelta(days=days)
    rows = (db.query(Trade).filter(Trade.notes == C.NOTE, Trade.status == "closed", Trade.exit_date >= since)
            .order_by(Trade.exit_at.desc()).limit(500).all())
    pnls = [float(t.pnl or 0) for t in rows]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    by_reason: dict[str, list[float]] = {}
    for t in rows:
        key = (t.exit_reason or "").split(" ₹")[0].split(" (")[0]
        by_reason.setdefault(key, []).append(float(t.pnl or 0))
    return {
        "trades": [C.trade_view(t) for t in rows],
        "summary": {"n": len(rows), "net": round(sum(pnls), 2), "wins": len(wins),
                    "win_rate": round(len(wins) / len(rows) * 100, 1) if rows else None,
                    "avg_win": round(sum(wins) / len(wins), 2) if wins else None,
                    "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
                    "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None},
        "by_exit": {k: {"n": len(v), "net": round(sum(v), 2)} for k, v in sorted(by_reason.items())},
    }


# ── backtest (research only; no tab) ──────────────────────────────────────

_bt_task: Optional[asyncio.Task] = None


@router.post("/backtest")
async def start_backtest(days: int = Query(30, ge=5, le=90), mode: str = Query("intraday"),
                         premiums: bool = Query(True), exit_style: Optional[str] = Query(None)):
    """Runs in the background (a 30-day premium backtest takes a few minutes)."""
    if exit_style not in (None, "", "levels", "scalp"):
        raise HTTPException(400, "exit_style must be levels or scalp")
    global _bt_task
    if _bt_task and not _bt_task.done():
        raise HTTPException(409, "A backtest is already running")

    async def _run():
        client = _client()
        try:
            await BT.run_backtest(client, days=days, mode=mode, use_premiums=premiums, exit_style=exit_style)
        except Exception as e:
            logger.exception("Backtest failed")
            BT._save({"ok": False, "error": str(e), "mode": mode, "days": days,
                      "run_at": datetime.now().isoformat(timespec="seconds")})
        finally:
            await client.close()

    _bt_task = asyncio.create_task(_run())
    return {"ok": True, "started": True}


@router.get("/backtest")
def get_backtest():
    running = bool(_bt_task and not _bt_task.done())
    return {"running": running, "result": BT.load_last()}
