"""
Dhan live streams, shared by every section that needs them (Index Trading controller, Swing).

  * MarketFeed  - wss://api-feed.dhan.co (ticker mode): live prices. Each section declares its own
                  instruments with `MARKET.want(section, items)`; one connection subscribes to the union.
  * OrderFeed   - wss://api-order-update.dhan.co: order updates, including orders placed in the Dhan app.
                  Sections register a callback with `ORDERS.add_listener(fn)`; fills are passed to each.

A section calls `use(section)` on every pass while it needs the streams (market hours). The feeds start
on first use and stop on their own when no section has called `use` for IDLE_S seconds, so a section
that switches off (or a closed market) simply stops calling it.

Both reconnect on their own with fresh credentials (the daily token renewal is picked up on reconnect).
If a stream is down, callers fall back to REST polling; `status()` says which mode is active.
"""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import time as _time
from collections import deque
from typing import Callable, Optional

logger = logging.getLogger(__name__)

FEED_URL = "wss://api-feed.dhan.co?version=2&token={token}&clientId={client}&authType=2"
ORDER_URL = "wss://api-order-update.dhan.co"
SEG_CODES = {0: "IDX_I", 1: "NSE_EQ", 2: "NSE_FNO", 3: "NSE_CURRENCY", 4: "BSE_EQ", 5: "MCX_COMM",
             7: "BSE_CURRENCY", 8: "BSE_FNO"}
FRESH_S = 5.0
IDLE_S = 90.0
_last_use: dict[str, float] = {}


def use(section: str) -> None:
    """Keep the streams running for `section` (call every pass while it needs live data)."""
    _last_use[section] = _time.monotonic()
    MARKET.start()
    ORDERS.start()


def _idle() -> bool:
    now = _time.monotonic()
    return not any(now - t <= IDLE_S for t in _last_use.values())


def _creds() -> tuple[str, str]:
    from backend.services.dhan_client import DhanClient

    c = DhanClient()
    return c.access_token or "", str(c.client_id or "")


def parse_packet(buf: bytes) -> list[tuple[str, str, float]]:
    """Binary feed message -> [(segment, security_id, ltp)] (ticker, quote and full packets)."""
    out = []
    i = 0
    while i + 8 <= len(buf):
        code = buf[i]
        length = struct.unpack_from("<h", buf, i + 1)[0]
        seg = SEG_CODES.get(buf[i + 3], str(buf[i + 3]))
        sid = str(struct.unpack_from("<i", buf, i + 4)[0])
        if code in (2, 4, 8) and i + 12 <= len(buf):
            ltp = struct.unpack_from("<f", buf, i + 8)[0]
            if ltp > 0:
                out.append((seg, sid, round(float(ltp), 2)))
        if code == 50:
            reason = struct.unpack_from("<h", buf, i + 8)[0] if i + 10 <= len(buf) else None
            logger.warning("Dhan feed disconnect packet, reason %s", reason)
        if length <= 0:
            break
        i += length
    return out


class MarketFeed:
    def __init__(self):
        self.prices: dict[tuple[str, str], tuple[float, float]] = {}   # (seg, sid) -> (ltp, monotonic ts)
        self.wanted: set[tuple[str, str]] = set()
        self._by_section: dict[str, set[tuple[str, str]]] = {}
        self._price_listeners: dict[str, Callable[[set], None]] = {}
        self._sent: set[tuple[str, str]] = set()
        self._ws = None
        self._task: Optional[asyncio.Task] = None
        self.connected = False
        self.last_error: Optional[str] = None
        self.last_msg: float = 0.0

    def price(self, seg: str, sid: str) -> Optional[float]:
        hit = self.prices.get((seg, str(sid)))
        if hit and _time.monotonic() - hit[1] <= FRESH_S:
            return hit[0]
        return None

    def want(self, section: str, items: set[tuple[str, str]]) -> None:
        """The instruments `section` needs now (replaces its previous set; others are kept)."""
        self._by_section[section] = {(s, str(i)) for s, i in items if s and i}
        self.wanted = set().union(*self._by_section.values()) if self._by_section else set()
        if self._ws is not None and self.connected and self.wanted - self._sent:
            asyncio.ensure_future(self._subscribe())

    def on_prices(self, section: str, fn: Callable[[set], None]) -> None:
        """Call fn(set of updated (segment, security_id)) after every price message."""
        self._price_listeners[section] = fn

    def _notify(self, keys: set) -> None:
        for fn in list(self._price_listeners.values()):
            try:
                fn(keys)
            except Exception:
                logger.exception("price listener failed")

    def set_instruments(self, items: set[tuple[str, str]], section: str = "default") -> None:
        self.want(section, items)

    async def _subscribe(self) -> None:
        new = sorted(self.wanted - self._sent)
        for k in range(0, len(new), 100):
            chunk = new[k:k + 100]
            msg = {"RequestCode": 15, "InstrumentCount": len(chunk),
                   "InstrumentList": [{"ExchangeSegment": s, "SecurityId": i} for s, i in chunk]}
            try:
                await self._ws.send(json.dumps(msg))
                self._sent |= set(chunk)
            except Exception as e:
                self.last_error = f"subscribe failed: {e}"
                return

    def running(self) -> bool:
        return bool(self._task and not self._task.done())

    def start(self) -> None:
        if not self.running():
            self._task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        self.connected = False

    async def _run(self) -> None:
        import websockets

        backoff = 2.0
        while True:
            try:
                token, client = _creds()
                if not token:
                    self.last_error = "no Dhan access token"
                    await asyncio.sleep(30)
                    continue
                async with websockets.connect(FEED_URL.format(token=token, client=client), ping_interval=None,
                                              open_timeout=15, max_size=2 ** 22) as ws:
                    self._ws, self._sent, self.connected, self.last_error = ws, set(), True, None
                    backoff = 2.0
                    await self._subscribe()
                    async for msg in ws:
                        self.last_msg = _time.monotonic()
                        if _idle():
                            break
                        if isinstance(msg, bytes):
                            now = _time.monotonic()
                            updated = set()
                            for seg, sid, ltp in parse_packet(msg):
                                self.prices[(seg, sid)] = (ltp, now)
                                updated.add((seg, sid))
                            if updated:
                                self._notify(updated)
                        if self.wanted - self._sent:
                            await self._subscribe()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = str(e)[:200]
                logger.info("Dhan market feed disconnected: %s", self.last_error)
            finally:
                self._ws, self.connected = None, False
            if _idle():
                return
            await asyncio.sleep(backoff)
            backoff = min(60.0, backoff * 2)


class OrderFeed:
    def __init__(self):
        self._task: Optional[asyncio.Task] = None
        self.connected = False
        self.last_error: Optional[str] = None
        self.events: deque = deque(maxlen=100)
        self.on_fill: Optional[Callable[[dict], None]] = None      # kept for single-listener callers
        self._listeners: list[Callable[[dict], None]] = []

    def add_listener(self, fn: Callable[[dict], None]) -> None:
        if fn not in self._listeners:
            self._listeners.append(fn)

    def running(self) -> bool:
        return bool(self._task and not self._task.done())

    def start(self) -> None:
        if not self.running():
            self._task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        self.connected = False

    def handle(self, raw) -> Optional[dict]:
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if str(msg.get("Type") or "").lower() != "order_alert":
            return None
        d = msg.get("Data") or {}
        ev = {"order_id": str(d.get("OrderNo") or ""), "status": str(d.get("Status") or "").upper(),
              "security_id": str(d.get("SecurityId") or ""), "txn": str(d.get("TxnType") or ""),
              "qty": d.get("Quantity"), "traded_qty": d.get("TradedQty"), "price": d.get("AvgTradedPrice"),
              "symbol": d.get("Symbol") or d.get("DisplayName"), "remarks": d.get("Remarks"),
              "at": _time.strftime("%H:%M:%S")}
        self.events.append(ev)
        if ev["status"] in ("TRADED", "PART_TRADED", "PARTIALLY TRADED"):
            for fn in [*self._listeners, *([self.on_fill] if self.on_fill else [])]:
                try:
                    fn(ev)
                except Exception:
                    logger.exception("order feed callback failed")
        return ev

    async def _run(self) -> None:
        import websockets

        backoff = 2.0
        while True:
            try:
                token, client = _creds()
                if not token:
                    self.last_error = "no Dhan access token"
                    await asyncio.sleep(30)
                    continue
                async with websockets.connect(ORDER_URL, ping_interval=None, open_timeout=15) as ws:
                    await ws.send(json.dumps({"LoginReq": {"MsgCode": 42, "ClientId": client, "Token": token},
                                              "UserType": "SELF"}))
                    self.connected, self.last_error = True, None
                    backoff = 2.0
                    async for msg in ws:
                        if _idle():
                            break
                        self.handle(msg)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = str(e)[:200]
                logger.info("Dhan order feed disconnected: %s", self.last_error)
            finally:
                self.connected = False
            if _idle():
                return
            await asyncio.sleep(backoff)
            backoff = min(60.0, backoff * 2)


MARKET = MarketFeed()
ORDERS = OrderFeed()


def status() -> dict:
    now = _time.monotonic()
    return {
        "sections": sorted(k for k, t in _last_use.items() if now - t <= IDLE_S),
        "market_feed": {"connected": MARKET.connected, "running": MARKET.running(), "error": MARKET.last_error,
                        "instruments": len(MARKET.wanted),
                        "by_section": {k: len(v) for k, v in MARKET._by_section.items()}},
        "order_feed": {"connected": ORDERS.connected, "running": ORDERS.running(), "error": ORDERS.last_error},
    }
