"""run_linkedin: generate the bot config, run the vendored Easy Apply bot as a subprocess,
ingest its results while it runs. open_linkedin_login: one-time manual sign-in.

Optional settings in config/search.yaml (all have defaults):

  linkedin:
    min_interval_minutes: 30     # unattended runs (ap tick) at most this often
    minutes_per_attempt: 8       # subprocess timeout = 15 min + attempts x this
    time_posted_seconds: 3600    # f_TPR: past hour
    job_gap_seconds: [25, 70]    # pause between applications
    search_gap_seconds: [15, 45]
    long_break_every: 4
    long_break_seconds: [90, 240]
    max_result_pages: 5          # result pages read per search term
    bad_words: []                # skip postings whose description has any of these
    about_company_bad_words: []
"""

from __future__ import annotations

import contextlib
import os
import select
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Iterator

from .. import config as ap_config
from .. import db, llm
from ..config import ROOT, VENDOR_DIR, data_path, settings
from ..osutil import IS_WINDOWS, chrome_path, keep_awake, try_lock, unlock
from . import botconfig
from .ingest import CHANNEL, SIGNIN_KIND, SIGNIN_MESSAGE, Ingestor, JsonlTail, add_needs_user_once

BOT_DIR = VENDOR_DIR / "linkedin-applier"
BOT_SCRIPT = BOT_DIR / "runAiBot.py"
LOGIN_URL = "https://www.linkedin.com/login"
EXIT_NOT_SIGNED_IN, EXIT_CHROME_FAILED, EXIT_BAD_CONFIG = 3, 4, 5
BOT_ASK_MESSAGE = ("work_authorization.requires_sponsorship_future is 'ask', which the LinkedIn bot engine can't honour "
                   "(it answers sponsorship questions itself). Set apply.linkedin_engine: agent in config/search.yaml, "
                   "or set requires_sponsorship_future to true or false.")


# ---------------------------------------------------------------------------- paths & locks

def chrome_profile_dir() -> Path:
    """Persistent Chrome user data dir for LinkedIn (data/browser/linkedin)."""
    p = data_path("browser", "linkedin", "x").parent
    p.mkdir(parents=True, exist_ok=True)
    return p


def profile_initialized(profile: Path) -> bool:
    """Chrome has used this profile at least once (open_linkedin_login was run)."""
    return (profile / "Local State").exists() or (profile / "Default").is_dir()


def find_chrome() -> str | None:
    return chrome_path()


@contextlib.contextmanager
def run_lock() -> Iterator[bool]:
    """One LinkedIn browser at a time (the bot and the login window share the profile)."""
    path = data_path("locks", "linkedin.lock")
    with open(path, "w") as f:
        if not try_lock(f):
            yield False
            return
        try:
            yield True
        finally:
            unlock(f)


# ---------------------------------------------------------------------------- caps

def daily_remaining(conn, apply_cfg: dict) -> int:
    """apply.daily_cap.linkedin minus today's LinkedIn applications, also bounded by the total cap."""
    caps = (apply_cfg or {}).get("daily_cap") or {}
    remaining = int(caps.get("linkedin") or 0) - db.applied_today(conn, CHANNEL)
    if caps.get("total") is not None:
        remaining = min(remaining, int(caps["total"]) - db.applied_today(conn))
    return max(0, remaining)


def plan_run(conn, apply_cfg: dict, *, limit: int, dry_run: bool) -> tuple[int, int, str | None]:
    """(max_attempts, max_submissions, reason_not_to_run).

    attempts = Easy Apply modals opened this run (<= limit); submissions = what is left of
    today's cap (live runs only - a dry run submits nothing and is bounded by `limit`).
    """
    limit = int(limit or 0)
    if limit <= 0:
        return 0, 0, "limit is 0"
    if dry_run:
        return limit, 0, None
    remaining = daily_remaining(conn, apply_cfg)
    if remaining <= 0:
        caps = (apply_cfg or {}).get("daily_cap") or {}
        return 0, 0, f"daily cap reached (linkedin {caps.get('linkedin', 0)}, total {caps.get('total', '-')})"
    return limit, min(limit, remaining), None


def backoff_reason(conn, *, now: float | None = None, honor_signin: bool = True) -> str | None:
    now = time.time() if now is None else now
    until = float(db.kv_get(conn, "linkedin_backoff_until", "0") or 0)
    if until > now:
        return f"LinkedIn daily limit backoff until {datetime.fromtimestamp(until):%Y-%m-%d %H:%M}"
    if honor_signin:
        until = float(db.kv_get(conn, "linkedin_signin_backoff_until", "0") or 0)
        if until > now:
            return f"waiting for you to sign in to LinkedIn (retry after {datetime.fromtimestamp(until):%H:%M})"
    return None


# ---------------------------------------------------------------------------- resume

def resolve_resume(s) -> tuple[Path | None, str]:
    """autopilot.tailor.render_base_resume() (one-page PDF), else profile documents.resume_pdf."""
    note = ""
    try:
        from ..tailor import render_base_resume  # built by the tailoring layer
    except Exception as e:  # not there yet, or broken
        render_base_resume = None
        note = f"render_base_resume unavailable ({type(e).__name__})"
    if render_base_resume is not None:
        try:
            p = render_base_resume()
            if p and Path(p).is_file():
                return Path(p), "tailor.render_base_resume"
            note = f"render_base_resume returned {p!r}"
        except Exception as e:
            note = f"render_base_resume failed: {type(e).__name__}: {e}"[:300]
    rp = ((s.profile or {}).get("documents") or {}).get("resume_pdf")
    if rp:
        p = Path(str(rp)).expanduser()
        p = p if p.is_absolute() else ROOT / p
        if p.is_file():
            return p, "profile documents.resume_pdf"
        note += f"; documents.resume_pdf {rp} not found"
    return None, note.strip("; ")


# ---------------------------------------------------------------------------- the run

def _interactive() -> bool:
    try:
        return sys.stdin.isatty()
    except Exception:
        return False


def run_linkedin(conn, dry_run: bool, limit: int, force: bool | None = None) -> dict:
    """LinkedIn Easy Apply. dry_run fills every step and discards; otherwise submits.

    force=None means: skip the min-interval check when run from a terminal (`ap linkedin`),
    honour it when unattended (`ap tick`).
    """
    s = settings()
    apply_cfg = s.section("apply")
    li_cfg = s.section("linkedin")
    force = _interactive() if force is None else force
    mode = "dry_run" if dry_run else "live"
    out: dict = {"mode": mode}

    reason = backoff_reason(conn, honor_signin=not force)
    if reason:
        return {**out, "skipped": reason}
    from ..workauth import future_sponsorship_is_ask

    if future_sponsorship_is_ask(s.profile):
        # The bot answers visa questions itself from a Yes/No setting before any never-answer check, so it would
        # answer "No" to questions the profile says to leave to you. The agent engine handles "ask" correctly.
        add_needs_user_once(conn, "linkedin_config", BOT_ASK_MESSAGE)
        return {**out, "skipped": "requires_sponsorship_future is 'ask': the bot engine can't leave those questions to you"}
    if not force:
        last = float(db.kv_get(conn, "linkedin_last_run", "0") or 0)
        every = float(li_cfg.get("min_interval_minutes", 30))
        if time.time() - last < every * 60:
            return {**out, "skipped": f"last LinkedIn run {int((time.time() - last) / 60)} min ago (min interval {every:g} min)"}

    max_attempts, max_submissions, reason = plan_run(conn, apply_cfg, limit=limit, dry_run=dry_run)
    if reason:
        return {**out, "skipped": reason}

    profile_dir = chrome_profile_dir()
    if not profile_initialized(profile_dir):
        add_needs_user_once(conn, SIGNIN_KIND, SIGNIN_MESSAGE)
        return {**out, "skipped": "LinkedIn not signed in yet (needs-you item added)"}

    if not llm.auth_ok():
        add_needs_user_once(conn, "claude_login", f"{llm.engine_label()} CLI is not signed in. Run: {llm.login_hint()}")
        return {**out, "skipped": f"{llm.engine_label()} CLI not signed in (needs-you item added)"}

    resume, note = resolve_resume(s)
    if resume is None:
        add_needs_user_once(conn, "linkedin_resume",
                            "No resume PDF for LinkedIn Easy Apply. autopilot.tailor.render_base_resume() gave none "
                            f"({note}); set documents.resume_pdf in config/profile.yaml.")
        return {**out, "skipped": f"no resume PDF ({note})"}

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    work = data_path("linkedin", "x").parent
    cfg_dir = data_path("linkedin", "config", "x").parent
    results = data_path("linkedin", "runs", f"{stamp}.jsonl")
    log_path = data_path("logs", "linkedin", f"{stamp}.log")
    cfg = botconfig.build_bot_config(
        s, dry_run=dry_run, max_attempts=max_attempts, max_submissions=max_submissions,
        resume_pdf=resume, chrome_profile=profile_dir, results_file=results, db_file=db.db_path(), work_dir=work,
    )
    problems = botconfig.config_problems(cfg)
    if problems:
        return {**out, "skipped": "; ".join(problems)}
    cfg_path = botconfig.write_bot_config(cfg, cfg_dir)

    timeout_s = 15 * 60 + max_attempts * float(li_cfg.get("minutes_per_attempt", 8)) * 60
    with run_lock() as locked:
        if not locked:
            return {**out, "skipped": "another LinkedIn run or login window is open"}
        db.kv_set(conn, "linkedin_last_run", str(time.time()))
        db.log_event(conn, "linkedin_run_start",
                     f"{mode}: up to {max_attempts} attempts, {max_submissions} submissions; resume from {note or 'tailor'}")
        ing, code = _run_bot(conn, cfg_path, results, log_path, dry_run=dry_run, timeout_s=timeout_s)

    stats = ing.finalize(code)
    out.update({k: stats.get(k, 0) for k in ("attempted", "applied", "unconfirmed", "dry_run", "needs_user",
                                             "failed", "interrupted", "skipped", "answers_logged")})
    out.update(exit_code=code, stop_reason=ing.stop_reason, log=str(log_path), results=str(results))
    if code == EXIT_NOT_SIGNED_IN or ing.session in ("not_signed_in", "checkpoint"):
        out["stop_reason"] = ing.session or "not_signed_in"
    if ing.errors:
        out["errors"] = ing.errors[:5]
    db.log_event(conn, "linkedin_run", str({k: v for k, v in out.items() if k not in ("log", "results")})[:500])
    if ing.usage_limited:
        raise llm.UsageLimited(ing.usage_limited)
    return out


def _bot_env(cfg_path: Path) -> dict:
    env = dict(os.environ)
    env.update({
        "AP_LINKEDIN_CONFIG": str(cfg_path),
        "AP_DATA": str(ap_config.DATA_DIR),
        "AP_HOME": str(ROOT),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.pop("PYTHONPATH", None)
    return env


def _run_bot(conn, cfg_path: Path, results: Path, log_path: Path, *, dry_run: bool,
             timeout_s: float) -> tuple[Ingestor, int | None]:
    """Run the bot, tailing its results file into the ledger every couple of seconds."""
    from ..notify import notify

    ing = Ingestor(conn, dry_run=dry_run, notifier=notify)
    tail = JsonlTail(results)
    cmd = [sys.executable, str(BOT_SCRIPT)]
    code: int | None = None
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(cmd, cwd=str(results.parent.parent), env=_bot_env(cfg_path),
                                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        keep_awake(proc.pid)  # macOS: caffeinate until the bot exits
        deadline = time.time() + timeout_s
        try:
            while True:
                for ev in tail.read():
                    ing.feed(ev)
                code = proc.poll()
                if code is not None:
                    break
                if time.time() > deadline:
                    db.log_event(conn, "linkedin_timeout", f"bot still running after {timeout_s / 60:.0f} min, stopping it")
                    code = _stop(proc)
                    break
                time.sleep(2)
        except KeyboardInterrupt:
            code = _stop(proc)
            for ev in tail.read():
                ing.feed(ev)
            ing.finalize(code)
            raise
    for ev in tail.read():
        ing.feed(ev)
    return ing, code


def _stop(proc: subprocess.Popen) -> int | None:
    """SIGTERM (the bot turns it into SystemExit and quits Chrome), then SIGKILL."""
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            return proc.wait(timeout=45)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.wait(timeout=10)
    return proc.poll()


# ---------------------------------------------------------------------------- manual sign-in

def open_linkedin_login() -> None:
    """Open Chrome on the bot's persistent profile at linkedin.com/login so you sign in once
    by hand. Returns when you press Enter here or quit that Chrome."""
    chrome = find_chrome()
    if not chrome:
        print("Google Chrome not found. Install it from https://www.google.com/chrome/")
        return
    profile = chrome_profile_dir()
    try:  # the autopilot's own (possibly hidden) Chrome on this profile would hold its lock
        from ..apply import browser as _apply_browser

        _apply_browser.close_chrome(_apply_browser.LINKEDIN_WORKER)
    except Exception:
        pass
    with run_lock() as locked:
        if not locked:
            print("The LinkedIn bot (or another login window) is using this browser profile right now. Try again later.")
            return
        proc = subprocess.Popen(
            [chrome, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
             "--new-window", LOGIN_URL],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        print("A Chrome window opened on the autopilot's own LinkedIn profile.\n"
              "Sign in to LinkedIn there (tick 'Keep me signed in' if offered; finish any security check).\n"
              "Then press Enter here, or quit that Chrome.")
        try:
            _wait_for_close_or_enter(proc)
        finally:
            if proc.poll() is None:
                proc.terminate()        # Chrome shuts down cleanly on SIGTERM and saves its cookies
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
    conn = db.connect()
    try:
        db.kv_set(conn, "linkedin_signin_backoff_until", "0")
    finally:
        conn.close()
    print(f"Done. The LinkedIn bot will use this session (profile: {profile}).")


def _wait_for_close_or_enter(proc: subprocess.Popen) -> None:
    if not _interactive():
        proc.wait()
        return
    while proc.poll() is None:
        if IS_WINDOWS:  # select() only takes sockets on Windows: poll the console instead
            import msvcrt

            if msvcrt.kbhit() and msvcrt.getwche() in "\r\n":
                return
            time.sleep(0.5)
            continue
        ready, _, _ = select.select([sys.stdin], [], [], 1.0)
        if ready:
            sys.stdin.readline()
            return
