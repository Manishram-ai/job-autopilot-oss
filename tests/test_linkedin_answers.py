"""AI answer functions with a mocked run_claude: never_answer, EEO, salary history, answer bank."""

import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))

import pytest
import yaml

from autopilot import llm
from autopilot.linkedin import answers as A

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "linkedin-applier"


def import_vendored(name: str):
    """Import a vendored bot module with vendor/linkedin-applier on sys.path only while importing."""
    import importlib
    added = str(VENDOR) not in sys.path
    if added:
        sys.path.insert(0, str(VENDOR))
    try:
        return importlib.import_module(name)
    finally:
        if added:
            sys.path.remove(str(VENDOR))

NEVER = ["criminal record or convictions", "salary history / current compensation", "security clearance level"]


def ctx(**over):
    load = lambda n: yaml.safe_load((ROOT / "config" / f"{n}.example.yaml").read_text())
    c = A.build_context(load("profile"), load("answers"), load("resume"), model="sonnet")
    c.update(over)
    return c


class FakeClaude:
    """Stands in for llm.run_claude; records calls, returns canned structured output."""

    def __init__(self, *outputs, exc=None):
        self.outputs = list(outputs)
        self.calls = []
        self.exc = exc

    def __call__(self, prompt, **kw):
        self.calls.append({"prompt": prompt, **kw})
        if self.exc:
            raise self.exc
        data = self.outputs.pop(0) if self.outputs else {"answer": "", "source": "unknown",
                                                         "never_answer_topic": "", "salary_history": False}
        return llm.LLMResult(data=data, text=json.dumps(data), session_id=None)


def out(answer, source="resume", topic="", salary=False):
    return {"answer": answer, "source": source, "never_answer_topic": topic, "salary_history": salary}


# ----------------------------------------------------------------------------- never_answer

@pytest.mark.parametrize("q,topic", [
    ("Have you ever been convicted of a felony?", NEVER[0]),
    ("Do you have a criminal record?", NEVER[0]),
    ("What is your current base salary?", NEVER[1]),
    ("What is your current compensation (CTC)?", NEVER[1]),
    ("Do you hold an active security clearance?", NEVER[2]),
    ("Do you have a TS/SCI clearance?", NEVER[2]),
])
def test_never_answer_topics(q, topic):
    assert A.never_answer_topic(q, NEVER) == topic
    with pytest.raises(A.NeverAnswer) as e:
        A.precheck(ctx(), q)
    assert e.value.topic == topic and e.value.question == q


@pytest.mark.parametrize("q", ["What is your desired salary?", "What are your current salary expectations?",
                               "How many years of Python experience do you have?",
                               "Are you legally authorized to work in the United States?",
                               "What was the last code base you worked on?"])
def test_not_never_answer(q):
    assert A.never_answer_topic(q, NEVER) is None


def test_never_answer_by_meaning_from_claude(monkeypatch):
    fake = FakeClaude(out("", topic="criminal record or convictions"))
    monkeypatch.setattr(llm, "run_claude", fake)
    with pytest.raises(A.NeverAnswer) as e:
        A.answer(ctx(), "Is there anything in your past a background screen would reveal?")
    assert e.value.topic == "criminal record or convictions"
    assert "NEVER-ANSWER TOPICS" in fake.calls[0]["prompt"]


# ----------------------------------------------------------------------------- EEO

GENDER_OPTS = ["Select an option", "Male", "Female", "Non-binary", "Decline to self-identify"]
VET_OPTS = ["I am not a protected veteran",
            "I identify as one or more of the classifications of protected veteran",
            "I don't wish to answer"]
DIS_OPTS = ["Yes, I have a disability, or have had one in the past",
            "No, I do not have a disability and have not had one in the past",
            "I do not want to answer"]
RACE_OPTS = ["Asian (Not Hispanic or Latino)", "White (Not Hispanic or Latino)",
             "Hispanic or Latino", "Two or More Races", "Prefer not to say"]


@pytest.mark.parametrize("q,cat", [("Gender", "gender"), ("What is your sex?", "gender"),
                                   ("Race/Ethnicity", "race_ethnicity"), ("Are you Hispanic or Latino?", "hispanic_latino"),
                                   ("Protected veteran status", "veteran_status"),
                                   ("Do you have a disability?", "disability_status"),
                                   ("Sexual orientation", "sexual_orientation"), ("Pronouns", "pronouns"),
                                   ("Years of Python?", None),
                                   ("How have you debugged race conditions in Go?", None),
                                   ("Describe your work on accessibility for users with disabilities", None)])
def test_eeo_category(q, cat):
    assert A.eeo_category(q) == cat


def test_eeo_decline_by_default():
    c = ctx()       # example profile: every eeo value is "Decline"
    assert A.precheck(c, "Gender", GENDER_OPTS).text == "Decline to self-identify"
    assert A.precheck(c, "Veteran status", VET_OPTS).text == "I don't wish to answer"
    assert A.precheck(c, "Disability status", DIS_OPTS).text == "I do not want to answer"
    assert A.precheck(c, "Race", RACE_OPTS).text == "Prefer not to say"
    assert A.precheck(c, "Gender", GENDER_OPTS).source == "eeo"
    # Missing values also decline; no decline option -> blank, never a guess.
    assert A.eeo_answer("gender", {}, GENDER_OPTS) == "Decline to self-identify"
    assert A.eeo_answer("gender", {}, ["Male", "Female"]) == ""
    assert A.precheck(c, "Pronouns").text == ""          # free text + decline -> blank


def test_eeo_configured_values():
    eeo = {"gender": "Female", "veteran_status": "No", "disability_status": "No", "race_ethnicity": "Asian"}
    c = ctx(eeo=eeo)
    assert A.precheck(c, "Gender", GENDER_OPTS).text == "Female"
    assert A.precheck(c, "Veteran status", VET_OPTS).text == "I am not a protected veteran"
    assert A.precheck(c, "Disability", DIS_OPTS).text.startswith("No, I do not have a disability")
    assert A.precheck(c, "Race/Ethnicity", RACE_OPTS).text == "Asian (Not Hispanic or Latino)"
    assert A.eeo_answer("veteran_status", {"veteran_status": "Yes"}, VET_OPTS).startswith("I identify as")


def test_eeo_never_calls_claude(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr(llm, "run_claude", fake)
    assert A.answer(ctx(), "Gender", "single_select", GENDER_OPTS).text == "Decline to self-identify"
    assert fake.calls == []


# ----------------------------------------------------------------------------- salary, bank, Claude

def test_salary_history_left_blank_without_never_answer(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr(llm, "run_claude", fake)
    c = ctx(never_answer=[])
    a = A.answer(c, "What is your current salary?")
    assert (a.text, a.source) == ("", "salary_history") and fake.calls == []
    # Claude flagging salary history by meaning also yields a blank.
    fake2 = FakeClaude(out("120000", salary=True))
    monkeypatch.setattr(llm, "run_claude", fake2)
    assert A.answer(c, "Tell us what you are paid today").text == ""


def test_answer_bank_exact_match_skips_claude(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr(llm, "run_claude", fake)
    a = A.answer(ctx(), "Are you at least 18 years of age?", "single_select", ["Yes", "No"])
    assert (a.text, a.source) == ("Yes", "answers_bank") and fake.calls == []
    # GENERATE entries go to Claude.
    assert A.bank_lookup("Why do you want to work here?", ctx()["answers"]) is None


def test_claude_call_shape(monkeypatch):
    fake = FakeClaude(out("4"))
    monkeypatch.setattr(llm, "run_claude", fake)
    a = A.answer(ctx(), "How many years of experience do you have with Kafka?", "text",
                 job={"title": "Backend Engineer", "company": "Initech"}, job_description="Kafka, Go, Postgres")
    assert (a.text, a.source) == ("4", "ai")
    call = fake.calls[0]
    assert call["model"] == "sonnet" and call["tools"] is None
    assert call["schema"]["required"] == ["answer", "source", "never_answer_topic", "salary_history"]
    p = call["prompt"]
    for needle in ("Acme Payments", "Are you at least 18 years of age?", "security clearance level",
                   "Backend Engineer at Initech", "Kafka, Go, Postgres", "QUESTION: How many years"):
        assert needle in p, needle
    assert '"gender": "Decline"' in p


def test_claude_options_are_snapped_or_dropped(monkeypatch):
    monkeypatch.setattr(llm, "run_claude", FakeClaude(out("yes")))
    assert A.answer(ctx(), "Do you have experience with Go?", "single_select", ["Yes", "No"]).text == "Yes"
    monkeypatch.setattr(llm, "run_claude", FakeClaude(out("Maybe")))
    assert A.answer(ctx(), "Do you have experience with Go?", "single_select", ["Yes", "No"]).text == ""


def test_resume_summary_and_years():
    resume = yaml.safe_load((ROOT / "config" / "resume.example.yaml").read_text())
    text = A.resume_summary(resume)
    assert "Jane Doe | Backend Software Engineer" in text and "B.S. Computer Science" in text
    assert len(A.resume_summary(resume, max_chars=200)) <= 200
    assert A.years_of_experience({"experience": [{"start": "2020-01", "end": "2022-01"},
                                                 {"start": "2021-01", "end": "2023-01"}]}) == 3
    assert A.years_of_experience({}) is None


# ----------------------------------------------------------------------------- vendored adapter

@pytest.fixture
def connections(tmp_path, monkeypatch):
    """modules/ai/connections.py from the vendored bot, events going to a temp JSONL."""
    bot_settings = import_vendored("config.settings")
    conn_mod = import_vendored("modules.ai.connections")
    results = tmp_path / "results.jsonl"
    monkeypatch.setattr(bot_settings, "results_file", str(results))
    conn_mod._results = results
    return conn_mod


def _events(path):
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


def test_connections_answer_logs_and_caches(connections, monkeypatch):
    fake = FakeClaude(out("I like payments infrastructure.", source="generated"))
    monkeypatch.setattr(llm, "run_claude", fake)
    client = connections.AIClient(ctx())
    connections.set_current_job(client, {"job_id": "4242", "title": "Backend Engineer", "company": "Initech"})
    q = "Why do you want to work here?"
    assert connections.answer_question(client, q, question_type="textarea") == "I like payments infrastructure."
    assert connections.answer_question(client, q, question_type="textarea") == "I like payments infrastructure."
    assert len(fake.calls) == 1                         # cached per question + company
    evs = _events(connections._results)
    assert evs == [{"type": "answer", "job_id": "4242", "question": q, "answer": "I like payments infrastructure.",
                    "source": "ai", "detail": "generated", "ts": evs[0]["ts"]}]


def test_connections_never_answer_and_eeo(connections, monkeypatch):
    monkeypatch.setattr(llm, "run_claude", FakeClaude())
    client = connections.AIClient(ctx())
    connections.set_current_job(client, {"job_id": "7"})
    with pytest.raises(connections.NeverAnswer):
        connections.precheck(client, "Have you ever been convicted of a crime?")
    with pytest.raises(connections.NeverAnswer):
        connections.answer_question(client, "What is your current salary?")
    pre = connections.precheck(client, "Gender", GENDER_OPTS)
    assert pre.text == "Decline to self-identify"
    evs = _events(connections._results)
    assert [(e["question"], e["source"]) for e in evs] == [("Gender", "eeo")]


def test_connections_claude_unavailable_stops_the_run(connections, monkeypatch):
    client = connections.AIClient(ctx())
    monkeypatch.setattr(llm, "run_claude", FakeClaude(exc=llm.UsageLimited("usage limit reached")))
    with pytest.raises(connections.AIUnavailable) as e:
        connections.answer_question(client, "How many years of Go?")
    assert e.value.kind == "usage_limited"
    monkeypatch.setattr(llm, "run_claude", FakeClaude(exc=llm.NotLoggedIn("not logged in")))
    with pytest.raises(connections.AIUnavailable) as e:
        connections.answer_question(client, "How many years of Rust?")
    assert e.value.kind == "not_logged_in"
    # Any other failure: blank answer, the run goes on.
    monkeypatch.setattr(llm, "run_claude", FakeClaude(exc=llm.LLMError("boom")))
    assert connections.answer_question(client, "How many years of Java?") == ""


def test_connections_extract_skills(connections, monkeypatch):
    skills = {"tech_stack": ["Go"], "technical_skills": [], "other_skills": [], "required_skills": ["Go"],
              "nice_to_have": []}
    fake = FakeClaude(skills)
    monkeypatch.setattr(llm, "run_claude", fake)
    client = connections.AIClient(ctx())
    assert connections.extract_skills(client, "We use Go") == skills
    assert fake.calls[0]["tools"] is None and fake.calls[0]["schema"]["required"][0] == "tech_stack"
    assert connections.extract_skills(None, "x") == {"error": "AI client unavailable or empty job description."}
