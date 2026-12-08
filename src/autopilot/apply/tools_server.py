"""MCP tools the apply agent gets besides the browser: reading verification mail, account bookkeeping, answer logging.

Started by Claude Code as a stdio MCP server for one application. Context comes from env:
  AP_JOB_ID, AP_TARGET_HOST, AP_RUN_STARTED (epoch seconds), AP_HOME, AP_DATA
"""

from __future__ import annotations

import os
import time

from mcp.server.mcpserver import MCPServer

from .. import db
from ..config import settings

server = MCPServer(
    name="autopilot",
    instructions="Helpers for filling one job application: verification email codes, site accounts, answer logging.",
)

JOB_ID = int(os.environ.get("AP_JOB_ID") or 0) or None
TARGET_HOST = os.environ.get("AP_TARGET_HOST", "")
RUN_STARTED = float(os.environ.get("AP_RUN_STARTED") or time.time())
HEADLESS_WORKER = int(os.environ["AP_WORKER"]) if os.environ.get("AP_WORKER", "").isdigit() else None


def _mail_scope() -> tuple[list[str] | None, str]:
    """(allowed sender domains or None for no restriction, employer name) for this application: the site the form
    is on, the job's apply link and the mail domains of their applicant system. Not the job's listing URL: for a job
    found on LinkedIn or Indeed that is the board, and the board's own sign-in codes must stay out of reach."""
    from ..ats import detect_ats
    from .mailbox import allowed_sender_domains

    a = settings().section("apply")
    if not a.get("restrict_email_senders", True):
        return None, ""
    urls = [TARGET_HOST]
    ats = {detect_ats(f"https://{TARGET_HOST}/")} if TARGET_HOST else set()
    company = ""
    if JOB_ID:
        conn = db.connect()
        try:
            job = db.get_job(conn, JOB_ID)
        finally:
            conn.close()
        if job:
            urls.append(job["apply_url"] or "")
            ats |= {job["ats"] or "", detect_ats(job["apply_url"])}
            company = job["company"] or ""
    return (allowed_sender_domains([u for u in urls if u], a.get("email_allowed_senders") or [], ats=ats),
            company)


@server.tool()
def wait_for_email(sender_hint: str, subject_hint: str = "", timeout_seconds: int = 180) -> dict:
    """Wait for a verification email that a site just sent and return its code and/or confirmation links.

    sender_hint: part of the sender address or name, e.g. "myworkday.com", "icims", or the company name.
    subject_hint: optional part of the subject, e.g. "verify".
    Only mail received after this application started, from this job's sites, the employer or an applicant system,
    is considered. Read-only: nothing is sent or deleted.
    """
    from .mailbox import wait_for_email as _wait

    allowed, company = _mail_scope()
    result = _wait(sender_hint, subject_hint, since_ts=RUN_STARTED - 60, timeout_seconds=timeout_seconds,
                   allowed_domains=allowed, company_word=company)
    if allowed is not None and not result.get("found"):
        result["note"] = ("Only mail from this job's sites, the employer and applicant systems is read. "
                          "If the code comes from somewhere else, finish with needs_user.")
    conn = db.connect()
    db.log_event(conn, "email_code", f"{sender_hint}: {'found' if result.get('found') else result.get('error')}", JOB_ID)
    return result


@server.tool()
def account_info(host: str = "") -> dict:
    """Whether the candidate already has an account on this site, and the email to use.

    Pass the host of the page that asks for the account (e.g. acme.wd5.myworkdayjobs.com). The password is never
    shown: type the literal text SITE_PASSWORD into the password field and it is replaced with the real password.
    """
    host = (host or TARGET_HOST).lower()
    conn = db.connect()
    row = conn.execute("SELECT * FROM accounts WHERE host=?", (host,)).fetchone()
    email = (settings().profile.get("accounts") or {}).get("email") or settings().profile.get("personal", {}).get("email")
    allowed = bool(settings().section("apply").get("create_accounts", True))
    return {
        "host": host,
        "has_account": bool(row),
        "email": row["email"] if row else email,
        "password": "SITE_PASSWORD",
        "may_create_account": allowed or bool(row),
    }


@server.tool()
def mark_account_created(host: str = "", note: str = "") -> str:
    """Call right after you created a candidate account on the site, so the next application signs in instead."""
    host = (host or TARGET_HOST).lower()
    email = (settings().profile.get("accounts") or {}).get("email") or settings().profile.get("personal", {}).get("email")
    conn = db.connect()
    conn.execute(
        "INSERT INTO accounts (host, email, created_at, note) VALUES (?,?,?,?) "
        "ON CONFLICT(host) DO UPDATE SET last_used_at=excluded.created_at, note=excluded.note",
        (host, email, db.now_ms(), note),
    )
    db.log_event(conn, "account_created", host, JOB_ID)
    return f"recorded account for {host}"


@server.tool()
def request_human_help(reason: str, timeout_minutes: int = 15) -> dict:
    """Pause and ask the person to solve something only a human may do (a CAPTCHA puzzle, an image or slider
    challenge, a "verify you are human" page) in THIS browser. Their phone gets a notification. Returns
    {"solved": true} once they mark it done, or {"solved": false} after the timeout. Do not touch the page while
    waiting. Never use this for questions you could answer from the data you were given.
    """
    from ..notify import notify
    from .browser import is_headless

    if HEADLESS_WORKER is not None and is_headless(HEADLESS_WORKER):
        # Nobody can see a hidden browser: don't wait. The job lands in needs-you; `ap needs open` shows it in a
        # visible window and `ap needs retry` finishes it.
        return {"solved": False, "note": "the browser is hidden, so the person cannot solve it now; finish with "
                                         "needs_user, blocked_by captcha"}
    conn = db.connect()
    item = db.add_needs_user(conn, JOB_ID, "human_help", f"Solve in the autopilot's browser: {reason[:300]}")
    job = db.get_job(conn, JOB_ID) if JOB_ID else None
    company = job["company"] if job else ""
    notify("needs_you", f"Solve a check: {company}"[:80],
           f"{reason[:200]}\nOpen: ap needs open {item}\nThen: ap needs done {item}", None)
    db.log_event(conn, "human_help", reason[:200], JOB_ID)
    deadline = time.time() + max(1, min(timeout_minutes, 30)) * 60
    while time.time() < deadline:
        row = conn.execute("SELECT resolved_at, resolution FROM needs_user WHERE id=?", (item,)).fetchone()
        if row and row["resolved_at"]:
            return {"solved": row["resolution"] != "gave_up", "note": row["resolution"]}
        time.sleep(5)
    db.resolve_needs_user(conn, item, "timeout")
    return {"solved": False, "note": f"no response within {timeout_minutes} minutes"}


@server.tool()
def log_answer(question: str, answer: str, source: str) -> str:
    """Record a free-text or judgment answer you gave (source: profile | answers | resume | tailored | generated)."""
    conn = db.connect()
    db.log_answer(conn, JOB_ID, question[:500], answer[:2000], source)
    return "ok"


if __name__ == "__main__":
    server.run("stdio")
