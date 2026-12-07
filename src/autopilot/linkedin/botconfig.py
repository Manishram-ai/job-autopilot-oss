"""Generate the vendored bot's config from our YAML files.

The bot (vendor/linkedin-applier) keeps its upstream config modules as inert defaults;
config/_overrides.py overlays the JSON written here (path in $AP_LINKEDIN_CONFIG), one
section per module: settings, search, questions, personals, secrets, autopilot.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import answers

SECTIONS = ("settings", "search", "questions", "personals", "secrets", "autopilot")


def _s(value: Any) -> str:
    return "" if value is None else str(value).strip()


def notice_days(text: Any) -> int:
    """'2 weeks' -> 14, '1 month' -> 30, 'immediately' -> 0, '' or unparseable -> -1."""
    t = _s(text).lower()
    if not t:
        return -1
    if re.search(r"\b(immediate|immediately|now|none|asap|0)\b", t) and not re.search(r"[1-9]", t):
        return 0
    m = re.search(r"(\d+(?:\.\d+)?)\s*(day|week|month)?", t)
    if not m:
        return -1
    n = float(m.group(1))
    unit = m.group(2) or "day"
    return int(round(n * {"day": 1, "week": 7, "month": 30}[unit]))


def national_phone(phone: Any) -> str:
    """Digits LinkedIn's phone box accepts: '+1 555 555 0100' -> '5555550100'."""
    raw = _s(phone)
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+1") and len(digits) == 11:
        return digits[1:]
    if raw.startswith("+") and len(digits) > 10:
        return digits[-10:] if raw.startswith("+1") else digits
    return digits


def _yes_no(flag: Any, default: str) -> str:
    if flag is None or flag == "":
        return default
    return "Yes" if bool(flag) else "No"


def _did_masters(resume: dict) -> bool:
    for e in resume.get("education") or []:
        deg = _s(e.get("degree")).lower()
        if re.search(r"\b(m\.?s\.?|msc|m\.?sc|master|mba|m\.?eng|meng|ph\.?d|doctor)", deg):
            return True
    return False


def build_bot_config(
    s,
    *,
    dry_run: bool,
    max_attempts: int,
    max_submissions: int,
    resume_pdf: Path | str,
    chrome_profile: Path | str,
    results_file: Path | str,
    db_file: Path | str,
    work_dir: Path | str,
) -> dict:
    """The full override JSON. `s` is an autopilot.config.Settings (or anything with
    .search/.profile/.resume/.answers dicts and .section(name))."""
    search_cfg = s.section("search")
    disc = s.section("discovery")
    apply_cfg = s.section("apply")
    li = s.section("linkedin")            # optional: linkedin.* overrides, see run.py
    caps = apply_cfg.get("daily_cap") or {}
    profile = s.profile or {}
    personal = profile.get("personal") or {}
    auth = profile.get("work_authorization") or {}
    prefs = profile.get("preferences") or {}
    eeo = profile.get("eeo") or {}
    resume = s.resume or {}
    basics = resume.get("basics") or {}
    experience = resume.get("experience") or []
    years = answers.years_of_experience(resume)
    work = Path(work_dir)
    model = _s(apply_cfg.get("model")) or "sonnet"

    titles = [_s(t) for t in (search_cfg.get("titles") or []) if _s(t)]
    links_site = _s(personal.get("portfolio_url")) or _s(personal.get("github_url"))
    from ..workauth import needs_sponsorship

    requires_visa = needs_sponsorship({"work_authorization": auth})

    settings = {
        "close_tabs": True,
        "follow_companies": bool(li.get("follow_companies", False)),
        "run_non_stop": False,
        "alternate_sortby": False,
        "cycle_date_posted": False,
        "file_name": str(work / "history" / "applied.csv"),
        "failed_file_name": str(work / "history" / "failed.csv"),
        "logs_folder_path": str(work / "logs"),
        "log_level": "INFO",
        "click_gap": int(li.get("click_gap", 2)),
        "run_in_background": False,
        "disable_extensions": False,
        "stop_before_submit": bool(dry_run),
        "safe_mode": False,
        "smooth_scroll": False,
        "keep_screen_awake": False,
        "auto_manage_driver": True,
        "showAiErrorAlerts": False,
        "chrome_user_data_dir": str(chrome_profile),
        "results_file": str(results_file),
        "db_path": str(db_file),
        "max_attempts": max(0, int(max_attempts)),
        "max_submissions": max(0, int(max_submissions)),
        "per_company_cap": int(caps.get("per_company") or 0),
        "job_gap_seconds": list(li.get("job_gap_seconds") or [25, 70]),
        "search_gap_seconds": list(li.get("search_gap_seconds") or [15, 45]),
        "long_break_every": int(li.get("long_break_every", 4)),
        "long_break_seconds": list(li.get("long_break_seconds") or [90, 240]),
        "max_result_pages": int(li.get("max_result_pages", 5)),
        "extract_skills_with_ai": False,
    }
    search = {
        "search_terms": titles,
        "search_location": _s(disc.get("boards_location")),
        "switch_number": max(1, int(max_attempts)),
        "randomize_search_order": bool(li.get("randomize_search_order", True)),
        "url_filters": True,
        "time_posted_seconds": int(li.get("time_posted_seconds", 3600)),
        "sort_by": "Most recent",
        "date_posted": "Past 24 hours",
        "easy_apply_only": True,
        "pause_after_filters": False,
        "bad_words": [_s(w) for w in (li.get("bad_words") or []) if _s(w)],
        "about_company_bad_words": [_s(w) for w in (li.get("about_company_bad_words") or []) if _s(w)],
        "title_include": [_s(p) for p in (search_cfg.get("title_include") or []) if _s(p)],
        "title_exclude": [_s(p) for p in (search_cfg.get("title_exclude") or []) if _s(p)],
        "skip_non_sponsoring_jobs": requires_visa,
        "security_clearance": bool(auth.get("security_clearance", False)),
        "did_masters": _did_masters(resume),
        "current_experience": years if years is not None else -1,
    }
    questions = {
        "default_resume_path": str(resume_pdf),
        "years_of_experience": "" if years is None else str(years),
        "require_visa": "Yes" if requires_visa else "No",
        "website": links_site,
        "linkedIn": _s(personal.get("linkedin_url")),
        "legally_authorized": _yes_no(auth.get("authorized_to_work"), "Yes"),
        "us_citizenship": _s(auth.get("citizenship")),
        "desired_salary": _s(prefs.get("desired_salary")),
        "notice_period": notice_days(prefs.get("notice_period")),
        "linkedin_headline": _s(basics.get("headline")),
        "linkedin_summary": " ".join(_s(resume.get("summary")).split()),
        "cover_letter": "",
        "user_information_all": answers.resume_summary(resume),
        "recent_employer": _s(experience[0].get("company")) if experience else "",
        "confidence_level": "",
        "pause_before_submit": False,
        "pause_at_failed_question": False,
        "overwrite_previous_answers": False,
    }
    personals = {
        "first_name": _s(personal.get("first_name")),       # legal name on applications
        "middle_name": "",
        "last_name": _s(personal.get("last_name")),
        "phone_number": national_phone(personal.get("phone")),
        "current_city": _s(personal.get("city")),
        "street": _s(personal.get("address")),
        "state": _s(personal.get("state")),
        "zipcode": _s(personal.get("postal_code")),
        "country": _s(personal.get("country")),
        "ethnicity": _s(eeo.get("race_ethnicity")) or "Decline",
        "gender": _s(eeo.get("gender")) or "Decline",
        "disability_status": _s(eeo.get("disability_status")) or "Decline",
        "veteran_status": _s(eeo.get("veteran_status")) or "Decline",
    }
    secrets = {"use_AI": True, "ai_provider": "claude-code", "llm_model": model}
    autopilot = {"ai_context": answers.build_context(profile, s.answers or {}, resume, model=model)}
    return {"settings": settings, "search": search, "questions": questions, "personals": personals,
            "secrets": secrets, "autopilot": autopilot}


def config_problems(cfg: dict) -> list[str]:
    """Things that make a run pointless; checked before Chrome is started."""
    problems = []
    if not cfg["search"]["search_terms"]:
        problems.append("search.titles is empty in config/search.yaml")
    if not cfg["personals"]["first_name"] or not cfg["personals"]["last_name"]:
        problems.append("personal.first_name / last_name missing in config/profile.yaml")
    return problems


def write_bot_config(cfg: dict, directory: Path) -> Path:
    """Write <directory>/bot_config.json (0600: it holds your profile) and return its path."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "bot_config.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False, default=str))
    tmp.chmod(0o600)
    tmp.replace(path)
    return path
