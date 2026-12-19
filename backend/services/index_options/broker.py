"""
Dhan calls the trade controller needs, kept inside Index Trading.

Some endpoints are not wrapped by the shared DhanClient (conditional orders, the forever-order book at
its current path, order modify), so they go through `call()`, which uses the client's own HTTP session.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Any, Optional

from backend.services import order_safety as osf

logger = logging.getLogger(__name__)

FILLED, DEAD = osf.FILLED, osf.DEAD_STATUSES


async def call(client, method: str, path: str, payload: Optional[dict] = None) -> Any:
    """Raw Dhan v2 call. Returns the JSON body, or {"error": True, "detail": ...}."""
    if hasattr(client, "raw_call"):                      # test doubles
        return await client.raw_call(method, path, payload)
    try:
        http = await client._get_client()
        r = await http.request(method, path, json=payload)
        try:
            body = r.json()
        except ValueError:
            body = {"text": r.text}
        if r.status_code >= 400:
            return {"error": True, "status_code": r.status_code, "detail": body}
        return body
    except Exception as e:
        return {"error": True, "detail": str(e)}


def err(res: Any) -> bool:
    return osf.is_error(res)


def detail(res: Any) -> str:
    return osf.error_detail(res)


# ── prices ────────────────────────────────────────────────────────────────

# Dhan allows one market-quote request per second, so every caller shares one cache: prices younger than
# QUOTE_TTL_S are reused, and one request (all segments together) fetches whatever is missing. Concurrent
# callers wait for the request already in flight instead of sending their own.
QUOTE_TTL_S = 1.5
QUOTE_MIN_GAP_S = 1.05
_quote_cache: dict[tuple[str, str], tuple[float, float]] = {}
_quote_lock: Optional[asyncio.Lock] = None
_quote_last_call = [0.0]


async def ltps(client, by_segment: dict[str, list[str]], *, max_age: float = QUOTE_TTL_S) -> dict[tuple[str, str], float]:
    global _quote_lock
    from backend.services import dhan_streams

    loop = asyncio.get_event_loop()
    want = {(seg, str(i)) for seg, ids in by_segment.items() for i in ids if i}
    out: dict[tuple[str, str], float] = {}
    for key in want:
        px = dhan_streams.MARKET.price(*key)                       # live stream first
        if px:
            out[key] = px
    missing = {k for k in want - set(out)
               if not (k in _quote_cache and loop.time() - _quote_cache[k][1] <= max_age)}
    if missing:
        if _quote_lock is None:
            _quote_lock = asyncio.Lock()
        async with _quote_lock:
            missing = {k for k in missing if not (k in _quote_cache and loop.time() - _quote_cache[k][1] <= max_age)}
            if missing:
                gap = loop.time() - _quote_last_call[0]
                if gap < QUOTE_MIN_GAP_S:
                    await asyncio.sleep(QUOTE_MIN_GAP_S - gap)
                payload: dict[str, list[int]] = {}
                for seg, sid in missing:
                    if sid.isdigit():
                        payload.setdefault(seg, []).append(int(sid))
                _quote_last_call[0] = loop.time()
                res = await call(client, "POST", "/marketfeed/ltp", payload) if payload else {}
                data = (res or {}).get("data") if isinstance(res, dict) and not err(res) else None
                now = loop.time()
                for seg, rows in (data or {}).items():
                    for sid, row in (rows or {}).items():
                        try:
                            v = float((row or {}).get("last_price") or 0)
                        except (TypeError, ValueError, AttributeError):
                            v = 0
                        if v > 0:
                            _quote_cache[(seg, str(sid))] = (v, now)
    for key in want - set(out):
        hit = _quote_cache.get(key)
        if hit:
            out[key] = hit[0]
    return out


async def best_bid_ask(client, segment: str, sid: str) -> tuple[Optional[float], Optional[float]]:
    try:
        res = await client.get_market_quote_quote([str(sid)], segment)
        row = (((res or {}).get("data") or {}).get(segment) or {}).get(str(sid)) or {}
        depth = row.get("depth") or {}
        bid = float(((depth.get("buy") or [{}])[0]).get("price") or 0) or None
        ask = float(((depth.get("sell") or [{}])[0]).get("price") or 0) or None
        return bid, ask
    except Exception:
        return None, None


# ── orders ────────────────────────────────────────────────────────────────

async def order_fill(client, order_id: str) -> tuple[Optional[str], int, Optional[float]]:
    res = await client.get_order_by_id(order_id)
    status, filled = osf.parse_order_status(res)
    row = res[0] if isinstance(res, list) and res else res
    avg = None
    if isinstance(row, dict):
        for k in ("averageTradedPrice", "tradedPrice"):
            try:
                v = float(row.get(k) or 0)
            except (TypeError, ValueError):
                v = 0
            if v > 0:
                avg = v
                break
    return status, filled, avg


async def _wait(client, order_id: str, seconds: float) -> tuple[Optional[str], int, Optional[float]]:
    loop = asyncio.get_event_loop()
    end = loop.time() + seconds
    while True:
        status, filled, avg = await order_fill(client, order_id)
        if status == FILLED or status in DEAD or loop.time() >= end:
            return status, filled, avg
        await asyncio.sleep(0.5)


async def execute(client, *, side: str, segment: str, sid: str, qty: int, product: str,
                  limit_price: Optional[float], wait_s: float, fallback_price: float) -> dict:
    """
    BUY/SELL `qty`: a limit at `limit_price` first (bid for sells, ask for buys); after `wait_s` the unfilled
    rest is cancelled and sent at market. Returns {"filled", "avg", "orders", "error"}.
    """
    out = {"filled": 0, "avg": None, "orders": [], "error": None}
    value = 0.0
    remaining = qty
    if limit_price and limit_price > 0:
        res = await client.place_order(security_id=str(sid), exchange_segment=segment, transaction_type=side,
                                       product_type=product, order_type="LIMIT", quantity=remaining,
                                       price=osf.round_tick(limit_price), validity="DAY")
        if err(res):
            out["error"] = f"limit order failed: {detail(res)}"
        else:
            oid = str(res.get("orderId") or "")
            out["orders"].append(oid)
            status, filled, avg = await _wait(client, oid, wait_s)
            if status != FILLED:
                await client.cancel_order(oid)
                status, filled, avg = await order_fill(client, oid)       # fills may land while cancelling
            filled = qty if status == FILLED and not filled else filled
            if filled:
                value += filled * (avg or limit_price)
                remaining -= filled
    if remaining > 0:
        res = await client.place_order(security_id=str(sid), exchange_segment=segment, transaction_type=side,
                                       product_type=product, order_type="MARKET", quantity=remaining, price=0,
                                       validity="DAY")
        if err(res):
            out["error"] = f"market order failed: {detail(res)}"
        else:
            oid = str(res.get("orderId") or "")
            out["orders"].append(oid)
            status, filled, avg = await _wait(client, oid, 5.0)
            filled = remaining if status == FILLED and not filled else filled
            if filled:
                value += filled * (avg or fallback_price)
                remaining -= filled
            elif status not in DEAD:
                out["error"] = "market order not confirmed yet"
    out["filled"] = qty - remaining
    out["avg"] = round(value / out["filled"], 2) if out["filled"] else None
    return out


# ── backup stop at Dhan (premium) ─────────────────────────────────────────

async def place_stop(client, *, segment: str, sid: str, qty: int, trigger: float, product: str) -> dict:
    """
    Intraday positions: a regular stop-loss-market order for the day (same product, so it can only close
    the position). Carry-forward positions: a forever (GTT) order, which survives overnight.
    Returns {"kind": "order"|"forever", "id": ...} or {"error": ...}.
    """
    trigger = osf.round_tick(trigger)
    if product == "INTRADAY":
        res = await client.place_order(security_id=str(sid), exchange_segment=segment, transaction_type="SELL",
                                       product_type="INTRADAY", order_type="STOP_LOSS_MARKET", quantity=qty,
                                       price=0, trigger_price=trigger, validity="DAY")
        kind = "order"
    else:
        res = await client.create_forever_order(security_id=str(sid), exchange_segment=segment,
                                                transaction_type="SELL", product_type=product,
                                                order_type="MARKET", order_flag="SINGLE", quantity=qty,
                                                price=0, trigger_price=trigger)
        kind = "forever"
    if err(res):
        return {"error": detail(res)}
    return {"kind": kind, "id": str(res.get("orderId") or ""), "trigger": trigger}


async def forever_status(client, oid: str) -> Optional[str]:
    """Status from the forever-order book at /forever/orders; "MISSING" if absent, None if unknown."""
    book = await call(client, "GET", "/forever/orders")
    if not isinstance(book, list):
        return None
    for row in book:
        if str(row.get("orderId")) == str(oid):
            return str(row.get("orderStatus") or "").upper() or None
    return "MISSING"


async def cancel_stop(client, kind: Optional[str], oid: Optional[str]) -> tuple[bool, str]:
    """(ok, detail); ok means the backup can no longer sell (cancelled, already gone, or executed)."""
    if not oid:
        return True, "none"
    if kind == "forever":
        res = await client.cancel_forever_order(oid)
        if not err(res):
            return True, "cancelled"
        st = await forever_status(client, oid)
        if st in ("MISSING", "CANCELLED", "EXPIRED", "REJECTED"):
            return True, "already inactive"
        if st in ("TRADED", "TRIGGERED", "CLOSED"):
            return True, "executed"
        return False, f"could not cancel the Dhan stop {oid}: {detail(res)}"
    res = await client.cancel_order(oid)
    status, _, _ = await order_fill(client, oid)
    if status in DEAD:
        return True, "cancelled"
    if status == FILLED:
        return True, "executed"
    if not err(res) and status is None:
        return True, "cancelled"
    return False, f"could not cancel the Dhan stop {oid}: {detail(res) if err(res) else status}"


async def stop_executed(client, kind: Optional[str], oid: Optional[str]) -> bool:
    if not oid:
        return False
    if kind == "forever":
        return (await forever_status(client, oid)) in ("TRADED", "TRIGGERED", "CLOSED")
    status, _, _ = await order_fill(client, oid)
    return status == FILLED


# ── backup index-level exit at Dhan (conditional order) ──────────────────

async def place_level_order(client, *, index_sid: str, side: str, level: float, segment: str, sid: str,
                            qty: int, product: str, expires: date, note: str = "") -> dict:
    """
    Dhan conditional order: when the index trades beyond `level` on the 15-minute timeframe, sell the
    option at market. Dhan documents an IDX_I condition with orders in any segment, but does not spell
    out an index condition with an option order, so the first live use should be checked with 1 lot.
    """
    payload = {
        "condition": {
            "comparisonType": "PRICE_WITH_VALUE",
            "exchangeSegment": "IDX_I",
            "securityId": str(index_sid),
            "comparingValue": round(float(level), 2),
            "operator": "GREATER_THAN" if side == "PE" else "LESS_THAN",
            "timeFrame": "FIFTEEN_MIN",
            "expDate": expires.isoformat(),
            "frequency": "ONCE",
            "userNote": note[:60],
        },
        "orders": [{
            "transactionType": "SELL", "exchangeSegment": segment, "productType": product,
            "orderType": "MARKET", "securityId": str(sid), "quantity": int(qty), "validity": "DAY",
            "price": "0", "triggerPrice": "0", "discQuantity": "0",
        }],
    }
    if getattr(client, "client_id", None):
        payload["dhanClientId"] = str(client.client_id)
    res = await call(client, "POST", "/alerts/orders", payload)
    if err(res):
        return {"error": detail(res)}
    aid = str((res or {}).get("alertId") or (res or {}).get("id") or "")
    if not aid:
        return {"error": f"no alert id in response: {res}"}
    return {"id": aid, "level": round(float(level), 2)}


async def cancel_level_order(client, alert_id: Optional[str]) -> tuple[bool, str]:
    if not alert_id:
        return True, "none"
    res = await call(client, "DELETE", f"/alerts/orders/{alert_id}")
    if not err(res):
        return True, "cancelled"
    st = await call(client, "GET", f"/alerts/orders/{alert_id}")
    status = str((st or {}).get("alertStatus") or "").upper() if isinstance(st, dict) and not err(st) else ""
    if status in ("CANCELLED", "EXPIRED", "TRIGGERED"):
        return True, f"already {status.lower()}"
    return False, f"could not cancel the Dhan level order {alert_id}: {detail(res)}"
