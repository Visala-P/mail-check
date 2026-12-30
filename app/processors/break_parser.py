"""
app/processors/break_parser.py
------------------------------
Uses a local Ollama model to read an employee's email (subject + start of
body) and decide:  type (SHORT_BREAK / LUNCH / DINNER / WORK_SESSION)  and
action (START / END).  WORK_SESSION = login (START) / logout (END).

parse_break_mail() returns (break_type, action), or None if the mail is not
about a break. If Ollama is unreachable it raises OllamaError, so the worker
leaves the mail unread and retries it later (the mail is never lost).
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from functools import lru_cache

import requests
from dotenv import load_dotenv

load_dotenv()   # so OLLAMA_* in .env are visible even though this module loads first

SHORT_BREAK = "SHORT_BREAK"
LUNCH = "LUNCH"
DINNER = "DINNER"
WORK_SESSION = "WORK_SESSION"   # login (START) / logout (END)
ANY_BREAK = "ANY_BREAK"         # "Back" / "END": ends whichever break is open (short break, lunch or dinner)
START = "START"
END = "END"

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.1:8b")
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT_SECONDS", "60"))

_SCHEMA = {
    "type": "object",
    "properties": {
        "break_type": {"type": "string", "enum": [SHORT_BREAK, LUNCH, DINNER, WORK_SESSION, "NONE"]},
        "action": {"type": "string", "enum": [START, END, "NONE"]},
    },
    "required": ["break_type", "action"],
}

_PROMPT = """You classify emails sent by employees to an attendance and break-tracking mailbox.
You get the email SUBJECT and the start of the BODY (often empty).
Decide:
- break_type:
    LUNCH         = lunch break
    DINNER        = dinner break
    SHORT_BREAK   = tea/coffee/short/other break
    WORK_SESSION  = login, logout, check-in, check-out, signing in/out, starting or ending the work day
    NONE          = anything else
- action:
    START = beginning something: going on break ("going for lunch", "on short break", "stepping out for tea"),
            or "login", "check in", "logged in", "starting work"
    END   = finishing something: back from break ("back from lunch", "break over", "I'm back"),
            or "logout", "check out", "logged out", "signing off", "done for the day"
Rules:
- The subject is the main signal. Use the body when the subject is missing, vague or unrelated.
- "out for lunch" or "out for tea" is a break START, not a logout.
- If they say they are leaving AND when they will be back ("going for break, back in 15 mins"), the action is START.
- Ignore signatures, greetings, "Thanks/Regards" and quoted older messages.
- Use DINNER only when dinner is mentioned. Use LUNCH only when lunch (or a meal other than dinner) is mentioned. Any other break is SHORT_BREAK.
- A subject that is only "Login", "Log in", "Logout", "Log out", "Check in" or "Check out" is clear: classify it, do not answer NONE.
- Answer NONE for both fields only when the email is clearly not about attendance or breaks.

Examples (SUBJECT | BODY -> break_type, action):
Login | (empty) -> WORK_SESSION, START
Log in | (empty) -> WORK_SESSION, START
Check in | (empty) -> WORK_SESSION, START
Good morning | logged in now -> WORK_SESSION, START
Logout | (empty) -> WORK_SESSION, END
Check out | (empty) -> WORK_SESSION, END
Signing off | done for the day -> WORK_SESSION, END
Short Break Start | (empty) -> SHORT_BREAK, START
Short Break End | (empty) -> SHORT_BREAK, END
Update | back from my break -> SHORT_BREAK, END
Update | going for tea -> SHORT_BREAK, START
Lunch Start | (empty) -> LUNCH, START
RE: Lunch End | (empty) -> LUNCH, END
Update | out for lunch -> LUNCH, START
Dinner Break Start | (empty) -> DINNER, START
Dinner Break End | (empty) -> DINNER, END
Update | going for dinner -> DINNER, START
Meeting notes | please review the document -> NONE, NONE
Answer with JSON only."""

_QUOTED_REPLY = re.compile(
    r"^(from:|sent:|to:|-{2,}\s*original message|on .{5,120} wrote:|_{5,}|-{5,})",
    re.IGNORECASE,
)


# Subjects that are clear without asking the model.
_BARE_BACK = re.compile(
    r"(i am |i m |im |am )?back( now| again| online| at work| to work| at desk| at my desk"
    r"| to desk| from (the |my )?break)?"
)
_BARE_END = re.compile(r"end|ended|break (end|ended|ends|over)|end (of )?break")
_BARE_START = {
    "break": SHORT_BREAK, "short break": SHORT_BREAK, "tea break": SHORT_BREAK,
    "coffee break": SHORT_BREAK, "lunch": LUNCH, "lunch break": LUNCH,
    "dinner": DINNER, "dinner break": DINNER,
}
_DINNER_START = re.compile(r"dinner( break)? (start|started|starts|starting)|(start|starting) dinner( break)?")
_DINNER_END = re.compile(r"dinner( break)? (end|ended|ends|over|done|finished|completed)|end dinner( break)?"
                         r"|back from (the |my )?dinner( break)?")
_BACK_WORD = re.compile(r"\bback\b")
_NAMED_BREAK = re.compile(r"\b(short|tea|coffee|snacks?|lunch|dinner|meal)\b")


def _clear_subject(subject: str) -> tuple[str, str] | None:
    """'Back' / 'I'm back!' / 'END' -> end of any open break. 'Short Break' / 'Lunch' alone -> start."""
    without_reply = re.sub(r"^((re|fw|fwd)\s*:\s*)+", "", subject)
    words = " ".join(re.sub(r"[^a-z0-9]+", " ", without_reply).split())
    if _BARE_BACK.fullmatch(words) or _BARE_END.fullmatch(words):
        return ANY_BREAK, END
    if _DINNER_START.fullmatch(words):
        return DINNER, START
    if _DINNER_END.fullmatch(words):
        return DINNER, END
    if without_reply == subject and words in _BARE_START:   # not for replies ("RE: Short Break")
        return _BARE_START[words], START
    return None


def _which_break(result: tuple[str, str] | None, text: str) -> tuple[str, str] | None:
    """The model calls every unnamed break SHORT_BREAK. "Back - Ravi" does not say which
    break ended, so let the database look for the one that is open."""
    if result == (SHORT_BREAK, END) and _BACK_WORD.search(text) and not _NAMED_BREAK.search(text):
        return ANY_BREAK, END
    return result


class OllamaError(RuntimeError):
    """Ollama could not be reached or returned something unusable."""


def latest_reply_text(body: str | None, limit: int = 500) -> str:
    """Only what the employee typed: stop at quoted history, cap the length."""
    kept = []
    for line in (body or "").splitlines():
        s = line.strip()
        if s.startswith(">") or _QUOTED_REPLY.match(s):
            break
        kept.append(s)
    return " ".join(" ".join(kept).split())[:limit]


def parse_break_mail(subject: str | None, body: str | None = None) -> tuple[str, str] | None:
    """Return (break_type, action), or None if this is not a break mail.
    break_type is ANY_BREAK for a plain "Back" or "END" (it does not say which break ended).
    Raises OllamaError if the model is unavailable (mail is then retried)."""
    subject_key = " ".join((subject or "").lower().split())
    body_key = latest_reply_text(body).lower()
    if not subject_key and not body_key:
        return None
    # The subject decides first. Signatures / disclaimers in the body ("Software Developer,
    # Phone ...") confuse the model and made a plain "logout" come back as "not a break mail".
    if subject_key:
        result = _clear_subject(subject_key) or _classify(subject_key, "")
        if result:
            return _which_break(result, subject_key)
    if body_key:                       # subject says nothing: the typed text may (e.g. "Update")
        return _which_break(_classify(subject_key, body_key), f"{subject_key} {body_key}")
    return None


@lru_cache(maxsize=512)          # same subject + body is classified only once
def _classify(subject: str, body: str) -> tuple[str, str] | None:
    try:
        response = requests.post(
            f"{OLLAMA_URL}/api/chat",
            json={
                "model": OLLAMA_MODEL,
                "stream": False,
                "format": _SCHEMA,                      # forces valid JSON
                "options": {"temperature": 0, "seed": 1},
                "messages": [
                    {"role": "system", "content": _PROMPT},
                    {"role": "user",
                     "content": f"SUBJECT: {subject}\nBODY: {body or '(empty)'}"},
                ],
            },
            timeout=OLLAMA_TIMEOUT,
        )
        response.raise_for_status()
        data = json.loads(response.json()["message"]["content"])
    except (requests.RequestException, KeyError, ValueError) as exc:
        raise OllamaError(f"Ollama classification failed: {exc}") from exc

    break_type, action = data.get("break_type"), data.get("action")
    if break_type not in (SHORT_BREAK, LUNCH, DINNER, WORK_SESSION) or action not in (START, END):
        return None
    return break_type, action


_SELF_TEST = [
    ("Login", "", (WORK_SESSION, START)),
    ("Logout", "", (WORK_SESSION, END)),
    ("Lunch Start", "", (LUNCH, START)),
    ("Short Break End", "", (SHORT_BREAK, END)),
    ("Meeting notes", "see doc", None),
]


def self_test() -> None:
    """Raise OllamaError if the configured model gets obvious mails wrong.
    Stops a too-small model from silently writing wrong rows."""
    for subject, body, expected in _SELF_TEST:
        got = _classify(subject.lower(), body.lower())
        if got != expected:
            raise OllamaError(
                f"Model '{OLLAMA_MODEL}' failed the self-test: subject {subject!r} gave "
                f"{got}, expected {expected}. Set OLLAMA_MODEL to a stronger model "
                f"(for example llama3.1:8b)."
            )


def parse_graph_time(value: str) -> datetime:
    """Graph's receivedDateTime ('2026-06-11T15:07:00Z') -> aware datetime."""
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed