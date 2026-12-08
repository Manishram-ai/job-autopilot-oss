"""Answers for LinkedIn Easy Apply questions the bot's deterministic rules do not cover.

Order for every question:
  1. never_answer topic (config/answers.yaml)  -> NeverAnswer: skip the job, needs-you item
  2. EEO / demographic                          -> profile `eeo` value, default the decline option
  3. salary history (current/past pay)          -> blank, never invented
  4. answer bank, same question                 -> the bank answer
  5. Claude (`claude -p`, tools off, JSON schema) with profile + answer bank + resume summary,
     which can still flag a never_answer topic or salary history by meaning.

Pure functions here; the vendored bot calls them through modules/ai/connections.py.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .. import llm
from ..workauth import never_answer_topics

DECLINE_VALUES = {"", "decline", "declined", "prefer not to say", "prefer not to answer", "i prefer not to say",
                  "decline to answer", "decline to self identify", "decline to self-identify", "no answer"}

DECLINE_OPTION_RE = re.compile(
    r"\b(decline|declines|prefer not|rather not|choose not|do not wish|don't wish|dont wish|not wish|"
    r"do not want|don't want|not want|not to (?:say|answer|disclose|self[- ]identify|specify|respond)|"
    r"wish to not|i don't know|unspecified|not specified|no answer)\b",
    re.I,
)

# --------------------------------------------------------------------------- matching helpers

_STOP = {"a", "an", "and", "or", "the", "of", "to", "your", "you", "any", "about", "for", "in", "on", "with",
         "do", "does", "have", "has", "are", "is", "be", "level", "levels", "details", "detail", "info",
         "information", "question", "questions", "etc"}


def _norm(text: str | None) -> str:
    t = (text or "").lower().replace("’", "'")
    t = re.sub(r"[^a-z0-9'/+ ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _stem(word: str) -> str:
    for suffix in ("ations", "ation", "ions", "ion", "ings", "ing", "ies", "ied", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def _has_word(stem: str, words: list[str]) -> bool:
    return any(w.startswith(stem) for w in words)


SALARY_EXPECTATION_RE = re.compile(r"\b(expect\w*|desired?|target|looking for|requirement\w*|seeking|"
                                   r"willing to accept|minimum acceptable)\b", re.I)
SALARY_WORD = (r"(salary|salaries|compensation|ctc|pay|wage|wages|earnings|income|remuneration|"
               r"base salary|base pay|total cash)")
SALARY_HISTORY_RE = re.compile(
    rf"(\b(current|currently|present|previous|prior|past|last|most recent|existing|latest)\b[^?.]{{0,40}}?\b{SALARY_WORD}\b"
    rf"|\b{SALARY_WORD}\b[^?.]{{0,25}}?\b(history|currently|at present|in your (current|last|previous) (role|job|position))\b"
    r"|\bhow much (do|did) you (currently )?(make|earn|get paid)\b"
    r"|\bwhat do you (currently )?(make|earn)\b)",
    re.I,
)
_EXPECTATION_NEXT = re.compile(r"\s*(expect\w*|requirement\w*|target\w*|range|desired)\b", re.I)


def is_salary_history(question: str) -> bool:
    """Current or past compensation. Salary *expectations* are not salary history."""
    q = question or ""
    for m in SALARY_HISTORY_RE.finditer(q):
        # "current salary expectations" / "current expected salary" ask for a target.
        if SALARY_EXPECTATION_RE.search(m.group(0)) or _EXPECTATION_NEXT.match(q, m.end()):
            continue
        return True
    return False


# Topic families: a never_answer entry that mentions one of `triggers` also matches any
# question the family regex recognises ("convictions" -> "Have you ever been arrested?").
_FAMILIES: list[tuple[tuple[str, ...], Any]] = [
    (("criminal", "conviction", "convicted", "felony", "arrest", "misdemeanor", "misdemeanour"),
     re.compile(r"\b(criminal|convict\w*|felon\w*|misdemeano\w*|arrest\w*|offen[cs]es?|guilty|pending charges?)\b", re.I)),
    (("salary history", "current compensation", "compensation history", "current salary", "pay history",
      "previous salary", "past salary", "current pay", "current ctc"),
     is_salary_history),
    (("clearance", "polygraph"),
     re.compile(r"\b(clearance|polygraph|ts/sci|top secret|secret clearance)\b", re.I)),
    (("date of birth", "birth date", "birthday", "dob"),
     re.compile(r"\b(date of birth|birth ?date|dob|how old)\b", re.I)),
    (("social security", "ssn", "national id", "national insurance"),
     re.compile(r"\b(social security|ssn|national (id|identification|insurance) number)\b", re.I)),
    (("drug", "substance"),
     re.compile(r"\b(drug (test|screen\w*)|substance)\b", re.I)),
    (("disciplinary", "terminated", "fired", "dismissed"),
     re.compile(r"\b(terminat\w+|fired|dismissed|discharged|disciplinary|asked to resign)\b", re.I)),
    # requires_sponsorship_future: ask adds a sponsorship topic (autopilot.workauth); its wording never appears in
    # a real question, so match any sponsorship / visa question by family.
    (("sponsorship", "sponsor"),
     re.compile(r"\b(sponsor\w*|visa)\b", re.I)),
]


def _alternatives(topic: str) -> list[str]:
    parts = re.split(r"\s*(?:/|,|;|\bor\b)\s*", topic.lower())
    return [p.strip() for p in parts if p.strip()]


def never_answer_topic(question: str, never_answer: list[str] | None) -> str | None:
    """The never_answer entry this question is about, else None (deterministic pass)."""
    if not question or not never_answer:
        return None
    words = _norm(question).split()
    q_low = (question or "").lower()
    for topic in never_answer:
        topic_s = str(topic or "").strip()
        if not topic_s:
            continue
        topic_low = topic_s.lower()
        for phrase in _alternatives(topic_s):
            content = [_stem(w) for w in _norm(phrase).split() if w not in _STOP]
            if content and all(_has_word(c, words) for c in content):
                return topic_s
        for triggers, matcher in _FAMILIES:
            if any(re.search(rf"(?<![a-z]){re.escape(t)}", topic_low) for t in triggers):
                hit = matcher.search(q_low) if hasattr(matcher, "search") else matcher(q_low)
                if hit:
                    return topic_s
    return None


# --------------------------------------------------------------------------- EEO

_EEO_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("sexual_orientation", re.compile(r"sexual orientation|\blgbt|\bqueer\b|heterosexual|\bgay\b|lesbian|bisexual", re.I)),
    ("pronouns", re.compile(r"\bpronouns?\b", re.I)),
    ("veteran_status", re.compile(r"veteran|military (service|status|spouse)|armed forces|served in the (military|u\.?s\.? armed)", re.I)),
    ("disability_status", re.compile(r"disabilit|disabled|handicap", re.I)),
    ("race_ethnicity", re.compile(r"\brace\b(?!\s*conditions?)|\bracial\b|ethnicit|\bethnic\b", re.I)),
    ("hispanic_latino", re.compile(r"hispanic|latin[oax]\b|latine\b", re.I)),
    ("gender", re.compile(r"\bgender\b|\bsex\b|transgender|\bman or woman\b", re.I)),
]

# Technical questions that merely mention a protected topic ("accessibility for users with
# disabilities") are not self-identification questions.
_EEO_NOT_ABOUT_YOU = re.compile(r"accessib|a11y|\b(users|customers|people|patients|clients|students) with\b|wcag", re.I)


def eeo_category(question: str) -> str | None:
    """Which voluntary self-identification field a question asks about, else None."""
    q = question or ""
    if _EEO_NOT_ABOUT_YOU.search(q):
        return None
    for key, pattern in _EEO_PATTERNS:
        if pattern.search(q):
            return key
    return None


def is_decline(value: Any) -> bool:
    return value is None or _norm(str(value)) in DECLINE_VALUES


def decline_option(options: list[str]) -> str | None:
    for opt in options:
        if DECLINE_OPTION_RE.search(opt or ""):
            return opt
    return None


_NEG = re.compile(r"\b(no|not|never|don't|do not|am not|have not|haven't|none)\b", re.I)
_POS = re.compile(r"\b(yes|i am|i have|i identify|identify as)\b", re.I)


def match_option(value: str, options: list[str]) -> str | None:
    """The option carrying `value`: exact, then whole-word, then Yes/No polarity. Never a guess."""
    if not options or value is None:
        return None
    v = _norm(str(value))
    if not v:
        return None
    real = [o for o in options if o and _norm(o) not in ("select an option", "select", "")]
    for opt in real:
        if _norm(opt) == v:
            return opt
    if v in ("yes", "no"):
        want_neg = v == "no"
        for opt in real:
            if DECLINE_OPTION_RE.search(opt):
                continue
            o = _norm(opt)
            if o.startswith(v + " ") or o == v:
                return opt
        for opt in real:
            if DECLINE_OPTION_RE.search(opt):
                continue
            neg = bool(_NEG.search(opt))
            if neg == want_neg and (neg or _POS.search(opt)):
                return opt
        return None
    pattern = re.compile(rf"(?<![a-z0-9]){re.escape(v)}(?![a-z0-9])")
    hits = [opt for opt in real if pattern.search(_norm(opt))]
    if len(hits) == 1:
        return hits[0]
    # The option is a prefix/abbreviation of the value ("Asian" vs "Asian (Not Hispanic or Latino)").
    rev = [opt for opt in real if re.search(rf"(?<![a-z0-9]){re.escape(_norm(opt))}(?![a-z0-9])", v)]
    if len(rev) == 1:
        return rev[0]
    return hits[0] if hits else None


def eeo_answer(category: str, eeo: dict | None, options: list[str] | None) -> str:
    """Profile `eeo` value for this category mapped to an option; default = decline option.

    Returns "" when nothing honest can be picked (no decline option offered).
    Free-text EEO fields get the value itself, or "" when the value is a decline.
    """
    value = (eeo or {}).get(category)
    opts = [o for o in (options or []) if o]
    if not opts:
        return "" if is_decline(value) else str(value)
    if is_decline(value):
        return decline_option(opts) or ""
    return match_option(str(value), opts) or decline_option(opts) or ""


# --------------------------------------------------------------------------- answer bank

def bank_lookup(question: str, bank: list[dict] | None) -> str | None:
    """Exact (normalized) question match in config/answers.yaml. GENERATE entries return None."""
    q = _norm(question).rstrip("?").strip()
    if not q:
        return None
    for item in bank or []:
        if not isinstance(item, dict):
            continue
        bq = _norm(str(item.get("q", ""))).rstrip("?").strip()
        a = item.get("a")
        if bq and bq == q and a is not None and str(a).strip().upper() != "GENERATE":
            return str(a)
    return None


# --------------------------------------------------------------------------- context

def _ym(value: Any) -> tuple[int, int] | None:
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in ("present", "current", "now", "today", ""):
        t = date.today()
        return (t.year, t.month)
    m = re.match(r"(\d{4})(?:[-/.](\d{1,2}))?", s)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 1))


def years_of_experience(resume: dict | None) -> int | None:
    """Total years across experience entries, overlaps merged. None when no dates."""
    spans = []
    for job in (resume or {}).get("experience") or []:
        start, end = _ym(job.get("start")), _ym(job.get("end") or "present")
        if start and end:
            a, b = start[0] * 12 + start[1], end[0] * 12 + end[1]
            if b >= a:
                spans.append((a, b))
    if not spans:
        return None
    spans.sort()
    months, cur_a, cur_b = 0, spans[0][0], spans[0][1]
    for a, b in spans[1:]:
        if a <= cur_b:
            cur_b = max(cur_b, b)
        else:
            months += cur_b - cur_a
            cur_a, cur_b = a, b
    months += cur_b - cur_a
    return months // 12


def resume_summary(resume: dict | None, max_chars: int = 3000) -> str:
    """Compact plain-text resume for prompts."""
    r = resume or {}
    basics = r.get("basics") or {}
    lines = []
    head = " | ".join(str(x) for x in (basics.get("name"), basics.get("headline"), basics.get("location")) if x)
    if head:
        lines.append(head)
    yrs = years_of_experience(r)
    if yrs is not None:
        lines.append(f"Total professional experience: about {yrs} years")
    if r.get("summary"):
        lines.append("Summary: " + " ".join(str(r["summary"]).split()))
    exp = r.get("experience") or []
    if exp:
        lines.append("Experience:")
        for job in exp:
            when = f"{job.get('start', '?')} to {job.get('end') or 'present'}"
            lines.append(f"- {job.get('title', '')}, {job.get('company', '')} ({when}"
                         + (f", {job['location']}" if job.get("location") else "") + ")")
            for b in (job.get("bullets") or [])[:3]:
                lines.append(f"  * {' '.join(str(b).split())}")
    for p in r.get("projects") or []:
        tech = ", ".join(p.get("tech") or [])
        first = " ".join(str((p.get("bullets") or [""])[0]).split())
        lines.append(f"Project: {p.get('name', '')}" + (f" [{tech}]" if tech else "") + (f": {first}" if first else ""))
    for e in r.get("education") or []:
        lines.append(f"Education: {e.get('degree', '')} {e.get('field', '')}, {e.get('school', '')}"
                     + (f" ({e.get('end')})" if e.get("end") else ""))
    skills = r.get("skills") or {}
    if isinstance(skills, dict):
        for k, v in skills.items():
            if v:
                lines.append(f"Skills ({k}): " + ", ".join(str(x) for x in v))
    elif isinstance(skills, list) and skills:
        lines.append("Skills: " + ", ".join(str(x) for x in skills))
    for key in ("certifications", "awards"):
        items = r.get(key) or []
        if items:
            lines.append(f"{key.title()}: " + "; ".join(
                str(i.get("name") if isinstance(i, dict) else i) for i in items))
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[: max_chars - 15].rstrip() + "\n[truncated]"


def build_context(profile: dict, answers: dict, resume: dict, model: str = "sonnet") -> dict:
    """Everything the answer functions need, JSON-serialisable (goes into the bot config)."""
    profile = profile or {}
    answers = answers or {}
    bank = [{"q": str(i.get("q", "")), "a": "" if i.get("a") is None else str(i.get("a"))}
            for i in (answers.get("answers") or []) if isinstance(i, dict) and i.get("q")]
    return {
        "model": model or "sonnet",
        "profile": {
            "personal": profile.get("personal") or {},
            "work_authorization": profile.get("work_authorization") or {},
            "preferences": profile.get("preferences") or {},
        },
        "eeo": profile.get("eeo") or {},
        "answers": bank,
        "never_answer": [str(t) for t in never_answer_topics(profile, answers.get("never_answer") or [])
                         if str(t or "").strip()],
        "resume_summary": resume_summary(resume),
    }


# --------------------------------------------------------------------------- the decision

class NeverAnswer(Exception):
    """The question is on the never_answer list: skip the job and ask the user."""

    def __init__(self, question: str, topic: str):
        super().__init__(f'"{question}" is a never_answer topic ({topic})')
        self.question = question
        self.topic = topic


@dataclass
class Answer:
    text: str
    source: str              # eeo | salary_history | answers_bank | ai | none
    detail: str = ""
    logged: bool = field(default=False, compare=False)


def precheck(ctx: dict, question: str, options: list[str] | None = None) -> Answer | None:
    """Deterministic decisions that must win over every other rule. Raises NeverAnswer."""
    topic = never_answer_topic(question, ctx.get("never_answer"))
    if topic:
        raise NeverAnswer(question, topic)
    cat = eeo_category(question)
    if cat:
        return Answer(eeo_answer(cat, ctx.get("eeo"), options), "eeo", cat)
    if is_salary_history(question):
        return Answer("", "salary_history")
    return None


ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "source": {"type": "string", "enum": ["answers_bank", "profile", "resume", "generated", "unknown"]},
        "never_answer_topic": {"type": "string", "description": "the matching never-answer topic, or empty"},
        "salary_history": {"type": "boolean"},
    },
    "required": ["answer", "source", "never_answer_topic", "salary_history"],
    "additionalProperties": False,
}

SYSTEM = ("You fill in exactly one field of a job application for the applicant described in the prompt. "
          "You only use the facts given. You reply with the JSON object the schema asks for and nothing else.")

RULES = """Rules:
1. If the question is about any NEVER-ANSWER topic (judge by meaning), set never_answer_topic to that topic copied exactly, and answer "".
2. If it asks about current or past pay (salary history, current compensation/CTC), set salary_history true and answer "". Never invent pay figures. For expected/desired salary use profile.preferences.desired_salary; if that is empty answer "".
3. Use, in order: the ANSWER BANK (same meaning counts; "GENERATE" means write a short tailored answer yourself), the PROFILE, the RESUME.
4. Never invent employers, titles, dates, degrees, certifications, licenses, clearances, citizenship or numbers the resume does not support.
5. "How many years of X": an integer only, conservative, from the resume dates where X is used; 0 if the resume shows no X.
6. Yes/No: "Yes" only when the profile or resume supports it.
7. Demographic / EEO questions: use profile eeo; "Decline" or empty means the decline / prefer-not-to-say choice.
8. If you cannot answer truthfully from the information given, answer "" with source "unknown".
9. Field type text: one short line. textarea: plain first-person prose, at most 600 characters. number: digits only.
10. When OPTIONS are listed, the answer must be copied exactly from OPTIONS."""


def _prompt(ctx: dict, question: str, qtype: str, options: list[str] | None, job: dict | None,
            job_description: str | None) -> str:
    job = job or {}
    jd = " ".join((job_description or "").split())[:6000]
    parts = [
        "PROFILE (JSON):\n" + json.dumps({**(ctx.get("profile") or {}), "eeo": ctx.get("eeo") or {}}, ensure_ascii=False),
        "ANSWER BANK (JSON):\n" + json.dumps(ctx.get("answers") or [], ensure_ascii=False),
        "NEVER-ANSWER TOPICS (JSON):\n" + json.dumps(ctx.get("never_answer") or [], ensure_ascii=False),
        "RESUME SUMMARY:\n" + (ctx.get("resume_summary") or "(none)"),
    ]
    if job.get("title") or job.get("company"):
        parts.append(f"JOB: {job.get('title', '')} at {job.get('company', '')}")
    if jd and jd != "Unknown":
        parts.append("JOB DESCRIPTION (truncated):\n" + jd)
    parts.append(f"QUESTION: {question}")
    parts.append(f"FIELD TYPE: {qtype}")
    if options:
        parts.append("OPTIONS (JSON):\n" + json.dumps(options, ensure_ascii=False))
    parts.append(RULES)
    return "\n\n".join(parts)


def _clean_options(options: list[str] | None) -> list[str]:
    return [o for o in (options or []) if o and _norm(o) not in ("select an option", "select")]


def ask_claude(ctx: dict, question: str, qtype: str = "text", options: list[str] | None = None,
               job: dict | None = None, job_description: str | None = None) -> Answer:
    """One `claude -p` call (tools disabled, JSON schema). Raises NeverAnswer / llm errors."""
    opts = _clean_options(options)
    res = llm.run_claude(
        _prompt(ctx, question, qtype, opts, job, job_description),
        schema=ANSWER_SCHEMA,
        model=ctx.get("model") or "sonnet",
        system=SYSTEM,
        tools=None,
        timeout=180,
    )
    data = res.data if isinstance(res.data, dict) else {}
    topic = str(data.get("never_answer_topic") or "").strip()
    if topic:
        known = {str(t).lower(): str(t) for t in ctx.get("never_answer") or []}
        if topic.lower() in known:
            raise NeverAnswer(question, known[topic.lower()])
    if data.get("salary_history"):
        return Answer("", "salary_history", "flagged by Claude")
    text = str(data.get("answer") or "").strip()
    if opts:
        text = match_option(text, opts) or ""
    elif qtype == "textarea":
        text = text[:1500]
    else:
        text = " ".join(text.split())[:300]
    return Answer(text, "ai", str(data.get("source") or ""))


def answer(ctx: dict, question: str, qtype: str = "text", options: list[str] | None = None,
           job: dict | None = None, job_description: str | None = None) -> Answer:
    """Full decision for one question (precheck, answer bank, then Claude)."""
    pre = precheck(ctx, question, options)
    if pre is not None:
        return pre
    bank = bank_lookup(question, ctx.get("answers"))
    if bank is not None:
        opts = _clean_options(options)
        if not opts:
            return Answer(bank, "answers_bank")
        hit = match_option(bank, opts)
        if hit:
            return Answer(hit, "answers_bank")
    return ask_claude(ctx, question, qtype, options, job, job_description)


SKILLS_SCHEMA = {
    "type": "object",
    "properties": {k: {"type": "array", "items": {"type": "string"}}
                   for k in ("tech_stack", "technical_skills", "other_skills", "required_skills", "nice_to_have")},
    "required": ["tech_stack", "technical_skills", "other_skills", "required_skills", "nice_to_have"],
    "additionalProperties": False,
}


def extract_skills(ctx: dict, job_description: str) -> dict:
    prompt = ("Extract the skills this job description mentions into five lists: tech_stack (languages, "
              "frameworks, databases, tools), technical_skills (e.g. system design), other_skills (soft skills), "
              "required_skills (explicitly required), nice_to_have (preferred).\n\nJOB DESCRIPTION:\n"
              + " ".join((job_description or "").split())[:8000])
    res = llm.run_claude(prompt, schema=SKILLS_SCHEMA, model=ctx.get("model") or "sonnet", tools=None, timeout=180)
    return res.data if isinstance(res.data, dict) else {}
