"""run_linkedin end to end with a fake bot subprocess (no Chrome, no LinkedIn, no claude)."""

import json
import os
import tempfile
import textwrap
import time
from pathlib import Path

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))

import pytest
import yaml

import autopilot.config as ap_config
import autopilot.notify
from autopilot import db, llm
from autopilot.linkedin import run as run_mod

ROOT = Path(__file__).resolve().parents[1]

FAKE_BOT = textwrap.dedent('''
    import json, os, sys, time
    cfg = json.load(open(os.environ["AP_LINKEDIN_CONFIG"]))
    st = cfg["settings"]
    out = open(st["results_file"], "a")
    def emit(e):
        out.write(json.dumps(e) + "\\n"); out.flush()
    json.dump({"cfg": os.environ["AP_LINKEDIN_CONFIG"], "cwd": os.getcwd(), "argv": sys.argv,
               "data": os.environ.get("AP_DATA")}, open(os.path.join(os.getcwd(), "fake_bot_env.json"), "w"))
    scenario = os.environ.get("FAKE_BOT_SCENARIO", "normal")
    if scenario == "not_signed_in":
        emit({"type": "run", "event": "not_signed_in"}); sys.exit(3)
    emit({"type": "run", "event": "signed_in"})
    dry = st["stop_before_submit"]
    job = lambda i, **k: {"job_id": str(i), "url": "https://www.linkedin.com/jobs/view/%d" % i,
                          "title": "Backend Engineer", "company": "Co%d" % i, "location": "Remote", **k}
    emit({"type": "job", "event": "start", **job(1, description="Go and Kafka")})
    emit({"type": "answer", "job_id": "1", "question": "Years of Kafka?", "answer": "3", "source": "ai"})
    if not dry:
        emit({"type": "job", "event": "submit_clicked", "job_id": "1"})
    emit({"type": "result", **job(1), "result": "dry_run" if dry else "applied", "confirmation": None if dry else "sent"})
    emit({"type": "job", "event": "start", **job(2)})
    emit({"type": "result", **job(2), "result": "needs_user", "kind": "never_answer",
          "question": "Have you ever been convicted?", "topic": "criminal record or convictions"})
    emit({"type": "skip", **job(3), "reason": "Required experience is high"})
    if scenario == "daily_limit":
        emit({"type": "run", "event": "daily_limit", "detail": "limit"})
    if scenario == "usage_limited":
        emit({"type": "run", "event": "ai_usage_limited", "detail": "usage limit reached"})
    if scenario == "crash":
        emit({"type": "job", "event": "start", **job(4)})
        emit({"type": "job", "event": "submit_clicked", "job_id": "4"})
        sys.exit(1)
    emit({"type": "run", "event": "done", "counts": {"attempted": 2}, "stop_reason": "limit"})
''')


class FakeSettings:
    def __init__(self, data):
        self.search, self.profile, self.resume, self.answers = data

    def section(self, name):
        return self.search.get(name, {}) or {}


@pytest.fixture
def env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr(ap_config, "DATA_DIR", data)
    load = lambda n: yaml.safe_load((ROOT / "config" / f"{n}.example.yaml").read_text())
    search, profile, resume, answers = load("search"), load("profile"), load("resume"), load("answers")
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    profile.setdefault("documents", {})["resume_pdf"] = str(pdf)
    search["linkedin"] = {"min_interval_minutes": 30, "job_gap_seconds": [0, 0]}
    s = FakeSettings((search, profile, resume, answers))
    monkeypatch.setattr(run_mod, "settings", lambda: s)
    monkeypatch.setattr(llm, "auth_ok", lambda: True)
    monkeypatch.setattr(run_mod, "resolve_resume", lambda s: (pdf, "profile documents.resume_pdf"))
    sent = []
    monkeypatch.setattr(autopilot.notify, "notify", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(run_mod, "keep_awake", lambda pid: None)          # no caffeinate in tests
    bot = tmp_path / "fake_bot.py"
    bot.write_text(FAKE_BOT)
    monkeypatch.setattr(run_mod, "BOT_SCRIPT", bot)
    (data / "browser" / "linkedin").mkdir(parents=True)
    (data / "browser" / "linkedin" / "Local State").write_text("{}")      # profile was signed in once
    conn = db.connect()
    yield type("Env", (), {"conn": conn, "data": data, "settings": s, "sent": sent, "pdf": pdf})
    conn.close()


def status(conn, jid):
    return conn.execute("SELECT status FROM jobs WHERE url_key=?", (f"linkedin.com/jobs/view/{jid}",)).fetchone()[0]


def test_dry_run_end_to_end(env):
    out = run_mod.run_linkedin(env.conn, dry_run=True, limit=3, force=True)
    assert out["mode"] == "dry_run" and out["exit_code"] == 0
    assert (out["attempted"], out["dry_run"], out["needs_user"], out["skipped"]) == (2, 1, 1, 1)
    assert out["answers_logged"] == 1 and out["stop_reason"] == "limit"
    assert status(env.conn, 1) == "dry_run" and status(env.conn, 2) == "needs_user" and status(env.conn, 3) == "filtered_out"
    assert [n["kind"] for n in db.open_needs_user(env.conn)] == ["never_answer"]
    # The generated config the bot ran with.
    info = json.loads((env.data / "linkedin" / "fake_bot_env.json").read_text())
    cfg = json.loads(Path(info["cfg"]).read_text())
    assert Path(info["cfg"]) == env.data / "linkedin" / "config" / "bot_config.json"
    assert info["data"] == str(env.data)
    assert cfg["settings"]["stop_before_submit"] is True
    assert cfg["settings"]["max_attempts"] == 3 and cfg["settings"]["max_submissions"] == 0
    assert cfg["settings"]["chrome_user_data_dir"] == str(env.data / "browser" / "linkedin")
    assert cfg["settings"]["db_path"] == str(env.data / "autopilot.db")
    assert cfg["questions"]["default_resume_path"] == str(env.pdf)
    assert Path(out["log"]).exists()


def test_live_run_counts_toward_cap(env):
    out = run_mod.run_linkedin(env.conn, dry_run=False, limit=3, force=True)
    assert out["applied"] == 1 and status(env.conn, 1) == "applied"
    assert db.applied_today(env.conn, "linkedin") == 1
    cfg = json.loads((env.data / "linkedin" / "config" / "bot_config.json").read_text())
    assert cfg["settings"]["stop_before_submit"] is False and cfg["settings"]["max_submissions"] == 3
    assert any(a[0] == "applied" for a in env.sent)


def test_min_interval_and_cap_gating(env, monkeypatch):
    run_mod.run_linkedin(env.conn, dry_run=True, limit=1, force=True)
    out = run_mod.run_linkedin(env.conn, dry_run=True, limit=1, force=False)
    assert "min interval" in out["skipped"]
    env.settings.search["apply"]["daily_cap"]["linkedin"] = 0
    out = run_mod.run_linkedin(env.conn, dry_run=False, limit=3, force=True)
    assert "daily cap reached" in out["skipped"]


def test_daily_limit_sets_backoff(env, monkeypatch):
    monkeypatch.setenv("FAKE_BOT_SCENARIO", "daily_limit")
    run_mod.run_linkedin(env.conn, dry_run=False, limit=3, force=True)
    until = float(db.kv_get(env.conn, "linkedin_backoff_until"))
    assert until - time.time() > 11 * 3600
    out = run_mod.run_linkedin(env.conn, dry_run=False, limit=3, force=True)
    assert "daily limit backoff" in out["skipped"]


def test_not_signed_in(env, monkeypatch):
    monkeypatch.setenv("FAKE_BOT_SCENARIO", "not_signed_in")
    out = run_mod.run_linkedin(env.conn, dry_run=True, limit=3, force=True)
    assert out["exit_code"] == 3 and out["stop_reason"] == "not_signed_in"
    items = db.open_needs_user(env.conn)
    assert [n["kind"] for n in items] == ["linkedin_signin"] and "open_linkedin_login" in items[0]["message"]
    # Unattended runs wait; a terminal run (force) tries again.
    monkeypatch.setattr(run_mod, "_interactive", lambda: False)
    db.kv_set(env.conn, "linkedin_last_run", "0")
    assert "sign in" in run_mod.run_linkedin(env.conn, dry_run=True, limit=3)["skipped"]


def test_profile_never_signed_in_does_not_start_chrome(env):
    (env.data / "browser" / "linkedin" / "Local State").unlink()
    out = run_mod.run_linkedin(env.conn, dry_run=True, limit=3, force=True)
    assert "not signed in" in out["skipped"]
    assert not (env.data / "linkedin" / "fake_bot_env.json").exists()
    assert [n["kind"] for n in db.open_needs_user(env.conn)] == ["linkedin_signin"]


def test_missing_resume_and_claude_login(env, monkeypatch):
    monkeypatch.setattr(run_mod, "resolve_resume", lambda s: (None, "render_base_resume unavailable"))
    out = run_mod.run_linkedin(env.conn, dry_run=True, limit=3, force=True)
    assert "no resume PDF" in out["skipped"]
    assert [n["kind"] for n in db.open_needs_user(env.conn)] == ["linkedin_resume"]
    monkeypatch.setattr(llm, "auth_ok", lambda: False)
    out = run_mod.run_linkedin(env.conn, dry_run=True, limit=3, force=True)
    assert "Claude Code CLI not signed in" in out["skipped"]


def test_usage_limit_raises_after_ingesting(env, monkeypatch):
    monkeypatch.setenv("FAKE_BOT_SCENARIO", "usage_limited")
    with pytest.raises(llm.UsageLimited):
        run_mod.run_linkedin(env.conn, dry_run=True, limit=3, force=True)
    assert status(env.conn, 1) == "dry_run"


def test_crash_after_submit_click_is_unconfirmed(env, monkeypatch):
    monkeypatch.setenv("FAKE_BOT_SCENARIO", "crash")
    out = run_mod.run_linkedin(env.conn, dry_run=False, limit=5, force=True)
    assert out["exit_code"] == 1 and out["unconfirmed"] == 1
    assert status(env.conn, 4) == "unconfirmed"
    assert db.applied_today(env.conn, "linkedin") == 2


def test_lock_blocks_a_second_run(env):
    with run_mod.run_lock() as first:
        assert first
        out = run_mod.run_linkedin(env.conn, dry_run=True, limit=1, force=True)
        assert "another LinkedIn run" in out["skipped"]


def test_resolve_resume_fallback(tmp_path, monkeypatch):
    import sys, types
    # Never depend on the developer's real config/resume.yaml: rendering "fails" unless a test says otherwise.
    monkeypatch.setitem(sys.modules, "autopilot.tailor", types.SimpleNamespace(
        render_base_resume=lambda: (_ for _ in ()).throw(RuntimeError("no resume.yaml"))))
    s = FakeSettings(({}, {"documents": {"resume_pdf": str(tmp_path / "cv.pdf")}}, {}, {}))
    path, note = run_mod.resolve_resume(s)
    assert path is None                                     # file does not exist
    (tmp_path / "cv.pdf").write_bytes(b"%PDF")
    path, note = run_mod.resolve_resume(s)
    assert path == tmp_path / "cv.pdf" and note == "profile documents.resume_pdf"
    built = tmp_path / "base.pdf"
    built.write_bytes(b"%PDF")
    monkeypatch.setitem(sys.modules, "autopilot.tailor", types.SimpleNamespace(render_base_resume=lambda: built))
    assert run_mod.resolve_resume(s) == (built, "tailor.render_base_resume")


# ----------------------------------------------------------------------------- the real bot script

def _real_bot(tmp_path, mutate):
    """Run vendor/linkedin-applier/runAiBot.py on a generated config that must stop it before Chrome."""
    import subprocess
    import sys
    from autopilot.linkedin import botconfig

    load = lambda n: yaml.safe_load((ROOT / "config" / f"{n}.example.yaml").read_text())
    s = FakeSettings((load("search"), load("profile"), load("resume"), load("answers")))
    results = tmp_path / "results.jsonl"
    cfg = botconfig.build_bot_config(
        s, dry_run=True, max_attempts=1, max_submissions=0, resume_pdf=tmp_path / "resume.pdf",
        chrome_profile=tmp_path / "chrome", results_file=results, db_file=tmp_path / "db.sqlite",
        work_dir=tmp_path / "work")
    mutate(cfg)
    path = botconfig.write_bot_config(cfg, tmp_path / "cfg")
    proc = subprocess.run([sys.executable, str(ROOT / "vendor" / "linkedin-applier" / "runAiBot.py")],
                          env={**os.environ, "AP_LINKEDIN_CONFIG": str(path)}, cwd=tmp_path,
                          capture_output=True, text=True, timeout=120)
    events = [json.loads(l) for l in results.read_text().splitlines()] if results.exists() else []
    return proc, events


def test_real_bot_stops_before_chrome_without_resume(tmp_path):
    proc, events = _real_bot(tmp_path, lambda cfg: None)          # resume.pdf was never created
    assert proc.returncode == 5, proc.stdout + proc.stderr
    assert [e["event"] for e in events] == ["resume_missing"]
    assert not (tmp_path / "chrome").exists()                     # Chrome never started


def test_real_bot_rejects_an_invalid_config(tmp_path):
    (tmp_path / "resume.pdf").write_bytes(b"%PDF-1.4\n")

    def break_it(cfg):
        cfg["search"]["search_terms"] = []
        cfg["questions"]["pause_before_submit"] = True
    proc, events = _real_bot(tmp_path, break_it)
    assert proc.returncode == 5, proc.stdout + proc.stderr
    assert events[0]["event"] == "config_invalid"
    assert not (tmp_path / "chrome").exists()


def test_bot_engine_refuses_to_answer_sponsorship_when_profile_says_ask(env):
    env.settings.profile.setdefault("work_authorization", {})["requires_sponsorship_future"] = "ask"
    out = run_mod.run_linkedin(env.conn, dry_run=True, limit=3, force=True)
    assert "ask" in out["skipped"]
    item = env.conn.execute("SELECT message FROM needs_user WHERE kind='linkedin_config'").fetchone()
    assert item and "linkedin_engine: agent" in item["message"]
