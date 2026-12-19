"""Swing Telegram schedule: weekday action-only messages, Saturday full digest, daily mode."""

import asyncio
import json
from datetime import date, datetime

import pytest

import backend.config as config_mod
import backend.models.tables as T
from backend.services.swing import notify
from backend.services.swing.settings import get_settings, save_settings


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setattr(config_mod, "DATA_DIR", d)
    return d


@pytest.fixture
def sent(monkeypatch):
    out = []

    async def send(text, **kw):
        out.append(text)
        return {"ok": True}

    import backend.services.telegram_notifier as tn

    monkeypatch.setattr(tn, "telegram_is_configured", lambda: True)
    monkeypatch.setattr(tn, "send_telegram_message", send)
    return out


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _setup(db, sym, *, status="ready", active=True, top=False, plan_top=False, sid=None):
    r = T.SwingSetup(security_id=sid or sym, symbol=sym, setup_type="FLAG", status=status, active=active, tier="A",
                     top_pick=top, plan_top_pick=plan_top, entry=100.0, stop=95.0, target1=110.0, target2=115.0,
                     risk_pct=5.0, score=80.0, first_seen=date.today(), last_seen=date.today(),
                     updated_at=datetime.utcnow())
    db.add(r)
    db.commit()
    return r


def test_digest_mode_setting():
    assert get_settings()["digest_mode"] == "weekly"
    assert save_settings({"digest_mode": "Daily"})["digest_mode"] == "daily"
    with pytest.raises(ValueError):
        save_settings({"digest_mode": "hourly"})


def test_action_alert_lists_only_what_needs_doing(db):
    dead = _setup(db, "DEADCO", status="invalidated", active=False, plan_top=True, sid="11")
    advice = [{"symbol": "OPENCO", "actions": [
        {"severity": "medium", "reason": "Move stop to breakeven (+1.5R)"},
        {"severity": "high", "reason": "Exit: failed breakout"},          # already sent on its own
        {"severity": "info", "reason": "Holding fine"}]}]
    text = notify.build_action_alert(advice, [dead], {"11"}, "2026-12-14")
    assert "Move stop to breakeven" in text and "failed breakout" not in text and "Holding fine" not in text
    assert "DEADCO" in text and "cancel your pending buy order" in text
    assert notify.build_action_alert([{"symbol": "X", "actions": [{"severity": "info", "reason": "ok"}]}],
                                     [], {}, "2026-12-14") is None


def test_weekly_mode_weekday_sends_nothing_when_quiet(db, sent):
    _setup(db, "LIVEPICK", top=True)
    res = run(notify.send_after_scan(db, {"ok": True, "as_of": "2026-12-14"}, []))
    assert res.get("sent") is False and sent == []


def test_weekly_mode_weekday_sends_cancelled_pick(db, sent):
    _setup(db, "GONE", status="expired", active=False, top=True)
    _setup(db, "OLDGONE", status="expired", active=False, top=False)       # never a pick: not listed
    run(notify.send_after_scan(db, {"ok": True, "as_of": "2026-12-14"}, []))
    assert len(sent) == 1 and "GONE" in sent[0] and "OLDGONE" not in sent[0] and "setup expired" in sent[0]


def test_daily_mode_sends_the_full_digest(db, sent):
    save_settings({"digest_mode": "daily"})
    _setup(db, "PICKCO", top=True)
    run(notify.send_after_scan(db, {"ok": True, "as_of": "2026-12-14", "regime": {"label": "uptrend"}}, []))
    assert len(sent) == 1 and "PICKCO" in sent[0] and "Swing setups" in sent[0]


def test_saturday_digest_uses_last_scan_and_stored_advice(db, sent, monkeypatch):
    from backend.services.swing import engine

    _setup(db, "PICKCO", top=True)
    db.add(T.Trade(security_id="9", symbol="HELD", trade_type="swing", status="open", entry_price=100,
                   sl_price=95, target_price=115, quantity=10,
                   advice=json.dumps({"actions": [{"severity": "medium", "reason": "Trail stop to 104"}]})))
    db.commit()
    monkeypatch.setattr(engine, "load_last_run", lambda: {"ok": True, "as_of": "2026-12-12", "regime": {"label": "uptrend"}})
    run(notify.send_weekly_digest(db))
    assert len(sent) == 1
    assert "weekly review" in sent[0] and "PICKCO" in sent[0] and "HELD" in sent[0] and "Trail stop to 104" in sent[0]
