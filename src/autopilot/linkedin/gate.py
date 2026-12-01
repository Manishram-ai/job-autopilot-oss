"""Should the LinkedIn bot skip this job? Asked by the bot subprocess for every job card.

Reads the shared SQLite ledger only (the parent process does every write).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .. import db
from ..ats import url_key


def view_url(linkedin_job_id: str | int) -> str:
    return f"https://www.linkedin.com/jobs/view/{linkedin_job_id}/"


def job_key(linkedin_job_id: str | int) -> str:
    return url_key(view_url(linkedin_job_id))


# A failure only counts toward "give up on this job" when the job itself failed, not when
# the run was interrupted (daily limit, Claude unavailable, timeout).
_NOT_THE_JOBS_FAULT = ("interrupted:", "bot exited", "ai_unavailable")


def skip_reason_conn(conn: sqlite3.Connection, linkedin_job_id: str | int, company: str | None, title: str | None,
                     *, dry_run: bool, per_company_cap: int = 0, max_failures: int = 2) -> str | None:
    """Reason to skip, or None to go ahead."""
    key = job_key(linkedin_job_id)
    row = conn.execute("SELECT * FROM jobs WHERE url_key=?", (key,)).fetchone()
    company_norm, title_norm = db.norm(company), db.norm(title)
    if row is not None:
        if row["status"] in db.TERMINAL_STATUSES:
            return f"already {row['status']}"
        apps = conn.execute("SELECT result, error FROM applications WHERE job_id=?", (row["id"],)).fetchall()
        results = [a["result"] for a in apps]
        if any(r in ("applied", "unconfirmed") for r in results):
            return "already applied"
        open_items = conn.execute(
            "SELECT COUNT(*) FROM needs_user WHERE job_id=? AND resolved_at IS NULL", (row["id"],)).fetchone()[0]
        if open_items:
            return "waiting on you (open needs-you item)"
        if dry_run and "dry_run" in results:
            return "already filled in a dry run"
        failures = [a for a in apps if a["result"] == "failed"
                    and not str(a["error"] or "").startswith(_NOT_THE_JOBS_FAULT)]
        if len(failures) >= max_failures:
            return f"failed {len(failures)} times"
        if row["status"] == "applying" and row["locked_by"] and not str(row["locked_by"]).startswith("linkedin"):
            return "another worker is applying"
        probe = row
    else:
        probe = {"id": -1, "company_norm": company_norm, "title_norm": title_norm}
    if probe["company_norm"] and probe["title_norm"]:
        similar = db.already_applied_similar(conn, probe)
        if similar is not None:
            return f"applied to the same role at {similar['company'] or company} via {similar['source']} in the last 30 days"
    if per_company_cap and company_norm and not dry_run:
        if db.applied_today(conn, company_norm=company_norm) >= per_company_cap:
            return f"per-company daily cap ({per_company_cap}) reached"
    return None


def skip_reason(db_file: str | Path, linkedin_job_id: str | int, company: str | None, title: str | None,
                *, dry_run: bool, per_company_cap: int = 0) -> str | None:
    """Same as skip_reason_conn, on its own short-lived connection to `db_file`."""
    conn = db.connect(Path(db_file)) if db_file else db.connect()
    try:
        return skip_reason_conn(conn, linkedin_job_id, company, title, dry_run=dry_run,
                                per_company_cap=per_company_cap)
    finally:
        conn.close()
