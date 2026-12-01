"""Discovery: JobSpy row mapping, ATS routing, baseline per search term, LinkedIn backoff. No network."""

from __future__ import annotations

import os
import tempfile
import time
from datetime import date, datetime

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))

import pandas as pd
import pytest

from autopilot import config, db
from autopilot.discovery import boards
from autopilot.discovery.prefilter import prefilter

MIN = 60_000


def _ms(iso):
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


class FakeSettings:
    def __init__(self, discovery=None, search=None):
        self.search = {"titles": ["Software Engineer"], "title_include": ["engineer"], "title_exclude": [],
                       "locations": ["United States"], "remote_ok": True, "max_age_minutes": 60, **(search or {})}
        self.discovery = {"boards": ["linkedin", "indeed"], "boards_location": "United States",
                          "results_per_term": 5, "proxies": [], "boards_delay_seconds": [0, 0],
                          "linkedin_detail_delay_seconds": [0, 0], **(discovery or {})}

    def section(self, name):
        return {"search": self.search, "discovery": self.discovery}.get(name, {})


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


COLUMNS = ["id", "site", "job_url", "job_url_direct", "title", "company", "location", "date_posted", "job_type",
           "interval", "min_amount", "max_amount", "currency", "is_remote", "description"]


def frame(rows, errors=None):
    df = pd.DataFrame([{c: r.get(c) for c in COLUMNS} for r in rows], columns=COLUMNS)
    df.attrs = {"errors": errors or {}, "warnings": {}}
    return df


def li_row(n, **kw):
    return {"id": f"li-{n}", "site": "linkedin", "job_url": f"https://www.linkedin.com/jobs/view/{n}",
            "title": "Software Engineer", "company": "Acme", "location": "New York, NY, USA",
            "date_posted": date.today(), "is_remote": False, **kw}


def in_row(key, **kw):
    return {"id": f"in-{key}", "site": "indeed", "job_url": f"https://www.indeed.com/viewjob?jk={key}",
            "title": "Backend Engineer", "company": "Beta", "location": "Austin, TX, US",
            "date_posted": date.today(), "is_remote": False, "description": "Python", **kw}


# ------------------------------------------------------------------ mapping

def test_route_ats():
    assert boards.route_ats("linkedin", "https://boards.greenhouse.io/acme/jobs/1") == "greenhouse"
    assert boards.route_ats("linkedin", "https://acme.wd5.myworkdayjobs.com/Ext/job/X_R1") == "workday"
    assert boards.route_ats("linkedin", None) == "linkedin"
    assert boards.route_ats("linkedin", "https://careers.acme.com/job/1") == "other"
    assert boards.route_ats("linkedin", None, easy_apply=True) == "linkedin"
    assert boards.route_ats("indeed", None) == "indeed"
    assert boards.route_ats("indeed", "https://jobs.lever.co/acme/1") == "lever"
    assert boards.route_ats("indeed", "https://careers.acme.com/1") == "other"
    assert boards.route_ats("zip_recruiter", "https://jobs.ashbyhq.com/acme/1") == "ashby"
    assert boards.route_ats("zip_recruiter", None) == "other"
    assert boards.route_ats("indeed", "https://grnh.se/t9jbdfv84us") == "greenhouse"
    assert boards.route_ats("linkedin", "https://smrtr.io/abc") == "smartrecruiters"


def test_map_board_row_from_fake_dataframe():
    now = db.now_ms()
    df = frame([
        li_row(1, job_url_direct=float("nan"), min_amount=float("nan")),
        li_row(2, job_url_direct="https://job-boards.greenhouse.io/acme/jobs/9"),
        in_row("k1", job_url_direct=None, interval="hourly", min_amount=50.0, max_amount=60.0, currency="USD"),
        in_row("k2", job_url_direct="https://jobs.lever.co/beta/xyz"),
        {"job_url": None, "title": "broken"},
    ])
    rows = df.to_dict("records")
    captured = {"https://www.indeed.com/viewjob?jk=k1": (now - 7 * MIN, "exact")}
    jobs = [boards.map_board_row(r, r.get("site") or "linkedin", "Software Engineer", captured) for r in rows]
    li1, li2, in1, in2, broken = jobs
    assert broken is None
    assert li1["ats"] == "linkedin" and li1["apply_url"] == li1["url"] and li1["source"] == "board:linkedin"
    assert li1["posted_precision"] == "day" and li1["salary_min"] is None and li1["description"] is None
    assert li2["ats"] == "greenhouse" and li2["apply_url"] == "https://job-boards.greenhouse.io/acme/jobs/9"
    assert in1["ats"] == "indeed" and in1["easy_apply"] == 1
    assert in1["posted_at"] == now - 7 * MIN and in1["posted_precision"] == "exact"
    assert (in1["salary_min"], in1["salary_max"], in1["salary_currency"]) == (104000.0, 124800.0, "USD")
    assert in2["ats"] == "lever" and in2["easy_apply"] == 0
    assert li1["raw_json"]["search_term"] == "Software Engineer"


def test_site_kwargs_respect_jobspy_limits():
    s = FakeSettings(search={"max_age_minutes": 90})
    kw = boards.site_kwargs("indeed", "Software Engineer", s.discovery, s.search)
    assert kw["hours_old"] == 2 and kw["site_name"] == ["indeed"]
    for banned in ("easy_apply", "job_type", "is_remote"):
        assert banned not in kw
    kw = boards.site_kwargs("linkedin", "x", s.discovery, FakeSettings(search={"max_age_minutes": 30}).search)
    assert kw["hours_old"] == 1 and kw["fetch_description"] is False and "easy_apply" not in kw
    kw = boards.site_kwargs("zip_recruiter", "x", {**s.discovery, "proxies": ["p:1"]}, s.search)
    assert kw["proxies"] == ["p:1"]


def test_timestamp_extractors_and_wrapper():
    now = db.now_ms()
    assert boards.linkedin_relative_ms("15 minutes ago", now) == now - 15 * MIN
    assert boards.linkedin_relative_ms("Just now", now) == now
    assert boards.linkedin_relative_ms("30 seconds ago", now) == now - 30_000
    assert boards.linkedin_relative_ms("2 hours ago", now) is None
    assert boards.linkedin_relative_ms("1 day ago", now) is None
    assert boards._indeed_ts({"dateOnIndeed": 1_800_000_000_000}) == (1_800_000_000_000, "exact")
    assert boards._zip_ts({"postedAtUtc": "2026-11-18T10:00:00Z"})[0] == _ms("2026-11-18T10:00:00+00:00")

    class Post:
        job_url = "https://example.com/1"

    class Scraper:
        def _process_job(self, raw):
            return Post()

    boards._wrap(Scraper, boards._indeed_ts)
    boards._wrap(Scraper, boards._indeed_ts)  # idempotent
    boards.take_captured()
    Scraper()._process_job({"dateOnIndeed": 123_456_789_000})
    assert boards.take_captured() == {"https://example.com/1": (123_456_789_000, "exact")}
    assert boards.install_timestamp_capture() is True


LINKEDIN_HTML = """<html><body>
<code id="applyUrl" style="display: none"><!--"https://www.linkedin.com/jobs/view/externalApply/1?url=https%3A%2F%2Fjob-boards%2Egreenhouse%2Eio%2Facme%2Fjobs%2F9%3Fgh_src%3Dli&urlHash=x"--></code>
<script type="application/ld+json">{"@context":"http://schema.org","@type":"JobPosting","datePosted":"2026-11-18T10:05:00.000Z","description":"&lt;p&gt;Hi&lt;/p&gt;"}</script>
<div class="show-more-less-html__markup"><p>Build things</p></div>
</body></html>"""


def test_parse_linkedin_job_page():
    d = boards.parse_linkedin_job_page(LINKEDIN_HTML)
    assert d["apply_url"] == "https://job-boards.greenhouse.io/acme/jobs/9?gh_src=li"
    assert d["easy_apply"] is False
    assert d["posted_at"] == _ms("2026-11-18T10:05:00+00:00") and d["posted_precision"] == "exact"
    assert d["description"] == "Build things"
    easy = boards.parse_linkedin_job_page("<html><div class='show-more-less-html__markup'>x</div></html>")
    assert easy["easy_apply"] is True and "apply_url" not in easy


# ------------------------------------------------------------------ scan

def test_scan_baseline_backoff_and_linkedin_details(conn):
    s = FakeSettings(discovery={"linkedin_job_pages": True})
    plan = {
        ("linkedin", 1): frame([li_row(1), li_row(2)]),
        ("indeed", 1): frame([in_row("a")]),
        ("linkedin", 2): frame([li_row(1), li_row(3)]),
        ("indeed", 2): frame([in_row("a"), in_row("b")]),
        ("linkedin", 3): frame([], errors={"linkedin": "response status code 429 (blocked: use a proxy)"}),
        ("indeed", 3): frame([]),
    }
    round_no = {"n": 1}
    calls = []

    def fake_scrape(**kw):
        site = kw["site_name"][0]
        calls.append((site, kw["hours_old"], kw["search_term"]))
        return plan[(site, round_no["n"])]

    fetched = []

    def fake_fetch(url, proxies=None):
        fetched.append(url)
        return {"apply_url": "https://job-boards.greenhouse.io/acme/jobs/9", "easy_apply": False,
                "posted_at": db.now_ms() - 3 * MIN, "posted_precision": "exact", "description": "Build things"}

    # Round 1: first scan of each search: everything is baseline, no LinkedIn detail requests.
    st = boards.scan(conn, s, scrape=fake_scrape, sleep=lambda _: None, fetch_job=fake_fetch)
    assert st["boards_new"] == 3 and st["boards_baseline"] == 3 and fetched == []
    assert calls[0] == ("linkedin", 1, "Software Engineer")
    assert db.kv_get(conn, "baseline:board:linkedin|software engineer|united states")

    # Round 2: only the unseen postings are new; the LinkedIn one gets its job page read and is routed to Greenhouse.
    round_no["n"] = 2
    st = boards.scan(conn, s, scrape=fake_scrape, sleep=lambda _: None, fetch_job=fake_fetch)
    assert st["boards_new"] == 2 and st["boards_baseline"] == 0 and st["boards_linkedin_details"] == 1
    assert fetched == ["https://www.linkedin.com/jobs/view/3"]
    li3 = conn.execute("SELECT * FROM jobs WHERE url='https://www.linkedin.com/jobs/view/3'").fetchone()
    assert li3["ats"] == "greenhouse" and li3["easy_apply"] == 0 and li3["posted_precision"] == "exact"
    assert li3["apply_url"] == "https://job-boards.greenhouse.io/acme/jobs/9" and li3["description"] == "Build things"
    counts = prefilter(conn, s)
    assert counts == {"candidate": 2}

    # Round 3: LinkedIn answers 429 -> backoff; the next scan skips LinkedIn entirely.
    round_no["n"] = 3
    st = boards.scan(conn, s, scrape=fake_scrape, sleep=lambda _: None, fetch_job=fake_fetch)
    assert st["boards_linkedin_backoff"] is True and "linkedin:Software Engineer" in st["boards_errors"]
    assert float(db.kv_get(conn, boards.LINKEDIN_BACKOFF_KEY)) > time.time() + 30 * 60
    calls.clear()
    st = boards.scan(conn, s, scrape=fake_scrape, sleep=lambda _: None, fetch_job=fake_fetch)
    assert [c[0] for c in calls] == ["indeed"] and st["boards_linkedin_backoff"] is True


def test_linkedin_job_pages_off_by_default(conn):
    df = frame([li_row(7)])
    fetched = []
    boards.scan(conn, FakeSettings(discovery={"boards": ["linkedin"]}), scrape=lambda **kw: df, sleep=lambda _: None,
                fetch_job=lambda *a: fetched.append(a) or {})
    df2 = frame([li_row(7), li_row(8)])
    st = boards.scan(conn, FakeSettings(discovery={"boards": ["linkedin"]}), scrape=lambda **kw: df2,
                     sleep=lambda _: None, fetch_job=lambda *a: fetched.append(a) or {})
    assert fetched == [] and st["boards_linkedin_unread"] == 1 and "boards_linkedin_details" not in st
    row = conn.execute("SELECT ats FROM jobs WHERE url LIKE '%/8'").fetchone()
    assert row["ats"] == "linkedin"


def test_scan_survives_scraper_exception(conn):
    def boom(**kw):
        raise RuntimeError("HTTP 429 Too Many Requests")

    st = boards.scan(conn, FakeSettings(discovery={"boards": ["linkedin"]}), scrape=boom, sleep=lambda _: None,
                     fetch_job=lambda *a: {})
    assert "linkedin:Software Engineer" in st["boards_errors"]
    assert float(db.kv_get(conn, boards.LINKEDIN_BACKOFF_KEY)) > time.time()


# ------------------------------------------------------------------ target companies

TARGETS = [{"name": "NVIDIA", "linkedin_company_id": 3608}, {"name": "Target"}, {"name": "Capital One", "aliases": ["Capital One Financial"]},
           {"name": "Intuit", "linkedin_company_id": "1666"}]


def test_plan_searches_for_target_companies(conn):
    s = FakeSettings(discovery={"target_companies": TARGETS, "indeed_companies_per_query": 3,
                                "indeed_target_searches_per_poll": 3},
                     search={"titles": ["Software Engineer", "Data Engineer"]})
    plan = boards.plan_searches(conn, s.discovery, s.search)
    regular = [p for p in plan if not p.extra and not p.keep]
    li = [p for p in plan if p.extra]
    ind = [p for p in plan if p.keep]
    assert len(regular) == 4  # 2 boards x 2 titles
    assert [p.extra for p in li] == [{"linkedin_company_ids": [1666, 3608]}] * 2 and [p.term for p in li] == [
        "Software Engineer", "Data Engineer"]
    assert li[0].key != regular[0].key and "|f_C:" in li[0].key
    # 2 titles x 2 company batches = 4 Indeed searches, capped at 3 per poll and rotated.
    assert [p.term for p in ind] == [
        'Software Engineer (company:"NVIDIA" OR company:"Target" OR company:"Capital One")',
        'Software Engineer (company:"Intuit")',
        'Data Engineer (company:"NVIDIA" OR company:"Target" OR company:"Capital One")',
    ]
    nxt = [p.term for p in boards.plan_searches(conn, s.discovery, s.search) if p.keep]
    assert nxt[0] == 'Data Engineer (company:"Intuit")' and len(nxt) == 3


def test_company_matcher():
    keep = boards.company_matcher([{"name": "Target"}, {"name": "Capital One", "aliases": ["Capital One Financial"]}])
    assert keep({"company": "Target"}) and keep({"company": "Target Corporation"})
    assert keep({"company": "Capital One, N.A."}) and keep({"company": "capital one financial"})
    assert not keep({"company": "Shipt"}) and not keep({"company": "Targeted Media"}) and not keep({"company": None})


def test_scan_runs_target_searches(conn):
    s = FakeSettings(discovery={"boards": ["linkedin", "indeed"], "target_companies": TARGETS[:2]},
                     search={"titles": ["Software Engineer"]})
    calls = []

    def fake_scrape(**kw):
        calls.append(kw)
        if kw["site_name"] == ["indeed"] and "company:" in kw["search_term"]:
            return frame([in_row("t1", company="Target"), in_row("t2", company="Shipt"),
                          in_row("t3", company="NVIDIA", job_url_direct="https://nvidia.wd5.myworkdayjobs.com/x/job/y_R1")])
        if kw.get("linkedin_company_ids"):
            return frame([li_row(50, company="NVIDIA")])
        return frame([])

    for _ in range(2):  # first poll sets the baselines, second ingests
        st = boards.scan(conn, s, scrape=fake_scrape, sleep=lambda _: None, fetch_job=lambda *a: {})
    li_target = [c for c in calls if c.get("linkedin_company_ids")]
    assert li_target and li_target[0]["linkedin_company_ids"] == [3608] and li_target[0]["hours_old"] == 1
    assert st["boards_target_searches"] == 2 and st["boards_target_kept"] == 3 and st["boards_target_dropped"] == 1
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE company='Shipt'").fetchone()[0] == 0
    nv = conn.execute("SELECT * FROM jobs WHERE url LIKE '%jk=t3'").fetchone()
    assert nv["ats"] == "workday" and nv["status_reason"] == "baseline"
