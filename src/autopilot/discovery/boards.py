"""LinkedIn / Indeed / ZipRecruiter search via JobSpy (python-jobspy).

One scrape_jobs call per (site, search term), paced with jitter. Rows whose apply link points at a
known ATS are routed to that ATS (applying on the company site carries far less ban risk than
applying on LinkedIn/Indeed).

Exact timestamps: JobSpy's DataFrame only keeps a date, but the raw data has more. A thin wrapper
around each scraper's `_process_job` records it by job_url while JobSpy runs:
  Indeed        `dateOnIndeed` (epoch ms)             -> exact
  ZipRecruiter  `postedAtUtc` (ISO datetime)          -> exact
  LinkedIn      card text "N minutes ago" / "Just now" -> exact to the minute (hours/days: date only)
If JobSpy changes shape the wrapper records nothing and rows fall back to day precision.

LinkedIn rows carry no apply link in JobSpy 1.4. With discovery.linkedin_job_pages: true, new LinkedIn
postings that pass the title filter get one paced request to the public job page for: the offsite apply
URL (-> ATS routing), Easy Apply or not, the JSON-LD datePosted, and the description. It is off by
default: in testing LinkedIn answered the very first job-page request with 429, and any LinkedIn 429
(search or job page) sets kv 'linkedin_search_backoff_until' (epoch seconds) and LinkedIn is skipped until then.
Without it, LinkedIn postings keep ats='linkedin' and the apply step reads the apply button itself.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from .. import db
from ..ats import detect_ats, url_key
from ..config import settings
from .common import job_key, KNOWN_ATS, TitleFilter, apply_baseline, baseline_done, mark_baseline_done, remote_flag, window_ms

SUPPORTED_SITES = ("linkedin", "indeed", "zip_recruiter")
LINKEDIN_BACKOFF_KEY = "linkedin_search_backoff_until"  # anonymous job-search API; separate from Easy Apply
ANNUAL = {"hourly": 2080, "daily": 260, "weekly": 52, "monthly": 12, "yearly": 1}

# ------------------------------------------------------------------ exact timestamps from JobSpy internals

_CAPTURED: dict[str, tuple[int, str]] = {}
_LOCK = threading.Lock()
_REL_RE = re.compile(r"(\d+)\s*(second|sec|minute|min)s?\s+ago", re.I)


def linkedin_relative_ms(text: str | None, now_ms: int) -> int | None:
    """'15 minutes ago' / 'Just now' -> epoch ms. Hours/days are too coarse to call exact: None."""
    t = (text or "").strip().lower()
    if not t:
        return None
    if "just now" in t or "moments ago" in t:
        return now_ms
    m = _REL_RE.search(t)
    if not m:
        return None
    n = int(m.group(1))
    return now_ms - (n * 1000 if m.group(2).startswith("sec") else n * 60_000)


def _indeed_ts(raw: Any, *_: Any) -> tuple[int, str] | None:
    ms = raw.get("dateOnIndeed") if isinstance(raw, dict) else None
    return (int(ms), "exact") if isinstance(ms, (int, float)) and ms > 0 else None


def _zip_ts(raw: Any, *_: Any) -> tuple[int, str] | None:
    v = raw.get("postedAtUtc") if isinstance(raw, dict) else None
    if isinstance(v, (int, float)) and v > 0:
        return (int(v if v > 1e11 else v * 1000), "exact")
    if isinstance(v, str) and v:
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (int(dt.timestamp() * 1000), "exact")
    return None


def _linkedin_ts(job_card: Any, *_: Any) -> tuple[int, str] | None:
    tag = job_card.find("time") if hasattr(job_card, "find") else None
    ms = linkedin_relative_ms(tag.get_text(" ", strip=True) if tag else None, db.now_ms())
    return (ms, "exact") if ms else None


def _wrap(cls: type, extractor: Callable[..., tuple[int, str] | None]) -> None:
    orig = cls.__dict__.get("_process_job")
    if orig is None or getattr(orig, "_ap_wrapped", False):
        return

    def wrapper(self, *args, **kwargs):
        post = orig(self, *args, **kwargs)
        try:
            if post is not None and args:
                ts = extractor(*args)
                if ts:
                    with _LOCK:
                        _CAPTURED[post.job_url] = ts
        except Exception:
            pass
        return post

    wrapper._ap_wrapped = True  # type: ignore[attr-defined]
    setattr(cls, "_process_job", wrapper)


def install_timestamp_capture() -> bool:
    try:
        from jobspy.indeed import Indeed
        from jobspy.linkedin import LinkedIn
        from jobspy.ziprecruiter import ZipRecruiter
    except Exception:
        return False
    _wrap(Indeed, _indeed_ts)
    _wrap(ZipRecruiter, _zip_ts)
    _wrap(LinkedIn, _linkedin_ts)
    return True


def take_captured() -> dict[str, tuple[int, str]]:
    with _LOCK:
        out = dict(_CAPTURED)
        _CAPTURED.clear()
    return out


# ------------------------------------------------------------------ row mapping

def _clean(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    if type(v).__name__ in ("NaTType",):
        return None
    if isinstance(v, str) and not v.strip():
        return None
    return v


def _date_ms(v: Any) -> int | None:
    v = _clean(v)
    if v is None:
        return None
    if hasattr(v, "to_pydatetime"):
        v = v.to_pydatetime()
    if isinstance(v, datetime):
        v = v.date()
    if isinstance(v, str):
        try:
            v = date.fromisoformat(v[:10])
        except ValueError:
            return None
    if isinstance(v, date):
        return int(datetime(v.year, v.month, v.day, tzinfo=timezone.utc).timestamp() * 1000)
    return None


def _salary(row: dict[str, Any]) -> tuple[float | None, float | None, str | None]:
    lo, hi = _clean(row.get("min_amount")), _clean(row.get("max_amount"))
    interval = str(_clean(row.get("interval")) or "yearly").lower()
    factor = ANNUAL.get(interval, 1)
    lo = round(float(lo) * factor, 2) if lo is not None else None
    hi = round(float(hi) * factor, 2) if hi is not None else None
    return lo, hi, _clean(row.get("currency")) if (lo or hi) else None


# ATS short links seen in board apply URLs that autopilot.ats.detect_ats does not know yet.
SHORT_LINK_ATS = [("greenhouse", re.compile(r"^https?://(www\.)?grnh\.se/", re.I)),
                  ("smartrecruiters", re.compile(r"^https?://(www\.)?smrtr\.io/", re.I))]


def board_link_ats(apply_url: str | None) -> str:
    if not apply_url:
        return "other"
    for name, pattern in SHORT_LINK_ATS:
        if pattern.search(apply_url):
            return name
    return detect_ats(apply_url)


def route_ats(site: str, apply_url: str | None, easy_apply: bool | None = None) -> str:
    """Which channel applies to a board posting.

    A known ATS behind the apply link wins (apply on the company site). Otherwise LinkedIn postings
    go to 'linkedin' (Easy Apply, or unknown until the job page is read) unless they apply offsite to
    an unknown site ('other'); Indeed-hosted applications go to 'indeed'.
    """
    target = board_link_ats(apply_url)
    if target in KNOWN_ATS:
        return target
    if site == "linkedin":
        return "other" if (apply_url and target == "other" and easy_apply is not True) else "linkedin"
    if site == "indeed":
        return "indeed" if not apply_url or target == "indeed" else "other"
    return "other"


def map_board_row(row: dict[str, Any], site: str, term: str,
                  captured: dict[str, tuple[int, str]] | None = None) -> dict[str, Any] | None:
    """One JobSpy DataFrame row (as a dict) -> the dict db.upsert_job takes."""
    url = _clean(row.get("job_url"))
    title = _clean(row.get("title"))
    if not url or not title:
        return None
    apply_url = _clean(row.get("job_url_direct"))
    if apply_url and not str(apply_url).startswith(("http://", "https://")):
        apply_url = None
    location = _clean(row.get("location"))
    exact = (captured or {}).get(url)
    if exact:
        posted_at, precision = exact
    else:
        posted_at = _date_ms(row.get("date_posted"))
        precision = "day" if posted_at else "none"
    lo, hi, cur = _salary(row)
    easy_apply = None
    if site == "indeed":
        easy_apply = 1 if not apply_url else 0
    ats = route_ats(site, apply_url, None)
    raw = {"site": site, "search_term": term}
    for k in ("id", "job_level", "job_type", "company_url", "company_url_direct", "company_industry", "listing_type"):
        val = _clean(row.get(k))
        if val is not None:
            raw[k] = str(val)
    return {
        "url": url,
        "apply_url": apply_url or url,
        "source": f"board:{site}",
        "ats": ats,
        "company": _clean(row.get("company")),
        "title": str(title).strip(),
        "location": location,
        "remote": remote_flag(_clean(row.get("is_remote")), location),
        "description": _clean(row.get("description")),
        "posted_at": posted_at,
        "posted_precision": precision,
        "salary_min": lo,
        "salary_max": hi,
        "salary_currency": cur,
        "easy_apply": easy_apply,
        "raw_json": raw,
    }


# ------------------------------------------------------------------ LinkedIn job page

LINKEDIN_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
    "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0.0.0 Safari/537.36",
}


class RateLimited(RuntimeError):
    pass


def parse_linkedin_job_page(html: str) -> dict[str, Any]:
    """Offsite apply URL, Easy Apply flag, JSON-LD datePosted and description from a public job page."""
    from bs4 import BeautifulSoup

    out: dict[str, Any] = {}
    soup = BeautifulSoup(html, "html.parser")
    code = soup.find("code", id="applyUrl")
    raw = None
    if code is not None:
        m = re.search(r'"(https?://[^"]+)"', code.decode_contents())
        raw = m.group(1) if m else None
    if raw:
        q = parse_qs(urlsplit(raw).query)
        target = q.get("url", [None])[0]
        out["apply_url"] = unquote(target) if target else raw
        out["easy_apply"] = False
    else:
        # No offsite link: LinkedIn's own application (Easy Apply).
        out["easy_apply"] = True
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (TypeError, ValueError):
            continue
        nodes = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for node in nodes:
            if isinstance(node, dict) and node.get("@type") == "JobPosting":
                dp = node.get("datePosted")
                if isinstance(dp, str) and dp:
                    try:
                        dt = datetime.fromisoformat(dp.replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        out["posted_at"] = int(dt.timestamp() * 1000)
                        out["posted_precision"] = "exact" if "T" in dp else "day"
                    except ValueError:
                        pass
                if isinstance(node.get("description"), str) and "description" not in out:
                    out["description"] = BeautifulSoup(node["description"], "html.parser").get_text("\n", strip=True)
    div = soup.find("div", class_="show-more-less-html__markup")
    if div is not None:
        out["description"] = div.get_text("\n", strip=True)
    return out


def fetch_linkedin_job(job_url: str, proxies: list[str] | None = None, timeout: float = 15) -> dict[str, Any]:
    import requests

    kwargs: dict[str, Any] = {"headers": LINKEDIN_HEADERS, "timeout": timeout}
    if proxies:
        p = random.choice(proxies)
        p = p if "://" in p else f"http://{p}"
        kwargs["proxies"] = {"http": p, "https": p}
    r = requests.get(job_url, **kwargs)
    if r.status_code == 429:
        raise RateLimited("linkedin job page: HTTP 429")
    if r.status_code != 200:
        raise RuntimeError(f"linkedin job page: HTTP {r.status_code}")
    if not urlsplit(r.url).path.startswith("/jobs/view/"):
        raise RuntimeError(f"linkedin job page redirected to {urlsplit(r.url).path}")
    return parse_linkedin_job_page(r.text)


def apply_linkedin_detail(conn: sqlite3.Connection, job_id: int, d: dict[str, Any]) -> None:
    row = db.get_job(conn, job_id)
    if not row:
        return
    sets: dict[str, Any] = {}
    if d.get("description") and not row["description"]:
        sets["description"] = d["description"]
    apply_url = d.get("apply_url")
    if apply_url:
        sets["apply_url"] = apply_url
    sets["easy_apply"] = 1 if d.get("easy_apply") else 0
    sets["ats"] = route_ats("linkedin", apply_url, bool(d.get("easy_apply")))
    if d.get("posted_at") and d.get("posted_precision") == "exact" and row["posted_precision"] != "exact":
        sets.update(posted_at=d["posted_at"], posted_precision="exact", fresh_at=d["posted_at"])
    sets["updated_at"] = db.now_ms()
    cols = ", ".join(f"{k}=?" for k in sets)
    conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*sets.values(), job_id))


# ------------------------------------------------------------------ scan

def _backoff_active(conn: sqlite3.Connection) -> bool:
    return float(db.kv_get(conn, LINKEDIN_BACKOFF_KEY, "0") or 0) > time.time()


def _set_backoff(conn: sqlite3.Connection, minutes: float) -> None:
    db.kv_set(conn, LINKEDIN_BACKOFF_KEY, str(time.time() + minutes * 60))


def _rate_limited(message: str | None) -> bool:
    m = (message or "").lower()
    return "429" in m or "blocked" in m or "too many requests" in m


def site_kwargs(site: str, term: str, disc: dict[str, Any], search: dict[str, Any]) -> dict[str, Any]:
    """scrape_jobs arguments for one site.

    JobSpy limits: on Indeed, hours_old cannot be combined with job_type/is_remote/easy_apply; on
    LinkedIn, hours_old and easy_apply are mutually exclusive. We filter by recency only (hours_old) and
    leave those filters off everywhere, then route by apply link instead.
    """
    hours_old = max(1, math.ceil(float(search.get("max_age_minutes") or 60) / 60))
    kwargs: dict[str, Any] = {
        "site_name": [site],
        "search_term": term,
        "location": disc.get("boards_location") or "United States",
        "results_wanted": int(disc.get("results_per_term") or 25),
        "hours_old": hours_old,
        "country_indeed": disc.get("country_indeed") or "usa",
        "description_format": "markdown",
        # LinkedIn: JobSpy would fetch every result's page; we read at most a few new, title-matched ones
        # ourselves, and only with discovery.linkedin_job_pages: true.
        # ZipRecruiter: one extra request per result; off unless asked for.
        "fetch_description": bool(disc.get("zip_fetch_description")) if site == "zip_recruiter" else False,
        "verbose": 0,
    }
    proxies = disc.get("proxies") or None
    if proxies:
        kwargs["proxies"] = proxies
    return kwargs


@dataclass
class Search:
    """One scrape_jobs call."""

    site: str
    term: str                      # search_term sent to the board
    title: str                     # the search.titles entry it came from
    key: str                       # baseline key
    extra: dict[str, Any] = field(default_factory=dict)   # extra scrape_jobs kwargs
    keep: Callable[[dict[str, Any]], bool] | None = None  # row post-filter

    @property
    def label(self) -> str:
        return f"{self.site}:{self.term}"


def target_companies(disc: dict[str, Any]) -> list[dict[str, Any]]:
    """discovery.target_companies as [{name, linkedin_company_id?, aliases?}] (strings allowed for name-only)."""
    out = []
    for t in disc.get("target_companies") or []:
        if isinstance(t, str) and t.strip():
            t = {"name": t.strip()}
        if not isinstance(t, dict) or not str(t.get("name") or "").strip():
            continue
        item: dict[str, Any] = {"name": str(t["name"]).strip(), "aliases": [str(a) for a in t.get("aliases") or []]}
        cid = t.get("linkedin_company_id")
        if isinstance(cid, int) or (isinstance(cid, str) and cid.strip().isdigit()):
            item["linkedin_company_id"] = int(cid)
        out.append(item)
    return out


def company_matcher(targets: list[dict[str, Any]]) -> Callable[[dict[str, Any]], bool]:
    """Keep a row whose company is one of the targets ('Target' matches 'Target' and 'Target Corp', not 'Shipt')."""
    names = {db.norm(n) for t in targets for n in [t["name"], *t.get("aliases", [])] if db.norm(n)}

    def keep(row: dict[str, Any]) -> bool:
        c = db.norm(_clean(row.get("company")) or "")
        return any(c == n or c.startswith(n + " ") for n in names)

    return keep


def indeed_company_query(term: str, names: list[str]) -> str:
    """`<title> (company:"A" OR company:"B")`. Indeed honours company: clauses (checked live 2026-11-18); the
    `company:(A OR B)` form does not work, and matching is by word, so rows are post-filtered too."""
    clauses = " OR ".join(f'company:"{n.replace(chr(34), "")}"' for n in names)
    return f"{term} ({clauses})"


def plan_searches(conn: sqlite3.Connection, disc: dict[str, Any], search: dict[str, Any]) -> list[Search]:
    sites = [x for x in (disc.get("boards") or []) if x in SUPPORTED_SITES]
    terms = [t for t in (search.get("titles") or []) if isinstance(t, str) and t.strip()]
    location = (disc.get("boards_location") or "United States").strip().lower()
    plan = [Search(site, term, term, f"{site}|{term.strip().lower()}|{location}") for site in sites for term in terms]
    targets = target_companies(disc)
    if not targets:
        return plan
    target_sites = [x for x in (disc.get("target_boards") or ["linkedin", "indeed"]) if x in ("linkedin", "indeed")]
    if "linkedin" in target_sites:
        ids = sorted({t["linkedin_company_id"] for t in targets if "linkedin_company_id" in t})
        if ids:
            digest = hashlib.sha1(",".join(map(str, ids)).encode()).hexdigest()[:10]
            for term in terms:
                # One search per title covers every target company (LinkedIn f_C filter).
                plan.append(Search("linkedin", term, term, f"linkedin|{term.strip().lower()}|{location}|f_C:{digest}",
                                   extra={"linkedin_company_ids": ids}))
    if "indeed" in target_sites:
        size = max(1, int(disc.get("indeed_companies_per_query") or 6))
        batches = [targets[i:i + size] for i in range(0, len(targets), size)]
        indeed = []
        for term in terms:
            for batch in batches:
                q = indeed_company_query(term, [t["name"] for t in batch])
                indeed.append(Search("indeed", q, term, f"indeed|{q.lower()}|{location}", keep=company_matcher(batch)))
        cap = int(disc.get("indeed_target_searches_per_poll") or 6)
        if len(indeed) > cap:
            # Rotate: a different slice of (title x company batch) each poll keeps the request rate polite.
            cursor = int(db.kv_get(conn, "targets_indeed_cursor", "0") or 0) % len(indeed)
            indeed = (indeed[cursor:] + indeed[:cursor])[:cap]
            db.kv_set(conn, "targets_indeed_cursor", str((cursor + cap) % (len(batches) * len(terms))))
        plan.extend(indeed)
    return plan


def scan(conn: sqlite3.Connection, s=None, scrape: Callable[..., Any] | None = None,
         sleep: Callable[[float], None] = time.sleep, fetch_job: Callable[..., dict] | None = None) -> dict[str, Any]:
    """Run each planned board search once (titles x boards, then target-company searches). Returns boards_* stats."""
    s = s or settings()
    disc, search = s.section("discovery"), s.section("search")
    if scrape is None:
        from jobspy import scrape_jobs as scrape
    fetch_job = fetch_job or fetch_linkedin_job
    install_timestamp_capture()
    delay = disc.get("boards_delay_seconds") or [4, 10]
    backoff_minutes = float(disc.get("linkedin_backoff_minutes") or 60)
    window = window_ms(search)
    titles = TitleFilter.from_search(search)
    stats: dict[str, Any] = {"boards_rows": 0, "boards_new": 0, "boards_baseline": 0, "boards_exact": 0}
    errors: dict[str, str] = {}
    li_new: list[tuple[int, str]] = []
    t0 = time.time()
    calls = 0
    plan = plan_searches(conn, disc, search)
    targeted = sum(1 for sp in plan if sp.extra or sp.keep)
    if targeted:
        stats["boards_target_searches"] = targeted
        stats["boards_target_kept"] = stats["boards_target_dropped"] = 0
    for sp in plan:
        if sp.site == "linkedin" and _backoff_active(conn):
            stats["boards_linkedin_backoff"] = True
            continue
        if calls:
            sleep(random.uniform(float(delay[0]), float(delay[1])))
        calls += 1
        take_captured()
        try:
            df = scrape(**{**site_kwargs(sp.site, sp.term, disc, search), **sp.extra})
        except Exception as e:  # JobSpy normally reports errors in df.attrs; this is the fallback
            errors[sp.label] = str(e)[:300]
            if sp.site == "linkedin" and _rate_limited(str(e)):
                _set_backoff(conn, backoff_minutes)
                stats["boards_linkedin_backoff"] = True
            continue
        captured = take_captured()
        site_error = (getattr(df, "attrs", {}) or {}).get("errors", {}).get(sp.site)
        if site_error:
            errors[sp.label] = str(site_error)[:300]
        rows = df.to_dict("records") if hasattr(df, "to_dict") else list(df)
        if sp.keep:
            kept = [r for r in rows if sp.keep(r)]
            stats["boards_target_kept"] += len(kept)
            stats["boards_target_dropped"] += len(rows) - len(kept)
            rows = kept
        elif sp.extra:
            stats["boards_target_kept"] += len(rows)
        # Rows from a failed (partial) first search are parked too, but only a clean search sets the baseline.
        first_scan = not baseline_done(conn, "board", sp.key)
        now = db.now_ms()
        with db.tx(conn):
            for r in rows:
                job = map_board_row(r, sp.site, sp.title, captured)
                if not job:
                    continue
                stats["boards_rows"] += 1
                if job["posted_precision"] == "exact":
                    stats["boards_exact"] += 1
                job_id, inserted = db.upsert_job(conn, job_key(job["url"]), job)
                if not inserted:
                    continue
                stats["boards_new"] += 1
                if first_scan and apply_baseline(conn, job_id, job["posted_at"], job["posted_precision"], now, window):
                    stats["boards_baseline"] += 1
                    continue
                if sp.site == "linkedin" and titles.passes(job["title"]):
                    li_new.append((job_id, job["url"]))
            if first_scan and not site_error:
                mark_baseline_done(conn, "board", sp.key, now)
        if sp.site == "linkedin" and site_error and _rate_limited(site_error):
            _set_backoff(conn, backoff_minutes)
            stats["boards_linkedin_backoff"] = True
    if disc.get("linkedin_job_pages", False):
        stats["boards_linkedin_details"] = linkedin_details(conn, li_new, disc, stats, sleep, fetch_job, backoff_minutes)
    elif li_new:
        stats["boards_linkedin_unread"] = len(li_new)
    if errors:
        stats["boards_errors"] = errors
    stats["boards_seconds"] = round(time.time() - t0, 1)
    return stats


def linkedin_details(conn: sqlite3.Connection, jobs: list[tuple[int, str]], disc: dict[str, Any],
                     stats: dict[str, Any], sleep: Callable[[float], None], fetch_job: Callable[..., dict],
                     backoff_minutes: float) -> int:
    cap = int(disc.get("linkedin_max_details") or 15)
    delay = disc.get("linkedin_detail_delay_seconds") or [3, 7]
    done = 0
    for i, (job_id, url) in enumerate(jobs[:cap]):
        if _backoff_active(conn):
            break
        if i:
            sleep(random.uniform(float(delay[0]), float(delay[1])))
        try:
            d = fetch_job(url, disc.get("proxies") or None)
        except RateLimited:
            _set_backoff(conn, backoff_minutes)
            stats["boards_linkedin_backoff"] = True
            break
        except Exception as e:
            stats.setdefault("boards_linkedin_detail_errors", []).append(str(e)[:120])
            continue
        apply_linkedin_detail(conn, job_id, d)
        done += 1
    if len(jobs) > cap:
        stats["boards_linkedin_details_skipped"] = len(jobs) - cap
    return done
