"""SQLite ledger shared by every layer.

Job status flow:
  new -> filtered_out | candidate
  candidate -> low_score | matched           (score)
  matched -> tailored | tailor_failed        (tailor)
  matched -> awaiting_claims -> tailored | matched   (tailoring.hold_unapproved_claims; `ap claims review`)
  tailored -> applying -> applied | needs_user | failed | unconfirmed | dry_run
Jobs never leave `applied` or `unconfirmed`: a clicked-but-unconfirmed submit is never retried.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from .config import data_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY,
    url_key         TEXT NOT NULL UNIQUE,
    url             TEXT NOT NULL,
    apply_url       TEXT,
    source          TEXT NOT NULL,
    ats             TEXT NOT NULL DEFAULT 'other',
    company         TEXT,
    company_norm    TEXT,
    title           TEXT,
    title_norm      TEXT,
    location        TEXT,
    remote          INTEGER,
    description     TEXT,
    posted_at       INTEGER,
    posted_precision TEXT NOT NULL DEFAULT 'none',
    first_seen_at   INTEGER NOT NULL,
    fresh_at        INTEGER NOT NULL,
    salary_min      REAL,
    salary_max      REAL,
    salary_currency TEXT,
    easy_apply      INTEGER,
    raw_json        TEXT,
    status          TEXT NOT NULL DEFAULT 'new',
    status_reason   TEXT,
    score           REAL,
    score_json      TEXT,
    scored_at       INTEGER,
    tailored_dir    TEXT,
    tailored_at     INTEGER,
    attempts        INTEGER NOT NULL DEFAULT 0,
    locked_by       TEXT,
    locked_at       INTEGER,
    updated_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS jobs_fresh ON jobs(fresh_at);
CREATE INDEX IF NOT EXISTS jobs_company_title ON jobs(company_norm, title_norm);

CREATE TABLE IF NOT EXISTS applications (
    id           INTEGER PRIMARY KEY,
    job_id       INTEGER NOT NULL REFERENCES jobs(id),
    channel      TEXT NOT NULL,
    started_at   INTEGER NOT NULL,
    finished_at  INTEGER,
    result       TEXT,
    confirmation TEXT,
    error        TEXT,
    screenshot   TEXT,
    session_id   TEXT,
    worker       TEXT,
    duration_ms  INTEGER,
    details_json TEXT
);
CREATE INDEX IF NOT EXISTS applications_job ON applications(job_id);
CREATE INDEX IF NOT EXISTS applications_started ON applications(started_at);

CREATE TABLE IF NOT EXISTS needs_user (
    id          INTEGER PRIMARY KEY,
    job_id      INTEGER REFERENCES jobs(id),
    kind        TEXT NOT NULL,
    message     TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    resolved_at INTEGER,
    resolution  TEXT
);

CREATE TABLE IF NOT EXISTS accounts (
    host        TEXT PRIMARY KEY,
    email       TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    last_used_at INTEGER,
    status      TEXT NOT NULL DEFAULT 'active',
    note        TEXT
);

CREATE TABLE IF NOT EXISTS answer_log (
    id          INTEGER PRIMARY KEY,
    job_id      INTEGER REFERENCES jobs(id),
    question    TEXT NOT NULL,
    answer      TEXT,
    source      TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY,
    ts      INTEGER NOT NULL,
    kind    TEXT NOT NULL,
    job_id  INTEGER,
    message TEXT
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

TERMINAL_STATUSES = {"applied", "unconfirmed"}


def now_ms() -> int:
    return int(time.time() * 1000)


def norm(text: str | None) -> str:
    """Normalize a company or title for fuzzy duplicate detection."""
    t = (text or "").lower()
    t = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|gmbh|plc|the)\b\.?", " ", t)
    t = re.sub(r"\(.*?\)", " ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def db_path() -> Path:
    return data_path("autopilot.db")


def connect(path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or db_path(), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------- jobs

JOB_FIELDS = [
    "url", "apply_url", "source", "ats", "company", "title", "location", "remote",
    "description", "posted_at", "posted_precision", "salary_min", "salary_max",
    "salary_currency", "easy_apply", "raw_json",
]


def upsert_job(conn: sqlite3.Connection, url_key: str, job: dict[str, Any]) -> tuple[int, bool]:
    """Insert a job if its url_key is new. Returns (id, inserted).

    fresh_at = posted_at when the source gives an exact timestamp, else first_seen_at.
    Existing rows only get missing fields filled in; first_seen_at never moves.
    """
    ts = now_ms()
    row = conn.execute("SELECT * FROM jobs WHERE url_key=?", (url_key,)).fetchone()
    if row:
        updates = {k: job[k] for k in JOB_FIELDS if job.get(k) not in (None, "") and row[k] in (None, "")}
        if isinstance(updates.get("raw_json"), (dict, list)):
            updates["raw_json"] = json.dumps(updates["raw_json"], default=str)
        if updates:
            sets = ", ".join(f"{k}=?" for k in updates)
            conn.execute(f"UPDATE jobs SET {sets}, updated_at=? WHERE id=?", (*updates.values(), ts, row["id"]))
        return row["id"], False

    rec = {k: job.get(k) for k in JOB_FIELDS}
    if isinstance(rec.get("raw_json"), (dict, list)):
        rec["raw_json"] = json.dumps(rec["raw_json"], default=str)
    rec["posted_precision"] = rec.get("posted_precision") or ("exact" if rec.get("posted_at") else "none")
    exact = rec["posted_precision"] == "exact" and rec.get("posted_at")
    rec.update(
        url_key=url_key,
        company_norm=norm(rec.get("company")),
        title_norm=norm(rec.get("title")),
        first_seen_at=ts,
        fresh_at=int(rec["posted_at"]) if exact else ts,
        updated_at=ts,
        ats=rec.get("ats") or "other",
    )
    cols = ", ".join(rec)
    marks = ", ".join("?" for _ in rec)
    cur = conn.execute(f"INSERT INTO jobs ({cols}) VALUES ({marks})", tuple(rec.values()))
    return cur.lastrowid, True


def get_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def set_status(conn: sqlite3.Connection, job_id: int, status: str, reason: str | None = None, **fields: Any) -> None:
    fields = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in fields.items()}
    sets = "".join(f", {k}=?" for k in fields)
    conn.execute(
        f"UPDATE jobs SET status=?, status_reason=?, updated_at=?{sets} WHERE id=?",
        (status, reason, now_ms(), *fields.values(), job_id),
    )


def jobs_with_status(conn: sqlite3.Connection, status: str, limit: int = 100) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM jobs WHERE status=? ORDER BY fresh_at DESC LIMIT ?", (status, limit)
    ).fetchall()


def already_applied_similar(conn: sqlite3.Connection, job: sqlite3.Row, days: int = 30) -> sqlite3.Row | None:
    """Same company + same normalized title applied in the last `days` (e.g. LinkedIn and Greenhouse copies)."""
    since = now_ms() - days * 86_400_000
    return conn.execute(
        """SELECT j.* FROM jobs j JOIN applications a ON a.job_id=j.id
           WHERE j.id != ? AND j.company_norm=? AND j.title_norm=?
             AND a.result IN ('applied','unconfirmed') AND a.started_at>=? LIMIT 1""",
        (job["id"], job["company_norm"], job["title_norm"], since),
    ).fetchone()


def claim_next_for_apply(conn: sqlite3.Connection, worker: str, channels: list[str], stale_minutes: int = 60,
                         exclude: Iterable[int] = ()) -> sqlite3.Row | None:
    """Atomically take the freshest tailored job on an enabled channel."""
    if not channels:
        return None
    ts = now_ms()
    marks = ",".join("?" for _ in channels)
    with tx(conn):
        # Release locks from crashed workers (never re-runs a job that reached a terminal status).
        conn.execute(
            "UPDATE jobs SET status='tailored', locked_by=NULL, locked_at=NULL WHERE status='applying' AND locked_at < ?",
            (ts - stale_minutes * 60_000,),
        )
        skip = [int(x) for x in exclude]
        not_in = f" AND id NOT IN ({','.join('?' for _ in skip)})" if skip else ""
        row = conn.execute(
            f"""SELECT id FROM jobs WHERE status='tailored' AND ats IN ({marks}){not_in}
                ORDER BY score DESC, fresh_at DESC LIMIT 1""",
            (*channels, *skip),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE jobs SET status='applying', locked_by=?, locked_at=?, attempts=attempts+1, updated_at=? WHERE id=?",
            (worker, ts, ts, row["id"]),
        )
    return get_job(conn, row["id"])


# ---------------------------------------------------------------- applications & caps

def start_application(conn: sqlite3.Connection, job_id: int, channel: str, worker: str) -> int:
    cur = conn.execute(
        "INSERT INTO applications (job_id, channel, started_at, worker) VALUES (?,?,?,?)",
        (job_id, channel, now_ms(), worker),
    )
    return cur.lastrowid


def finish_application(conn: sqlite3.Connection, app_id: int, result: str, **fields: Any) -> None:
    fields = {k: (json.dumps(v, default=str) if isinstance(v, (dict, list)) else v) for k, v in fields.items()}
    row = conn.execute("SELECT started_at FROM applications WHERE id=?", (app_id,)).fetchone()
    ts = now_ms()
    sets = "".join(f", {k}=?" for k in fields)
    conn.execute(
        f"UPDATE applications SET result=?, finished_at=?, duration_ms=?{sets} WHERE id=?",
        (result, ts, ts - row["started_at"], *fields.values(), app_id),
    )


def _midnight_ms() -> int:
    lt = time.localtime()
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)) * 1000)


def applied_today(conn: sqlite3.Connection, channel: str | None = None, company_norm: str | None = None) -> int:
    q = """SELECT COUNT(*) FROM applications a JOIN jobs j ON j.id=a.job_id
           WHERE a.result IN ('applied','unconfirmed') AND a.started_at>=?"""
    args: list[Any] = [_midnight_ms()]
    if channel:
        q += " AND a.channel=?"
        args.append(channel)
    if company_norm:
        q += " AND j.company_norm=?"
        args.append(company_norm)
    return conn.execute(q, args).fetchone()[0]


# ---------------------------------------------------------------- needs-you, events, answers, kv

def add_needs_user(conn: sqlite3.Connection, job_id: int | None, kind: str, message: str) -> int:
    cur = conn.execute(
        "INSERT INTO needs_user (job_id, kind, message, created_at) VALUES (?,?,?,?)",
        (job_id, kind, message, now_ms()),
    )
    return cur.lastrowid


def open_needs_user(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT n.*, j.company, j.title, j.url FROM needs_user n LEFT JOIN jobs j ON j.id=n.job_id
           WHERE n.resolved_at IS NULL ORDER BY n.created_at DESC"""
    ).fetchall()


def resolve_needs_user(conn: sqlite3.Connection, item_id: int, resolution: str) -> None:
    conn.execute("UPDATE needs_user SET resolved_at=?, resolution=? WHERE id=?", (now_ms(), resolution, item_id))


def log_event(conn: sqlite3.Connection, kind: str, message: str, job_id: int | None = None) -> None:
    conn.execute("INSERT INTO events (ts, kind, job_id, message) VALUES (?,?,?,?)", (now_ms(), kind, job_id, message))


def log_answer(conn: sqlite3.Connection, job_id: int | None, question: str, answer: str | None, source: str) -> None:
    conn.execute(
        "INSERT INTO answer_log (job_id, question, answer, source, created_at) VALUES (?,?,?,?,?)",
        (job_id, question, answer, source, now_ms()),
    )


def kv_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
