"""
app/settings.py
---------------
One place for every setting the project uses.

Mailbox credentials come from AWS Secrets Manager by default, or the
environment when USE_AWS_SECRETS is false. Worker tuning values may come
from AWS, .env or the environment.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path

from app.aws_secrets import SecretsConfigError, load_configuration

__all__ = ["Settings", "SecretsConfigError", "get_settings", "PROJECT_ROOT"]

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# These must be present and non-empty in the selected configuration source.
REQUIRED_CONFIG_KEYS = (
    "AISUBREVIEW_TENANT_ID",
    "AISUBREVIEW_CLIENT_ID",
    "AISUBREVIEW_CLIENT_SECRET",
    "AISUBREVIEW_REDIRECT_URI",
    "AISUBREVIEW_USER_EMAIL",
)


@dataclass(frozen=True)
class Settings:
    # Microsoft Graph (from AWS Secrets Manager)
    tenant_id: str
    client_id: str
    client_secret: str = field(repr=False)  # never printed in logs
    redirect_uri: str
    mailbox: str

    # Token storage
    token_file: Path

    # Worker
    poll_interval: int        # seconds to wait when the inbox is empty
    batch_size: int           # unread messages fetched per poll
    max_workers: int          # messages processed in parallel
    max_attempts: int         # failures before a mail is parked (0 = never)
    retry_delay: int          # base seconds before retrying a failed mail
    failed_category: str      # Outlook category for parked mails
    active_start: time | None
    active_end: time | None
    timezone: str

    # PostgreSQL (break tracking). Values come from .env or AWS.
    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = ""
    db_user: str = ""
    db_password: str = field(default="", repr=False)


def _int(name: str, default: int, minimum: int = 0) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        logger.warning("%s=%r is not a number; using %s.", name, raw, default)
        return default


def _hhmm(name: str) -> time | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%H:%M").time()
    except ValueError:
        logger.warning("%s=%r is not HH:MM; ignoring it.", name, raw)
        return None


_settings: Settings | None = None
_lock = threading.Lock()


def get_settings() -> Settings:
    """Load configuration once and return typed settings.

    Raises SecretsConfigError if configuration cannot be loaded or a
    required key is missing.
    """
    global _settings

    with _lock:
        if _settings is not None:
            return _settings

        load_configuration(required_aws_keys=list(REQUIRED_CONFIG_KEYS))

        env = os.environ
        _settings = Settings(
            tenant_id=env["AISUBREVIEW_TENANT_ID"].strip(),
            client_id=env["AISUBREVIEW_CLIENT_ID"].strip(),
            client_secret=env["AISUBREVIEW_CLIENT_SECRET"].strip(),
            redirect_uri=env["AISUBREVIEW_REDIRECT_URI"].strip(),
            mailbox=env["AISUBREVIEW_USER_EMAIL"].strip(),
            token_file=Path(
                (env.get("GRAPH_TOKEN_FILE") or "").strip()
                or PROJECT_ROOT / "aireports_token.json"
            ),
            poll_interval=_int("WORKER_POLL_INTERVAL_SECONDS", 10, minimum=1),
            batch_size=min(_int("WORKER_BATCH_SIZE", 10, minimum=1), 50),
            # 1 by default: break START/END mails must be handled in order.
            max_workers=_int("WORKER_MAX_WORKERS", 1, minimum=1),
            max_attempts=_int("WORKER_MAX_ATTEMPTS", 3, minimum=0),
            retry_delay=_int("WORKER_RETRY_DELAY_SECONDS", 60, minimum=0),
            failed_category=(
                env.get("WORKER_FAILED_CATEGORY") or "Processing Failed"
            ).strip(),
            active_start=_hhmm("WORKER_ACTIVE_START"),
            active_end=_hhmm("WORKER_ACTIVE_END"),
            timezone=(env.get("WORKER_TIMEZONE") or "Asia/Kolkata").strip(),
            db_host=(env.get("PGHOST") or "localhost").strip(),
            db_port=_int("PGPORT", 5432, minimum=1),
            db_name=(env.get("PGDATABASE") or "").strip(),
            db_user=(env.get("PGUSER") or "").strip(),
            db_password=env.get("PGPASSWORD") or "",
        )
        return _settings


def reset_for_tests() -> None:
    global _settings
    with _lock:
        _settings = None
