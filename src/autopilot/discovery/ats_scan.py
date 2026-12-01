"""Company career pages: run scripts/scan_ats.mjs over config/portals.yml and ingest the JSONL it prints."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from collections import defaultdict
from typing import Any, Iterable

from .. import db
from ..ats import detect_ats, url_key
from ..config import SCRIPTS_DIR, data_path, settings
from .common import (
    job_key,
    KNOWN_ATS,
    TitleFilter,
    apply_baseline,
    baseline_done,
    mark_baseline_done,
    remote_flag,
    window_ms,
)
from .portals import load_portals, portal_key

SCRIPT = SCRIPTS_DIR / "scan_ats.mjs"

# Providers whose list call gives no description (or a placeholder location / no date), so
# new postings that pass the title filter get one detail request each.
DETAIL_PROVIDERS = {"greenhouse", "workday", "smartrecruiters", "icims", "bamboohr", "paylocity", "rippling",
                    "breezy", "jazzhr", "taleo", "teamtailor", "personio"}
# Timestamps that are a creation time rather than a publish time: a draft created days ago and
# published now must not read as stale (see prefilter).
CREATED_AT_PROVIDERS = {"lever", "personio"}
# Career-site front ends (branded sites and big-tech job search). They list postings but are not where
# you apply: the job's ats comes from its link (detect_ats), else 'other', and source is 'site:<provider>'.
SITE_PROVIDERS = {"eightfold", "phenom", "avature", "successfactors", "oraclecloud", "radancy", "jibeapply",
                  "apple", "amazon", "google", "ibm"}
# Search-driven sources: what they return depends on their config block, so the block is part of the
# baseline key (a new query gets its own baseline instead of flooding the pipeline).
QUERY_PROVIDERS = {"apple", "google", "amazon", "ibm"}


class ScanError(RuntimeError):
    pass


def ats_name(provider: str | None, url: str | None) -> str:
    if provider in KNOWN_ATS:
        return provider
    found = detect_ats(url)
    return found if found in KNOWN_ATS else "other"


def entry_provider(entry: dict[str, Any]) -> str | None:
    """The provider an entry names or whose config block it carries (only needed for query-driven ones)."""
    if entry.get("provider"):
        return str(entry["provider"])
    for p in QUERY_PROVIDERS:
        if isinstance(entry.get(p), dict):
            return p
    url = str(entry.get("api") or entry.get("careers_url") or "")
    for p, host in (("apple", "jobs.apple.com"), ("amazon", "amazon.jobs"), ("google", "google.com/about/careers")):
        if host in url:
            return p
    return None


def entry_key(entry: dict[str, Any]) -> str:
    """Baseline / bookkeeping key of one scanned entry: the board URL, plus the search config for search sources."""
    if entry.get("_key"):
        return str(entry["_key"])
    key = portal_key(entry)
    provider = entry_provider(entry)
    if provider in QUERY_PROVIDERS and isinstance(entry.get(provider), dict):
        digest = hashlib.sha1(json.dumps(entry[provider], sort_keys=True, default=str).encode()).hexdigest()[:10]
        key = f"{key}|{provider}:{digest}"
    return key


def prepare_entries(entries: list[dict[str, Any]], search: dict[str, Any]) -> list[dict[str, Any]]:
    """Fill search-driven entries from search.titles when they name no queries of their own.

    apple / google: `queries` defaults to search.titles. amazon (one keyword per request): one entry per title.
    """
    titles = [t for t in (search.get("titles") or []) if isinstance(t, str) and t.strip()]
    out = []
    for e in entries:
        provider = entry_provider(e)
        cfg = dict(e.get(provider) or {}) if provider in QUERY_PROVIDERS else None
        if provider in ("apple", "google") and not cfg.get("queries") and not cfg.get("teams") and titles:
            cfg["queries"] = titles
            out.append({**e, provider: cfg})
        elif provider == "amazon" and not cfg.get("base_query") and titles:
            for t in titles:
                out.append({**e, "amazon": {**cfg, "base_query": t}})
        else:
            out.append(e)
    for e in out:
        e["_key"] = entry_key(e)
    return out


def map_ats_job(line: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """One scan_ats.mjs `job` line -> the dict db.upsert_job takes."""
    provider = line.get("provider")
    url = line["url"]
    posted_at = line.get("postedAt")
    precision = line.get("postedPrecision") or ("exact" if posted_at else "none")
    if not posted_at:
        precision = "none"
    location = line.get("location") or None
    raw = {k: line.get(k) for k in (
        "provider", "board", "external_id", "requisition_id", "employment_type", "workplace_type", "locations",
        "salary_period",
    ) if line.get(k) not in (None, "", [])}
    raw["portal"] = entry_key(entry)
    if provider in CREATED_AT_PROVIDERS:
        raw["posted_at_is_created_at"] = True
    return {
        "url": url,
        "apply_url": line.get("apply_url") or url,
        "source": f"{'site' if provider in SITE_PROVIDERS else 'ats'}:{provider or 'other'}",
        "ats": ats_name(provider, line.get("apply_url") or url),
        "company": entry.get("name") or line.get("company"),
        "title": (line.get("title") or "").strip(),
        "location": location,
        "remote": remote_flag(line.get("remote"), location),
        "description": line.get("description") or None,
        "posted_at": int(posted_at) if posted_at else None,
        "posted_precision": precision,
        "salary_min": line.get("salary_min"),
        "salary_max": line.get("salary_max"),
        "salary_currency": line.get("salary_currency"),
        "easy_apply": None,
        "raw_json": raw,
    }


def run_node(request: dict[str, Any], timeout_s: float, request_timeout_s: float = 30) -> tuple[list[dict[str, Any]], str]:
    """Run scan_ats.mjs with `request` on stdin. Returns (parsed lines, stderr tail)."""
    node = shutil.which("node")
    if not node:
        raise ScanError("node not found on PATH (Node 20+ is needed for the career-page scan)")
    # Per-request timeout of the vendored HTTP layer (its default, 10 s, is too short for big boards).
    env = {**os.environ, "CAREER_OPS_HTTP_TIMEOUT_MS": str(int(request_timeout_s * 1000))}
    try:
        proc = subprocess.run(
            [node, str(SCRIPT)], input=json.dumps(request), capture_output=True, text=True, timeout=timeout_s, env=env,
        )
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        return parse_lines(out), f"timed out after {timeout_s:.0f}s"
    lines = parse_lines(proc.stdout)
    fatal = [l for l in lines if l.get("type") == "fatal"]
    if fatal:
        raise ScanError(fatal[0].get("error", "scan_ats.mjs failed"))
    if not any(l.get("type") == "summary" for l in lines):
        raise ScanError(f"scan_ats.mjs exited {proc.returncode} without a summary: {(proc.stderr or '')[-300:]}")
    return lines, (proc.stderr or "")[-2000:]


def parse_lines(text: str) -> list[dict[str, Any]]:
    out = []
    for raw in (text or "").splitlines():
        raw = raw.strip()
        if not raw.startswith("{"):
            continue
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return out


def _options(disc: dict[str, Any], search: dict[str, Any]) -> dict[str, Any]:
    poll_s = float(disc.get("ats_poll_minutes") or 10) * 60
    return {
        "concurrency": int(disc.get("ats_concurrency") or 10),
        "hostConcurrency": disc.get("ats_host_concurrency") or {},
        "cacheDir": str(data_path("cache", "http", "x").parent),
        # Below the poll interval, so each poll revalidates (ETag) instead of reusing a stale body.
        "cacheTtlMs": int(min(300.0, poll_s / 2) * 1000),
        "companyTimeoutMs": int(float(disc.get("ats_company_timeout_seconds") or 90) * 1000),
        "deadlineMs": int(float(disc.get("ats_deadline_seconds") or max(120.0, poll_s * 0.8)) * 1000),
        # Workday lists newest first: stop paginating two days back (its dates are day-granular).
        "workdaySinceMs": db.now_ms() - 2 * 86_400_000,
    }


def _due(conn: sqlite3.Connection, entry: dict[str, Any], now: int) -> bool:
    every = entry.get("min_interval_minutes")
    if not every:
        return True
    last = int(db.kv_get(conn, f"portal_last_scan:{entry_key(entry)}", "0") or 0)
    return now - last >= float(every) * 60_000


def scan(conn: sqlite3.Connection, s=None, entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Poll every enabled portal once. Returns stats (ats_* keys)."""
    s = s or settings()
    disc, search = s.section("discovery"), s.section("search")
    t0 = time.time()
    now = db.now_ms()
    if entries is None:
        entries, _ = load_portals(disc)
    entries = [e for e in prepare_entries(entries, search) if _due(conn, e, now)]
    stats: dict[str, Any] = {"ats_companies": len(entries), "ats_jobs_seen": 0, "ats_new": 0, "ats_baseline": 0,
                             "ats_errors": 0, "ats_details": 0}
    if not entries:
        return stats
    opts = _options(disc, search)
    request = {"mode": "list", "companies": entries, "options": opts}
    try:
        lines, stderr = run_node(request, timeout_s=opts["deadlineMs"] / 1000 + 120,
                                 request_timeout_s=float(disc.get("ats_request_timeout_seconds") or 30))
    except ScanError as e:
        stats["ats_error"] = str(e)
        return stats
    new_rows = ingest(conn, entries, lines, search, stats, now=now)
    for e in entries:
        if e.get("min_interval_minutes"):
            db.kv_set(conn, f"portal_last_scan:{entry_key(e)}", str(now))
    summary = next((l for l in lines if l.get("type") == "summary"), {})
    if summary.get("cache"):
        stats["ats_http_cache"] = summary["cache"]
    stats["ats_details"] = fetch_details(conn, new_rows, search, disc, stats)
    stats["ats_seconds"] = round(time.time() - t0, 1)
    if not summary:
        stats["ats_stderr"] = stderr[-500:]
    return stats


def ingest(conn: sqlite3.Connection, entries: list[dict[str, Any]], lines: Iterable[dict[str, Any]],
           search: dict[str, Any], stats: dict[str, Any], now: int | None = None) -> list[tuple[int, dict, dict]]:
    """Upsert job lines. A portal's first successful scan only sets its baseline.

    Returns [(job_id, line, entry)] for jobs inserted (and not parked as baseline) this run.
    """
    now = now or db.now_ms()
    window = window_ms(search)
    jobs_by_portal: dict[int, list[dict]] = defaultdict(list)
    ok: set[int] = set()
    errors: list[str] = []
    for line in lines:
        kind, idx = line.get("type"), line.get("portal_index")
        if kind == "job" and isinstance(idx, int) and line.get("url") and line.get("title"):
            jobs_by_portal[idx].append(line)
        elif kind == "company" and isinstance(idx, int):
            ok.add(idx)
        elif kind == "error":
            errors.append(f"{line.get('company')}: {line.get('error')}")
    stats["ats_errors"] = stats.get("ats_errors", 0) + len(errors)
    if errors:
        stats["ats_error_samples"] = errors[:10]
    fresh: list[tuple[int, dict, dict]] = []
    for idx, entry in enumerate(entries):
        if idx not in ok:
            continue
        key = entry_key(entry)
        first_scan = not baseline_done(conn, "portal", key)
        with db.tx(conn):
            for line in jobs_by_portal.get(idx, []):
                job = map_ats_job(line, entry)
                stats["ats_jobs_seen"] = stats.get("ats_jobs_seen", 0) + 1
                job_id, inserted = db.upsert_job(conn, job_key(job["url"]), job)
                if not inserted:
                    continue
                stats["ats_new"] = stats.get("ats_new", 0) + 1
                if first_scan and apply_baseline(conn, job_id, job["posted_at"], job["posted_precision"], now, window):
                    stats["ats_baseline"] = stats.get("ats_baseline", 0) + 1
                    continue
                fresh.append((job_id, line, entry))
            if first_scan:
                mark_baseline_done(conn, "portal", key, now)
    return fresh


def fetch_details(conn: sqlite3.Connection, rows: list[tuple[int, dict, dict]], search: dict[str, Any],
                  disc: dict[str, Any], stats: dict[str, Any]) -> int:
    """One detail request per new posting that passes the title filter and still lacks something."""
    titles = TitleFilter.from_search(search)
    want = []
    for job_id, line, entry in rows:
        if not titles.passes(line.get("title")):
            continue
        if line.get("provider") in DETAIL_PROVIDERS or not line.get("description"):
            want.append({"id": job_id, "provider": line.get("provider"), "url": line["url"], "board": line.get("board"),
                         "external_id": line.get("external_id"), "entry": entry})
    cap = int(disc.get("ats_max_details_per_scan") or 80)
    if len(want) > cap:
        stats["ats_details_skipped"] = len(want) - cap
        want = want[:cap]
    if not want:
        return 0
    try:
        lines, _ = run_node({"mode": "details", "jobs": want, "options": {"concurrency": 6, "detailDelayMs": 250}},
                            timeout_s=300)
    except ScanError as e:
        stats["ats_details_error"] = str(e)
        return 0
    done = 0
    for line in lines:
        if line.get("type") == "detail" and isinstance(line.get("id"), int):
            apply_detail(conn, line["id"], line)
            done += 1
        elif line.get("type") == "detail_error":
            stats["ats_detail_errors"] = stats.get("ats_detail_errors", 0) + 1
    return done


def apply_detail(conn: sqlite3.Connection, job_id: int, d: dict[str, Any]) -> None:
    row = db.get_job(conn, job_id)
    if not row:
        return
    sets: dict[str, Any] = {}
    if d.get("description") and not row["description"]:
        sets["description"] = d["description"]
    loc = (d.get("location") or "").strip()
    if loc and (not row["location"] or row["source"] in ("ats:workday", "ats:greenhouse", "ats:icims")):
        sets["location"] = loc
        if row["remote"] is None:
            sets["remote"] = remote_flag(None, loc)
    posted, precision = d.get("postedAt"), d.get("postedPrecision")
    if posted and precision in ("exact", "day"):
        if precision == "exact" and row["posted_precision"] != "exact":
            sets.update(posted_at=int(posted), posted_precision="exact", fresh_at=int(posted))
        elif precision == "day" and row["posted_precision"] == "none":
            sets.update(posted_at=int(posted), posted_precision="day")
    if d.get("apply_url") and d["apply_url"] != row["apply_url"]:
        sets["apply_url"] = d["apply_url"]
        found = detect_ats(d["apply_url"])
        if row["ats"] == "other" and found in KNOWN_ATS:
            sets["ats"] = found
    if not sets:
        return
    sets["updated_at"] = db.now_ms()
    cols = ", ".join(f"{k}=?" for k in sets)
    conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*sets.values(), job_id))
