"""Work-authorization answers shared by scoring and the apply engines.

`work_authorization.requires_sponsorship_future` may be true, false, or "ask". "ask" is for people whose honest
answer depends on the wording (for example F-1 OPT with the STEM extension: no sponsorship needed for about three
years, but likely later): such questions are never answered automatically and go to the needs-you list, and a
posting's "no sponsorship" line is not treated as a dealbreaker while scoring.
"""

from __future__ import annotations

ASK = "ask"
FUTURE_SPONSORSHIP_TOPIC = ("whether the candidate will need visa sponsorship in the future, including combined "
                            "'now or in the future' sponsorship questions")


def _wa(profile: dict) -> dict:
    return (profile or {}).get("work_authorization") or {}


def is_ask(value) -> bool:
    return isinstance(value, str) and value.strip().lower() == ASK


def future_sponsorship_is_ask(profile: dict) -> bool:
    return is_ask(_wa(profile).get("requires_sponsorship_future"))


def needs_sponsorship(profile: dict) -> bool:
    """True only when the profile says yes outright (now, or in the future). "ask" is not a yes."""
    wa = _wa(profile)
    now, future = wa.get("requires_sponsorship_now"), wa.get("requires_sponsorship_future")
    return (bool(now) and not is_ask(now)) or (bool(future) and not is_ask(future))


def never_answer_topics(profile: dict, never: list) -> list:
    """The never_answer list plus the future-sponsorship topic when the profile says "ask"."""
    topics = list(never or [])
    if future_sponsorship_is_ask(profile) and FUTURE_SPONSORSHIP_TOPIC not in topics:
        topics.append(FUTURE_SPONSORSHIP_TOPIC)
    return topics
