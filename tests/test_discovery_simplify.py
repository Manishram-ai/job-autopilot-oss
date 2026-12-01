"""SimplifyJobs new-grad list source. No network: the list and the page reads are faked."""

from __future__ import annotations

import json
import os
import tempfile
import time
import urllib.error

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))

import pytest

from autopilot import config, db
from autopilot.discovery import simplify
from autopilot.discovery.prefilter import prefilter

DAY = 86_400


class FakeSettings:
    def __init__(self, simplify_opts=None):
        self.search = {
            "title_include": ["software engineer", "new grad"],
            "title_exclude": [r"\bintern\b", r"\bsenior\b"],
            "locations": ["United States"],
            "remote_ok": True,
            "max_age_minutes": 60,
            "company_exclude": ["Amazon"],
        }
        self.discovery = {"simplify": {"enabled": True, "per_scan": 10, "poll_minutes": 30, **(simplify_opts or {})}}

    def section(self, name):
        return {"search": self.search, "discovery": self.discovery}.get(name, {})


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def listing(i, title="Software Engineer, New Grad", age_days=3, **kw):
    return {"id": f"id{i}", "company_name": kw.pop("company", "Acme"), "title": title,
            "url": kw.pop("url", f"https://job-boards.greenhouse.io/acme/jobs/{i}"),
            "locations": kw.pop("locations", ["Seattle, WA"]), "category": kw.pop("category", "Software"),
            "date_posted": time.time() - age_days * DAY, "active": kw.pop("active", True), "is_visible": True,
            "degrees": ["Bachelor's"], "sponsorship": "Other", **kw}


def fetcher(listings):
    calls = []

    def fetch(etag):
        calls.append(etag)
        return 200, json.dumps(listings), '"v1"'
    fetch.calls = calls
    return fetch


def reader(url):
    return {"description": f"Full posting text for {url}. " * 30, "location": "Seattle, WA"}


def test_scan_inserts_fresh_new_grad_roles_and_skips_the_rest(conn):
    rows = [
        listing(1),
        listing(2, age_days=45),                      # older than max_age_days
        listing(3, active=False),                     # closed on the list
        listing(4, category="Hardware"),              # not a chosen category
        listing(5, title="Software Engineer Intern"), # title filter
        listing(6, company="Amazon"),                 # company_exclude
        listing(7, locations=["Toronto, ON"]),        # location
    ]
    stats = simplify.scan(conn, FakeSettings(), fetch=fetcher(rows), reader=reader)
    assert stats["simplify_new"] == 1
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["source"] == "simplify" and job["ats"] == "greenhouse" and job["posted_precision"] == "exact"
    assert "Full posting text" in job["description"] and "SimplifyJobs" in job["description"]
    assert job["status"] == "new"


def test_per_scan_caps_page_reads_and_the_next_scan_continues(conn):
    rows = [listing(i) for i in range(1, 6)]
    s = FakeSettings({"per_scan": 2})
    fetch = fetcher(rows)
    assert simplify.scan(conn, s, fetch=fetch, reader=reader)["simplify_new"] == 2
    assert simplify.scan(conn, s, fetch=fetch, reader=reader)["simplify_new"] == 2
    assert simplify.scan(conn, s, fetch=fetch, reader=reader)["simplify_new"] == 1
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 5
    assert len(fetch.calls) == 1  # the list is fetched once per poll_minutes, then read from the local copy


def test_unreadable_page_keeps_the_listing_and_a_taken_down_one_is_remembered(conn):
    def flaky(url):
        if url.endswith("/1"):
            return None  # script-only page
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    stats = simplify.scan(conn, FakeSettings(), fetch=fetcher([listing(1), listing(2)]), reader=flaky)
    assert stats["simplify_new"] == 1 and stats["simplify_unread"] == 1 and stats["simplify_closed"] == 1
    kept = conn.execute("SELECT * FROM jobs WHERE url LIKE '%/1'").fetchone()
    assert kept["status"] == "new" and "could not be read" in kept["description"]
    gone = conn.execute("SELECT * FROM jobs WHERE url LIKE '%/2'").fetchone()
    assert gone["status"] == "filtered_out" and gone["status_reason"] == "closed"


def test_prefilter_gives_simplify_roles_their_longer_window(conn):
    s = FakeSettings()
    simplify.scan(conn, s, fetch=fetcher([listing(1, age_days=10)]), reader=reader)
    # A 10-day-old posting from any other source is stale under max_age_minutes=60.
    db.upsert_job(conn, "example.com/jobs/9", {"url": "https://example.com/jobs/9", "source": "ats", "company": "Beta",
                                               "title": "Software Engineer", "location": "Seattle, WA",
                                               "posted_at": db.now_ms() - 10 * DAY * 1000, "posted_precision": "exact"})
    counts = prefilter(conn, s)
    assert counts == {"candidate": 1, "stale": 1}
    assert conn.execute("SELECT source FROM jobs WHERE status='candidate'").fetchone()["source"] == "simplify"


def test_disabled_does_nothing(conn):
    assert simplify.scan(conn, FakeSettings({"enabled": False}), fetch=fetcher([listing(1)]), reader=reader) == {}
