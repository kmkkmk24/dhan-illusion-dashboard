"""
Index trade controller: picks up Nifty / Sensex option positions from Dhan, applies your exit rules,
exits, and keeps backup orders at Dhan in sync.

  * Pickup: every long option position on a managed index is taken over automatically, whether it was
    bought in the Dhan app or from the desk, with the default rules from Settings (desk buys can carry
    their own). Positions that already exist when you switch the controller on are picked up too.
  * Averaging: adds are allowed; the average, rupee stops and Dhan backups are recalculated and you get a
    warning with the new risk.
  * Rules (rules.py): rupee loss stop per lot / per position, step profit lock, index-level stop on a
    15-minute close, 15:15 square-off for intraday and on expiry day.
  * Exits: Dhan backups are cancelled first (so nothing can sell twice), the real quantity is re-read
    from Dhan, then a limit at the bid; after a few seconds the rest goes at market.
  * Backups at Dhan: a premium stop at the rupee stop / profit lock, and a conditional order on the index
    level, so the position stays protected when this app is down.
  * Daily lock: when the day's index-option P&L reaches -daily_max_loss, every managed position is exited
    and desk buys are blocked until the next session (Dhan's kill switch is not used).

Nothing happens while Settings -> controller_enabled is off.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from backend.models.tables import Trade
from backend.services.index_options import alerts, autolevel, broker, live, streams
from backend.services.index_options import instruments as IX
from backend.services.index_options.rules import Rules, State, backup_trigger, check_money, level_hit, loss_limit
from backend.services.index_options.settings import get_settings

logger = logging.getLogger(__name__)

NOTE = "index-controller"
SYNC_EVERY_S = 10.0
_locks: dict[int, asyncio.Lock] = {}
_pending: dict[str, dict] = {}            # security id -> desk overrides for the next pickup
_level_checked: dict[str, datetime] = {}  # index name -> last 15-minute candle start evaluated
_level_tried: dict[str, tuple] = {}       # index name -> (candle start, last fetch attempt)
_wake: Optional[asyncio.Event] = None
_task: Optional[asyncio.Task] = None
_last_sync: float = 0.0
_status: dict = {"loop": "stopped", "last_tick": None, "last_sync": None, "day_pnl": None, "error": None,
                 "price_source": None}


def _lock(tid: int) -> asyncio.Lock:
    if tid not in _locks:
        _locks[tid] = asyncio.Lock()
    return _locks[tid]


def _hm(s: str, fallback: time) -> time:
    try:
        h, m = str(s).split(":")
        return time(int(h), int(m))
    except (TypeError, ValueError):
        return fallback


# ── per-trade controller state (Trade.advice JSON) ────────────────────────

def ctl(t: Trade) -> dict:
    try:
        adv = json.loads(t.advice or "{}")
    except ValueError:
        adv = {}
    return adv.get("ctl") or {}


def _save(t: Trade, c: dict) -> None:
    try:
        adv = json.loads(t.advice or "{}")
    except ValueError:
        adv = {}
    adv["ctl"] = c
    t.advice = json.dumps(adv, default=str)


def _log(t: Trade, event: str, **kw) -> dict:
    try:
        adv = json.loads(t.advice or "{}")
    except ValueError:
        adv = {}
    ev = {"at": datetime.now().isoformat(timespec="seconds"), "event": event, **kw}
    adv.setdefault("events", []).append(ev)
    adv["events"] = adv["events"][-60:]
    t.advice = json.dumps(adv, default=str)
    out = {"trade_id": t.id, **ev}
    live.publish("event", out)                     # open pages refresh the card at once
    return out


def rules_of(t: Trade) -> Rules:
    return Rules.from_dict(ctl(t).get("rules"))


def state_of(t: Trade) -> State:
    return State.from_dict(ctl(t).get("state"))


def _put(t: Trade, **kw) -> dict:
    c = ctl(t)
    for k, v in kw.items():
        if isinstance(v, (Rules, State)):
            v = v.to_dict()
        c[k] = v
    _save(t, c)
    return c


def open_trades(db: Session) -> list[Trade]:
    return (db.query(Trade).filter(Trade.notes == NOTE, Trade.status == "open")
            .order_by(Trade.entry_at.asc()).all())


def index_of(t: Trade) -> IX.Index:
    return IX.get_index(ctl(t).get("index")) or IX.INDICES["NIFTY"]


# ── daily lock ────────────────────────────────────────────────────────────

def _lock_path():
    from backend.config import DATA_DIR

    p = DATA_DIR / "index_options"
    p.mkdir(parents=True, exist_ok=True)
    return p / "daily_lock.json"


def day_locked(today: Optional[date] = None) -> Optional[dict]:
    today = today or date.today()
    try:
        d = json.loads(_lock_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if d.get("date") == today.isoformat() else None


def _set_day_lock(pnl: float, now: datetime) -> None:
    _lock_path().write_text(json.dumps({"date": now.date().isoformat(), "pnl": round(pnl, 2),
                                        "at": now.isoformat(timespec="seconds")}), encoding="utf-8")


# ── view ──────────────────────────────────────────────────────────────────

def trade_view(t: Trade, ltp: Optional[float] = None, index_px: Optional[float] = None) -> dict:
    c = ctl(t)
    r, st = rules_of(t), state_of(t)
    qty, lot = int(t.open_qty or 0), int(t.lot_size or 1)
    avg = float(t.entry_price or 0)
    pnl_open = (ltp - avg) * qty if (ltp and qty) else None
    lots = qty / lot if lot else 0
    try:
        events = (json.loads(t.advice or "{}").get("events") or [])[-12:]
    except ValueError:
        events = []
    return {
        "id": t.id, "label": t.symbol, "index": c.get("index"), "side": t.option_type, "strike": t.strike_price,
        "expiry": t.expiry_date.isoformat() if t.expiry_date else None, "security_id": t.security_id,
        "segment": c.get("segment"), "product": c.get("product"), "horizon": t.horizon,
        "live_key": f"{c.get('segment')}:{t.security_id}",
        "index_key": f"{IX.INDEX_SEGMENT}:{index_of(t).index_sid}",
        "source": t.setup_type, "managed": bool(c.get("managed", True)), "status": t.status,
        "qty": qty, "lots": round(lots, 2), "lot_size": lot, "avg": round(avg, 2), "ltp": ltp,
        "pnl_open": round(pnl_open, 2) if pnl_open is not None else None,
        "realized": round(float(t.pnl or 0), 2), "index_price": index_px,
        "rules": r.to_dict(), "peak_profit": round(st.peak_profit, 2), "lock": st.lock,
        "expiry_today": bool(t.expiry_date and t.expiry_date == date.today()),
        "expiry_lock_active": bool(t.expiry_date and t.expiry_date == date.today() and r.expiry_tight),
        "loss_limit": loss_limit(r, lots), "atr": c.get("atr"),
        "backup": {"premium": c.get("backup_stop") or {}, "level": c.get("backup_level") or {}},
        "warnings": (c.get("warnings") or []) + _hold_warning(c),
        "exiting": bool(c.get("exiting")), "exit_retry_at": c.get("exit_retry_at"),
        "picked_at": t.entry_at.isoformat(timespec="seconds") if t.entry_at else None,
        "exit_at": t.exit_at.isoformat(timespec="seconds") if t.exit_at else None,
        "exit_reason": t.exit_reason, "exit_price": t.exit_price, "events": events,
    }


# ── Dhan reads ────────────────────────────────────────────────────────────

async def positions(client, settings: dict) -> Optional[list[IX.PositionRow]]:
    rows = await client.get_positions()
    if not isinstance(rows, list):
        return None
    allowed = IX.enabled(settings)
    out = []
    for r in rows:
        p = IX.parse_position(r, allowed)
        if p is not None:
            out.append(p)
    return out


def _underlying(idx: IX.Index):
    from backend.services.index_options.data import Underlying

    return Underlying(key=idx.name.lower(), name=idx.label, symbol=idx.name, security_id=idx.index_sid,
                      segment=IX.INDEX_SEGMENT, fno_segment=idx.fno_segment, lot_size=idx.lot_size)


_candle_cache: dict[str, tuple[float, object]] = {}
CANDLE_TTL_S = 60.0


async def candles_15m(client, idx: IX.Index, now: datetime, *, fresh: bool = True):
    """Closed 15-minute index candles. fresh=False may reuse a copy up to CANDLE_TTL_S old (desk, levels)."""
    from backend.services.index_options.data import intraday

    loop_t = asyncio.get_event_loop().time()
    hit = _candle_cache.get(idx.name)
    if not fresh and hit and loop_t - hit[0] <= CANDLE_TTL_S:
        return hit[1]
    try:
        df = await intraday(client, security_id=idx.index_sid, segment=IX.INDEX_SEGMENT, instrument="INDEX",
                            days=6, now=now, interval=15)
    except Exception as e:
        logger.debug("15m candles failed for %s: %s", idx.name, e)
        return hit[1] if hit else None
    if df is not None and not df.empty:
        _candle_cache[idx.name] = (loop_t, df)
    return df


async def index_prices(client, indices: list) -> dict[str, Optional[float]]:
    """All index prices in one shared request."""
    got = await broker.ltps(client, {IX.INDEX_SEGMENT: [i.index_sid for i in indices]})
    return {i.name: got.get((IX.INDEX_SEGMENT, i.index_sid)) for i in indices}


async def oi_walls(client, idx: IX.Index, now: datetime, settings: dict) -> Optional[dict]:
    from backend.services.index_options import data
    from backend.services.index_options.chain import oi_profile

    try:
        u = _underlying(idx)
        expiries = await client.get_expiry_list(u.security_id, u.segment) or []
        exp = data.pick_expiry(expiries, "intraday", now.date())
        chain = await data.option_chain(client, u, exp, now, settings["risk_free_rate"]) if exp else None
        return oi_profile(chain) if chain else None
    except Exception as e:
        logger.debug("OI walls failed for %s: %s", idx.name, e)
        return None


async def index_price(client, idx: IX.Index) -> Optional[float]:
    px = streams.MARKET.price(IX.INDEX_SEGMENT, idx.index_sid)
    if px:
        return px
    got = await broker.ltps(client, {IX.INDEX_SEGMENT: [idx.index_sid]})
    return got.get((IX.INDEX_SEGMENT, idx.index_sid))


async def auto_level(client, idx: IX.Index, side: str, now: datetime, settings: dict,
                     spot: Optional[float] = None) -> dict:
    spot = spot or await index_price(client, idx)
    if not spot:
        return {"level": None, "atr": None, "reason": "Index price unavailable"}
    candles = await candles_15m(client, idx, now, fresh=False)
    walls = await oi_walls(client, idx, now, settings)
    return {**autolevel.compute(side, spot, candles, settings, walls), "spot": spot}


# ── backups at Dhan ───────────────────────────────────────────────────────

async def sync_backups(db: Session, client, t: Trade, settings: dict) -> list[dict]:
    """Make the Dhan backup orders match the current rules, quantity and lock."""
    ev: list[dict] = []
    c = ctl(t)
    if not c.get("managed", True):
        return ev
    r, st = rules_of(t), state_of(t)
    qty, lot, avg = int(t.open_qty or 0), int(t.lot_size or 1), float(t.entry_price or 0)
    seg, product, idx = c.get("segment"), c.get("product"), index_of(t)
    warnings = [w for w in (c.get("warnings") or []) if not w.startswith("Dhan backup")]

    # premium stop
    cur = c.get("backup_stop") or {}
    want = backup_trigger(r, st, avg=avg, qty=qty, lot_size=lot) if (r.backup_premium and qty > 0) else None
    if want is None or cur.get("trigger") != want or cur.get("qty") != qty:
        if cur.get("id"):
            ok, why = await broker.cancel_stop(client, cur.get("kind"), cur.get("id"))
            if not ok:
                warnings.append(f"Dhan backup stop not updated: {why}")
                ev.append(_log(t, "backup_failed", detail=why))
                _put(t, warnings=warnings)
                return ev
            cur = {}
        if want is not None:
            res = await broker.place_stop(client, segment=seg, sid=t.security_id, qty=qty, trigger=want,
                                          product=product)
            if res.get("error"):
                warnings.append(f"Dhan backup stop failed: {res['error']}")
                ev.append(_log(t, "backup_failed", detail=res["error"]))
                cur = {}
            else:
                cur = {**res, "qty": qty}
                ev.append(_log(t, "backup_stop", trigger=want, qty=qty))
        t.sl_price = want
        t.sl_order_id = (cur.get("id") or "")[:30]

    # index-level conditional order (sits beyond the app's own 15-minute-close level)
    curl = c.get("backup_level") or {}
    wl = None
    if r.backup_level and r.level_on and r.level and qty > 0:
        extra = float(settings.get("backup_level_extra_atr", 0.5)) * float(c.get("atr") or 0)
        wl = round(float(r.level) + (extra if t.option_type == "PE" else -extra))
    if wl is None or curl.get("level") != wl or curl.get("qty") != qty:
        if curl.get("id"):
            ok, why = await broker.cancel_level_order(client, curl.get("id"))
            if not ok:
                warnings.append(f"Dhan backup level order not updated: {why}")
                ev.append(_log(t, "backup_failed", detail=why))
                _put(t, backup_stop=cur, warnings=warnings)
                return ev
            curl = {}
        if wl is not None:
            expires = date.today() if t.horizon == "intraday" else (t.expiry_date or date.today())
            res = await broker.place_level_order(client, index_sid=idx.index_sid, side=t.option_type, level=wl,
                                                 segment=seg, sid=t.security_id, qty=qty, product=product,
                                                 expires=expires, note=f"{t.symbol} level backup")
            if res.get("error"):
                warnings.append(f"Dhan backup level order failed: {res['error']}")
                ev.append(_log(t, "backup_failed", detail=res["error"]))
                curl = {}
            else:
                curl = {**res, "qty": qty}
                ev.append(_log(t, "backup_level", level=wl, qty=qty))
        t.target_order_id = (curl.get("id") or "")[:30]
    _put(t, backup_stop=cur, backup_level=curl, warnings=warnings)
    db.commit()
    return ev


async def cancel_backups(client, t: Trade) -> tuple[bool, str, bool]:
    """(ok, detail, a backup already executed)."""
    c = ctl(t)
    cur, curl = c.get("backup_stop") or {}, c.get("backup_level") or {}
    executed = False
    ok1, why1 = await broker.cancel_stop(client, cur.get("kind"), cur.get("id"))
    executed |= why1 == "executed"
    ok2, why2 = await broker.cancel_level_order(client, curl.get("id"))
    executed |= why2.startswith("already triggered")
    if ok1:
        cur = {}
    if ok2:
        curl = {}
    _put(t, backup_stop=cur, backup_level=curl)
    t.sl_order_id = cur.get("id") or ""
    t.target_order_id = curl.get("id") or ""
    return ok1 and ok2, "; ".join(x for x in (why1, why2) if x not in ("none", "cancelled")) or "cancelled", executed


# ── pickup and sync ───────────────────────────────────────────────────────

async def pickup(db: Session, client, p: IX.PositionRow, now: datetime, settings: dict) -> Trade:
    over = _pending.pop(p.security_id, None) or {}
    lot = await IX.lot_size(p.security_id, p.index)
    r = Rules.from_settings(settings)
    for k, v in (over.get("rules") or {}).items():
        if hasattr(r, k) and v is not None:
            setattr(r, k, v)
    spot = await index_price(client, p.index)
    lv = {"level": None, "atr": None, "reason": "level stop off"}
    if r.level_on:
        if r.level is not None and not r.level_auto:
            lv = {"level": r.level, "atr": None, "reason": "set on the desk"}
            auto = await auto_level(client, p.index, p.side, now, settings, spot)
            lv["atr"] = auto.get("atr")
        else:
            lv = await auto_level(client, p.index, p.side, now, settings, spot)
            r.level, r.level_auto = lv.get("level"), True
        r.level_reason = lv.get("reason", "")
    horizon = "intraday" if p.product == "INTRADAY" else "positional"
    t = Trade(
        security_id=p.security_id, symbol=p.label, trade_type="option", strike_price=p.strike,
        expiry_date=p.expiry, option_type=p.side, premium=p.avg, lot_size=lot, entry_price=p.avg,
        quantity=p.net_qty, open_qty=p.net_qty, entry_date=now.date(), entry_at=now, status="open",
        stage="active", entry_mode="live", setup_type="DESK" if over else "DHAN", horizon=horizon,
        spot_entry=spot, spot_sl=r.level, pnl=0.0, notes=NOTE, sl_order_id="", target_order_id="",
    )
    db.add(t)
    db.flush()
    _put(t, index=p.index.name, segment=p.segment, product=p.product, managed=True, rules=r,
         state=State(), atr=lv.get("atr"), realized_base=p.realized, warnings=[], exiting=False)
    ev = [_log(t, "picked_up", qty=p.net_qty, avg=p.avg, source=t.setup_type, level=r.level,
               level_reason=r.level_reason)]
    db.commit()
    ev += await sync_backups(db, client, t, settings)
    await alerts.controller_alert(t, "picked_up", ev[0], view=trade_view(t))
    return t


async def sync(db: Session, client, now: datetime, settings: dict, *, allow_pickup: bool = True) -> dict:
    """Reconcile managed trades with Dhan positions: pickups, adds, partial exits, outside closes."""
    global _last_sync
    rows = await positions(client, settings)
    if rows is None:
        return {"ok": False, "error": "Dhan positions unavailable"}
    _last_sync = asyncio.get_event_loop().time()
    _status["last_sync"] = now.isoformat(timespec="seconds")
    trades = open_trades(db)
    by_key = {(t.security_id, ctl(t).get("product")): t for t in trades}
    seen = set()
    events: list[dict] = []
    shorts = []
    for p in rows:
        key = (p.security_id, p.product)
        t = by_key.get(key)
        if p.net_qty < 0:
            shorts.append(p.label)
            continue
        if p.net_qty == 0:
            continue
        seen.add(key)
        if t is None:
            if allow_pickup:
                t = await pickup(db, client, p, now, settings)
                events.append({"trade_id": t.id, "event": "picked_up"})
            continue
        c = ctl(t)
        if c.get("exiting"):
            continue
        old_qty = int(t.open_qty or 0)
        if p.net_qty > old_qty:
            old_avg = float(t.entry_price or 0)
            t.entry_price, t.open_qty = p.avg, p.net_qty
            t.quantity = max(int(t.quantity or 0), p.net_qty)
            lots = p.net_qty / (t.lot_size or 1)
            lim = loss_limit(rules_of(t), lots)
            ev = _log(t, "added", qty=p.net_qty, avg=round(p.avg, 2), old_avg=round(old_avg, 2),
                      loss_limit=lim)
            events.append(ev)
            db.commit()
            events += await sync_backups(db, client, t, settings)
            await alerts.controller_alert(t, "added", ev, view=trade_view(t))
        elif p.net_qty < old_qty:
            t.open_qty = p.net_qty
            t.pnl = round(p.realized - float(c.get("realized_base") or 0), 2)
            ev = _log(t, "reduced", qty=p.net_qty, detail="sold outside the controller")
            events.append(ev)
            db.commit()
            events += await sync_backups(db, client, t, settings)
            await alerts.controller_alert(t, "reduced", ev, view=trade_view(t))
        elif abs(p.avg - float(t.entry_price or 0)) >= 0.05:
            t.entry_price = p.avg                     # Dhan's average is the truth (e.g. after a carry)
            db.commit()
    realized_by = {(p.security_id, p.product): p.realized for p in rows}
    for key, t in by_key.items():
        if key in seen or ctl(t).get("exiting"):
            continue
        events += await _closed_outside(db, client, t, now, realized_by.get(key))
    _status["shorts_ignored"] = shorts
    _status["day_realized"] = round(sum(p.realized for p in rows), 2)
    _status["rows"] = [(p.security_id, p.segment, p.net_qty, p.avg) for p in rows]
    db.commit()
    return {"ok": True, "events": events, "positions": len(rows)}


async def _closed_outside(db: Session, client, t: Trade, now: datetime, realized: Optional[float]) -> list[dict]:
    """The position is gone at Dhan: a backup fired or you closed it in the app. Clean up the backups."""
    c = ctl(t)
    cur = c.get("backup_stop") or {}
    reason = "closed in Dhan"
    if cur.get("id") and await broker.stop_executed(client, cur.get("kind"), cur.get("id")):
        reason = "Dhan backup stop"
    ok, why, executed = await cancel_backups(client, t)
    if executed and reason == "closed in Dhan":
        reason = "Dhan backup level order"
    if realized is not None:
        t.pnl = round(realized - float(c.get("realized_base") or 0), 2)
    _close(t, reason, now)
    ev = [_log(t, "closed", reason=reason, pnl=t.pnl)]
    if not ok:
        ev.append(_log(t, "backup_failed", detail=f"cancel after close: {why}"))
        await alerts.controller_alert(t, "backup_failed", ev[-1], view=trade_view(t))
    db.commit()
    await alerts.controller_alert(t, "closed", ev[0], view=trade_view(t))
    return ev


def _close(t: Trade, reason: str, now: datetime) -> None:
    t.status, t.stage, t.open_qty = "closed", "closed", 0
    t.exit_at, t.exit_date, t.exit_reason = now, now.date(), reason[:60]
    invested = float(t.entry_price or 0) * int(t.quantity or 0)
    t.pnl_percentage = round(float(t.pnl or 0) / invested * 100, 2) if invested else None
    t.days_held = (now.date() - (t.entry_date or now.date())).days
    _put(t, exiting=False)


# ── exits ─────────────────────────────────────────────────────────────────

RETRY_S = 10.0           # wait after a failed exit before trying again
BLOCKED_RETRY_S = 60.0   # wait when Dhan is refusing every order (e.g. static IP not set)
ALERT_AGAIN_S = 300.0    # repeat the "exit not done" Telegram at most this often
_BLOCKED_MARKERS = ("DH-905", "INVALID IP", "STATIC IP", "DH-901", "DH-902", "INVALID TOKEN")


def orders_blocked(detail: str) -> bool:
    """Dhan is refusing orders for an account reason: retrying every second cannot help."""
    d = str(detail or "").upper()
    return any(m in d for m in _BLOCKED_MARKERS)


def _ts(v) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(v) if v else None
    except (TypeError, ValueError):
        return None


def _on_hold(c: dict, now: datetime) -> bool:
    until = _ts(c.get("exit_retry_at"))
    return bool(until and now < until)


def _hold_warning(c: dict) -> list[str]:
    until = _ts(c.get("exit_retry_at"))
    if not until or datetime.now() >= until:
        return []
    why = c.get("exit_fail_reason") or "exit"
    if c.get("exit_blocked"):
        return [f"Exit not done ({why}): Dhan is refusing orders. Exit in Dhan; the app tries again at "
                f"{until:%H:%M:%S}."]
    return [f"Exit not done ({why}); the app tries again at {until:%H:%M:%S}."]


def _clear_hold(t: Trade) -> None:
    _put(t, exit_retry_at=None, exit_fail_reason=None, exit_blocked=False, exit_alerted_at=None)


async def _exit_failed(t: Trade, reason: str, why: str, now: datetime) -> dict:
    """Log a failed exit, hold further tries for a while and send one alert (not one per second)."""
    e = _log(t, "exit_failed", reason=reason, detail=why)
    c = ctl(t)
    blocked = orders_blocked(why)
    wait = BLOCKED_RETRY_S if blocked else RETRY_S
    last = _ts(c.get("exit_alerted_at"))
    alert = (c.get("exit_fail_reason") != reason or last is None
             or (now - last).total_seconds() >= ALERT_AGAIN_S)
    _put(t, exit_retry_at=(now + timedelta(seconds=wait)).isoformat(timespec="seconds"),
         exit_fail_reason=reason, exit_blocked=blocked,
         exit_alerted_at=now.isoformat(timespec="seconds") if alert else c.get("exit_alerted_at"))
    if alert:
        msg = f"{reason}: {why}"
        if blocked:
            msg = (f"{reason}. Dhan is refusing orders ({why[:120]}). Exit by hand in Dhan. "
                   f"The Dhan backup orders stay in place; the app tries again every {wait:.0f} s.")
        await alerts.controller_alert(t, "exit_failed", {**e, "detail": msg}, view=trade_view(t))
    return e

async def exit_trade(db: Session, client, t: Trade, reason: str, now: datetime, *, qty: Optional[int] = None,
                     settings: Optional[dict] = None, ltp: Optional[float] = None,
                     force: bool = False) -> list[dict]:
    """
    Sell `qty` (default all). Backups are cancelled first; the real quantity is re-read from Dhan.
    After a failed exit the automatic rules wait (10 s, or 60 s while Dhan refuses every order) so the
    Dhan backup orders stay in place; `force` (your own exit buttons) always tries at once.
    """
    s = settings or get_settings()
    async with _lock(t.id):
        db.refresh(t)
        if t.status != "open":
            return []
        if not force and _on_hold(ctl(t), now):
            return []
        c = _put(t, exiting=True)
        db.commit()
        ev: list[dict] = []
        try:
            ok, why, executed = await cancel_backups(client, t)
            db.commit()
            if not ok:
                ev.append(await _exit_failed(t, reason, why, now))
                return ev
            rows = await positions(client, s)
            if rows is None:
                ev.append(await _exit_failed(t, reason, "Dhan positions unavailable", now))
                ev += await sync_backups(db, client, t, s)
                return ev
            p = next((x for x in rows if x.security_id == t.security_id and x.product == c.get("product")), None)
            held = p.net_qty if p else 0
            if held <= 0:
                _put(t, exiting=False)
                return await _closed_outside(db, client, t, now, p.realized if p else None)
            q = min(int(qty or held), held)
            seg = c.get("segment")
            bid, _ = await broker.best_bid_ask(client, seg, t.security_id)
            fallback = ltp or streams.MARKET.price(seg, t.security_id) or float(t.entry_price or 0)
            res = await broker.execute(client, side="SELL", segment=seg, sid=t.security_id, qty=q,
                                       product=c.get("product"), limit_price=bid or fallback,
                                       wait_s=float(s.get("exit_limit_wait_s", 3.0)), fallback_price=fallback)
            sold = int(res["filled"])
            if sold:
                avg_out = float(res["avg"] or fallback)
                t.pnl = round(float(t.pnl or 0) + (avg_out - float(t.entry_price or 0)) * sold, 2)
                prev = float(t.exit_price or 0) * (int(t.quantity or 0) - int(t.open_qty or 0))
                t.open_qty = held - sold
                done = int(t.quantity or 0) - int(t.open_qty or 0)
                t.exit_price = round((prev + avg_out * sold) / done, 2) if done else avg_out
                ev.append(_log(t, "sold", qty=sold, price=round(avg_out, 2), reason=reason))
                _clear_hold(t)
            else:
                t.open_qty = held
            if res.get("error"):
                ev.append(await _exit_failed(t, reason, res["error"], now))
            if int(t.open_qty or 0) <= 0:
                _close(t, reason, now)
                ev.append(_log(t, "closed", reason=reason, pnl=t.pnl))
                db.commit()
                await alerts.controller_alert(t, "closed", ev[-1], view=trade_view(t))
            else:
                _put(t, exiting=False)
                db.commit()
                ev += await sync_backups(db, client, t, s)
                if sold:
                    await alerts.controller_alert(t, "partial", ev[0], view=trade_view(t))
            return ev
        finally:
            if t.status == "open":
                _put(t, exiting=False)
            db.commit()


# ── the tick ──────────────────────────────────────────────────────────────

_rest_cache: dict = {"at": 0.0, "prices": {}}
REST_EVERY_S = 2.0          # Dhan allows one market-quote request per second


async def _prices(client, trades: list[Trade]) -> tuple[dict, str]:
    out, missing = {}, {}
    for t in trades:
        seg = ctl(t).get("segment")
        px = streams.MARKET.price(seg, t.security_id)
        if px:
            out[(seg, t.security_id)] = px
        else:
            missing.setdefault(seg, []).append(t.security_id)
    if missing:
        now = asyncio.get_event_loop().time()
        if now - _rest_cache["at"] >= REST_EVERY_S:
            _rest_cache["prices"] = await broker.ltps(client, missing)
            _rest_cache["at"] = now
        for seg, ids in missing.items():
            for sid in ids:
                if (seg, sid) in _rest_cache["prices"]:
                    out[(seg, sid)] = _rest_cache["prices"][(seg, sid)]
    n_missing = sum(len(v) for v in missing.values())
    return out, "stream" if not n_missing else ("rest" if n_missing == len(trades) else "mixed")


def _boundary(now: datetime) -> Optional[datetime]:
    """Start of the 15-minute candle that has just closed (checked from 8s after the close)."""
    start = datetime.combine(now.date(), time(9, 15))
    mins = int((now - start).total_seconds() // 60)
    if mins < 15:
        return None
    end = start + timedelta(minutes=(mins // 15) * 15)
    if (now - end).total_seconds() < 8:
        return None
    return end - timedelta(minutes=15)


async def check_levels(db: Session, client, trades: list[Trade], now: datetime, settings: dict) -> list[dict]:
    ev: list[dict] = []
    b = _boundary(now)
    if b is None:
        return ev
    want: dict[str, list[Trade]] = {}
    for t in trades:
        r = rules_of(t)
        if r.level_on and r.level is not None and ctl(t).get("managed", True):
            want.setdefault(index_of(t).name, []).append(t)
    for name, ts in want.items():
        if _level_checked.get(name) == b:
            continue
        last_try = _level_tried.get(name)
        if last_try and last_try[0] == b and (now - last_try[1]).total_seconds() < 5:
            continue
        _level_tried[name] = (b, now)
        df = await candles_15m(client, IX.INDICES[name], now)
        if df is None or df.empty:
            continue
        import pandas as pd

        last = df.iloc[-1]
        if pd.to_datetime(last["timestamp"]) < b:
            continue                                   # Dhan has not published the candle yet: retry
        _level_checked[name] = b
        close = float(last["close"])
        for t in ts:
            r = rules_of(t)
            if level_hit(t.option_type, r.level, close):
                why = f"{name} 15-min close {close:,.0f} beyond {r.level:,.0f}"
                ev += await exit_trade(db, client, t, why, now, settings=settings)
                if t.status == "open":
                    _put(t, pending_exit=why)          # the candle is checked once: keep retrying the exit
                    db.commit()
    return ev


async def tick(db: Session, client, now: datetime, settings: dict, *, market_open: bool = True) -> dict:
    """One pass: sync if due, then apply every rule to every managed position."""
    events: list[dict] = []
    loop_t = asyncio.get_event_loop().time()
    woken = bool(_wake and _wake.is_set())
    if woken:
        _wake.clear()
    if woken or loop_t - _last_sync >= SYNC_EVERY_S:
        res = await sync(db, client, now, settings)
        events += res.get("events", [])
    trades = [t for t in open_trades(db) if ctl(t).get("managed", True) and not ctl(t).get("exiting")]
    watch = ({(ctl(t).get("segment"), t.security_id) for t in trades}
             | {(IX.INDEX_SEGMENT, i.index_sid) for i in IX.enabled(settings)})
    streams.MARKET.want("index", watch)
    live.set_interest(watch)
    if not trades:
        _status["day_pnl"] = _status.get("day_realized")
        return {"ok": True, "events": events, "managed": 0}
    prices, source = await _prices(client, trades)
    _status["price_source"] = source

    # daily lock: realized today (Dhan) + open P&L now
    unreal = sum((prices.get((ctl(t).get("segment"), t.security_id), float(t.entry_price or 0))
                  - float(t.entry_price or 0)) * int(t.open_qty or 0) for t in trades)
    day_pnl = float(_status.get("day_realized") or 0) + unreal
    _status["day_pnl"] = round(day_pnl, 2)
    limit = float(settings.get("daily_max_loss") or 0)
    if market_open and limit > 0 and day_pnl <= -limit:
        if not day_locked(now.date()):
            _set_day_lock(day_pnl, now)
            await alerts.push_alert("lock", "Daily loss limit reached",
                                    f"Day P&L ₹{day_pnl:,.0f}: exiting every index position; desk buys are "
                                    "blocked until the next session.", "high")
        for t in trades:
            events += await exit_trade(db, client, t, f"daily loss limit ₹{limit:,.0f}", now, settings=settings,
                                       ltp=prices.get((ctl(t).get("segment"), t.security_id)))
        return {"ok": True, "events": events, "locked": True}
    if not market_open:
        return {"ok": True, "events": events, "managed": len(trades)}

    sq = _hm(settings.get("squareoff_time"), time(15, 15))
    for t in trades:
        ltp = prices.get((ctl(t).get("segment"), t.security_id))
        if now.time() >= sq and (t.horizon == "intraday" or
                                 (settings.get("expiry_day_exit", True) and t.expiry_date == now.date())):
            why = f"square-off {sq:%H:%M}" if t.horizon == "intraday" else f"expiry day {sq:%H:%M}"
            events += await exit_trade(db, client, t, why, now, settings=settings, ltp=ltp)
            continue
        pend = ctl(t).get("pending_exit")
        if pend and rules_of(t).level_on:
            events += await exit_trade(db, client, t, pend, now, settings=settings, ltp=ltp)
            continue
        if not ltp:
            continue
        r, st = rules_of(t).for_day(t.expiry_date == now.date()), state_of(t)
        d = check_money(r, st, avg=float(t.entry_price or 0), qty=int(t.open_qty or 0),
                        lot_size=int(t.lot_size or 1), ltp=ltp)
        t.peak_price = max(float(t.peak_price or 0), ltp)
        _put(t, state=st)
        db.commit()
        if d.exit:
            events += await exit_trade(db, client, t, d.reason, now, settings=settings, ltp=ltp)
            continue
        if d.lock_changed:
            ev = _log(t, "lock_raised", lock=st.lock, peak=round(st.peak_profit, 2))
            events.append(ev)
            db.commit()
            events += await sync_backups(db, client, t, settings)
            await alerts.controller_alert(t, "lock_raised", ev, view=trade_view(t, ltp))
    events += await check_levels(db, client, [t for t in trades if t.status == "open"], now, settings)
    return {"ok": True, "events": events, "managed": len(trades), "price_source": source}


# ── loop ──────────────────────────────────────────────────────────────────

def wake(_ev: Optional[dict] = None) -> None:
    """Order fill (order-update stream): sync positions and check rules now."""
    if _wake is not None:
        _wake.set()


_watch: set = set()                       # (segment, security id) of managed options
_price_evt: Optional[asyncio.Event] = None
MIN_TICK_GAP_S = 0.2                      # at most 5 rule checks a second


def on_prices(keys: set) -> None:
    """Market stream: a new price for a managed option checks the rules at once."""
    if _price_evt is not None and _watch and not _watch.isdisjoint(keys):
        _price_evt.set()


async def run_forever() -> None:
    global _wake, _price_evt
    from backend.models.database import get_session_factory
    from backend.services.dhan_client import DhanClient
    from backend.services.market_calendar import is_market_open

    _wake = asyncio.Event()
    _price_evt = asyncio.Event()
    streams.ORDERS.add_listener(wake)
    streams.MARKET.on_prices("index", on_prices)
    loop = asyncio.get_event_loop()
    last_run = 0.0
    while True:
        try:
            s = get_settings()
            if not s.get("controller_enabled"):
                _status["loop"] = "off"
                streams.MARKET.want("index", set())          # the shared feeds stop once no section uses them
                live.set_interest(set())
                await asyncio.sleep(5)
                continue
            market = is_market_open()
            _status["loop"] = "running" if market else "market closed"
            if market:
                streams.use("index")
            gap = loop.time() - last_run
            if gap < MIN_TICK_GAP_S:
                await asyncio.sleep(MIN_TICK_GAP_S - gap)
            _price_evt.clear()
            last_run = loop.time()
            db = get_session_factory()()
            client = DhanClient()
            try:
                now = datetime.now()
                await tick(db, client, now, s, market_open=market)
                _watch.clear()
                _watch.update((ctl(t).get("segment"), t.security_id) for t in open_trades(db)
                              if ctl(t).get("managed", True))
                _status["last_tick"] = now.isoformat(timespec="seconds")
                _status["error"] = None
            finally:
                await client.close()
                db.close()
            # next pass: on a price tick for a held option, an order fill, or after 1 s at the latest
            waiters = [asyncio.ensure_future(_wake.wait()), asyncio.ensure_future(_price_evt.wait())]
            try:
                await asyncio.wait(waiters, timeout=1.0 if market else 30.0, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for w in waiters:
                    w.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _status["error"] = str(e)[:300]
            logger.exception("Index controller loop error")
            await asyncio.sleep(5)


async def ensure_running() -> None:
    """Scheduler hook: (re)start the controller loop if it is not running."""
    global _task
    if _task is None or _task.done():
        _task = asyncio.ensure_future(run_forever())
        asyncio.ensure_future(IX.warm_up())          # today's lot sizes, ready before the first desk load


def status() -> dict:
    s = get_settings()
    return {**_status, "enabled": bool(s.get("controller_enabled")), "locked": day_locked(),
            "streams": streams.status(), "daily_max_loss": s.get("daily_max_loss")}


# ── manual actions ────────────────────────────────────────────────────────

def get_open(db: Session, trade_id: int) -> Trade:
    t = db.get(Trade, trade_id)
    if not t or t.notes != NOTE:
        raise HTTPException(404, "Position not found")
    if t.status != "open":
        raise HTTPException(400, "Position is already closed")
    return t


def _require_enabled(settings: dict) -> None:
    if not settings.get("controller_enabled"):
        raise HTTPException(400, "The trade controller is off. Turn it on in Index Trading settings first.")


async def update_rules(db: Session, client, trade_id: int, changes: dict) -> dict:
    s = get_settings()
    t = get_open(db, trade_id)
    async with _lock(t.id):
        r = rules_of(t)
        changed = {}
        for k, v in (changes or {}).items():
            if k not in ("loss_per_lot", "loss_cap", "trail_start", "trail_lock", "trail_step", "level",
                         "level_on", "backup_premium", "backup_level", "expiry_tight", "expiry_trail_start",
                         "expiry_trail_lock", "expiry_trail_step"):
                continue
            if k in ("level_on", "backup_premium", "backup_level", "expiry_tight"):
                v = bool(v)
            elif v is None or v == "":
                v = None if k == "level" else 0.0
            else:
                v = float(v)
                if v < 0:
                    raise HTTPException(400, f"{k} cannot be negative")
            setattr(r, k, v)
            changed[k] = v
        if "level" in changed or "level_on" in changed:
            _put(t, pending_exit=None)                 # a new level replaces a pending level exit
        if "level" in changed:
            r.level_auto, r.level_reason = False, "set by you"
            t.spot_sl = r.level
        st = state_of(t)
        if any(k.startswith("trail") for k in changed):
            # re-derive the lock from the peak with the new steps, never below what was locked
            from backend.services.index_options.rules import lock_for_peak

            new = lock_for_peak(r, st.peak_profit)
            if new is not None and (st.lock is None or new > st.lock):
                st.lock = new
        _put(t, rules=r, state=st)
        ev = [_log(t, "rules_changed", **{k: v for k, v in changed.items()})]
        db.commit()
        ev += await sync_backups(db, client, t, s)
        return {"ok": True, "position": trade_view(t), "events": ev}


async def recalc_level(db: Session, client, trade_id: int) -> dict:
    s = get_settings()
    t = get_open(db, trade_id)
    lv = await auto_level(client, index_of(t), t.option_type, datetime.now(), s)
    if lv.get("level") is None:
        raise HTTPException(502, lv.get("reason") or "Could not compute a level")
    async with _lock(t.id):
        r = rules_of(t)
        r.level, r.level_auto, r.level_reason, r.level_on = lv["level"], True, lv["reason"], True
        t.spot_sl = r.level
        _put(t, rules=r, atr=lv.get("atr"), pending_exit=None)
        ev = [_log(t, "level_set", level=r.level, reason=r.level_reason)]
        db.commit()
        ev += await sync_backups(db, client, t, s)
    return {"ok": True, "position": trade_view(t), "events": ev}


async def stop_to_cost(db: Session, client, trade_id: int) -> dict:
    s = get_settings()
    t = get_open(db, trade_id)
    seg = ctl(t).get("segment")
    ltp = streams.MARKET.price(seg, t.security_id) or (await broker.ltps(client, {seg: [t.security_id]},
                                                                         max_age=0)).get((seg, t.security_id))
    if not ltp or ltp <= float(t.entry_price or 0):
        raise HTTPException(400, "The position is not in profit, so a stop at cost would exit it now")
    async with _lock(t.id):
        st = state_of(t)
        st.lock = max(st.lock or 0.0, 0.0)
        _put(t, state=st)
        ev = [_log(t, "lock_raised", lock=st.lock, why="stop to cost")]
        db.commit()
        ev += await sync_backups(db, client, t, s)
    return {"ok": True, "position": trade_view(t, ltp), "events": ev}


async def set_lock(db: Session, client, trade_id: int, amount: float) -> dict:
    """
    Lock tile / custom amount for one position, in rupees of open P&L:
      +X  exit if the open profit falls back to X (may be lower than the current lock; the step lock then
          keeps rising from X as new peak profit is made)
      -X  exit if the open loss reaches X (replaces the per-lot and cap loss stops for this position)
    The Dhan backup stop moves to the matching premium price at once.
    """
    s = get_settings()
    t = get_open(db, trade_id)
    amount = float(amount)
    if amount == 0:
        raise HTTPException(400, "Choose a profit (+) or loss (−) amount; for break-even use Stop to cost")
    seg = ctl(t).get("segment")
    ltp = streams.MARKET.price(seg, t.security_id) or (await broker.ltps(client, {seg: [t.security_id]},
                                                                         max_age=0)).get((seg, t.security_id))
    if not ltp:
        raise HTTPException(502, "Could not get the option's live price")
    pnl = (ltp - float(t.entry_price or 0)) * int(t.open_qty or 0)
    async with _lock(t.id):
        r, st = rules_of(t), state_of(t)
        if amount > 0:
            if pnl <= amount:
                raise HTTPException(400, f"Open profit is ₹{pnl:,.0f}: a ₹{amount:,.0f} lock would exit now. "
                                         "Pick a lower amount.")
            old = st.lock
            st.lock = amount
            st.manual_lock, st.manual_peak = amount, max(st.peak_profit, pnl)
            st.peak_profit = max(st.peak_profit, pnl)
            _put(t, state=st)
            ev = [_log(t, "lock_set", lock=amount, frm=old)]
        else:
            loss = -amount
            if pnl <= -loss:
                raise HTTPException(400, f"Open loss is ₹{-pnl:,.0f}: a ₹{loss:,.0f} loss stop would exit now. "
                                         "Pick a bigger amount, or exit.")
            frm = loss_limit(r, int(t.open_qty or 0) / int(t.lot_size or 1))
            r.loss_per_lot, r.loss_cap = 0.0, loss
            _put(t, rules=r)
            ev = [_log(t, "loss_set", loss=loss, frm=frm)]
        db.commit()
        ev += await sync_backups(db, client, t, s)
    return {"ok": True, "position": trade_view(t, ltp), "events": ev}


async def book_half(db: Session, client, trade_id: int) -> dict:
    s = get_settings()
    _require_enabled(s)
    t = get_open(db, trade_id)
    lots = int(t.open_qty or 0) // int(t.lot_size or 1)
    if lots < 2:
        raise HTTPException(400, "Booking half needs at least 2 lots open")
    qty = (lots // 2) * int(t.lot_size or 1)
    ev = await exit_trade(db, client, t, "booked half", datetime.now(), qty=qty, settings=s, force=True)
    return {"ok": True, "position": trade_view(t), "events": ev}


async def exit_now(db: Session, client, trade_id: int) -> dict:
    s = get_settings()
    _require_enabled(s)
    t = get_open(db, trade_id)
    ev = await exit_trade(db, client, t, "manual exit", datetime.now(), settings=s, force=True)
    if t.status == "open" and not any(e.get("event") == "sold" for e in ev):
        detail = next((e.get("detail") for e in ev if e.get("event") == "exit_failed"), "not sold")
        raise HTTPException(409, f"Not exited: {detail}")
    return {"ok": True, "position": trade_view(t), "events": ev}


async def exit_all(db: Session, client) -> dict:
    s = get_settings()
    _require_enabled(s)
    now = datetime.now()
    out = []
    for t in open_trades(db):
        if ctl(t).get("managed", True):
            out += await exit_trade(db, client, t, "exit all", now, settings=s, force=True)
    return {"ok": True, "events": out}


async def set_managed(db: Session, client, trade_id: int, managed: bool) -> dict:
    """Pause (stop applying rules and remove the Dhan backups) or resume management of a position."""
    s = get_settings()
    t = get_open(db, trade_id)
    async with _lock(t.id):
        if not managed:
            ok, why, _ = await cancel_backups(client, t)
            if not ok:
                raise HTTPException(409, f"Could not remove the Dhan backups: {why}")
        _put(t, managed=managed)
        ev = [_log(t, "resumed" if managed else "paused")]
        db.commit()
        if managed:
            ev += await sync_backups(db, client, t, s)
    return {"ok": True, "position": trade_view(t), "events": ev}


# ── desk buy ──────────────────────────────────────────────────────────────

async def desk_buy(db: Session, client, *, index: str, side: str, strike: float, expiry: str, lots: int,
                   product: str, rules: Optional[dict] = None) -> dict:
    from backend.services.index_options import data
    from backend.services.market_calendar import is_market_open

    s = get_settings()
    _require_enabled(s)
    if day_locked():
        raise HTTPException(400, "Daily loss limit reached: desk buys are blocked until the next session")
    if not is_market_open():
        raise HTTPException(400, "Market is closed")
    idx = IX.get_index(index)
    if idx is None or idx not in IX.enabled(s):
        raise HTTPException(400, f"{index} is not a managed index")
    side = side.upper()
    if side not in ("CE", "PE") or lots < 1:
        raise HTTPException(400, "Choose CE or PE and at least 1 lot")
    if product not in ("INTRADAY", "MARGIN"):
        raise HTTPException(400, "product must be INTRADAY or MARGIN")
    now = datetime.now()
    chain = await data.option_chain(client, _underlying(idx), expiry, now, s["risk_free_rate"])
    q = chain.get(float(strike), side) if chain else None
    if not q or not q.security_id:
        raise HTTPException(404, f"{idx.name} {strike:.0f} {side} ({expiry}) not found in the option chain")
    lot = await IX.lot_size(q.security_id, idx)
    qty = int(lots) * lot
    _pending[str(q.security_id)] = {"rules": rules or {}, "at": now.isoformat()}
    res = await broker.execute(client, side="BUY", segment=idx.fno_segment, sid=q.security_id, qty=qty,
                               product=product, limit_price=q.ask if q.ask > 0 else q.ltp,
                               wait_s=float(s.get("exit_limit_wait_s", 3.0)), fallback_price=q.ltp)
    if not res["filled"]:
        _pending.pop(str(q.security_id), None)
        raise HTTPException(400, f"Buy not filled: {res.get('error') or 'no fill'}")
    wake()
    await alerts.push_alert("desk", f"Bought {idx.name} {strike:.0f} {side}",
                            f"{res['filled']} qty at ₹{res['avg'] or q.ltp:,.2f}; the controller picks it up now.")
    out = {"ok": True, "filled": res["filled"], "avg": res["avg"], "security_id": q.security_id,
           "warning": res.get("error")}
    try:
        await sync(db, client, now, s)
    except Exception as e:
        logger.warning("sync after desk buy failed: %s", e)
    return out


# ── Telegram buttons ──────────────────────────────────────────────────────

async def handle_telegram_action(action: str, trade_id: int) -> str:
    """'exit' | 'cost' | 'half' from a Telegram button. Returns a short reply."""
    from backend.models.database import get_session_factory
    from backend.services.dhan_client import DhanClient

    db = get_session_factory()()
    client = DhanClient()
    try:
        if action == "exit":
            await exit_now(db, client, trade_id)
            return "Exit sent"
        if action == "cost":
            await stop_to_cost(db, client, trade_id)
            return "Stop moved to cost"
        if action == "half":
            await book_half(db, client, trade_id)
            return "Half booked"
        return "Unknown action"
    except HTTPException as e:
        return str(e.detail)
    finally:
        await client.close()
        db.close()
