"""
Swing on Dhan's live streams (shared with Index Trading, see backend/services/dhan_streams.py).

Runs every few seconds in market hours, next to the 2-minute monitor (which stays as the fallback):
  * order updates: a fill on a swing stock (entry GTT, OCO stop / target leg, manual order) runs the full
    monitor at once, so a new position gets its protective OCO within seconds instead of up to 2 minutes,
    and closes / rejected protection are handled straight away.
  * live prices: paper trades fill and exit on ticks; breakout alerts for top picks fire within seconds;
    the "price is below the stop's limit" warning on live trades shows at once.
Nothing is subscribed (and the shared feeds can go idle) while there are no swing trades or watched setups.
"""

from __future__ import annotations

import logging
import time as _time
from typing import Optional

from sqlalchemy.orm import Session

from backend.services import dhan_streams as streams

logger = logging.getLogger(__name__)

SECTION = "swing"
MIN_MONITOR_GAP_S = 3.0
_ids: set[str] = set()                # security ids of open / pending swing trades
_state = {"wake": False, "last_monitor": 0.0, "last_tick": None, "fills_seen": 0}


def on_fill(ev: dict) -> None:
    """Order-feed callback: a fill on one of our stocks wakes the next fast tick."""
    if str(ev.get("security_id") or "") in _ids:
        _state["wake"] = True
        _state["fills_seen"] += 1


async def fast_tick(db: Session, client, *, use_streams: bool = True) -> dict:
    from backend.services.swing import notify, trades as TR

    streams.ORDERS.add_listener(on_fill)
    rows = TR.swing_trades(db)
    watch = notify.watch_rows(db)
    _ids.clear()
    _ids.update(str(t.security_id) for t in rows)
    wanted = {(TR.SEG, str(t.security_id)) for t in rows} | {(TR.SEG, str(r.security_id)) for r in watch}
    streams.MARKET.want(SECTION, wanted)
    if not wanted:
        return {"ok": True, "idle": True}
    if use_streams:
        streams.use(SECTION)
    _state["last_tick"] = _time.strftime("%H:%M:%S")

    events: list[dict] = []
    now = _time.monotonic()
    if _state["wake"] and now - _state["last_monitor"] >= MIN_MONITOR_GAP_S:
        _state["wake"] = False
        _state["last_monitor"] = now
        events += await TR.monitor(db, client)          # alerts its own events
        rows = TR.swing_trades(db)

    tick_events: list[dict] = []
    for t in rows:
        px = streams.MARKET.price(TR.SEG, str(t.security_id))
        if not px:
            continue
        try:
            if t.entry_mode == "paper":
                ev = TR._monitor_paper(t, {"ltp": px, "high": px, "low": px})
                if t.status == "open":
                    t.peak_price = max(float(t.peak_price or 0), px)
                if ev:
                    tick_events.append({"trade_id": t.id, "symbol": t.symbol, **ev})
            elif t.status == "open" and t.sl_price and px < float(t.sl_price) * (1 - TR.SL_LIMIT_BUFFER):
                note = "Price is below the stop-loss limit: the SL may not have filled. Exit on Dhan now."
                if t.protection_note != note:
                    t.protection_note = note
                    tick_events.append({"trade_id": t.id, "symbol": t.symbol, "event": "sl_gap", "price": px})
        except Exception as e:
            logger.exception("swing live tick failed for trade %s", t.id)
            tick_events.append({"trade_id": t.id, "symbol": t.symbol, "event": "error", "detail": str(e)[:200]})
    db.commit()
    await TR.alert_events(tick_events)
    events += tick_events

    prices = {str(r.security_id): p for r in watch
              if (p := streams.MARKET.price(TR.SEG, str(r.security_id)))}
    hits = await notify.watch_triggers(db, client, prices=prices) if prices else []
    return {"ok": True, "events": events, "breakouts": hits, "subscribed": len(wanted)}


def status() -> dict:
    return {**_state, "trades": len(_ids), "streams": streams.status()}


def reset(ids: Optional[set] = None) -> None:
    """Test helper."""
    _ids.clear()
    _ids.update(ids or set())
    _state.update({"wake": False, "last_monitor": 0.0, "last_tick": None, "fills_seen": 0})
