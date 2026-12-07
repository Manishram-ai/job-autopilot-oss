"""Score fresh candidate jobs against the master resume: one `claude -p` call per job."""

from __future__ import annotations

import re
import sqlite3

from .. import config, db, llm, notify
from . import schemas
from .prompts import block, job_block, render_prompt
from .resume import normalize_resume, resume_text, s, years_of_experience
from .text import clean_jd

IMPORTANCE_WEIGHT = {"critical": 3.0, "high": 2.0, "meaningful": 1.0, "preferred": 0.5}
VERDICT_VALUE = {"strong": 1.0, "partial": 0.5, "missing": 0.0}
JD_LIMIT = 7000


def load_master() -> dict | None:
    path = config.config_file("resume")
    if not path.exists():
        return None
    return normalize_resume(config.load_yaml(path, {}))


def _yn(value) -> str:
    if value is None or value == "":
        return "unknown"
    return "yes" if value else "no"


def _future(value) -> str:
    from ..workauth import is_ask

    if is_ask(value):
        return ("not for now (the candidate applies anyway; a 'no sponsorship' line is not a dealbreaker for them)")
    return _yn(value)


def needs_sponsorship(profile: dict) -> bool:
    from ..workauth import needs_sponsorship as _needs

    return _needs(profile)


def candidate_facts(master: dict, profile: dict) -> str:
    p = profile.get("personal") or {}
    wa = profile.get("work_authorization") or {}
    prefs = profile.get("preferences") or {}
    where = ", ".join(s(x) for x in (p.get("city"), p.get("state"), p.get("country")) if s(x))
    where = where or master["basics"].get("location", "") or "unknown"
    country = s(p.get("country")) or "their country"
    stated = profile.get("experience_years")
    lines = [f"Total professional experience: {stated} years (the candidate's own count, including research and "
             f"project work)" if stated else
             f"Total professional experience: about {years_of_experience(master)} years (computed from resume dates)"]
    if master["experience"]:
        lines.append(f"Most recent title: {master['experience'][0]['title']}")
    lines += [
        f"Based in: {where}",
        f"Work modes accepted: {', '.join(prefs.get('work_modes') or []) or 'any'}; "
        f"willing to relocate: {_yn(prefs.get('willing_to_relocate'))}",
        f"Authorized to work in {country}: {_yn(wa.get('authorized_to_work'))}",
        f"Needs visa sponsorship now: {_yn(wa.get('requires_sponsorship_now'))}; "
        f"in the future: {_future(wa.get('requires_sponsorship_future'))}",
    ]
    if s(wa.get("citizenship")) or s(wa.get("visa_status")):
        lines.append(f"Citizenship: {s(wa.get('citizenship')) or 'not stated'}; "
                     f"visa status: {s(wa.get('visa_status')) or 'not stated'}")
    return "\n".join(lines)


def build_score_prompt(job, facts: str, resume_txt: str) -> str:
    return "\n\n".join([
        job_block(job, clean_jd(job["description"], JD_LIMIT)),
        block("candidate_facts", facts),
        block("resume", resume_txt),
        "Fill the requirements table from the posting first, then check the resume, then list dealbreakers, "
        "then score. Return the JSON object.",
    ])


def parse_score(data) -> dict:
    if not isinstance(data, dict) or "score" not in data:
        raise llm.LLMError(f"score: unexpected output {str(data)[:200]}")
    try:
        score = int(round(float(data["score"])))
    except (TypeError, ValueError) as e:
        raise llm.LLMError(f"score: not a number: {data.get('score')!r}") from e
    reqs = [r for r in data.get("requirements") or [] if isinstance(r, dict)]
    deal = [d for d in data.get("dealbreakers") or [] if isinstance(d, dict)]
    return {
        "score": max(0, min(100, score)),
        "rationale": s(data.get("rationale")),
        "requirements": reqs,
        "dealbreakers": deal,
    }


def coverage(requirements: list[dict]) -> float | None:
    total = sum(IMPORTANCE_WEIGHT.get(r.get("importance"), 1.0) for r in requirements)
    if not total:
        return None
    got = sum(IMPORTANCE_WEIGHT.get(r.get("importance"), 1.0) * VERDICT_VALUE.get(r.get("verdict"), 0.0)
              for r in requirements)
    return round(100 * got / total, 1)


NEW_GRAD = re.compile(r"new[- ]?grad|university grad|recent grad|graduate|early[- ]career|entry[- ]level|junior|\bjr\b|"
                      r"\bassociate\b|\b(?:i|1)\s*$|\b(?:i|1)\b\s*[-,(]", re.I)


def threshold(job: dict, sc: dict) -> float:
    """scoring.min_score, or the lower scoring.min_score_new_grad when the title says new grad / entry level / I."""
    base = float(sc.get("min_score", 70))
    ng = sc.get("min_score_new_grad")
    if ng is not None and NEW_GRAD.search(job["title"] or ""):  # job is a sqlite3.Row or a dict
        return min(base, float(ng))
    return base


def decide(result: dict, min_score: float, sponsorship_needed: bool) -> tuple[str, str | None, list[str]]:
    """(status, reason, hard_dealbreakers). A sponsorship dealbreaker only counts if the candidate needs it."""
    hard = []
    for d in result["dealbreakers"]:
        is_hard = bool(d.get("hard"))
        if d.get("type") == "sponsorship" and not sponsorship_needed:
            is_hard = False
        d["hard"] = is_hard
        if is_hard:
            hard.append(f"{d.get('type')}: {s(d.get('detail'))}")
    if hard:
        return "low_score", ("dealbreaker: " + "; ".join(hard))[:300], hard
    if result["score"] >= min_score:
        return "matched", None, []
    return "low_score", f"score {result['score']} < {min_score:g}", []


def score_candidates(conn: sqlite3.Connection, limit: int = 25, job_id: int | None = None) -> dict:
    stats = {"scored": 0, "matched": 0, "low_score": 0, "errors": 0}
    master = load_master()
    if master is None:
        msg = "config/resume.yaml not found; run: ap init --resume path/to/resume.pdf"
        db.log_event(conn, "score_skipped", msg)
        return stats | {"error": msg}
    cfg = config.settings()
    sc = cfg.section("scoring")
    model = sc.get("model") or "sonnet"
    profile = cfg.profile
    sponsorship_needed = needs_sponsorship(profile)
    system = render_prompt("score.md")
    facts = candidate_facts(master, profile)
    resume_txt = resume_text(master, compact=True)

    jobs = [db.get_job(conn, job_id)] if job_id is not None else db.jobs_with_status(conn, "candidate", limit)
    for job in jobs:
        try:
            res = llm.run_claude(build_score_prompt(job, facts, resume_txt), schema=schemas.SCORE, model=model,
                                 system=system, tools=None, log_name=f"score-{job['id']}")
            result = parse_score(res.data)
        except (llm.UsageLimited, llm.NotLoggedIn):
            raise
        except llm.LLMError as e:
            db.log_event(conn, "score_error", str(e)[:500], job["id"])
            stats["errors"] += 1
            continue
        need = threshold(job, sc)
        status, reason, hard = decide(result, need, sponsorship_needed)
        result.update(hard_dealbreakers=hard, coverage=coverage(result["requirements"]), min_score=need,
                      model=model)
        db.set_status(conn, job["id"], status, reason, score=result["score"], score_json=result, scored_at=db.now_ms())
        stats["scored"] += 1
        stats[status] += 1
        if status == "matched":
            notify.notify("match", f"Match {result['score']}: {job['title']} at {job['company']}",
                          result["rationale"] or "", url=job["url"])
    return stats
