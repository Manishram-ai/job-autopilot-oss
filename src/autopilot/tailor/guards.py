"""Deterministic guards on a tailored resume.

Locked facts (enforced here, not just requested in the prompt): company names, job titles,
employment dates, schools, degrees, fields of study, certifications. Every tailored experience
entry must equal a master entry on company+title+start+end; education on school+degree+field+
start+end; certifications, awards and publications must be master entries. Entries may be omitted.

`repair_locked` restores locked values from the master entry a tailored entry clearly came from.
Anything it cannot map back to the master (an invented employer, degree...) is returned as an
unrepairable violation so the caller can retry the model once or fail the job.
"""

from __future__ import annotations

import copy
from difflib import SequenceMatcher

from ..db import norm
from .resume import normalize_resume, s
from .text import fix_style, stock_phrases

EXP_LOCKED = ("company", "title", "start", "end")
EDU_LOCKED = ("school", "degree", "field", "start", "end")
NAMED_LOCKED = ("name", "issuer", "date")


def _key(entry: dict, fields: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(s(entry.get(f)) for f in fields)


def _sim(a: str, b: str) -> float:
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def _desc(entry: dict, fields: tuple[str, ...]) -> str:
    return " / ".join(repr(s(entry.get(f))) for f in fields)


# ------------------------------------------------------------------ validation

def validate_locked(tailored: dict, master: dict) -> list[str]:
    """Violations of the locked-fact policy. Empty list means the resume may ship."""
    t, m = normalize_resume(tailored), normalize_resume(master)
    out: list[str] = []

    def check(section: str, fields: tuple[str, ...], ordered: bool) -> None:
        index = {_key(e, fields): i for i, e in enumerate(m[section])}
        seen, order = set(), []
        for i, e in enumerate(t[section]):
            k = _key(e, fields)
            if k not in index:
                out.append(f"{section}[{i}] {_desc(e, fields)} matches no master entry "
                           f"({', '.join(fields)} are locked)")
            elif k in seen:
                out.append(f"{section}[{i}] duplicates another entry: {_desc(e, fields)}")
            else:
                order.append(index[k])
            seen.add(k)
        if ordered and order != sorted(order):
            out.append(f"{section} entries are not in master order")

    check("experience", EXP_LOCKED, ordered=True)
    check("education", EDU_LOCKED, ordered=False)

    for section in ("certifications", "awards", "publications"):
        allowed = {_key(c, NAMED_LOCKED) for c in m[section]}
        for i, c in enumerate(t[section]):
            if _key(c, NAMED_LOCKED) not in allowed:
                out.append(f"{section}[{i}] {c.get('name')!r} is not in the master resume (locked)")

    names = {p["name"] for p in m["projects"]}
    for i, p in enumerate(t["projects"]):
        if p["name"] not in names:
            out.append(f"projects[{i}] {p['name']!r} is not a master project")

    for f in ("name", "email", "phone"):
        if m["basics"].get(f) and t["basics"].get(f) != m["basics"][f]:
            out.append(f"basics.{f} changed")
    return out


# ------------------------------------------------------------------ repair

def _candidates(tail: list[dict], mast: list[dict], fields: tuple[str, ...]) -> list[tuple]:
    """(score, -distance, tailored_index, master_index) for plausible pairs, best first.

    A pair is plausible when the primary field (company / school) is nearly the same, or when it
    was renamed but every other locked field still matches.
    """
    primary, second = fields[0], fields[1]
    rest = fields[2:]
    cands = []
    for ti, te in enumerate(tail):
        for mi, me in enumerate(mast):
            psim = _sim(te.get(primary, ""), me.get(primary, ""))
            same_second = norm(te.get(second, "")) == norm(me.get(second, "")) and bool(norm(me.get(second, "")))
            same_rest = sum(s(te.get(f)).lower() == s(me.get(f)).lower() for f in rest)
            if psim >= 0.8 or (same_second and same_rest == len(rest)):
                score = (psim >= 0.8) * 4 + psim + same_second * 2 + same_rest
                cands.append((score, -abs(ti - mi), ti, mi))
    return sorted(cands, reverse=True)


def _match(tail: list[dict], mast: list[dict], fields: tuple[str, ...]) -> tuple[list[int | None], dict[int, int]]:
    """For each tailored entry, the master entry it came from (or None), one-to-one.

    Also returns {tailored_index: master_index} for entries that are a split-off duplicate of a
    master entry already taken by another tailored entry.
    """
    cands = _candidates(tail, mast, fields)
    result: list[int | None] = [None] * len(tail)
    used: set[int] = set()
    for _, _, ti, mi in cands:
        if result[ti] is None and mi not in used:
            result[ti] = mi
            used.add(mi)
    dupes: dict[int, int] = {}
    for _, _, ti, mi in cands:
        if result[ti] is None and ti not in dupes:
            dupes[ti] = mi
    return result, dupes


def repair_locked(tailored: dict, master: dict) -> tuple[dict, list[str], list[str]]:
    """Restore locked values from the master. Returns (resume, repairs_made, unrepairable)."""
    t, m = normalize_resume(tailored), normalize_resume(master)
    repairs: list[str] = []
    bad: list[str] = []

    # experience: keep the model's bullets, restore company/title/dates/location, master order
    exp = []
    matched, dupes = _match(t["experience"], m["experience"], EXP_LOCKED)
    for ti, mi in enumerate(matched):
        te = t["experience"][ti]
        if mi is None and ti in dupes:
            continue  # merged into its master role below
        if mi is None:
            bad.append(f"experience entry {_desc(te, EXP_LOCKED)} matches no master role; "
                       "employers, titles and dates must be copied from the master resume")
            continue
        me = m["experience"][mi]
        fixed = dict(te)
        for f in (*EXP_LOCKED, "location"):
            if s(te.get(f)) != me.get(f, "") and (f != "location" or te.get(f)):
                repairs.append(f"experience {me['company']}: {f} {te.get(f)!r} -> {me.get(f)!r}")
            fixed[f] = me.get(f, "")
        exp.append((mi, fixed))
    for ti, mi in dupes.items():
        target = next((e for i, e in exp if i == mi), None)
        if target is not None:
            target["bullets"] = target["bullets"] + [b for b in t["experience"][ti]["bullets"]
                                                     if b not in target["bullets"]]
            repairs.append(f"experience {m['experience'][mi]['company']}: merged a split entry back into one role")
    exp.sort(key=lambda x: x[0])
    t["experience"] = [e for _, e in exp]

    # education: fully locked, restore the master entry
    edu = []
    edu_matched, edu_dupes = _match(t["education"], m["education"], EDU_LOCKED)
    for ti, mi in enumerate(edu_matched):
        te = t["education"][ti]
        if mi is None and ti in edu_dupes:
            repairs.append(f"education: dropped duplicate entry {_desc(te, EDU_LOCKED)}")
            continue
        if mi is None:
            bad.append(f"education entry {_desc(te, EDU_LOCKED)} matches no master entry")
            continue
        me = m["education"][mi]
        if _key(te, EDU_LOCKED) != _key(me, EDU_LOCKED):
            repairs.append(f"education {me['school']}: restored {_desc(me, EDU_LOCKED)}")
        edu.append((mi, copy.deepcopy(me)))
    edu.sort(key=lambda x: x[0])
    t["education"] = [e for _, e in edu]

    # certifications / awards: keep only master entries; unknown ones are dropped
    for section in ("certifications", "awards", "publications"):
        kept = []
        for c in t[section]:
            best = max(m[section], key=lambda mc: _sim(c.get("name", ""), mc.get("name", "")), default=None)
            if best is not None and _sim(c.get("name", ""), best.get("name", "")) >= 0.85:
                if best not in kept:
                    kept.append(copy.deepcopy(best))
                if _key(c, NAMED_LOCKED) != _key(best, NAMED_LOCKED):
                    repairs.append(f"{section}: restored {best.get('name')!r}")
            else:
                repairs.append(f"{section}: dropped {c.get('name')!r} (not in master)")
        t[section] = kept

    # projects: name and link from master; invented projects dropped
    projects = []
    for p in t["projects"]:
        best = max(m["projects"], key=lambda mp: _sim(p["name"], mp["name"]), default=None)
        if best is not None and _sim(p["name"], best["name"]) >= 0.85:
            if p["name"] != best["name"]:
                repairs.append(f"project name {p['name']!r} -> {best['name']!r}")
            projects.append(p | {"name": best["name"], "link": best.get("link", "")})
        else:
            repairs.append(f"dropped project {p['name']!r} (not in master)")
    t["projects"] = projects

    # contact details always come from the master; the headline is the model's to set
    headline = t["basics"].get("headline") or m["basics"].get("headline", "")
    t["basics"] = copy.deepcopy(m["basics"]) | {"headline": headline}
    return t, repairs, bad


def enforce_locked(tailored: dict, master: dict) -> tuple[dict, list[str], list[str]]:
    """validate -> repair -> validate. Returns (resume, repairs, remaining_violations)."""
    if not validate_locked(tailored, master):
        return normalize_resume(tailored), [], []
    fixed, repairs, bad = repair_locked(tailored, master)
    if bad:
        return fixed, repairs, bad
    return fixed, repairs, validate_locked(fixed, master)


# ------------------------------------------------------------------ reviewer edits

def _text_fields(r: dict):
    """(kind, container, key) for every editable text field: headline, summary, bullets."""
    yield ("headline", r["basics"], "headline")
    yield ("summary", r, "summary")
    for e in r["experience"]:
        for i in range(len(e["bullets"])):
            yield ("bullet", e["bullets"], i)
    for p in r["projects"]:
        for i in range(len(p["bullets"])):
            yield ("bullet", p["bullets"], i)


def apply_edits(resume: dict, edits: list[dict]) -> tuple[dict, list[dict], list[dict]]:
    """Apply reviewer edits ({old, new}) to headline, summary, bullets and skill items only.

    Locked fields are never searched, so an edit cannot change them.
    """
    r = normalize_resume(resume)
    applied, skipped = [], []
    for ed in edits or []:
        old, new = s(ed.get("old")), s(ed.get("new"))
        if not old or old == new:
            skipped.append(ed)
            continue
        done = False
        for kind, container, key in _text_fields(r):
            cur = container[key]
            if cur is None:  # deleted by an earlier edit
                continue
            if cur == old or (cur.strip(" .") == old.strip(" .") and kind == "bullet"):
                container[key] = new if new or kind != "bullet" else None
                done = True
                break
        if not done:
            for kind, container, key in _text_fields(r):
                cur = container[key]
                if cur and old in cur:
                    container[key] = " ".join(cur.replace(old, new, 1).split())
                    done = True
                    break
        if not done:
            for items in r["skills"].values():
                if old in items:
                    if new:
                        items[items.index(old)] = new
                    else:
                        items.remove(old)
                    done = True
                    break
        if not done and len(old) > 30:
            best, best_ratio = None, 0.0
            for kind, container, key in _text_fields(r):
                if kind == "bullet" and container[key]:
                    ratio = SequenceMatcher(None, container[key], old).ratio()
                    if ratio > best_ratio:
                        best, best_ratio = (container, key), ratio
            if best and best_ratio >= 0.85:
                best[0][best[1]] = new or None
                done = True
        (applied if done else skipped).append(ed)
    for e in (*r["experience"], *r["projects"]):
        e["bullets"] = [b for b in e["bullets"] if b]
    return r, applied, skipped


# ------------------------------------------------------------------ style polish

def polish_resume(resume: dict) -> tuple[dict, list[str]]:
    """ASCII punctuation and safe word swaps everywhere the model wrote prose. Returns (resume, flags)."""
    r = normalize_resume(resume)
    r["basics"]["headline"] = fix_style(r["basics"]["headline"])
    r["summary"] = fix_style(r["summary"])
    for e in (*r["experience"], *r["projects"]):
        seen, bullets = set(), []
        for b in e["bullets"]:
            b = fix_style(b).lstrip("-*• ").strip()
            if b and b.lower() not in seen:
                seen.add(b.lower())
                bullets.append(b)
        e["bullets"] = bullets
    skills = {}
    for cat, items in r["skills"].items():
        out = []
        for it in items:
            it = fix_style(it)
            if it and it.lower() not in {x.lower() for x in out}:
                out.append(it)
        if out:
            skills[cat] = out
    r["skills"] = skills
    flags = sorted({p for text in [r["summary"], r["basics"]["headline"], *[b for e in (*r["experience"], *r["projects"]) for b in e["bullets"]]]
                    for p in stock_phrases(text)})
    return r, flags
