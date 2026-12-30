# """
# app/processors/break_parser2.py
# ------------------------------
# Turns a mail subject such as "RE: Short Break - Start" into
# ("SHORT_BREAK", "START"). Returns None when the subject is not a break mail.
# """
#
# from __future__ import annotations
#
# import re
# from datetime import datetime, timezone
#
# SHORT_BREAK = "SHORT_BREAK"
# LUNCH = "LUNCH"
# START = "START"
# END = "END"
#
# _REPLY_PREFIX = re.compile(r"^\s*((re|fw|fwd)\s*:\s*)+", re.IGNORECASE)
#
# _LUNCH_WORDS = {"lunch"}
# _SHORT_WORDS = {"short", "break", "breaks"}
# _START_WORDS = {"start", "starts", "started", "begin", "begins", "out"}
# _END_WORDS = {"end", "ends", "ended", "over", "back", "in"}
#
#
# def parse_break_subject(subject: str | None) -> tuple[str, str] | None:
#     """Return (break_type, action) or None if this is not a break mail."""
#     text = _REPLY_PREFIX.sub("", subject or "").lower()
#     words = set(re.sub(r"[^a-z0-9]+", " ", text).split())
#
#     if words & _LUNCH_WORDS:
#         break_type = LUNCH
#     elif words & _SHORT_WORDS:
#         break_type = SHORT_BREAK
#     else:
#         return None
#
#     is_start = bool(words & _START_WORDS)
#     is_end = bool(words & _END_WORDS)
#     if is_start == is_end:      # neither, or contradictory ("start ... end")
#         return None
#     return break_type, (START if is_start else END)

#
# def parse_graph_time(value: str) -> datetime:
#     """Graph's receivedDateTime ('2026-06-11T15:07:00Z') -> aware datetime."""
#     parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
#     if parsed.tzinfo is None:
#         parsed = parsed.replace(tzinfo=timezone.utc)
#     return parsed
