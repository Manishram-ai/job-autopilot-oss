"""Cheap, LLM-free triage of status='new' jobs into 'candidate' or 'filtered_out'."""

from __future__ import annotations

import re

import json
import sqlite3
from collections import Counter
from typing import Any

from .. import db
from ..config import settings
from .common import DAY_PRECISION_MAX_AGE_MS, TitleFilter, location_reason, window_ms

# Statuses that mean the same role is already in the pipeline from another source.
PIPELINE_STATUSES = ("candidate", "low_score", "matched", "tailored", "tailor_failed", "applying",
                     "applied", "needs_user", "unconfirmed", "dry_run", "awaiting_claims")


def freshness_reason(row: sqlite3.Row | dict, now: int, window: int, created_grace_ms: int) -> str | None:
    """None when the job is inside the freshness window, else 'stale'.

    exact precision: the publish time must be inside the window. Some sources (Lever, Personio) only
    give a creation time, so a draft created days ago and published now is judged by when we first saw it,
    as long as the creation time is within `created_grace_ms`.
    day / none precision: when we first saw it (meaningful because each source's first scan is parked as
    baseline), and a day-precision date may not be more than two days old.
    """
    precision = row["posted_precision"] or "none"
    posted = row["posted_at"]
    first_seen = row["first_seen_at"]
    if precision == "exact" and posted:
        if now - int(posted) <= window:
            return None
        raw = _raw(row)
        if raw.get("posted_at_is_created_at") and now - int(posted) <= created_grace_ms and now - first_seen <= window:
            return None
        return "stale"
    if now - first_seen > window:
        return "stale"
    if precision == "day" and posted and now - int(posted) > DAY_PRECISION_MAX_AGE_MS:
        return "stale"
    return None


def _raw(row) -> dict[str, Any]:
    try:
        return json.loads(row["raw_json"] or "{}") or {}
    except (TypeError, ValueError):
        return {}


def duplicate_of(conn: sqlite3.Connection, row: sqlite3.Row, days: int = 30) -> sqlite3.Row | None:
    """Same company + title already in the pipeline (e.g. the LinkedIn copy of a Greenhouse posting)."""
    if not row["company_norm"] or not row["title_norm"]:
        return None
    marks = ",".join("?" for _ in PIPELINE_STATUSES)
    return conn.execute(
        f"""SELECT id, status FROM jobs WHERE id != ? AND company_norm=? AND title_norm=?
            AND status IN ({marks}) AND first_seen_at >= ? LIMIT 1""",
        (row["id"], row["company_norm"], row["title_norm"], *PIPELINE_STATUSES, db.now_ms() - days * 86_400_000),
    ).fetchone()


def company_reason(row, search: dict) -> str | None:
    """search.company_exclude: company names (whole words, any case: "Amazon" also drops "Amazon.com" and
    "Amazon Web Services"); search.apply_host_exclude: hosts whose application flow you can't finish
    (e.g. amazon.jobs, which ends in a government-ID and selfie check)."""
    company = (row["company"] or "").lower()
    for name in search.get("company_exclude") or []:
        if re.search(rf"(?<![a-z0-9]){re.escape(str(name).lower())}(?![a-z0-9])", company):
            return "company_excluded"
    urls = " ".join(x for x in (row["url"], row["apply_url"]) if x).lower()
    for host in search.get("apply_host_exclude") or []:
        if str(host).lower() in urls:
            return "company_excluded"
    return None


def prefilter(conn: sqlite3.Connection, s=None, now: int | None = None) -> dict[str, int]:
    """Move every status='new' job to 'candidate' or 'filtered_out' (status_reason says why).

    Returns counts: {'candidate': n, '<reason>': n, ...}. Checks run cheapest first:
    title_excluded, title_not_included, location, stale, already_applied, duplicate.
    """
    s = s or settings()
    search = s.section("search")
    disc = s.section("discovery")
    now = now or db.now_ms()
    window = window_ms(search)
    # SimplifyJobs' new-grad list: roles that stay open for weeks, judged by their own longer window.
    simplify_window = int(float((disc.get("simplify") or {}).get("max_age_days", 30)) * 86_400_000)
    grace = int(float(disc.get("created_at_grace_hours", 72)) * 3_600_000)
    titles = TitleFilter.from_search(search)
    counts: Counter[str] = Counter()
    # Company-site copies first (lower ban risk than applying on LinkedIn/Indeed), then freshest first.
    rows = conn.execute(
        "SELECT * FROM jobs WHERE status='new' ORDER BY (ats IN ('linkedin','indeed')), fresh_at DESC"
    ).fetchall()
    # Within one run, the first copy of a company+title wins.
    seen_this_run: dict[tuple[str, str], int] = {}
    with db.tx(conn):
        for row in rows:
            reason = (
                company_reason(row, search)
                or titles.reason(row["title"])
                or location_reason(row["location"], row["remote"], search)
                or freshness_reason(row, now, simplify_window if row["source"] == "simplify" else window, grace)
            )
            if not reason and db.already_applied_similar(conn, row):
                reason = "already_applied"
            if not reason:
                dup = duplicate_of(conn, row)
                key = (row["company_norm"] or "", row["title_norm"] or "")
                if dup is not None or (key[0] and key[1] and key in seen_this_run):
                    reason = "duplicate"
                elif key[0] and key[1]:
                    seen_this_run[key] = row["id"]
            if reason:
                db.set_status(conn, row["id"], "filtered_out", reason)
                counts[reason] += 1
            else:
                db.set_status(conn, row["id"], "candidate", None)
                counts["candidate"] += 1
    return dict(counts)
