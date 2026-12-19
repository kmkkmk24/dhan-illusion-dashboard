"""
Auto-scan scheduler for F&O directional scanner.

Schedule:
  - Every 30 minutes during market hours (9:45, 10:15, ..., 3:15)
  - Once at 4:00 PM post-market
  - Daily sector analysis report at 4:10 PM
  - Weekdays only (Mon-Fri)
  - Skips NSE holidays (market.holidays in config.yaml; see market_calendar.py)
"""

import asyncio
import logging
from datetime import date, datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

logger = logging.getLogger(__name__)


_scheduler: AsyncIOScheduler | None = None
_last_scan_result: dict = {}
_last_scan_time: datetime | None = None
_last_sector_report_time: datetime | None = None
_last_sector_report_result: dict = {}


def is_market_day() -> bool:
    """Trading day in IST (weekends + market.holidays from config)."""
    from backend.services.market_calendar import is_trading_day

    return is_trading_day()


async def _refresh_dhan_token():
    """Validate the Dhan token and renew it only if needed (single service)."""
    from backend.services.token_manager import ensure_valid_token

    result = await ensure_valid_token()
    logger.info("Token check: %s", {k: v for k, v in result.items() if k != "message"})


async def _verify_market_calendar():
    """Startup self-check: holidays vs the sessions NIFTY actually traded (logs an error on mismatch).
    A wrong holiday makes order flows send AMOs on live days and skips protection jobs."""
    from backend.services.market_calendar import verify_with_dhan

    try:
        await verify_with_dhan()
    except Exception as e:
        logger.warning("Market calendar self-check skipped: %s", e)


async def _run_scheduled_fno_scan():
    """Execute the F&O scan (revalidate + discover) as a background job."""
    global _last_scan_result, _last_scan_time

    if not is_market_day():
        logger.info("Skipping scheduled scan — not a market day")
        return

    logger.info("=== Scheduled F&O scan starting ===")

    from backend.models.database import get_session_factory
    from backend.models.tables import SectorScore
    from backend.services.fno_scanner import FnoScanner
    from backend.services.sector_analyzer import SectorAnalyzer
    from backend.services import instrument_manager
    from backend.config import get_config

    session_factory = get_session_factory()
    db = session_factory()

    try:
        scanner = FnoScanner(db)
        reval = await scanner.revalidate_signals("fno")
        logger.info(f"Revalidation: {reval['revalidated']} checked, "
                     f"{reval['invalidated']} invalidated")

        latest_date = db.query(SectorScore.date).order_by(SectorScore.date.desc()).first()
        sector_results: list[dict] = []
        if latest_date:
            rows = (
                db.query(SectorScore)
                .filter(SectorScore.date == latest_date[0])
                .order_by(SectorScore.combined_score.desc())
                .all()
            )
            sector_results = [
                {"sector_name": s.sector_name, "combined_score": s.combined_score}
                for s in rows
            ]

        # Fallback when daily sector job has not yet populated today's snapshot.
        if not sector_results:
            analyzer = SectorAnalyzer(db)
            live_results = await analyzer.analyze_sectors()
            sector_results = [
                {"sector_name": s.get("sector_name"), "combined_score": s.get("combined_score")}
                for s in live_results
            ]

        if not sector_results:
            logger.warning("Scheduled scan: sector analysis returned no results")
            _last_scan_result = {"revalidation": reval, "error": "No sector data"}
            _last_scan_time = datetime.now()
            return

        fno_config = get_config().get("fno_scanner", {})
        top_n = fno_config.get("top_sectors", 4)

        top_sectors_ce = [s["sector_name"] for s in sector_results[:top_n]]
        top_sectors_pe = [s["sector_name"] for s in sector_results[-top_n:]]

        instruments = instrument_manager.get_fno_stocks(db)
        if not instruments:
            logger.warning("Scheduled scan: no instruments loaded")
            _last_scan_result = {"revalidation": reval, "error": "No instruments"}
            _last_scan_time = datetime.now()
            return

        scanner_fresh = FnoScanner(db)
        summary = await scanner_fresh.scan_fno(instruments, top_sectors_ce, top_sectors_pe)
        summary["revalidation"] = reval

        _last_scan_result = summary
        _last_scan_time = datetime.now()

        logger.info(f"=== Scheduled F&O scan complete === "
                     f"CE:{summary.get('ce_signals', 0)} PE:{summary.get('pe_signals', 0)} "
                     f"Invalidated:{reval.get('invalidated', 0)}")

    except Exception as e:
        logger.error(f"Scheduled scan failed: {e}", exc_info=True)
        _last_scan_result = {"error": str(e)}
        _last_scan_time = datetime.now()
    finally:
        db.close()


async def _run_daily_sector_report():
    """Run one full sector analysis snapshot and send Telegram summary."""
    global _last_sector_report_time, _last_sector_report_result

    if not is_market_day():
        logger.info("Skipping daily sector report — not a market day")
        return

    from backend.models.database import get_session_factory
    from backend.api.settings import set_sector_analysis_cache
    from backend.config import get_config
    from backend.services.sector_analyzer import SectorAnalyzer
    from backend.services.telegram_notifier import (
        send_sector_report,
        telegram_is_configured,
    )

    session_factory = get_session_factory()
    db = session_factory()
    try:
        analyzer = SectorAnalyzer(db)
        results = await analyzer.analyze_sectors()
        set_sector_analysis_cache(results, as_of=date.today())

        top_n = int((get_config().get("sector") or {}).get("top_sectors", 5))

        notify_result = {"ok": False, "reason": "telegram_not_configured"}
        if telegram_is_configured():
            notify_result = await send_sector_report(results, report_date=date.today(), top_n=top_n)

        _last_sector_report_result = {
            "sectors_analyzed": len(results),
            "telegram": notify_result,
        }
        _last_sector_report_time = datetime.now()
        logger.info(
            "Daily sector report complete: sectors=%s telegram_ok=%s",
            len(results),
            bool(notify_result.get("ok")),
        )
    except Exception as e:
        logger.error("Daily sector report failed: %s", e, exc_info=True)
        _last_sector_report_time = datetime.now()
        _last_sector_report_result = {"error": str(e)}
    finally:
        db.close()


async def _poll_telegram_callbacks():
    """Poll Telegram callback queries for sector drill-down buttons."""
    from backend.services.telegram_notifier import process_telegram_callbacks

    result = await process_telegram_callbacks()
    if result.get("ok") and result.get("handled"):
        logger.info("Processed %s Telegram drill-down callbacks", result.get("handled"))


async def _run_order_safety_jobs():
    """
    Every 15s on market days: protect newly-filled entries (OCO / SL GTT).
    Runs server-side so protection doesn't depend on a browser tab being open.
    """
    if not is_market_day():
        return
    from backend.models.database import get_session_factory
    from backend.services.dhan_client import DhanClient
    from backend.services.order_safety import ensure_protection_all

    db = get_session_factory()()
    client = None
    try:
        client = DhanClient()
        for row in await ensure_protection_all(db, client):
            if row.get("state") not in {"awaiting_fill", "protected"}:
                logger.warning("Order protection: %s", row)
    except Exception as e:
        logger.error("Order safety job failed: %s", e, exc_info=True)
    finally:
        if client:
            await client.close()
        db.close()


async def _run_swing_eod():
    """After the NSE bhavcopy is published: swing scan, accuracy update, trade advice, Telegram digest."""
    if not is_market_day():
        return
    from backend.models.database import get_session_factory
    from backend.services.dhan_client import DhanClient
    from backend.services.swing import engine, trades
    from backend.services.swing.notify import send_after_scan

    last = engine.load_last_run()
    from backend.services.market_calendar import today_ist

    if last.get("as_of") == today_ist().isoformat() and last.get("ok"):
        return                      # today's bhavcopy already processed (retry slot)
    db = get_session_factory()()
    client = DhanClient()
    try:
        summary = await engine.SwingEngine(db, dhan=client).run()
        advice = await trades.manage_eod(db, client, engine.CandleStore())
        if summary.get("ok") and summary.get("as_of") == today_ist().isoformat():
            await send_after_scan(db, summary, advice)
        logger.info("Swing EOD: %s", {k: summary.get(k) for k in ("ok", "as_of", "setups", "top_picks", "seconds")})
    except Exception as e:
        logger.error("Swing EOD failed: %s", e, exc_info=True)
    finally:
        await client.close()
        db.close()


async def _run_swing_weekly_digest():
    """Saturday morning: the full swing digest (weekly mode; daily mode sends it every evening instead)."""
    from backend.models.database import get_session_factory
    from backend.services.swing.notify import send_weekly_digest
    from backend.services.swing.settings import get_settings as swing_settings

    if swing_settings().get("digest_mode") != "weekly":
        return
    db = get_session_factory()()
    try:
        logger.info("Swing weekly digest: %s", await send_weekly_digest(db))
    except Exception as e:
        logger.error("Swing weekly digest failed: %s", e, exc_info=True)
    finally:
        db.close()


async def _run_swing_intraday():
    """Market hours: swing fills / protection / exits, and breakout alerts for top picks."""
    from backend.services.market_calendar import is_market_open

    if not is_market_open():
        return
    from backend.models.database import get_session_factory
    from backend.services.dhan_client import DhanClient
    from backend.services.swing import trades
    from backend.services.swing.notify import watch_triggers

    db = get_session_factory()()
    client = DhanClient()
    try:
        events = await trades.monitor(db, client)
        if events:
            logger.info("Swing monitor: %s", events)
        await watch_triggers(db, client)
    except Exception as e:
        logger.error("Swing intraday job failed: %s", e, exc_info=True)
    finally:
        await client.close()
        db.close()


async def _run_swing_live():
    """Market hours, every 5s: swing fills / paper exits / breakout alerts on Dhan's live streams."""
    from backend.services.market_calendar import is_market_open

    if not is_market_open():
        return
    from backend.models.database import get_session_factory
    from backend.services.dhan_client import DhanClient
    from backend.services.swing.live import fast_tick

    db = get_session_factory()()
    client = DhanClient()
    try:
        res = await fast_tick(db, client)
        if res.get("events") or res.get("breakouts"):
            logger.info("Swing live: %s", res)
    except Exception as e:
        logger.error("Swing live job failed: %s", e, exc_info=True)
    finally:
        await client.close()
        db.close()


async def _run_index_controller_supervisor():
    """Keep the index trade controller loop alive (it idles while switched off in Index settings)."""
    from backend.services.index_options.controller import ensure_running

    try:
        await ensure_running()
    except Exception as e:
        logger.error("Index controller supervisor failed: %s", e, exc_info=True)


async def _run_daily_ipo_refresh():
    """Roll IPO all-time highs forward after the close (incremental, one candle call per stock)."""
    if not is_market_day():
        return
    from backend.models.database import get_session_factory
    from backend.services import ipo_tracker

    db = get_session_factory()()
    try:
        result = await ipo_tracker.refresh(db)
        logger.info("Daily IPO tracker refresh: %s", result)
    except Exception as e:
        logger.error("Daily IPO tracker refresh failed: %s", e, exc_info=True)
    finally:
        db.close()


def start_scheduler():
    """Start the background scheduler with market-hours scan schedule."""
    global _scheduler

    if _scheduler is not None:
        return

    _scheduler = AsyncIOScheduler(timezone="Asia/Kolkata")

    # Every 30 minutes during market hours: 9:45, 10:15, ..., 3:15
    _scheduler.add_job(
        _run_scheduled_fno_scan,
        CronTrigger(
            day_of_week="mon-fri",
            hour="9-14",
            minute="15,45",
            timezone="Asia/Kolkata",
        ),
        id="fno_scan_market",
        name="F&O scan (market hours)",
        replace_existing=True,
    )

    # Additional runs at 15:15 (3:15 PM)
    _scheduler.add_job(
        _run_scheduled_fno_scan,
        CronTrigger(
            day_of_week="mon-fri",
            hour=15,
            minute=15,
            timezone="Asia/Kolkata",
        ),
        id="fno_scan_315",
        name="F&O scan (3:15 PM)",
        replace_existing=True,
    )

    # Post-market scan at 4:00 PM
    _scheduler.add_job(
        _run_scheduled_fno_scan,
        CronTrigger(
            day_of_week="mon-fri",
            hour=16,
            minute=0,
            timezone="Asia/Kolkata",
        ),
        id="fno_scan_postmarket",
        name="F&O scan (post-market 4 PM)",
        replace_existing=True,
    )

    # Daily sector analysis report + Telegram push.
    _scheduler.add_job(
        _run_daily_sector_report,
        CronTrigger(
            day_of_week="mon-fri",
            hour=16,
            minute=10,
            timezone="Asia/Kolkata",
        ),
        id="sector_report_daily",
        name="Sector report (daily 4:10 PM)",
        replace_existing=True,
    )

    # Token refresh every day at 6:00 AM (before market opens)
    _scheduler.add_job(
        _refresh_dhan_token,
        CronTrigger(
            day_of_week="mon-sun",  # 7 days a week
            hour=6,
            minute=0,
            timezone="Asia/Kolkata",
        ),
        id="token_refresh",
        name="Dhan token refresh (6 AM daily)",
        replace_existing=True,
    )

    # Validate (and renew if needed) once at startup.
    _scheduler.add_job(
        _refresh_dhan_token,
        "date",
        run_date=datetime.now(),
        id="token_startup_check",
        name="Dhan token startup check",
        replace_existing=True,
    )
    _scheduler.add_job(
        _verify_market_calendar,
        "date",
        run_date=datetime.now() + timedelta(seconds=60),  # after the token check
        id="calendar_startup_check",
        name="NSE calendar self-check",
        replace_existing=True,
    )

    # Telegram callback poller for inline button drill-downs.
    _scheduler.add_job(
        _poll_telegram_callbacks,
        "interval",
        seconds=20,
        id="telegram_callback_poll",
        name="Telegram callback poller",
        replace_existing=True,
    )

    # Protection placement + manual target exits (market hours, every 15s).
    _scheduler.add_job(
        _run_order_safety_jobs,
        CronTrigger(
            day_of_week="mon-fri",
            hour="9-15",
            second="*/15",
            timezone="Asia/Kolkata",
        ),
        id="order_safety",
        name="Order protection + manual target monitor",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # IPO tracker: roll ATHs forward after the close (weekdays, 4:30 PM IST).
    _scheduler.add_job(
        _run_daily_ipo_refresh,
        CronTrigger(
            day_of_week="mon-fri",
            hour=16,
            minute=30,
            timezone="Asia/Kolkata",
        ),
        id="ipo_tracker_daily",
        name="IPO tracker refresh (4:30 PM)",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Swing: EOD scan once NSE publishes the bhavcopy (~6 PM); 8:30 PM retries if it was late.
    for job_id, hh, mm in (("swing_eod", 18, 45), ("swing_eod_retry", 20, 30)):
        _scheduler.add_job(
            _run_swing_eod,
            CronTrigger(day_of_week="mon-fri", hour=hh, minute=mm, timezone="Asia/Kolkata"),
            id=job_id, name=f"Swing EOD scan ({hh}:{mm:02d})",
            replace_existing=True, max_instances=1, coalesce=True,
        )
    _scheduler.add_job(
        _run_swing_weekly_digest,
        CronTrigger(day_of_week="sat", hour=9, minute=0, timezone="Asia/Kolkata"),
        id="swing_weekly_digest", name="Swing weekly digest (Sat 09:00)",
        replace_existing=True, max_instances=1, coalesce=True,
    )
    _scheduler.add_job(
        _run_swing_intraday,
        CronTrigger(day_of_week="mon-fri", hour="9-15", minute="*/2", timezone="Asia/Kolkata"),
        id="swing_intraday", name="Swing trades monitor (2 min)",
        replace_existing=True, max_instances=1, coalesce=True,
    )
    _scheduler.add_job(
        _run_swing_live, "interval", seconds=5,
        id="swing_live", name="Swing live streams (5s)",
        replace_existing=True, max_instances=1, coalesce=True,
    )

    # Index trade controller (take / manage / exit Nifty and Sensex option positions).
    _scheduler.add_job(
        _run_index_controller_supervisor, "interval", seconds=20,
        id="index_controller", name="Index trade controller supervisor (20s)",
        replace_existing=True, max_instances=1, coalesce=True,
    )

    _scheduler.start()

    jobs = _scheduler.get_jobs()
    next_runs = [f"{j.name}: next at {j.next_run_time}" for j in jobs]
    logger.info(f"Scheduler started with {len(jobs)} jobs: {next_runs}")


def stop_scheduler():
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("Scheduler stopped")


def get_scheduler_status() -> dict:
    """Get current scheduler state for the UI."""
    if not _scheduler:
        return {"running": False, "jobs": [], "last_scan": None}

    jobs = []
    for job in _scheduler.get_jobs():
        jobs.append({
            "id": job.id,
            "name": job.name,
            "next_run": str(job.next_run_time) if job.next_run_time else None,
        })

    return {
        "running": _scheduler.running,
        "jobs": jobs,
        "last_scan_time": str(_last_scan_time) if _last_scan_time else None,
        "last_scan_result": _last_scan_result,
        "last_sector_report_time": str(_last_sector_report_time) if _last_sector_report_time else None,
        "last_sector_report_result": _last_sector_report_result,
        "is_market_day": is_market_day(),
    }
