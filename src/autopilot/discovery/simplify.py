"""SimplifyJobs' public New-Grad-Positions list: active new-grad postings with direct company links.

Only the list's public JSON is read (data, no code). A listing goes into the ledger once its description has been
read through the employer's public job API (Workday, Ashby, Greenhouse, Lever) or the page's static HTML, never
through Chrome, which belongs to the apply step. `per_scan` caps how many are read each discover tick, so a backlog
fills in over a few ticks. New-grad roles stay open for weeks, so these postings stay eligible for `max_age_days`
instead of the short window the other sources use (see prefilter).
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from typing import Any

from .. import config, db
from ..ats import detect_ats
from . import manual
from .common import TitleFilter, job_key, location_reason
from .prefilter import company_reason

LISTINGS_URL = "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json"
SOURCE = "simplify"
DEFAULTS = {"enabled": False, "max_age_days": 30, "categories": ["Software", "AI/ML/Data"], "per_scan": 40,
            "poll_minutes": 30}
MIN_TEXT = 400  # a page with less readable text than this is a script shell; its description comes from the list
READERS = (manual._workday, manual._ashby, manual._greenhouse, manual._lever)


def options(disc: dict[str, Any]) -> dict[str, Any]:
    return {**DEFAULTS, **(disc.get("simplify") or {})}


def load_listings(conn: sqlite3.Connection, opts: dict[str, Any], fetch=None) -> list[dict]:
    """The list, from a local copy refreshed at most every poll_minutes (with an ETag, so an unchanged list costs
    one small request). A failed refresh falls back to the copy."""
    cache = config.data_path("cache", "simplify_listings.json")
    fresh = time.time() - float(db.kv_get(conn, "simplify_fetched_at", "0") or 0) < float(opts["poll_minutes"]) * 60
    if cache.exists() and fresh:
        return json.loads(cache.read_text())
    try:
        etag = db.kv_get(conn, "simplify_etag") if cache.exists() else None
        status, body, new_etag = (fetch or _fetch_list)(etag)
        if status == 200:
            data = json.loads(body)
            cache.write_text(body if isinstance(body, str) else body.decode())
            db.kv_set(conn, "simplify_etag", new_etag or "")
        else:  # 304: unchanged
            data = json.loads(cache.read_text())
        db.kv_set(conn, "simplify_fetched_at", str(time.time()))
        return data
    except Exception:
        if cache.exists():
            return json.loads(cache.read_text())
        raise


def _fetch_list(etag: str | None) -> tuple[int, bytes, str | None]:
    headers = {"User-Agent": manual.UA}
    if etag:
        headers["If-None-Match"] = etag
    try:
        with urllib.request.urlopen(urllib.request.Request(LISTINGS_URL, headers=headers), timeout=60) as r:
            return r.status, r.read(), r.headers.get("ETag")
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return 304, b"", etag
        raise


def wanted(listings: list[dict], opts: dict[str, Any], now_s: float) -> list[dict]:
    """Active, visible listings in the chosen categories posted within max_age_days, newest first."""
    cats = set(opts["categories"] or [])
    max_age = float(opts["max_age_days"]) * 86_400
    out = [x for x in listings
           if x.get("active") and x.get("is_visible", True) and x.get("url")
           and (not cats or x.get("category") in cats) and now_s - float(x.get("date_posted") or 0) <= max_age]
    return sorted(out, key=lambda x: -float(x.get("date_posted") or 0))


def _static(url: str) -> dict | None:
    """The page's own HTML, for job sites that render server-side (iCIMS, BambooHR, JazzHR, Workable, ...)."""
    req = urllib.request.Request(url, headers={"User-Agent": manual.UA, "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=20) as r:
        page = r.read(3_000_000).decode("utf-8", "replace")
        final = r.geturl()
    page = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", page)
    text = manual.html_to_text(page)
    if len(text) < MIN_TEXT:
        return None
    return {"url": final, "description": text[:30000]}


def read_posting(url: str) -> dict | None:
    """The employer's posting (description and all) or None when it can't be read without a browser."""
    for read in READERS:
        got = read(url)
        if got:
            return got
    return _static(url)


def to_job(x: dict, got: dict | None) -> dict[str, Any]:
    locations = "; ".join(x.get("locations") or [])
    note = (f"Listed as a new-grad role on SimplifyJobs (category {x.get('category')}; degrees "
            f"{', '.join(x.get('degrees') or []) or 'not stated'}; sponsorship: {x.get('sponsorship') or 'not stated'}).")
    desc = (got or {}).get("description") or ""
    job = {
        "url": x["url"], "apply_url": x["url"], "source": SOURCE, "ats": detect_ats(x["url"]),
        "company": x.get("company_name"), "title": x.get("title"), "location": locations or None,
        "description": f"{note}\n\n{desc}" if desc else note + " The posting's text could not be read without a browser.",
        "posted_at": int(float(x["date_posted"]) * 1000), "posted_precision": "exact",
        "raw_json": {"simplify_id": x.get("id"), "category": x.get("category"), "sponsorship": x.get("sponsorship"),
                     "degrees": x.get("degrees"), "description_read": bool(desc)},
    }
    for k in ("location", "remote"):  # the employer's own fields win over the list's
        if got and got.get(k) not in (None, ""):
            job[k] = got[k]
    return job


def scan(conn: sqlite3.Connection, s, fetch=None, reader=None) -> dict[str, Any]:
    disc, search = s.section("discovery"), s.section("search")
    opts = options(disc)
    if not opts.get("enabled"):
        return {}
    listings = wanted(load_listings(conn, opts, fetch), opts, time.time())
    titles = TitleFilter.from_search(search)
    stats = {"simplify_listed": len(listings), "simplify_new": 0, "simplify_unread": 0, "simplify_closed": 0}
    budget = int(opts["per_scan"])
    for x in listings:
        if budget <= 0:
            break
        key = job_key(x["url"])
        if conn.execute("SELECT 1 FROM jobs WHERE url_key=?", (key,)).fetchone():
            continue
        probe = {"company": x.get("company_name"), "url": x["url"], "apply_url": x["url"]}
        # Skip, without spending a page read, what the prefilter would drop anyway; nothing is stored, so a later
        # config change can still let it through.
        if (company_reason(probe, search) or titles.reason(x.get("title"))
                or location_reason("; ".join(x.get("locations") or []) or None, None, search)):
            continue
        budget -= 1
        try:
            got = (reader or read_posting)(x["url"])
        except (LookupError, urllib.error.HTTPError) as e:
            if isinstance(e, urllib.error.HTTPError) and e.code not in (404, 410):
                got = None  # blocked or flaky: keep the listing with the list's own details
            else:
                # The employer took it down although the list still shows it: remember it so it isn't read again.
                jid, _ = db.upsert_job(conn, key, to_job(x, None))
                db.set_status(conn, jid, "filtered_out", "closed")
                stats["simplify_closed"] += 1
                continue
        except Exception:
            got = None
        jid, inserted = db.upsert_job(conn, key, to_job(x, got))
        if inserted:
            stats["simplify_new"] += 1
            stats["simplify_unread"] += 0 if got and got.get("description") else 1
    return stats
