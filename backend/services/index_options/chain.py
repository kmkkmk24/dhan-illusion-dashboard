"""
Parse a Dhan /optionchain response into typed quotes, fill IV/Greeks Dhan leaves blank, and read
the OI picture (PCR, writing walls, OI change, max pain) that confirms or vetoes a price setup.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from backend.services.index_options import greeks as G


@dataclass
class OptionQuote:
    strike: float
    side: str                      # "CE" | "PE"
    ltp: float
    bid: float = 0.0
    ask: float = 0.0
    oi: int = 0
    prev_oi: int = 0
    volume: int = 0
    prev_close: float = 0.0
    iv: Optional[float] = None     # decimal
    delta: Optional[float] = None
    gamma: Optional[float] = None
    theta: Optional[float] = None  # INR per day
    vega: Optional[float] = None
    security_id: str = ""
    greeks_source: str = "dhan"    # "dhan" | "model"

    @property
    def mid(self) -> float:
        if self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2.0
        return self.ltp

    @property
    def spread(self) -> float:
        return max(0.0, self.ask - self.bid) if self.bid > 0 and self.ask > 0 else 0.0

    @property
    def spread_pct(self) -> Optional[float]:
        m = self.mid
        return (self.spread / m * 100.0) if (m > 0 and self.spread > 0) else None

    @property
    def oi_change(self) -> int:
        return self.oi - self.prev_oi if self.prev_oi else 0


@dataclass
class Chain:
    spot: float
    expiry: str
    rows: dict[float, dict[str, OptionQuote]] = field(default_factory=dict)

    def strikes(self) -> list[float]:
        return sorted(self.rows)

    def quotes(self, side: str) -> list[OptionQuote]:
        return [self.rows[k][side] for k in self.strikes() if side in self.rows[k]]

    def atm_strike(self) -> Optional[float]:
        ks = self.strikes()
        return min(ks, key=lambda k: abs(k - self.spot)) if ks else None

    def get(self, strike: float, side: str) -> Optional[OptionQuote]:
        return self.rows.get(float(strike), {}).get(side)


def _num(v, cast=float, default=0):
    try:
        return cast(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _quote(strike: float, side: str, d: dict) -> Optional[OptionQuote]:
    ltp = _num(d.get("last_price"))
    if ltp <= 0:
        return None
    g = d.get("greeks") or {}
    iv_pct = _num(d.get("implied_volatility"))
    delta = g.get("delta")
    return OptionQuote(
        strike=strike,
        side=side,
        ltp=ltp,
        bid=_num(d.get("top_bid_price")),
        ask=_num(d.get("top_ask_price")),
        oi=_num(d.get("oi"), int),
        prev_oi=_num(d.get("previous_oi"), int),
        volume=_num(d.get("volume"), int),
        prev_close=_num(d.get("previous_close_price")),
        iv=iv_pct / 100.0 if iv_pct > 0 else None,
        delta=float(delta) if delta not in (None, 0, 0.0) else None,
        gamma=_num(g.get("gamma")) or None,
        theta=_num(g.get("theta")) or None,
        vega=_num(g.get("vega")) or None,
        security_id=str(d.get("security_id") or ""),
    )


def parse_chain(raw: dict, expiry: str) -> Optional[Chain]:
    """Dhan response -> Chain. Accepts the full response or its `data` object."""
    data = raw.get("data", raw) if isinstance(raw, dict) else None
    if not isinstance(data, dict):
        return None
    oc = data.get("oc") or {}
    spot = _num(data.get("last_price"))
    if not oc or spot <= 0:
        return None
    chain = Chain(spot=spot, expiry=expiry)
    for strike_str, row in oc.items():
        strike = _num(strike_str)
        if strike <= 0 or not isinstance(row, dict):
            continue
        entry: dict[str, OptionQuote] = {}
        for key, side in (("ce", "CE"), ("pe", "PE")):
            q = _quote(strike, side, row.get(key) or {})
            if q:
                entry[side] = q
        if entry:
            chain.rows[strike] = entry
    return chain if chain.rows else None


def fill_greeks(chain: Chain, now: datetime, r: float) -> Chain:
    """Solve IV from mid where Dhan gave none, and compute any missing Greeks from the model."""
    t = G.years_to_expiry(now, chain.expiry)
    for row in chain.rows.values():
        for q in row.values():
            if q.iv is None:
                q.iv = G.implied_vol(q.side, q.mid, chain.spot, q.strike, t, r)
                q.greeks_source = "model"
            if q.iv is None:
                continue
            if None in (q.delta, q.gamma, q.theta, q.vega):
                g = G.greeks(q.side, chain.spot, q.strike, t, r, q.iv)
                q.delta = q.delta if q.delta is not None else g["delta"]
                q.gamma = q.gamma if q.gamma is not None else g["gamma"]
                q.theta = q.theta if q.theta is not None else g["theta"]
                q.vega = q.vega if q.vega is not None else g["vega"]
                q.greeks_source = "model"
    return chain


def atm_iv(chain: Chain) -> Optional[float]:
    """Average of ATM call and put IV: the market's current fear gauge for this expiry."""
    k = chain.atm_strike()
    if k is None:
        return None
    ivs = [q.iv for q in chain.rows[k].values() if q.iv]
    return sum(ivs) / len(ivs) if ivs else None


def max_pain(chain: Chain) -> Optional[float]:
    """Strike where option writers' payout at expiry is smallest (context only, not a signal)."""
    ks = chain.strikes()
    if not ks:
        return None
    best, best_pay = None, None
    for settle in ks:
        pay = 0.0
        for k in ks:
            ce, pe = chain.get(k, "CE"), chain.get(k, "PE")
            if ce:
                pay += max(0.0, settle - k) * ce.oi
            if pe:
                pay += max(0.0, k - settle) * pe.oi
        if best_pay is None or pay < best_pay:
            best, best_pay = settle, pay
    return best


def oi_profile(chain: Chain, window: int = 10) -> dict:
    """
    OI read around ATM (`window` strikes each side):
    - call wall: strike with the most call OI above spot (resistance where writers defend)
    - put wall: strike with the most put OI below spot (support)
    - fresh writing: biggest OI additions today on each side
    - PCR: total put OI / call OI in the window (>1.2 bullish tilt, <0.8 bearish tilt)
    """
    ks = chain.strikes()
    atm = chain.atm_strike()
    if atm is None:
        return {}
    i = ks.index(atm)
    near = ks[max(0, i - window): i + window + 1]
    ce = [chain.get(k, "CE") for k in near if chain.get(k, "CE")]
    pe = [chain.get(k, "PE") for k in near if chain.get(k, "PE")]
    ce_oi = sum(q.oi for q in ce)
    pe_oi = sum(q.oi for q in pe)
    above = [q for q in ce if q.strike >= chain.spot]
    below = [q for q in pe if q.strike <= chain.spot]
    call_wall = max(above, key=lambda q: q.oi).strike if above else None
    put_wall = max(below, key=lambda q: q.oi).strike if below else None
    call_add = max(ce, key=lambda q: q.oi_change) if ce else None
    put_add = max(pe, key=lambda q: q.oi_change) if pe else None
    pcr = round(pe_oi / ce_oi, 2) if ce_oi else None
    ce_chg = sum(q.oi_change for q in ce)
    pe_chg = sum(q.oi_change for q in pe)
    tilt = "neutral"
    if pcr is not None:
        tilt = "bullish" if pcr >= 1.2 else "bearish" if pcr <= 0.8 else "neutral"
    return {
        "atm": atm,
        "pcr": pcr,
        "tilt": tilt,
        "call_wall": call_wall,
        "put_wall": put_wall,
        "max_call_writing": call_add.strike if call_add and call_add.oi_change > 0 else None,
        "max_put_writing": put_add.strike if put_add and put_add.oi_change > 0 else None,
        "call_oi_change": ce_chg,
        "put_oi_change": pe_chg,
        "max_pain": max_pain(chain),
        "atm_iv": round(atm_iv(chain) * 100, 2) if atm_iv(chain) else None,
    }


def buildup(price_change: float, oi_change: float) -> str:
    """Futures (or option) positioning from price and OI change over the same period."""
    if oi_change > 0:
        return "long_buildup" if price_change > 0 else "short_buildup" if price_change < 0 else "neutral"
    if oi_change < 0:
        return "short_covering" if price_change > 0 else "long_unwinding" if price_change < 0 else "neutral"
    return "neutral"
