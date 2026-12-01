"""Bot results (JSONL) -> SQLite ledger, the skip gate, and the daily caps. Temp DB, offline."""

import json
import os
import tempfile
import time

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))

import pytest

from autopilot import ats, db
from autopilot.linkedin import gate
from autopilot.linkedin.ingest import Ingestor, JsonlTail, ingest_file
from autopilot.linkedin.run import backoff_reason, daily_remaining, plan_run


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "ledger.db")
    yield c
    c.close()


def job(jid, **kw):
    base = {"job_id": str(jid), "url": f"https://www.linkedin.com/jobs/view/{jid}", "title": "Backend Engineer",
            "company": "Initech", "location": "New York, United States", "work_style": "Hybrid"}
    base.update(kw)
    return base


def run_events(conn, events, dry_run=False, exit_code=0):
    sent = []
    ing = Ingestor(conn, dry_run=dry_run, notifier=lambda *a: sent.append(a))
    for ev in events:
        ing.feed(ev)
    ing.finalize(exit_code)
    ing.sent = sent
    return ing


def row(conn, jid):
    return conn.execute("SELECT * FROM jobs WHERE url_key=?", (f"linkedin.com/jobs/view/{jid}",)).fetchone()


def apps(conn, jid):
    return conn.execute("SELECT a.* FROM applications a JOIN jobs j ON j.id=a.job_id WHERE j.url_key=? ORDER BY a.id",
                        (f"linkedin.com/jobs/view/{jid}",)).fetchall()


# ----------------------------------------------------------------------------- ingestion

def test_applied_job_lands_in_the_ledger(conn):
    ing = run_events(conn, [
        {"type": "run", "event": "signed_in"},
        {"type": "job", "event": "start", **job(1001, description="We build ledgers in Go.",
                                                date_listed="2026-11-18 09:30:00")},
        {"type": "answer", "job_id": "1001", "question": "Years of Go?", "answer": "4", "source": "ai"},
        {"type": "answer", "job_id": "1001", "question": "Gender", "answer": "Decline to self-identify", "source": "eeo"},
        {"type": "job", "event": "submit_clicked", "job_id": "1001"},
        {"type": "result", **job(1001), "result": "applied", "confirmation": "Your application was sent to Initech",
         "questions": ["('years of go?', '4', 'text', '')"]},
        {"type": "run", "event": "done", "counts": {"attempted": 1, "applied": 1}, "stop_reason": "limit"},
    ])
    r = row(conn, 1001)
    assert r["url_key"] == ats.url_key("https://www.linkedin.com/jobs/view/1001/") == "linkedin.com/jobs/view/1001"
    assert (r["source"], r["ats"], r["status"]) == ("linkedin", "linkedin", "applied")
    assert (r["company"], r["title"], r["location"]) == ("Initech", "Backend Engineer", "New York, United States")
    assert r["description"] == "We build ledgers in Go." and r["easy_apply"] == 1 and r["remote"] == 0
    assert r["posted_at"] and r["posted_precision"] == "approx" and r["attempts"] == 1 and r["locked_by"] is None
    (a,) = apps(conn, 1001)
    assert (a["channel"], a["result"], a["confirmation"]) == ("linkedin", "applied", "Your application was sent to Initech")
    assert json.loads(a["details_json"])["questions"]
    answers = conn.execute("SELECT question, answer, source, job_id FROM answer_log ORDER BY id").fetchall()
    assert [(x["question"], x["answer"], x["source"]) for x in answers] == [
        ("Years of Go?", "4", "ai"), ("Gender", "Decline to self-identify", "eeo")]
    assert all(x["job_id"] == r["id"] for x in answers)
    assert db.applied_today(conn, "linkedin") == 1
    assert ing.stats["applied"] == 1 and ing.stop_reason == "limit"
    assert ing.sent and ing.sent[0][0] == "applied"


def test_dry_run_needs_user_skip_and_failure(conn):
    ing = run_events(conn, [
        {"type": "job", "event": "start", **job(2001)},
        {"type": "result", **job(2001), "result": "dry_run"},
        {"type": "job", "event": "start", **job(2002, company="Globex")},
        {"type": "result", **job(2002, company="Globex"), "result": "needs_user", "kind": "never_answer",
         "question": "Have you ever been convicted?", "topic": "criminal record or convictions"},
        {"type": "job", "event": "start", **job(2003, company="Umbrella")},
        {"type": "result", **job(2003, company="Umbrella"), "result": "needs_user", "kind": "unanswered_questions",
         "unanswered": ["Do you have a CPA license?"], "error": "No truthful answer"},
        {"type": "job", "event": "start", **job(2004, company="Hooli")},
        {"type": "result", **job(2004, company="Hooli"), "result": "failed", "error": "TimeoutException: modal"},
        {"type": "skip", **job(2005, company="Stark"), "reason": "Required experience is high"},
    ], dry_run=True)
    assert row(conn, 2001)["status"] == "dry_run" and apps(conn, 2001)[0]["result"] == "dry_run"
    assert row(conn, 2002)["status"] == "needs_user" and row(conn, 2003)["status"] == "needs_user"
    assert row(conn, 2004)["status"] == "failed" and apps(conn, 2004)[0]["error"].startswith("TimeoutException")
    assert row(conn, 2005)["status"] == "filtered_out" and apps(conn, 2005) == []
    items = {n["kind"]: n for n in db.open_needs_user(conn)}
    assert set(items) == {"never_answer", "unanswered"}
    assert "Have you ever been convicted?" in items["never_answer"]["message"]
    assert "linkedin.com/jobs/view/2002" in items["never_answer"]["message"]
    assert "CPA license" in items["unanswered"]["message"]
    assert db.applied_today(conn, "linkedin") == 0          # dry runs never count toward caps
    assert (ing.stats["dry_run"], ing.stats["needs_user"], ing.stats["failed"], ing.stats["skipped"]) == (1, 2, 1, 1)


def test_crash_after_submit_is_unconfirmed_and_interruptions_restore_status(conn):
    db.upsert_job(conn, "linkedin.com/jobs/view/3002", {"url": "https://www.linkedin.com/jobs/view/3002",
                                                         "source": "jobspy", "ats": "linkedin"})
    db.set_status(conn, row(conn, 3002)["id"], "matched")
    run_events(conn, [
        {"type": "job", "event": "start", **job(3001)},
        {"type": "job", "event": "submit_clicked", "job_id": "3001"},
        {"type": "job", "event": "start", **job(3002)},
    ], exit_code=-9)
    assert row(conn, 3001)["status"] == "unconfirmed" and apps(conn, 3001)[0]["result"] == "unconfirmed"
    assert row(conn, 3002)["status"] == "matched"            # put back, retried later
    assert apps(conn, 3002)[0]["error"].startswith("interrupted:")
    assert db.applied_today(conn, "linkedin") == 1           # unconfirmed counts toward the cap


def test_run_events_signin_daily_limit_and_usage(conn):
    run_events(conn, [{"type": "run", "event": "not_signed_in"}])
    run_events(conn, [{"type": "run", "event": "not_signed_in"}])
    items = [n for n in db.open_needs_user(conn) if n["kind"] == "linkedin_signin"]
    assert len(items) == 1 and "open_linkedin_login" in items[0]["message"]
    assert float(db.kv_get(conn, "linkedin_signin_backoff_until")) > time.time()
    run_events(conn, [{"type": "run", "event": "signed_in"}])
    assert [n for n in db.open_needs_user(conn) if n["kind"] == "linkedin_signin"] == []
    assert db.kv_get(conn, "linkedin_signin_backoff_until") == "0"

    run_events(conn, [{"type": "run", "event": "daily_limit", "detail": "limit"}])
    until = float(db.kv_get(conn, "linkedin_backoff_until"))
    assert 11 * 3600 < until - time.time() <= 12 * 3600
    assert "daily limit" in backoff_reason(conn)

    ing = run_events(conn, [{"type": "run", "event": "ai_usage_limited", "detail": "usage limit reached"}])
    assert ing.usage_limited == "usage limit reached"
    run_events(conn, [{"type": "run", "event": "ai_not_logged_in"}])
    assert any(n["kind"] == "claude_login" for n in db.open_needs_user(conn))


def test_never_downgrades_an_applied_job(conn):
    run_events(conn, [{"type": "job", "event": "start", **job(4001)},
                      {"type": "result", **job(4001), "result": "applied", "confirmation": "sent"}])
    run_events(conn, [{"type": "result", **job(4001), "result": "failed", "error": "x"}])
    assert row(conn, 4001)["status"] == "applied"


def test_tail_reads_only_complete_lines(tmp_path):
    p = tmp_path / "r.jsonl"
    tail = JsonlTail(p)
    assert tail.read() == []
    p.write_text('{"type": "run", "event": "signed_in"}\n{"type": "ski')
    assert tail.read() == [{"type": "run", "event": "signed_in"}]
    with p.open("a") as f:
        f.write('p", "job_id": "1"}\nnot json\n')
    assert tail.read() == [{"type": "skip", "job_id": "1"}]


def test_ingest_file(conn, tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in [
        {"type": "job", "event": "start", **job(5001)},
        {"type": "result", **job(5001), "result": "dry_run"}]) + "\n")
    ing = ingest_file(conn, p, dry_run=True)
    assert ing.stats["dry_run"] == 1 and row(conn, 5001)["status"] == "dry_run"


# ----------------------------------------------------------------------------- skip gate

def test_gate(conn):
    sk = lambda jid, company="Initech", title="Backend Engineer", dry=False, cap=0: gate.skip_reason_conn(
        conn, jid, company, title, dry_run=dry, per_company_cap=cap)
    assert sk(6001) is None                                   # unknown job: go
    run_events(conn, [{"type": "job", "event": "start", **job(6001)},
                      {"type": "result", **job(6001), "result": "applied", "confirmation": "sent"}])
    assert sk(6001) == "already applied"
    # Same company + title applied through LinkedIn job 6001 -> a re-post (new id) is skipped.
    assert "same role" in sk(6002)
    # ...and the same role found on Greenhouse within 30 days.
    gid, _ = db.upsert_job(conn, "boards.greenhouse.io/globex/jobs/1", {"url": "https://boards.greenhouse.io/globex/jobs/1",
                                                                     "source": "greenhouse", "ats": "greenhouse",
                                                                     "company": "Globex Inc.", "title": "Platform Engineer"})
    db.finish_application(conn, db.start_application(conn, gid, "greenhouse", "w"), "applied")
    assert "via greenhouse" in sk(6003, company="Globex", title="Platform Engineer")
    # Per-company daily cap (live only).
    assert sk(6004, title="Data Engineer", cap=1) == "per-company daily cap (1) reached"
    assert sk(6004, title="Data Engineer", cap=1, dry=True) is None
    # Dry runs are not repeated; open needs-you items block; two real failures give up;
    # interrupted attempts do not count.
    run_events(conn, [{"type": "job", "event": "start", **job(6005, company="Hooli")},
                      {"type": "result", **job(6005, company="Hooli"), "result": "dry_run"}], dry_run=True)
    assert sk(6005, company="Hooli", dry=True) == "already filled in a dry run"
    assert sk(6005, company="Hooli", dry=False) is None
    run_events(conn, [{"type": "job", "event": "start", **job(6006, company="Umbrella")},
                      {"type": "result", **job(6006, company="Umbrella"), "result": "needs_user", "kind": "unanswered_questions"}])
    assert sk(6006, company="Umbrella").startswith("waiting on you")
    for err in ("interrupted: daily_limit", "boom", "boom again"):
        run_events(conn, [{"type": "job", "event": "start", **job(6007, company="Vandelay")},
                          {"type": "result", **job(6007, company="Vandelay"), "result": "failed", "error": err}])
        if err == "boom":
            assert sk(6007, company="Vandelay") is None
    assert sk(6007, company="Vandelay") == "failed 2 times"


def test_gate_on_its_own_connection(tmp_path):
    path = tmp_path / "ledger.db"
    c = db.connect(path)
    run_events(c, [{"type": "job", "event": "start", **job(7001)},
                   {"type": "result", **job(7001), "result": "applied", "confirmation": "ok"}])
    c.close()
    assert gate.skip_reason(path, "7001", "Initech", "Backend Engineer", dry_run=False) == "already applied"
    assert gate.job_key(7001) == "linkedin.com/jobs/view/7001"


# ----------------------------------------------------------------------------- caps

APPLY = {"daily_cap": {"total": 30, "linkedin": 10, "per_company": 2}}


def _applied(conn, n, channel="linkedin", start=0):
    for i in range(n):
        jid, _ = db.upsert_job(conn, f"example.com/{channel}/{start + i}", {"url": "u", "source": channel, "ats": channel,
                                                                           "company": f"C{start + i}", "title": "T"})
        db.finish_application(conn, db.start_application(conn, jid, channel, "w"), "applied")


def test_daily_remaining_and_plan(conn):
    assert daily_remaining(conn, APPLY) == 10
    _applied(conn, 4)
    assert daily_remaining(conn, APPLY) == 6
    assert plan_run(conn, APPLY, limit=3, dry_run=False) == (3, 3, None)
    _applied(conn, 4, start=100)
    assert plan_run(conn, APPLY, limit=3, dry_run=False) == (3, 2, None)     # 2 left today
    _applied(conn, 2, start=200)
    attempts, subs, reason = plan_run(conn, APPLY, limit=3, dry_run=False)
    assert (attempts, subs) == (0, 0) and "daily cap reached" in reason
    # Dry runs submit nothing: bounded by the per-run limit only.
    assert plan_run(conn, APPLY, limit=3, dry_run=True) == (3, 0, None)
    assert plan_run(conn, APPLY, limit=0, dry_run=True)[2] == "limit is 0"


def test_total_cap_bounds_linkedin(conn):
    _applied(conn, 28, channel="greenhouse")
    assert daily_remaining(conn, APPLY) == 2
    assert daily_remaining(conn, {"daily_cap": {"linkedin": 5}}) == 5        # no total cap configured


def test_dry_runs_and_failures_do_not_use_the_cap(conn):
    run_events(conn, [{"type": "job", "event": "start", **job(8001)}, {"type": "result", **job(8001), "result": "dry_run"},
                      {"type": "job", "event": "start", **job(8002)}, {"type": "result", **job(8002), "result": "failed"}])
    assert daily_remaining(conn, APPLY) == 10


def test_backoff(conn):
    assert backoff_reason(conn) is None
    db.kv_set(conn, "linkedin_signin_backoff_until", str(time.time() + 600))
    assert "sign in" in backoff_reason(conn)
    assert backoff_reason(conn, honor_signin=False) is None
    db.kv_set(conn, "linkedin_backoff_until", str(time.time() + 600))
    assert "daily limit" in backoff_reason(conn, honor_signin=False)
    assert backoff_reason(conn, now=time.time() + 3600) is None
