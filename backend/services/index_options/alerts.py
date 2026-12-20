"""
Alerts for the index trade controller.

Two channels:
  - in-app feed: a ring buffer the Trade desk polls (activity log, toasts)
  - Telegram: pickups, averaging warnings, lock changes, exits and failures; optional action buttons
"""

from __future__ import annotations

import itertools
import logging
from collections import deque
from datetime import datetime
from html import escape
from typing import Optional

from backend.services.index_options.settings import get_settings

logger = logging.getLogger(__name__)

FEED: deque = deque(maxlen=300)
_ids = itertools.count(1)


def push(kind: str, title: str, body: str, level: str = "info", ref: Optional[dict] = None) -> dict:
    item = {"id": next(_ids), "at": datetime.now().isoformat(timespec="seconds"), "kind": kind,
            "title": title, "body": body, "level": level, "ref": ref or {}}
    FEED.append(item)
    from backend.services.index_options import live

    live.publish("alert", item)
    return item


def feed_after(after_id: int = 0) -> list[dict]:
    return [x for x in FEED if x["id"] > after_id]


async def _telegram(text: str, keyboard: Optional[dict] = None) -> None:
    s = get_settings()
    if not s.get("telegram_alerts"):
        return
    from backend.services.telegram_notifier import send_telegram_message_ex, telegram_is_configured

    if not telegram_is_configured():
        return
    try:
        await send_telegram_message_ex(message=text, parse_mode="HTML", reply_markup=keyboard)
    except Exception as e:
        logger.warning("Telegram index alert failed: %s", e)


def keyboard(trade_id: int) -> Optional[dict]:
    if not get_settings().get("telegram_buttons"):
        return None
    return {"inline_keyboard": [[
        {"text": "Exit", "callback_data": f"idx:exit:{trade_id}"},
        {"text": "Stop to cost", "callback_data": f"idx:cost:{trade_id}"},
        {"text": "Book half", "callback_data": f"idx:half:{trade_id}"},
    ]]}


def _rs(x) -> str:
    return f"₹{x:,.0f}" if isinstance(x, (int, float)) else "—"


async def push_alert(kind: str, title: str, body: str, level: str = "info") -> dict:
    item = push(kind, title, body, level)
    await _telegram(f"<b>{escape(title)}</b>\n{escape(body)}")
    return item


TITLES = {
    "picked_up": "Now managing", "added": "Lots added (averaging)", "reduced": "Sold outside the controller",
    "partial": "Part booked", "closed": "Position closed", "lock_raised": "Profit lock raised",
    "exit_failed": "⚠️ Exit not done", "backup_failed": "⚠️ Dhan backup problem",
}
HIGH = {"added", "closed", "exit_failed", "backup_failed", "partial"}


def _rules_line(v: dict) -> str:
    r = v.get("rules") or {}
    parts = []
    if v.get("loss_limit"):
        parts.append(f"loss stop {_rs(v['loss_limit'])}")
    if r.get("trail_start"):
        parts.append(f"lock from {_rs(r['trail_start'])} profit")
    if r.get("level_on") and r.get("level"):
        parts.append(f"{v.get('index')} 15-min close {'above' if v.get('side') == 'PE' else 'below'} "
                     f"{r['level']:,.0f}")
    return " · ".join(parts)


async def controller_alert(t, event: str, detail: Optional[dict] = None, view: Optional[dict] = None) -> dict:
    d, v = detail or {}, view or {}
    title = f"{TITLES.get(event, event)} · {t.symbol}"
    if event == "picked_up":
        product = "Intraday" if v.get("product") == "INTRADAY" else "Normal (NRML)"
        body = (f"{v.get('qty')} qty at {_rs(v.get('avg'))} ({product}, from "
                f"{'the desk' if v.get('source') == 'DESK' else 'the Dhan app'}). {_rules_line(v)}")
        if (v.get("rules") or {}).get("level_reason"):
            body += f"\nLevel: {v['rules']['level_reason']}"
    elif event == "added":
        body = (f"Average {_rs(d.get('old_avg'))} → {_rs(d.get('avg'))}, {d.get('qty')} qty. "
                f"Loss stop now {_rs(d.get('loss_limit'))}; Dhan backup stop "
                f"{_rs((v.get('backup') or {}).get('premium', {}).get('trigger'))}.")
    elif event == "lock_raised":
        body = f"Profit locked at {_rs(d.get('lock'))} (peak {_rs(d.get('peak'))})." if d.get("why") is None \
            else f"Stop moved to cost ({d.get('why')})."
    elif event == "closed":
        body = f"{d.get('reason')} · P&L {_rs(d.get('pnl'))}"
    elif event == "partial":
        body = f"Sold {d.get('qty')} at {_rs(d.get('price'))} ({d.get('reason')}); {v.get('qty')} still open."
    else:
        body = str(d.get("detail") or d.get("reason") or "")
    level = "high" if event in HIGH else "info"
    item = push("position", title, body, level, {"trade_id": t.id, "event": event})
    kb = keyboard(t.id) if event in ("picked_up", "added", "lock_raised") and t.status == "open" else None
    await _telegram(f"<b>{escape(title)}</b>\n{escape(body)}", kb)
    return item
