"""Load system prompts from prompts/*.md (Jinja2) and build the data blocks of user messages."""

from __future__ import annotations

import json
from pathlib import Path

import jinja2

from .. import config
from .resume import to_llm

_REPO = Path(__file__).resolve().parents[3]


def prompts_dir() -> Path:
    d = config.PROMPTS_DIR
    return d if (d / "score.md").exists() else _REPO / "prompts"


def render_prompt(name: str, **ctx) -> str:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(prompts_dir())),
        undefined=jinja2.StrictUndefined,
        keep_trailing_newline=True,
        autoescape=False,
    )
    return env.get_template(name).render(**ctx).strip()


def block(tag: str, body: str) -> str:
    return f"<{tag}>\n{(body or '').strip()}\n</{tag}>"


def bullet_block(tag: str, items: list[str], empty: str = "none") -> str:
    return block(tag, "\n".join(f"- {x}" for x in items) if items else empty)


def resume_json(resume: dict) -> str:
    return json.dumps(to_llm(resume), indent=1, ensure_ascii=False)


def job_block(job, jd: str) -> str:
    def g(key: str):
        try:
            return job[key]
        except (KeyError, IndexError):
            return None

    lines = [f"Title: {g('title') or ''}", f"Company: {g('company') or ''}"]
    loc = g("location") or ""
    remote = g("remote")
    if remote:
        loc = f"{loc} (remote)".strip()
    if loc:
        lines.append(f"Location: {loc}")
    if g("salary_min") or g("salary_max"):
        lo, hi = g("salary_min"), g("salary_max")
        rng = "-".join(f"{v:,.0f}" for v in (lo, hi) if v)
        lines.append(f"Salary: {rng} {g('salary_currency') or ''}".strip())
    lines.append("Posting:")
    lines.append(jd or "(no description available; judge from the title and company only)")
    return block("job", "\n".join(lines))


def requirements_block(score_json: dict) -> str:
    rows = (score_json or {}).get("requirements") or []
    if not rows:
        return ""
    lines = []
    for r in rows:
        lines.append(f"- [{r.get('importance', '')}] {r.get('requirement', '')} "
                     f"(candidate: {r.get('verdict', '')}; evidence: {r.get('evidence', '')})")
    return block("requirements", "\n".join(lines))
