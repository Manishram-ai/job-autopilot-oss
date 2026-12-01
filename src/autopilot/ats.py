"""Applicant tracking system detection and canonical URL keys."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# (ats, host/path regex). First match wins.
ATS_PATTERNS: list[tuple[str, str]] = [
    ("greenhouse", r"(boards|job-boards)(\.eu)?\.greenhouse\.io|[?&]gh_jid=|//grnh\.se/"),
    ("lever", r"jobs\.(eu\.)?lever\.co"),
    ("ashby", r"jobs\.ashbyhq\.com"),
    ("workday", r"\.myworkdayjobs\.com|\.myworkdaysite\.com|wd\d+\.myworkday"),
    ("smartrecruiters", r"(jobs|careers)\.smartrecruiters\.com|//smrtr\.io/"),
    ("icims", r"\.icims\.com"),
    ("workable", r"apply\.workable\.com|\.workable\.com/j"),
    ("bamboohr", r"\.bamboohr\.com"),
    ("recruitee", r"\.recruitee\.com"),
    ("teamtailor", r"\.teamtailor\.com"),
    ("breezy", r"\.breezy\.hr"),
    ("personio", r"\.jobs\.personio\.(de|com)"),
    ("jazzhr", r"\.applytojob\.com"),
    ("jobvite", r"jobs\.jobvite\.com"),
    ("paylocity", r"recruiting\.paylocity\.com"),
    ("taleo", r"\.taleo\.net"),
    ("rippling", r"ats\.rippling\.com"),
    ("linkedin", r"linkedin\.com/jobs"),
    ("indeed", r"indeed\.com"),
]

# Query params that identify a posting and must survive canonicalization.
KEEP_PARAMS = {"gh_jid", "jid", "jobid", "job_id", "id", "jk", "vjk", "currentjobid", "token", "ojid", "pid"}


def detect_ats(url: str | None) -> str:
    if not url:
        return "other"
    for name, pattern in ATS_PATTERNS:
        if re.search(pattern, url, re.I):
            return name
    return "other"


def url_key(url: str) -> str:
    """Canonical key: lowercase host, no scheme/fragment/tracking params/trailing slash."""
    parts = urlsplit(url.strip())
    host = parts.netloc.lower().removeprefix("www.")
    path = re.sub(r"/+$", "", parts.path) or "/"
    if re.search(r"linkedin\.com", host):
        m = re.search(r"/jobs/view/(?:[^/]*?-)?(\d+)", path)
        if m:
            return f"linkedin.com/jobs/view/{m.group(1)}"
    if "indeed.com" in host:
        jk = dict(parse_qsl(parts.query)).get("jk") or dict(parse_qsl(parts.query)).get("vjk")
        if jk:
            return f"indeed.com/viewjob?jk={jk}"
    # Lever/Greenhouse/Ashby apply pages are the same posting as the description page.
    path = re.sub(r"/(apply|application)$", "", path)
    query = urlencode(sorted((k.lower(), v) for k, v in parse_qsl(parts.query) if k.lower() in KEEP_PARAMS))
    return urlunsplit(("", host, path, query, "")).lstrip("/")


def host_of(url: str) -> str:
    return urlsplit(url).netloc.lower()
