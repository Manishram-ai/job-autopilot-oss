"""JSON schemas passed to `claude -p --json-schema`.

Kept to plain JSON Schema (types, required, enum, additionalProperties) with no numeric or length
constraints; ranges such as score 0-100 are enforced in code.
"""

from __future__ import annotations


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required if required is not None else list(props),
            "additionalProperties": False}


STR = {"type": "string"}
STR_LIST = {"type": "array", "items": STR}

NAMED = _obj({"name": STR, "issuer": STR, "date": STR})

RESUME = _obj({
    "basics": _obj({"name": STR, "headline": STR, "email": STR, "phone": STR, "location": STR, "links": STR_LIST}),
    "summary": STR,
    "experience": {"type": "array", "items": _obj({
        "company": STR, "title": STR, "location": STR, "start": STR, "end": STR, "bullets": STR_LIST})},
    "projects": {"type": "array", "items": _obj({"name": STR, "link": STR, "tech": STR_LIST, "bullets": STR_LIST})},
    "education": {"type": "array", "items": _obj({
        "school": STR, "degree": STR, "field": STR, "start": STR, "end": STR, "details": STR})},
    "skills": {"type": "array", "items": _obj({"category": STR, "items": STR_LIST})},
    "certifications": {"type": "array", "items": NAMED},
    "awards": {"type": "array", "items": NAMED},
    "publications": {"type": "array", "items": NAMED},
})

IMPORTANCE = {"type": "string", "enum": ["critical", "high", "meaningful", "preferred"]}

SCORE = _obj({
    # Generation order matters: requirement/jd_signal/importance come from the posting before the
    # model looks at the resume (career-ops "two-pass rule").
    "requirements": {"type": "array", "items": _obj({
        "requirement": STR, "jd_signal": STR, "importance": IMPORTANCE, "evidence": STR,
        "verdict": {"type": "string", "enum": ["strong", "partial", "missing"]},
    })},
    "dealbreakers": {"type": "array", "items": _obj({
        "type": {"type": "string", "enum": ["sponsorship", "citizenship", "clearance", "location", "seniority",
                                           "years_experience", "other"]},
        "detail": STR,
        "hard": {"type": "boolean"},
    })},
    "score": {"type": "integer"},
    "rationale": STR,
})

DRAFT = _obj({
    "analysis": _obj({"keywords": STR_LIST, "positioning": STR}),
    "resume": RESUME,
    "cut_order": STR_LIST,
    "highlights": STR_LIST,
    "why_company": STR,
    "pitch": STR,
})

REVIEW = _obj({
    "approved": {"type": "boolean"},
    "edits": {"type": "array", "items": _obj({"old": STR, "new": STR, "reason": STR})},
    "notes": STR,
})

COVER = _obj({
    "greeting": STR,
    "paragraphs": STR_LIST,
    "sign_off": STR,
    "why_company": STR,
    "pitch": STR,
    "lead": STR,
})

IMPORT = RESUME
