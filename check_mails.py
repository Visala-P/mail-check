"""
check_mails.py  -  READ-ONLY test tool. Changes no code, no mail, no database.

Prints every mail received in the Inbox between a start time and an end time
(read or unread), in your local time (WORKER_TIMEZONE, default Asia/Kolkata).

Run from the project folder (with .venv active):

    python check_mails.py "2026-12-15 11:15" "2026-12-16 11:15"

Optional:
    --classify   also show what Ollama decides for each mail (break type / action)
    --db         also show whether each mail is already saved in employee_break_logs
"""

import argparse
import os
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

from app.services.mail_service import MailService  # noqa: E402


def parse_local(text: str, tz: ZoneInfo) -> datetime:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), fmt).replace(tzinfo=tz)
        except ValueError:
            pass
    raise SystemExit(f"Cannot read time {text!r}. Use: YYYY-MM-DD HH:MM  (example: 2026-12-15 11:15)")


def to_graph(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> None:
    ap = argparse.ArgumentParser(description="Print all mails received between two times.")
    ap.add_argument("start", help='start time, local, e.g. "2026-12-15 11:15"')
    ap.add_argument("end", help='end time, local, e.g. "2026-12-16 11:15"')
    ap.add_argument("--classify", action="store_true", help="show Ollama's decision for each mail")
    ap.add_argument("--db", action="store_true", help="show if each mail is already saved in the table")
    args = ap.parse_args()

    tz = ZoneInfo(os.environ.get("WORKER_TIMEZONE", "Asia/Kolkata"))
    start, end = parse_local(args.start, tz), parse_local(args.end, tz)

    mail = MailService()
    messages = mail.list_received_between(to_graph(start), to_graph(end))
    messages.sort(key=lambda m: m.get("receivedDateTime") or "")

    print(f"\nWindow : {start:%Y-%m-%d %H:%M}  ->  {end:%Y-%m-%d %H:%M}  ({tz.key})")
    print(f"Found  : {len(messages)} mail(s)\n")

    parse_break_mail = is_processed = None
    if args.classify:
        from app.processors.break_parser import parse_break_mail
    if args.db:
        from app.db.break_repository import is_processed

    for i, m in enumerate(messages, 1):
        received = datetime.fromisoformat(m["receivedDateTime"].replace("Z", "+00:00")).astimezone(tz)
        sender = (m.get("from") or {}).get("emailAddress", {}).get("address", "?")
        subject = m.get("subject") or "(No subject)"
        body = (m.get("body") or {}).get("content") or m.get("bodyPreview") or ""
        print(f"{i:>3}. {received:%Y-%m-%d %H:%M:%S}  from {sender}")
        print(f"     subject : {subject}")
        print(f"     read    : {m.get('isRead')}")
        if args.classify:
            try:
                print(f"     model   : {parse_break_mail(subject, body) or 'not a break mail'}")
            except Exception as exc:  # show the problem, keep going
                print(f"     model   : ERROR {type(exc).__name__}: {exc}")
        if args.db:
            mid = m.get("internetMessageId") or m.get("id")
            print(f"     in table: {'yes' if is_processed(mid) else 'no'}")
        print()


if __name__ == "__main__":
    main()
