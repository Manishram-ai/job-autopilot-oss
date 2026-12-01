"""Bot config generated from our YAML (offline)."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))

import pytest
import yaml

from autopilot.linkedin import botconfig

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "linkedin-applier"


class FakeSettings:
    """Same surface as autopilot.config.Settings, fed from dicts (never reads your real config)."""

    def __init__(self, search=None, profile=None, resume=None, answers=None):
        self.search = search or {}
        self.profile = profile or {}
        self.resume = resume or {}
        self.answers = answers or {}

    def section(self, name):
        return self.search.get(name, {}) or {}


def example_settings() -> FakeSettings:
    load = lambda n: yaml.safe_load((ROOT / "config" / f"{n}.example.yaml").read_text())
    return FakeSettings(load("search"), load("profile"), load("resume"), load("answers"))


def build(tmp_path, s=None, **kw):
    args = dict(dry_run=True, max_attempts=3, max_submissions=0, resume_pdf=tmp_path / "resume.pdf",
                chrome_profile=tmp_path / "browser" / "linkedin", results_file=tmp_path / "r.jsonl",
                db_file=tmp_path / "db.sqlite", work_dir=tmp_path / "linkedin")
    args.update(kw)
    return botconfig.build_bot_config(s or example_settings(), **args)


def test_search_section_from_yaml(tmp_path):
    cfg = build(tmp_path)
    search = cfg["search"]
    assert search["search_terms"] == ["Software Engineer", "Backend Engineer"]
    assert search["search_location"] == "United States"
    assert search["easy_apply_only"] is True
    assert search["url_filters"] is True and search["time_posted_seconds"] == 3600   # f_TPR=r3600
    assert search["date_posted"] == "Past 24 hours"                                 # UI fallback only
    assert search["sort_by"] == "Most recent"
    assert search["pause_after_filters"] is False
    assert "software engineer" in search["title_include"]
    assert "\\bintern\\b" in search["title_exclude"]
    assert search["current_experience"] >= 7            # 2019-06 .. present


def test_settings_and_modes(tmp_path):
    dry = build(tmp_path, dry_run=True)["settings"]
    live = build(tmp_path, dry_run=False, max_submissions=2)["settings"]
    assert dry["stop_before_submit"] is True and live["stop_before_submit"] is False
    assert live["max_submissions"] == 2 and live["max_attempts"] == 3
    assert dry["chrome_user_data_dir"].endswith("browser/linkedin")
    assert dry["results_file"].endswith("r.jsonl")
    assert dry["logs_folder_path"].startswith(str(tmp_path))
    assert dry["per_company_cap"] == 2
    assert dry["run_non_stop"] is False and dry["run_in_background"] is False
    lo, hi = dry["job_gap_seconds"]
    assert 0 < lo < hi


def test_profile_mapping(tmp_path):
    cfg = build(tmp_path)
    p, q = cfg["personals"], cfg["questions"]
    assert (p["first_name"], p["last_name"]) == ("Jane", "Doe")
    assert p["phone_number"] == "5555550100"            # +1 dropped for LinkedIn's phone box
    assert p["current_city"] == "New York" and p["zipcode"] == "10001"
    assert q["legally_authorized"] == "Yes" and q["require_visa"] == "No"
    assert q["us_citizenship"] == ""                    # not in the profile: never guessed
    assert q["desired_salary"] == ""                    # empty: salary fields stay blank
    assert q["notice_period"] == 14
    assert q["linkedIn"] == "https://www.linkedin.com/in/janedoe"
    assert q["website"] == "https://github.com/janedoe"
    assert q["recent_employer"] == "Acme Payments"
    assert q["pause_before_submit"] is False and q["pause_at_failed_question"] is False
    assert "Acme Payments" in q["user_information_all"]
    assert cfg["secrets"] == {"use_AI": True, "ai_provider": "claude-code", "llm_model": "sonnet"}


def test_ai_context(tmp_path):
    ctx = build(tmp_path)["autopilot"]["ai_context"]
    assert ctx["model"] == "sonnet"
    assert "salary history / current compensation" in ctx["never_answer"]
    assert {"q": "Are you at least 18 years of age?", "a": "Yes"} in ctx["answers"]
    assert ctx["eeo"]["gender"] == "Decline"
    assert "Senior Software Engineer, Acme Payments" in ctx["resume_summary"]
    assert ctx["profile"]["personal"]["email"] == "jane@example.com"
    json.dumps(ctx)     # goes into a JSON file


@pytest.mark.parametrize("text,days", [("2 weeks", 14), ("1 month", 30), ("30 days", 30), ("immediately", 0),
                                       ("", -1), ("two weeks", -1), ("2 weeks after offer", 14)])
def test_notice_days(text, days):
    assert botconfig.notice_days(text) == days


def test_problems_and_write(tmp_path):
    s = example_settings()
    s.search["search"]["titles"] = []
    cfg = build(tmp_path, s)
    assert botconfig.config_problems(cfg) == ["search.titles is empty in config/search.yaml"]
    path = botconfig.write_bot_config(cfg, tmp_path / "cfg")
    assert json.loads(path.read_text())["search"]["search_terms"] == []
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_generated_config_passes_the_bots_validator(tmp_path):
    """The bot's own config modules load the JSON and its validator accepts it (fresh interpreter)."""
    (tmp_path / "resume.pdf").write_bytes(b"%PDF-1.4\n")
    cfg = build(tmp_path)
    path = botconfig.write_bot_config(cfg, tmp_path / "cfg")
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from modules.validator import validate_config; validate_config()\n"
        "import config.search as s, config.settings as st, config.autopilot as a\n"
        "print(s.search_terms, s.time_posted_seconds, st.stop_before_submit, len(a.ai_context['never_answer']))\n"
    )
    env = {**os.environ, "AP_LINKEDIN_CONFIG": str(path)}
    out = subprocess.run([sys.executable, "-c", code, str(VENDOR)], env=env, capture_output=True, text=True,
                         cwd=tmp_path, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['Software Engineer', 'Backend Engineer'] 3600 True 3"
