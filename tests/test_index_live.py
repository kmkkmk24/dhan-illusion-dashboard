"""Live push to the Index Trading page: read-only, bounded, bundled, and safe for the controller."""

import asyncio
import json
import time

import pytest

from backend.services import dhan_streams
from backend.services.index_options import alerts, live
from conftest import make_app

NIFTY = ("IDX_I", "13")
OPT = ("NSE_FNO", "52814")
OTHER = ("NSE_EQ", "2885")          # e.g. a swing stock on the same shared stream


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    live._clients.clear()
    monkeypatch.setattr(live, "_registered", True)          # don't touch the real shared feed
    monkeypatch.setattr(dhan_streams.MARKET, "prices", {})
    monkeypatch.setattr(dhan_streams.MARKET, "connected", True)
    live.set_interest({NIFTY, OPT})
    yield
    live._clients.clear()
    live.set_interest(set())


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def tick(*items):
    now = time.monotonic()
    for k, px in items:
        dhan_streams.MARKET.prices[k] = (px, now)
    live.on_prices({k for k, _ in items})


async def never():
    return False


async def collect(c, lifetime, actions=()):
    """Run one page's stream for `lifetime` seconds while `actions` (delay, fn) happen."""
    out = []

    async def drive():
        for delay, fn in actions:
            await asyncio.sleep(delay)
            fn()

    task = asyncio.ensure_future(drive())
    async for m in live.stream(c, never, lifetime=lifetime):
        if m.startswith("data: "):
            out.append(json.loads(m[6:]))
    await task
    return out


def test_no_pages_means_the_stream_callback_does_nothing():
    tick((OPT, 80.0))                                  # no client: returns at once, nothing stored
    assert live.clients() == 0


def test_only_index_page_instruments_are_pushed_and_ticks_are_bundled():
    async def go():
        c = live.try_open()
        msgs = await collect(c, 0.6, [(0.05, lambda: tick((OPT, 80.0))), (0.01, lambda: tick((OPT, 80.5))),
                                      (0.01, lambda: tick((NIFTY, 25900.0), (OTHER, 1500.0)))])
        return msgs
    msgs = run(go())
    assert msgs[0]["t"] == "hello"
    ticks = [m for m in msgs if m["t"] == "tick"]
    assert len(ticks) == 1                              # three stream messages, one push (0.2 s bundling)
    assert ticks[0]["prices"] == {"NSE_FNO:52814": 80.5, "IDX_I:13": 25900.0}
    assert live.clients() == 0                          # closed at its lifetime, slot freed


def test_hello_carries_the_prices_already_known():
    dhan_streams.MARKET.prices[OPT] = (79.0, time.monotonic())
    dhan_streams.MARKET.prices[OTHER] = (1500.0, time.monotonic())
    msgs = run(collect(live.try_open(), 0.05))
    assert msgs[0]["prices"] == {"NSE_FNO:52814": 79.0}


def test_events_and_alerts_reach_the_page():
    async def go():
        c = live.try_open()
        return await collect(c, 0.5, [(0.05, lambda: live.publish("event", {"trade_id": 3, "event": "lock_raised"})),
                                      (0.0, lambda: alerts.push("position", "Profit lock raised", "x"))])
    msgs = run(go())
    evs = [e for m in msgs if m["t"] == "tick" for e in m["events"]]
    assert {e["kind"] for e in evs} == {"event", "alert"}


def test_connection_limit_and_stale_slots_are_freed(monkeypatch):
    opened = [live.try_open() for _ in range(live.MAX_CLIENTS)]
    assert all(opened) and live.try_open() is None
    for c in opened:
        c.opened -= live.MAX_LIFETIME_S + 60            # pages that never started streaming
    assert live.try_open() is not None


def test_a_broken_event_payload_never_raises():
    c = live.try_open()

    class Odd:
        def __repr__(self):
            raise RuntimeError("boom")

    live.publish("event", {"x": object()})              # default=str handles it
    live.publish("event", {"x": Odd()})                 # str() fails: dropped quietly
    assert len(c.events) == 1


def test_controller_log_publishes_to_open_pages():
    from backend.models.tables import Trade
    from backend.services.index_options import controller as C

    c = live.try_open()
    t = Trade(id=7, advice="{}")
    C._log(t, "lock_raised", lock=1000)
    assert c.events[-1]["kind"] == "event" and c.events[-1]["trade_id"] == 7


def test_api_live_refuses_when_full(SessionLocal):
    from backend.api import index_options as api

    for _ in range(live.MAX_CLIENTS):
        live.try_open()
    http = make_app(SessionLocal, api.router)
    assert http.get("/api/index-options/live").status_code == 429


def test_api_live_streams_and_ends(SessionLocal, monkeypatch):
    from backend.api import index_options as api

    monkeypatch.setattr(live, "MAX_LIFETIME_S", 0.3)
    http = make_app(SessionLocal, api.router)
    with http.stream("GET", "/api/index-options/live") as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        body = "".join(r.iter_text())
    assert "retry: 1000" in body and '"t":"hello"' in body
    assert live.clients() == 0
