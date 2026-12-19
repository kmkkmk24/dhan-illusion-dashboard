"""Synthetic NIFTY data and a fake Dhan client for the index options engine tests."""

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from backend.services.index_options import greeks as G

R = 0.065
SESSION = date(2026, 11, 30)           # Monday
PREV = date(2026, 11, 27)              # Friday
EXPIRIES = ["2026-12-01", "2026-12-08", "2026-12-29"]


def daily_frame(n=260, end=PREV, base=23500.0, seed=3):
    days = pd.bdate_range(end=end, periods=n)
    rng = np.random.default_rng(seed)
    close = base + np.cumsum(rng.normal(2, 60, n))
    close = close - close[-1] + 24000.0          # last close near the intraday fixtures
    return pd.DataFrame({"timestamp": days, "open": close - 15, "high": close + 90,
                         "low": close - 90, "close": close, "volume": 0})


def bar_rows(session: date, rows: list[tuple], start="09:15", volume=0):
    """rows: (open, high, low, close) per 5m bar."""
    t0 = datetime.combine(session, datetime.strptime(start, "%H:%M").time())
    return pd.DataFrame([{"timestamp": t0 + timedelta(minutes=5 * i), "open": o, "high": h, "low": lo,
                          "close": c, "volume": volume} for i, (o, h, lo, c) in enumerate(rows)])


def prev_session_bars(session=PREV, base=24000.0, n=75, seed=5):
    rng = np.random.default_rng(seed)
    c = base + np.cumsum(rng.normal(0, 8, n))
    o = np.r_[base, c[:-1]]
    return bar_rows(session, [(o[i], max(o[i], c[i]) + 6, min(o[i], c[i]) - 6, c[i]) for i in range(n)])


def orb_day_bars():
    """Prior session + a 15-minute range 23985-24035, then a strong breakout bar closing 24070."""
    today = bar_rows(SESSION, [
        (24000, 24030, 23990, 24020),
        (24020, 24035, 23985, 23995),
        (23995, 24025, 23988, 24015),
        (24018, 24074, 24016, 24070),
    ])
    return pd.concat([prev_session_bars(), today], ignore_index=True)


def dhan_chain(spot=24070.0, expiry="2026-12-01", now=datetime(2026, 11, 30, 9, 35), iv=0.13, step=50, n=12,
               oi=500000, spread=0.5, oi_overrides=None):
    t = G.years_to_expiry(now, expiry)
    oc = {}
    atm = round(spot / step) * step
    for i in range(-n, n + 1):
        k = atm + i * step
        row = {}
        for side in ("CE", "PE"):
            px = G.price(side, spot, k, t, R, iv)
            g = G.greeks(side, spot, k, t, R, iv)
            this_oi = (oi_overrides or {}).get((float(k), side), oi)
            row[side.lower()] = {
                "last_price": round(px, 2), "top_bid_price": round(max(0.05, px - spread / 2), 2),
                "top_ask_price": round(px + spread / 2, 2), "oi": this_oi, "previous_oi": int(this_oi * 0.9),
                "volume": 100000, "implied_volatility": iv * 100,
                "greeks": {"delta": g["delta"], "gamma": g["gamma"], "theta": g["theta"], "vega": g["vega"]},
                "security_id": f"{int(k)}{1 if side == 'CE' else 2}",
            }
        oc[f"{k:.6f}"] = row
    return {"data": {"last_price": spot, "oc": oc}, "status": "success"}


WALLS = {(24500.0, "CE"): 4_000_000, (23500.0, "PE"): 4_000_000}


class FakeClient:
    """Dhan stand-in: market data from attributes, broker calls recorded."""

    def __init__(self, *, bars=None, daily=None, chain=None, expiries=None, ltp=None, positions=None):
        self.bars = bars
        self.daily = daily
        self.chain = chain
        self.expiries = expiries or EXPIRIES
        self.ltp = dict(ltp or {})            # security_id -> price
        self.positions = positions            # list or None
        self.calls: list = []
        self.order_status = "TRADED"
        self.fail_gtt = False
        self.gtt_book: dict[str, str] = {}    # id -> status
        self.fill_price = None

    async def close(self):
        pass

    async def get_intraday_data(self, **kw):
        return None if self.bars is None else self.bars.copy()

    async def get_historical_daily_data(self, **kw):
        return None if self.daily is None else self.daily.copy()

    async def get_expiry_list(self, *a, **k):
        return list(self.expiries)

    async def get_option_chain(self, *a, **k):
        return self.chain

    async def get_market_quote_ltp(self, ids, seg):
        return {"data": {seg: {str(i): {"last_price": self.ltp[str(i)]} for i in ids if str(i) in self.ltp}}}

    async def get_positions(self):
        return self.positions

    async def place_order(self, **kw):
        self.calls.append(("order", kw))
        return {"orderId": f"O{len(self.calls)}"}

    async def get_order_by_id(self, oid):
        row = {"orderStatus": self.order_status, "filledQty": 0}
        if self.fill_price:
            row["averageTradedPrice"] = self.fill_price
        return [row]

    async def cancel_order(self, oid):
        self.calls.append(("cancel_order", oid))
        return {"orderId": oid}

    async def create_forever_order(self, **kw):
        self.calls.append(("gtt", kw))
        if self.fail_gtt:
            return {"error": True, "detail": "gtt boom"}
        oid = f"G{len(self.calls)}"
        self.gtt_book[oid] = "PENDING"
        return {"orderId": oid}

    async def cancel_forever_order(self, oid):
        self.calls.append(("cancel_gtt", oid))
        if self.gtt_book.get(oid) != "PENDING":
            return {"error": True, "detail": "not pending"}
        self.gtt_book[oid] = "CANCELLED"
        return {"orderId": oid}

    async def get_forever_orders(self):
        return [{"orderId": k, "orderStatus": v} for k, v in self.gtt_book.items()]

    def kinds(self):
        return [c[0] for c in self.calls]
