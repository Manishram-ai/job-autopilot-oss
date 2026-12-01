"""Runner decisions with the agent, browser and send step mocked. No LLM, no browser."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import autopilot.config as config
from autopilot import db
from autopilot.apply import runner
from autopilot.apply.verify import SubmitResult


class FakeSettings:
    def __init__(self, apply_cfg: dict | None = None):
        self._apply = {
            "enabled": True, "dry_run": False, "workers": 1, "model": "sonnet", "timeout_minutes": 5,
            "create_accounts": True,
            "daily_cap": {"total": 10, "per_company": 1, "workday": 5},
            "channels": {"greenhouse": True, "workday": True, "lever": False, "linkedin": True},
        } | (apply_cfg or {})
        self.profile = {"personal": {"first_name": "Jane", "last_name": "Doe", "email": "jane@example.com"},
                        "accounts": {"email": "jane@example.com"}}
        self.answers = {"answers": [{"q": "How did you hear about us?", "a": "Careers page"}], "never_answer": []}
        self.search = {}

    def section(self, name):
        return {"apply": self._apply, "notify": {"events": []}}.get(name, {})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    fake = FakeSettings()
    monkeypatch.setattr(runner, "settings", lambda: fake)
    monkeypatch.setattr("autopilot.notify.settings", lambda: fake)
    monkeypatch.setattr(runner.browser, "ensure_chrome", lambda w, url="about:blank", headless=None: "http://127.0.0.1:1")
    monkeypatch.setattr(runner.browser, "reset_tabs", lambda w: None)
    # Never touch the real autopilot Chrome: while it shows a visible window run_apply defers every job, and the
    # end-of-cycle close would kill the live browser (port 9310) in the middle of a real application.
    monkeypatch.setattr(runner.browser, "is_headless", lambda w: None)
    monkeypatch.setattr(runner.browser, "close_chrome", lambda w, wait_s=20.0: True)
    monkeypatch.setattr(runner.browser, "landing_url", lambda w, url, wait_s=15.0: url)
    monkeypatch.setattr(runner, "screenshot", lambda *a, **k: "")
    monkeypatch.setattr(runner, "site_password", lambda host, create=True: ("pw-123", create))
    calls = {"agent": [], "submit": []}
    conn = db.connect()
    return conn, fake, calls, tmp_path


def _job(conn, tmp_path, url="https://boards.greenhouse.io/acme/jobs/1", company="Acme", title="Backend Engineer",
         ats="greenhouse") -> int:
    jid, _ = db.upsert_job(conn, url, {"url": url, "source": "test", "ats": ats, "company": company, "title": title})
    out = tmp_path / "out" / str(jid)
    out.mkdir(parents=True)
    (out / "resume.pdf").write_bytes(b"%PDF-1.4 resume")
    (out / "cover_letter.pdf").write_bytes(b"%PDF-1.4 cover")
    (out / "meta.json").write_text(json.dumps({
        "job_id": jid, "resume_pdf": str(out / "resume.pdf"), "cover_letter_pdf": str(out / "cover_letter.pdf"),
        "cover_letter_text": "Dear team...", "resume_text": "Jane Doe\nBackend", "why_company": "Payments.",
        "pitch": "Backend engineer.", "highlights": ["Go"], "keywords": [], "claims_used": [], "generated_at": "now"}))
    db.set_status(conn, jid, "tailored", tailored_dir=str(out), score=90)
    return jid


def _ready(**over):
    return {"status": "ready", "blocked_by": "none", "submit_selector": "#submit_app", "submit_text": "Submit application",
            "page_url": "https://boards.greenhouse.io/acme/jobs/1", "summary": "filled", "account_created": False,
            "questions": [{"question": "How did you hear about us?", "answer": "Careers page", "source": "answers"}],
            "external_url": ""} | over


def _mock_agent(monkeypatch, calls, results):
    seq = list(results)

    def fake(prompt, mcp, work, model, timeout, log_name, resume=None):
        calls["agent"].append({"prompt": prompt, "mcp": mcp, "work": work, "resume": resume})
        return seq.pop(0), "session-1"
    monkeypatch.setattr(runner, "_agent", fake)


def _mock_submit(monkeypatch, calls, outcomes):
    seq = list(outcomes)

    def fake(endpoint, page_url, selector, label, guidance, shot, wait_s=40):
        calls["submit"].append(selector)
        return seq.pop(0)
    monkeypatch.setattr(runner, "submit_and_verify", fake)


def test_ready_then_submitted(env, monkeypatch):
    conn, fake, calls, tmp = env
    jid = _job(conn, tmp)
    _mock_agent(monkeypatch, calls, [_ready()])
    _mock_submit(monkeypatch, calls, [SubmitResult("submitted", "page says thank you", "u/confirmation")])
    out = runner.run_apply(conn, dry_run=False, workers=1, limit=5)
    assert out["summary"] == {"applied": 1}
    assert db.get_job(conn, jid)["status"] == "applied"
    app = conn.execute("SELECT * FROM applications WHERE job_id=?", (jid,)).fetchone()
    assert app["result"] == "applied"
    assert conn.execute("SELECT COUNT(*) FROM answer_log WHERE job_id=?", (jid,)).fetchone()[0] == 1
    # The browser config: blocked OAuth origins, secrets file outside the upload dir, exactly two MCP servers.
    mcp = calls["agent"][0]["mcp"]["mcpServers"]
    assert set(mcp) == {"playwright", "autopilot"}
    args = mcp["playwright"]["args"]
    assert "https://accounts.google.com" in args[args.index("--blocked-origins") + 1]
    secrets = Path(args[args.index("--secrets") + 1])
    assert calls["agent"][0]["work"] not in secrets.parents
    assert not secrets.exists(), "secrets file must be deleted after the run"
    assert "Jane-Doe-Resume.pdf" in calls["agent"][0]["prompt"]


def test_dry_run_never_clicks(env, monkeypatch):
    conn, fake, calls, tmp = env
    jid = _job(conn, tmp)
    _mock_agent(monkeypatch, calls, [_ready()])
    _mock_submit(monkeypatch, calls, [])
    runner.run_apply(conn, dry_run=True, workers=1, limit=5)
    assert calls["submit"] == []
    assert db.get_job(conn, jid)["status"] == "dry_run"


def test_needs_user(env, monkeypatch):
    conn, fake, calls, tmp = env
    jid = _job(conn, tmp)
    _mock_agent(monkeypatch, calls, [_ready(status="needs_user", blocked_by="captcha", summary="hCaptcha puzzle")])
    runner.run_apply(conn, dry_run=False, workers=1, limit=5)
    assert db.get_job(conn, jid)["status"] == "needs_user"
    assert db.open_needs_user(conn)[0]["kind"] == "captcha"


def test_rejected_then_fixed(env, monkeypatch):
    conn, fake, calls, tmp = env
    jid = _job(conn, tmp)
    _mock_agent(monkeypatch, calls, [_ready(), _ready()])
    _mock_submit(monkeypatch, calls, [SubmitResult("rejected", "phone required", invalid=["Phone: required"]),
                                      SubmitResult("submitted", "thanks")])
    runner.run_apply(conn, dry_run=False, workers=1, limit=5)
    assert calls["agent"][1]["resume"] == "session-1"
    assert "Phone: required" in calls["agent"][1]["prompt"]
    assert db.get_job(conn, jid)["status"] == "applied"


def test_unconfirmed_is_never_retried(env, monkeypatch):
    conn, fake, calls, tmp = env
    jid = _job(conn, tmp)
    _mock_agent(monkeypatch, calls, [_ready()])
    _mock_submit(monkeypatch, calls, [SubmitResult("unconfirmed", "no confirmation")])
    runner.run_apply(conn, dry_run=False, workers=1, limit=5)
    assert db.get_job(conn, jid)["status"] == "unconfirmed"
    assert db.claim_next_for_apply(conn, "w", ["greenhouse"]) is None


def test_per_company_cap_and_disabled_channel(env, monkeypatch):
    conn, fake, calls, tmp = env
    a = _job(conn, tmp, url="https://boards.greenhouse.io/acme/jobs/1", title="Backend Engineer")
    b = _job(conn, tmp, url="https://boards.greenhouse.io/acme/jobs/2", title="Platform Engineer")
    c = _job(conn, tmp, url="https://jobs.lever.co/acme/3", title="SRE", ats="lever")
    _mock_agent(monkeypatch, calls, [_ready()])
    _mock_submit(monkeypatch, calls, [SubmitResult("submitted", "thanks")])
    runner.run_apply(conn, dry_run=False, workers=1, limit=5)
    statuses = {j: db.get_job(conn, j)["status"] for j in (a, b, c)}
    assert sorted(statuses.values()) == ["applied", "tailored", "tailored"]  # cap 1/company; lever disabled
    blocked = [j for j in (a, b) if statuses[j] == "tailored"][0]
    assert "cap" in (db.get_job(conn, blocked)["status_reason"] or "")
    assert len(calls["agent"]) == 1


def test_duplicate_of_applied_job_elsewhere(env, monkeypatch):
    conn, fake, calls, tmp = env
    first = _job(conn, tmp, url="https://boards.greenhouse.io/acme/jobs/1")
    _mock_agent(monkeypatch, calls, [_ready()])
    _mock_submit(monkeypatch, calls, [SubmitResult("submitted", "thanks")])
    runner.run_apply(conn, dry_run=False, workers=1, limit=1)
    dup = _job(conn, tmp, url="https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Backend-Engineer_R1", ats="workday")
    runner.run_apply(conn, dry_run=False, workers=1, limit=5)
    assert db.get_job(conn, first)["status"] == "applied"
    assert db.get_job(conn, dup)["status"] == "duplicate"


def test_workday_prepares_password_and_account_tools(env, monkeypatch):
    conn, fake, calls, tmp = env
    jid = _job(conn, tmp, url="https://acme.wd5.myworkdayjobs.com/en-US/careers/job/X_R2", ats="workday", company="Other Co")
    seen = {}

    def fake_pw(host, create=True):
        seen["host"], seen["create"] = host, create
        return "pw-xyz", True
    monkeypatch.setattr(runner, "site_password", fake_pw)

    def capture(prompt, mcp, work, model, timeout, log_name, resume=None):
        secrets = mcp["mcpServers"]["playwright"]["args"]
        path = Path(secrets[secrets.index("--secrets") + 1])
        seen["secrets"] = path.read_text()
        seen["env"] = mcp["mcpServers"]["autopilot"]["env"]
        return _ready(status="needs_user", blocked_by="email_verification", summary="no code"), "s"
    monkeypatch.setattr(runner, "_agent", capture)
    runner.run_apply(conn, dry_run=False, workers=1, limit=1)
    assert seen["host"] == "acme.wd5.myworkdayjobs.com" and seen["create"] is True
    assert seen["secrets"] == "SITE_PASSWORD='pw-xyz'\n"
    assert seen["env"]["AP_TARGET_HOST"] == "acme.wd5.myworkdayjobs.com"
    assert db.get_job(conn, jid)["status"] == "needs_user"


def test_tracking_link_lands_on_workday(env, monkeypatch):
    """An 'other' job (e.g. an Appcast click link) is opened first; landing on Workday switches the guide and host."""
    conn, fake, calls, tmp = env
    fake._apply["channels"]["other"] = True
    jid = _job(conn, tmp, url="https://click.appcast.io/t/abc", ats="other", company="Acme Retail")
    landed = "https://acme.wd5.myworkdayjobs.com/en-US/AcmeExternal/job/Software-Engineer-III_R-123"
    monkeypatch.setattr(runner.browser, "landing_url", lambda w, url, wait_s=15.0: landed)
    seen = {}

    def fake_pw(host, create=True):
        seen["host"] = host
        return "pw", True
    monkeypatch.setattr(runner, "site_password", fake_pw)
    _mock_agent(monkeypatch, calls, [_ready(status="needs_user", blocked_by="email_verification", summary="x")])
    runner.run_apply(conn, dry_run=True, workers=1, limit=1)
    job = db.get_job(conn, jid)
    assert job["ats"] == "workday" and job["apply_url"] == landed
    assert seen["host"] == "acme.wd5.myworkdayjobs.com"
    assert "Guide for this site (workday)" in calls["agent"][0]["prompt"]


def test_landing_on_disabled_channel_is_skipped(env, monkeypatch):
    conn, fake, calls, tmp = env
    fake._apply["channels"]["other"] = True
    jid = _job(conn, tmp, url="https://click.appcast.io/t/xyz", ats="other", company="Initech")
    monkeypatch.setattr(runner.browser, "landing_url", lambda w, url, wait_s=15.0: "https://jobs.lever.co/initech/1")
    _mock_agent(monkeypatch, calls, [])
    runner.run_apply(conn, dry_run=True, workers=1, limit=1)
    assert db.get_job(conn, jid)["ats"] == "lever"  # lever is disabled in FakeSettings
    assert calls["agent"] == []


def test_blocked_origins_per_channel():
    assert "linkedin.com" not in runner.blocked_origins("linkedin")
    assert "accounts.google.com" in runner.blocked_origins("linkedin")
    assert "https://www.linkedin.com" in runner.blocked_origins("greenhouse")


def test_linkedin_job_uses_signed_in_profile_and_redirect_requeues(env, monkeypatch):
    """A LinkedIn job runs in the LinkedIn browser; 'Apply on company website' re-queues it for that site."""
    conn, fake, calls, tmp = env
    fake._apply["channels"]["linkedin"] = True
    jid = _job(conn, tmp, url="https://www.linkedin.com/jobs/view/4490811666", ats="linkedin", company="BeaconFire")
    used = []
    monkeypatch.setattr(runner.browser, "ensure_chrome", lambda w, url="about:blank", headless=None: used.append(w) or "http://x")
    ext = "https://job-boards.greenhouse.io/beaconfire/jobs/123"
    _mock_agent(monkeypatch, calls, [_ready(status="redirected", external_url=ext, summary="company site")])
    out = runner.run_apply(conn, dry_run=True, workers=1, limit=1)
    assert used == [runner.browser.LINKEDIN_WORKER]
    args = calls["agent"][0]["mcp"]["mcpServers"]["playwright"]["args"]
    assert "linkedin.com" not in args[args.index("--blocked-origins") + 1]
    job = db.get_job(conn, jid)
    assert out["summary"] == {"redirected": 1}
    assert (job["status"], job["ats"], job["apply_url"]) == ("tailored", "greenhouse", ext)


def test_linkedin_engine_bot_keeps_channel_out_of_agent(env, monkeypatch):
    conn, fake, calls, tmp = env
    fake._apply["channels"]["linkedin"] = True
    fake._apply["linkedin_engine"] = "bot"
    assert "linkedin" not in runner._enabled_channels()
    fake._apply["linkedin_engine"] = "agent"
    assert "linkedin" in runner._enabled_channels()


def test_job_over_company_cap_does_not_block_the_queue(env, monkeypatch):
    """The best-scored job is over its per-company cap: the cycle must move on to the next job, not re-pick it."""
    conn, _, _, tmp_path = env
    capped = _job(conn, tmp_path, url="https://boards.greenhouse.io/acme/jobs/1", company="Acme")
    other = _job(conn, tmp_path, url="https://boards.greenhouse.io/beta/jobs/2", company="Beta", title="SWE")
    db.set_status(conn, capped, "tailored", score=99)
    db.set_status(conn, other, "tailored", score=50)
    monkeypatch.setattr(runner, "_caps_block",
                        lambda c, job: "daily cap for Acme reached" if job["id"] == capped else None)
    sent = []
    monkeypatch.setattr(runner, "apply_one", lambda jid, w, dry: sent.append(jid) or {"job": jid, "result": "applied"})
    runner.run_apply(conn, dry_run=False, workers=1, limit=3)
    assert sent == [other]
    assert db.get_job(conn, capped)["status"] == "tailored"
    assert db.get_job(conn, capped)["attempts"] == 0  # a cap skip is not an attempt


def test_company_override_lifts_the_per_company_cap(env, monkeypatch):
    conn, fake, calls, tmp_path = env
    jid = _job(conn, tmp_path, company="Acme Data Labs")
    job = db.get_job(conn, jid)
    monkeypatch.setattr(db, "applied_today", lambda c, channel=None, company_norm=None: 1 if company_norm else 0)
    assert "Acme Data Labs" in (runner._caps_block(conn, job) or "")  # per_company 1 in FakeSettings
    fake._apply["daily_cap"] = fake._apply["daily_cap"] | {"company_overrides": {"Acme Data Labs": 10}}
    assert runner._caps_block(conn, job) is None


def test_browser_drop_requeues_without_using_an_attempt(env, monkeypatch):
    conn, fake, calls, tmp = env
    jid = _job(conn, tmp)
    conn.execute("UPDATE jobs SET attempts=5 WHERE id=?", (jid,))  # past MAX_ATTEMPTS already
    drop = _ready(status="failed", blocked_by="broken_page",
                  summary="The browser connection dropped (ECONNREFUSED 127.0.0.1:9310) partway through.")
    _mock_agent(monkeypatch, calls, [drop])
    runner.run_apply(conn, dry_run=False, workers=1, limit=1)
    job = db.get_job(conn, jid)
    assert job["status"] == "tailored" and job["attempts"] == 5


def test_real_failure_past_max_attempts_is_given_up(env, monkeypatch):
    conn, fake, calls, tmp = env
    jid = _job(conn, tmp)
    conn.execute("UPDATE jobs SET attempts=5 WHERE id=?", (jid,))
    _mock_agent(monkeypatch, calls, [_ready(status="failed", blocked_by="broken_page", summary="The form 500s.")])
    runner.run_apply(conn, dry_run=False, workers=1, limit=1)
    assert db.get_job(conn, jid)["status"] == "failed"


def test_retry_after_captcha_leaves_time_for_the_person(env, monkeypatch):
    """A retry in a visible window asked for two puzzles and the run hit its time limit mid-puzzle. Such a
    run gets 30 more minutes, and the send step waits for a puzzle that opens after Submit."""
    conn, fake, calls, tmp = env
    jid = _job(conn, tmp)
    item = db.add_needs_user(conn, jid, "captcha", "puzzle")
    db.resolve_needs_user(conn, item, "retry")
    seen = {}

    def agent(prompt, mcp, work, model, timeout, log_name, resume=None):
        seen["timeout"] = timeout
        return _ready(), "session-1"

    def submit(endpoint, page_url, selector, label, guidance, shot, wait_s=40, human_wait_s=0, on_challenge=None):
        seen["human_wait_s"] = human_wait_s
        return SubmitResult("submitted", "page says thank you", "u/confirmation")

    monkeypatch.setattr(runner, "_agent", agent)
    monkeypatch.setattr(runner, "submit_and_verify", submit)
    base = int(fake.section("apply").get("timeout_minutes", 25)) * 60
    assert runner.run_apply(conn, dry_run=False, workers=1, limit=1)["summary"] == {"applied": 1}
    assert seen == {"timeout": base + 30 * 60, "human_wait_s": 300}
