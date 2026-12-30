# Mailbox worker: read unread mail, process it, then mark it read

## Flow

```
AWS Secrets Manager ──► settings.py ──► token_store.py ──► mail_service.py ──► worker.py
 (mailbox credentials)   (validated)     (check expiry,      (Graph calls,       (loop)
                                          refresh tokens)     401 retry)            │
                                                                                    ▼
                                                              processors/email_processor.py
                                                              (your processing logic)
                                                                                    │
                                                              success ──► mark as READ
                                                              failure ──► stays UNREAD, retried
```

## Project layout

```
app/
  aws_secrets.py                 Loads the AWS secret into the environment
  settings.py                    Validates required keys, exposes typed settings
  auth/token_store.py            Token file, expiry check, refresh
  auth/sign_in.py                One-time sign-in that creates the token file
  services/mail_service.py       Microsoft Graph: list unread, attachments, mark read, send
  processors/email_processor.py  ALL processing logic (edit handle())
  worker.py                      Continuous polling loop
requirements.txt
.env.example
```

## 1. AWS secret

Secret `prod/aisub/env` (or whatever `AWS_SECRET_NAME` says), as JSON:

```json
{
  "AISUBREVIEW_TENANT_ID": "<tenant-guid>",
  "AISUBREVIEW_CLIENT_ID": "<app-client-id>",
  "AISUBREVIEW_CLIENT_SECRET": "<app-client-secret>",
  "AISUBREVIEW_REDIRECT_URI": "<redirect-uri-registered-in-azure>",
  "AISUBREVIEW_USER_EMAIL": "<mailbox@yourdomain.com>"
}
```

The older names `CLIENT_ID`, `CLIENT_SECRET`, `TENANT_ID`, `USER_EMAIL` and
`REDIRECT_URI` still work through aliases. The app logs a warning asking you to rename them.
The machine needs `secretsmanager:GetSecretValue` (and `kms:Decrypt` if a
customer-managed key is used). An IAM role is the best option.

Azure app registration: delegated permissions **Mail.ReadWrite** and
**Mail.Send** (admin consent granted). The redirect URI must match exactly.

## GitHub Actions

The `mail-check` workflow uses GitHub Actions secrets named
`AISUBREVIEW_TENANT_ID`, `AISUBREVIEW_CLIENT_ID`,
`AISUBREVIEW_CLIENT_SECRET`, `AISUBREVIEW_REDIRECT_URI`, and
`AISUBREVIEW_USER_EMAIL`. It also requires `GRAPH_TOKEN_JSON`: sign in once
with `python -m app.auth.sign_in`, then save the complete contents of the
generated `aireports_token.json` as that secret. Do not commit the token file.
If Microsoft later rejects the refresh token, sign in again and update the
secret with the new token file.
The workflow runs daily at 00:15 UTC (05:45 Asia/Kolkata) and on pushes to
`main`; manual runs are available from the Actions tab.

## 2. Install

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env .env             # adjust AWS secret name/region if needed
```

## 3. First sign-in (creates the token file)

```bash
python -m app.auth.sign_in
```

Open the printed URL, sign in as the mailbox, then paste the full
redirected URL back. After that the worker refreshes tokens by itself.
Run this again only if the logs say *"Sign in again"*. This happens when the refresh
token was revoked or unused for ~90 days. The running worker picks up the
new file without a restart.

## 4. Run the worker

```bash
python -m app.worker
```

Ctrl+C or SIGTERM stops it after the current batch finishes.

### systemd example

```ini
[Unit]
Description=Mailbox worker
After=network-online.target

[Service]
WorkingDirectory=/opt/mail-worker
ExecStart=/opt/mail-worker/.venv/bin/python -m app.worker
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

## Break tracking (this project's processing)

`handle()` reads Short Break, Lunch, **Login** and **Logout** mails (an Ollama model
reads the subject and body) and keeps them in ONE table, `employee_break_logs`:

| break_type | start_time | end_time |
|---|---|---|
| SHORT_BREAK / LUNCH | break start | break end |
| WORK_SESSION | login | logout (duration = total login time, e.g. '9 hrs') |

Files: `app/processors/break_parser.py`, `app/db/break_repository.py`, `sql/schema.sql`.

### Daily job (instead of the 10-second worker)

`python -m app.daily_job --daemon` stays running. It reads `DAILY_RUN_TIME` (and
`WORKER_TIMEZONE`) from `.env` when it starts, then sleeps until that time. At the run
time it reads ALL mail (read or unread) received between **yesterday 10:30 and today
10:30** (IST), saves the break/login/logout mails, and sleeps until tomorrow. It does
not mark anything read and polls nothing: it just waits for the clock.

* **Change the time:** edit `DAILY_RUN_TIME=10:30` in `.env`, then restart the app.
* Every run covers the last 24 hours. It starts earlier than that only to cover days
  missed while the computer was off (the app runs the missed window as soon as it starts
  again) or a run time that was moved later. The end of the last finished run is kept in
  `daily_state.json`. Mails already saved are skipped, so overlap is harmless.
* If Ollama or PostgreSQL is down, the run is retried every 5 minutes.
* Before each run the model gets a small self-test (Login / Logout / Lunch Start /
  Short Break End / an unrelated mail). A model that fails it (too small) stops the run
  instead of writing wrong rows. Use a model like `llama3.1:8b`.
* Messages go to `daily.log`.

Other ways to run it: `python -m app.daily_job` (one run now),
`--date YYYY-MM-DD` (the window ending that day at the run time), `--dry-run`
(show the window and the mails, change nothing).

Start it automatically when you sign in to Windows (PowerShell, once, from the project folder):

```
$root = (Get-Location).Path
$a = New-ScheduledTaskAction -Execute "$root\.venv\Scripts\pythonw.exe" -Argument "-m app.daily_job --daemon" -WorkingDirectory $root
$t = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName "MailWorkerDaily" -Action $a -Trigger $t -Settings $s -Force
Start-ScheduledTask -TaskName "MailWorkerDaily"
```

Restart after editing `.env`: `Stop-ScheduledTask MailWorkerDaily; Start-ScheduledTask MailWorkerDaily`
(if a process is left over, end `pythonw.exe` in Task Manager first).

Linux: run `python -m app.daily_job --daemon` as a service (systemd, `Restart=always`).

### Local PostgreSQL

1. Install PostgreSQL (postgresql.org/download/windows) and remember the `postgres` password.
2. Edit `sql/create_database.sql` and replace `CHANGE_ME` with a password you choose, then:
   `psql -U postgres -f sql/create_database.sql`
3. Create the table (the worker also does this at start-up):
   `psql -U break_app -d breaks_db -f sql/schema.sql`
4. Put the `PG*` lines from `env-sample.txt` into `.env`, with that password.

## 5. Add your processing

Edit `handle()` in `app/processors/email_processor.py`. You receive an
`IncomingEmail` with `subject`, `sender_email`, `body_text`, `body_html`,
`attachments` (name, content_type, bytes) and other fields.

- Return normally → the mail is marked **read**.
- Raise an exception → the mail stays **unread** and is retried after
  `WORKER_RETRY_DELAY_SECONDS × attempt`. After `WORKER_MAX_ATTEMPTS` failures it
  gets the Outlook category `Processing Failed` and is marked read, so
  one bad mail cannot block the queue. Set `WORKER_MAX_ATTEMPTS=0` to retry forever.

Make `handle()` safe to run twice for the same mail. For example, store
`email.internet_message_id` in your database and skip it if you have seen it before. A crash
between "processed" and "marked read" will otherwise re-process that mail
after a restart.

## Settings (.env or AWS)

| Variable | Default | Meaning |
|---|---|---|
| `WORKER_POLL_INTERVAL_SECONDS` | 10 | Wait when the inbox has no unread mail |
| `WORKER_BATCH_SIZE` | 10 | Mails per batch (a full batch is followed immediately by the next) |
| `WORKER_MAX_WORKERS` | 3 | Mails processed in parallel |
| `WORKER_MAX_ATTEMPTS` | 3 | Failures before tagging and marking read (0 = never) |
| `WORKER_RETRY_DELAY_SECONDS` | 60 | Base delay before a failed mail is retried |
| `WORKER_FAILED_CATEGORY` | Processing Failed | Outlook category for parked mails |
| `WORKER_ACTIVE_START` / `END` | empty | Optional polling window, `HH:MM` |
| `WORKER_TIMEZONE` | Asia/Kolkata | Time zone for the window |
| `GRAPH_TOKEN_FILE` | `./aireports_token.json` | Token file location |
| `LOG_LEVEL` | INFO | Logging level |

### Daily summary table (employee_daily_summary)

One row per employee per day: `total_time` (login to logout), `break_time` (short breaks +
lunch) and `working_time` (total - breaks). The daily job fills it as its LAST step, after all
mails are saved in `employee_break_logs`; only the employee-days touched by that run are
recalculated, so it never duplicates. Only finished items count (a login needs its logout).
Rebuild everything from the logs at any time: `python -m app.daily_job --rebuild-summary`.

### Forgotten start / end mails (strict, nothing is guessed)

A missing time is never filled from another mail; it stays NULL.
* START (login / break / lunch): an older open row of the SAME employee and SAME type becomes
  `MISSING_END` (end NULL); then a new `IN_PROGRESS` row is inserted.
* END (logout / break end / lunch end): completes the latest open row of the SAME employee and
  SAME type (`COMPLETED`). If there is none, a row with start NULL is inserted: `MISSING_START`.
* employee_daily_summary: rows with a NULL start or end add 0 minutes. total_time = finished
  WORK_SESSION time, break_time = finished SHORT_BREAK + LUNCH time, working_time = total - break
  (never below 0). Every employee-day with any row gets a summary row.
