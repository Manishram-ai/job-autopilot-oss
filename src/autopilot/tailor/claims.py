"""Numbers policy: one consistent record of every figure the tailoring step ships.

config/claims.yaml has three lists: `approved`, `pending`, `rejected`. Each entry is a mapping
with at least `claim` (the sentence) and usually `figure`, `context` (employer or project),
`section`, `job_id`, `first_used`, `seen_in_jobs`.

After generation every figure in the tailored resume, cover letter and answers is classified:
  master    the value already appears in config/resume.yaml (any wording)
  approved  covered by an approved claim for the same employer/project (or a context-free one)
  rejected  matches a rejected claim: stripped before anything ships
  pending   already waiting for review: allowed to ship, job id recorded
  new       anything else: allowed to ship, appended to `pending`
"""

from __future__ import annotations

import fcntl
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Iterator

from .. import config
from ..db import norm
from .text import split_sentences

WILDCARD_SECTIONS = {"headline", "summary", "cover_letter", "answers"}

_FIG_RE = re.compile(
    r"(?<![\w.,/:$€£])"
    r"(?P<cur>[$€£])?\s?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?P<mag>\s?(?:mm|bn|k|m|b|million|billion|thousand)\b)?"
    r"(?P<pct>\s?(?:%|percent\b|pct\b))?"
    r"(?P<x>x\b)?"
    r"(?P<plus>\+)?",
    re.I,
)
_MAG = {"k": 1e3, "thousand": 1e3, "m": 1e6, "mm": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9}


@dataclass(frozen=True)
class Figure:
    text: str
    value: float
    kind: str  # "%", "x", "$" or "n"
    start: int
    end: int

    @property
    def key(self) -> tuple[float, str]:
        return (self.value, self.kind)


def extract_figures(text: str) -> list[Figure]:
    """Numbers, percentages, money and multipliers stated in `text`.

    Skipped: digits inside identifiers (S3, p99, EC2, K8s), ordinals, calendar years, 24/7, 1:1s.
    """
    out = []
    t = text or ""
    for m in _FIG_RE.finditer(t):
        num, start, end = m.group("num"), m.start(), m.end()
        tail = t[end:end + 3]
        if re.match(r"(st|nd|rd|th)\b", tail, re.I) or re.match(r":\d", tail):
            continue
        if num == "24" and tail.startswith("/7"):
            continue
        plain = not (m.group("cur") or m.group("mag") or m.group("pct") or m.group("x") or m.group("plus"))
        if plain and re.fullmatch(r"(19[5-9]\d|20[0-4]\d)", num):
            continue  # a year
        value = float(num.replace(",", ""))
        mag = (m.group("mag") or "").strip().lower()
        value *= _MAG.get(mag, 1)
        kind = "%" if m.group("pct") else "x" if m.group("x") else "$" if m.group("cur") else "n"
        if start > 0 and t[start - 1] in "~≈":
            start -= 1
        out.append(Figure(t[start:end].strip(), round(value, 4), kind, start, end))
    return out


def master_values(master: dict) -> set[tuple[float, str]]:
    from .resume import resume_text

    return {f.key for f in extract_figures(resume_text(master))}


# ------------------------------------------------------------------ claims.yaml

def claims_path():
    return config.config_file("claims")


def load_claims() -> dict:
    data = config.load_yaml(claims_path(), None)
    if data is None:
        data = config.load_yaml(config.CONFIG_DIR / "claims.example.yaml", {}) or {}
    out = {}
    for k in ("approved", "pending", "rejected"):
        out[k] = [e if isinstance(e, dict) else {"claim": str(e)} for e in (data.get(k) or [])]
    return out


def save_claims(data: dict) -> None:
    config.save_yaml(claims_path(), {k: data.get(k) or [] for k in ("approved", "pending", "rejected")})


@contextmanager
def claims_lock() -> Iterator[None]:
    with open(config.data_path("locks", "claims.lock"), "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _entry_keys(entry: dict) -> set[tuple[float, str]]:
    keys = {f.key for f in extract_figures(str(entry.get("claim") or ""))}
    keys |= {f.key for f in extract_figures(str(entry.get("figure") or ""))}
    return keys


def _ctx_ok(entry: dict, section: str, context: str) -> bool:
    if section in WILDCARD_SECTIONS or entry.get("section") in WILDCARD_SECTIONS:
        return True
    ectx = norm(str(entry.get("context") or ""))
    c = norm(context.removeprefix("Project: "))
    if not ectx or not c:
        return True
    return c in ectx or ectx in c


def _find(entries: list[dict], fig: Figure, section: str, context: str) -> dict | None:
    for e in entries:
        if fig.key in _entry_keys(e) and _ctx_ok(e, section, context):
            return e
    return None


# ------------------------------------------------------------------ classification

@dataclass
class Use:
    figure: Figure
    sentence: str
    section: str
    context: str
    status: str  # master | approved | pending | rejected | new
    entry: dict | None = field(default=None, repr=False)

    @property
    def claim_text(self) -> str:
        return str(self.entry.get("claim")) if self.entry and self.status in ("approved", "pending") else self.sentence


def _sentence_at(text: str, pos: int) -> str:
    offset = 0
    for sent in split_sentences(text):
        i = text.find(sent, offset)
        if i <= pos < i + len(sent) + 1:
            return sent
        offset = max(offset, i)
    return text.strip()


def classify(texts: list[tuple[str, str, str]], master_vals: set, claims: dict) -> list[Use]:
    """texts: (text, section, context). Returns one Use per figure, master figures included."""
    uses = []
    for text, section, context in texts:
        for fig in extract_figures(text):
            sentence = _sentence_at(text, fig.start)
            if fig.key in master_vals:
                uses.append(Use(fig, sentence, section, context, "master"))
                continue
            for status in ("approved", "rejected", "pending"):
                e = _find(claims[status], fig, section, context)
                if e is not None:
                    uses.append(Use(fig, sentence, section, context, status, e))
                    break
            else:
                uses.append(Use(fig, sentence, section, context, "new"))
    return uses


def resume_texts(resume: dict) -> list[tuple[str, str, str]]:
    out = [(resume["basics"].get("headline", ""), "headline", "Headline"), (resume.get("summary", ""), "summary", "Summary")]
    for e in resume.get("experience", []):
        out += [(b, "experience", e["company"]) for b in e.get("bullets", [])]
    for p in resume.get("projects", []):
        out += [(b, "project", f"Project: {p['name']}") for b in p.get("bullets", [])]
    return out


# ------------------------------------------------------------------ stripping rejected figures

_QUAL = r"(?:by|of|to|over|about|around|roughly|nearly|approximately|almost|more than|up to|under|below|at least)"
_UNIT_AFTER = r"(?:faster|slower|more|less|fewer|lower|higher|reduction|increase|improvement|growth|savings|decrease|drop|gain)"


def _tidy(text: str) -> str:
    t = re.sub(r"\(\s*\)", "", text)
    t = re.sub(r"\s+([,.;:])", r"\1", t)
    t = re.sub(r"([,;:])\s*([,.;:])", r"\2", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" ,;:")
    t = re.sub(rf"\s+{_QUAL}\s*$", "", t, flags=re.I)
    t = re.sub(rf"\s+{_QUAL}([.])$", r"\1", t, flags=re.I)
    return t.strip()


def strip_figure(text: str, fig: Figure) -> str | None:
    """Remove the phrase carrying `fig` from a bullet. None when too little would be left."""
    seps = [m for m in re.finditer(r",\s+|;\s+|\s+-\s+|\s+\(", text)]
    clause_start = 0
    for m in seps:
        if m.start() < fig.start:
            clause_start = m.start()
    if clause_start > 0:
        nxt = next((m.start() for m in seps if m.start() > fig.end), len(text))
        closing = text[nxt:] if nxt < len(text) else ("." if text.rstrip().endswith(".") else "")
        if text[clause_start:].lstrip().startswith("("):
            close = text.find(")", fig.end)
            nxt = close + 1 if close >= 0 else nxt
            closing = text[nxt:]
        out = text[:clause_start] + closing
    else:
        rx = re.compile(rf"(?:\s+{_QUAL})?\s*{re.escape(fig.text)}(?:\s+{_UNIT_AFTER}\b)?", re.I)
        m = rx.search(text, max(0, fig.start - 20))
        out = text[: m.start()] + " " + text[m.end():] if m else text.replace(fig.text, "", 1)
    out = _tidy(out)
    return out if len(out.split()) >= 4 else None


def strip_rejected_resume(resume: dict, master_vals: set, claims: dict) -> tuple[dict, list[str]]:
    """Remove every rejected figure from headline, summary and bullets. Returns (resume, notes)."""
    notes = []

    def clean(text: str, section: str, context: str, sentence_mode: bool) -> str | None:
        for _ in range(10):
            bad = [u for u in classify([(text, section, context)], master_vals, claims) if u.status == "rejected"]
            if not bad:
                return text
            u = bad[0]
            notes.append(f"{context}: removed rejected figure {u.figure.text!r}")
            if sentence_mode:
                text = " ".join(x for x in split_sentences(text) if x != u.sentence)
            else:
                text = strip_figure(text, u.figure)
            if not text:
                return None
        return text

    resume["basics"]["headline"] = clean(resume["basics"].get("headline", ""), "headline", "Headline", False) or ""
    resume["summary"] = clean(resume.get("summary", ""), "summary", "Summary", True) or ""
    for e in resume.get("experience", []):
        e["bullets"] = [b for b in (clean(b, "experience", e["company"], False) for b in e["bullets"]) if b]
    for p in resume.get("projects", []):
        p["bullets"] = [b for b in (clean(b, "project", f"Project: {p['name']}", False) for b in p["bullets"]) if b]
    return resume, notes


def strip_rejected_prose(text: str, section: str, master_vals: set, claims: dict) -> tuple[str, list[str]]:
    """Drop every sentence of a letter/answer that states a rejected figure. Paragraphs kept."""
    notes, paras = [], []
    for para in re.split(r"\n\s*\n", text or ""):
        kept = []
        for sent in split_sentences(para):
            bad = [u for u in classify([(sent, section, "")], master_vals, claims) if u.status == "rejected"]
            if bad:
                notes.append(f"{section}: removed sentence with rejected figure {bad[0].figure.text!r}")
            else:
                kept.append(sent)
        if kept:
            paras.append(" ".join(kept))
    return "\n\n".join(paras), notes


# ------------------------------------------------------------------ recording

def record_uses(uses: list[Use], job_id: int | None) -> list[dict]:
    """Append new figures to `pending` and note this job on existing pending ones. Returns new entries."""
    today = date.today().isoformat()
    added = []
    with claims_lock():
        data = load_claims()
        changed = False
        for u in uses:
            if u.status not in ("new", "pending"):
                continue
            existing = None
            for status in ("approved", "rejected", "pending"):
                existing = _find(data[status], u.figure, u.section, u.context)
                if existing is not None:
                    break
            if existing is not None:
                if job_id is not None and status == "pending":
                    seen = existing.setdefault("seen_in_jobs", [])
                    if job_id not in seen:
                        seen.append(job_id)
                        changed = True
                continue
            entry = {
                "claim": u.sentence,
                "figure": u.figure.text,
                "context": u.context,
                "section": u.section,
                "job_id": job_id,
                "first_used": today,
                "seen_in_jobs": [job_id] if job_id is not None else [],
            }
            data["pending"].append(entry)
            added.append(entry)
            changed = True
        if changed:
            save_claims(data)
    return added


def claims_used(uses: list[Use]) -> list[str]:
    out = []
    for u in uses:
        if u.status in ("approved", "pending", "new") and u.claim_text not in out:
            out.append(u.claim_text)
    return out


def claims_for_prompt(claims: dict, limit: int = 40) -> dict[str, list[str]]:
    def fmt(e: dict) -> str:
        ctx = f" [{e['context']}]" if e.get("context") else ""
        return f"{e.get('claim', '')}{ctx}"

    return {k: [fmt(e) for e in claims.get(k, [])[-limit:]] for k in ("approved", "pending", "rejected")}


# ------------------------------------------------------------------ interactive review

def _same(a: dict, b: dict) -> bool:
    return all(a.get(k) == b.get(k) for k in ("claim", "figure", "context", "first_used"))


def _move(entry: dict, to: str, new_claim: str | None = None) -> None:
    with claims_lock():
        data = load_claims()
        idx = next((i for i, e in enumerate(data["pending"]) if _same(e, entry)), None)
        if idx is None:
            return
        e = data["pending"].pop(idx)
        if new_claim:
            e["original_claim"] = e.get("claim")
            e["claim"] = new_claim
            figs = extract_figures(new_claim)
            e["figure"] = ", ".join(f.text for f in figs) if figs else e.get("figure")
        e["decided"] = date.today().isoformat()
        data[to].append(e)
        save_claims(data)


def review_claims() -> None:
    """Walk config/claims.yaml `pending`: approve / reject / edit wording / skip."""
    from rich.console import Console
    from rich.panel import Panel
    from rich.prompt import Prompt

    console = Console()
    pending = load_claims()["pending"]
    if not pending:
        console.print("No pending claims.")
        return
    console.print(f"{len(pending)} pending claim(s). Approved figures are reused in every later application; "
                  "rejected ones are never sent again.")
    for i, e in enumerate(pending, 1):
        jobs = ", ".join(str(j) for j in e.get("seen_in_jobs") or ([e["job_id"]] if e.get("job_id") else []))
        body = (f"[bold]{e.get('claim', '')}[/bold]\n\nfigure: {e.get('figure', '')}    context: {e.get('context', '')}"
                f"\nfirst used: {e.get('first_used', '')}    jobs: {jobs or '-'}")
        console.print(Panel(body, title=f"{i}/{len(pending)}"))
        choice = Prompt.ask("[a]pprove  [r]eject  [e]dit wording  [s]kip  [q]uit",
                            choices=["a", "r", "e", "s", "q"], default="s")
        if choice == "q":
            break
        if choice == "a":
            _move(e, "approved")
        elif choice == "r":
            _move(e, "rejected")
        elif choice == "e":
            new = Prompt.ask("New wording (keeps it consistent across applications)", default=e.get("claim", ""))
            if Prompt.ask("Approve the new wording?", choices=["y", "n"], default="y") == "y":
                _move(e, "approved", new_claim=new.strip())
    console.print("Saved config/claims.yaml.")
