"""The daily monitor scan and the nightly clean-up, for a single-instance deploy."""

import logging
import os

from server import background, services

log = logging.getLogger(__name__)


# ── Scheduled monitoring job ──────────────────────────────────────────────────
# In-process fallback for single-dyno deploys. It runs exactly the same code as
# the standalone `python -m jobs.run_monitor` worker (cadence-aware, persists
# per topic, emails a digest when one is configured) so the two can't drift.
# APScheduler state is in-memory: a missed daily scan after a restart is fine.

def _run_scheduled_monitor():
    """Background job: scan due topics for every user with active topics."""
    log.info("[scheduler] Starting daily monitor scan...")
    try:
        from jobs.run_monitor import run as run_monitor_worker
        run_monitor_worker(db=services.db, monitor=services.monitor)
    except Exception as e:
        log.warning(f"[scheduler] Job failed: {e}")


# The in-process scheduler runs the scan inside the web dyno. On the free tier
# that competes with request handling for 512MB and was a source of OOM kills.
# Set ENABLE_INPROCESS_MONITOR=false and run `python -m jobs.run_monitor` as a
# separate Render Cron Job instead — the recommended production setup. Session
# cleanup is cheap and stays in-process regardless.
_inprocess_monitor = os.getenv("ENABLE_INPROCESS_MONITOR", "true").strip().lower() in {"1", "true", "yes", "on"}


def start():
    """Start the scheduled jobs and return the scheduler, or None if apscheduler isn't installed."""
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        scheduler = BackgroundScheduler(timezone="UTC")
        # MONITOR_HOUR and MONITOR_MINUTE are UTC. Default 9:00 UTC (5am ET / 2am PT /
        # 10am London) — a reasonable wake-up time for global researchers.
        _monitor_hour = int(os.getenv("MONITOR_HOUR", "9"))
        _monitor_minute = int(os.getenv("MONITOR_MINUTE", "0"))
        if _inprocess_monitor:
            scheduler.add_job(_run_scheduled_monitor, "cron",
                              hour=_monitor_hour, minute=_monitor_minute,
                              id="daily_monitor", replace_existing=True)

        def _cleanup_sessions():
            """Delete expired sessions + stale jobs nightly."""
            try:
                purged = background.job_store.purge()
                if purged:
                    log.info(f"[scheduler] Purged {purged} old jobs")
                deleted = services.db.delete_expired_sessions()
                if deleted:
                    log.info(f"[scheduler] Cleaned up {deleted} expired sessions")
            except Exception as e:
                log.warning(f"[scheduler] Session cleanup failed: {e}")

        scheduler.add_job(_cleanup_sessions, "cron", hour=3, minute=0,
                          id="session_cleanup", replace_existing=True)
        scheduler.start()
        if _inprocess_monitor:
            log.info(f"[scheduler] In-process daily monitor scheduled ({_monitor_hour:02d}:{_monitor_minute:02d} UTC)")
        else:
            log.info("[scheduler] In-process monitor disabled — expecting `jobs.run_monitor` cron worker")
        log.info("[scheduler] Nightly session cleanup scheduled (03:00 UTC)")
        return scheduler
    except ImportError:
        log.info("[scheduler] apscheduler not installed — scheduled monitoring disabled")
        return None
