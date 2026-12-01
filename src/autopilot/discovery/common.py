"""Helpers shared by the ATS scan, the job-board scan and the prefilter."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Iterable

from urllib.parse import parse_qsl, urlsplit

from .. import db
from ..ats import url_key

# Our ats names. Every vendored career-ops provider id maps to itself.
KNOWN_ATS = {
    "greenhouse", "lever", "ashby", "workday", "smartrecruiters", "icims", "workable", "bamboohr",
    "recruitee", "teamtailor", "breezy", "personio", "jazzhr", "jobvite", "paylocity", "taleo", "rippling",
}

# Day-precision dates older than this are stale even when first seen just now
# (a re-listed posting, or one that sat past a Workday early-stop window).
DAY_PRECISION_MAX_AGE_MS = 2 * 86_400_000


def compile_patterns(patterns: Iterable[str] | None) -> list[re.Pattern[str]]:
    """Case-insensitive regexes; a pattern that does not compile is matched literally."""
    out = []
    for p in patterns or []:
        if not isinstance(p, str) or not p.strip():
            continue
        try:
            out.append(re.compile(p, re.I))
        except re.error:
            out.append(re.compile(re.escape(p), re.I))
    return out


@dataclass
class TitleFilter:
    include: list[re.Pattern[str]] = field(default_factory=list)
    exclude: list[re.Pattern[str]] = field(default_factory=list)

    @classmethod
    def from_search(cls, search: dict[str, Any]) -> "TitleFilter":
        return cls(compile_patterns(search.get("title_include")), compile_patterns(search.get("title_exclude")))

    def reason(self, title: str | None) -> str | None:
        """None when the title passes, else the filtered_out reason."""
        t = title or ""
        if any(p.search(t) for p in self.exclude):
            return "title_excluded"
        if self.include and not any(p.search(t) for p in self.include):
            return "title_not_included"
        return None

    def passes(self, title: str | None) -> bool:
        return self.reason(title) is None


# ------------------------------------------------------------------ locations

US_ALIASES = {"united states", "usa", "us", "u.s.", "u.s.a.", "united states of america", "america"}
US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
    "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}
# "Austin, TX", "Remote - US", "New York, NY 10001", "US-CA-San Jose", "USA", "U.S."
_US_RE = re.compile(
    r"(?:,\s*(?:" + "|".join(US_STATES) + r")\b(?!-))"
    r"|\b(?:" + "|".join(re.escape(n) for n in US_STATES.values()) + r")\b"
    r"|(?<![A-Za-z])(?:US|USA|U\.S\.A?\.?)(?![A-Za-z])"
    r"|\bUnited States\b",
)
# Places whose two-letter suffix collides with a US state code ("Toronto, CA", "Bengaluru, IN").
_NON_US_RE = re.compile(
    r"\b(Canada|India|Mexico|Brazil|Toronto|Vancouver|Montr[eé]al|Ottawa|Calgary|Bengaluru|Bangalore|Hyderabad|"
    r"Pune|Chennai|Mumbai|Gurgaon|Gurugram|Noida|Delhi)\b|,\s*(ON|BC|QC|AB|MB|NS|NB|NL|PE|SK)\b",
    re.I,
)
_SEGMENT_SPLIT_RE = re.compile(r"\s*(?:·|;|\||\bor\b|\n)\s*")
_REMOTE_RE = re.compile(r"\b(remote|work from home|anywhere|distributed|telecommute)\b", re.I)
# Says nothing about where: a work model only ("Hybrid"), a placeholder ("N/A"), or Workday's "3 Locations".
_UNKNOWN_LOCATION_RE = re.compile(
    r"(?:(?:hybrid|in[- ]?office|on[- ]?site|onsite|flexible|n/?a|tbd|various|multiple locations|\d+\s+locations)"
    r"[\s;,/·|]*)+",
    re.I,
)


def looks_us(location: str | None) -> bool:
    """True when any listed place looks like the United States."""
    if not location:
        return False
    return any(seg and _US_RE.search(seg) and not _NON_US_RE.search(seg) for seg in _SEGMENT_SPLIT_RE.split(location))


def is_remote_text(location: str | None) -> bool:
    return bool(location and _REMOTE_RE.search(location))


def location_reason(location: str | None, remote: Any, search: dict[str, Any]) -> str | None:
    """None when the location passes search.locations / remote_ok, else 'location'.

    A posting with no location at all passes: the source did not say, and scoring reads the description.
    When search.locations names the United States (any alias), US-looking places ("Austin, TX") also pass.
    """
    wanted = [str(x).strip() for x in (search.get("locations") or []) if str(x).strip()]
    loc = (location or "").strip()
    if not wanted:
        return None
    if not loc or _UNKNOWN_LOCATION_RE.fullmatch(loc):
        return None
    low = loc.lower()
    if any(w.lower() in low for w in wanted):
        return None
    if any(w.lower() in US_ALIASES for w in wanted) and looks_us(loc):
        return None
    if search.get("remote_ok", True) and (remote in (1, True) or is_remote_text(loc)):
        return None
    return "location"


def remote_flag(value: Any, location: str | None) -> int | None:
    if value is True or value == 1:
        return 1
    if is_remote_text(location):
        return 1
    if value is False or value == 0:
        return 0
    return None


# ------------------------------------------------------------------ freshness & baseline

def window_ms(search: dict[str, Any]) -> int:
    return int(float(search.get("max_age_minutes") or 60) * 60_000)


def exact_in_window(posted_at: int | None, precision: str | None, now: int, window: int) -> bool:
    return bool(posted_at) and precision == "exact" and now - int(posted_at) <= window


def baseline_key(kind: str, key: str) -> str:
    return f"baseline:{kind}:{key}"


def baseline_done(conn: sqlite3.Connection, kind: str, key: str) -> bool:
    return db.kv_get(conn, baseline_key(kind, key)) is not None


def mark_baseline_done(conn: sqlite3.Connection, kind: str, key: str, ts: int | None = None) -> None:
    db.kv_set(conn, baseline_key(kind, key), str(ts or db.now_ms()))


def apply_baseline(conn: sqlite3.Connection, job_id: int, posted_at: int | None, precision: str | None,
                   now: int, window: int) -> bool:
    """On a source's first scan, park a newly inserted job unless it is provably fresh. Returns True if parked."""
    if exact_in_window(posted_at, precision, now, window):
        return False
    db.set_status(conn, job_id, "filtered_out", "baseline")
    return True


# Query parameters that identify a posting but autopilot.ats.url_key drops (Eightfold: careers?pid=<id>).
EXTRA_KEY_PARAMS = ("pid",)


def job_key(url: str) -> str:
    """autopilot.ats.url_key, keeping the posting-id params it does not know yet."""
    key = url_key(url)
    params = dict((k.lower(), v) for k, v in parse_qsl(urlsplit(url.strip()).query))
    extra = [f"{k}={params[k]}" for k in EXTRA_KEY_PARAMS if params.get(k) and f"{k}=" not in key]
    if extra:
        key += ("&" if "?" in key else "?") + "&".join(extra)
    return key
