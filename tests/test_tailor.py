"""Scoring + tailoring layer. run_claude is always mocked; PDFs are rendered for real (local Chrome)."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import tempfile
from datetime import date, datetime
from pathlib import Path

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))  # before autopilot.config

import pytest
import yaml

from autopilot import config, db, llm, notify
from autopilot.tailor import claims as claims_mod
from autopilot.tailor import guards, pipeline, scoring
from autopilot.tailor.resume import normalize_resume, to_llm

REPO = Path(__file__).resolve().parents[1]
REAL_CONFIG = REPO / "config"
META_KEYS = {"job_id", "resume_pdf", "cover_letter_pdf", "cover_letter_text", "resume_text", "why_company", "pitch",
             "highlights", "keywords", "claims_used", "generated_at"}

JD = """Acme Corp is hiring a Senior Backend Engineer to build our payments platform.

What you'll do:
- Design event-driven services in Go and Python
- Own reliability of the ledger and webhook systems

Requirements:
- 5+ years of backend engineering
- Kafka, Postgres, distributed systems
- Experience with AWS and Kubernetes

Acme Corp is an equal opportunity employer."""


# ------------------------------------------------------------------ fixtures

class Env:
    def __init__(self, root: Path):
        self.root = root
        self.config_dir = root / "config"
        self.data_dir = root / "data"
        self.conn = None
        self.notified: list[tuple] = []

    @property
    def master(self) -> dict:
        return normalize_resume(yaml.safe_load((self.config_dir / "resume.yaml").read_text()))

    def set_search(self, **sections) -> None:
        path = self.config_dir / "search.yaml"
        data = yaml.safe_load(path.read_text())
        for name, values in sections.items():
            data.setdefault(name, {}).update(values)
        path.write_text(yaml.safe_dump(data, sort_keys=False))

    def set_profile(self, **sections) -> None:
        path = self.config_dir / "profile.yaml"
        data = yaml.safe_load(path.read_text())
        for name, values in sections.items():
            data.setdefault(name, {}).update(values)
        path.write_text(yaml.safe_dump(data, sort_keys=False))

    def claims(self) -> dict:
        return yaml.safe_load((self.config_dir / "claims.yaml").read_text())

    def write_claims(self, **lists) -> None:
        data = {"approved": [], "pending": [], "rejected": []} | lists
        (self.config_dir / "claims.yaml").write_text(yaml.safe_dump(data, sort_keys=False))

    def add_job(self, n: int = 1, status: str = "matched", description: str = JD, score_json: dict | None = None) -> int:
        job_id, _ = db.upsert_job(self.conn, f"boards.greenhouse.io/acme/jobs/{n}", {
            "url": f"https://boards.greenhouse.io/acme/jobs/{n}", "source": "greenhouse", "ats": "greenhouse",
            "company": "Acme Corp", "title": "Senior Backend Engineer", "location": "New York, NY",
            "description": description,
        })
        db.set_status(self.conn, job_id, status, score=85 if status == "matched" else None,
                      score_json=score_json or {"requirements": [
                          {"requirement": "Kafka", "importance": "high", "verdict": "strong",
                           "evidence": "webhook system on Kafka"}]})
        return job_id

    def job(self, job_id: int):
        return db.get_job(self.conn, job_id)


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path)
    e.config_dir.mkdir()
    for name in ("search", "profile", "resume", "claims", "answers"):
        shutil.copyfile(REAL_CONFIG / f"{name}.example.yaml", e.config_dir / f"{name}.yaml")
        shutil.copyfile(REAL_CONFIG / f"{name}.example.yaml", e.config_dir / f"{name}.example.yaml")
    monkeypatch.setattr(config, "CONFIG_DIR", e.config_dir)
    monkeypatch.setattr(config, "DATA_DIR", e.data_dir)
    monkeypatch.setattr(notify, "notify", lambda *a, **k: e.notified.append((a, k)))
    monkeypatch.setattr(llm, "run_claude", _no_real_claude)
    e.conn = db.connect(tmp_path / "test.db")
    assert config.config_file("claims") != REAL_CONFIG / "claims.yaml"
    yield e
    e.conn.close()


def _no_real_claude(*a, **k):
    raise AssertionError("run_claude must be mocked in this test")


class FakeClaude:
    """Stand-in for llm.run_claude. Dispatches on the JSON schema the caller passes."""

    def __init__(self, **responses):
        self.responses = responses
        self.calls: list[dict] = []

    @staticmethod
    def kind(schema: dict | None) -> str:
        props = (schema or {}).get("properties", {})
        for key, kind in (("score", "score"), ("cut_order", "draft"), ("edits", "review"),
                          ("paragraphs", "cover"), ("basics", "import")):
            if key in props:
                return kind
        return "text"

    def __call__(self, prompt, *, schema=None, model="sonnet", system=None, tools=None, log_name=None, **kw):
        kind = self.kind(schema)
        n = sum(c["kind"] == kind for c in self.calls)
        self.calls.append({"kind": kind, "prompt": prompt, "system": system, "tools": tools, "model": model,
                           "log_name": log_name})
        r = self.responses[kind]
        if callable(r):
            r = r(prompt, n)
        if isinstance(r, BaseException):
            raise r
        return llm.LLMResult(data=copy.deepcopy(r), text=json.dumps(r), session_id=None)

    def count(self, kind: str) -> int:
        return sum(c["kind"] == kind for c in self.calls)


def make_draft(master: dict, edit=None) -> dict:
    res = to_llm(master)
    res["basics"]["headline"] = "Senior Backend Engineer"
    res["summary"] = "Backend engineer with 5 years building event-driven payment platforms in Go, Python and Kafka."
    res["experience"][0]["bullets"] = [
        "Led the ledger migration from a monolith to Go microservices, cutting p99 latency ~40%",
        "Built idempotent, event-driven webhook delivery on Kafka and Postgres handling 2M events/day",
        "Mentored 3 engineers and ran on-call and incident reviews, saving the team 500+ hours/year",
    ]
    res["projects"] = []
    if edit:
        edit(res)
    return {
        "analysis": {"keywords": ["event-driven", "Kafka", "Postgres", "Go"], "positioning": "Payments backend lead"},
        "resume": res,
        "cut_order": [res["experience"][-1]["bullets"][-1]] if res["experience"] else [],
        "highlights": ["5 years of payments backend", "Kafka webhooks at 2M events/day", "Go microservices migration"],
        "why_company": "Acme Corp is building a payments platform, which is the work I know best.",
        "pitch": "I build reliable payment backends in Go and Kafka.",
    }


LETTER = [
    "At Acme Payments I moved the ledger service from a monolith to Go microservices and cut p99 latency by about "
    "~40%. That project is close to what your payments platform team describes, and it is the work I enjoy most. "
    "I would like to bring that experience to the Senior Backend Engineer role at Acme Corp.",
    "Before that I built webhook delivery on Kafka and Postgres that handles 2M events a day without duplicates. "
    "I designed the idempotency keys, wrote the retry policy and owned the on-call rotation for it. Earlier, at "
    "DataCo, I wrote Python pipelines on Airflow that loaded 400GB a day into Snowflake and added checks that "
    "caught most bad loads before anyone saw them.",
    "Your posting puts the ledger and webhook systems at the center of the role. I have run both kinds of system "
    "in production, mentored engineers on them, and I know where they tend to break under load.",
    "I would be glad to talk about how I could help your team. Thank you for reading.",
]


def cover(letter=None, why="Acme Corp's payments platform is the kind of system I have built for five years.",
          pitch="Backend engineer who moved a ledger to Go and runs Kafka webhooks at 2M events/day."):
    return {"greeting": "Dear Hiring Manager,", "paragraphs": letter or LETTER, "sign_off": "Best regards,",
            "why_company": why, "pitch": pitch, "lead": "ledger migration result"}


APPROVE = {"approved": True, "edits": [], "notes": "Looks good."}


# ------------------------------------------------------------------ locked fields

@pytest.mark.parametrize("section,index,field,value", [
    ("experience", 0, "title", "Staff Software Engineer"),
    ("experience", 0, "company", "Acme Payments Group"),
    ("experience", 1, "start", "2018-06"),
    ("experience", 0, "end", "2025-01"),
    ("education", 0, "degree", "M.S."),
    ("education", 0, "school", "Ivy University"),
    ("education", 0, "field", "Mathematics"),
])
def test_locked_field_change_is_rejected(env, section, index, field, value):
    master = env.master
    tailored = copy.deepcopy(master)
    tailored[section][index][field] = value
    violations = guards.validate_locked(tailored, master)
    assert violations and section in violations[0]


def test_locked_validation_allows_omissions_and_rewrites(env):
    master = env.master
    tailored = copy.deepcopy(master)
    tailored["projects"] = []  # omitted project
    tailored["experience"] = tailored["experience"][:1]  # omitted older role
    tailored["experience"][0]["bullets"] = ["Completely rewritten bullet with new framing"]
    tailored["summary"] = "New summary"
    tailored["skills"] = {"core": ["Go", "Kafka", "event-driven architecture"]}
    tailored["basics"]["headline"] = "Senior Backend Engineer"
    assert guards.validate_locked(tailored, master) == []


def test_invented_certification_and_reordered_roles_rejected(env):
    master = env.master
    t = copy.deepcopy(master)
    t["certifications"] = [{"name": "CKA"}]
    assert any("certifications" in v for v in guards.validate_locked(t, master))
    t = copy.deepcopy(master)
    t["experience"].reverse()
    assert any("order" in v for v in guards.validate_locked(t, master))


def test_repair_restores_master_values(env):
    master = env.master
    t = copy.deepcopy(master)
    t["experience"][0]["title"] = "Staff Software Engineer"
    t["experience"][0]["end"] = "Present"
    t["experience"][1]["company"] = "DataCo Inc."
    t["experience"].reverse()
    t["certifications"] = [{"name": "Made Up Cert"}]
    fixed, repairs, bad = guards.enforce_locked(t, master)
    assert bad == []
    assert repairs
    assert [(e["company"], e["title"], e["end"]) for e in fixed["experience"]] == [
        ("Acme Payments", "Senior Software Engineer", "present"), ("DataCo", "Software Engineer", "2022-02")]
    assert fixed["certifications"] == []
    assert guards.validate_locked(fixed, master) == []


def test_invented_employer_is_unrepairable(env):
    master = env.master
    t = copy.deepcopy(master)
    t["experience"].append({"company": "Google", "title": "Staff Engineer", "location": "", "start": "2017-01",
                            "end": "2019-05", "bullets": ["Did things"]})
    _, _, bad = guards.enforce_locked(t, master)
    assert bad and "Google" in bad[0]


def test_reviewer_edits_cannot_touch_locked_fields(env):
    master = env.master
    edits = [
        {"old": master["experience"][0]["bullets"][0], "new": "Rewrote the ledger in Go, cutting p99 latency 38%",
         "reason": "lead with result"},
        {"old": master["experience"][1]["bullets"][1], "new": "", "reason": "weak"},
        {"old": "Acme Payments", "new": "Stripe", "reason": "bad edit"},
        {"old": "Senior Software Engineer", "new": "Principal Engineer", "reason": "bad edit"},
    ]
    fixed, applied, skipped = guards.apply_edits(master, edits)
    assert fixed["experience"][0]["bullets"][0].startswith("Rewrote the ledger")
    assert len(fixed["experience"][1]["bullets"]) == 1
    assert fixed["experience"][0]["company"] == "Acme Payments"
    assert fixed["experience"][0]["title"] == "Senior Software Engineer"
    assert len(applied) == 2 and len(skipped) == 2


# ------------------------------------------------------------------ claims

def test_figure_extraction_ignores_identifiers_years_and_ordinals():
    figs = claims_mod.extract_figures("Cut p99 latency ~40% on S3/EC2 since 2019, 24/7 on-call, 1st place, "
                                      "$1.2M saved, 2 million rows, 10x faster, 500+ hours/year")
    assert [f.text for f in figs] == ["~40%", "$1.2M", "2 million", "10x", "500+"]
    assert {f.key for f in claims_mod.extract_figures("2,000,000 events")} == {(2e6, "n")}


def test_new_figures_go_to_pending_once(env):
    master = env.master
    env.write_claims(approved=[{"claim": "Saved the team 500+ hours/year of on-call toil", "context": "Acme Payments"}])
    claims = claims_mod.load_claims()
    texts = [
        ("Cut p99 latency ~40% on the ledger", "experience", "Acme Payments"),  # new
        ("Handled 2M events/day", "experience", "Acme Payments"),  # in master
        ("Saved 500+ hours/year", "experience", "Acme Payments"),  # approved
        ("I cut latency by ~40% at Acme.", "cover_letter", "Cover letter"),  # same new figure again
    ]
    uses = claims_mod.classify(texts, claims_mod.master_values(master), claims)
    assert [u.status for u in uses] == ["new", "master", "approved", "new"]
    added = claims_mod.record_uses(uses, job_id=7)
    assert len(added) == 1
    pending = env.claims()["pending"]
    assert len(pending) == 1
    p = pending[0]
    assert p["figure"] == "~40%" and p["context"] == "Acme Payments" and p["job_id"] == 7
    assert p["first_used"] == date.today().isoformat() and p["seen_in_jobs"] == [7]
    # a second job reusing the same figure is noted, not duplicated
    uses2 = claims_mod.classify(texts[:1], claims_mod.master_values(master), claims_mod.load_claims())
    assert uses2[0].status == "pending"
    claims_mod.record_uses(uses2, job_id=9)
    pending = env.claims()["pending"]
    assert len(pending) == 1 and pending[0]["seen_in_jobs"] == [7, 9]
    assert "Saved the team 500+ hours/year of on-call toil" in claims_mod.claims_used(uses)


@pytest.mark.parametrize("bullet,expected", [
    ("Cut p99 latency ~40% by migrating the ledger to Go microservices",
     "Cut p99 latency by migrating the ledger to Go microservices"),
    ("Migrated the ledger to Go microservices, cutting p99 latency ~40%.",
     "Migrated the ledger to Go microservices."),
    ("Rebuilt the ledger service (~40% lower p99 latency) on Go microservices",
     "Rebuilt the ledger service on Go microservices"),
    ("Cut p99 latency by ~40%", None),
])
def test_strip_rejected_figure_from_bullet(bullet, expected):
    fig = next(f for f in claims_mod.extract_figures(bullet) if f.value == 40)
    assert claims_mod.strip_figure(bullet, fig) == expected


def test_rejected_figure_only_matches_its_context(env):
    master = env.master
    env.write_claims(rejected=[{"claim": "Cut p99 latency ~40%", "figure": "~40%", "context": "Acme Payments"}])
    claims = claims_mod.load_claims()
    r = copy.deepcopy(master)
    r["experience"][0]["bullets"][0] = "Led the ledger migration to Go, cutting p99 latency ~40%"
    r["experience"][1]["bullets"][1] = "Added data checks that cut bad loads ~40% at DataCo before dashboards"
    r["summary"] = "Backend engineer who cut latency ~40%. Builds payment platforms in Go."
    out, notes = claims_mod.strip_rejected_resume(r, claims_mod.master_values(master), claims)
    assert out["experience"][0]["bullets"][0] == "Led the ledger migration to Go"
    assert "~40%" in out["experience"][1]["bullets"][1]  # different employer: not the rejected claim
    assert out["summary"] == "Builds payment platforms in Go."
    assert len(notes) == 2


# ------------------------------------------------------------------ scoring

def _score(score, dealbreakers=(), rationale="Strong Go and Kafka match; no gap"):
    return {"requirements": [
        {"requirement": "Kafka", "jd_signal": "Kafka, Postgres", "importance": "high", "evidence": "webhooks on Kafka",
         "verdict": "strong"},
        {"requirement": "5+ years", "jd_signal": "5+ years", "importance": "critical", "evidence": "~6.7 years",
         "verdict": "strong"}],
        "dealbreakers": list(dealbreakers), "score": score, "rationale": rationale}


def test_score_threshold_and_dealbreakers(env, monkeypatch):
    sponsor = {"type": "sponsorship", "detail": "No visa sponsorship", "hard": True}
    clearance = {"type": "clearance", "detail": "Active TS/SCI required", "hard": True}
    soft_loc = {"type": "location", "detail": "Hybrid in NYC", "hard": False}
    plan = {1: _score(85, [soft_loc]), 2: _score(60), 3: _score(90, [sponsor]), 4: _score(95, [clearance]),
            5: _score(70)}
    ids = {env.add_job(n, status="candidate", description=f"{JD}\nRef: J{n}"): n for n in plan}
    fake = FakeClaude(score=lambda prompt, n: plan[int(re.search(r"Ref: J(\d+)", prompt).group(1))])
    monkeypatch.setattr(llm, "run_claude", fake)
    stats = scoring.score_candidates(env.conn, limit=10)
    assert stats == {"scored": 5, "matched": 3, "low_score": 2, "errors": 0}
    by_n = {n: env.job(k) for k, n in ids.items()}
    assert by_n[1]["status"] == "matched" and by_n[1]["score"] == 85
    assert by_n[2]["status"] == "low_score" and by_n[2]["status_reason"] == "score 60 < 70"
    # profile.example: no sponsorship needed -> a sponsorship dealbreaker does not block
    assert by_n[3]["status"] == "matched"
    assert by_n[4]["status"] == "low_score" and "clearance" in by_n[4]["status_reason"]
    assert by_n[5]["status"] == "matched"  # exactly at min_score
    sj = json.loads(by_n[1]["score_json"])
    assert sj["requirements"] and sj["coverage"] == 100.0 and by_n[1]["scored_at"]
    assert len(env.notified) == 3 and env.notified[0][0][0] == "match"
    # every call: no tools, compact prompt, JD before resume
    for c in fake.calls:
        assert c["tools"] is None and c["prompt"].index("<job>") < c["prompt"].index("<resume>")
        assert "equal opportunity" in c["prompt"]  # short JD is not trimmed


def test_score_sponsorship_blocks_when_needed(env, monkeypatch):
    env.set_profile(work_authorization={"requires_sponsorship_future": True})
    job_id = env.add_job(1, status="candidate")
    monkeypatch.setattr(llm, "run_claude", FakeClaude(score=_score(92, [
        {"type": "sponsorship", "detail": "Will not sponsor", "hard": True}])))
    scoring.score_candidates(env.conn, limit=5)
    assert env.job(job_id)["status"] == "low_score"
    assert "sponsorship" in env.job(job_id)["status_reason"]
    assert env.notified == []


def test_score_errors_leave_status_and_limits_reraise(env, monkeypatch):
    job_id = env.add_job(1, status="candidate")
    monkeypatch.setattr(llm, "run_claude", FakeClaude(score=llm.LLMError("bad output")))
    stats = scoring.score_candidates(env.conn, limit=5)
    assert stats["errors"] == 1 and env.job(job_id)["status"] == "candidate"
    ev = env.conn.execute("SELECT * FROM events WHERE job_id=?", (job_id,)).fetchone()
    assert ev["kind"] == "score_error"
    for exc in (llm.UsageLimited("limit reached"), llm.NotLoggedIn("login")):
        monkeypatch.setattr(llm, "run_claude", FakeClaude(score=exc))
        with pytest.raises(type(exc)):
            scoring.score_candidates(env.conn, limit=5)
        assert env.job(job_id)["status"] == "candidate"


# ------------------------------------------------------------------ tailoring pipeline

def test_tailor_meta_contract_and_outputs(env, monkeypatch):
    (env.config_dir / "writing_sample.md").write_text("I like short sentences. I say what I did and stop.")
    job_id = env.add_job(1)
    fake = FakeClaude(draft=make_draft(env.master), review={"approved": False, "notes": "one fix", "edits": [
        {"old": "Mentored 3 engineers and ran on-call and incident reviews, saving the team 500+ hours/year",
         "new": "Mentored 3 engineers; ran on-call and incident reviews that saved the team 500+ hours/year",
         "reason": "clearer"}]}, cover=cover())
    monkeypatch.setattr(llm, "run_claude", fake)
    stats = pipeline.tailor_matched(env.conn, limit=5)
    assert stats["tailored"] == 1 and stats["failed"] == 0, stats
    assert [c["kind"] for c in fake.calls] == ["draft", "review", "cover"]
    assert all(c["tools"] is None for c in fake.calls)

    row = env.job(job_id)
    out = Path(row["tailored_dir"])
    assert row["status"] == "tailored" and out.is_absolute() and row["tailored_at"]
    assert out == (env.data_dir / "out" / str(job_id)).resolve()
    for name in ("resume.json", "resume.pdf", "resume.txt", "cover_letter.txt", "cover_letter.pdf", "meta.json"):
        assert (out / name).exists(), name

    meta = json.loads((out / "meta.json").read_text())
    assert set(meta) == META_KEYS
    assert meta["job_id"] == job_id and isinstance(meta["job_id"], int)
    for key in ("resume_pdf", "cover_letter_pdf"):
        assert Path(meta[key]).is_absolute() and Path(meta[key]).exists()
    assert meta["cover_letter_text"].startswith("Dear Hiring Manager,")
    assert meta["cover_letter_text"].rstrip().endswith("Jane Doe")
    assert "EXPERIENCE" in meta["resume_text"] and "Senior Software Engineer, Acme Payments" in meta["resume_text"]
    assert meta["why_company"].startswith("Acme Corp's payments platform")
    assert meta["pitch"] and 3 <= len(meta["highlights"]) <= 5
    assert "Kafka" in meta["keywords"]
    assert any("500+ hours/year" in c for c in meta["claims_used"])
    assert datetime.fromisoformat(meta["generated_at"]).tzinfo is not None
    for key in ("why_company", "pitch", "cover_letter_text", "resume_text"):
        assert isinstance(meta[key], str) and meta[key].isascii()

    resume = json.loads((out / "resume.json").read_text())
    assert guards.validate_locked(resume, env.master) == []
    assert resume["experience"][0]["bullets"][2].startswith("Mentored 3 engineers; ran on-call")  # review applied
    assert resume["basics"]["email"] == env.master["basics"]["email"]

    # voice sample, recent letters and claims all reach the cover prompt
    cover_prompt = next(c["prompt"] for c in fake.calls if c["kind"] == "cover")
    assert "<writing_sample>" in cover_prompt and "short sentences" in cover_prompt
    draft_prompt = fake.calls[0]["prompt"]
    assert "<master_resume>" in draft_prompt and "<rejected_claims>" in draft_prompt and "<requirements>" in draft_prompt

    # new figures (~40%, 500+) are pending with context and job id; master figures are not
    pending = env.claims()["pending"]
    figs = {(p["figure"], p["context"]) for p in pending}
    assert ("~40%", "Acme Payments") in figs and ("500+", "Acme Payments") in figs
    assert all(p["job_id"] == job_id for p in pending)
    assert not any(p["figure"] in ("2M", "3", "38%") for p in pending)

    # a second job sees the first letter as a recent letter
    job2 = env.add_job(2)
    fake2 = FakeClaude(draft=make_draft(env.master), review=APPROVE, cover=cover())
    monkeypatch.setattr(llm, "run_claude", fake2)
    pipeline.tailor_matched(env.conn, limit=5, job_id=job2)
    assert "ledger migration result" in next(c["prompt"] for c in fake2.calls if c["kind"] == "cover")


def test_tailor_strips_rejected_claims_everywhere(env, monkeypatch):
    env.write_claims(rejected=[{"claim": "Cut p99 latency ~40%", "figure": "~40%", "context": "Acme Payments"}])
    job_id = env.add_job(1)
    monkeypatch.setattr(llm, "run_claude", FakeClaude(draft=make_draft(env.master), review=APPROVE, cover=cover(
        why="I cut ledger latency ~40% and want to do that at Acme Corp. Your payments platform is the work I know.")))
    pipeline.tailor_matched(env.conn, limit=5)
    out = Path(env.job(job_id)["tailored_dir"])
    shipped = "\n".join((out / n).read_text() for n in ("resume.json", "resume.txt", "cover_letter.txt", "meta.json"))
    assert "40%" not in shipped
    resume = json.loads((out / "resume.json").read_text())
    assert resume["experience"][0]["bullets"][0] == "Led the ledger migration from a monolith to Go microservices"
    meta = json.loads((out / "meta.json").read_text())
    assert meta["why_company"] == "Your payments platform is the work I know."
    assert not any(p["figure"] == "~40%" for p in env.claims()["pending"])
    report = json.loads((out / "analysis.json").read_text())
    assert len(report["stripped"]) >= 3


def test_tailor_repairs_locked_drift_without_retry(env, monkeypatch):
    job_id = env.add_job(1)

    def drift(res):
        res["experience"][0]["title"] = "Staff Software Engineer"
        res["experience"][1]["start"] = "2018-01"

    fake = FakeClaude(draft=make_draft(env.master, drift), review=APPROVE, cover=cover())
    monkeypatch.setattr(llm, "run_claude", fake)
    pipeline.tailor_matched(env.conn, limit=5)
    assert env.job(job_id)["status"] == "tailored" and fake.count("draft") == 1
    resume = json.loads((Path(env.job(job_id)["tailored_dir"]) / "resume.json").read_text())
    assert resume["experience"][0]["title"] == "Senior Software Engineer"
    assert resume["experience"][1]["start"] == "2019-06"


def test_tailor_retries_once_then_fails_on_invented_employer(env, monkeypatch):
    job_id = env.add_job(1)

    def invent(res):
        res["experience"].insert(1, {"company": "Google", "title": "Staff Engineer", "location": "", "start": "2022-01",
                                     "end": "2022-02", "bullets": ["Ran search"]})

    fake = FakeClaude(draft=make_draft(env.master, invent), review=APPROVE, cover=cover())
    monkeypatch.setattr(llm, "run_claude", fake)
    stats = pipeline.tailor_matched(env.conn, limit=5)
    assert stats["failed"] == 1 and fake.count("draft") == 2 and fake.count("review") == 0
    row = env.job(job_id)
    assert row["status"] == "tailor_failed" and "Google" in row["status_reason"]
    assert "previous_attempt_problems" in fake.calls[1]["prompt"]

    # second attempt fixes it -> tailored, within the 4-call budget
    job2 = env.add_job(2)
    fake2 = FakeClaude(draft=lambda p, n: make_draft(env.master, invent if n == 0 else None), review=APPROVE,
                       cover=cover())
    monkeypatch.setattr(llm, "run_claude", fake2)
    pipeline.tailor_matched(env.conn, limit=5)
    assert env.job(job2)["status"] == "tailored" and len(fake2.calls) == 4


def test_tailor_llm_errors(env, monkeypatch):
    job_id = env.add_job(1)
    monkeypatch.setattr(llm, "run_claude", FakeClaude(draft=llm.LLMError("garbled")))
    pipeline.tailor_matched(env.conn, limit=5)
    assert env.job(job_id)["status"] == "tailor_failed" and "garbled" in env.job(job_id)["status_reason"]
    job2 = env.add_job(2)
    monkeypatch.setattr(llm, "run_claude", FakeClaude(draft=llm.UsageLimited("usage limit")))
    with pytest.raises(llm.UsageLimited):
        pipeline.tailor_matched(env.conn, limit=5)
    assert env.job(job2)["status"] == "matched"


def test_tailor_without_cover_letter_or_review(env, monkeypatch):
    env.set_search(tailoring={"cover_letter": False, "review": False})
    job_id = env.add_job(1)
    fake = FakeClaude(draft=make_draft(env.master))
    monkeypatch.setattr(llm, "run_claude", fake)
    pipeline.tailor_matched(env.conn, limit=5)
    meta = json.loads((Path(env.job(job_id)["tailored_dir"]) / "meta.json").read_text())
    assert set(meta) == META_KEYS and len(fake.calls) == 1
    assert meta["cover_letter_pdf"] is None and meta["cover_letter_text"] is None
    assert meta["why_company"] and meta["pitch"]


# ------------------------------------------------------------------ import + claims review

def test_import_resume_backs_up_and_writes_yaml(env, monkeypatch, tmp_path):
    src = tmp_path / "me.md"
    src.write_text("# Jane Doe\n" + "Senior Software Engineer at Acme Payments, 2022-present. " * 10)
    converted = to_llm(env.master)
    converted["basics"]["name"] = "Jane Q. Doe"
    fake = FakeClaude(**{"import": converted})
    monkeypatch.setattr(llm, "run_claude", fake)
    from autopilot.tailor import import_resume

    old = (env.config_dir / "resume.yaml").read_text()
    out = import_resume(src)
    assert out == env.config_dir / "resume.yaml"
    assert (env.config_dir / "resume.yaml.bak").read_text() == old
    data = yaml.safe_load(out.read_text())
    assert data["basics"]["name"] == "Jane Q. Doe"
    assert data["skills"]["languages"][0] == "Python" and data["experience"][0]["start"] == "2022-03"
    assert "<resume_text>" in fake.calls[0]["prompt"] and fake.calls[0]["tools"] is None


def test_review_claims_interactive(env, monkeypatch):
    env.write_claims(pending=[
        {"claim": "Cut latency ~40%", "figure": "~40%", "context": "Acme Payments", "first_used": "2026-11-18"},
        {"claim": "Saved 500+ hours/year", "figure": "500+", "context": "Acme Payments", "first_used": "2026-11-18"},
        {"claim": "Cut costs 30%", "figure": "30%", "context": "DataCo", "first_used": "2026-11-18"},
        {"claim": "Served 1M users", "figure": "1M", "context": "DataCo", "first_used": "2026-11-18"},
    ])
    answers = iter(["a", "r", "e", "Cut costs ~25% on the warehouse", "y", "s"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **k: next(answers))
    claims_mod.review_claims()
    data = env.claims()
    assert [c["claim"] for c in data["approved"]] == ["Cut latency ~40%", "Cut costs ~25% on the warehouse"]
    assert data["approved"][1]["figure"] == "~25%" and data["approved"][1]["original_claim"] == "Cut costs 30%"
    assert [c["claim"] for c in data["rejected"]] == ["Saved 500+ hours/year"]
    assert [c["claim"] for c in data["pending"]] == ["Served 1M users"]


def test_tailor_never_retailors_applied_jobs(env, monkeypatch):
    job_id = env.add_job(1)
    db.set_status(env.conn, job_id, "applied")
    monkeypatch.setattr(llm, "run_claude", FakeClaude())
    stats = pipeline.tailor_matched(env.conn, limit=5, job_id=job_id)
    assert "applied" in stats["error"] and env.job(job_id)["status"] == "applied"


def test_letter_cleanup_drops_duplicated_greeting_and_signoff():
    raw = cover(letter=["Dear Hiring Manager,", *LETTER, "Best regards,", "Jane Doe"])
    letter = pipeline._clean_letter(raw, "Jane Doe")
    assert letter["paragraphs"] == LETTER
