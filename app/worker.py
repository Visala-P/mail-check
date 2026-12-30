"""
app/worker.py
-------------
Continuous mailbox worker.

Loop:
  1. Load configuration (mailbox credentials from AWS Secrets Manager).
  2. Get unread Inbox mails, oldest first (token is checked / refreshed
     automatically on every Graph call).
  3. Process each mail with app.processors.email_processor.EmailProcessor.
  4. Mark the mail as READ only after processing succeeds.
  5. Failed mails stay unread and are retried after a delay; after
     WORKER_MAX_ATTEMPTS failures they are tagged and marked read so
     they cannot block the queue.
  6. Inbox empty -> wait WORKER_POLL_INTERVAL_SECONDS. Full batch ->
     fetch the next batch immediately.

The next poll never starts until the current batch is finished, so the
same mail is never processed twice at the same time.

Run:
    python -m app.worker
Stop with Ctrl+C / SIGTERM: the current batch finishes first.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from zoneinfo import ZoneInfo

os.environ.setdefault("PYTHONUTF8", "1")
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

from app.auth.token_store import ReauthenticationRequired, TokenError  # noqa: E402
from app.db import break_repository  # noqa: E402
from app.processors.email_processor import EmailProcessor  # noqa: E402
from app.services.mail_service import GraphError, MailService  # noqa: E402
from app.settings import SecretsConfigError, Settings, get_settings  # noqa: E402

logger = logging.getLogger("app.worker")

REAUTH_WAIT_SECONDS = 60
ERROR_WAIT_SECONDS = 15
IDLE_CHECK_SECONDS = 60
CLEANUP_INTERVAL_SECONDS = 3600


def in_active_hours(start, end, now) -> bool:
    """True inside the window; handles windows that cross midnight."""
    if start is None or end is None or start == end:
        return True
    if start < end:
        return start <= now < end
    return now >= start or now < end


class Worker:
    def __init__(self, settings: Settings, mail: MailService | None = None,
                 processor: EmailProcessor | None = None):
        self.settings = settings
        self.mail = mail or MailService()
        self.processor = processor or EmailProcessor(self.mail)
        self.tz = ZoneInfo(settings.timezone)

        self._stop = threading.Event()
        self._attempts: dict[str, int] = {}        # message id -> failures
        self._retry_at: dict[str, float] = {}      # message id -> monotonic time
        self._processed_unmarked: set[str] = set() # processed, mark-read failed
        self._next_cleanup = 0.0                   # monotonic time of next cleanup

    def stop(self, *_):
        if not self._stop.is_set():
            logger.info("Stop requested; finishing the current batch.")
        self._stop.set()

    # ------------------------------------------------------------------
    def run(self) -> None:
        s = self.settings
        window = (f"active {s.active_start:%H:%M}-{s.active_end:%H:%M} {s.timezone}"
                  if s.active_start and s.active_end and s.active_start != s.active_end
                  else "24/7")
        logger.info("Worker started for %s (%s, batch %d, %d threads, poll %ss).",
                    s.mailbox, window, s.batch_size, s.max_workers, s.poll_interval)

        was_active = None
        while not self._stop.is_set():
            self._cleanup_stale_breaks()
            active = in_active_hours(s.active_start, s.active_end,
                                     datetime.now(self.tz).time())
            if active != was_active:
                logger.info("Inside active hours - polling." if active
                            else "Outside active hours - idle.")
                was_active = active
            if not active:
                self._stop.wait(IDLE_CHECK_SECONDS)
                continue

            try:
                more_waiting = self.poll_once()
            except ReauthenticationRequired as exc:
                logger.error("%s Retrying in %ss.", exc, REAUTH_WAIT_SECONDS)
                self._stop.wait(REAUTH_WAIT_SECONDS)
                continue
            except (TokenError, GraphError) as exc:
                logger.error("Mailbox error: %s", exc)
                self._stop.wait(ERROR_WAIT_SECONDS)
                continue
            except Exception:
                logger.exception("Unexpected worker error.")
                self._stop.wait(ERROR_WAIT_SECONDS)
                continue

            if not more_waiting:
                self._stop.wait(s.poll_interval)

        logger.info("Worker stopped.")

    # ------------------------------------------------------------------
    def _cleanup_stale_breaks(self) -> None:
        """Hourly: breaks still open after 12h become MISSING_END."""
        if time.monotonic() < self._next_cleanup:
            return
        self._next_cleanup = time.monotonic() + CLEANUP_INTERVAL_SECONDS
        try:
            closed = break_repository.close_stale_breaks()
            if closed:
                logger.info("Marked %d stale break(s) as MISSING_END.", closed)
        except Exception as exc:
            logger.warning("Stale-break cleanup failed: %s", exc)

    # ------------------------------------------------------------------
    def poll_once(self) -> bool:
        """Handle one batch. Returns True if more unread mail is likely waiting."""
        batch = self.settings.batch_size
        # Fetch a little extra so mails waiting for a retry don't hide new ones.
        messages = self.mail.list_unread(limit=min(batch + len(self._retry_at), 100))
        if not messages:
            logger.debug("No unread mail.")
            return False

        now = time.monotonic()
        to_process = []
        for msg in messages:
            mid = msg.get("id")
            if not mid:
                continue
            if mid in self._processed_unmarked:
                self._mark_read(msg)          # already done, only mark it
            elif self._retry_at.get(mid, 0) > now:
                continue                      # failed recently, wait
            elif len(to_process) < batch:
                to_process.append(msg)

        if to_process:
            logger.info("Processing %d unread mail(s).", len(to_process))
            with ThreadPoolExecutor(max_workers=self.settings.max_workers,
                                    thread_name_prefix="mail") as pool:
                futures = {pool.submit(self.processor.process, m): m for m in to_process}
                for future in as_completed(futures):
                    msg = futures[future]
                    error = future.exception()
                    if error is None:
                        self._on_success(msg)
                    else:
                        self._on_failure(msg, error)

        return len(to_process) >= batch

    # ------------------------------------------------------------------
    def _on_success(self, msg: dict) -> None:
        mid = msg["id"]
        self._attempts.pop(mid, None)
        self._retry_at.pop(mid, None)
        self._processed_unmarked.add(mid)
        self._mark_read(msg)

    def _mark_read(self, msg: dict) -> None:
        mid = msg["id"]
        try:
            self.mail.mark_as_read(mid)
        except Exception as exc:
            logger.warning("Processed '%s' but could not mark it read (%s); "
                           "will retry marking only.", _subject(msg), exc)
            return
        self._processed_unmarked.discard(mid)
        logger.info("Done and marked read: '%s'", _subject(msg))

    def _on_failure(self, msg: dict, error: BaseException) -> None:
        mid = msg["id"]
        count = self._attempts.get(mid, 0) + 1
        self._attempts[mid] = count
        limit = self.settings.max_attempts

        logger.error("Processing failed for '%s' (attempt %d%s): %s",
                     _subject(msg), count, f"/{limit}" if limit else "", error,
                     exc_info=(type(error), error, error.__traceback__))

        if limit and count >= limit:
            try:
                self.mail.mark_as_failed(mid, self.settings.failed_category,
                                         msg.get("categories"))
                logger.error("Gave up on '%s': tagged '%s' and marked read.",
                             _subject(msg), self.settings.failed_category)
                self._attempts.pop(mid, None)
                self._retry_at.pop(mid, None)
                return
            except Exception as exc:
                logger.warning("Could not tag failed mail '%s': %s", _subject(msg), exc)

        delay = self.settings.retry_delay * count
        self._retry_at[mid] = time.monotonic() + delay
        logger.info("'%s' stays unread; retry in %ss.", _subject(msg), delay)


def _subject(msg: dict) -> str:
    return msg.get("subject") or "(No subject)"


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s",
    )
    try:
        settings = get_settings()
    except SecretsConfigError as exc:
        logger.error("[CONFIG ERROR] %s", exc)
        return 1

    try:
        break_repository.init_schema()   # fail fast if Postgres is unreachable
    except Exception as exc:
        logger.error("[DATABASE ERROR] Cannot use PostgreSQL: %s", exc)
        return 1

    worker = Worker(settings)
    signal.signal(signal.SIGINT, worker.stop)
    signal.signal(signal.SIGTERM, worker.stop)
    worker.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
