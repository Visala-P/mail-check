"""
app/services/mail_service.py
----------------------------
Microsoft Graph mail operations for the configured mailbox.

Every request:
* gets a valid token from app.auth.token_store (refreshed before expiry),
* retries once with a fresh token after HTTP 401,
* backs off and retries on 429 / 5xx (honouring Retry-After) for safe
  requests. sendMail is only retried when Graph says it did NOT accept
  the message (429 / 503), so mails are never sent twice.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import threading
import time
from urllib.parse import quote

import requests

from app.auth.token_store import get_access_token
from app.settings import get_settings

logger = logging.getLogger(__name__)

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
TIMEOUT = 60
MAX_ATTEMPTS = 4
SAFE_RETRY_CODES = {429, 500, 502, 503, 504}
SEND_RETRY_CODES = {429, 503}
MAX_INLINE_ATTACHMENT_BYTES = 3 * 1024 * 1024

MESSAGE_FIELDS = (
    "id,subject,from,sender,toRecipients,ccRecipients,replyTo,"
    "receivedDateTime,body,bodyPreview,hasAttachments,isRead,"
    "internetMessageId,conversationId,categories,importance"
)


class GraphError(RuntimeError):
    def __init__(self, method: str, url: str, status_code: int | None, detail: str):
        self.status_code = status_code
        super().__init__(
            f"Microsoft Graph {method} {url.split('?')[0]} failed "
            f"({status_code if status_code is not None else 'network'}): {detail}"
        )


class MailService:
    def __init__(self, mailbox: str | None = None):
        self.mailbox = mailbox or get_settings().mailbox
        self._base = f"{GRAPH_BASE_URL}/users/{quote(self.mailbox, safe='@')}"
        self._local = threading.local()

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------
    def _http(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = requests.Session()
        return session

    def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
        headers: dict | None = None,
        retry_codes: set[int] = SAFE_RETRY_CODES,
        retry_network_errors: bool = True,
        raw: bool = False,
    ):
        url = path_or_url if path_or_url.startswith("https://") else self._base + path_or_url
        rejected = None
        auth_retried = False

        for attempt in range(1, MAX_ATTEMPTS + 1):
            token = get_access_token(rejected_token=rejected)
            rejected = None
            request_headers = {"Authorization": f"Bearer {token}", **(headers or {})}

            try:
                response = self._http().request(
                    method, url, params=params, json=json,
                    headers=request_headers, timeout=TIMEOUT,
                )
            except requests.ConnectTimeout as exc:
                # Never reached Graph, so it is always safe to retry.
                if attempt == MAX_ATTEMPTS:
                    raise GraphError(method, url, None, str(exc)) from exc
                time.sleep(2 * attempt)
                continue
            except requests.RequestException as exc:
                if not retry_network_errors or attempt == MAX_ATTEMPTS:
                    raise GraphError(method, url, None, str(exc)) from exc
                time.sleep(2 * attempt)
                continue

            status = response.status_code

            if status == 401 and not auth_retried:
                auth_retried = True
                rejected = token
                continue

            if status in retry_codes and attempt < MAX_ATTEMPTS:
                wait = _retry_after(response, default=2 * attempt)
                logger.warning("Graph returned %s; retrying in %ss.", status, wait)
                time.sleep(wait)
                continue

            if status >= 400:
                raise GraphError(method, url, status, response.text[:1000])

            if raw:
                return response.content
            if status == 204 or not response.content:
                return {}
            return response.json()

        raise GraphError(method, url, None, "gave up after retries")

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------
    def list_unread(self, limit: int = 10) -> list[dict]:
        """Unread Inbox messages, oldest first, at most `limit`."""
        params = {
            # Graph requires the $orderby property to appear first in
            # $filter, otherwise it rejects the query as too complex.
            "$filter": "receivedDateTime ge 1900-01-01T00:00:00Z and isRead eq false",
            "$orderby": "receivedDateTime asc",
            "$top": min(limit, 100),
            "$select": MESSAGE_FIELDS,
        }
        messages: list[dict] = []
        result = self._request("GET", "/mailFolders/inbox/messages", params=params)

        while True:
            messages.extend(result.get("value", []))
            next_link = result.get("@odata.nextLink")
            if len(messages) >= limit or not next_link:
                break
            result = self._request("GET", next_link)

        return messages[:limit]

    def list_received_between(self, start_iso: str, end_iso: str) -> list[dict]:
        """ALL Inbox messages (read or unread) with start <= receivedDateTime < end,
        oldest first. Times are UTC like '2026-12-15T05:00:00Z'."""
        params = {
            # Graph requires the $orderby property to appear first in $filter.
            "$filter": f"receivedDateTime ge {start_iso} and receivedDateTime lt {end_iso}",
            "$orderby": "receivedDateTime asc",
            "$top": 100,
            "$select": MESSAGE_FIELDS,
        }
        messages: list[dict] = []
        result = self._request("GET", "/mailFolders/inbox/messages", params=params)
        while True:
            messages.extend(result.get("value", []))
            next_link = result.get("@odata.nextLink")
            if not next_link:
                break
            result = self._request("GET", next_link)
        return messages

    def get_message(self, message_id: str) -> dict:
        return self._request("GET", f"/messages/{_id(message_id)}",
                             params={"$select": MESSAGE_FIELDS})

    def list_attachments(self, message_id: str) -> list[dict]:
        """Attachment list; fileAttachment items include contentBytes."""
        result = self._request("GET", f"/messages/{_id(message_id)}/attachments")
        return result.get("value", [])

    def get_attachment_bytes(self, message_id: str, attachment_id: str) -> bytes:
        return self._request(
            "GET",
            f"/messages/{_id(message_id)}/attachments/{_id(attachment_id)}/$value",
            raw=True,
        )

    # ------------------------------------------------------------------
    # Updating
    # ------------------------------------------------------------------
    def mark_as_read(self, message_id: str) -> None:
        self._request("PATCH", f"/messages/{_id(message_id)}", json={"isRead": True})

    def mark_as_failed(self, message_id: str, category: str,
                       existing_categories: list[str] | None = None) -> None:
        """Tag the mail with an Outlook category and mark it read so it
        stops blocking the queue but stays easy to find."""
        categories = list(existing_categories or [])
        if category and category not in categories:
            categories.append(category)
        self._request("PATCH", f"/messages/{_id(message_id)}",
                      json={"isRead": True, "categories": categories})

    # ------------------------------------------------------------------
    # Sending (for replies / notifications from the processor)
    # ------------------------------------------------------------------
    def send_email(self, to, subject: str, html_content: str, cc=None,
                   attachments=None, save_to_sent_items: bool = True) -> None:
        """attachments: iterable of (filename, bytes_or_str)."""
        to_list = _recipients(to)
        if not to_list:
            raise ValueError(f"send_email({subject!r}): no 'to' recipients.")

        message = {
            "subject": subject,
            "body": {"contentType": "HTML", "content": html_content},
            "toRecipients": to_list,
        }
        cc_list = _recipients(cc)
        if cc_list:
            message["ccRecipients"] = cc_list
        attachment_list = _attachments(attachments)
        if attachment_list:
            message["attachments"] = attachment_list

        self._request(
            "POST", "/sendMail",
            json={"message": message, "saveToSentItems": save_to_sent_items},
            retry_codes=SEND_RETRY_CODES,
            retry_network_errors=False,  # a read timeout may already have sent it
        )
        logger.info("Email sent to %s: %s", to, subject)


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def _id(value: str) -> str:
    if not value:
        raise ValueError("An ID is required.")
    return quote(value, safe="")


def _retry_after(response: requests.Response, default: int) -> int:
    try:
        return max(1, min(int(response.headers.get("Retry-After", default)), 60))
    except ValueError:
        return default


def _recipients(addresses) -> list[dict]:
    if not addresses:
        return []
    if isinstance(addresses, str):
        addresses = [addresses]
    output, seen = [], set()
    for address in addresses:
        address = (address or "").strip()
        if address and address.lower() not in seen:
            seen.add(address.lower())
            output.append({"emailAddress": {"address": address}})
    return output


def _attachments(attachments) -> list[dict]:
    output, total = [], 0
    for filename, content in attachments or []:
        if isinstance(content, str):
            content = content.encode("utf-8")
        total += len(content)
        output.append({
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": filename,
            "contentType": mimetypes.guess_type(filename)[0] or "application/octet-stream",
            "contentBytes": base64.b64encode(content).decode("ascii"),
        })
    if total > MAX_INLINE_ATTACHMENT_BYTES:
        logger.warning("Attachments total %.1f MB; Graph's 3 MB inline limit "
                       "may be exceeded.", total / 1024 / 1024)
    return output
