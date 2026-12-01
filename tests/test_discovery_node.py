"""Discovery: scripts/scan_ats.mjs and the vendored providers, driven through Node with stubbed HTTP. No network."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from autopilot.config import ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")
VENDOR = ROOT / "vendor" / "career-ops" / "providers"
SCRIPT = ROOT / "scripts" / "scan_ats.mjs"


def run_js(code: str):
    out = subprocess.run([NODE, "--input-type=module", "-e", code], capture_output=True, text=True, timeout=60,
                         cwd=ROOT)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def run_scanner(request: dict):
    out = subprocess.run([NODE, str(SCRIPT)], input=json.dumps(request), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return [json.loads(l) for l in out.stdout.splitlines() if l.startswith("{")]


def test_workday_posted_today_is_day_precision():
    res = run_js(f"""
      import wd, {{ parsePostedOn, parseWorkdayResponse }} from '{VENDOR / "workday.mjs"}';
      import {{ precisionOf }} from '{SCRIPT}';
      const now = new Date(2026, 10, 18, 15, 42, 7).getTime();   // local 15:42:07
      const mid = (d) => {{ const x = new Date(d); return [x.getHours(), x.getMinutes(), x.getSeconds()]; }};
      const jobs = parseWorkdayResponse({{ jobPostings: [
        {{ title: 'SWE', externalPath: '/job/NY/SWE_R1', postedOn: 'Posted Today' }},
        {{ title: 'SRE', externalPath: '/job/NY/SRE_R2', postedOn: 'Posted 30+ Days Ago' }},
      ] }}, {{ name: 'Acme', careers_url: 'https://acme.wd5.myworkdayjobs.com/Ext' }});
      console.log(JSON.stringify({{
        today: parsePostedOn('Posted Today', now), yesterday: parsePostedOn('Posted Yesterday', now),
        five: parsePostedOn('Posted 5 Days Ago', now), plus: parsePostedOn('Posted 30+ Days Ago', now) ?? null,
        todayParts: mid(parsePostedOn('Posted Today', now)),
        expectToday: new Date(2026, 10, 18).getTime(), expectFive: new Date(2026, 10, 13).getTime(),
        precision: jobs.map((j) => precisionOf('workday', j)), tags: jobs.map((j) => j.postedPrecision),
        url: jobs[0].url,
      }}));
    """)
    assert res["today"] == res["expectToday"] and res["todayParts"] == [0, 0, 0]
    assert res["today"] - res["yesterday"] in (86_400_000, 82_800_000, 90_000_000)  # DST-safe
    assert res["five"] == res["expectFive"] and res["plus"] is None
    assert res["precision"] == ["day", "none"] and res["tags"] == ["day", "day"]
    assert res["url"] == "https://acme.wd5.myworkdayjobs.com/Ext/job/NY/SWE_R1"


def test_precision_heuristics():
    res = run_js(f"""
      import {{ precisionOf }} from '{SCRIPT}';
      console.log(JSON.stringify([
        precisionOf('greenhouse', {{ postedAt: Date.parse('2026-11-18T09:13:27-05:00') }}),
        precisionOf('workable', {{ postedAt: Date.parse('2026-11-18') }}),
        precisionOf('lever', {{ postedAt: new Date(2026, 10, 18).getTime() }}),
        precisionOf('jobvite', {{ postedAt: Date.parse('2026-11-18T09:13:27Z') }}),
        precisionOf('ashby', {{}}),
      ]));
    """)
    assert res == ["exact", "day", "day", "day", "none"]


def test_greenhouse_list_only_reads_plain_list():
    res = run_js(f"""
      import gh from '{VENDOR / "greenhouse.mjs"}';
      const urls = [];
      const ctx = {{ fetchJson: async (url) => {{ urls.push(url); return {{ jobs: [
        {{ id: 7, title: 'SWE', absolute_url: 'https://acme.com/jobs?gh_jid=7', location: {{ name: 'Hybrid' }},
           first_published: '2026-11-18T10:00:00-05:00' }} ] }}; }} }};
      const jobs = await gh.fetch({{ name: 'Acme', careers_url: 'https://job-boards.greenhouse.io/acme',
                                     greenhouse: {{ listOnly: true }} }}, ctx);
      console.log(JSON.stringify({{ urls, job: jobs[0] }}));
    """)
    assert res["urls"] == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs"]  # no content=true, no /offices
    assert res["job"]["listingIdentity"] == {"ats_provider": "greenhouse", "board_slug": "acme", "posting_id": "7"}
    assert res["job"]["location"] == "Hybrid" and "description" not in res["job"]


def test_scanner_reports_errors_without_network():
    lines = run_scanner({"mode": "list", "companies": [
        {"name": "Nowhere", "careers_url": "https://example.com/careers"},
        {"name": "Local", "careers_url": "https://jobs.lever.co/acme", "api": "https://127.0.0.1/v0/postings/acme"},
    ], "options": {"concurrency": 2}})
    errors = {l["company"]: l for l in lines if l["type"] == "error"}
    assert "no provider recognises" in errors["Nowhere"]["error"]
    assert errors["Local"]["provider"] is None or errors["Local"]["error"]
    summary = lines[-1]
    assert summary["type"] == "summary" and summary["companies"] == 2 and summary["failed"] == 2
    lines = run_scanner({"mode": "details", "jobs": [
        {"id": 5, "provider": "paylocity", "url": "http://127.0.0.1:9/job/1", "entry": {}}]})
    assert lines[0] == {"type": "detail_error", "id": 5,
                        "error": "refusing request to a local/private address: 127.0.0.1", "status": None}


def test_scanner_job_line_shape():
    """A provider result is normalised into the JSON line Python ingests."""
    res = run_js(f"""
      import {{ precisionOf }} from '{SCRIPT}';
      import lever from '{VENDOR / "lever.mjs"}';
      const ctx = {{ fetchJson: async () => ([{{ id: 'u1', text: 'Backend Engineer', hostedUrl: 'https://jobs.lever.co/acme/u1',
        categories: {{ location: 'Austin, TX', commitment: 'Full-time' }}, workplaceType: 'remote', createdAt: 1795000000123,
        descriptionPlain: 'Do things', salaryRange: {{ currency: 'USD', interval: 'per-year-salary', min: 100, max: 200 }} }}]) }};
      const jobs = await lever.fetch({{ name: 'Acme', careers_url: 'https://jobs.lever.co/acme' }}, ctx);
      console.log(JSON.stringify({{ job: jobs[0], precision: precisionOf('lever', jobs[0]) }}));
    """)
    job = res["job"]
    assert job["url"] == "https://jobs.lever.co/acme/u1" and job["postedAt"] == 1795000000123
    assert job["location"] == "Austin, TX; Remote" and job["workplaceType"] == "remote"
    assert job["salary"]["min"] == 100 and res["precision"] == "exact"


def test_scanner_runs_through_a_symlink(tmp_path):
    """macOS /tmp and linked checkouts reach the script through a symlink; it must still run."""
    link = tmp_path / "scan_ats.mjs"
    link.symlink_to(SCRIPT)
    out = subprocess.run([NODE, str(link)], input='{"mode":"list","companies":[]}', capture_output=True, text=True,
                         timeout=60)
    lines = [json.loads(l) for l in out.stdout.splitlines() if l.startswith("{")]
    assert lines and lines[-1]["type"] == "summary" and lines[-1]["companies"] == 0


# ------------------------------------------------------------------ career-site front ends

def test_site_providers_are_resolved():
    res = run_js(f"""
      import {{ loadProviders, resolveProvider, ctxOverrides }} from '{SCRIPT}';
      const mods = await loadProviders();
      const ids = (e) => {{ const r = resolveProvider(e, mods); return r.error ? 'ERR' : r.id; }};
      console.log(JSON.stringify({{
        eightfold: ids({{ name: 'N', careers_url: 'https://nvidia.eightfold.ai/careers?domain=nvidia.com' }}),
        apple: ids({{ name: 'A', careers_url: 'https://jobs.apple.com/en-us/search' }}),
        amazon: ids({{ name: 'Z', careers_url: 'https://www.amazon.jobs/en/search' }}),
        google: ids({{ name: 'G', careers_url: 'https://www.google.com/about/careers/applications/jobs/results/', google: {{}} }}),
        oracle: ids({{ name: 'O', careers_url: 'https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/jobs' }}),
        phenomNoProvider: ids({{ name: 'P', careers_url: 'https://careers.adobe.com' }}),
        phenom: ids({{ name: 'P', provider: 'phenom', careers_url: 'https://careers.adobe.com' }}),
        greenhouse: ids({{ name: 'S', careers_url: 'https://job-boards.greenhouse.io/stripe' }}),
        amazonCtx: ctxOverrides('amazon', {{ max_pages: 2 }}), otherCtx: ctxOverrides('google', {{ max_pages: 2 }}),
      }}));
    """)
    assert res == {"eightfold": "eightfold", "apple": "apple", "amazon": "amazon", "google": "google",
                   "oracle": "oraclecloud", "phenomNoProvider": "ERR", "phenom": "phenom",
                   "greenhouse": "greenhouse", "amazonCtx": {"maxPages": 2}, "otherCtx": {}}


def test_site_provider_sort_options():
    res = run_js(f"""
      import ef, {{ resolveTenant, buildApiUrl, buildPcsxUrl }} from '{VENDOR / "eightfold.mjs"}';
      import apple from '{VENDOR / "apple.mjs"}';
      import ibm from '{VENDOR / "ibm.mjs"}';
      import {{ precisionOf }} from '{SCRIPT}';
      const t = resolveTenant({{ careers_url: 'https://nvidia.eightfold.ai/careers?domain=nvidia.com', eightfold: {{ sort_by: 'timestamp' }} }});
      const plain = resolveTenant({{ careers_url: 'https://nvidia.eightfold.ai/careers' }});
      const urls = [];
      await apple.fetch({{ name: 'Apple', careers_url: 'https://jobs.apple.com/en-us/search', apple: {{ queries: ['swe'], sort: 'newest' }}, max_pages: 1 }},
        {{ fetchText: async (u) => {{ urls.push(u); return '<html></html>'; }}, sleep: async () => {{}} }}).catch(() => null);
      const bodies = [];
      await ibm.fetch({{ name: 'IBM', ibm: {{ country: 'United States', sort: 'newest' }}, max_pages: 1 }},
        {{ fetchJson: async (u, o) => {{ bodies.push(JSON.parse(o.body)); return {{ hits: {{ hits: [] }} }}; }}, sleep: async () => {{}} }}).catch(() => null);
      const efJobs = (await import('{VENDOR / "eightfold.mjs"}')).parseEightfoldResponse(
        {{ positions: [{{ id: 1, name: 'SWE', t_create: 1795000000 }}, {{ id: 2, name: 'SRE', t_create: Date.UTC(2026, 10, 18) / 1000 }}] }},
        plain, 'NVIDIA');
      console.log(JSON.stringify({{
        v2: buildApiUrl(t, 0, 10), pcsx: buildPcsxUrl(t, 0), v2plain: buildApiUrl(plain, 0, 10),
        apple: urls[0] || null, ibmSort: bodies[0]?.sort ?? null,
        efPrecision: efJobs.map((j) => precisionOf('eightfold', j)),
        amazonPrecision: precisionOf('amazon', {{ postedAt: Date.parse('November 18, 2026') }}),
      }}));
    """)
    assert res["v2"] == "https://nvidia.eightfold.ai/api/apply/v2/jobs?domain=nvidia.com&start=0&num=10&sort_by=timestamp"
    assert res["pcsx"].endswith("&sort_by=timestamp")
    assert "sort_by" not in res["v2plain"]
    assert res["apple"] and "sort=newest" in res["apple"]
    assert res["ibmSort"] == [{"dcdate": "desc"}]
    assert res["efPrecision"] == ["exact", "day"] and res["amazonPrecision"] == "day"
