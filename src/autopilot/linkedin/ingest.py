"""Ingest the bot's JSONL events into the SQLite ledger (the parent process is the only writer).

Event types written by vendor/linkedin-applier (modules/helpers.emit):
  {"type": "run", "event": "signed_in" | "not_signed_in" | "checkpoint" | "daily_limit" |
           "ai_usage_limited" | "ai_not_logged_in" | "chrome_failed" | "config_invalid" |
           "resume_missing" | "done", ...}
  {"type": "job", "event": "start", job fields...}         Easy Apply modal opened
  {"type": "job", "event": "submit_clicked", "job_id"}     written right before Submit
  {"type": "answer", "job_id", "question", "answer", "source", "detail"}
  {"type": "result", job fields..., "result": applied|unconfirmed|dry_run|needs_user|failed, ...}
  {"type": "skip", job fields..., "reason"}                 filtered out before applying
Job fields: job_id (LinkedIn's), url, title, company, location, work_style, date_listed,
reposted, description.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .. import db
from .gate import job_key, view_url

CHANNEL = "linkedin"
SIGNIN_KIND = "linkedin_signin"
SIGNIN_MESSAGE = ("LinkedIn is not signed in for the autopilot's browser. Sign in once by hand with "
                  "`ap login` / autopilot.linkedin.open_linkedin_login() (profile data/browser/linkedin).")
DAILY_LIMIT_BACKOFF_S = 12 * 3600
SIGNIN_BACKOFF_S = 2 * 3600

RESULT_STATUS = {"applied": "applied", "unconfirmed": "unconfirmed", "dry_run": "dry_run",
                 "needs_user": "needs_user", "failed": "failed"}


def add_needs_user_once(conn: sqlite3.Connection, kind: str, message: str, job_id: int | None = None) -> int | None:
    """Add a needs-you item unless an open one of the same kind (and job) already exists."""
    row = conn.execute(
        "SELECT id FROM needs_user WHERE kind=? AND resolved_at IS NULL AND job_id IS ?", (kind, job_id)
    ).fetchone()
    if row:
        return None
    return db.add_needs_user(conn, job_id, kind, message)


def resolve_open(conn: sqlite3.Connection, kind: str, resolution: str) -> int:
    rows = conn.execute("SELECT id FROM needs_user WHERE kind=? AND resolved_at IS NULL", (kind,)).fetchall()
    for r in rows:
        db.resolve_needs_user(conn, r["id"], resolution)
    return len(rows)


def _ms(value: Any) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(str(value)).timestamp() * 1000)
    except ValueError:
        return None


class JsonlTail:
    """Read complete JSON lines appended to a file since the last call."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.pos = 0
        self.buf = b""

    def read(self) -> list[dict]:
        if not self.path.exists():
            return []
        with self.path.open("rb") as f:
            f.seek(self.pos)
            data = f.read()
        self.pos += len(data)
        chunks = (self.buf + data).split(b"\n")
        self.buf = chunks.pop()
        events = []
        for line in chunks:
            if not line.strip():
                continue
            try:
                ev = json.loads(line.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict):
                events.append(ev)
        return events


class Ingestor:
    """Applies bot events to the ledger. Feed events in order, then call finalize()."""

    def __init__(self, conn: sqlite3.Connection, *, dry_run: bool, worker: str | None = None,
                 notifier: Callable[..., None] | None = None):
        self.conn = conn
        self.dry_run = dry_run
        self.worker = worker or f"linkedin-{os.getpid()}"
        self.notifier = notifier
        self.stats: Counter = Counter()
        self.jobs: dict[str, dict] = {}       # LinkedIn job id -> {db_id, app_id, prev_status, submit_clicked, done}
        self.bot_counts: dict = {}
        self.stop_reason: str | None = None
        self.usage_limited: str | None = None
        self.session: str | None = None
        self.errors: list[str] = []

    # ------------------------------------------------------------------ helpers

    def _notify(self, event: str, title: str, message: str, url: str | None = None) -> None:
        if self.notifier:
            try:
                self.notifier(event, title, message, url)
            except Exception:
                pass

    def _job_fields(self, ev: dict) -> dict:
        url = view_url(ev["job_id"])
        style = str(ev.get("work_style") or "")
        posted = _ms(ev.get("date_listed"))
        raw = {k: ev.get(k) for k in ("job_id", "work_style", "reposted", "date_listed") if ev.get(k) not in (None, "")}
        return {
            "url": url,
            "apply_url": url,
            "source": "linkedin",
            "ats": "linkedin",
            "company": ev.get("company") or None,
            "title": ev.get("title") or None,
            "location": None if ev.get("location") in (None, "", "Unknown") else ev.get("location"),
            "remote": 1 if style.lower() == "remote" else (0 if style.lower() in ("on-site", "onsite", "hybrid") else None),
            "description": ev.get("description") or None,
            "posted_at": posted,
            "posted_precision": "approx" if posted else None,
            "easy_apply": 1,
            # A string, not a dict: db.upsert_job only JSON-encodes raw_json on INSERT.
            "raw_json": json.dumps({"linkedin": raw}, default=str),
        }

    def _ensure_job(self, ev: dict) -> tuple[int, bool]:
        return db.upsert_job(self.conn, job_key(ev["job_id"]), self._job_fields(ev))

    def _state(self, ev: dict) -> dict:
        jid = str(ev.get("job_id"))
        st = self.jobs.setdefault(jid, {"db_id": None, "app_id": None, "prev_status": None,
                                        "submit_clicked": False, "done": False})
        if st["db_id"] is None:
            db_id, _ = self._ensure_job(ev)
            row = db.get_job(self.conn, db_id)
            st.update(db_id=db_id, prev_status=row["status"], title=row["title"], company=row["company"])
        return st

    def _set_status(self, db_id: int, status: str, reason: str | None = None, **fields: Any) -> None:
        row = db.get_job(self.conn, db_id)
        if row is not None and row["status"] in db.TERMINAL_STATUSES and status not in db.TERMINAL_STATUSES:
            return      # never downgrade an applied / unconfirmed job
        db.set_status(self.conn, db_id, status, reason, **fields)

    # ------------------------------------------------------------------ events

    def feed(self, ev: dict) -> None:
        kind = ev.get("type")
        try:
            if kind == "job" and ev.get("event") == "start" and ev.get("job_id"):
                self._start(ev)
            elif kind == "job" and ev.get("event") == "submit_clicked" and ev.get("job_id"):
                st = self.jobs.get(str(ev["job_id"]))
                if st is not None:
                    st["submit_clicked"] = True
            elif kind == "answer":
                self._answer(ev)
            elif kind == "result" and ev.get("job_id"):
                self._result(ev)
            elif kind == "skip" and ev.get("job_id"):
                self._skip(ev)
            elif kind == "run":
                self._run(ev)
        except Exception as e:      # one bad event must not lose the rest of the run
            self.errors.append(f"{kind}/{ev.get('event') or ev.get('result')}: {type(e).__name__}: {e}")
            db.log_event(self.conn, "linkedin_ingest_error", self.errors[-1][:500])

    def _start(self, ev: dict) -> None:
        st = self._state(ev)
        if st["app_id"] is not None and not st["done"]:
            return      # duplicate start event
        row = db.get_job(self.conn, st["db_id"])
        st["prev_status"] = row["status"]
        st["app_id"] = db.start_application(self.conn, st["db_id"], CHANNEL, self.worker)
        st["done"] = False
        st["submit_clicked"] = False
        self._set_status(st["db_id"], "applying", "linkedin easy apply", locked_by=self.worker,
                         locked_at=db.now_ms(), attempts=(row["attempts"] or 0) + 1)
        self.stats["attempted"] += 1

    def _answer(self, ev: dict) -> None:
        st = self.jobs.get(str(ev.get("job_id"))) if ev.get("job_id") else None
        db_id = st["db_id"] if st else None
        text = ev.get("answer")
        db.log_answer(self.conn, db_id, str(ev.get("question") or "")[:2000],
                      str(text) if text not in (None, "") else None, str(ev.get("source") or "ai"))
        self.stats["answers_logged"] += 1

    def _result(self, ev: dict) -> None:
        result = str(ev.get("result") or "failed")
        if result not in RESULT_STATUS:
            result = "failed"
        jid = str(ev["job_id"])
        st = self.jobs.get(jid)
        if st is None or st.get("db_id") is None or st.get("app_id") is None or st.get("done"):
            self._start(ev)
            st = self.jobs[jid]
        db_id = st["db_id"]
        details = {k: ev.get(k) for k in ("questions", "unanswered", "kind", "topic", "question", "resume",
                                         "daily_limit", "linkedin_job_id") if ev.get(k)}
        error = ev.get("error")
        db.finish_application(self.conn, st["app_id"], result, confirmation=ev.get("confirmation"),
                              error=(str(error)[:2000] if error else None), screenshot=ev.get("screenshot") or None,
                              details_json=details)
        st["done"] = True
        title = ev.get("title") or st.get("title") or ""
        company = ev.get("company") or st.get("company") or ""
        url = view_url(jid)
        interrupted = result == "failed" and str(error or "").startswith("interrupted:")
        if interrupted:
            # Not the job's fault: put it back where it was so it is tried again later.
            self._set_status(db_id, st.get("prev_status") or "new", "linkedin run interrupted",
                             locked_by=None, locked_at=None)
            self.stats["interrupted"] += 1
        else:
            reason = {"applied": ev.get("confirmation"), "unconfirmed": error, "dry_run": "dry run: filled, not submitted",
                      "needs_user": error, "failed": error}.get(result)
            self._set_status(db_id, RESULT_STATUS[result], (str(reason)[:500] if reason else None),
                             locked_by=None, locked_at=None)
            self.stats[result] += 1
        if result == "needs_user":
            if ev.get("kind") == "never_answer":
                kind = "never_answer"
                msg = (f'LinkedIn Easy Apply asks "{ev.get("question")}" - "{ev.get("topic")}" is on your '
                       f"never_answer list. Apply by hand if you want this job: {url}")
            else:
                kind = "unanswered"
                todo = "; ".join(str(q) for q in (ev.get("unanswered") or [])[:8]) or str(error or "")[:300]
                msg = (f"LinkedIn Easy Apply needs answers the autopilot could not give truthfully: {todo}. "
                       f"Add them to config/answers.yaml or config/profile.yaml, or apply by hand: {url}")
            db.add_needs_user(self.conn, db_id, kind, msg)
            self._notify("needs_you", f"Needs you: {company}", f"{title}: {msg[:200]}", url)
        elif result in ("applied", "unconfirmed"):
            self._notify("applied", f"Applied: {title}"[:120], f"{company} via LinkedIn Easy Apply"
                         + ("" if result == "applied" else " (no confirmation seen)"), url)
        db.log_event(self.conn, f"linkedin_{result}", f"{company} | {title}"[:300], db_id)

    def _skip(self, ev: dict) -> None:
        db_id, inserted = self._ensure_job(ev)
        if inserted:
            db.set_status(self.conn, db_id, "filtered_out", f"linkedin: {ev.get('reason') or 'skipped'}"[:300])
        self.stats["skipped"] += 1

    def _run(self, ev: dict) -> None:
        name = str(ev.get("event") or "")
        now = time.time()
        if name == "signed_in":
            self.session = "signed_in"
            if resolve_open(self.conn, SIGNIN_KIND, "signed in (checked by the LinkedIn bot)"):
                db.log_event(self.conn, "linkedin_signin_ok", "LinkedIn session is back")
            db.kv_set(self.conn, "linkedin_signin_backoff_until", "0")
        elif name in ("not_signed_in", "checkpoint"):
            self.session = name
            msg = SIGNIN_MESSAGE if name == "not_signed_in" else (
                "LinkedIn wants a security check (checkpoint) for the autopilot's browser. " + SIGNIN_MESSAGE)
            if add_needs_user_once(self.conn, SIGNIN_KIND, msg):
                self._notify("needs_you", "LinkedIn sign-in needed", msg)
            db.kv_set(self.conn, "linkedin_signin_backoff_until", str(now + SIGNIN_BACKOFF_S))
            db.log_event(self.conn, "linkedin_" + name, msg[:300])
        elif name == "daily_limit":
            db.kv_set(self.conn, "linkedin_backoff_until", str(now + DAILY_LIMIT_BACKOFF_S))
            db.log_event(self.conn, "linkedin_daily_limit", str(ev.get("detail") or "LinkedIn daily Easy Apply limit")[:300])
            self.stats["daily_limit"] += 1
        elif name == "ai_usage_limited":
            self.usage_limited = str(ev.get("detail") or "Claude Code usage limit")
        elif name == "ai_not_logged_in":
            from .. import llm

            add_needs_user_once(self.conn, "claude_login", f"{llm.engine_label()} CLI is not signed in. Run: {llm.login_hint()}")
        elif name in ("chrome_failed", "config_invalid", "resume_missing"):
            detail = f"{name}: {ev.get('error') or ev.get('path') or ''} {ev.get('hint') or ''}".strip()
            self.errors.append(detail)
            db.log_event(self.conn, "linkedin_" + name, detail[:500])
        elif name == "done":
            self.bot_counts = ev.get("counts") or {}
            self.stop_reason = ev.get("stop_reason")

    # ------------------------------------------------------------------ end of run

    def finalize(self, exit_code: int | None) -> dict:
        """Close applications the bot never reported on (crash, kill, timeout)."""
        for jid, st in self.jobs.items():
            if st.get("app_id") is None or st.get("done"):
                continue
            if st.get("submit_clicked"):
                db.finish_application(self.conn, st["app_id"], "unconfirmed",
                                      error=f"Submit was clicked, then the bot exited (code {exit_code})")
                self._set_status(st["db_id"], "unconfirmed", "submit clicked, no result reported",
                                 locked_by=None, locked_at=None)
                self.stats["unconfirmed"] += 1
            else:
                db.finish_application(self.conn, st["app_id"], "failed",
                                      error=f"interrupted: bot exited mid-application (code {exit_code})")
                self._set_status(st["db_id"], st.get("prev_status") or "new", "linkedin run interrupted",
                                 locked_by=None, locked_at=None)
                self.stats["interrupted"] += 1
            st["done"] = True
        return dict(self.stats)


def ingest_file(conn: sqlite3.Connection, path: Path, *, dry_run: bool, exit_code: int | None = 0,
                notifier: Callable[..., None] | None = None) -> Ingestor:
    """Ingest a finished results file in one go (tests, or re-ingesting a crashed run)."""
    ing = Ingestor(conn, dry_run=dry_run, notifier=notifier)
    for ev in JsonlTail(path).read():
        ing.feed(ev)
    ing.finalize(exit_code)
    return ing
