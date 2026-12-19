"""Index trade controller: pickup, rules, exits, Dhan backups, averaging, daily lock, desk, API."""

import asyncio
import json
import struct
from datetime import datetime, timedelta

import pandas as pd
import pytest

import backend.config as config_mod
import backend.models.tables as T
from backend.services.index_options import alerts, autolevel, controller as C, instruments as IX, streams
from backend.services.index_options.rules import Rules, State, backup_trigger, check_money, level_hit, loss_limit
from backend.services.index_options.settings import save_settings
from conftest import make_app
from index_options_fixtures import FakeClient

NOW = datetime(2026, 11, 30, 10, 0, 20)
PE = "42757"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setattr(config_mod, "DATA_DIR", d)
    alerts.FEED.clear()
    C._pending.clear()
    C._level_checked.clear()
    C._level_tried.clear()
    C._locks.clear()
    C._rest_cache.update({"at": 0.0, "prices": {}})
    from backend.services.index_options import broker as BR
    from backend.api import index_options as API

    BR._quote_cache.clear()
    monkeypatch.setattr(BR, "QUOTE_MIN_GAP_S", 0.0)
    monkeypatch.setattr(BR, "_quote_lock", None)
    API._funds_cache.update(at=0.0, value=None)
    API._dhan_pos_cache.update(at=0.0, value=None)
    API._expiry_cache.clear()
    C._candle_cache.clear()
    C._status.clear()
    monkeypatch.setattr(streams.MARKET, "prices", {})

    async def lot(sid, idx):
        return idx.lot_size

    async def no_walls(*a, **k):
        return None

    async def no_telegram(*a, **k):
        return None

    monkeypatch.setattr(alerts, "_telegram", no_telegram)
    monkeypatch.setattr(IX, "lot_size", lot)
    monkeypatch.setattr(C, "oi_walls", no_walls)
    save_settings({"controller_enabled": True, "exit_limit_wait_s": 0.5})
    return d


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def candles(closes, start=datetime(2026, 11, 27, 9, 15), spread=20.0):
    rows = []
    t = start
    for c in closes:
        rows.append({"timestamp": t, "open": c - 5, "high": c + spread, "low": c - spread, "close": c, "volume": 0})
        t += timedelta(minutes=15)
        if t.time() > datetime(2026, 1, 1, 15, 15).time():
            t = datetime.combine(t.date() + timedelta(days=1), datetime(2026, 1, 1, 9, 15).time())
            while t.weekday() >= 5:
                t += timedelta(days=1)
    return pd.DataFrame(rows)


class Broker(FakeClient):
    """Dhan stand-in with a position book, order states, forever orders and conditional orders."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.client_id = "C1"
        self.book: dict = {}
        self.orders: dict = {}
        self.alerts_book: dict = {}
        self.limit_fills = True
        self.fail_cancel_order = False
        self.fail_alert_cancel = False
        self.candles = None
        self.bidask: dict = {}

    def add(self, sid=PE, qty=65, avg=100.0, product="INTRADAY", strike=25850, side="PE", idx="NIFTY",
            seg="NSE_FNO", expiry="2026-12-08"):
        row = self.book.setdefault((sid, product), {"net": 0, "avg": avg, "realized": 0.0, "strike": strike,
                                                    "side": side, "idx": idx, "seg": seg, "expiry": expiry})
        if row["net"] > 0:
            row["avg"] = (row["avg"] * row["net"] + avg * qty) / (row["net"] + qty)
        else:
            row["avg"] = avg
        row["net"] += qty

    async def get_positions(self):
        out = []
        for (sid, prod), r in self.book.items():
            out.append({"tradingSymbol": f"{r['idx']}-Dec2026-{r['strike']}-{r['side']}", "securityId": sid,
                        "exchangeSegment": r["seg"], "productType": prod, "netQty": r["net"],
                        "costPrice": r["avg"], "buyAvg": r["avg"], "realizedProfit": r["realized"],
                        "unrealizedProfit": 0.0, "drvExpiryDate": r["expiry"],
                        "drvOptionType": "PUT" if r["side"] == "PE" else "CALL", "drvStrikePrice": r["strike"]})
        return out

    def _fill(self, kw, price):
        key = (kw["security_id"], kw["product_type"])
        r = self.book.get(key)
        qty = int(kw["quantity"])
        if kw["transaction_type"] == "SELL":
            r["realized"] += (price - r["avg"]) * qty
            r["net"] -= qty
        else:
            if r is None:
                self.add(sid=kw["security_id"], qty=qty, avg=price, product=kw["product_type"])
            else:
                self.add(sid=kw["security_id"], qty=qty, avg=price, product=kw["product_type"],
                         strike=r["strike"], side=r["side"], idx=r["idx"], seg=r["seg"])

    async def place_order(self, **kw):
        self.calls.append(("order", kw))
        oid = f"O{len(self.calls)}"
        typ = kw["order_type"]
        st = {"orderStatus": "PENDING", "filledQty": 0, "kw": kw}
        if typ == "MARKET" or (typ == "LIMIT" and self.limit_fills):
            price = kw["price"] if typ == "LIMIT" else self.ltp.get(kw["security_id"], 100.0)
            self._fill(kw, price)
            st = {"orderStatus": "TRADED", "filledQty": kw["quantity"], "averageTradedPrice": price, "kw": kw}
        self.orders[oid] = st
        return {"orderId": oid}

    async def get_order_by_id(self, oid):
        st = self.orders.get(oid, {"orderStatus": "TRADED", "filledQty": 0})
        return [{k: v for k, v in st.items() if k != "kw"}]

    async def cancel_order(self, oid):
        self.calls.append(("cancel_order", oid))
        if self.fail_cancel_order:
            return {"error": True, "detail": "cancel boom"}
        if self.orders.get(oid, {}).get("orderStatus") == "PENDING":
            self.orders[oid]["orderStatus"] = "CANCELLED"
        return {"orderId": oid}

    async def raw_call(self, method, path, payload=None):
        self.calls.append(("raw", method, path, payload))
        if path == "/marketfeed/ltp" and method == "POST":
            return {"data": {seg: {str(i): {"last_price": self.ltp[str(i)]} for i in ids if str(i) in self.ltp}
                             for seg, ids in (payload or {}).items()}, "status": "success"}
        if path == "/forever/orders" and method == "GET":
            return [{"orderId": k, "orderStatus": v} for k, v in self.gtt_book.items()]
        if path == "/alerts/orders" and method == "POST":
            aid = f"A{len(self.calls)}"
            self.alerts_book[aid] = {"status": "ACTIVE", "payload": payload}
            return {"alertId": aid, "alertStatus": "ACTIVE"}
        if path.startswith("/alerts/orders/"):
            aid = path.rsplit("/", 1)[1]
            if method == "DELETE":
                if self.fail_alert_cancel:
                    return {"error": True, "detail": "alert boom"}
                if aid in self.alerts_book:
                    self.alerts_book[aid]["status"] = "CANCELLED"
                return {"alertStatus": "CANCELLED"}
            return {"alertStatus": self.alerts_book.get(aid, {}).get("status", "CANCELLED")}
        return {"error": True, "detail": f"unexpected {method} {path}"}

    async def get_market_quote_quote(self, ids, seg):
        out = {}
        for i in ids:
            ltp = self.ltp.get(str(i), 100.0)
            bid, ask = self.bidask.get(str(i), (ltp - 0.5, ltp + 0.5))
            out[str(i)] = {"depth": {"buy": [{"price": bid}], "sell": [{"price": ask}]}}
        return {"data": {seg: out}}

    async def get_intraday_data(self, **kw):
        return None if self.candles is None else self.candles.copy()

    async def get_fund_limit(self):
        return {"availabelBalance": 84200.0, "utilizedAmount": 1000.0}

    def active_stops(self):
        return [o for o, st in self.orders.items()
                if st["kw"]["order_type"] == "STOP_LOSS_MARKET" and st["orderStatus"] == "PENDING"]

    def sells(self):
        return [kw for k, kw, *_ in [(c[0], c[1]) for c in self.calls if c[0] == "order"]
                if kw["transaction_type"] == "SELL" and kw["order_type"] in ("LIMIT", "MARKET")]


def broker(**kw):
    b = Broker(ltp={PE: 100.0, "13": 26000.0, "51": 85000.0})
    # 15m candles with a swing high at 26080 above the index (26000)
    closes = [26000, 26010, 26030, 26060, 26040, 26020, 26000, 25990, 26005, 26000, 25995, 26000, 26002,
              25998, 26001, 26000, 25999]
    b.candles = candles(closes)
    for k, v in kw.items():
        setattr(b, k, v)
    return b


def trade(db):
    return db.query(T.Trade).filter(T.Trade.notes == C.NOTE).order_by(T.Trade.id.desc()).first()


def sync(db, b, now=NOW):
    return run(C.sync(db, b, now, C.get_settings()))


def tick(db, b, now=NOW, market_open=True):
    C._last_sync = 1e18                      # skip the periodic sync
    C._rest_cache["at"] = 0.0                # fresh REST prices every tick
    from backend.services.index_options import broker as BR

    BR._quote_cache.clear()
    return run(C.tick(db, b, now, C.get_settings(), market_open=market_open))


# ── rules (pure) ──────────────────────────────────────────────────────────

def test_loss_limit_is_the_smaller_of_per_lot_and_cap():
    r = Rules(loss_per_lot=1500, loss_cap=3000)
    assert loss_limit(r, 1) == 1500 and loss_limit(r, 2) == 3000 and loss_limit(r, 3) == 3000
    assert loss_limit(Rules(loss_per_lot=0, loss_cap=2500), 4) == 2500
    assert loss_limit(Rules(loss_per_lot=0, loss_cap=0), 1) is None


def test_step_lock_rises_and_never_falls():
    r, st = Rules(trail_start=2000, trail_lock=1000, trail_step=1000), State()
    d = check_money(r, st, avg=100, qty=65, lot_size=65, ltp=100 + 1999 / 65)
    assert st.lock is None and not d.exit
    d = check_money(r, st, avg=100, qty=65, lot_size=65, ltp=100 + 4100 / 65)
    assert st.lock == 3000 and d.lock_changed
    check_money(r, st, avg=100, qty=65, lot_size=65, ltp=100 + 3500 / 65)
    assert st.lock == 3000
    d = check_money(r, st, avg=100, qty=65, lot_size=65, ltp=100 + 2990 / 65)
    assert d.exit and "profit lock ₹3,000" in d.reason


def test_loss_stop_and_backup_trigger():
    r, st = Rules(loss_per_lot=1500, loss_cap=3000), State()
    d = check_money(r, st, avg=100, qty=130, lot_size=65, ltp=100 - 3000 / 130)
    assert d.exit and d.reason == "loss stop ₹3,000"
    assert backup_trigger(r, State(), avg=100, qty=65, lot_size=65) == pytest.approx(76.9, abs=0.05)
    assert backup_trigger(r, State(lock=1300), avg=100, qty=65, lot_size=65) == 120.0


def test_level_hit_direction():
    assert level_hit("PE", 26100, 26101) and not level_hit("PE", 26100, 26099)
    assert level_hit("CE", 25900, 25899) and not level_hit("CE", 25900, 25901)
    assert not level_hit("PE", None, 30000)


# ── auto level ────────────────────────────────────────────────────────────

def test_auto_level_swing_buffer_wall_and_clamp():
    b = broker()
    s = C.get_settings()
    out = autolevel.compute("PE", 26000.0, b.candles, s)
    a = out["atr"]
    assert out["level"] > 26000 and "swing high" in out["reason"]
    assert 0.5 * a <= out["level"] - 26000 <= 1.5 * a + 1
    walled = autolevel.compute("PE", 26000.0, b.candles, {**s, "level_max_atr": 10}, {"call_wall": 26050})
    assert "OI wall 26,050" in walled["reason"] and walled["level"] > 26050
    ce = autolevel.compute("CE", 26000.0, b.candles, s)
    assert ce["level"] < 26000
    assert autolevel.compute("PE", 26000.0, None, s)["level"] is None


# ── pickup + backups ──────────────────────────────────────────────────────

def test_pickup_applies_defaults_and_places_both_backups(db):
    b = broker()
    b.add(qty=65, avg=100.0)
    sync(db, b)
    t = trade(db)
    v = C.trade_view(t)
    assert t.status == "open" and t.setup_type == "DHAN" and v["product"] == "INTRADAY"
    assert v["rules"]["loss_per_lot"] == 1500 and v["loss_limit"] == 1500
    assert v["rules"]["level"] and v["rules"]["level"] > 26000 and v["rules"]["level_reason"]
    stop = v["backup"]["premium"]
    assert stop["kind"] == "order" and stop["trigger"] == pytest.approx(76.9, abs=0.05)
    assert len(b.active_stops()) == 1
    lvl = v["backup"]["level"]
    assert lvl["id"] and lvl["level"] > v["rules"]["level"]          # emergency backup sits beyond
    cond = b.alerts_book[lvl["id"]]["payload"]
    assert cond["condition"]["securityId"] == "13" and cond["condition"]["operator"] == "GREATER_THAN"
    assert cond["orders"][0]["productType"] == "INTRADAY" and cond["orders"][0]["transactionType"] == "SELL"
    assert any(a["title"].startswith("Now managing") for a in alerts.FEED)


def test_carry_forward_position_uses_a_forever_order(db):
    b = broker()
    b.add(qty=65, avg=305.1, product="MARGIN")
    b.ltp[PE] = 413.0
    sync(db, b)
    t = trade(db)
    assert t.horizon == "positional" and C.ctl(t)["backup_stop"]["kind"] == "forever"
    gtt = [c[1] for c in b.calls if c[0] == "gtt"][0]
    assert gtt["product_type"] == "MARGIN" and gtt["order_flag"] == "SINGLE"


def test_disabled_controller_picks_up_nothing(db, SessionLocal, monkeypatch):
    save_settings({"controller_enabled": False})
    from backend.api import index_options as api

    b = broker()
    b.add()
    monkeypatch.setattr(api, "_client", lambda: b)
    http = make_app(SessionLocal, api.router)
    res = http.get("/api/index-options/positions").json()
    assert res["open"] == [] and res["unmanaged"][0]["label"] == "NIFTY 25850 PE"
    assert http.post("/api/index-options/positions/sync").status_code == 400
    assert not [c for c in b.calls if c[0] == "order"]


# ── exits ─────────────────────────────────────────────────────────────────

def test_loss_stop_cancels_backups_then_sells_at_bid(db):
    b = broker()
    b.add()
    sync(db, b)
    b.ltp[PE] = 76.0
    tick(db, b)
    t = trade(db)
    assert t.status == "closed" and t.exit_reason.startswith("loss stop ₹1,500")
    kinds = [c[0] if c[0] != "raw" else f"raw {c[1]} {c[2][:14]}" for c in b.calls]
    first_sell = next(i for i, c in enumerate(b.calls) if c[0] == "order" and c[1]["transaction_type"] == "SELL"
                      and c[1]["order_type"] == "LIMIT")
    assert kinds.index("cancel_order") < first_sell
    assert any(k.startswith("raw DELETE /alerts/orders") for k in kinds[:first_sell])
    sell = b.calls[first_sell][1]
    assert sell["price"] == pytest.approx(75.5) and sell["quantity"] == 65
    assert b.book[(PE, "INTRADAY")]["net"] == 0 and not b.active_stops()


def test_unfilled_limit_goes_to_market(db):
    b = broker()
    b.add()
    sync(db, b)
    b.limit_fills = False
    b.ltp[PE] = 70.0
    tick(db, b)
    t = trade(db)
    orders = [c[1] for c in b.calls if c[0] == "order" and c[1]["transaction_type"] == "SELL"]
    assert [o["order_type"] for o in orders][-2:] == ["LIMIT", "MARKET"]
    assert t.status == "closed"


def test_failed_backup_cancel_means_no_sell(db):
    b = broker()
    b.add()
    sync(db, b)
    b.fail_cancel_order = True
    b.ltp[PE] = 70.0
    tick(db, b)
    t = trade(db)
    assert t.status == "open" and not b.sells()
    assert any(e["event"] == "exit_failed" for e in json.loads(t.advice)["events"])


def test_profit_lock_moves_backup_up_then_exits(db):
    b = broker()
    b.add()
    sync(db, b)
    b.ltp[PE] = 100 + 2600 / 65            # +2,600 -> lock 1,000
    tick(db, b)
    t = trade(db)
    assert C.state_of(t).lock == 1000
    assert C.ctl(t)["backup_stop"]["trigger"] == pytest.approx(100 + 1000 / 65, abs=0.05)
    assert len(b.active_stops()) == 1
    b.ltp[PE] = 100 + 900 / 65
    tick(db, b)
    db.refresh(t)
    assert t.status == "closed" and t.exit_reason == "profit lock ₹1,000"


def test_level_stop_on_15m_close_only_after_the_candle(db):
    b = broker()
    b.add()
    sync(db, b)
    t = trade(db)
    level = C.rules_of(t).level
    last = b.candles.iloc[-1:].copy()
    last["timestamp"] = datetime(2026, 11, 30, 9, 45)
    last["close"] = level + 5
    b.candles = pd.concat([b.candles, last], ignore_index=True)
    tick(db, b, now=datetime(2026, 11, 30, 10, 0, 3))      # 3s after the close: too early
    db.refresh(t)
    assert t.status == "open"
    tick(db, b, now=datetime(2026, 11, 30, 10, 0, 9))
    db.refresh(t)
    assert t.status == "closed" and "15-min close" in t.exit_reason


def test_intraday_square_off_but_positional_holds(db):
    b = broker()
    b.add(product="INTRADAY")
    b.add(sid="50001", product="MARGIN", strike=26000, side="CE")
    b.ltp["50001"] = 120.0
    sync(db, b)
    tick(db, b, now=datetime(2026, 11, 30, 15, 15, 30))
    rows = {C.ctl(t)["product"]: t for t in db.query(T.Trade).filter(T.Trade.notes == C.NOTE)}
    assert rows["INTRADAY"].status == "closed" and rows["INTRADAY"].exit_reason == "square-off 15:15"
    assert rows["MARGIN"].status == "open"


# ── averaging + outside changes ───────────────────────────────────────────

def test_averaging_updates_average_risk_and_backup(db):
    b = broker()
    b.add(qty=65, avg=100.0)
    sync(db, b)
    b.add(qty=65, avg=90.0)
    sync(db, b)
    t = trade(db)
    v = C.trade_view(t)
    assert v["qty"] == 130 and v["avg"] == 95.0 and v["loss_limit"] == 3000
    assert v["backup"]["premium"]["qty"] == 130
    assert v["backup"]["premium"]["trigger"] == pytest.approx(95 - 3000 / 130, abs=0.05)
    assert len(b.active_stops()) == 1
    assert any(a["title"].startswith("Lots added") for a in alerts.FEED)


def test_closed_in_dhan_app_cleans_up_backups(db):
    b = broker()
    b.add()
    sync(db, b)
    row = b.book[(PE, "INTRADAY")]
    row["realized"], row["net"] = 650.0, 0
    sync(db, b)
    t = trade(db)
    assert t.status == "closed" and t.exit_reason == "closed in Dhan" and t.pnl == 650.0
    assert not b.active_stops()
    assert all(a["status"] == "CANCELLED" for a in b.alerts_book.values())


# ── daily lock ────────────────────────────────────────────────────────────

def test_daily_loss_limit_exits_everything_and_blocks_desk(db, monkeypatch):
    b = broker()
    b.add()
    sync(db, b)
    C._status["day_realized"] = -7000.0
    b.ltp[PE] = 85.0                         # -975 open: day -7,975 > limit? no
    tick(db, b)
    assert trade(db).status == "open"
    b.ltp[PE] = 83.0                         # -1,105 open: day -8,105
    tick(db, b)
    assert trade(db).status == "closed" and "daily loss limit" in trade(db).exit_reason
    assert C.day_locked(NOW.date())
    monkeypatch.setattr(C, "day_locked", lambda today=None: {"date": NOW.date().isoformat()})
    monkeypatch.setattr("backend.services.market_calendar.is_market_open", lambda *a, **k: True)
    with pytest.raises(Exception) as e:
        run(C.desk_buy(db, b, index="NIFTY", side="PE", strike=25850, expiry="2026-12-08", lots=1,
                       product="INTRADAY"))
    assert "Daily loss limit" in str(e.value.detail)


# ── manual actions ────────────────────────────────────────────────────────

def test_rule_edits_resync_backups_and_level_edit_is_manual(db):
    b = broker()
    b.add(qty=130)
    sync(db, b)
    t = trade(db)
    out = run(C.update_rules(db, b, t.id, {"loss_cap": 2000, "level": 26150}))
    v = out["position"]
    assert v["loss_limit"] == 2000 and v["rules"]["level"] == 26150 and v["rules"]["level_auto"] is False
    assert v["backup"]["premium"]["trigger"] == pytest.approx(100 - 2000 / 130, abs=0.05)
    assert v["backup"]["level"]["level"] > 26150
    assert len(b.active_stops()) == 1
    assert sum(1 for a in b.alerts_book.values() if a["status"] == "ACTIVE") == 1


def test_stop_to_cost_and_book_half(db):
    b = broker()
    b.add(qty=130)
    sync(db, b)
    t = trade(db)
    b.ltp[PE] = 95.0
    with pytest.raises(Exception):
        run(C.stop_to_cost(db, b, t.id))
    b.ltp[PE] = 110.0
    v = run(C.stop_to_cost(db, b, t.id))["position"]
    assert v["lock"] == 0 and v["backup"]["premium"]["trigger"] == 100.0
    run(C.book_half(db, b, t.id))
    db.refresh(t)
    assert t.status == "open" and t.open_qty == 65 and C.ctl(t)["backup_stop"]["qty"] == 65


def test_pause_removes_backups_and_stops_rules(db):
    b = broker()
    b.add()
    sync(db, b)
    t = trade(db)
    run(C.set_managed(db, b, t.id, False))
    assert not b.active_stops()
    b.ltp[PE] = 50.0
    tick(db, b)
    db.refresh(t)
    assert t.status == "open" and not b.sells()


# ── desk ──────────────────────────────────────────────────────────────────

def test_desk_buy_limits_at_ask_and_pickup_uses_its_rules(db, monkeypatch):
    from index_options_fixtures import dhan_chain

    monkeypatch.setattr("backend.services.market_calendar.is_market_open", lambda *a, **k: True)
    b = broker(chain=dhan_chain(spot=26000.0, expiry="2026-12-08", now=NOW))
    sid = "258502"
    b.ltp[sid] = 120.0
    real_fill = b._fill

    def fill(kw, price):
        if (kw["security_id"], kw["product_type"]) not in b.book:
            b.add(sid=kw["security_id"], qty=0, avg=price, product=kw["product_type"])
        real_fill(kw, price)

    b._fill = fill
    out = run(C.desk_buy(db, b, index="NIFTY", side="PE", strike=25850, expiry="2026-12-08", lots=2,
                         product="INTRADAY", rules={"loss_cap": 2500}))
    assert out["filled"] == 130
    buy = [c[1] for c in b.calls if c[0] == "order" and c[1]["transaction_type"] == "BUY"][0]
    assert buy["order_type"] == "LIMIT" and buy["quantity"] == 130
    t = trade(db)
    assert t.setup_type == "DESK" and C.rules_of(t).loss_cap == 2500


# ── streams ───────────────────────────────────────────────────────────────

def test_feed_packet_parse_and_order_feed_wakes():
    pkt = bytes([2]) + struct.pack("<h", 16) + bytes([2]) + struct.pack("<i", 42757) + struct.pack("<f", 101.5) \
        + struct.pack("<i", 0)
    assert streams.parse_packet(pkt) == [("NSE_FNO", "42757", 101.5)]
    idx = bytes([2]) + struct.pack("<h", 16) + bytes([0]) + struct.pack("<i", 13) + struct.pack("<f", 26001.25) \
        + struct.pack("<i", 0)
    assert streams.parse_packet(idx)[0][:2] == ("IDX_I", "13")
    feed = streams.OrderFeed()
    woke = []
    feed.on_fill = woke.append
    feed.handle(json.dumps({"Type": "order_alert", "Data": {"OrderNo": "1", "Status": "Traded", "SecurityId": PE}}))
    feed.handle(json.dumps({"Type": "order_alert", "Data": {"OrderNo": "2", "Status": "Pending"}}))
    assert len(woke) == 1 and len(feed.events) == 2


# ── API ───────────────────────────────────────────────────────────────────

def test_api_positions_status_and_rules(db, SessionLocal, monkeypatch):
    from backend.api import index_options as api

    b = broker()
    b.add()
    monkeypatch.setattr(api, "_client", lambda: b)
    sync(db, b)
    http = make_app(SessionLocal, api.router)
    res = http.get("/api/index-options/positions").json()
    assert len(res["open"]) == 1 and res["open"][0]["ltp"] == 100.0
    tid = res["open"][0]["id"]
    r = http.post(f"/api/index-options/positions/{tid}/rules", json={"trail_start": 3000}).json()
    assert r["position"]["rules"]["trail_start"] == 3000
    st = http.get("/api/index-options/status").json()
    assert st["enabled"] and st["funds"]["available"] == 84200.0 and st["indices"]["NIFTY"] == 26000.0
    j = http.get("/api/index-options/journal").json()
    assert j["summary"]["n"] == 0


def test_price_tick_for_a_held_option_triggers_the_rule_check(monkeypatch):
    evt = asyncio.Event()
    monkeypatch.setattr(C, "_price_evt", evt)
    monkeypatch.setattr(C, "_watch", {("NSE_FNO", PE)})
    m = streams.MarketFeed()
    m.on_prices("index", C.on_prices)
    m._notify({("NSE_EQ", "501")})                    # someone else's stock: no check
    assert not evt.is_set()
    m._notify({("NSE_FNO", PE), ("IDX_I", "13")})
    assert evt.is_set()


# ── lock tiles ────────────────────────────────────────────────────────────

def test_manual_lock_then_step_lock_rises_from_it():
    r = Rules(trail_start=2000, trail_lock=1000, trail_step=1000)
    st = State(peak_profit=6000, lock=5000, manual_lock=3000, manual_peak=6000)
    st.lock = 3000                                         # lowered by hand
    check_money(r, st, avg=100, qty=65, lot_size=65, ltp=100 + 6500 / 65)
    assert st.lock == 3000                                 # +500 since the manual lock: no step yet
    check_money(r, st, avg=100, qty=65, lot_size=65, ltp=100 + 7100 / 65)
    assert st.lock == 4000                                 # +1,100 since: one step up
    d = check_money(r, st, avg=100, qty=65, lot_size=65, ltp=100 + 3900 / 65)
    assert d.exit and "₹4,000" in d.reason


def test_lock_tiles_move_lock_loss_and_dhan_stop(db):
    b = broker()
    b.add(qty=130)
    sync(db, b)
    t = trade(db)
    b.ltp[PE] = 100 + 6000 / 130                           # +6,000 open
    tick(db, b)
    db.refresh(t)
    assert C.state_of(t).lock == 5000
    v = run(C.set_lock(db, b, t.id, 3000))["position"]      # lower: allowed, no confirmation
    assert v["lock"] == 3000
    assert v["backup"]["premium"]["trigger"] == pytest.approx(100 + 3000 / 130, abs=0.05)
    with pytest.raises(Exception) as e:
        run(C.set_lock(db, b, t.id, 7000))                 # above the open profit: would exit now
    assert "would exit now" in str(e.value.detail)
    v = run(C.set_lock(db, b, t.id, -2000))["position"]     # loss tile replaces per-lot / cap
    assert v["loss_limit"] == 2000 and v["rules"]["loss_per_lot"] == 0 and v["rules"]["loss_cap"] == 2000
    assert v["lock"] == 3000                               # profit lock untouched
    assert len(b.active_stops()) == 1
    b.ltp[PE] = 100 - 1000 / 130                           # −1,000 open
    C._rest_cache["at"] = 0.0
    from backend.services.index_options import broker as BR
    BR._quote_cache.clear()
    with pytest.raises(Exception):
        run(C.set_lock(db, b, t.id, -500))                 # loss already beyond: would exit now


def test_api_lock_endpoint(db, SessionLocal, monkeypatch):
    from backend.api import index_options as api

    b = broker()
    b.add()
    monkeypatch.setattr(api, "_client", lambda: b)
    sync(db, b)
    tid = trade(db).id
    http = make_app(SessionLocal, api.router)
    r = http.post(f"/api/index-options/positions/{tid}/lock", json={"amount": -1000})
    assert r.status_code == 200 and r.json()["position"]["loss_limit"] == 1000
    assert http.post(f"/api/index-options/positions/{tid}/lock", json={"amount": 0}).status_code == 400


# ── tighter lock on expiry day ────────────────────────────────────────────

def test_rules_for_expiry_day():
    r = Rules()
    e = r.for_day(True)
    assert (e.trail_start, e.trail_lock, e.trail_step) == (1000, 500, 500)
    assert r.for_day(False) is r and r.trail_start == 2000
    r.expiry_tight = False
    assert r.for_day(True).trail_start == 2000


def test_expiry_day_position_uses_the_tight_lock(db):
    b = broker()
    from datetime import date as _date, time as _time

    today = _date.today()
    now = datetime.combine(today, _time(10, 0, 20))
    b.add(qty=65, avg=100.0, expiry=today.isoformat())               # expires today
    b.add(sid="50002", qty=65, avg=100.0, strike=25900, expiry=(today + timedelta(days=7)).isoformat())
    b.ltp["50002"] = 100 + 1600 / 65
    sync(db, b, now=now)
    b.ltp[PE] = 100 + 1600 / 65                                      # +1,600 on both
    tick(db, b, now=now)
    rows = {t.security_id: t for t in db.query(T.Trade).filter(T.Trade.notes == C.NOTE)}
    assert C.state_of(rows[PE]).lock == 1000                          # 500 + one 500 step past 1,000
    assert C.state_of(rows["50002"]).lock is None                     # normal lock starts at 2,000
    v = C.trade_view(rows[PE])
    assert v["expiry_lock_active"] and not C.trade_view(rows["50002"])["expiry_lock_active"]
    out = run(C.update_rules(db, b, rows["50002"].id, {"expiry_tight": False, "expiry_trail_start": 800}))
    assert out["position"]["rules"]["expiry_tight"] is False and out["position"]["rules"]["expiry_trail_start"] == 800


# ── failed exits: pause, keep the Dhan backup, one alert ──────────────────

IP_ERR = '{"errorType":"Input_Exception","errorCode":"DH-905","errorMessage":"Invalid IP"}'


def _reject_orders(b, detail=IP_ERR):
    real = b.place_order

    async def place_order(**kw):
        if kw["transaction_type"] == "SELL" and kw["order_type"] in ("LIMIT", "MARKET") and b.rejecting:
            b.calls.append(("order", kw))
            return {"error": True, "detail": detail}
        return await real(**kw)

    b.rejecting = True
    b.place_order = place_order


def _exit_alerts():
    return [x for x in alerts.FEED if x["ref"].get("event") == "exit_failed"]


def test_blocked_orders_pause_retries_and_keep_the_dhan_backup(db):
    b = broker()
    b.add()
    sync(db, b)
    _reject_orders(b)
    b.ltp[PE] = 70.0
    tick(db, b)
    t = trade(db)
    c = C.ctl(t)
    assert t.status == "open" and c["exit_blocked"] and c["backup_level"].get("id")
    assert c["exit_retry_at"] == (NOW + timedelta(seconds=C.BLOCKED_RETRY_S)).isoformat()
    assert len(_exit_alerts()) == 1 and "Exit by hand in Dhan" in _exit_alerts()[0]["body"]
    acts = lambda: [x for x in b.calls if not (x[0] == "raw" and x[2] == "/marketfeed/ltp")]
    n = len(acts())
    for s in (1, 5, 30, 59):                       # held: no orders, no backup cancel/re-place
        tick(db, b, now=NOW + timedelta(seconds=s))
    assert len(acts()) == n
    alive = [a for a in b.alerts_book.values() if a["status"] == "ACTIVE"]
    assert len(alive) == 1
    tick(db, b, now=NOW + timedelta(seconds=61))   # tries again, but no second Telegram within 5 min
    db.refresh(t)
    assert len(b.sells()) > 2 and t.status == "open" and len(_exit_alerts()) == 1
    b.rejecting = False
    tick(db, b, now=NOW + timedelta(seconds=125))
    db.refresh(t)
    assert t.status == "closed" and t.exit_reason.startswith("loss stop")


def test_other_exit_errors_retry_after_ten_seconds(db):
    b = broker()
    b.add()
    sync(db, b)
    _reject_orders(b, detail="exchange busy")
    b.ltp[PE] = 70.0
    tick(db, b)
    c = C.ctl(trade(db))
    assert not c["exit_blocked"]
    assert c["exit_retry_at"] == (NOW + timedelta(seconds=C.RETRY_S)).isoformat()


def test_your_exit_button_ignores_the_pause(db):
    b = broker()
    b.add()
    sync(db, b)
    _reject_orders(b)
    b.ltp[PE] = 70.0
    tick(db, b)
    t = trade(db)
    b.rejecting = False
    run(C.exit_now(db, b, t.id))
    db.refresh(t)
    assert t.status == "closed" and t.exit_reason == "manual exit"


def test_failed_level_exit_keeps_retrying_without_a_new_candle(db):
    b = broker()
    b.add()
    sync(db, b)
    t = trade(db)
    level = C.rules_of(t).level
    last = b.candles.iloc[-1:].copy()
    last["timestamp"] = datetime(2026, 11, 30, 9, 45)
    last["close"] = level + 5
    b.candles = pd.concat([b.candles, last], ignore_index=True)
    _reject_orders(b, detail="exchange busy")
    tick(db, b, now=datetime(2026, 11, 30, 10, 0, 9))
    db.refresh(t)
    assert t.status == "open" and "15-min close" in C.ctl(t)["pending_exit"]
    b.rejecting = False
    tick(db, b, now=datetime(2026, 11, 30, 10, 0, 25))   # same candle, after the 10 s pause
    db.refresh(t)
    assert t.status == "closed" and "15-min close" in t.exit_reason
