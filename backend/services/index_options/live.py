"""
Live push to the Index Trading page (Server-Sent Events).

Read-only by design:
  * It never calls Dhan. Prices come from the shared market stream the controller already runs; events
    come from the controller's own log and the alert feed.
  * The stream callback only stores the newest price and sets a flag: O(number of pages), no awaits,
    so it cannot slow the controller.
  * At most MAX_CLIENTS pages at once; each connection is closed after MAX_LIFETIME_S and the browser
    reconnects by itself (this also keeps a dev-server reload from waiting on open connections).
  * Ticks are bundled: a page gets at most one message every MIN_GAP_S.
If anything here fails, the page keeps its normal 2-second refresh.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time as _time
from collections import deque
from typing import AsyncIterator, Callable, Optional

logger = logging.getLogger(__name__)

MAX_CLIENTS = 4
MAX_LIFETIME_S = 25.0
MIN_GAP_S = 0.2
HEARTBEAT_S = 10.0
RETRY_MS = 1000

_interest: set[tuple[str, str]] = set()     # instruments the index page shows (held options + indices)
_clients: set["_Client"] = set()
_registered = False


class _Client:
    def __init__(self):
        self.prices: dict[tuple[str, str], float] = {}
        self.events: deque = deque(maxlen=50)
        self.flag = asyncio.Event()
        self.opened = _time.monotonic()

    def poke(self) -> None:
        self.flag.set()


def set_interest(keys: set[tuple[str, str]]) -> None:
    """Called by the controller with the instruments it is watching (only these are pushed)."""
    global _interest
    _interest = {(s, str(i)) for s, i in keys if s and i}


def clients() -> int:
    return len(_clients)


def on_prices(keys: set) -> None:
    """Market-stream callback: remember the newest price per page. Must stay cheap and never raise."""
    if not _clients:
        return
    from backend.services import dhan_streams

    try:
        hit = [k for k in keys if k in _interest]
        if not hit:
            return
        for k in hit:
            p = dhan_streams.MARKET.prices.get(k)
            if not p:
                continue
            for c in _clients:
                c.prices[k] = p[0]
        for c in _clients:
            c.poke()
    except Exception:
        logger.debug("live price push skipped", exc_info=True)


def publish(kind: str, data: dict) -> None:
    """Controller event or alert -> every open page. Never raises."""
    if not _clients:
        return
    try:
        item = {**json.loads(json.dumps(data, default=str)), "kind": kind}
        for c in _clients:
            c.events.append(item)
            c.poke()
    except Exception:                              # the page is optional; the controller must never notice
        logger.debug("live publish skipped", exc_info=True)


def _register() -> None:
    global _registered
    if _registered:
        return
    from backend.services import dhan_streams

    dhan_streams.MARKET.on_prices("index_live", on_prices)
    _registered = True


def _snapshot() -> dict:
    """Prices the stream already holds, with their age (sent once when a page connects)."""
    from backend.services import dhan_streams

    now = _time.monotonic()
    out = {}
    for k in _interest:
        p = dhan_streams.MARKET.prices.get(k)
        if p and now - p[1] <= dhan_streams.FRESH_S:
            out[f"{k[0]}:{k[1]}"] = p[0]
    return out


def _msg(payload: dict) -> str:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"


def try_open() -> Optional[_Client]:
    now = _time.monotonic()
    for old in [c for c in _clients if now - c.opened > MAX_LIFETIME_S + 15]:
        _clients.discard(old)                      # a page that left before its stream started
    if len(_clients) >= MAX_CLIENTS:
        return None
    _register()
    c = _Client()
    _clients.add(c)
    return c


async def stream(c: _Client, is_disconnected: Callable, *, lifetime: Optional[float] = None,
                 clock: Callable[[], float] = _time.monotonic) -> AsyncIterator[str]:
    """Yield SSE messages for one page until it leaves or the connection reaches its lifetime."""
    from backend.services import dhan_streams

    lifetime = MAX_LIFETIME_S if lifetime is None else lifetime
    start = last_sent = clock()
    try:
        yield f"retry: {RETRY_MS}\n\n"
        yield _msg({"t": "hello", "prices": _snapshot(), "stream": dhan_streams.MARKET.connected})
        while True:
            left = lifetime - (clock() - start)
            if left <= 0:
                return
            try:
                await asyncio.wait_for(c.flag.wait(), timeout=min(HEARTBEAT_S, left))
            except asyncio.TimeoutError:
                if await is_disconnected():
                    return
                yield _msg({"t": "ping", "stream": dhan_streams.MARKET.connected})
                continue
            gap = MIN_GAP_S - (clock() - last_sent)
            if gap > 0:
                await asyncio.sleep(gap)                 # bundle the ticks that arrive meanwhile
            c.flag.clear()
            prices = {f"{k[0]}:{k[1]}": v for k, v in c.prices.items()}
            events = list(c.events)
            c.prices.clear()
            c.events.clear()
            last_sent = clock()
            if prices or events:
                yield _msg({"t": "tick", "prices": prices, "events": events,
                            "stream": dhan_streams.MARKET.connected})
            if await is_disconnected():
                return
    finally:
        _clients.discard(c)
