"""Telegram output for swing: the end-of-day digest and intraday breakout alerts."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from html import escape

from sqlalchemy.orm import Session

from backend.models.tables import SwingSetup

logger = logging.getLogger(__name__)

_alerted: dict[str, set] = {}     # day -> {setup_id} alerted already


def _fmt(x) -> str:
    return f"₹{x:,.2f}" if isinstance(x, (int, float)) else "—"


def build_digest(picks: list[SwingSetup], summary: dict, advice: list[dict], *, title: str | None = None) -> str:
    reg = summary.get("regime") or {}
    label = (reg.get("label") or "?").upper()
    icon = {"UPTREND": "🟢", "CAUTION": "🟡", "DOWNTREND": "🔴"}.get(label, "⚪")
    b = reg.get("breadth") or {}
    lines = [f"<b>{escape(title or 'Swing setups')} — {summary.get('as_of')}</b>",
             f"{icon} Market: <b>{label}</b> (score {reg.get('score')}) · {b.get('above50_pct', '?')}% above 50-DMA"]
    if not picks:
        lines.append("\nNo top picks today. " + ("Downtrend: protect capital, cash is a position."
                                                  if label == "DOWNTREND" else "Nothing met the A-grade bar."))
    for i, r in enumerate(picks, 1):
        lines.append(f"\n{i}. <b>{escape(r.symbol)}</b> · {r.setup_type} · {r.tier} {r.score:.0f} · {r.status}"
                     f"\n   Buy above {_fmt(r.entry)} · SL {_fmt(r.stop)} ({r.risk_pct:.1f}%) · T1 {_fmt(r.target1)} · T2 {_fmt(r.target2)}"
                     + (f"\n   {escape(r.sector)} · RS {r.rs_rating}" if r.sector else f"\n   RS {r.rs_rating}"))
    acts = [(a["symbol"], x) for a in advice for x in a.get("actions", []) if x["severity"] in ("high", "medium")]
    if acts:
        lines.append("\n<b>Open trades</b>")
        for sym, x in acts[:10]:
            lines.append(f"• {escape(sym)}: {escape(x['reason'])}")
    s = summary.get("setups") or {}
    lines.append(f"\nScanned {summary.get('scanned')} stocks · VCP {s.get('VCP', 0)} · Flag {s.get('FLAG', 0)} · IPO {s.get('IPO', 0)}")
    return "\n".join(lines)


# ── weekly digest + weekday action alerts ────────────────────────────────

def cancelled_picks(db: Session, since: datetime) -> list[SwingSetup]:
    """Top picks (current or frozen) that were invalidated / expired by the latest scan."""
    return (db.query(SwingSetup)
            .filter(SwingSetup.active.is_(False), SwingSetup.status.in_(["invalidated", "expired"]),
                    SwingSetup.updated_at >= since)
            .filter((SwingSetup.top_pick.is_(True)) | (SwingSetup.plan_top_pick.is_(True))).all())


def build_action_alert(advice: list[dict], cancelled: list[SwingSetup], pending: dict, as_of: str) -> str | None:
    """
    Weekday evening message: only what needs doing. High-severity trade actions are already sent one by one
    by manage_eod, so this lists the medium ones plus top picks whose idea is dead (with a reminder to
    cancel a pending entry order on that stock). None when there is nothing to do.
    """
    lines = []
    acts = [(a["symbol"], x) for a in advice for x in a.get("actions", []) if x.get("severity") == "medium"]
    if acts:
        lines.append("<b>Open trades</b>")
        lines += [f"• {escape(sym)}: {escape(x['reason'])}" for sym, x in acts[:10]]
    if cancelled:
        lines.append("<b>Ideas cancelled</b>")
        for r in cancelled[:10]:
            why = "closed below the stop" if r.status == "invalidated" else "setup expired"
            extra = " · <b>cancel your pending buy order</b>" if r.security_id in pending else ""
            lines.append(f"• {escape(r.symbol)} {r.setup_type}: {why}{extra}")
    if not lines:
        return None
    return f"<b>Swing · action needed · {as_of}</b>\n" + "\n".join(lines)


def _stored_advice(db: Session) -> list[dict]:
    """Latest end-of-day advice saved on each open / pending swing trade (no new advice is computed)."""
    import json

    from backend.models.tables import Trade

    out = []
    for t in db.query(Trade).filter(Trade.trade_type == "swing", Trade.status.in_(["open", "pending"])).all():
        try:
            adv = json.loads(t.advice or "{}")
        except ValueError:
            adv = {}
        out.append({"trade_id": t.id, "symbol": t.symbol, "actions": adv.get("actions") or []})
    return out


async def send_after_scan(db: Session, summary: dict, advice: list[dict], *, today: date | None = None) -> dict:
    """Called after the evening scan: the full digest (daily mode) or the action-only message (weekly mode)."""
    from backend.models.tables import Trade
    from backend.services.swing.settings import get_settings
    from backend.services.telegram_notifier import send_telegram_message, telegram_is_configured

    if get_settings().get("digest_mode") == "daily":
        return await send_swing_digest(db, summary, advice)
    if not telegram_is_configured():
        return {"ok": False, "reason": "telegram_not_configured"}
    since = datetime.utcnow() - timedelta(hours=20)
    pending = {t.security_id for t in db.query(Trade).filter(Trade.trade_type == "swing",
                                                              Trade.status == "pending").all()}
    text = build_action_alert(advice, cancelled_picks(db, since), pending,
                              summary.get("as_of") or (today or date.today()).isoformat())
    if text is None:
        return {"ok": True, "sent": False, "reason": "nothing to act on"}
    return await send_telegram_message(text)


async def send_weekly_digest(db: Session) -> dict:
    """Saturday morning: the full digest from the last scan and the advice stored on open trades."""
    from backend.services.swing.engine import load_last_run

    summary = load_last_run()
    if not summary.get("ok"):
        return {"ok": False, "reason": "no successful scan yet"}
    return await send_swing_digest(db, summary, _stored_advice(db), title="Swing · weekly review")


async def send_swing_digest(db: Session, summary: dict, advice: list[dict], *, title: str | None = None) -> dict:
    from backend.services.telegram_notifier import send_telegram_message, telegram_is_configured

    if not telegram_is_configured():
        return {"ok": False, "reason": "telegram_not_configured"}
    picks = (db.query(SwingSetup).filter(SwingSetup.active.is_(True), SwingSetup.top_pick.is_(True))
             .order_by(SwingSetup.score.desc()).all())
    return await send_telegram_message(build_digest(picks, summary, advice, title=title))


def watch_rows(db: Session) -> list[SwingSetup]:
    """Setups whose breakout through the entry is alerted: top picks and A-grade ready setups."""
    return (db.query(SwingSetup).filter(SwingSetup.active.is_(True), SwingSetup.dismissed.isnot(True),
                                        SwingSetup.status.in_(["ready", "triggered"]))
            .filter((SwingSetup.top_pick.is_(True)) | (SwingSetup.tier.in_(["A+", "A"]))).all())


async def watch_triggers(db: Session, client, prices: dict | None = None) -> list[str]:
    """
    Alert once per day when a top pick / A-grade ready setup trades through its entry. `prices` (live
    stream ticks) is used when given; otherwise prices come from one REST quote call.
    """
    from backend.services.swing.trades import live_prices
    from backend.services.swing.trades import _alert

    rows = watch_rows(db)
    if not rows:
        return []
    key = date.today().isoformat()
    done = _alerted.setdefault(key, set())
    for k in list(_alerted):
        if k != key:
            _alerted.pop(k)
    if prices is None:
        prices = await live_prices(client, [r.security_id for r in rows])
    hits = []
    for r in rows:
        ltp = prices.get(r.security_id)
        if not ltp or r.id in done or ltp < r.entry:
            continue
        done.add(r.id)
        chase = (ltp / r.entry - 1) * 100
        note = "extended, do not chase" if chase > 4 else "within buy range"
        hits.append(r.symbol)
        await _alert(f"🚀 <b>{escape(r.symbol)}</b> {r.setup_type} breakout: LTP {_fmt(ltp)} through entry {_fmt(r.entry)} "
                     f"({chase:+.1f}%, {note}). SL {_fmt(r.stop)}. Confirm volume before buying.")
    return hits
