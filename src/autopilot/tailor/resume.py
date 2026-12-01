"""Resume data helpers: normalization, the LLM-facing JSON shape, plain text, dates.

The master resume lives in config/resume.yaml (see config/resume.example.yaml). `skills` there is a
mapping {category: [items]}; the LLM-facing shape uses a list of {category, items} instead so the
JSON schema has no free-form keys and the model can order categories.
"""

from __future__ import annotations

import copy
import re
from datetime import date, datetime
from typing import Any

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def s(value: Any) -> str:
    """A field value as a stripped string (YAML may hand us ints or dates)."""
    if value is None:
        return ""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value).strip()


def _str_list(values: Any) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    return [s(v) for v in values if s(v)]


def _named(entry: Any) -> dict:
    """Certifications, awards and publications may be plain strings or mappings."""
    if isinstance(entry, dict):
        out = {k: (s(v) if not isinstance(v, (list, dict)) else v) for k, v in entry.items()}
        out.setdefault("name", s(entry.get("title")))
        return out
    return {"name": s(entry)}


def _skills_dict(skills: Any) -> dict[str, list[str]]:
    if not skills:
        return {}
    if isinstance(skills, dict):
        return {s(k): _str_list(v) for k, v in skills.items() if _str_list(v)}
    out: dict[str, list[str]] = {}
    for group in skills:
        if isinstance(group, dict):
            cat = s(group.get("category") or group.get("name") or "skills")
            items = _str_list(group.get("items"))
            if items:
                out.setdefault(cat, []).extend(items)
        elif s(group):
            out.setdefault("skills", []).append(s(group))
    return out


def normalize_resume(data: dict | None) -> dict:
    """Return a clean copy in resume.yaml shape. Unknown keys inside entries are kept."""
    d = copy.deepcopy(data or {})
    b = d.get("basics") or {}
    basics = {k: s(v) for k, v in b.items() if not isinstance(v, (list, dict))}
    basics.update(
        name=s(b.get("name")), headline=s(b.get("headline")), email=s(b.get("email")),
        phone=s(b.get("phone")), location=s(b.get("location")), links=_str_list(b.get("links")),
    )

    experience = []
    for e in d.get("experience") or []:
        e = dict(e or {})
        e.update({k: s(e.get(k)) for k in ("company", "title", "location", "start", "end")})
        e["bullets"] = _str_list(e.get("bullets"))
        experience.append(e)

    projects = []
    for p in d.get("projects") or []:
        p = dict(p or {})
        p.update(name=s(p.get("name")), link=s(p.get("link")), tech=_str_list(p.get("tech")),
                 bullets=_str_list(p.get("bullets")))
        projects.append(p)

    education = []
    for e in d.get("education") or []:
        e = dict(e or {})
        e.update({k: s(e.get(k)) for k in ("school", "degree", "field", "start", "end")})
        if "details" in e:
            e["details"] = s(e.get("details"))
        education.append(e)

    return {
        "basics": basics,
        "summary": re.sub(r"\s+", " ", s(d.get("summary"))),
        "experience": experience,
        "projects": projects,
        "education": education,
        "skills": _skills_dict(d.get("skills")),
        "certifications": [_named(c) for c in d.get("certifications") or [] if c],
        "awards": [_named(a) for a in d.get("awards") or [] if a],
        "publications": [_named(p) for p in d.get("publications") or [] if p],
    }


def to_llm(resume: dict) -> dict:
    """resume.yaml shape -> the JSON shape the prompts and schemas use."""
    r = normalize_resume(resume)
    b = r["basics"]
    return {
        "basics": {k: b.get(k, "") for k in ("name", "headline", "email", "phone", "location")} | {"links": b["links"]},
        "summary": r["summary"],
        "experience": [
            {k: e.get(k, "") for k in ("company", "title", "location", "start", "end")} | {"bullets": e["bullets"]}
            for e in r["experience"]
        ],
        "projects": [
            {"name": p["name"], "link": p["link"], "tech": p["tech"], "bullets": p["bullets"]} for p in r["projects"]
        ],
        "education": [
            {k: e.get(k, "") for k in ("school", "degree", "field", "start", "end", "details")} for e in r["education"]
        ],
        "skills": [{"category": k, "items": v} for k, v in r["skills"].items()],
        "certifications": [{k: c.get(k, "") for k in ("name", "issuer", "date")} for c in r["certifications"]],
        "awards": [{k: a.get(k, "") for k in ("name", "issuer", "date")} for a in r["awards"]],
        "publications": [{k: p.get(k, "") for k in ("name", "issuer", "date")} for p in r["publications"]],
    }


def from_llm(obj: dict) -> dict:
    """LLM JSON shape -> resume.yaml shape (skills back to a mapping, empty optionals dropped)."""
    r = normalize_resume(obj)
    for e in r["education"]:
        if not e.get("details"):
            e.pop("details", None)
    r["certifications"] = [_drop_empty(c) for c in r["certifications"] if c.get("name")]
    r["awards"] = [_drop_empty(a) for a in r["awards"] if a.get("name")]
    r["publications"] = [_drop_empty(p) for p in r["publications"] if p.get("name")]
    return r


def _drop_empty(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in ("", None, [])}


# ------------------------------------------------------------------ dates

def format_date(value: str) -> str:
    v = s(value)
    if not v:
        return ""
    if v.lower() in ("present", "current", "now"):
        return "Present"
    m = re.fullmatch(r"(\d{4})-(\d{1,2})(?:-\d{1,2})?", v)
    if m and 1 <= int(m.group(2)) <= 12:
        return f"{_MONTHS[int(m.group(2)) - 1]} {m.group(1)}"
    return v


def date_range(start: str, end: str) -> str:
    a, b = format_date(start), format_date(end)
    if a and b:
        return f"{a} - {b}"
    return a or b


def _parse_ym(value: str, is_end: bool) -> tuple[int, int] | None:
    v = s(value).lower()
    if v in ("present", "current", "now", ""):
        if not is_end:
            return None
        t = date.today()
        return t.year, t.month
    m = re.match(r"(\d{4})(?:-(\d{1,2}))?", v)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2) or (12 if is_end else 1))


def years_of_experience(resume: dict) -> float:
    """Total professional experience in years, overlapping roles counted once."""
    spans = []
    for e in normalize_resume(resume)["experience"]:
        a, b = _parse_ym(e["start"], False), _parse_ym(e["end"], True)
        if a and b:
            spans.append((a[0] * 12 + a[1] - 1, b[0] * 12 + b[1]))
    spans.sort()
    total, cur_a, cur_b = 0, None, None
    for a, b in spans:
        if cur_b is None or a > cur_b:
            if cur_b is not None:
                total += cur_b - cur_a
            cur_a, cur_b = a, b
        else:
            cur_b = max(cur_b, b)
    if cur_b is not None:
        total += cur_b - cur_a
    return round(total / 12, 1)


# ------------------------------------------------------------------ plain text

def _strip_scheme(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url).rstrip("/")


def contact_parts(basics: dict) -> list[str]:
    parts = [basics.get("location"), basics.get("email"), basics.get("phone")]
    parts += [_strip_scheme(link) for link in basics.get("links") or []]
    return [p for p in parts if p]


def skill_label(category: str) -> str:
    c = category.replace("_", " ").strip()
    return c[:1].upper() + c[1:] if c.islower() else c


def resume_text(resume: dict, compact: bool = False) -> str:
    """Plain-text resume. compact=True drops contact details (for prompts)."""
    r = normalize_resume(resume)
    b = r["basics"]
    out: list[str] = []
    if not compact:
        out += [b["name"], b["headline"], " | ".join(contact_parts(b))]
    else:
        out.append(f"{b['name']} - {b['headline']}".strip(" -"))
    out = [line for line in out if line]
    if r["summary"]:
        out += ["", "SUMMARY", r["summary"]]
    if r["experience"]:
        out += ["", "EXPERIENCE"]
        for e in r["experience"]:
            head = f"{e['title']}, {e['company']}"
            if e.get("location") and not compact:
                head += f" ({e['location']})"
            out.append(f"{head} | {date_range(e['start'], e['end'])}")
            out += [f"- {x}" for x in e["bullets"]]
    if r["projects"]:
        out += ["", "PROJECTS"]
        for p in r["projects"]:
            head = p["name"] + (f" ({', '.join(p['tech'])})" if p["tech"] else "")
            if p["link"] and not compact:
                head += f" | {_strip_scheme(p['link'])}"
            out.append(head)
            out += [f"- {x}" for x in p["bullets"]]
    if r["education"]:
        out += ["", "EDUCATION"]
        for e in r["education"]:
            deg = ", ".join(x for x in (e["degree"], e["field"]) if x)
            line = f"{deg}, {e['school']}" if deg else e["school"]
            dr = date_range(e["start"], e["end"])
            out.append(line + (f" | {dr}" if dr else ""))
            if e.get("details"):
                out.append(f"  {e['details']}")
    if r["skills"]:
        out += ["", "SKILLS"]
        out += [f"{skill_label(k)}: {', '.join(v)}" for k, v in r["skills"].items()]
    for key, title in (("publications", "PUBLICATIONS"), ("certifications", "CERTIFICATIONS"), ("awards", "AWARDS")):
        if r[key]:
            out += ["", title]
            for c in r[key]:
                extra = ", ".join(x for x in (c.get("issuer", ""), c.get("date", "")) if x)
                out.append(f"- {c['name']}" + (f" ({extra})" if extra else ""))
    return "\n".join(out).strip() + "\n"


def all_bullets(resume: dict) -> list[str]:
    r = resume
    return [b for e in r.get("experience", []) for b in e.get("bullets", [])] + [
        b for p in r.get("projects", []) for b in p.get("bullets", [])
    ]
