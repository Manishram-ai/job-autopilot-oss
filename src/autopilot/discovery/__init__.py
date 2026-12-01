"""Job discovery: company career pages (scripts/scan_ats.mjs) and job boards (JobSpy), then a cheap prefilter.

    stats = run_discovery(conn, ats=True, boards=True)   # inserts new jobs with status 'new'
    stats.update(prefilter(conn))                        # 'new' -> 'candidate' | 'filtered_out'

No LLM is involved anywhere in this package.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..config import settings
from .portals import add_company, load_portals
from .prefilter import prefilter as _prefilter

__all__ = ["run_discovery", "prefilter", "add_company", "load_portals"]


def run_discovery(conn: sqlite3.Connection, ats: bool, boards: bool) -> dict[str, Any]:
    """Scan whatever is asked for and insert new postings. Returns a flat stats dict."""
    s = settings()
    stats: dict[str, Any] = {}
    if ats:
        from . import ats_scan
        try:
            stats.update(ats_scan.scan(conn, s))
        except Exception as e:  # one broken layer must not stop the other
            stats["ats_error"] = f"{type(e).__name__}: {e}"[:300]
        if (s.section("discovery").get("simplify") or {}).get("enabled"):
            from . import simplify
            try:
                stats.update(simplify.scan(conn, s))
            except Exception as e:
                stats["simplify_error"] = f"{type(e).__name__}: {e}"[:300]
    if boards:
        from . import boards as board_scan
        try:
            stats.update(board_scan.scan(conn, s))
        except Exception as e:
            stats["boards_error"] = f"{type(e).__name__}: {e}"[:300]
    return stats


def prefilter(conn: sqlite3.Connection) -> dict[str, int]:
    """Triage status='new' jobs, then resolve tracking-redirect apply links of the survivors."""
    stats = _prefilter(conn)
    try:
        from .resolve import resolve_candidates
        stats.update(resolve_candidates(conn))
    except Exception as e:  # never let link resolution break discovery
        stats["resolve_error"] = f"{type(e).__name__}: {e}"[:200]
    return stats
