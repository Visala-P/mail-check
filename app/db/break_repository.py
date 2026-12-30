"""
app/db/break_repository.py
--------------------------
PostgreSQL storage for break START / END mails.

One row per break session in employee_break_logs. record_event() runs in a
single transaction, so a failure rolls everything back and the mail is
retried safely (message IDs make the retry idempotent).
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2
from psycopg2.pool import ThreadedConnectionPool

from app.settings import PROJECT_ROOT, get_settings

logger = logging.getLogger(__name__)

SCHEMA_FILE = PROJECT_ROOT / "sql" / "schema.sql"
# How long after a START an END may arrive and still be paired with it.
# WORK_SESSION = login/logout (a whole shift, so longer than a break).
PAIRING_WINDOW_HOURS = {"SHORT_BREAK": 12, "LUNCH": 12, "DINNER": 12, "WORK_SESSION": 18}
DEFAULT_WINDOW_HOURS = 12

_pool: ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()


class DatabaseConfigError(RuntimeError):
    """PGDATABASE / PGUSER / PGPASSWORD are not configured."""


def _get_pool() -> ThreadedConnectionPool:
    global _pool
    with _pool_lock:
        if _pool is None:
            s = get_settings()
            missing = [n for n, v in (("PGDATABASE", s.db_name),
                                      ("PGUSER", s.db_user),
                                      ("PGPASSWORD", s.db_password)) if not v]
            if missing:
                raise DatabaseConfigError(
                    f"Missing database settings: {', '.join(missing)} "
                    "(put them in .env or the AWS secret)."
                )
            _pool = ThreadedConnectionPool(
                1, max(2, s.max_workers + 1),
                host=s.db_host, port=s.db_port, dbname=s.db_name,
                user=s.db_user, password=s.db_password, connect_timeout=10,
            )
        return _pool


@contextmanager
def _transaction():
    pool = _get_pool()
    conn = pool.getconn()
    try:
        with conn.cursor() as cur:
            yield cur
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn)


def close_pool() -> None:
    """Close all connections (the long-running daily job does this after each run,
    so it never reuses a connection that went stale while it was waiting)."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.closeall()
            _pool = None


def init_schema() -> None:
    """Create the table if it does not exist. Also proves the DB is reachable."""
    with _transaction() as cur:
        cur.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
    logger.info("Database ready (employee_break_logs).")


def _open_break_type(employee_email: str, event_time: datetime) -> str:
    """Which break does a plain "Back" or "END" mail finish? The latest one still open at that time.
    None open -> SHORT_BREAK, which record_event() then saves as MISSING_START."""
    with _transaction() as cur:
        cur.execute(
            "SELECT break_type FROM employee_break_logs "
            "WHERE employee_email = %s AND break_type IN ('SHORT_BREAK', 'LUNCH', 'DINNER') "
            "AND status = 'IN_PROGRESS' AND start_time <= %s "
            "AND start_time >= %s - make_interval(hours => %s) "
            "ORDER BY start_time DESC LIMIT 1",
            (employee_email, event_time, event_time, DEFAULT_WINDOW_HOURS),
        )
        row = cur.fetchone()
    return row[0] if row else "SHORT_BREAK"


def record_event(*, employee_email: str, employee_name: str,
                 manager_email: str | None, break_type: str, action: str,
                 event_time: datetime, message_id: str) -> str:
    """Apply one START/END mail. break_type is SHORT_BREAK, LUNCH, DINNER or WORK_SESSION
    (WORK_SESSION: START = login, END = logout). ANY_BREAK with END (a plain "Back" or "END" mail)
    completes the latest open SHORT_BREAK, LUNCH or DINNER. Returns what happened."""
    tz = ZoneInfo(get_settings().timezone)
    shift_date = event_time.astimezone(tz).date()
    if break_type == "ANY_BREAK":
        if action != "END":
            raise ValueError("ANY_BREAK can only be used with END.")
        break_type = _open_break_type(employee_email, event_time)
    label = "login" if break_type == "WORK_SESSION" else break_type.lower()
    end_label = "logout" if break_type == "WORK_SESSION" else "end"

    window = PAIRING_WINDOW_HOURS.get(break_type, DEFAULT_WINDOW_HOURS)

    with _transaction() as cur:
        # One employee + break type is handled by one transaction at a time.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"{employee_email}|{break_type}",))

        cur.execute(
            "SELECT 1 FROM employee_break_logs "
            "WHERE start_message_id = %s OR end_message_id = %s",
            (message_id, message_id),
        )
        if cur.fetchone():
            return "duplicate (already processed)"

        # STRICT: a missing time is never guessed from another mail. It stays NULL.
        if action == "START":
            # A second START of the same type before an END: the older one never got its END.
            cur.execute(
                "UPDATE employee_break_logs SET status = 'MISSING_END', updated_at = NOW() "
                "WHERE employee_email = %s AND break_type = %s AND status = 'IN_PROGRESS'",
                (employee_email, break_type),
            )
            closed = cur.rowcount
            cur.execute(
                "INSERT INTO employee_break_logs (employee_email, employee_name, "
                "manager_cc_email, break_type, shift_date, start_time, status, start_message_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'IN_PROGRESS', %s)",
                (employee_email, employee_name, manager_email, break_type,
                 shift_date, event_time, message_id),
            )
            return f"{label} started" + (f" ({closed} earlier open one marked MISSING_END)" if closed else "")

        # action == "END": only the latest open row of the SAME employee and SAME type.
        cur.execute(
            "SELECT id FROM employee_break_logs "
            "WHERE employee_email = %s AND break_type = %s AND status = 'IN_PROGRESS' "
            "AND start_time <= %s AND start_time >= %s - make_interval(hours => %s) "
            "ORDER BY start_time DESC LIMIT 1 FOR UPDATE",
            (employee_email, break_type, event_time, event_time, window),
        )
        row = cur.fetchone()
        if row:
            cur.execute(
                "UPDATE employee_break_logs SET end_time = %s, end_message_id = %s, "
                "status = 'COMPLETED', updated_at = NOW(), "
                "manager_cc_email = COALESCE(manager_cc_email, %s) WHERE id = %s",
                (event_time, message_id, manager_email, row[0]),
            )
            return f"{break_type.lower()} completed ({end_label})"

        cur.execute(
            "INSERT INTO employee_break_logs (employee_email, employee_name, "
            "manager_cc_email, break_type, shift_date, end_time, status, end_message_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'MISSING_START', %s)",
            (employee_email, employee_name, manager_email, break_type,
             shift_date, event_time, message_id),
        )
        return f"{end_label} without start (MISSING_START)"


def close_stale_breaks() -> int:
    """Mark breaks / sessions still open after their window as MISSING_END."""
    with _transaction() as cur:
        cur.execute(
            "UPDATE employee_break_logs SET status = 'MISSING_END', updated_at = NOW() "
            "WHERE status = 'IN_PROGRESS' AND start_time < NOW() - make_interval(hours => "
            "CASE WHEN break_type = 'WORK_SESSION' THEN %s ELSE %s END)",
            (PAIRING_WINDOW_HOURS["WORK_SESSION"], DEFAULT_WINDOW_HOURS),
        )
        return cur.rowcount


_SUMMARY_SQL = """
WITH affected AS (
    SELECT employee_email, MAX(employee_name) AS employee_name, shift_date
    FROM employee_break_logs
    WHERE %(since)s IS NULL OR updated_at >= %(since)s OR created_at >= %(since)s
    GROUP BY employee_email, shift_date
),
mins AS (   -- a row with a NULL start or end has a NULL duration and adds nothing (0)
    SELECT l.employee_email, l.shift_date,
           COALESCE(SUM(CASE WHEN l.break_type = 'WORK_SESSION'
                THEN ROUND(EXTRACT(EPOCH FROM (l.end_time - l.start_time)) / 60) END), 0)::int AS total_min,
           COALESCE(SUM(CASE WHEN l.break_type IN ('SHORT_BREAK', 'LUNCH', 'DINNER')
                THEN ROUND(EXTRACT(EPOCH FROM (l.end_time - l.start_time)) / 60) END), 0)::int AS break_min
    FROM employee_break_logs l
    JOIN affected a ON a.employee_email = l.employee_email AND a.shift_date = l.shift_date
    GROUP BY l.employee_email, l.shift_date
)
INSERT INTO employee_daily_summary
    (employee_email, employee_name, shift_date, total_time, break_time, working_time, updated_at)
SELECT a.employee_email, a.employee_name, a.shift_date,
       fmt_minutes(m.total_min), fmt_minutes(m.break_min),
       fmt_minutes(GREATEST(m.total_min - m.break_min, 0)), NOW()
FROM affected a
JOIN mins m ON m.employee_email = a.employee_email AND m.shift_date = a.shift_date
ON CONFLICT (employee_email, shift_date) DO UPDATE SET
    employee_name = EXCLUDED.employee_name, total_time = EXCLUDED.total_time,
    break_time = EXCLUDED.break_time, working_time = EXCLUDED.working_time,
    updated_at = NOW()
"""


def db_now() -> datetime:
    """The database clock (used to find the rows a run has just written)."""
    with _transaction() as cur:
        cur.execute("SELECT NOW()")
        return cur.fetchone()[0]


def refresh_daily_summary(since: datetime | None = None) -> int:
    """Fill / refresh employee_daily_summary from employee_break_logs.

    since=None rebuilds every day; otherwise only the employee-days that have a log row
    created or changed at/after `since`. Safe to run any number of times (no duplicates).
    Returns the number of summary rows written."""
    with _transaction() as cur:
        cur.execute(_SUMMARY_SQL, {"since": since})
        return cur.rowcount


def is_processed(message_id: str) -> bool:
    """True if this mail was already saved (lets the daily job skip it)."""
    with _transaction() as cur:
        cur.execute(
            "SELECT 1 FROM employee_break_logs "
            "WHERE start_message_id = %s OR end_message_id = %s LIMIT 1",
            (message_id, message_id),
        )
        return cur.fetchone() is not None