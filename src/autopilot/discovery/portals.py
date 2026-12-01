"""config/portals.yml: the company career pages the ATS scan polls.

Format (a subset of career-ops' portals.yml, which scan_ats.mjs's vendored providers understand):

    tracked_companies:
      - name: Stripe
        careers_url: https://job-boards.greenhouse.io/stripe
      - name: NVIDIA
        careers_url: https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite
        enabled: false               # skip without deleting
        min_interval_minutes: 30     # optional: poll this board less often
        provider: workday            # optional: bypass auto-detection
        api: https://...             # optional: provider API URL when careers_url is a branded page
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from ..ats import detect_ats, url_key
from ..config import CONFIG_DIR, ROOT, load_yaml, save_yaml
from .common import KNOWN_ATS

LIST_KEYS = ("tracked_companies", "companies")


def portals_path(discovery: dict[str, Any] | None = None) -> Path:
    rel = (discovery or {}).get("portals_file") or "config/portals.yml"
    p = Path(rel)
    return p if p.is_absolute() else ROOT / p


def load_portals(discovery: dict[str, Any] | None = None, include_disabled: bool = False) -> tuple[list[dict], Path]:
    """Enabled portal entries and the file they came from (falls back to the example file)."""
    path = portals_path(discovery)
    if not path.exists():
        example = CONFIG_DIR / "portals.example.yml"
        path = example if example.exists() else path
    data = load_yaml(path, {}) or {}
    raw: list[Any] = []
    for key in LIST_KEYS:
        if isinstance(data.get(key), list):
            raw.extend(data[key])
    entries = []
    for e in raw:
        if not isinstance(e, dict) or not (e.get("careers_url") or e.get("api")):
            continue
        if not include_disabled and e.get("enabled") is False:
            continue
        entries.append({k: v for k, v in e.items() if v is not None})
    return entries, path


def portal_key(entry: dict[str, Any]) -> str:
    """Stable id for one company board (baseline and poll bookkeeping)."""
    return url_key(str(entry.get("api") or entry.get("careers_url") or entry.get("name") or ""))


# ------------------------------------------------------------------ add_company

def _board_url(ats: str, slug: str) -> str | None:
    return {
        "greenhouse": f"https://job-boards.greenhouse.io/{slug}",
        "lever": f"https://jobs.lever.co/{slug}",
        "ashby": f"https://jobs.ashbyhq.com/{slug}",
        "smartrecruiters": f"https://jobs.smartrecruiters.com/{slug}",
        "workable": f"https://apply.workable.com/{slug}",
        "recruitee": f"https://{slug}.recruitee.com",
        "bamboohr": f"https://{slug}.bamboohr.com/careers",
        "teamtailor": f"https://{slug}.teamtailor.com",
        "breezy": f"https://{slug}.breezy.hr",
        "personio": f"https://{slug}.jobs.personio.com",
        "jazzhr": f"https://{slug}.applytojob.com/apply",
        "rippling": f"https://ats.rippling.com/{slug}/jobs",
    }.get(ats)


def normalize_careers_url(slug_or_url: str, ats: str | None = None) -> tuple[str, str]:
    """(careers_url, ats) for a board URL, a job URL on that board, or `ats:slug` / bare slug + ats."""
    s = slug_or_url.strip()
    if "://" not in s:
        if ":" in s and not ats:
            ats, s = s.split(":", 1)
        if not ats or ats not in KNOWN_ATS:
            raise ValueError("pass a careers URL, or ats:slug (e.g. greenhouse:stripe)")
        url = _board_url(ats, s.strip("/"))
        if not url:
            raise ValueError(f"cannot build a board URL for {ats} from a slug; pass the careers URL")
        return url, ats
    ats = ats or detect_ats(s)
    parts = urlsplit(s)
    host, segs = parts.netloc.lower(), [p for p in parts.path.split("/") if p]
    # Trim a job URL down to its board.
    if ats in ("greenhouse", "lever", "ashby", "smartrecruiters", "workable") and segs:
        if ats == "greenhouse" and parts.query and "for=" in parts.query:
            slug = re.search(r"for=([^&]+)", parts.query).group(1)
        else:
            slug = segs[0]
        return _board_url(ats, slug) or s, ats
    if ats == "workday":
        # https://{tenant}.{wdN}.myworkdayjobs.com[/{locale}]/{site}[/job/...]
        segs = [p for p in segs if not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", p)]
        if "myworkdaysite.com" in host and len(segs) >= 3:
            return f"https://{host}/recruiting/{segs[1]}/{segs[2]}", ats
        if segs:
            return f"https://{host}/{segs[0]}", ats
    if ats in ("recruitee", "teamtailor", "breezy", "personio", "bamboohr", "jazzhr"):
        slug = host.split(".")[0]
        return _board_url(ats, slug) or s, ats
    if ats == "rippling" and segs:
        return _board_url(ats, segs[0]) or s, ats
    return s, ats


def add_company(slug_or_url: str, name: str | None = None, ats: str | None = None,
                path: Path | None = None) -> dict[str, Any]:
    """Detect the ATS of a board/job URL (or `ats:slug`) and append it to config/portals.yml.

    Returns the entry. Raises ValueError for an unrecognised ATS or a board already listed.
    The file is appended to as text, so its comments survive.
    """
    careers_url, ats = normalize_careers_url(slug_or_url, ats)
    if ats not in KNOWN_ATS:
        raise ValueError(f"unrecognised ATS for {slug_or_url!r}; add it by hand with provider: set")
    path = path or portals_path()
    if not path.exists():
        example = CONFIG_DIR / "portals.example.yml"
        path.write_text(example.read_text() if example.exists() else "tracked_companies:\n")
    data = load_yaml(path, {}) or {}
    existing = {portal_key(e) for k in LIST_KEYS for e in (data.get(k) or []) if isinstance(e, dict)}
    entry: dict[str, Any] = {"name": name or _guess_name(careers_url), "careers_url": careers_url}
    if portal_key(entry) in existing:
        raise ValueError(f"{careers_url} is already in {path}")
    text = path.read_text()
    top_keys = re.findall(r"^([A-Za-z_][\w-]*):", text, re.M)
    if not top_keys:
        text = text.rstrip() + "\n\ntracked_companies:\n"
    elif top_keys[-1] not in LIST_KEYS:
        # The list is not the last block, so appending text would land in another key: rewrite instead.
        key = next((k for k in LIST_KEYS if isinstance(data.get(k), list)), "tracked_companies")
        data.setdefault(key, []).append(entry)
        save_yaml(path, data)
        return entry
    block = yaml.safe_dump([entry], sort_keys=False, allow_unicode=True, width=200)
    block = "".join(f"  {line}\n" for line in block.splitlines())
    path.write_text(text.rstrip("\n") + "\n" + block)
    return entry


def _guess_name(careers_url: str) -> str:
    parts = urlsplit(careers_url)
    segs = [p for p in parts.path.split("/") if p and p not in ("careers", "jobs", "apply", "recruiting")]
    host = parts.netloc.split(".")[0]
    raw = segs[0] if segs and host in ("job-boards", "boards", "jobs", "apply", "ats") else host
    return re.sub(r"[-_]+", " ", raw).title()
