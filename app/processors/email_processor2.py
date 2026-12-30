# """
# app/processors/email_processor2.py
# ---------------------------------
# ALL email processing lives here.
#
# The worker calls EmailProcessor.process(message) for each unread mail.
#
#     * Return normally  -> the worker marks the mail as READ.
#     * Raise any error  -> the mail stays UNREAD and is retried later
#                           (after WORKER_MAX_ATTEMPTS failures it is tagged
#                           with WORKER_FAILED_CATEGORY and marked read).
#
# Put your business logic in `handle()`. The mail has already been turned
# into an `IncomingEmail` with plain-text body and downloaded attachments.
#
# Tip: make handle() safe to run twice for the same mail (for example,
# skip if `email.internet_message_id` is already in your database). If the
# service restarts after processing but before marking read, the mail will
# be processed again.
# """
#
# from __future__ import annotations
#
# import base64
# import html
# import logging
# import re
# from dataclasses import dataclass, field
# from html.parser import HTMLParser
#
# from app.db import break_repository
# from app.processors.break_parser2 import parse_break_subject, parse_graph_time
# from app.services.mail_service import MailService
# from app.settings import get_settings
#
# logger = logging.getLogger(__name__)
#
#
# # ----------------------------------------------------------------------
# # Data passed to your logic
# # ----------------------------------------------------------------------
# @dataclass
# class Attachment:
#     name: str
#     content_type: str
#     size: int
#     content: bytes = field(repr=False)
#
#
# @dataclass
# class IncomingEmail:
#     id: str
#     internet_message_id: str
#     conversation_id: str
#     subject: str
#     sender_name: str
#     sender_email: str
#     to: list[str]
#     cc: list[str]
#     received_at: str
#     body_html: str = field(repr=False)
#     body_text: str = field(repr=False)
#     categories: list[str] = field(default_factory=list)
#     attachments: list[Attachment] = field(default_factory=list)
#
#
# class ProcessingError(RuntimeError):
#     """Raise this (or any exception) to leave the mail unread for retry."""
#
#
# # ----------------------------------------------------------------------
# # Processor
# # ----------------------------------------------------------------------
# class EmailProcessor:
#     def __init__(self, mail_service: MailService):
#         self.mail = mail_service
#
#     def process(self, message: dict) -> None:
#         """Entry point used by the worker. Do not mark read here."""
#         email = self._parse(message)
#         if message.get("hasAttachments"):
#             email.attachments = self._load_attachments(email.id)
#
#         logger.info(
#             "Processing '%s' from %s (%d attachment(s))",
#             email.subject, email.sender_email, len(email.attachments),
#         )
#         self.handle(email)
#
#     # ------------------------------------------------------------------
#     # >>> YOUR BUSINESS LOGIC GOES HERE <<<
#     # ------------------------------------------------------------------
#     def handle(self, email: IncomingEmail) -> None:
#         """
#         Do the real work for one mail. Examples of what goes here:
#           - read email.subject / email.body_text
#           - use email.attachments (name, content_type, content bytes)
#           - call your APIs / AI model / database
#           - reply with self.mail.send_email(...)
#
#         Raise an exception if the mail could not be processed.
#         """
#         parsed = parse_break_subject(email.subject)
#         if parsed is None:
#             logger.info("Not a break mail, ignored: %r from %s",
#                         email.subject, email.sender_email)
#             return  # returns normally -> the worker marks it read
#         break_type, action = parsed
#
#         mailbox = get_settings().mailbox.lower()
#         employee = email.sender_email
#         if not employee or employee == mailbox:
#             logger.info("Ignoring break-looking mail from %r.", employee)
#             return
#         if not email.received_at:
#             raise ProcessingError(f"Mail {email.id} has no received time.")
#
#         # First Cc that is not the employee or this mailbox = reporting manager.
#         manager = next((c for c in email.cc if c not in (employee, mailbox)), None)
#
#         result = break_repository.record_event(
#             employee_email=employee,
#             employee_name=email.sender_name,
#             manager_email=manager,
#             break_type=break_type,
#             action=action,
#             event_time=parse_graph_time(email.received_at),
#             message_id=email.internet_message_id or email.id,
#         )
#         logger.info("%s %s %s at %s -> %s", employee, break_type, action,
#                     email.received_at, result)
#
#     # ------------------------------------------------------------------
#     # Helpers
#     # ------------------------------------------------------------------
#     def _parse(self, message: dict) -> IncomingEmail:
#         sender = (message.get("from") or message.get("sender") or {}).get("emailAddress", {})
#         body = message.get("body") or {}
#         content = body.get("content") or ""
#         is_html = (body.get("contentType") or "").lower() == "html"
#
#         return IncomingEmail(
#             id=message["id"],
#             internet_message_id=message.get("internetMessageId") or "",
#             conversation_id=message.get("conversationId") or "",
#             subject=message.get("subject") or "(No subject)",
#             sender_name=sender.get("name") or "",
#             sender_email=(sender.get("address") or "").lower(),
#             to=_addresses(message.get("toRecipients")),
#             cc=_addresses(message.get("ccRecipients")),
#             received_at=message.get("receivedDateTime") or "",
#             body_html=content if is_html else "",
#             body_text=html_to_text(content) if is_html else content.strip(),
#             categories=list(message.get("categories") or []),
#         )
#
#     def _load_attachments(self, message_id: str) -> list[Attachment]:
#         result = []
#         for item in self.mail.list_attachments(message_id):
#             kind = item.get("@odata.type", "")
#             name = item.get("name") or "attachment"
#
#             if kind != "#microsoft.graph.fileAttachment":
#                 # Attached Outlook items / cloud links are not files.
#                 logger.info("Skipping non-file attachment %r (%s)", name, kind)
#                 continue
#             if item.get("isInline"):
#                 continue  # signature logos and embedded images
#
#             if item.get("contentBytes"):
#                 content = base64.b64decode(item["contentBytes"])
#             else:
#                 content = self.mail.get_attachment_bytes(message_id, item["id"])
#
#             result.append(Attachment(
#                 name=name,
#                 content_type=item.get("contentType") or "application/octet-stream",
#                 size=len(content),
#                 content=content,
#             ))
#         return result
#
#
# def _addresses(recipients) -> list[str]:
#     return [
#         (r.get("emailAddress", {}).get("address") or "").lower()
#         for r in recipients or []
#         if r.get("emailAddress", {}).get("address")
#     ]
#
#
# class _TextExtractor(HTMLParser):
#     _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table"}
#     _SKIP = {"style", "script", "head", "title"}
#
#     def __init__(self):
#         super().__init__(convert_charrefs=True)
#         self.parts: list[str] = []
#         self._skip = 0
#
#     def handle_starttag(self, tag, attrs):
#         if tag in self._SKIP:
#             self._skip += 1
#         elif tag in self._BLOCK:
#             self.parts.append("\n")
#
#     def handle_endtag(self, tag):
#         if tag in self._SKIP and self._skip:
#             self._skip -= 1
#         elif tag in self._BLOCK:
#             self.parts.append("\n")
#
#     def handle_data(self, data):
#         if not self._skip:
#             self.parts.append(data)
#
#
# def html_to_text(markup: str) -> str:
#     parser = _TextExtractor()
#     try:
#         parser.feed(markup)
#         parser.close()
#         text = "".join(parser.parts)
#     except Exception:
#         text = html.unescape(re.sub(r"<[^>]+>", " ", markup))
#     text = text.replace("\xa0", " ")
#     text = re.sub(r"[ \t]+", " ", text)
#     text = re.sub(r"\s*\n\s*", "\n", text)
#     return text.strip()
