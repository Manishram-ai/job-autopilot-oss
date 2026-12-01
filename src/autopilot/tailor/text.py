"""Text utilities: job-description cleanup, deterministic style fixes, sentences."""

from __future__ import annotations

import html
import re

# ------------------------------------------------------------------ job descriptions

_BOILERPLATE = re.compile(
    r"equal (employment )?opportunity|\beeo\b|affirmative action|without regard to|reasonable accommodation|"
    r"e-verify|pay transparency|privacy (notice|policy)|benefits include|we offer|perks|401\(?k\)?|"
    r"medical, dental|paid time off|recruiting agencies|unsolicited resumes",
    re.I,
)


def html_to_text(raw: str) -> str:
    t = raw or ""
    if "<" in t and ">" in t:
        t = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", t)
        t = re.sub(r"(?i)<br\s*/?>", "\n", t)
        t = re.sub(r"(?i)</(p|div|h[1-6]|ul|ol|tr)>", "\n\n", t)
        t = re.sub(r"(?i)<li[^>]*>", "\n- ", t)
        t = re.sub(r"<[^>]+>", " ", t)
    t = html.unescape(t).replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r" *\n *", "\n", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def clean_jd(raw: str | None, limit: int = 7000) -> str:
    """Plain text, boilerplate dropped first when over `limit`, then cut on a paragraph boundary."""
    t = html_to_text(raw or "")
    if len(t) <= limit:
        return t
    paras = [p for p in re.split(r"\n\s*\n", t) if p.strip()]
    kept = [p for p in paras if not _BOILERPLATE.search(p)]
    t = "\n\n".join(kept)
    if len(t) <= limit:
        return t
    cut = t[:limit]
    brk = max(cut.rfind("\n"), cut.rfind(". "))
    if brk > limit * 0.7:
        cut = cut[: brk + 1]
    return cut.rstrip() + "\n[...]"


# ------------------------------------------------------------------ style

STOCK_PHRASES = [
    "delve", "leverage", "leveraged", "leveraging", "utilize", "utilized", "utilizing", "harness", "spearhead",
    "spearheaded", "foster", "fostered", "bolster", "elevate", "empower", "unlock", "showcase", "showcasing",
    "underscore", "seamless", "seamlessly", "meticulous", "cutting-edge", "state-of-the-art", "pivotal", "crucial",
    "invaluable", "intricate", "landscape", "realm", "tapestry", "testament", "synergy", "synergies", "holistic",
    "passionate", "thrilled", "eager to", "results-driven", "detail-oriented", "self-starter", "fast-paced",
    "track record", "proven", "seasoned", "hands-on", "best practices", "stakeholders", "game-changer",
    "additionally", "furthermore", "moreover", "significantly", "incredibly", "truly",
    "i am writing to express", "i'm excited to apply", "i am excited to apply", "perfect fit", "great fit",
    "hit the ground running", "look forward to the opportunity",
]
_STOCK_RE = [(p, re.compile(rf"(?<![a-z]){re.escape(p)}(?![a-z])", re.I)) for p in STOCK_PHRASES]

# Safe one-for-one swaps. Everything else is only flagged (the reviewer pass fixes it).
_SWAPS = [
    (r"\bspearheaded\b", "led"), (r"\bspearheading\b", "leading"), (r"\bspearhead\b", "lead"),
    (r"\bleveraged\b", "used"), (r"\bleveraging\b", "using"),
    (r"\butilized\b", "used"), (r"\butilizing\b", "using"), (r"\butilize\b", "use"), (r"\butilization\b", "use"),
]


def stock_phrases(text: str) -> list[str]:
    return [p for p, rx in _STOCK_RE if rx.search(text or "")]


def ascii_punct(text: str) -> str:
    t = text or ""
    t = re.sub(r"(\d)\s*[–—]\s*(\d)", r"\1-\2", t)  # ranges: 2019–2022
    t = re.sub(r"\s*[—―]\s*", ", ", t)  # em dash
    t = re.sub(r"\s+–\s+", ", ", t)  # spaced en dash used as a dash
    t = t.replace("–", "-").replace("‒", "-").replace("‐", "-").replace("‑", "-")
    t = re.sub(r"\s+--\s+", ", ", t)
    t = t.replace("‘", "'").replace("’", "'").replace("“", '"').replace("”", '"')
    t = t.replace("…", "...").replace("\xa0", " ").replace("​", "")
    t = re.sub(r",\s*,", ",", t)
    return re.sub(r"[ \t]{2,}", " ", t).strip()


def _swap_case(match: re.Match, repl: str) -> str:
    return repl[:1].upper() + repl[1:] if match.group(0)[:1].isupper() else repl


def fix_style(text: str) -> str:
    t = ascii_punct(text)
    for pattern, repl in _SWAPS:
        t = re.sub(pattern, lambda m, r=repl: _swap_case(m, r), t, flags=re.I)
    return t


# ------------------------------------------------------------------ sentences

_ABBREV = r"(?<!\be\.g\.)(?<!\bi\.e\.)(?<!\bvs\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bInc\.)(?<!\bSt\.)"


def split_sentences(text: str) -> list[str]:
    parts = re.split(rf"{_ABBREV}(?<=[.!?])\s+(?=[A-Z\"'(\d])", (text or "").strip())
    return [p.strip() for p in parts if p.strip()]


def word_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9][A-Za-z0-9'%$.,+~/-]*", text or ""))
