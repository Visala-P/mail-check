"""
app/auth/token_store.py
-----------------------
Microsoft Graph token handling for the mailbox.

* Tokens live in a JSON file (GRAPH_TOKEN_FILE, default
  <project>/aireports_token.json) holding access_token, refresh_token
  and expires_at.
* get_access_token() returns the saved access token while it is valid
  and refreshes it a few minutes BEFORE it expires.
* If Graph rejects a token (HTTP 401), call
  get_access_token(rejected_token=<that token>) to force a refresh.
  When several threads hit 401 at once, only one refresh happens.
* If the refresh token itself is dead (expired/revoked), a
  ReauthenticationRequired error is raised. Run:
      python -m app.auth.sign_in
  The running worker picks up the new token file automatically.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone

import requests

from app.settings import get_settings

logger = logging.getLogger(__name__)

GRAPH_SCOPES = "https://graph.microsoft.com/.default offline_access"
REFRESH_BUFFER = timedelta(minutes=5)

_lock = threading.Lock()


class TokenError(RuntimeError):
    """A token could not be obtained right now (often temporary)."""


class ReauthenticationRequired(TokenError):
    """Interactive sign-in is needed: run `python -m app.auth.sign_in`."""


# ----------------------------------------------------------------------
# File storage
# ----------------------------------------------------------------------
def load_tokens() -> dict | None:
    path = get_settings().token_file
    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise TokenError(f"Cannot read token file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise TokenError(f"Token file {path} does not contain a JSON object.")
    return data


def save_tokens(data: dict) -> dict:
    """Atomically write the token file (owner-only on Linux)."""
    path = get_settings().token_file
    path.parent.mkdir(parents=True, exist_ok=True)

    data = dict(data)
    expires_in = int(data.get("expires_in", 3600))
    data["expires_at"] = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    ).isoformat()

    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent), prefix=".graph_token_", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2)
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    return data


def is_expired(expires_at, buffer: timedelta = REFRESH_BUFFER) -> bool:
    """True if missing, unreadable, or expiring within `buffer`."""
    if not expires_at:
        return True
    try:
        expiry = datetime.fromisoformat(str(expires_at))
    except (TypeError, ValueError):
        return True
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= expiry - buffer


# ----------------------------------------------------------------------
# Microsoft identity platform
# ----------------------------------------------------------------------
def token_endpoint() -> str:
    tenant = get_settings().tenant_id
    return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"


def request_token(grant: dict) -> dict:
    """POST to the token endpoint. Used for refresh and for first sign-in."""
    settings = get_settings()
    payload = {
        "client_id": settings.client_id,
        "client_secret": settings.client_secret,
        "scope": GRAPH_SCOPES,
        **grant,
    }

    try:
        response = requests.post(token_endpoint(), data=payload, timeout=30)
    except requests.RequestException as exc:
        raise TokenError(f"Token request failed: {exc}") from exc

    try:
        body = response.json()
    except ValueError:
        body = {}

    if response.status_code == 200 and body.get("access_token"):
        return body

    error = body.get("error") or f"HTTP {response.status_code}"
    description = (body.get("error_description") or response.text or "")[:300]

    if error in ("invalid_grant", "interaction_required", "consent_required"):
        raise ReauthenticationRequired(
            f"Microsoft rejected the refresh token ({error}). "
            f"Sign in again with: python -m app.auth.sign_in. {description}"
        )
    raise TokenError(f"Token request failed ({error}): {description}")


def _refresh(refresh_token: str) -> str:
    settings = get_settings()
    grant = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    if settings.redirect_uri:
        grant["redirect_uri"] = settings.redirect_uri

    data = request_token(grant)
    # Microsoft usually rotates the refresh token; keep the old one if not.
    data.setdefault("refresh_token", refresh_token)
    save_tokens(data)
    logger.info("Graph access token refreshed and saved.")
    return data["access_token"]


# ----------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------
def get_access_token(rejected_token: str | None = None) -> str:
    """
    Return a valid access token.

    rejected_token: pass the token Graph just answered 401 for. The token
    is refreshed unless another thread already replaced it.
    """
    with _lock:
        data = load_tokens()
        if not data:
            raise ReauthenticationRequired(
                f"Token file not found: {get_settings().token_file}. "
                "Run: python -m app.auth.sign_in"
            )

        access_token = data.get("access_token")
        already_replaced = bool(rejected_token) and access_token != rejected_token

        if access_token and (already_replaced or (
            not rejected_token and not is_expired(data.get("expires_at"))
        )):
            return access_token

        refresh_token = data.get("refresh_token")
        if not refresh_token:
            raise ReauthenticationRequired(
                "No refresh token in the token file. "
                "Run: python -m app.auth.sign_in"
            )

        if rejected_token:
            logger.warning("Graph rejected the access token; refreshing.")
        else:
            logger.info("Access token expired or expiring soon; refreshing.")
        return _refresh(refresh_token)
