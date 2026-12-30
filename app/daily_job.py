"""
app/daily_job.py
----------------
Daily mail job. Start it once with --daemon and leave it running:

    python -m app.daily_job --daemon

The app reads DAILY_RUN_TIME (and WORKER_TIMEZONE) from .env when it starts,
then simply sleeps until that time. At the run time it processes ALL mail in
the Inbox (read or unread) received in the window that ends at the run time,
oldest first, normally:

        yesterday 10:30  <=  received time  <  today 10:30

Break, lunch, login and logout mails are saved to employee_break_logs; other
mails are ignored; the mailbox is NOT changed. Then it sleeps until tomorrow's
run time. Nothing is polled: it just waits for the clock.

* To change the time: edit DAILY_RUN_TIME in .env and restart the app (it is
  also re-read after every run).
* Every run covers the last 24 hours (it only starts EARLIER than that to cover
  days missed while the computer was off, or when the run time was moved later).
  The end of the last finished run is kept in daily_state.json.
* If Ollama or PostgreSQL is down, the run is retried every 5 minutes.
* Mails already saved are skipped, so re-running is always safe.
* Before each run the model gets a small self-test; a model that fails it
  (too small) stops the run instead of writing wrong rows.

Other ways to run it:
    python -m app.daily_job                      # one run now (window ending at the latest run time)
    python -m app.daily_job --date 2026-12-15    # the window ending that day at the run time
    python -m app.daily_job --dry-run            # show the window and the mails, change nothing
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

os.environ.setdefault("PYTHONUTF8", "1")
for _stream in (sys.stdout, sys.stderr):      # pythonw has no console (stream is None)
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

import psycopg2  # noqa: E402
from dotenv import dotenv_values, load_dotenv  # noqa: E402

from app.auth.token_store import TokenError  # noqa: E402
from app.db import break_repository  # noqa: E402
from app.processors.break_parser import OllamaError, self_test  # noqa: E402
from app.processors.email_processor import EmailProcessor  # noqa: E402
from app.services.mail_service import GraphError, MailService  # noqa: E402
from app.settings import PROJECT_ROOT, SecretsConfigError, get_settings  # noqa: E402

logger = logging.getLogger("app.daily_job")

STATE_FILE = PROJECT_ROOT / "daily_state.json"   # end of the last finished window
LOG_FILE = PROJECT_ROOT / "daily.log"            # used by --daemon
MAX_CATCHUP_DAYS = 7                             # longest gap a catch-up run will cover
RETRY_SECONDS = 300                              # wait before retrying a failed run
WAIT_STEP_SECONDS = 30                           # sleep step (clock compare only, survives PC sleep)


# ----------------------------------------------------------------------
# Time handling
# ----------------------------------------------------------------------
def _env(name: str, default: str) -> str:
    """Value from .env (re-read from the file), else the environment, else default."""
    value = dotenv_values(PROJECT_ROOT / ".env").get(name) or os.environ.get(name) or default
    return value.strip()


def _run_time() -> time:
    raw = _env("DAILY_RUN_TIME", "10:30")
    try:
        return datetime.strptime(raw, "%H:%M").time()
    except ValueError:
        logger.warning("DAILY_RUN_TIME=%r is not HH:MM; using 10:30.", raw)
        return time(10, 30)


def _window_length() -> timedelta:
    """How far back each run looks. WINDOW_HOURS in .env (default 24)."""
    raw = _env("WINDOW_HOURS", "24")
    try:
        hours = float(raw)
        if hours <= 0:
            raise ValueError
    except ValueError:
        logger.warning("WINDOW_HOURS=%r is not a positive number; using 24.", raw)
        hours = 24.0
    return timedelta(hours=hours)


def _timezone() -> ZoneInfo:
    return ZoneInfo(_env("WORKER_TIMEZONE", "Asia/Kolkata"))


def compute_window(tz: ZoneInfo, run_time: time, run_date: date | None = None,
                   now: datetime | None = None) -> tuple[datetime, datetime]:
    """Manual runs: the 24 hours ending at the latest run time (or on run_date)."""
    if run_date is not None:
        end = datetime.combine(run_date, run_time, tzinfo=tz)
    else:
        now = (now or datetime.now(tz)).astimezone(tz)
        end = datetime.combine(now.date(), run_time, tzinfo=tz)
        if now < end:                      # before today's run time -> yesterday's boundary
            end -= timedelta(days=1)
    return end - _window_length(), end


def scheduled_window(tz: ZoneInfo, run_time: time, now: datetime,
                     last_end: datetime | None) -> tuple[datetime, datetime] | None:
    """The window to process now, or None if nothing is due."""
    boundary = datetime.combine(now.date(), run_time, tzinfo=tz)
    if now < boundary:
        return None                        # today's run time has not come yet
    if last_end is not None and last_end >= boundary:
        return None                        # today's window is already done
    # Always the last 24 hours. Starts EARLIER only to cover days that were missed
    # (computer off) or a run time moved later, so nothing is ever skipped.
    # Mails already saved are skipped, so overlap is harmless.
    start = boundary - _window_length()
    if last_end is not None:
        start = min(start, last_end)
    start = max(start, boundary - timedelta(days=MAX_CATCHUP_DAYS))
    return start, boundary


def _read_last_end(tz: ZoneInfo) -> datetime | None:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return datetime.fromisoformat(data["last_window_end"]).astimezone(tz)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_last_end(end: datetime, tz: ZoneInfo) -> None:
    current = _read_last_end(tz)
    if current is None or end > current:
        STATE_FILE.write_text(json.dumps({"last_window_end": end.isoformat()}), encoding="utf-8")


def _graph_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----------------------------------------------------------------------
# One run
# ----------------------------------------------------------------------
def run(start: datetime, end: datetime, dry_run: bool) -> int:
    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    logger.info("Window: %s -> %s (%s)", start.strftime("%Y-%m-%d %H:%M"),
                end.strftime("%Y-%m-%d %H:%M"), settings.timezone)

    mail = MailService()
    messages = mail.list_received_between(_graph_time(start), _graph_time(end))
    messages.sort(key=lambda m: m.get("receivedDateTime") or "")   # oldest first
    logger.info("Found %d mail(s) in the window (read and unread).", len(messages))

    if dry_run:
        for m in messages:
            logger.info("  %s | %s | %s", m.get("receivedDateTime"),
                        (m.get("from") or {}).get("emailAddress", {}).get("address", "?"),
                        m.get("subject") or "(No subject)")
        logger.info("Dry run: nothing was classified or saved.")
        return 0

    try:
        self_test()
    except OllamaError as exc:
        logger.error("Stopping: %s", exc)
        return 2

    break_repository.init_schema()
    run_started = break_repository.db_now()      # rows written from now on belong to this run
    processor = EmailProcessor(mail)

    handled = skipped = failed = 0
    for msg in messages:
        message_id = msg.get("internetMessageId") or msg.get("id")
        subject = msg.get("subject") or "(No subject)"
        try:
            if break_repository.is_processed(message_id):
                skipped += 1
                continue
            processor.process(msg)
            handled += 1
        except (OllamaError, psycopg2.Error) as exc:
            # Ollama / database is down: stop, so the order of events is never broken.
            # The window is NOT marked finished, so it is tried again.
            logger.error("Stopping: %s (while handling '%s'). Will retry.", exc, subject)
            return 2
        except Exception:
            logger.exception("Failed on '%s'; continuing.", subject)
            failed += 1

    closed = break_repository.close_stale_breaks()
    # Last step: all log rows are saved, now fill the per-day summary table.
    summary_rows = break_repository.refresh_daily_summary(run_started)
    logger.info("Daily summary: %d employee-day row(s) filled/updated.", summary_rows)
    if end <= datetime.now(tz):          # a test run for a future time must not mark it as done
        _save_last_end(end, tz)
    logger.info("Done: %d handled, %d already saved, %d failed, %d open item(s) "
                "marked MISSING_END. Next window starts at %s.",
                handled, skipped, failed, closed, end.strftime("%Y-%m-%d %H:%M"))
    return 1 if failed else 0


def execute(start: datetime, end: datetime, dry_run: bool) -> int:
    """run() with every known error turned into a log line and an exit code."""
    try:
        return run(start, end, dry_run)
    except SecretsConfigError as exc:
        logger.error("[CONFIG ERROR] %s", exc)
    except TokenError as exc:
        logger.error("[LOGIN ERROR] %s", exc)
    except GraphError as exc:
        logger.error("[MAILBOX ERROR] %s", exc)
    except Exception:
        logger.exception("Unexpected error.")
    finally:
        break_repository.close_pool()      # never reuse connections that sat idle for a day
    return 1


# ----------------------------------------------------------------------
# Long-running mode
# ----------------------------------------------------------------------
def daemon() -> int:
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    logger.info("Daily job started (pid %d).", os.getpid())

    while not stop.is_set():
        tz, run_time = _timezone(), _run_time()          # re-read from .env after each run
        now = datetime.now(tz)
        window = scheduled_window(tz, run_time, now, _read_last_end(tz))

        if window is not None:                           # due now, or missed while the PC was off
            logger.info("Run is due.")
            execute(window[0], window[1], False)
            if scheduled_window(tz, run_time, datetime.now(tz), _read_last_end(tz)) is not None:
                logger.info("Run not finished; trying again in %d minutes.", RETRY_SECONDS // 60)
                stop.wait(RETRY_SECONDS)
            continue

        target = datetime.combine(now.date(), run_time, tzinfo=tz)
        if now >= target:
            target += timedelta(days=1)
        logger.info("Next run at %s.", target.strftime("%Y-%m-%d %H:%M"))
        while not stop.is_set():                         # wait for the clock, no polling of anything
            remaining = (target - datetime.now(tz)).total_seconds()
            if remaining <= 0:
                break
            stop.wait(min(remaining, WAIT_STEP_SECONDS))

    logger.info("Stopped.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Process the last 24 hours of mail.")
    parser.add_argument("--daemon", action="store_true",
                        help="stay running and process the window every day at DAILY_RUN_TIME")
    parser.add_argument("--date", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="run the window that ends on this date at the run time")
    parser.add_argument("--rebuild-summary", action="store_true",
                        help="rebuild employee_daily_summary for ALL days from employee_break_logs")
    parser.add_argument("--dry-run", action="store_true",
                        help="show the window and the mails found, change nothing")
    args = parser.parse_args(argv)

    load_dotenv()
    fmt = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    if args.daemon:                          # runs without a console -> log to a file
        handlers = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
        if sys.stderr is not None:
            handlers.append(logging.StreamHandler())
        logging.basicConfig(level=level, format=fmt, handlers=handlers)
        return daemon()

    logging.basicConfig(level=level, format=fmt)
    if args.rebuild_summary:
        break_repository.init_schema()
        logger.info("Rebuilt employee_daily_summary: %d row(s).",
                    break_repository.refresh_daily_summary(None))
        break_repository.close_pool()
        return 0
    start, end = compute_window(_timezone(), _run_time(), args.date)
    return execute(start, end, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
