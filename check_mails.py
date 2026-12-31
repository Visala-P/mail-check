"""
check_mails.py  -  READ-ONLY test tool (plus --demo mode for offline testing).

Run from the project folder (with .venv active):

    python check_mails.py "2026-12-15 11:15" "2026-12-16 11:15"
    python check_mails.py --demo
    python check_mails.py --demo --classify
    python check_mails.py --demo --process   (runs full EmailProcessor -> Ollama + DB!)
"""

import argparse
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def parse_local(text: str, tz: ZoneInfo) -> datetime:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), fmt).replace(tzinfo=tz)
        except ValueError:
            pass
    raise SystemExit(
        f"Cannot read time {text!r}. Use: YYYY-MM-DD HH:MM  (example: 2026-12-15 11:15)"
    )


def to_graph(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_demo_messages(tz: ZoneInfo) -> list[dict]:
    """Generate realistic Microsoft Graph-formatted sample emails for today."""
    base = datetime.now(tz).replace(hour=9, minute=0, second=0, microsecond=0)
    mailbox = os.environ.get("AIREPORTS_USER_EMAIL") or os.environ.get(
        "AISUBREVIEW_USER_EMAIL", "aireports@example.com"
    )

    samples = [
        ("demo-1", "Rahul Sharma", "rahul.sharma@example.com", 0, "Login", "Logging in for the day."),
        ("demo-2", "Rahul Sharma", "rahul.sharma@example.com", 135, "Short Break", "Taking a 15 min tea break."),
        ("demo-3", "Rahul Sharma", "rahul.sharma@example.com", 150, "Back from Short Break", "Back at my desk."),
        ("demo-4", "Rahul Sharma", "rahul.sharma@example.com", 270, "Lunch Break", "Going for lunch."),
        ("demo-5", "Rahul Sharma", "rahul.sharma@example.com", 315, "Back from Lunch", "Resuming work after lunch."),
        ("demo-6", "HR Updates", "hr@example.com", 400, "Holiday Calendar 2027", "Please find the updated holiday list."),
        ("demo-7", "Rahul Sharma", "rahul.sharma@example.com", 540, "Logout", "Logging out for the day. Total working hours: 9 hrs."),
    ]

    messages = []
    for msg_id, name, email, offset_mins, subject, body_text in samples:
        dt = base + timedelta(minutes=offset_mins)
        messages.append({
            "id": msg_id,
            "internetMessageId": f"<{msg_id}@demo.local>",
            "conversationId": f"conv-{msg_id}",
            "subject": subject,
            "from": {"emailAddress": {"name": name, "address": email}},
            "toRecipients": [{"emailAddress": {"name": "AI Reports", "address": mailbox}}],
            "ccRecipients": [{"emailAddress": {"name": "Manager", "address": "manager@example.com"}}],
            "receivedDateTime": to_graph(dt),
            "isRead": False,
            "hasAttachments": False,
            "body": {"contentType": "text", "content": body_text},
            "bodyPreview": body_text,
            "categories": [],
        })
    return messages


def main() -> None:
    ap = argparse.ArgumentParser(description="Print or demo-process mails between two times.")
    ap.add_argument("start", nargs="?", help='start time, local, e.g. "2026-12-15 11:15"')
    ap.add_argument("end", nargs="?", help='end time, local, e.g. "2026-12-16 11:15"')
    ap.add_argument("--demo", action="store_true", help="use offline sample emails instead of Microsoft Graph")
    ap.add_argument("--classify", action="store_true", help="show Ollama's decision for each mail")
    ap.add_argument("--db", action="store_true", help="show if each mail is already saved in the table")
    ap.add_argument("--process", action="store_true", help="run full EmailProcessor.process() on each mail (writes to DB)")
    args = ap.parse_args()

    tz = ZoneInfo(os.environ.get("WORKER_TIMEZONE", "Asia/Kolkata"))

    if args.demo:
        messages = build_demo_messages(tz)
        print(f"\nMode   : OFFLINE DEMO ({tz.key})")
        print(f"Found  : {len(messages)} sample mail(s)\n")
    else:
        if not args.start or not args.end:
            ap.error("the following arguments are required unless --demo is used: start, end")
        start, end = parse_local(args.start, tz), parse_local(args.end, tz)
        from app.services.mail_service import MailService
        mail = MailService()
        messages = mail.list_received_between(to_graph(start), to_graph(end))
        messages.sort(key=lambda m: m.get("receivedDateTime") or "")
        print(f"\nWindow : {start:%Y-%m-%d %H:%M}  ->  {end:%Y-%m-%d %H:%M}  ({tz.key})")
        print(f"Found  : {len(messages)} mail(s)\n")

    parse_break_mail = is_processed = processor = None
    if args.classify:
        from app.processors.break_parser import parse_break_mail
    if args.db:
        from app.db.break_repository import is_processed
    if args.process:
        from app.processors.email_processor import EmailProcessor
        processor = EmailProcessor(mail_service=None)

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
            except Exception as exc:
                print(f"     model   : ERROR {type(exc).__name__}: {exc}")
        if args.db:
            mid = m.get("internetMessageId") or m.get("id")
            print(f"     in table: {'yes' if is_processed(mid) else 'no'}")
        if args.process:
            try:
                processor.process(m)
                print("     process : OK")
            except Exception as exc:
                print(f"     process : ERROR {type(exc).__name__}: {exc}")
        print()


if __name__ == "__main__":
    main()
