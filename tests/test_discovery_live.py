"""Live, read-only checks against public endpoints. Skipped unless AP_LIVE=1:

    AP_LIVE=1 uv run pytest tests/test_discovery_live.py -m live
"""

from __future__ import annotations

import os
import tempfile

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))

import pytest

from autopilot import db
from autopilot.discovery import ats_scan

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("AP_LIVE") != "1", reason="live network test: set AP_LIVE=1"),
]

COMPANIES = [
    {"name": "Anthropic", "careers_url": "https://job-boards.greenhouse.io/anthropic"},
    {"name": "Palantir", "careers_url": "https://jobs.lever.co/palantir"},
    {"name": "Ramp", "careers_url": "https://jobs.ashbyhq.com/ramp"},
    {"name": "ServiceNow", "careers_url": "https://jobs.smartrecruiters.com/ServiceNow"},
]


def test_live_ats_list_scan():
    lines, _ = ats_scan.run_node({"mode": "list", "companies": COMPANIES, "options": {"concurrency": 4}}, timeout_s=180)
    done = {l["company"] for l in lines if l["type"] == "company"}
    assert done == {c["name"] for c in COMPANIES}
    jobs = [l for l in lines if l["type"] == "job"]
    assert jobs and all(l["url"].startswith("https://") for l in jobs)
    assert sum(1 for l in jobs if l["postedPrecision"] == "exact") > len(jobs) / 2


def test_live_jobspy_indeed(tmp_path):
    from jobspy import scrape_jobs

    from autopilot.discovery import boards

    boards.install_timestamp_capture()
    boards.take_captured()
    df = scrape_jobs(site_name=["indeed"], search_term="software engineer", location="United States",
                     results_wanted=5, hours_old=1, verbose=0)
    captured = boards.take_captured()
    rows = [boards.map_board_row(r, "indeed", "software engineer", captured) for r in df.to_dict("records")]
    rows = [r for r in rows if r]
    assert rows, df.attrs
    assert any(r["posted_precision"] == "exact" for r in rows)
    conn = db.connect(tmp_path / "t.db")
    for r in rows:
        db.upsert_job(conn, r["url"], r)


SITES = [
    {"name": "Microsoft", "careers_url": "https://microsoft.eightfold.ai/careers?domain=microsoft.com",
     "eightfold": {"sort_by": "timestamp"}, "max_pages": 1},
    {"name": "Apple", "careers_url": "https://jobs.apple.com/en-us/search",
     "apple": {"queries": ["software engineer"], "sort": "newest"}, "max_pages": 1},
    {"name": "JPMorgan Chase", "careers_url": "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/jobs",
     "max_pages": 1},
    {"name": "Cisco", "provider": "phenom", "careers_url": "https://careers.cisco.com", "phenom": {"urlPrefix": "global/en"},
     "max_pages": 1},
]


def test_live_career_sites():
    lines, _ = ats_scan.run_node({"mode": "list", "companies": SITES, "options": {"concurrency": 4}}, timeout_s=240)
    done = {l["company"] for l in lines if l["type"] == "company"}
    assert done == {s["name"] for s in SITES}, [l for l in lines if l["type"] == "error"]
    jobs = [l for l in lines if l["type"] == "job"]
    by = {s["name"]: [j for j in jobs if j["portal_index"] == i] for i, s in enumerate(SITES)}
    assert all(by.values())
    assert all(j["postedPrecision"] == "exact" for j in by["Apple"])
    ages = [j["postedAt"] for j in by["Microsoft"]]
    # Newest first (the sort key is Eightfold's own; posting times can differ from it by seconds).
    assert all(a >= b - 5 * 60_000 for a, b in zip(ages, ages[1:]))


def test_live_indeed_company_operator():
    from jobspy import scrape_jobs

    from autopilot.discovery import boards

    q = boards.indeed_company_query("software engineer", ["Target", "Intuit"])
    df = scrape_jobs(site_name=["indeed"], search_term=q, location="United States", results_wanted=20, verbose=0)
    rows = df.to_dict("records")
    assert rows, df.attrs
    keep = boards.company_matcher([{"name": "Target"}, {"name": "Intuit"}])
    assert sum(1 for r in rows if keep(r)) >= len(rows) * 0.8
