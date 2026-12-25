"""
Lightweight In-Process Background Scheduler for Community Parking System.
Uses Python stdlib threading (no external broker, Redis, Celery, or Supabase required).
Protects multi-worker MySQL deployments with a named advisory lock (GET_LOCK).
"""
import os
import threading
from sqlalchemy import text
from app import db

_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER_STARTED = False
_STOP_EVENT = threading.Event()


def _try_acquire_advisory_lock():
    """On MySQL, acquires a non-blocking advisory lock so only one worker runs a sweep."""
    try:
        if db.engine.dialect.name == 'mysql':
            res = db.session.execute(text("SELECT GET_LOCK('cps_overtime_sweep_lock', 0)")).scalar()
            return res == 1
        return True
    except Exception:
        return True


def _release_advisory_lock():
    try:
        if db.engine.dialect.name == 'mysql':
            db.session.execute(text("SELECT RELEASE_LOCK('cps_overtime_sweep_lock')"))
    except Exception:
        pass


def run_scheduled_maintenance(app):
    """
    Executes one idempotent maintenance cycle:
    1. Auto-cancels overdue no-show reservations past 30-min grace window.
    2. Detects expired ACTIVE bookings, transitions to OVERTIME, updates fines & sends alerts.
    """
    from app.services.booking_service import auto_cancel_no_shows
    from app.services.overtime_service import detect_and_process_overtime

    with app.app_context():
        if not _try_acquire_advisory_lock():
            return {'skipped': True, 'reason': 'lock_held_by_other_worker'}
        try:
            cancelled = auto_cancel_no_shows()
            ot_summary = detect_and_process_overtime()
            return {
                'skipped': False,
                'auto_cancelled_no_shows': cancelled,
                'overtime': ot_summary,
            }
        except Exception as exc:
            db.session.rollback()
            app.logger.warning(f"[scheduler] Maintenance sweep failed: {exc}")
            return {'skipped': True, 'error': str(exc)}
        finally:
            _release_advisory_lock()


def start_background_scheduler(app, interval_seconds=None):
    """Starts the daemon maintenance thread once per process (disabled in testing)."""
    global _SCHEDULER_STARTED

    if app.config.get('TESTING') or os.environ.get('CPS_DISABLE_SCHEDULER') == '1':
        return False

    if interval_seconds is None:
        try:
            interval_seconds = max(15, int(os.environ.get('OVERTIME_SWEEP_INTERVAL_SECONDS', 60)))
        except (ValueError, TypeError):
            interval_seconds = 60

    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return False
        _SCHEDULER_STARTED = True
        _STOP_EVENT.clear()

    def _loop():
        # Brief initial delay so startup migrations/seeding complete cleanly
        if _STOP_EVENT.wait(timeout=5):
            return
        while not _STOP_EVENT.is_set():
            run_scheduled_maintenance(app)
            if _STOP_EVENT.wait(timeout=interval_seconds):
                break

    thread = threading.Thread(target=_loop, name='cps-overtime-scheduler', daemon=True)
    thread.start()
    app.logger.info(f"[scheduler] Started overtime & expiry monitor (interval={interval_seconds}s)")
    return True


def stop_background_scheduler():
    """Signals the daemon scheduler loop to stop cleanly."""
    global _SCHEDULER_STARTED
    _STOP_EVENT.set()
    with _SCHEDULER_LOCK:
        _SCHEDULER_STARTED = False
