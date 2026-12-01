"""Apply loop: claim a tailored job, let Claude Code fill the form in the worker's Chrome, then send and verify.

Per job:
  1. checks: channel enabled, daily caps (total / channel / company), no similar application in 30 days
  2. a private run dir with the resume and cover letter (the only files the browser may upload)
  3. `claude -p` with exactly two MCP servers: Playwright (attached to the worker's Chrome over CDP, with the site
     password in its secrets file) and autopilot tools (email codes, accounts, answer log)
  4. agent returns `ready` + send selector -> code clicks and verifies (or stops there in dry run)
  5. if the form refuses the send, the agent gets one chance to fix the named fields, then code clicks again
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .. import db
from ..ats import detect_ats, host_of
from ..config import ROOT, data_path, settings
from ..llm import LLMError, NotLoggedIn, UsageLimited, run_claude
from ..notify import notify
from ..secrets import site_password
from ..osutil import IS_WINDOWS, mcp_command, node_bin
from . import browser
from .prompt import OUTPUT_SCHEMA, SYSTEM, build_prompt, playbook_text
from .verify import enter_code, page_state, screenshot, submit_and_verify

PLAYWRIGHT_MCP = node_bin(ROOT, "playwright-mcp")
_SSO_ORIGINS = ["https://accounts.google.com", "https://appleid.apple.com", "https://www.facebook.com",
                "https://login.microsoftonline.com", "https://www.dropbox.com", "https://drive.google.com"]
_LINKEDIN_ORIGINS = ["https://www.linkedin.com", "https://linkedin.com"]


def blocked_origins(ats: str) -> str:
    """Sign-in-with buttons and cloud pickers are always blocked; LinkedIn only outside the LinkedIn channel."""
    return ";".join(_SSO_ORIGINS + ([] if ats == "linkedin" else _LINKEDIN_ORIGINS))


BLOCKED_ORIGINS = blocked_origins("other")
_linkedin_lock = threading.Lock()
MAX_ATTEMPTS = 2
_stop = threading.Event()


def linkedin_engine() -> str:
    """'agent' (default): LinkedIn jobs go through this engine. 'bot': the vendored GodsScion bot."""
    return str(settings().section("apply").get("linkedin_engine", "agent"))


def _enabled_channels() -> list[str]:
    ch = settings().section("apply").get("channels") or {}
    return [k for k, v in ch.items() if v and (k != "linkedin" or linkedin_engine() == "agent")]


def _caps_block(conn, job) -> str | None:
    cfg = settings().section("apply")
    caps = cfg.get("daily_cap") or {}
    if caps.get("total") is not None and db.applied_today(conn) >= int(caps["total"]):
        return "daily total cap reached"
    ch_cap = caps.get(job["ats"])
    if ch_cap is not None and db.applied_today(conn, channel=job["ats"]) >= int(ch_cap):
        return f"daily cap for {job['ats']} reached"
    pc = caps.get("per_company")
    # daily_cap.company_overrides: {company name: cap} lifts or lowers the per-company cap for one employer.
    overrides = {db.norm(str(k)): v for k, v in (caps.get("company_overrides") or {}).items()}
    pc = overrides.get(job["company_norm"], pc)
    if pc is not None and job["company_norm"] and db.applied_today(conn, company_norm=job["company_norm"]) >= int(pc):
        return f"daily cap for {job['company']} reached"
    return None


def _release(conn, job_id: int, status: str = "tailored", reason: str | None = None) -> None:
    db.set_status(conn, job_id, status, reason, locked_by=None, locked_at=None)


def _prepare_run_dir(job, meta: dict) -> tuple[Path, Path, Path | None]:
    run_dir = data_path("runs", f"{job['id']}-{int(time.time())}", "x").parent
    work = run_dir / "work"
    work.mkdir(parents=True, exist_ok=True)
    prof = settings().profile.get("personal", {})
    first = prof.get("preferred_name") or prof.get("first_name") or ""
    name = "-".join(w for w in f"{first} {prof.get('last_name') or ''}".split() if w) or "Resume"
    resume = work / f"{name}-Resume.pdf"
    shutil.copyfile(meta["resume_pdf"], resume)
    cover = None
    if meta.get("cover_letter_pdf") and Path(meta["cover_letter_pdf"]).exists():
        cover = work / f"{name}-Cover-Letter.pdf"
        shutil.copyfile(meta["cover_letter_pdf"], cover)
    return run_dir, resume, cover


def _mcp_config(endpoint: str, run_dir: Path, secrets_file: Path, job_id: int, host: str, started: float,
                worker: int,
                ats: str = "other") -> dict:
    if not PLAYWRIGHT_MCP.exists():
        raise LLMError("Playwright MCP not installed: run `npm install` in the repo")
    pw_cmd, pw_args = mcp_command(PLAYWRIGHT_MCP, [
        "--cdp-endpoint", endpoint,
        "--secrets", str(secrets_file),
        "--output-dir", str(run_dir / "mcp-output"),
        "--blocked-origins", blocked_origins(ats),
        "--caps", "vision",
        "--timeout-action", "15000",
        "--timeout-navigation", "60000",
        "--file-paths", "absolute",
    ])
    return {
        "mcpServers": {
            "playwright": {
                "command": pw_cmd,
                "args": pw_args,
            },
            "autopilot": {
                "command": sys.executable,
                "args": [*(["-X", "utf8"] if IS_WINDOWS else []), "-m", "autopilot.apply.tools_server"],
                "env": {
                    "AP_JOB_ID": str(job_id),
                    "AP_TARGET_HOST": host,
                    "AP_RUN_STARTED": str(started),
                    "AP_WORKER": str(worker),
                    "AP_HOME": str(ROOT),
                    "AP_DATA": str(data_path("x").parent),
                    "PYTHONPATH": str(ROOT / "src"),
                },
            },
        }
    }


def _agent(prompt: str, mcp: dict, work: Path, model: str, timeout: int, log_name: str,
           resume: str | None = None) -> tuple[dict, str | None]:
    res = run_claude(
        prompt,
        schema=OUTPUT_SCHEMA,
        model=model,
        system=SYSTEM,
        tools=None,
        mcp_config=mcp,
        allowed_tools=["mcp__playwright", "mcp__autopilot"],
        timeout=timeout,
        cwd=work,
        resume=resume,
        log_name=log_name,
        persist=True,  # the fix-and-resend step resumes this session
        # wait_for_email and request_human_help can legitimately take minutes.
        env_extra={"MCP_TOOL_TIMEOUT": str(32 * 60 * 1000)},
    )
    if not isinstance(res.data, dict) or "status" not in res.data:
        raise LLMError(f"agent returned no usable result: {res.text[:300]}")
    return res.data, res.session_id


def apply_one(job_id: int, worker: int, dry_run: bool) -> dict:
    """Apply to one job that is already claimed (status 'applying'). Returns a small result dict."""
    conn = db.connect()
    job = db.get_job(conn, job_id)
    cfg = settings().section("apply")
    default_model = cfg.get("model", "sonnet")
    timeout = int(cfg.get("timeout_minutes", 25)) * 60
    target_url = job["apply_url"] or job["url"]
    ats = job["ats"] if job["ats"] not in (None, "", "other") else detect_ats(target_url)

    meta_path = Path(job["tailored_dir"] or "") / "meta.json"
    if not meta_path.exists():
        _release(conn, job_id, "tailor_failed", "meta.json missing")
        return {"job": job_id, "result": "no_material"}
    meta = json.loads(meta_path.read_text())
    if ats == "linkedin":
        # One signed-in LinkedIn browser: one LinkedIn application at a time.
        if not _linkedin_lock.acquire(blocking=False):
            _release(conn, job_id, "tailored", "LinkedIn browser busy")
            return {"job": job_id, "result": "busy"}
        try:
            return _apply_one(conn, job, meta, ats, browser.LINKEDIN_WORKER, dry_run, cfg, default_model, timeout)
        finally:
            _linkedin_lock.release()
    return _apply_one(conn, job, meta, ats, worker, dry_run, cfg, default_model, timeout)


def _apply_one(conn, job, meta: dict, ats: str, worker: int, dry_run: bool, cfg: dict, default_model: str,
               timeout: int) -> dict:
    job_id = job["id"]
    target_url = job["apply_url"] or job["url"]
    wname = "linkedin" if worker == browser.LINKEDIN_WORKER else f"worker-{worker}"

    # Tracking links (Appcast, Indeed) and custom career sites often reach the real ATS only through JavaScript
    # redirects. Land there first, so the right site guide is used and the password is prepared for the real host.
    # A job you retried after it stopped on a captcha runs in a visible window, so you can do the check yourself
    # when the agent asks (request_human_help waits for you only when the browser is visible).
    after_check = conn.execute(
        "SELECT 1 FROM needs_user WHERE job_id=? AND kind IN ('captcha','human_help') AND resolution='retry'",
        (job["id"],)).fetchone() is not None
    if after_check:
        # The agent may wait up to 15 minutes per puzzle for you (one site asked twice: sign-up, then saving the
        # resume), so the run's time limit must leave room for that or it ends while you are solving one.
        timeout += 30 * 60
    try:
        endpoint = browser.ensure_chrome(worker, headless=False if after_check else None)
    except browser.VisibleWindowOpen:
        conn.execute("UPDATE jobs SET attempts=MAX(attempts-1,0) WHERE id=?", (job_id,))
        _release(conn, job_id, "tailored", "waiting: you have a visible window open on this browser")
        return {"job": job_id, "result": "deferred"}
    browser.reset_tabs(worker)
    if ats in ("other", "indeed") or detect_ats(target_url) == "other":
        try:
            landed = browser.landing_url(worker, target_url)
            new_ats = detect_ats(landed)
            if landed and new_ats not in ("other", "indeed", "linkedin"):
                ats, target_url = new_ats, landed
                conn.execute("UPDATE jobs SET ats=?, apply_url=?, updated_at=? WHERE id=?",
                             (ats, target_url, db.now_ms(), job_id))
                db.log_event(conn, "resolved", f"landed on {ats}: {host_of(landed)}", job_id)
            elif landed and not landed.startswith("about:"):
                target_url = landed
        except Exception as e:
            db.log_event(conn, "resolve_failed", str(e)[:200], job_id)
    if ats not in _enabled_channels():
        _release(conn, job_id, "tailored", f"landed on {ats}, which is disabled")
        return {"job": job_id, "result": "channel_disabled", "ats": ats}

    model = (cfg.get("models") or {}).get(ats) or default_model
    host = host_of(target_url)
    has_account = bool(conn.execute("SELECT 1 FROM accounts WHERE host=?", (host,)).fetchone())
    # Any site may turn out to need an account after a redirect, so the shared password is always available.
    password, _ = site_password(host, create=bool(cfg.get("create_accounts", True)) or has_account)

    run_dir, resume_file, cover_file = _prepare_run_dir(job, meta)
    secrets_file = run_dir / "secrets.env"  # outside work/, so the browser can never upload it
    # Single-quoted: Playwright MCP reads this with dotenv, which cuts unquoted values at "#" and expands "$".
    secrets_file.write_text(f"SITE_PASSWORD='{password or 'unavailable'}'\n")
    secrets_file.chmod(0o600)

    app_id = db.start_application(conn, job_id, ats, wname)
    started = time.time()
    try:
        mcp = _mcp_config(endpoint, run_dir, secrets_file, job_id, host, started, worker, ats)
        prompt = build_prompt(job=dict(job) | {"ats": ats}, target_url=target_url, profile=settings().profile,
                              answers=settings().answers, meta=meta, resume_file=resume_file, cover_file=cover_file,
                              has_account=has_account, target_host=host)
        (run_dir / "prompt.md").write_text(prompt)
        result, session = _agent(prompt, mcp, run_dir / "work", model, timeout, f"apply-{job_id}-{int(started)}")
        (run_dir / "agent-result.json").write_text(json.dumps(result, indent=2))
        for q in result.get("questions") or []:
            db.log_answer(conn, job_id, q.get("question", "")[:500], q.get("answer"), q.get("source", "generated"))

        status = result["status"]
        if status == "redirected":
            ext = (result.get("external_url") or "").strip()
            new_ats = detect_ats(ext) if ext else "other"
            if ext.startswith("http") and new_ats not in ("linkedin",):
                conn.execute("UPDATE jobs SET apply_url=?, ats=?, updated_at=? WHERE id=?", (ext, new_ats, db.now_ms(), job_id))
                db.finish_application(conn, app_id, "redirected", confirmation=ext[:500], session_id=session)
                db.log_event(conn, "redirected", f"{host_of(ext)} ({new_ats})", job_id)
                _release(conn, job_id, "tailored", f"applies on {host_of(ext)}")  # re-queued for that site
                return {"job": job_id, "result": "redirected", "ats": new_ats}
            status, result["blocked_by"] = "failed", "broken_page"
            result["summary"] = f"redirected without a usable address: {ext[:200]}"
        if status == "job_closed":
            db.finish_application(conn, app_id, "closed", error=result["summary"][:1000], session_id=session)
            _release(conn, job_id, "closed", result["summary"][:300])
            return {"job": job_id, "result": "closed"}
        if status == "already_applied":
            db.finish_application(conn, app_id, "already_applied", confirmation=result["summary"][:1000], session_id=session)
            _release(conn, job_id, "applied", "site says already applied")
            return {"job": job_id, "result": "already_applied"}
        if status in ("needs_user", "failed"):
            shot = screenshot(endpoint, result.get("page_url", ""), run_dir / "blocked.png")
            kind = result.get("blocked_by") or "other"
            db.finish_application(conn, app_id, "needs_user" if status == "needs_user" else "failed",
                                  error=result["summary"][:2000], screenshot=shot, session_id=session, details_json=result)
            if status == "needs_user":
                db.add_needs_user(conn, job_id, kind, result["summary"][:1000])
                _release(conn, job_id, "needs_user", kind)
                notify("needs_you", f"Needs you: {job['company']}", f"{job['title']}: {result['summary'][:300]}", target_url)
            else:
                retry = job["attempts"] < MAX_ATTEMPTS or _infra_drop(conn, job_id, result["summary"])
                _release(conn, job_id, "tailored" if retry else "failed", result["summary"][:300])
            return {"job": job_id, "result": status, "why": kind}

        # status == ready
        guidance = playbook_text(ats)
        if dry_run:
            shot = screenshot(endpoint, result["page_url"], run_dir / "ready.png")
            db.finish_application(conn, app_id, "dry_run", confirmation=f"ready; would click {result['submit_selector']}",
                                  screenshot=shot, session_id=session, details_json=result)
            _release(conn, job_id, "dry_run", "filled, not sent (dry run)")
            return {"job": job_id, "result": "dry_run", "screenshot": shot}

        # A retry after a captcha runs in a window you can see: a puzzle that opens only after the send click
        # (Recruitee, Lever) then waits for you to solve it instead of timing out in 40 seconds.
        asked: list[int] = []

        def _ask_puzzle():
            asked.append(db.add_needs_user(conn, job_id, "human_help", "Solve the puzzle in the autopilot's window; "
                                                                       "the application sends when it is done."))
            notify("needs_you", f"Solve a check: {job['company']}"[:80],
                   "A puzzle opened after Submit in the autopilot's window. Solve it there to send the application.",
                   None)

        human = {"human_wait_s": 300, "on_challenge": _ask_puzzle} if after_check else {}
        sub = submit_and_verify(endpoint, result["page_url"], result["submit_selector"], result["submit_text"],
                                guidance, run_dir / "after-submit.png", **human)
        if sub.outcome == "rejected" and session:
            fix = (f"The form refused the send. Fields the page flagged: {'; '.join(sub.invalid) or sub.evidence}. "
                   "Fix exactly those fields (do not change others), then finish again with status ready and the send "
                   "control's selector. Do not click it.")
            result, session = _agent(fix, mcp, run_dir / "work", model, timeout // 2, f"apply-{job_id}-fix", resume=session)
            if result["status"] == "ready":
                sub = submit_and_verify(endpoint, result["page_url"], result["submit_selector"], result["submit_text"],
                                        guidance, run_dir / "after-submit-2.png", **human)
        for item in asked:
            db.resolve_needs_user(conn, item, f"send step: {sub.outcome}")

        if sub.outcome == "code_required":
            sub = _code_step(conn, job, endpoint, result, sub, guidance, run_dir, target_url)

        details = result | {"verify": sub.__dict__ | {"page_text": sub.page_text[:1500]}}
        if sub.outcome == "submitted":
            db.finish_application(conn, app_id, "applied", confirmation=sub.evidence[:1000], screenshot=sub.screenshot,
                                  session_id=session, details_json=details)
            _release(conn, job_id, "applied", sub.evidence[:300])
            notify("applied", f"Applied: {job['company']}", job["title"], target_url)
            return {"job": job_id, "result": "applied"}
        if sub.outcome == "code_required":  # nobody gave the code in time: the form was never sent
            db.finish_application(conn, app_id, "needs_user", error=f"security code not entered: {sub.evidence}"[:2000],
                                  screenshot=sub.screenshot, session_id=session, details_json=details)
            _release(conn, job_id, "needs_user", "security code needed: nothing sent, retry when you can check email")
            return {"job": job_id, "result": "needs_user", "why": "security_code"}
        if sub.outcome in ("never_clicked", "not_found", "ambiguous", "rejected"):
            # Nothing left the page: safe to hand to the person.
            db.finish_application(conn, app_id, "needs_user", error=f"{sub.outcome}: {sub.evidence}"[:2000],
                                  screenshot=sub.screenshot, session_id=session, details_json=details)
            db.add_needs_user(conn, job_id, "submit", f"Filled but not sent ({sub.outcome}): {sub.evidence[:300]}")
            _release(conn, job_id, "needs_user", sub.outcome)
            notify("needs_you", f"Needs you: {job['company']}", f"Form filled, send failed: {sub.evidence[:200]}", target_url)
            return {"job": job_id, "result": "needs_user", "why": sub.outcome}
        # unconfirmed: it may have gone. Never retry automatically.
        db.finish_application(conn, app_id, "unconfirmed", error=sub.evidence[:2000], screenshot=sub.screenshot,
                              session_id=session, details_json=details)
        db.add_needs_user(conn, job_id, "unconfirmed", "Clicked send but the page did not confirm. Check your email.")
        _release(conn, job_id, "unconfirmed", sub.evidence[:300])
        return {"job": job_id, "result": "unconfirmed"}

    except (UsageLimited, NotLoggedIn):
        db.finish_application(conn, app_id, "aborted", error="usage limit / auth")
        _release(conn, job_id, "tailored", "usage limit")
        _stop.set()
        raise
    except Exception as e:  # nothing was clicked by code at this point
        shot = screenshot(browser.endpoint(worker), "", run_dir / "error.png")
        db.finish_application(conn, app_id, "failed", error=f"{type(e).__name__}: {e}"[:2000], screenshot=shot)
        retry = job["attempts"] < MAX_ATTEMPTS or _infra_drop(conn, job_id, str(e))
        _release(conn, job_id, "tailored" if retry else "failed", f"{type(e).__name__}: {str(e)[:200]}")
        return {"job": job_id, "result": "error", "error": str(e)[:300]}
    finally:
        try:
            secrets_file.unlink()
        except OSError:
            pass


CODE_WAIT_MINUTES = 20
INFRA_DROP = re.compile(r"ECONNREFUSED|browser connection (?:dropped|closed|was lost)|connection (?:dropped|refused|"
                        r"closed)|(?:target|page|context|browser) (?:has been |was )?closed|browser has disconnected|"
                        r"initializeServer|browser (?:tool )?(?:failed to start|did not respond|never loaded)",
                        re.I)
MAX_INFRA_RETRIES = 3


def _infra_drop(conn, job_id: int, text: str) -> bool:
    """The run failed because the browser died under it, not because of the job (nothing was sent: code clicks send
    only after a ready result). Such a failure does not use up one of the job's attempts; after MAX_INFRA_RETRIES of
    them in a day the job is given up like any other."""
    if not INFRA_DROP.search(text or ""):
        return False
    drops = conn.execute(
        "SELECT COUNT(*) FROM applications WHERE job_id=? AND result='failed' AND started_at>=? AND (error LIKE "
        "'%connection%' OR error LIKE '%initializeServer%' OR error LIKE '%browser%')",
        (job_id, db.now_ms() - 86_400_000)).fetchone()[0]
    if drops > MAX_INFRA_RETRIES:
        return False
    conn.execute("UPDATE jobs SET attempts=MAX(attempts-1,0) WHERE id=?", (job_id,))
    db.log_event(conn, "infra_retry", f"browser dropped mid-run; queued again ({drops}/{MAX_INFRA_RETRIES})", job_id)
    return True


def _code_step(conn, job, endpoint: str, result: dict, sub, guidance: str, run_dir: Path, target_url: str):
    """The site emailed a one-time code and holds the application until it is entered. Keep the form open, read the
    code from the inbox (apply.code_inbox_seconds, default 180; the user allowed reading Greenhouse codes on
    2026-11-22), else ask the person for it (`ap needs code <id> <code>`), type it, and press send again. Returns the
    new SubmitResult, or the code_required one if no code came in time (nothing was sent then).

    apply.code_wait_minutes: 0 parks the job at once (nothing sent) so the queue keeps moving; `ap needs retry <id>`
    later runs it again and that run waits the full CODE_WAIT_MINUTES for the code."""
    job_id = job["id"]
    retried = conn.execute("SELECT 1 FROM needs_user WHERE job_id=? AND kind='security_code' AND resolution='retry'",
                           (job_id,)).fetchone()
    wait = CODE_WAIT_MINUTES if retried else float(settings().section("apply").get("code_wait_minutes",
                                                                                   CODE_WAIT_MINUTES))
    inbox_s = int(settings().section("apply").get("code_inbox_seconds", CODE_INBOX_SECONDS))
    tried: list[str] = []
    since = time.time() - 60  # the send click that triggered the email happened just before this
    for attempt in (1, 2):
        code = _inbox_code(conn, job, since, inbox_s, tuple(tried))
        if not code:
            break
        tried.append(code)
        sub, done, _ = _enter_and_send(conn, job, endpoint, result, sub, guidance, run_dir, code, f"inbox-{attempt}")
        if done:
            return sub
    if wait <= 0:
        db.add_needs_user(
            conn, job_id, "security_code",
            f"{job['company']} emails a security code to finish the application. Parked so other jobs keep going "
            "(nothing was sent). When you can check your email: ap needs retry <id> --now, then send the new code "
            "with ap needs code <new id> <CODE>.")
        notify("needs_you", f"Code later: {job['company']}", "Parked; retry when you can check your email.", target_url)
        return sub
    for attempt in (1, 2):
        item = db.add_needs_user(
            conn, job_id, "security_code",
            f"{job['company']} emailed a security code to finish the application (attempt {attempt}). "
            f"Send it within {wait:g} min: ap needs code <id> <CODE>")
        notify("needs_you", f"Code needed: {job['company']}",
               f"Check your email for the {job['company']} security code, then run: ap needs code {item} <CODE>",
               target_url)
        deadline, code = time.time() + wait * 60, None
        while time.time() < deadline:
            row = conn.execute("SELECT resolved_at, resolution FROM needs_user WHERE id=?", (item,)).fetchone()
            if row and row["resolved_at"]:
                if (row["resolution"] or "").startswith("code:"):
                    code = row["resolution"][5:]
                break
            time.sleep(5)
        if not code:
            if not (row and row["resolved_at"]):
                db.resolve_needs_user(conn, item, "timeout")
            return sub
        sub, done, bad_code = _enter_and_send(conn, job, endpoint, result, sub, guidance, run_dir, code,
                                              str(attempt))
        if done:
            return sub
        if bad_code:
            notify("needs_you", f"Code rejected: {job['company']}",
                   "The site said the code was invalid. Check for a newer email and send the new code.", target_url)
        sub.outcome = "code_required"  # wrong or expired code: ask once more
    return sub


CODE_INBOX_SECONDS = 180
_STOP_WORDS = {"the", "inc", "llc", "ltd", "corp", "group", "company"}


def _company_word(company: str) -> str:
    """The first distinctive word of the company name, to match the code email's subject
    ("Security code for your application to Acme Robotics" for company "Acme")."""
    for w in re.findall(r"[a-z0-9][a-z0-9.&'-]*", (company or "").lower()):
        if len(w) >= 3 and w not in _STOP_WORDS:
            return w
    return (company or "").lower().strip()


def _inbox_code(conn, job, since_ts: float, timeout_seconds: int, skip: tuple[str, ...]) -> str | None:
    """Read the code from the candidate's inbox (read-only IMAP), Greenhouse included. None when the inbox is not
    configured, apply.code_inbox_seconds is 0, or no matching email arrives in time."""
    if timeout_seconds <= 0:
        return None
    from .mailbox import wait_for_email

    word = _company_word(job["company"])
    if job["ats"] == "greenhouse":
        res = wait_for_email("greenhouse", word, since_ts=since_ts, timeout_seconds=timeout_seconds, skip_codes=skip)
    else:
        res = wait_for_email(word, "", since_ts=since_ts, timeout_seconds=timeout_seconds, skip_codes=skip)
    code = res.get("code") if res.get("found") else None
    db.log_event(conn, "email_code", f"security code from inbox: {'found' if code else res.get('error') or 'no code'}",
                 job["id"])
    return code


def _enter_and_send(conn, job, endpoint: str, result: dict, sub, guidance: str, run_dir: Path, code: str,
                    tag: str):
    """Type the code and press send again. Returns (SubmitResult, done, bad_code): done means the site no longer asks
    for a code and did not reject it (sent, or some other outcome the caller reports as is)."""
    problem = enter_code(endpoint, result["page_url"], code)
    if problem:
        sub.evidence = f"{problem} ({sub.evidence})"
        return sub, True, False
    sub = submit_and_verify(endpoint, result["page_url"], result["submit_selector"], result["submit_text"],
                            guidance, run_dir / f"after-code-{tag}.png")
    bad_code = bool(re.search(r"invalid (?:security|verification) code|incorrect code|code (?:is )?(?:invalid|"
                              r"incorrect|expired)", sub.page_text or "", re.I))
    done = sub.outcome != "code_required" and not bad_code
    if not done:
        sub.outcome = "code_required"
    return sub, done, bad_code


def _worker_loop(worker: int, dry_run: bool, budget: list[int], lock: threading.Lock, results: list,
                 skipped: set[int] | None = None) -> None:
    skipped = skipped if skipped is not None else set()
    conn = db.connect()
    wname = f"worker-{worker}"
    if browser.headless_default(worker) and browser.is_headless(worker) is False:
        return  # you have a visible window open on this browser (ap login / needs open): wait for the next cycle
    while not _stop.is_set():
        with lock:
            if budget[0] <= 0:
                return
            budget[0] -= 1
        with lock:
            skip = list(skipped)
        job = db.claim_next_for_apply(conn, wname, _enabled_channels(), exclude=skip)
        if job is None:
            return
        dup = db.already_applied_similar(conn, job)
        if dup:
            _release(conn, job["id"], "duplicate", f"applied to job {dup['id']} ({dup['ats']}) already")
            continue
        block = _caps_block(conn, job)
        if block:
            # Skipped for a cap: no attempt was made, so don't count one (claiming added it).
            conn.execute("UPDATE jobs SET attempts=MAX(attempts-1,0) WHERE id=?", (job["id"],))
            _release(conn, job["id"], "tailored", block)
            if "total" in block:
                return
            # Over a per-site or per-company cap: leave it for tomorrow and try the next job. Skipping costs no
            # application from this cycle's budget.
            with lock:
                skipped.add(job["id"])
                budget[0] += 1
                if len(skipped) > 500:
                    return
            continue
        try:
            results.append(apply_one(job["id"], worker, dry_run))
        except (UsageLimited, NotLoggedIn) as e:
            results.append({"job": job["id"], "result": "stopped", "error": str(e)[:200]})
            return


def run_apply(conn, *, job_id: int | None = None, dry_run: bool = True, workers: int = 1, limit: int = 10) -> dict:
    _stop.clear()
    if job_id is not None:
        job = db.get_job(conn, job_id)
        if job is None:
            return {"error": f"no job {job_id}"}
        if job["status"] in db.TERMINAL_STATUSES:
            return {"error": f"job {job_id} is {job['status']}; not applying again"}
        if not job["tailored_dir"]:
            return {"error": f"job {job_id} has no tailored material yet: run ap tailor --job {job_id}"}
        # One run per browser: wait for another run (background or a second `ap add`) using the same Chrome.
        w = browser.LINKEDIN_WORKER if job["ats"] == "linkedin" else 0
        deadline = time.time() + 20 * 60
        while _browser_busy(conn, w, exclude_job=job_id) and time.time() < deadline:
            time.sleep(10)
        # Claim atomically: the background apply worker may be claiming the same job right now.
        cur = conn.execute("UPDATE jobs SET status='applying', locked_by='worker-0', locked_at=?, "
                           "attempts=attempts+1, updated_at=? WHERE id=? AND status!='applying'",
                           (db.now_ms(), db.now_ms(), job_id))
        conn.commit()
        if cur.rowcount == 0:
            return {"error": f"job {job_id} is being applied to by the background worker right now"}
        try:
            return {"results": [apply_one(job_id, 0, dry_run)], "dry_run": dry_run}
        finally:
            _close_browsers(conn, [0, browser.LINKEDIN_WORKER], exclude_job=job_id)

    results: list[dict[str, Any]] = []
    budget, lock, skipped = [limit], threading.Lock(), set()
    n = max(1, min(workers, 4))
    try:
        with ThreadPoolExecutor(max_workers=n) as pool:
            for w in range(n):
                pool.submit(_worker_loop, w, dry_run, budget, lock, results, skipped)
    finally:
        _close_browsers(conn, [*range(n), browser.LINKEDIN_WORKER])
    summary: dict[str, int] = {}
    for r in results:
        summary[r["result"]] = summary.get(r["result"], 0) + 1
    return {"dry_run": dry_run, "summary": summary, "results": results}


def _browser_busy(conn, worker: int, exclude_job: int | None = None) -> bool:
    """Another run (this process or another one) is applying in this worker's Chrome right now."""
    if worker == browser.LINKEDIN_WORKER:
        sql, args = "SELECT 1 FROM jobs WHERE status='applying' AND ats='linkedin' AND id!=?", (exclude_job or -1,)
    else:
        sql, args = ("SELECT 1 FROM jobs WHERE status='applying' AND ats!='linkedin' AND locked_by=? AND id!=?",
                     (f"worker-{worker}", exclude_job or -1))
    return conn.execute(sql, args).fetchone() is not None


def _close_browsers(conn, workers: list[int], exclude_job: int | None = None) -> None:
    """Quit the autopilot's Chrome after a cycle so nothing idles between cycles (apply.close_browser_after_cycle,
    default true). Chrome saves cookies on a clean quit, so sign-ins and site accounts survive. A Chrome another
    run is still applying in is left open; that run closes it."""
    if not settings().section("apply").get("close_browser_after_cycle", True):
        return
    for w in workers:
        if _browser_busy(conn, w, exclude_job):
            continue
        try:
            browser.close_chrome(w)
        except Exception:
            pass


def open_login_browser() -> None:
    browser.open_login_browser(0)
