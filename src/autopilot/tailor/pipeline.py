"""Tailor matched jobs: resume, cover letter and short answers. At most 4 `claude -p` calls per job.

  1. draft      analysis + tailored resume JSON + cut order + highlights + draft answers
  (1b. retry    only if the draft changed locked facts in a way code cannot repair)
  2. review     hiring-manager pass returning concrete edits (tailoring.review)
  3. cover      cover letter + why_company + pitch (tailoring.cover_letter)
  (3b. retry    only if the letter is far outside 150-250 words and a call is left)

Code guards run between the calls: locked facts, rejected/pending claims, style, page fit.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

from .. import config, db, llm
from . import schemas
from .claims import (
    claims_for_prompt, claims_used, classify, extract_figures, load_claims, master_values, record_uses, resume_texts,
    strip_rejected_prose, strip_rejected_resume,
)
from .guards import apply_edits, enforce_locked, polish_resume, validate_locked
from .prompts import block, bullet_block, job_block, render_prompt, requirements_block, resume_json
from .render import Renderer, RenderUnavailable, fit_resume, paper_format, render_cover
from .resume import from_llm, resume_text, s
from .scoring import load_master
from .text import clean_jd, fix_style, split_sentences, word_count

MAX_CALLS = 4
OUT_FILES = ("meta.json", "resume.json", "resume.pdf", "resume.txt", "cover_letter.txt", "cover_letter.pdf",
             "analysis.json")
JD_LIMIT_DRAFT = 8000
JD_LIMIT_OTHER = 6000


class TailorFailed(RuntimeError):
    pass


TAILOR_MODES = ("bold", "balanced")


def tailoring_mode() -> str:
    """tailoring.mode in config/search.yaml: "bold" (default) or "balanced" (no estimated or rounded numbers, honest
    credit for team work, keywords only for skills the master resume shows)."""
    mode = str(config.settings().section("tailoring").get("mode") or "bold").strip().lower()
    return mode if mode in TAILOR_MODES else "bold"


class _Budget:
    def __init__(self, limit: int) -> None:
        self.limit, self.used = limit, 0

    @property
    def left(self) -> int:
        return self.limit - self.used

    def call(self, prompt: str, *, schema: dict, model: str, system: str, log_name: str) -> dict:
        if self.left <= 0:
            raise TailorFailed("claude call budget exhausted")
        self.used += 1
        res = llm.run_claude(prompt, schema=schema, model=model, system=system, tools=None, log_name=log_name)
        if not isinstance(res.data, dict):
            raise llm.LLMError(f"{log_name}: expected a JSON object, got {str(res.data)[:200]}")
        return res.data


# ------------------------------------------------------------------ helpers

def _row(job, key: str):
    try:
        return job[key]
    except (KeyError, IndexError):
        return None


def _prepare_dir(job_id: int) -> Path:
    out = config.data_path("out", str(job_id), "meta.json").parent.resolve()
    for name in OUT_FILES:  # meta.json first: the apply engine must never read a stale one
        (out / name).unlink(missing_ok=True)
    return out


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def _writing_sample(profile: dict) -> str:
    rel = s((profile.get("documents") or {}).get("writing_sample"))
    if not rel:
        return ""
    p = Path(rel).expanduser()
    if not p.is_absolute():
        p = config.CONFIG_DIR.parent / p
    try:
        return p.read_text(errors="replace").strip()[:4000] if p.is_file() else ""
    except OSError:
        return ""


def _recent_letters(exclude_job: int, n: int = 5) -> list[dict]:
    out_root = config.DATA_DIR / "out"
    metas = []
    for meta_path in out_root.glob("*/meta.json"):
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if meta.get("job_id") == exclude_job or not meta.get("cover_letter_text"):
            continue
        lead = ""
        try:
            lead = json.loads((meta_path.parent / "analysis.json").read_text()).get("cover", {}).get("lead", "")
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
        metas.append((meta.get("generated_at") or "", meta["cover_letter_text"], lead))
    metas.sort(reverse=True)
    letters = []
    for _, text, lead in metas[:n]:
        paras = [p for p in text.split("\n\n") if p.strip()]
        body = paras[1:-1] if len(paras) > 2 else paras
        sents = split_sentences(" ".join(body))
        if sents:
            letters.append({"lead": lead, "first": sents[0], "last": sents[-1]})
    return letters


def _restore_recent_roles(tailored: dict, master: dict, years: int = 10) -> list[str]:
    """Put back roles from the last `years` years that the model left out (no unexplained gaps)."""
    def key(e: dict) -> tuple:
        return (e["company"], e["title"], e["start"], e["end"])

    cutoff = date.today().year - years
    have = {key(e): e for e in tailored["experience"]}
    notes, merged = [], []
    for me in master["experience"]:
        if key(me) in have:
            merged.append(have[key(me)])
            continue
        end = me["end"].lower()
        if end in ("", "present", "current", "now") or (end[:4].isdigit() and int(end[:4]) >= cutoff):
            merged.append(dict(me) | {"bullets": list(me["bullets"])})
            notes.append(f"restored omitted role {me['company']} / {me['title']}")
    if notes:
        tailored["experience"] = merged
    return notes


def _letter_text(letter: dict, name: str) -> str:
    parts = [letter["greeting"], *letter["paragraphs"], f"{letter['sign_off']}\n{name}"]
    return "\n\n".join(p for p in parts if p).strip() + "\n"


# ------------------------------------------------------------------ the three calls

def _draft(job, jd, master, claims, score_json, model, max_pages, budget, feedback=None) -> dict:
    cl = claims_for_prompt(claims)
    parts = [
        job_block(job, jd),
        requirements_block(score_json),
        bullet_block("approved_claims", cl["approved"]),
        bullet_block("pending_claims", cl["pending"]),
        bullet_block("rejected_claims", cl["rejected"]),
        block("master_resume", resume_json(master)),
    ]
    if feedback:
        parts.append(bullet_block("previous_attempt_problems", feedback)
                     + "\nYour previous answer changed locked facts. Copy every company, title, date, school, degree, "
                       "field, certification and project name exactly from the master resume.")
    parts.append("Tailor the master resume to this job. Return the JSON object.")
    system = render_prompt("tailor_draft.md", max_pages=max_pages, bullet_budget=16 if max_pages <= 1 else 14 * max_pages,
                           mode=tailoring_mode())
    data = budget.call("\n\n".join(p for p in parts if p), schema=schemas.DRAFT, model=model, system=system,
                       log_name=f"tailor-{job['id']}-draft{'-retry' if feedback else ''}")
    if not isinstance(data.get("resume"), dict):
        raise llm.LLMError("draft: no resume in output")
    return data


def _review(job, jd, master, tailored, claims, flags, score_json, model, budget) -> dict:
    cl = claims_for_prompt(claims)
    parts = [
        job_block(job, jd),
        requirements_block(score_json),
        bullet_block("approved_claims", cl["approved"]),
        bullet_block("rejected_claims", cl["rejected"]),
        block("style_flags", ", ".join(flags) or "none"),
        block("master_resume", resume_json(master)),
        block("tailored_resume", resume_json(tailored)),
        "Review the tailored resume for this job. Return edits, or approved: true.",
    ]
    return budget.call("\n\n".join(p for p in parts if p), schema=schemas.REVIEW, model=model,
                       system=render_prompt("tailor_review.md", mode=tailoring_mode()), log_name=f"tailor-{job['id']}-review")


def _cover(job, jd, tailored, claims, writing_sample, recent, model, budget, feedback=None) -> dict:
    cl = claims_for_prompt(claims)
    rec = [f"lead: {r['lead'] or '-'} | first: \"{r['first']}\" | last: \"{r['last']}\"" for r in recent]
    parts = [
        job_block(job, jd),
        block("tailored_resume", resume_text(tailored)),
        bullet_block("approved_claims", cl["approved"]),
        bullet_block("rejected_claims", cl["rejected"]),
        bullet_block("recent_letters", rec, empty="none yet"),
    ]
    if writing_sample:
        parts.append(block("writing_sample", writing_sample))
    if feedback:
        parts.append(f"Your previous letter had a problem: {feedback} Fix it.")
    parts.append("Write the cover letter and the two answers. Return the JSON object.")
    system = render_prompt("cover_letter.md", writing_sample=bool(writing_sample))
    return budget.call("\n\n".join(parts), schema=schemas.COVER, model=model, system=system,
                       log_name=f"tailor-{job['id']}-cover{'-retry' if feedback else ''}")


def _clean_letter(data: dict, name: str = "") -> dict:
    paras = [fix_style(p) for p in data.get("paragraphs") or [] if s(p)]
    if len(paras) == 1 and "\n\n" in paras[0]:
        paras = [p.strip() for p in paras[0].split("\n\n") if p.strip()]
    greeting = fix_style(s(data.get("greeting"))) or "Dear Hiring Manager,"
    sign_off = fix_style(s(data.get("sign_off"))) or "Best regards,"
    if paras and (paras[0] == greeting or (paras[0].startswith("Dear ") and len(paras[0]) < 60)):
        paras = paras[1:]
    closers = {sign_off.lower(), name.lower(), f"{sign_off}\n{name}".lower(), f"{sign_off} {name}".lower()}
    while paras and paras[-1].strip().lower() in closers:
        paras = paras[:-1]
    return {"greeting": greeting, "paragraphs": paras, "sign_off": sign_off, "lead": s(data.get("lead"))}


# ------------------------------------------------------------------ one job

def tailor_job(conn: sqlite3.Connection, job, master: dict, renderer: Renderer) -> Path:
    job_id = int(job["id"])
    cfg = config.settings()
    t = cfg.section("tailoring")
    model = t.get("model") or "sonnet"
    max_pages = int(t.get("max_pages", 1) or 1)
    paper = paper_format()
    claims = load_claims()
    mvals = master_values(master)
    score_json = json.loads(job["score_json"]) if _row(job, "score_json") else {}
    jd = clean_jd(_row(job, "description"), JD_LIMIT_DRAFT)
    jd_short = clean_jd(_row(job, "description"), JD_LIMIT_OTHER)
    budget = _Budget(MAX_CALLS)
    out = _prepare_dir(job_id)
    report: dict = {"job_id": job_id, "repairs": [], "violations": [], "stripped": [], "warnings": []}

    # a. draft (+ one retry if locked facts can't be repaired)
    draft = _draft(job, jd, master, claims, score_json, model, max_pages, budget)
    tailored, repairs, bad = enforce_locked(from_llm(draft["resume"]), master)
    if bad:
        report["violations"] += bad
        draft = _draft(job, jd, master, claims, score_json, model, max_pages, budget, feedback=bad)
        tailored, repairs, bad = enforce_locked(from_llm(draft["resume"]), master)
        if bad:
            raise TailorFailed("locked facts changed after retry: " + "; ".join(bad))
    report["repairs"] += repairs
    report["repairs"] += _restore_recent_roles(tailored, master)
    tailored, flags = polish_resume(tailored)

    # b. reviewer pass
    if t.get("review", True):
        review = _review(job, jd_short, master, tailored, claims, flags, score_json, model, budget)
        tailored, applied, skipped = apply_edits(tailored, review.get("edits") or [])
        tailored, repairs, bad = enforce_locked(tailored, master)
        if bad:
            raise TailorFailed("review broke locked facts: " + "; ".join(bad))
        report["repairs"] += repairs
        tailored, flags = polish_resume(tailored)
        report["review"] = {"approved": bool(review.get("approved")), "notes": s(review.get("notes")),
                            "applied": applied, "skipped": skipped}
    report["style_flags"] = flags

    # c. claims: nothing from `rejected` ships
    tailored, notes = strip_rejected_resume(tailored, mvals, claims)
    report["stripped"] += notes

    # d. render and fit the page budget
    fit = fit_resume(renderer, tailored, out / "resume.pdf", max_pages, paper, draft.get("cut_order") or [])
    report["fit"] = {"pages": fit.pages, "style_level": fit.style_level, "dropped": fit.dropped, "log": fit.log}
    if not fit.ok:
        raise TailorFailed(f"resume does not fit on {max_pages} page(s) after dropping {len(fit.dropped)} bullets")
    tailored = fit.resume
    final_violations = validate_locked(tailored, master)
    if final_violations:  # cannot happen after enforce_locked; never ship if it does
        raise TailorFailed("locked facts: " + "; ".join(final_violations))

    # e/f. cover letter and answers
    why, pitch = fix_style(s(draft.get("why_company"))), fix_style(s(draft.get("pitch")))
    letter = None
    if t.get("cover_letter", True):
        profile = cfg.profile
        sample, recent = _writing_sample(profile), _recent_letters(job_id)
        raw = _cover(job, jd_short, tailored, claims, sample, recent, model, budget)
        letter = _clean_letter(raw, tailored["basics"].get("name", ""))
        words = word_count(" ".join(letter["paragraphs"]))
        if not (130 <= words <= 280) and budget.left > 0:
            raw = _cover(job, jd_short, tailored, claims, sample, recent, model, budget,
                         feedback=f"the body had {words} words; it must be 150-250.")
            letter = _clean_letter(raw, tailored["basics"].get("name", ""))
            words = word_count(" ".join(letter["paragraphs"]))
        if not (150 <= words <= 250):
            report["warnings"].append(f"cover letter body is {words} words")
        why = fix_style(s(raw.get("why_company"))) or why
        pitch = fix_style(s(raw.get("pitch"))) or pitch

    body = "\n\n".join(letter["paragraphs"]) if letter else ""
    if letter:
        body, notes = strip_rejected_prose(body, "cover_letter", mvals, claims)
        report["stripped"] += notes
        letter["paragraphs"] = [p for p in body.split("\n\n") if p.strip()]
    why, notes1 = strip_rejected_prose(why, "answers", mvals, claims)
    pitch, notes2 = strip_rejected_prose(pitch, "answers", mvals, claims)
    report["stripped"] += notes1 + notes2

    # claims: record new figures as pending
    # Figures quoted from the posting ("$40B a year", "20,000 customers") describe the company, not the candidate:
    # they are not claims in letters/answers. Resume bullets still count them, so a JD number can't slip into one.
    jd_vals = {f.key for f in extract_figures(_row(job, "description") or "")}
    prose = [(body, "cover_letter", "Cover letter"), (why, "answers", "Application answers"),
             (pitch, "answers", "Application answers")]
    uses = classify(resume_texts(tailored), mvals, claims) + classify(prose, mvals | jd_vals, claims)
    report["figures"] = [{"figure": u.figure.text, "status": u.status, "context": u.context} for u in uses]

    # write outputs (meta.json last)
    name = tailored["basics"].get("name", "")
    resume_txt = resume_text(tailored)
    _write_atomic(out / "resume.json", json.dumps(tailored | {"skills_order": list(tailored["skills"])},
                                                  indent=2, ensure_ascii=False))
    _write_atomic(out / "resume.txt", resume_txt)
    cover_pdf = cover_text = None
    if letter:
        cover_text = _letter_text(letter, name)
        _write_atomic(out / "cover_letter.txt", cover_text)
        pages = render_cover(renderer, letter, tailored["basics"], out / "cover_letter.pdf", paper,
                             s(_row(job, "company")), s(_row(job, "title")))
        if pages > 1:
            report["warnings"].append(f"cover letter is {pages} pages")
        cover_pdf = str((out / "cover_letter.pdf").resolve())
        report["cover"] = {"lead": letter.get("lead", ""), "words": word_count(body)}
    report["new_claims"] = record_uses(uses, job_id)  # only once the documents exist
    report["calls"] = budget.used
    report["analysis"] = draft.get("analysis") or {}
    _write_atomic(out / "analysis.json", json.dumps(report, indent=2, ensure_ascii=False, default=str))

    highlights = [fix_style(s(h)) for h in draft.get("highlights") or [] if s(h)][:5]
    for r in (score_json.get("requirements") or []):
        if len(highlights) >= 3:
            break
        if r.get("verdict") == "strong" and r.get("evidence"):
            highlights.append(f"{r.get('requirement')}: {r.get('evidence')}")
    keywords = [s(k) for k in (draft.get("analysis") or {}).get("keywords") or [] if s(k)]
    meta = {
        "job_id": job_id,
        "resume_pdf": str((out / "resume.pdf").resolve()),
        "cover_letter_pdf": cover_pdf,
        "cover_letter_text": cover_text,
        "resume_text": resume_txt,
        "why_company": why,
        "pitch": pitch,
        "highlights": highlights,
        "keywords": keywords,
        "claims_used": claims_used(uses),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _write_atomic(out / "meta.json", json.dumps(meta, indent=2, ensure_ascii=False))
    return out


# ------------------------------------------------------------------ holding jobs for claim review

HOLD_STATUS = "awaiting_claims"


def hold_unapproved_claims() -> bool:
    """tailoring.hold_unapproved_claims: don't send documents that contain a number you have not approved."""
    return bool(config.settings().section("tailoring").get("hold_unapproved_claims", False))


def shipped_claim_uses(job, master: dict, claims: dict, out: Path) -> list:
    """Classify every figure in the documents written to `out` against the current claims.yaml, the same way
    tailor_job does before it records them."""
    from .resume import normalize_resume

    tailored = normalize_resume(json.loads((out / "resume.json").read_text()))
    meta = json.loads((out / "meta.json").read_text())
    body = ""
    cover = out / "cover_letter.txt"
    if cover.exists():
        paras = [p for p in cover.read_text().split("\n\n") if p.strip()]
        body = "\n\n".join(paras[1:-1] if len(paras) > 2 else paras)  # greeting and sign-off carry no figures
    mvals = master_values(master)
    jd_vals = {f.key for f in extract_figures(_row(job, "description") or "")}
    prose = [(body, "cover_letter", "Cover letter"), (s(meta.get("why_company")), "answers", "Application answers"),
             (s(meta.get("pitch")), "answers", "Application answers")]
    return classify(resume_texts(tailored), mvals, claims) + classify(prose, mvals | jd_vals, claims)


def _unapproved(uses: list) -> list[str]:
    out = []
    for u in uses:
        if u.status in ("new", "pending") and u.figure.text not in out:
            out.append(u.figure.text)
    return out


def _hold(conn: sqlite3.Connection, job, figures: list[str], out: Path) -> None:
    reason = f"{len(figures)} number(s) you have not approved: {', '.join(figures)[:200]}"
    db.set_status(conn, job["id"], HOLD_STATUS, reason, tailored_dir=str(out), tailored_at=db.now_ms())
    db.add_needs_user(conn, job["id"], "claims_review",
                      f"Approve or reject the new numbers ({', '.join(figures)[:200]}) with `ap claims review`; "
                      "the application waits until then.")
    db.log_event(conn, "held_for_claims", reason, job["id"])


def release_held_jobs(conn: sqlite3.Connection) -> dict:
    """Re-check jobs waiting for claim review. All numbers approved -> back to the apply queue (tailored). A number
    rejected -> tailored again (status matched), so the rejected figure is stripped. Still pending -> keep waiting,
    unless tailoring.hold_unapproved_claims has been turned off since: then pending numbers ship, as without the hold.
    Never raises: it runs first in every pipeline cycle, and one unreadable job must not stop scoring and tailoring."""
    stats = {"released": 0, "retailor": 0, "waiting": 0}
    held = conn.execute("SELECT * FROM jobs WHERE status=?", (HOLD_STATUS,)).fetchall()
    if not held:
        return stats
    try:
        master = load_master()
        claims = load_claims()
    except Exception as e:  # claims.yaml mid-edit or broken: try again next cycle
        db.log_event(conn, "claims_release_error", f"{type(e).__name__}: {e}"[:300])
        stats["waiting"] = len(held)
        return stats
    if master is None:
        return stats
    hold = hold_unapproved_claims()
    for job in held:
        out = Path(_row(job, "tailored_dir") or "")
        try:
            uses = shipped_claim_uses(job, master, claims, out)
        except Exception as e:  # documents missing or unreadable: tailor again rather than guess
            db.set_status(conn, job["id"], "matched", f"tailored documents unreadable ({type(e).__name__}); "
                                                      "tailoring again")
            stats["retailor"] += 1
            continue
        if any(u.status == "rejected" for u in uses):
            new_status, reason, key = "matched", "a number was rejected; tailoring again", "retailor"
        elif any(u.status == "new" for u in uses):
            # no longer pending but not approved as written (approved with edited wording, or removed from
            # claims.yaml by hand): tailor again so the documents use the approved figure
            new_status, reason, key = "matched", "a number was changed in review; tailoring again", "retailor"
        elif _unapproved(uses) and hold:
            stats["waiting"] += 1
            continue
        elif _unapproved(uses):
            new_status, reason, key = "tailored", "claims hold turned off; sending as tailored", "released"
        else:
            new_status, reason, key = "tailored", "all numbers approved", "released"
        db.set_status(conn, job["id"], new_status, reason)
        for item in conn.execute("SELECT id FROM needs_user WHERE job_id=? AND kind='claims_review' "
                                 "AND resolved_at IS NULL", (job["id"],)).fetchall():
            db.resolve_needs_user(conn, item["id"], reason)
        db.log_event(conn, "claims_" + key, reason, job["id"])
        stats[key] += 1
    return stats


# ------------------------------------------------------------------ batch

def tailor_matched(conn: sqlite3.Connection, limit: int = 5, job_id: int | None = None,
                   hold: bool | None = None) -> dict:
    """Tailor matched jobs (or one job by id). `hold` overrides tailoring.hold_unapproved_claims for this call:
    `ap add --dry-run` passes False, since a dry run sends nothing and has nothing to hold back."""
    stats: dict = {"tailored": 0, "failed": 0, "jobs": []}
    master = load_master()
    if master is None:
        msg = "config/resume.yaml not found; run: ap init --resume path/to/resume.pdf"
        db.log_event(conn, "tailor_skipped", msg)
        return stats | {"error": msg}
    if job_id is not None:
        row = db.get_job(conn, job_id)
        if row is None:
            return stats | {"error": f"job {job_id} not found"}
        if row["status"] in db.TERMINAL_STATUSES or row["status"] == "applying":
            return stats | {"error": f"job {job_id} is {row['status']}; not re-tailoring it"}
        jobs = [row]
    else:
        # Best match first: tailoring is the expensive step, and fresh matches all clear the age window already.
        jobs = conn.execute(
            "SELECT * FROM jobs WHERE status='matched' ORDER BY score DESC, fresh_at DESC LIMIT ?", (limit,)
        ).fetchall()
    if not jobs:
        return stats
    with Renderer() as renderer:
        for job in jobs:
            try:
                out = tailor_job(conn, job, master, renderer)
            except (llm.UsageLimited, llm.NotLoggedIn):
                raise
            except RenderUnavailable as e:
                db.log_event(conn, "tailor_error", str(e)[:500], job["id"])
                stats["error"] = str(e)
                break
            except Exception as e:  # TailorFailed, LLMError, malformed output
                reason = f"{type(e).__name__}: {e}"[:500]
                db.set_status(conn, job["id"], "tailor_failed", reason)
                db.log_event(conn, "tailor_failed", reason, job["id"])
                stats["failed"] += 1
                continue
            if hold_unapproved_claims() if hold is None else hold:
                try:
                    figures = _unapproved(shipped_claim_uses(job, master, load_claims(), out))
                except Exception as e:  # can't check: don't let it through
                    figures = [f"(could not check: {type(e).__name__})"]
                if figures:
                    _hold(conn, job, figures, out)
                    stats.setdefault("held", []).append(job["id"])
                    continue
            db.set_status(conn, job["id"], "tailored", None, tailored_dir=str(out), tailored_at=db.now_ms())
            db.log_event(conn, "tailored", str(out), job["id"])
            stats["tailored"] += 1
            stats["jobs"].append(job["id"])
    return stats
