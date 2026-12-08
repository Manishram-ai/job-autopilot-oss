"""work_authorization.requires_sponsorship_future: ask."""

from __future__ import annotations

from pathlib import Path

from autopilot.apply.prompt import build_prompt
from autopilot.linkedin.answers import build_context
from autopilot.tailor import scoring
from autopilot.workauth import FUTURE_SPONSORSHIP_TOPIC, needs_sponsorship, never_answer_topics


def _profile(now=False, future=False):
    return {"work_authorization": {"authorized_to_work": True, "requires_sponsorship_now": now,
                                   "requires_sponsorship_future": future}}


def test_needs_sponsorship_values():
    assert not needs_sponsorship(_profile())
    assert needs_sponsorship(_profile(future=True)) and needs_sponsorship(_profile(now=True))
    assert not needs_sponsorship(_profile(future="ask")) and not needs_sponsorship(_profile(future=" Ask "))
    assert scoring.needs_sponsorship(_profile(future="ask")) is False


def test_ask_adds_the_topic_once():
    assert never_answer_topics(_profile(), ["salary"]) == ["salary"]
    topics = never_answer_topics(_profile(future="ask"), ["salary"])
    assert topics == ["salary", FUTURE_SPONSORSHIP_TOPIC]
    assert never_answer_topics(_profile(future="ask"), topics) == topics


def test_ask_reaches_both_apply_engines():
    p = _profile(future="ask")
    text = build_prompt(job={"company": "Acme", "title": "SWE", "ats": "greenhouse"}, target_url="https://x",
                        profile=p, answers={"never_answer": ["salary"]}, meta={}, resume_file=Path("r.pdf"),
                        cover_file=None, has_account=False, target_host="x")
    never = text.split("# NEVER ANSWER", 1)[1].split("# TAILORED MATERIAL", 1)[0]
    assert "visa sponsorship in the future" in never and "salary" in never
    assert FUTURE_SPONSORSHIP_TOPIC in build_context(p, {"never_answer": []}, {})["never_answer"]


def test_scoring_facts_describe_ask():
    master = {"basics": {"location": "Seattle"}, "experience": [], "education": [], "projects": [], "skills": []}
    from autopilot.tailor.resume import normalize_resume
    facts = scoring.candidate_facts(normalize_resume(master), _profile(future="ask"))
    assert "in the future: not for now" in facts


def test_ask_topic_matches_real_question_wording_deterministically():
    from autopilot.linkedin.answers import never_answer_topic

    for q in ("Will you now or in the future require sponsorship for employment visa status?",
              "Do you require visa sponsorship?", "Will you need us to sponsor a work visa in the future?"):
        assert never_answer_topic(q, [FUTURE_SPONSORSHIP_TOPIC]) == FUTURE_SPONSORSHIP_TOPIC, q
    assert never_answer_topic("Are you legally authorized to work in the US?", [FUTURE_SPONSORSHIP_TOPIC]) is None
