"""Swing on the shared live streams: fill wake-ups, paper ticks, breakout alerts, gap warning, idle."""

from datetime import date

import pytest

import backend.models.tables as T
from backend.services import dhan_streams as streams
from backend.services.swing import live, trades as tr
from test_swing import FakeBroker, _inst, run


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    live.reset()
    monkeypatch.setattr(streams.MARKET, "prices", {})
    monkeypatch.setattr(streams.MARKET, "_by_section", {})
    sent = []

    async def alert(text):
        sent.append(text)

    monkeypatch.setattr(tr, "_alert", alert)
    return sent


def tick_px(monkeypatch, prices: dict):
    monkeypatch.setattr(streams.MARKET, "price", lambda seg, sid: prices.get(str(sid)))


def fast(db, b):
    return run(live.fast_tick(db, b, use_streams=False))


def _paper(db, b, **kw):
    req = {"security_id": "501", "mode": "paper", "qty": 10, "entry": 100, "stop": 95, "target": 115, **kw}
    return db.get(T.Trade, run(tr.open_trade(db, b, req))["trade_id"])


def test_idle_when_nothing_to_watch(db):
    out = fast(db, FakeBroker())
    assert out.get("idle") and streams.MARKET._by_section.get("swing") == set()


def test_paper_trade_fills_and_exits_on_ticks_without_rest_calls(db, monkeypatch, clean):
    _inst(db)
    b = FakeBroker()
    b.ltp = 98
    t = _paper(db, b)
    px = {"501": 100.4}
    tick_px(monkeypatch, px)
    b.calls.clear()
    out = fast(db, b)
    assert t.status == "open" and t.entry_price == 100 and out["subscribed"] == 1
    assert ("NSE_EQ", "501") in streams.MARKET._by_section["swing"]
    px["501"] = 115.2
    fast(db, b)
    assert t.status == "target_hit" and t.exit_price == 115.2
    assert not b.calls                                   # ticks only: no broker calls
    assert any("filled" in a for a in clean) and any("target hit" in a for a in clean)


def test_fill_on_a_swing_stock_runs_the_monitor_at_once(db, monkeypatch):
    _inst(db)
    b = FakeBroker()
    t = T.Trade(security_id="501", symbol="ABC", trade_type="swing", entry_mode="gtt", status="pending",
                entry_price=100, sl_price=95, initial_sl=95, target_price=115, t1_price=110, quantity=10,
                buy_order_id="G1")
    db.add(t)
    db.commit()
    tick_px(monkeypatch, {})
    fast(db, b)                                          # registers the stock, no fill yet
    assert t.status == "pending" and not b.calls
    b.gtt["G1"] = "TRADED"
    b.book = [{"securityId": "501", "transactionType": "BUY", "orderStatus": "TRADED",
               "averageTradedPrice": 100.3, "filledQty": 10}]
    live.on_fill({"security_id": "999", "status": "TRADED"})       # another stock: ignored
    fast(db, b)
    assert t.status == "pending"
    live.on_fill({"security_id": "501", "status": "TRADED"})
    fast(db, b)
    db.refresh(t)
    assert t.status == "open" and t.entry_price == 100.3
    oco = [c[1] for c in b.calls if c[0] == "forever"]
    assert oco and oco[0]["order_flag"] == "OCO" and t.protection_note.startswith("OCO")


def test_live_gap_below_stop_limit_warns_once(db, monkeypatch, clean):
    _inst(db)
    t = T.Trade(security_id="501", symbol="ABC", trade_type="swing", entry_mode="gtt", status="open",
                entry_price=100, sl_price=95, initial_sl=95, target_price=115, quantity=10, sl_order_id="G2",
                entry_date=date.today())
    db.add(t)
    db.commit()
    tick_px(monkeypatch, {"501": 92.0})
    out = fast(db, FakeBroker())
    assert [e["event"] for e in out["events"]] == ["sl_gap"] and "below the stop-loss" in t.protection_note
    assert not fast(db, FakeBroker())["events"]


def test_breakout_alert_uses_stream_price(db, monkeypatch):
    from backend.services.swing import notify

    sent = []

    async def alert(text):
        sent.append(text)

    monkeypatch.setattr(tr, "_alert", alert)
    notify._alerted.clear()
    db.add(T.SwingSetup(security_id="601", symbol="BRK", setup_type="VCP", status="ready", active=True, tier="A",
                        top_pick=True, entry=200.0, stop=190.0, first_seen=date.today(), last_seen=date.today()))
    db.commit()
    b = FakeBroker()
    tick_px(monkeypatch, {"601": 199.0})
    assert fast(db, b)["breakouts"] == []
    tick_px(monkeypatch, {"601": 201.5})
    assert fast(db, b)["breakouts"] == ["BRK"]
    assert any("BRK" in s and "breakout" in s for s in sent)
    assert fast(db, b)["breakouts"] == []                # once per day


def test_streams_section_registry():
    m = streams.MarketFeed()
    m.want("index", {("NSE_FNO", "1"), ("IDX_I", "13")})
    m.want("swing", {("NSE_EQ", "501")})
    assert m.wanted == {("NSE_FNO", "1"), ("IDX_I", "13"), ("NSE_EQ", "501")}
    m.want("index", set())
    assert m.wanted == {("NSE_EQ", "501")}
    f = streams.OrderFeed()
    got = []
    f.add_listener(got.append)
    f.add_listener(got.append)                           # registered once
    f.handle('{"Type": "order_alert", "Data": {"OrderNo": "1", "Status": "TRADED", "SecurityId": "501"}}')
    assert len(got) == 1
