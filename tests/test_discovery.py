"""Discovery: ATS job mapping, url keys, baseline, prefilter, portals. No network."""

from __future__ import annotations

import json
import os
import tempfile

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))

import pytest

from autopilot import config, db
from autopilot.ats import url_key
from autopilot.discovery import ats_scan, portals
from autopilot.discovery.common import TitleFilter, location_reason, looks_us
from autopilot.discovery.prefilter import prefilter

NOW = 1_800_000_000_000
MIN = 60_000


class FakeSettings:
    def __init__(self, search=None, discovery=None):
        self.search = {
            "titles": ["Software Engineer"],
            "title_include": ["software engineer", "backend"],
            "title_exclude": [r"\bintern\b", r"\bmanager\b"],
            "locations": ["United States", "USA", "New York", "San Francisco"],
            "remote_ok": True,
            "max_age_minutes": 60,
            **(search or {}),
        }
        self.discovery = {"ats_poll_minutes": 10, **(discovery or {})}

    def section(self, name):
        return {"search": self.search, "discovery": self.discovery}.get(name, {})


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def job_line(i, provider="greenhouse", title="Software Engineer", posted=None, precision=None, portal=0, **kw):
    url = kw.pop("url", f"https://job-boards.greenhouse.io/acme/jobs/{i}")
    line = {
        "type": "job", "portal_index": portal, "provider": provider, "company": "Acme", "title": title, "url": url,
        "apply_url": url, "location": kw.pop("location", "San Francisco, CA"), "remote": kw.pop("remote", None),
        "description": kw.pop("description", None), "postedAt": posted,
        "postedPrecision": precision or ("exact" if posted else "none"),
        "board": "acme", "external_id": str(i),
    }
    line.update(kw)
    return line


ENTRY = {"name": "Acme", "careers_url": "https://job-boards.greenhouse.io/acme"}


# ------------------------------------------------------------------ mapping & keys

def test_ats_name_mapping():
    for p in ["greenhouse", "lever", "ashby", "workday", "smartrecruiters", "icims", "rippling", "jobvite"]:
        assert ats_scan.ats_name(p, None) == p
    assert ats_scan.ats_name("mystery", "https://boards.greenhouse.io/acme/jobs/1") == "greenhouse"
    assert ats_scan.ats_name(None, "https://acme.wd5.myworkdayjobs.com/x/job/y") == "workday"
    assert ats_scan.ats_name("mystery", "https://example.com/jobs/1") == "other"
    # LinkedIn/Indeed are not career-page providers.
    assert ats_scan.ats_name(None, "https://www.linkedin.com/jobs/view/1") == "other"


def test_map_ats_job_fields():
    line = job_line(1, provider="lever", posted=NOW - 5 * MIN, url="https://jobs.lever.co/acme/abc",
                    apply_url="https://jobs.lever.co/acme/abc/apply", location="Remote - US", salary_min=100.0,
                    salary_max=150.0, salary_currency="USD")
    job = ats_scan.map_ats_job(line, ENTRY)
    assert job["source"] == "ats:lever" and job["ats"] == "lever"
    assert job["posted_at"] == NOW - 5 * MIN and job["posted_precision"] == "exact"
    assert job["remote"] == 1
    assert job["raw_json"]["portal"] == "job-boards.greenhouse.io/acme"
    assert job["raw_json"]["posted_at_is_created_at"] is True
    assert (job["salary_min"], job["salary_max"], job["salary_currency"]) == (100.0, 150.0, "USD")
    nodate = ats_scan.map_ats_job(job_line(2, posted=None, precision="exact"), ENTRY)
    assert nodate["posted_precision"] == "none" and nodate["posted_at"] is None


def test_url_keys_merge_apply_and_posting_pages():
    assert url_key("https://jobs.lever.co/acme/abc/apply") == url_key("https://jobs.lever.co/acme/abc")
    assert url_key("https://jobs.ashbyhq.com/acme/123/application") == url_key("https://jobs.ashbyhq.com/acme/123")
    assert url_key("https://www.linkedin.com/jobs/view/software-engineer-at-acme-4012345678/?trk=x") == \
        "linkedin.com/jobs/view/4012345678"
    assert url_key("https://www.indeed.com/viewjob?jk=abc123&from=serp") == "indeed.com/viewjob?jk=abc123"
    assert url_key("https://stripe.com/jobs/search?gh_jid=42&utm_source=x") == "stripe.com/jobs/search?gh_jid=42"


# ------------------------------------------------------------------ baseline

def test_first_scan_of_a_portal_is_baseline(conn):
    s = FakeSettings()
    stats = {}
    now = db.now_ms()
    lines = [
        job_line(1, posted=now - 10 * 86_400_000),                   # old, exact
        job_line(2, posted=None),                                    # no date
        job_line(3, posted=now - 5 * MIN),                           # exact and fresh: kept
        job_line(4, posted=now - 3 * MIN, precision="day"),          # day precision: parked
        {"type": "company", "portal_index": 0, "count": 4},
    ]
    fresh = ats_scan.ingest(conn, [ENTRY], lines, s.search, stats, now=now)
    assert [l["external_id"] for _, l, _ in fresh] == ["3"]
    assert stats["ats_new"] == 4 and stats["ats_baseline"] == 3
    rows = {r["url"].rsplit("/", 1)[1]: r for r in conn.execute("SELECT * FROM jobs")}
    assert rows["1"]["status"] == "filtered_out" and rows["1"]["status_reason"] == "baseline"
    assert rows["3"]["status"] == "new"
    assert db.kv_get(conn, "baseline:portal:job-boards.greenhouse.io/acme")

    # Second scan: the same jobs are not new; a new posting without a date stays 'new'.
    stats2 = {}
    fresh2 = ats_scan.ingest(conn, [ENTRY], lines[:-1] + [job_line(5), {"type": "company", "portal_index": 0}],
                             s.search, stats2)
    assert stats2["ats_new"] == 1 and stats2.get("ats_baseline", 0) == 0
    assert [l["external_id"] for _, l, _ in fresh2] == ["5"]


def test_failed_portal_sets_no_baseline(conn):
    stats = {}
    lines = [{"type": "error", "portal_index": 0, "company": "Acme", "error": "HTTP 500"}]
    assert ats_scan.ingest(conn, [ENTRY], lines, FakeSettings().search, stats) == []
    assert stats["ats_errors"] == 1
    assert db.kv_get(conn, "baseline:portal:job-boards.greenhouse.io/acme") is None


def test_scan_with_fake_node_runs_details_for_title_matches(conn, monkeypatch):
    now = db.now_ms()
    db.kv_set(conn, "baseline:portal:job-boards.greenhouse.io/acme", "1")  # baseline already taken
    wd_entry = {"name": "Wd", "careers_url": "https://wd.wd5.myworkdayjobs.com/Ext"}
    db.kv_set(conn, f"baseline:portal:{portals.portal_key(wd_entry)}", "1")
    calls = []

    def fake_run_node(request, timeout_s, request_timeout_s=30):
        calls.append(request)
        if request["mode"] == "list":
            return [
                job_line(1, title="Senior Software Engineer", posted=now - 2 * MIN, location="Hybrid"),
                job_line(2, title="Marketing Manager", posted=now - 2 * MIN),
                job_line(3, provider="workday", title="Backend Engineer", posted=None, portal=1,
                         url="https://wd.wd5.myworkdayjobs.com/Ext/job/X/Backend-Engineer_R1", location="2 Locations"),
                {"type": "company", "portal_index": 0}, {"type": "company", "portal_index": 1},
                {"type": "summary", "cache": {"hits": 0, "misses": 2, "revalidated": 0}},
            ], ""
        out = []
        for j in request["jobs"]:
            if j["provider"] == "greenhouse":
                out.append({"type": "detail", "id": j["id"], "description": "Build APIs", "location": "Hybrid · Austin, TX"})
            else:
                out.append({"type": "detail", "id": j["id"], "description": "WD job", "location": "Austin, TX · Remote",
                            "postedAt": now - 20 * MIN, "postedPrecision": "exact"})
        return out, ""

    monkeypatch.setattr(ats_scan, "run_node", fake_run_node)
    stats = ats_scan.scan(conn, FakeSettings(), entries=[ENTRY, wd_entry])
    assert stats["ats_new"] == 3 and stats["ats_details"] == 2
    detail_req = calls[1]
    assert {j["provider"] for j in detail_req["jobs"]} == {"greenhouse", "workday"}  # the manager role is skipped
    gh = conn.execute("SELECT * FROM jobs WHERE title='Senior Software Engineer'").fetchone()
    assert gh["description"] == "Build APIs" and gh["location"] == "Hybrid · Austin, TX"
    wd = conn.execute("SELECT * FROM jobs WHERE source='ats:workday'").fetchone()
    assert wd["location"] == "Austin, TX · Remote" and wd["remote"] == 1
    assert wd["posted_precision"] == "exact" and wd["fresh_at"] == now - 20 * MIN
    counts = prefilter(conn, FakeSettings())
    assert counts == {"candidate": 2, "title_excluded": 1}


# ------------------------------------------------------------------ prefilter

def insert(conn, i, title="Software Engineer", location="New York, NY", posted=None, precision="none",
           first_seen=None, company="Acme", ats="greenhouse", remote=None, raw=None):
    job = {"url": f"https://example.com/jobs/{i}", "source": "test", "ats": ats, "company": company, "title": title,
           "location": location, "posted_at": posted, "posted_precision": precision, "remote": remote,
           "raw_json": raw}
    jid, _ = db.upsert_job(conn, f"example.com/jobs/{i}", job)
    if first_seen is not None:
        conn.execute("UPDATE jobs SET first_seen_at=?, fresh_at=CASE WHEN posted_precision='exact' THEN fresh_at ELSE ? END "
                     "WHERE id=?", (first_seen, first_seen, jid))
    return jid


def reason(conn, jid):
    r = db.get_job(conn, jid)
    return r["status_reason"] if r["status"] == "filtered_out" else r["status"]


def test_prefilter_rules(conn):
    now = db.now_ms()
    ids = {
        "ok": insert(conn, 1),
        "intern": insert(conn, 2, title="Software Engineer Intern"),
        "sales": insert(conn, 3, title="Account Executive"),
        "london": insert(conn, 4, location="London, UK"),
        "austin": insert(conn, 5, location="Austin, TX", company="B"),
        "remote_eu": insert(conn, 6, location="Remote - Europe", company="C"),
        "hybrid": insert(conn, 7, location="Hybrid", company="D"),
        "stale_exact": insert(conn, 8, posted=now - 3 * 3_600_000, precision="exact", company="E"),
        "fresh_exact": insert(conn, 9, posted=now - 30 * MIN, precision="exact", company="F"),
        "stale_seen": insert(conn, 10, first_seen=now - 2 * 3_600_000, company="G"),
        "day_old": insert(conn, 11, posted=now - 4 * 86_400_000, precision="day", company="H"),
        "day_today": insert(conn, 12, posted=now - 3_600_000, precision="day", company="I"),
        "lever_draft": insert(conn, 13, posted=now - 30 * 3_600_000, precision="exact", company="J",
                              raw={"posted_at_is_created_at": True}),
        "lever_old": insert(conn, 14, posted=now - 9 * 86_400_000, precision="exact", company="K",
                            raw={"posted_at_is_created_at": True}),
    }
    counts = prefilter(conn, FakeSettings())
    got = {k: reason(conn, v) for k, v in ids.items()}
    assert got == {
        "ok": "candidate", "intern": "title_excluded", "sales": "title_not_included", "london": "location",
        "austin": "candidate", "remote_eu": "candidate", "hybrid": "candidate", "stale_exact": "stale",
        "fresh_exact": "candidate", "stale_seen": "stale", "day_old": "stale", "day_today": "candidate",
        "lever_draft": "candidate", "lever_old": "stale",
    }
    assert counts["candidate"] == 7 and counts["stale"] == 4
    assert not conn.execute("SELECT 1 FROM jobs WHERE status='new'").fetchone()


def test_prefilter_remote_ok_false(conn):
    jid = insert(conn, 1, location="Remote - Europe")
    prefilter(conn, FakeSettings({"remote_ok": False}))
    assert reason(conn, jid) == "location"


def test_prefilter_duplicates_and_already_applied(conn):
    applied = insert(conn, 1, company="Acme Inc", title="Software Engineer")
    db.set_status(conn, applied, "applied")
    app_id = db.start_application(conn, applied, "greenhouse", "w1")
    db.finish_application(conn, app_id, "applied")
    again = insert(conn, 2, company="Acme", title="Software Engineer (Remote)", ats="linkedin")
    # Two fresh copies of another role: the company-site copy wins over the LinkedIn one.
    li = insert(conn, 3, company="Beta", title="Backend Engineer", ats="linkedin")
    gh = insert(conn, 4, company="Beta", title="Backend Engineer", ats="greenhouse")
    counts = prefilter(conn, FakeSettings())
    assert reason(conn, again) == "already_applied"
    assert reason(conn, gh) == "candidate" and reason(conn, li) == "duplicate"
    assert counts == {"already_applied": 1, "candidate": 1, "duplicate": 1}


def test_title_filter_bad_regex_is_literal():
    f = TitleFilter.from_search({"title_include": ["c++ (", "backend"], "title_exclude": []})
    assert f.passes("Senior C++ ( Engineer") and f.passes("Backend Dev") and not f.passes("Designer")


def test_location_helpers():
    assert looks_us("Austin, TX") and looks_us("Remote (US)") and looks_us("US-CA-San Jose")
    assert not looks_us("Toronto, CA") and not looks_us("Bengaluru, IN") and not looks_us("London, UK")
    search = FakeSettings().search
    assert location_reason("3 Locations", None, search) is None
    assert location_reason("N/A", None, search) is None
    assert location_reason("Berlin, Germany", 0, search) == "location"
    assert location_reason("Berlin, Germany", 1, search) is None


# ------------------------------------------------------------------ portals

def test_example_portals_file():
    entries, path = portals.load_portals({"portals_file": "config/portals.example.yml"})
    assert path.name == "portals.example.yml"
    assert len(entries) >= 200
    from autopilot.ats import detect_ats
    kinds = {detect_ats(e["careers_url"]) for e in entries}
    assert {"greenhouse", "lever", "ashby", "smartrecruiters", "workday"} <= kinds
    keys = [portals.portal_key(e) for e in entries]
    assert len(keys) == len(set(keys))


def test_normalize_and_add_company(tmp_path):
    n = portals.normalize_careers_url
    assert n("https://jobs.lever.co/acme/1234-abcd/apply") == ("https://jobs.lever.co/acme", "lever")
    assert n("https://job-boards.greenhouse.io/acme/jobs/55") == ("https://job-boards.greenhouse.io/acme", "greenhouse")
    assert n("https://boards.greenhouse.io/embed/job_board?for=acme") == ("https://job-boards.greenhouse.io/acme", "greenhouse")
    assert n("ashby:acme") == ("https://jobs.ashbyhq.com/acme", "ashby")
    assert n("https://acme.wd5.myworkdayjobs.com/en-US/External/job/NY/SWE_R1") == \
        ("https://acme.wd5.myworkdayjobs.com/External", "workday")
    p = tmp_path / "portals.yml"
    p.write_text("# my boards\ntracked_companies:\n  - name: Old\n    careers_url: https://jobs.lever.co/old\n")
    e = portals.add_company("https://jobs.ashbyhq.com/newco/abc", path=p)
    assert e == {"name": "Newco", "careers_url": "https://jobs.ashbyhq.com/newco"}
    text = p.read_text()
    assert text.startswith("# my boards") and "jobs.ashbyhq.com/newco" in text
    loaded, _ = portals.load_portals({"portals_file": str(p)})
    assert [x["name"] for x in loaded] == ["Old", "Newco"]
    with pytest.raises(ValueError):
        portals.add_company("https://jobs.ashbyhq.com/newco", path=p)
    with pytest.raises(ValueError):
        portals.add_company("https://example.com/careers", path=p)


def test_min_interval_minutes(conn):
    e = {"name": "Big", "careers_url": "https://jobs.ashbyhq.com/big", "min_interval_minutes": 30}
    now = db.now_ms()
    assert ats_scan._due(conn, e, now)
    db.kv_set(conn, f"portal_last_scan:{portals.portal_key(e)}", str(now - 10 * MIN))
    assert not ats_scan._due(conn, e, now)
    assert ats_scan._due(conn, e, now + 25 * MIN)


def test_parse_lines_ignores_noise():
    text = 'warning\n{"type":"job","url":"u"}\n{broken\n\n{"type":"summary"}\n'
    assert [l["type"] for l in ats_scan.parse_lines(text)] == ["job", "summary"]
    assert json.dumps(ats_scan.parse_lines(""))  == "[]"


# ------------------------------------------------------------------ career-site front ends

def test_site_jobs_route_by_link():
    line = job_line(1, provider="eightfold", url="https://nvidia.eightfold.ai/careers?pid=1&domain=nvidia.com",
                    posted=None)
    entry = {"name": "NVIDIA", "careers_url": "https://nvidia.eightfold.ai/careers?domain=nvidia.com"}
    job = ats_scan.map_ats_job(line, entry)
    assert job["source"] == "site:eightfold" and job["ats"] == "other"
    wd = job_line(2, provider="phenom", url="https://careers.acme.com/us/en/job/R1/SWE",
                  apply_url="https://acme.wd5.myworkdayjobs.com/External/job/NY/SWE_R1")
    assert ats_scan.map_ats_job(wd, entry)["ats"] == "workday"


def test_prepare_entries_fills_queries_and_keys():
    search = {"titles": ["Software Engineer", "Backend Engineer"]}
    entries = [
        {"name": "Apple", "careers_url": "https://jobs.apple.com/en-us/search", "apple": {"sort": "newest"}},
        {"name": "Amazon", "careers_url": "https://www.amazon.jobs/en/search", "amazon": {"loc_query": "United States"}},
        {"name": "Google", "careers_url": "https://www.google.com/about/careers/applications/jobs/results/",
         "google": {"queries": ["sre"]}},
        {"name": "Stripe", "careers_url": "https://job-boards.greenhouse.io/stripe"},
    ]
    out = ats_scan.prepare_entries(entries, search)
    assert [e["name"] for e in out] == ["Apple", "Amazon", "Amazon", "Google", "Stripe"]
    assert out[0]["apple"] == {"sort": "newest", "queries": ["Software Engineer", "Backend Engineer"]}
    assert [e["amazon"]["base_query"] for e in out[1:3]] == ["Software Engineer", "Backend Engineer"]
    assert out[3]["google"]["queries"] == ["sre"]  # the entry's own queries win
    keys = [e["_key"] for e in out]
    assert len(set(keys)) == 5 and keys[4] == "job-boards.greenhouse.io/stripe"
    assert keys[0].startswith("jobs.apple.com/en-us/search|apple:")
    # A different title list is a different search, so it gets its own baseline.
    again = ats_scan.prepare_entries(entries, {"titles": ["Data Engineer"]})
    assert again[0]["_key"] != keys[0] and again[-1]["_key"] == keys[4]
    assert entries[0] == {"name": "Apple", "careers_url": "https://jobs.apple.com/en-us/search", "apple": {"sort": "newest"}}


def test_site_portal_first_scan_is_baseline(conn):
    entry = ats_scan.prepare_entries([{"name": "Google", "careers_url": "https://www.google.com/about/careers/applications/jobs/results/",
                                       "google": {"location": "United States"}}], {"titles": ["SWE"]})[0]
    lines = [job_line(i, provider="google", url=f"https://www.google.com/about/careers/applications/jobs/results/{i}")
             for i in range(3)] + [{"type": "company", "portal_index": 0}]
    stats = {}
    assert ats_scan.ingest(conn, [entry], lines, FakeSettings().search, stats) == []
    assert stats["ats_baseline"] == 3
    assert db.kv_get(conn, f"baseline:portal:{entry['_key']}")
    lines2 = lines[:-1] + [job_line(9, provider="google", url="https://www.google.com/about/careers/applications/jobs/results/9"),
                           {"type": "company", "portal_index": 0}]
    fresh = ats_scan.ingest(conn, [entry], lines2, FakeSettings().search, {})
    assert len(fresh) == 1
    row = db.get_job(conn, fresh[0][0])
    assert row["source"] == "site:google" and row["ats"] == "other" and row["status"] == "new"
    assert json.loads(row["raw_json"])["portal"] == entry["_key"]


def test_eightfold_postings_keep_their_pid(conn):
    from autopilot.discovery.common import job_key
    a = "https://nvidia.eightfold.ai/careers?pid=111&domain=nvidia.com"
    b = "https://nvidia.eightfold.ai/careers?pid=222&domain=nvidia.com"
    assert job_key(a) == "nvidia.eightfold.ai/careers?pid=111" and job_key(a) != job_key(b)
    assert job_key("https://stripe.com/jobs/search?gh_jid=42") == "stripe.com/jobs/search?gh_jid=42"
    entry = {"name": "NVIDIA", "careers_url": "https://nvidia.eightfold.ai/careers?domain=nvidia.com"}
    lines = [job_line(1, provider="eightfold", url=a), job_line(2, provider="eightfold", url=b),
             {"type": "company", "portal_index": 0}]
    stats = {}
    ats_scan.ingest(conn, [entry], lines, FakeSettings().search, stats)
    assert stats["ats_new"] == 2
