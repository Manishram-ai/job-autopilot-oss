"""tailoring.mode (bold / balanced) and tailoring.hold_unapproved_claims. run_claude is always mocked."""

from __future__ import annotations

from pathlib import Path

from autopilot import llm
from autopilot.tailor import pipeline

from tests.test_tailor import APPROVE, FakeClaude, cover, env, make_draft  # noqa: F401  (env is a fixture)


def _tailor(env, monkeypatch, n: int = 1) -> tuple[int, FakeClaude]:
    job_id = env.add_job(n)
    fake = FakeClaude(draft=make_draft(env.master), review=APPROVE, cover=cover())
    monkeypatch.setattr(llm, "run_claude", fake)
    pipeline.tailor_matched(env.conn, limit=5, job_id=job_id)
    return job_id, fake


def _open_claim_items(env, job_id: int) -> list:
    return env.conn.execute("SELECT * FROM needs_user WHERE job_id=? AND kind='claims_review' AND resolved_at IS NULL",
                            (job_id,)).fetchall()


# ------------------------------------------------------------------ mode

def test_bold_is_the_default_mode(env, monkeypatch):
    _, fake = _tailor(env, monkeypatch)
    draft_system = next(c["system"] for c in fake.calls if c["kind"] == "draft")
    review_system = next(c["system"] for c in fake.calls if c["kind"] == "review")
    assert "**bold** tailoring" in draft_system and "estimate impact that was never measured" in draft_system
    assert "**bold** tailoring" in review_system


def test_balanced_mode_reaches_writer_and_reviewer(env, monkeypatch):
    env.set_search(tailoring={"mode": "balanced"})
    _, fake = _tailor(env, monkeypatch)
    draft_system = next(c["system"] for c in fake.calls if c["kind"] == "draft")
    review_system = next(c["system"] for c in fake.calls if c["kind"] == "review")
    assert "**balanced** tailoring" in draft_system
    assert "Never round" in draft_system and "estimate impact that was never measured" not in draft_system
    assert "**balanced** tailoring" in review_system and "Don't soften" not in review_system


def test_unknown_mode_falls_back_to_bold(env, monkeypatch):
    env.set_search(tailoring={"mode": "wild"})
    assert pipeline.tailoring_mode() == "bold"


# ------------------------------------------------------------------ holding for claim review

def test_without_hold_new_numbers_ship_as_before(env, monkeypatch):
    job_id, _ = _tailor(env, monkeypatch)
    assert env.job(job_id)["status"] == "tailored"
    assert env.claims()["pending"]  # still recorded for later review
    assert not _open_claim_items(env, job_id)


def test_hold_parks_job_until_numbers_are_approved(env, monkeypatch):
    env.set_search(tailoring={"hold_unapproved_claims": True})
    job_id, _ = _tailor(env, monkeypatch)
    row = env.job(job_id)
    assert row["status"] == "awaiting_claims"
    assert "~40%" in row["status_reason"] and "500+" in row["status_reason"]
    assert Path(row["tailored_dir"]).joinpath("meta.json").exists()
    assert len(_open_claim_items(env, job_id)) == 1

    # nothing decided yet: still waiting
    assert pipeline.release_held_jobs(env.conn) == {"released": 0, "retailor": 0, "waiting": 1}
    assert env.job(job_id)["status"] == "awaiting_claims"

    # approve everything pending: back in the apply queue, item closed
    data = env.claims()
    env.write_claims(approved=data["pending"], pending=[], rejected=[])
    assert pipeline.release_held_jobs(env.conn)["released"] == 1
    assert env.job(job_id)["status"] == "tailored"
    assert not _open_claim_items(env, job_id)


def test_rejected_number_sends_job_back_to_tailoring(env, monkeypatch):
    env.set_search(tailoring={"hold_unapproved_claims": True})
    job_id, _ = _tailor(env, monkeypatch)
    data = env.claims()
    rejected = [p for p in data["pending"] if p["figure"] == "~40%"]
    rest = [p for p in data["pending"] if p["figure"] != "~40%"]
    env.write_claims(approved=rest, pending=[], rejected=rejected)
    assert pipeline.release_held_jobs(env.conn)["retailor"] == 1
    assert env.job(job_id)["status"] == "matched"
    assert not _open_claim_items(env, job_id)


def test_hold_with_only_master_numbers_goes_straight_to_queue(env, monkeypatch):
    env.set_search(tailoring={"hold_unapproved_claims": True})

    def plain(res):  # bullets that only reuse figures from the master resume
        res["experience"][0]["bullets"] = [b for b in env.master["experience"][0]["bullets"]]

    job_id = env.add_job(1)
    monkeypatch.setattr(llm, "run_claude", FakeClaude(
        draft=make_draft(env.master, edit=plain), review=APPROVE,
        cover=cover(letter=["I built backend systems at Acme Payments and would like to do the same at Acme Corp. "
                            "I worked on the ledger and on webhook delivery, and I know how those systems break. "
                            "Your posting describes exactly that work, which is why I am applying for this role. "
                            "I enjoy owning services end to end, from design to on-call, and I write things down "
                            "so the next person can run them. I have done this for several years now. " * 2,
                            "I would be glad to talk. Thank you for reading."],
                    why="Acme Corp's payments platform is the work I know best.",
                    pitch="Backend engineer who works on ledgers and webhooks.")))
    stats = pipeline.tailor_matched(env.conn, limit=5, job_id=job_id)
    assert env.job(job_id)["status"] == "tailored", stats


def test_number_approved_with_new_wording_is_tailored_again(env, monkeypatch):
    env.set_search(tailoring={"hold_unapproved_claims": True})
    job_id, _ = _tailor(env, monkeypatch)
    data = env.claims()
    edited = []
    for p in data["pending"]:
        p = dict(p)
        if p["figure"] == "~40%":  # the person approved it as "38%" instead
            p["claim"], p["figure"] = p["claim"].replace("~40%", "38%"), "38%"
        edited.append(p)
    env.write_claims(approved=edited, pending=[], rejected=[])
    assert pipeline.release_held_jobs(env.conn)["retailor"] == 1
    assert env.job(job_id)["status"] == "matched"


# ------------------------------------------------------------------ hold edge cases

def test_turning_the_hold_off_releases_waiting_jobs(env, monkeypatch):
    env.set_search(tailoring={"hold_unapproved_claims": True})
    job_id, _ = _tailor(env, monkeypatch)
    assert env.job(job_id)["status"] == "awaiting_claims"
    env.set_search(tailoring={"hold_unapproved_claims": False})
    assert pipeline.release_held_jobs(env.conn)["released"] == 1
    assert env.job(job_id)["status"] == "tailored"
    assert not _open_claim_items(env, job_id)


def test_unreadable_held_job_is_tailored_again_without_stopping_the_cycle(env, monkeypatch):
    env.set_search(tailoring={"hold_unapproved_claims": True})
    job_id, _ = _tailor(env, monkeypatch)
    Path(env.job(job_id)["tailored_dir"]).joinpath("meta.json").write_text("null")  # valid JSON, not an object
    stats = pipeline.release_held_jobs(env.conn)
    assert stats["retailor"] == 1 and env.job(job_id)["status"] == "matched"


def test_hold_false_overrides_the_setting_for_dry_runs(env, monkeypatch):
    env.set_search(tailoring={"hold_unapproved_claims": True})
    job_id = env.add_job(1)
    monkeypatch.setattr(llm, "run_claude", FakeClaude(draft=make_draft(env.master), review=APPROVE, cover=cover()))
    stats = pipeline.tailor_matched(env.conn, limit=5, job_id=job_id, hold=False)
    assert env.job(job_id)["status"] == "tailored" and not stats.get("held")


# ------------------------------------------------------------------ CLI paths around the hold

def _cli_env(env, monkeypatch, apply_cfg):
    from autopilot import cli

    class _S:
        profile: dict = {}

        def section(self, name):
            return apply_cfg if name == "apply" else {}

    monkeypatch.setattr(cli, "settings", lambda: _S())
    monkeypatch.setattr(cli, "_conn", lambda: env.conn)
    return cli


def test_needs_retry_refuses_a_claims_review_item(env, monkeypatch):
    import typer

    cli = _cli_env(env, monkeypatch, {"dry_run": False, "enabled": True})
    env.set_search(tailoring={"hold_unapproved_claims": True})
    job_id, _ = _tailor(env, monkeypatch)
    item = _open_claim_items(env, job_id)[0]["id"]
    try:
        cli.needs_retry(item, now=False)
        raise AssertionError("needs retry must refuse a job waiting for claim review")
    except typer.Exit:
        pass
    assert env.job(job_id)["status"] == "awaiting_claims"
    assert _open_claim_items(env, job_id)


def test_add_dry_run_skips_the_hold_and_add_reports_existing_jobs(env, monkeypatch):
    from autopilot import db
    import autopilot.apply
    import autopilot.discovery.manual
    import autopilot.tailor
    import autopilot.tailor.scoring

    cli = _cli_env(env, monkeypatch, {"dry_run": False, "enabled": True})
    url = "https://jobs.lever.co/acme/1"
    monkeypatch.setattr(autopilot.discovery.manual, "fetch_posting",
                        lambda u: {"url": url, "apply_url": url, "title": "Backend Engineer", "company": "Acme Corp",
                                   "description": "Build payments.", "ats": "lever"})
    monkeypatch.setattr(autopilot.tailor.scoring, "score_candidates",
                        lambda conn, job_id=None, **k: db.set_status(conn, job_id, "matched", "test"))
    seen = {}
    monkeypatch.setattr(autopilot.tailor, "tailor_matched",
                        lambda conn, job_id=None, hold=None, **k: seen.update(hold=hold) or {"tailored": 1})
    monkeypatch.setattr(autopilot.apply, "run_apply", lambda conn, **k: seen.update(dry_run=k["dry_run"]) or {})
    assert cli.add(url, company=None, go=True, submit=False) == "added"
    assert seen == {"hold": False, "dry_run": True}

    seen.clear()
    assert cli.add(url, company=None, go=True, submit=True) == "added"
    assert seen == {"hold": None, "dry_run": False}  # a real send still waits for claim review when the hold is on

    jid = env.conn.execute("SELECT id FROM jobs WHERE url=?", (url,)).fetchone()["id"]
    db.set_status(env.conn, jid, "applied", "sent")
    assert cli.add(url, company=None, go=False, submit=None) == "exists"
