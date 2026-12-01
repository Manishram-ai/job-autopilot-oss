"""Follow tracking redirects on apply links so the real applicant system is known.

Job boards wrap employer links in click trackers (Appcast, Indeed clk, grnh.se, smrtr.io, ...). Only fresh candidates
are resolved, one request each, so this stays cheap.
"""

from __future__ import annotations

import sqlite3
import urllib.request
from urllib.parse import urlsplit

from .. import db
from ..ats import detect_ats, url_key

REDIRECTORS = ("appcast.io", "grnh.se", "smrtr.io", "indeed.com/rc/clk", "indeed.com/pagead", "lnkd.in",
               "jobs.lever.co/", "click.", "track.", "redirect", "jobsyn", "apply.workable.com/j/")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def final_url(url: str, timeout: int = 12) -> str | None:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.geturl()
    except urllib.error.HTTPError as e:  # a 403 from a bot wall still tells us where we ended up
        return e.geturl() if e.geturl() != url else None
    except Exception:
        return None


def resolve_candidates(conn: sqlite3.Connection, limit: int = 40) -> dict[str, int]:
    rows = conn.execute(
        "SELECT id, apply_url FROM jobs WHERE status='candidate' AND ats IN ('other','indeed') AND apply_url IS NOT NULL "
        "ORDER BY fresh_at DESC LIMIT ?", (limit,)).fetchall()
    stats = {"resolve_tried": 0, "resolve_rerouted": 0}
    for row in rows:
        url = row["apply_url"]
        if not any(r in url for r in REDIRECTORS) and detect_ats(url) != "other":
            continue
        stats["resolve_tried"] += 1
        final = final_url(url)
        if not final or urlsplit(final).netloc == urlsplit(url).netloc:
            continue
        ats = detect_ats(final)
        if ats not in ("other", "indeed", "linkedin"):
            conn.execute("UPDATE jobs SET apply_url=?, ats=?, updated_at=? WHERE id=?", (final, ats, db.now_ms(), row["id"]))
            db.log_event(conn, "resolved", f"{url_key(url)[:60]} -> {ats}", row["id"])
            stats["resolve_rerouted"] += 1
        else:
            conn.execute("UPDATE jobs SET apply_url=?, updated_at=? WHERE id=?", (final, db.now_ms(), row["id"]))
    return stats
