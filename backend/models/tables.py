from datetime import datetime, date

from sqlalchemy import (
    Column,
    Integer,
    String,
    Float,
    Date,
    DateTime,
    Text,
    ForeignKey,
    Boolean,
    Index,
)
from sqlalchemy.orm import relationship

from backend.models.database import Base


class Instrument(Base):
    __tablename__ = "instruments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    security_id = Column(String(20), unique=True, nullable=False, index=True)
    exchange = Column(String(10), nullable=False)
    segment = Column(String(5), nullable=False)
    symbol = Column(String(50), nullable=False, index=True)
    trading_symbol = Column(String(30), index=True)
    display_name = Column(String(100))
    instrument_type = Column(String(30))
    lot_size = Column(Integer, default=1)
    isin = Column(String(20))
    is_fno = Column(Boolean, default=False, index=True)
    sector = Column(String(50))
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        Index("idx_instrument_segment_symbol", "segment", "symbol"),
    )


class Watchlist(Base):
    __tablename__ = "watchlists"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False, unique=True)
    section = Column(String(10), nullable=False)  # "swing" or "fno"
    created_at = Column(DateTime, default=datetime.utcnow)

    items = relationship("WatchlistItem", back_populates="watchlist", cascade="all, delete-orphan")


class WatchlistItem(Base):
    __tablename__ = "watchlist_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    watchlist_id = Column(Integer, ForeignKey("watchlists.id"), nullable=False)
    security_id = Column(String(20), nullable=False)
    symbol = Column(String(50), nullable=False)
    added_manually = Column(Boolean, default=True)
    added_at = Column(DateTime, default=datetime.utcnow)

    watchlist = relationship("Watchlist", back_populates="items")

    __table_args__ = (
        Index("idx_watchlist_security", "watchlist_id", "security_id", unique=True),
    )


class Signal(Base):
    __tablename__ = "signals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    security_id = Column(String(20), nullable=False, index=True)
    symbol = Column(String(50), nullable=False)
    section = Column(String(10), nullable=False)  # "swing" or "fno"
    signal_type = Column(String(20), nullable=False)  # "consolidation" or "explosion"
    occurrence_number = Column(Integer, default=1)
    first_detected_date = Column(Date, nullable=False, default=date.today)
    last_updated_date = Column(Date, nullable=False, default=date.today)
    current_score = Column(Float, default=0.0)
    peak_score = Column(Float, default=0.0)
    trend_score = Column(Float)
    consol_score = Column(Float)
    breakout_score = Column(Float)
    status = Column(String(20), default="active", index=True)  # active / exploded / invalidated / dismissed
    invalidation_reason = Column(String(200))
    sector = Column(String(50))
    close_price_at_detection = Column(Float)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    # Trade tracking fields for index trading
    is_tracked = Column(Boolean, default=False)
    track_status = Column(String(20), default="NONE")  # NONE, HOLD, EARLY-EXIT, SL-HIT, TARGET-HIT
    track_status_reason = Column(String(200))
    track_entry_price = Column(Float)
    track_target_price = Column(Float)
    track_sl_price = Column(Float)
    track_current_price = Column(Float)
    track_last_updated = Column(DateTime)
    track_option_security_id = Column(String(30))
    track_expiry = Column(String(20))
    track_direction = Column(String(5))
    track_entry_oi = Column(Float)
    track_entry_volume = Column(Float)
    track_entry_spot = Column(Float)
    track_support = Column(Float)
    track_resistance = Column(Float)

    history = relationship("SignalHistory", back_populates="signal", cascade="all, delete-orphan")
    trades = relationship("Trade", back_populates="signal")

    __table_args__ = (
        Index("idx_signal_status_section", "status", "section"),
        Index("idx_signal_security_status", "security_id", "status"),
    )


class SignalHistory(Base):
    __tablename__ = "signal_history"

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(Integer, ForeignKey("signals.id"), nullable=False)
    date = Column(Date, nullable=False)
    close_price = Column(Float)
    bb_width = Column(Float)
    bb_percentile = Column(Float)
    atr = Column(Float)
    atr_ratio = Column(Float)
    price_range_ratio = Column(Float)
    volume = Column(Float)
    volume_ratio = Column(Float)
    combined_score = Column(Float)

    signal = relationship("Signal", back_populates="history")

    __table_args__ = (
        Index("idx_signal_history_date", "signal_id", "date", unique=True),
    )


class SectorScore(Base):
    __tablename__ = "sector_scores"

    id = Column(Integer, primary_key=True, autoincrement=True)
    sector_name = Column(String(50), nullable=False)
    date = Column(Date, nullable=False)
    relative_strength = Column(Float)
    daily_rs = Column(Float)
    weekly_rs = Column(Float)
    monthly_rs = Column(Float)
    price_action_score = Column(Float)
    combined_score = Column(Float)
    is_above_20ema = Column(Boolean)
    is_above_50ema = Column(Boolean)
    is_making_higher_highs = Column(Boolean)
    is_making_higher_lows = Column(Boolean)
    is_ema_aligned = Column(Boolean)

    __table_args__ = (
        Index("idx_sector_date", "sector_name", "date", unique=True),
    )


class MarketDirectionPrediction(Base):
    __tablename__ = "market_direction_predictions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    target_date = Column(Date, nullable=False, index=True)
    horizon = Column(String(20), nullable=False, index=True)  # today | tomorrow
    generated_at = Column(DateTime, default=datetime.utcnow, index=True)

    market_bias = Column(String(40), nullable=False)
    confidence = Column(Float, default=0.0)
    score = Column(Float, default=0.0)
    bullish_prob = Column(Float, default=0.0)
    sideways_prob = Column(Float, default=0.0)
    bearish_prob = Column(Float, default=0.0)
    details_json = Column(Text)

    actual_bias = Column(String(40))
    actual_score = Column(Float)
    hit = Column(Boolean)
    evaluated_at = Column(DateTime)

    __table_args__ = (
        Index("idx_md_target_horizon", "target_date", "horizon"),
    )


class Trade(Base):
    __tablename__ = "trades"

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(Integer, ForeignKey("signals.id"), nullable=True)
    security_id = Column(String(20), nullable=False)
    symbol = Column(String(50), nullable=False)
    trade_type = Column(String(10), nullable=False)  # "swing" or "option"

    # Option-specific fields
    strike_price = Column(Float)
    expiry_date = Column(Date)
    option_type = Column(String(5))  # "CE" or "PE"
    premium = Column(Float)
    lot_size = Column(Integer)

    # Trade details
    entry_price = Column(Float)
    exit_price = Column(Float)
    sl_price = Column(Float)
    target_price = Column(Float)
    quantity = Column(Integer)
    entry_date = Column(Date)
    exit_date = Column(Date)

    # Calculated
    pnl = Column(Float)
    pnl_percentage = Column(Float)
    risk_reward_ratio = Column(Float)
    days_held = Column(Integer)

    status = Column(String(20), default="open")  # open / closed / sl_hit / target_hit / cancelled
    notes = Column(Text)

    # Dhan order IDs for lifecycle management
    buy_order_id = Column(String(30))
    sl_order_id = Column(String(30))
    target_order_id = Column(String(30))

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Swing (cash equity) trades
    setup_id = Column(Integer, ForeignKey("swing_setups.id"), nullable=True, index=True)
    setup_type = Column(String(10))          # VCP / FLAG / IPO / MANUAL
    entry_mode = Column(String(10))          # gtt (buy-stop) / limit / paper
    initial_sl = Column(Float)
    t1_price = Column(Float)
    t1_done = Column(Boolean, default=False)
    peak_price = Column(Float)
    exit_reason = Column(String(60))
    advice = Column(Text)                    # JSON: latest management advice
    protection_note = Column(String(200))

    # Index options engine trades (horizon is set only for these)
    horizon = Column(String(12))             # intraday / positional
    stage = Column(String(16))               # pending_fill / active / runner / closed
    t2_price = Column(Float)
    t1_qty = Column(Integer)
    open_qty = Column(Integer)
    spot_entry = Column(Float)
    spot_sl = Column(Float)
    entry_at = Column(DateTime)
    exit_at = Column(DateTime)
    index_setup_id = Column(Integer, ForeignKey("index_setups.id"), nullable=True, index=True)

    signal = relationship("Signal", back_populates="trades")


class SwingSetup(Base):
    """One lifecycle of a swing setup (VCP / FLAG / IPO) on one stock, plus its forward-tested outcome."""

    __tablename__ = "swing_setups"

    id = Column(Integer, primary_key=True, autoincrement=True)
    security_id = Column(String(20), nullable=False, index=True)
    symbol = Column(String(50), nullable=False)
    name = Column(String(120))
    setup_type = Column(String(10), nullable=False)       # VCP / FLAG / IPO
    status = Column(String(16), nullable=False)           # forming / ready / triggered / extended / invalidated / expired
    active = Column(Boolean, default=True, nullable=False)
    tier = Column(String(3))                              # A+ / A / B / C
    score = Column(Float, default=0.0)
    components = Column(Text)                             # JSON score breakdown
    reasons = Column(Text)                                # JSON list
    warnings = Column(Text)                               # JSON list
    detail = Column(Text)                                 # JSON: levels, metrics, smc, chart
    sector = Column(String(50))
    sector_rank = Column(Integer)
    rs_rating = Column(Integer)
    regime = Column(String(12))
    close = Column(Float)
    entry = Column(Float)
    stop = Column(Float)
    target1 = Column(Float)
    target2 = Column(Float)
    risk_pct = Column(Float)
    top_pick = Column(Boolean, default=False)
    dismissed = Column(Boolean, default=False)
    first_seen = Column(Date, nullable=False)
    last_seen = Column(Date, nullable=False)

    # Frozen plan at the moment it was first suggested (ready/triggered) -> accuracy tracking
    suggested_on = Column(Date, index=True)
    plan_entry = Column(Float)
    plan_stop = Column(Float)
    plan_t1 = Column(Float)
    plan_t2 = Column(Float)
    plan_score = Column(Float)
    plan_tier = Column(String(3))
    plan_regime = Column(String(12))
    plan_top_pick = Column(Boolean, default=False)
    eval_status = Column(String(16), index=True)          # pending/no_trigger/invalidated/open/win/loss/breakeven/timeout
    triggered_on = Column(Date)
    fill_price = Column(Float)
    exit_on = Column(Date)
    exit_price = Column(Float)
    result_r = Column(Float)
    mfe_r = Column(Float)
    mae_r = Column(Float)
    days_held = Column(Integer)
    t1_hit = Column(Boolean, default=False)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        Index("idx_swing_active", "active", "setup_type"),
        Index("idx_swing_sec_type", "security_id", "setup_type", "active"),
    )


class IndexSetup(Base):
    """One index option setup (Nifty first): plan at detection, alert state, forward-tested outcome."""

    __tablename__ = "index_setups"

    id = Column(Integer, primary_key=True, autoincrement=True)
    underlying = Column(String(10), nullable=False)              # nifty / sensex
    horizon = Column(String(12), nullable=False)                 # intraday / positional
    session = Column(Date, nullable=False, index=True)
    setup_type = Column(String(10), nullable=False)              # ORB / VWAP_PB / BRK_RT / TRAP / D_PB / D_BRK
    direction = Column(String(2), nullable=False)                # CE / PE
    status = Column(String(12), nullable=False)                  # forming / trigger / taken / expired / invalidated
    active = Column(Boolean, default=True, nullable=False)
    dedupe_key = Column(String(80), nullable=False, unique=True, index=True)
    bar_time = Column(String(20))
    detected_at = Column(DateTime)
    triggered_at = Column(DateTime)
    trigger = Column(Float)
    level = Column(Float)
    spot_sl = Column(Float)
    spot_t1 = Column(Float)
    spot_t2 = Column(Float)
    score = Column(Float)
    day_type = Column(String(12))
    expiry_day = Column(Boolean)
    expiry = Column(Date)
    strike = Column(Float)
    option_security_id = Column(String(20))
    entry_premium = Column(Float)
    premium_sl = Column(Float)
    premium_t1 = Column(Float)
    premium_t2 = Column(Float)
    lot_size = Column(Integer)
    suggested_lots = Column(Integer)
    detail = Column(Text)                                        # JSON: reasons, strikes, plan, day, oi
    alerted = Column(String(12))                                 # "" / forming / trigger
    trade_id = Column(Integer)
    eval_status = Column(String(12), index=True)                 # pending / win / loss / breakeven / timeout / no_data
    result_r = Column(Float)
    mfe_r = Column(Float)
    mae_r = Column(Float)
    t1_hit = Column(Boolean)
    exit_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        Index("idx_index_setups_active", "active", "horizon"),
    )


class ValueCandidate(Base):
    __tablename__ = "value_candidates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    security_id = Column(String(20), index=True)
    symbol = Column(String(50), index=True)
    display_name = Column(String(120))
    exchange = Column(String(10))
    sector = Column(String(50))
    isin = Column(String(20))

    score = Column(Float, default=0.0)
    valuation_score = Column(Float)
    quality_score = Column(Float)
    growth_score = Column(Float)
    ownership_score = Column(Float)

    market_cap = Column(Float)
    pe = Column(Float)
    pb = Column(Float)
    roce = Column(Float)
    roe = Column(Float)
    debt_to_eq = Column(Float)
    operating_margin = Column(Float)
    revenue_growth = Column(Float)
    eps_growth = Column(Float)
    promoter_holding = Column(Float)

    source = Column(String(30), default="tapetide")
    source_id = Column(String(30))
    source_slug = Column(String(120))
    raw_data = Column(Text)

    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("idx_value_symbol_exchange", "symbol", "exchange", unique=True),
        Index("idx_value_score", "score"),
    )


class AppUser(Base):
    __tablename__ = "app_users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(64), unique=True, nullable=False, index=True)
    password_hash = Column(String(256), nullable=False)
    role = Column(String(20), nullable=False, default="readonly")  # admin | readonly
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AppSession(Base):
    __tablename__ = "app_sessions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    token = Column(String(128), unique=True, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("app_users.id"), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("AppUser")
