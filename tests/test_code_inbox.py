"""Security codes read from the inbox before asking the person. No network, no browser."""

from __future__ import annotations

from autopilot import db
from autopilot.apply import runner
from autopilot.apply.mailbox import extract
from autopilot.apply.verify import SubmitResult

from .test_apply_runner import _job, env  # noqa: F401  (pytest fixture)

GREENHOUSE_BODY = ("Copy and paste this code into the security code field on your application: 43704692 "
                   "After you enter the code, resubmit your application.")


def test_extract_reads_greenhouse_and_other_code_emails():
    assert extract(GREENHOUSE_BODY, "Security code for your application to Acme")["code"] == "43704692"
    assert extract("Code: aB3dEf9H. Enter it now.", "")["code"] == "aB3dEf9H"
    assert extract("You must confirm your identity using the one-time pass code : 626247", "")["code"] == "626247"
    assert extract("Your verification code is 482913", "")["code"] == "482913"
    assert extract("Thanks for applying to Acme. Our team will review your application.", "")["code"] is None


def test_company_word_matches_the_greenhouse_subject():
    assert runner._company_word("Acme") == "acme"
    assert runner._company_word("The Blue Harbor Company") == "blue"
    assert runner._company_word("lumen.io") == "lumen.io"


def _setup(env, monkeypatch, inbox_codes, after_code):  # noqa: F811
    conn, fake, calls, tmp_path = env
    jid = _job(conn, tmp_path)
    job = db.get_job(conn, jid)
    seen = {"inbox": [], "typed": []}

    def fake_inbox(conn_, job_, since, timeout, skip):
        seen["inbox"].append(skip)
        return inbox_codes.pop(0) if inbox_codes else None

    monkeypatch.setattr(runner, "_inbox_code", fake_inbox)
    monkeypatch.setattr(runner, "enter_code", lambda endpoint, url, code: seen["typed"].append(code) or None)
    monkeypatch.setattr(runner, "submit_and_verify", lambda *a, **k: after_code.pop(0))
    result = {"page_url": "https://boards.greenhouse.io/acme/jobs/1", "submit_selector": "#submit",
              "submit_text": "Submit"}
    first = SubmitResult("code_required", "code asked")
    return conn, fake, job, seen, result, first, tmp_path


def test_code_from_inbox_sends_without_asking(env, monkeypatch):  # noqa: F811
    conn, fake, job, seen, result, first, tmp_path = _setup(
        env, monkeypatch, ["43704692"], [SubmitResult("submitted", "Thank you for applying")])
    fake._apply["code_wait_minutes"] = 0
    sub = runner._code_step(conn, job, "http://x", result, first, "", tmp_path, result["page_url"])
    assert sub.outcome == "submitted"
    assert seen["typed"] == ["43704692"]
    assert not conn.execute("SELECT 1 FROM needs_user WHERE job_id=?", (job["id"],)).fetchone()


def test_rejected_inbox_code_tries_a_newer_one_then_parks(env, monkeypatch):  # noqa: F811
    bad = SubmitResult("code_required", "", page_text="Invalid security code")
    conn, fake, job, seen, result, first, tmp_path = _setup(env, monkeypatch, ["11111111"], [bad])
    fake._apply["code_wait_minutes"] = 0
    sub = runner._code_step(conn, job, "http://x", result, first, "", tmp_path, result["page_url"])
    assert sub.outcome == "code_required"
    assert seen["typed"] == ["11111111"]
    assert seen["inbox"] == [(), ("11111111",)]  # the second look skips the rejected code
    row = conn.execute("SELECT kind FROM needs_user WHERE job_id=?", (job["id"],)).fetchone()
    assert row["kind"] == "security_code"  # no newer email: parked for the person, nothing sent


def test_no_email_parks_as_before(env, monkeypatch):  # noqa: F811
    conn, fake, job, seen, result, first, tmp_path = _setup(env, monkeypatch, [], [])
    fake._apply["code_wait_minutes"] = 0
    sub = runner._code_step(conn, job, "http://x", result, first, "", tmp_path, result["page_url"])
    assert sub.outcome == "code_required" and seen["typed"] == []
    assert conn.execute("SELECT kind FROM needs_user WHERE job_id=?", (job["id"],)).fetchone()["kind"] == "security_code"
