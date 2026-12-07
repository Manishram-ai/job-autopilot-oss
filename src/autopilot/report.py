"""Daily report: the funnel from postings to applications, what went wrong, and what to change next.

`ap report` prints today's report and writes data/reports/<date>.md. The nightly launchd job runs it with --notify.
Suggestions are rule-based and say which knob to turn; nothing changes automatically.
"""

from __future__ import annotations

import glob
import json
import os
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from . import db
from .llm import engine_label
from .config import data_path, settings

# When all of these hold for 3 days in a row, the report says it is safe to raise the daily cap.
RAISE_RULES = {
    "min_days_at_goal": 3,
    "min_confirm_rate": 0.85,   # applied / (applied + unconfirmed + failed)
    "max_needs_you_share": 0.25,
}


def _day_bounds(day: date) -> tuple[int, int]:
    start = int(time.mktime(day.timetuple()) * 1000)
    return start, start + 86_400_000


def day_stats(conn, day: date) -> dict:
    lo, hi = _day_bounds(day)
    q = lambda sql, *a: conn.execute(sql, (lo, hi, *a)).fetchall()  # noqa: E731
    one = lambda sql, *a: conn.execute(sql, (lo, hi, *a)).fetchone()[0]  # noqa: E731
    s: dict = {"date": day.isoformat()}
    s["new_postings"] = one("SELECT COUNT(*) FROM jobs WHERE first_seen_at>=? AND first_seen_at<? "
                            "AND NOT (status='filtered_out' AND status_reason='baseline')")
    s["filtered"] = dict(q("SELECT status_reason, COUNT(*) FROM jobs WHERE first_seen_at>=? AND first_seen_at<? "
                           "AND status='filtered_out' AND status_reason!='baseline' GROUP BY status_reason"))
    s["scored"] = one("SELECT COUNT(*) FROM jobs WHERE scored_at>=? AND scored_at<?")
    min_score = float(settings().section("scoring").get("min_score", 70))
    s["matched"] = one("SELECT COUNT(*) FROM jobs WHERE scored_at>=? AND scored_at<? AND score>=?", min_score)
    s["near_miss"] = one("SELECT COUNT(*) FROM jobs WHERE scored_at>=? AND scored_at<? AND score>=? AND score<?",
                         min_score - 10, min_score)
    s["tailored"] = one("SELECT COUNT(*) FROM jobs WHERE tailored_at>=? AND tailored_at<?")
    rows = q("SELECT a.result, a.channel, a.duration_ms, a.error, j.company FROM applications a JOIN jobs j ON j.id=a.job_id "
             "WHERE a.started_at>=? AND a.started_at<? AND a.result IS NOT NULL")
    results = Counter(r["result"] for r in rows)
    s["applications"] = dict(results)
    s["applied"] = results.get("applied", 0) + results.get("unconfirmed", 0)
    s["by_channel"] = dict(Counter(r["channel"] for r in rows if r["result"] in ("applied", "unconfirmed")))
    applied_ms = [r["duration_ms"] for r in rows if r["result"] == "applied" and r["duration_ms"]]
    s["avg_apply_minutes"] = round(sum(applied_ms) / len(applied_ms) / 60000, 1) if applied_ms else None
    s["failed_by_channel"] = dict(Counter(r["channel"] for r in rows if r["result"] in ("failed", "needs_user")))
    s["needs_you"] = dict(q("SELECT kind, COUNT(*) FROM needs_user WHERE created_at>=? AND created_at<? GROUP BY kind"))
    s["open_needs_you"] = conn.execute("SELECT COUNT(*) FROM needs_user WHERE resolved_at IS NULL").fetchone()[0]
    dealbreakers: Counter = Counter()
    for (sj,) in q("SELECT score_json FROM jobs WHERE scored_at>=? AND scored_at<? AND score_json IS NOT NULL"):
        try:
            for d in (json.loads(sj).get("dealbreakers") or []):
                dealbreakers[d.get("type", "other")] += 1
        except Exception:
            pass
    s["dealbreakers"] = dict(dealbreakers.most_common(6))
    s["usage_limited"] = one("SELECT COUNT(*) FROM events WHERE ts>=? AND ts<? AND kind='usage_limited'")
    s["queue"] = dict(conn.execute("SELECT status, COUNT(*) FROM jobs WHERE status IN "
                                   "('candidate','matched','tailored') GROUP BY status").fetchall())
    s["claude"] = _claude_usage(lo, hi)
    return s


def _claude_usage(lo: int, hi: int) -> dict:
    calls, cost, by_kind = 0, 0.0, Counter()
    for f in glob.glob(str(data_path("logs", "llm", "x").parent / "*.json")):
        mt = os.path.getmtime(f) * 1000
        if not (lo <= mt < hi):
            continue
        calls += 1
        by_kind[Path(f).name.split("-")[0]] += 1
        try:
            cost += float(json.load(open(f)).get("total_cost_usd") or 0)
        except Exception:
            pass
    return {"calls": calls, "by_kind": dict(by_kind), "api_equivalent_usd": round(cost, 2)}


def suggestions(s: dict, goal: int) -> list[str]:
    out = []
    apps = s["applications"]
    attempts = sum(apps.get(k, 0) for k in ("applied", "unconfirmed", "failed", "needs_user"))
    supply = s["matched"]
    if s["applied"] < goal:
        if supply + s["queue"].get("tailored", 0) + s["queue"].get("matched", 0) < goal:
            out.append(f"Supply is the bottleneck: only {supply} jobs scored >= threshold today vs a goal of {goal}. "
                       f"{s['near_miss']} scored within 10 points below: lowering scoring.min_score by 5 would add "
                       f"some; adding titles, target_companies or portals adds more.")
        else:
            out.append("Enough matches but not enough sent: check `ap needs list`, failures by channel below, and "
                       "whether the background schedule ran all day (`launchctl list | grep job-autopilot`).")
    if attempts:
        confirm = s["applied"] / attempts
        if confirm < RAISE_RULES["min_confirm_rate"]:
            worst = max(s["failed_by_channel"].items(), key=lambda kv: kv[1], default=(None, 0))
            out.append(f"Only {confirm:.0%} of attempts were confirmed. Worst channel: {worst[0]} ({worst[1]}). "
                       f"Read data/runs/<job>/agent-result.json for that channel and fix its playbook.")
    nk = s["needs_you"]
    if nk:
        top = max(nk.items(), key=lambda kv: kv[1])
        out.append(f"Most common needs-you reason: {top[0]} ({top[1]}x). "
                   + {"captcha": "Solve them with `ap needs open/done`; set notify.ntfy_topic so you hear about them.",
                      "login": "A site rejected the account sign-in; check `ap needs list` for which one.",
                      "never_answer": "A question on your never-answer list came up; answer it once in config/answers.yaml if you're comfortable.",
                      "missing_info": "Add the missing fact to config/profile.yaml or config/answers.yaml.",
                      "claims_review": "Jobs are waiting for you to approve new numbers: run `ap claims review`.",
                      }.get(top[0], "See `ap needs list`."))
    db_ = s["dealbreakers"]
    if db_.get("seniority", 0) + db_.get("years_experience", 0) > max(3, s["scored"] // 3):
        out.append("Many scored jobs were too senior: tighten search.title_exclude so they're dropped before scoring "
                   "(saves Claude usage).")
    if s["usage_limited"]:
        out.append(f"Claude usage limit hit {s['usage_limited']}x: the autopilot paused 30 min each time. Fewer scoring "
                   "calls (tighter title filters) or a higher Claude plan lets it apply more.")
    if not out:
        out.append("On track. No changes needed.")
    return out


def ready_to_raise(conn, goal: int) -> tuple[bool, str]:
    days = [date.today() - timedelta(days=i) for i in range(1, RAISE_RULES["min_days_at_goal"] + 1)]
    for d in days:
        s = day_stats(conn, d)
        attempts = sum(s["applications"].get(k, 0) for k in ("applied", "unconfirmed", "failed", "needs_user"))
        if s["applied"] < goal:
            return False, f"{d}: applied {s['applied']} < goal {goal}"
        if attempts and s["applied"] / attempts < RAISE_RULES["min_confirm_rate"]:
            return False, f"{d}: confirm rate {s['applied'] / attempts:.0%}"
        if attempts and sum(s["needs_you"].values()) / attempts > RAISE_RULES["max_needs_you_share"]:
            return False, f"{d}: too many needs-you items"
    return True, f"goal met with clean runs for {len(days)} days"


def render(s: dict, goal: int, raise_check: tuple[bool, str]) -> str:
    pct = f"{s['applied'] / goal:.0%}" if goal else "-"
    lines = [
        f"# Job autopilot report: {s['date']}",
        "",
        f"**Applied: {s['applied']} / {goal}** ({pct} of goal)  by channel: {s['by_channel'] or '-'}",
        "",
        "## Funnel",
        f"- New postings seen: {s['new_postings']}",
        f"- Filtered out before scoring: {sum(s['filtered'].values())} {s['filtered'] or ''}",
        f"- Scored: {s['scored']}  -> matched (>= threshold): {s['matched']}  near misses: {s['near_miss']}",
        f"- Tailored: {s['tailored']}",
        f"- Application results: {s['applications'] or '-'}  avg minutes per sent application: {s['avg_apply_minutes']}",
        f"- Queue now: {s['queue'] or 'empty'}",
        "",
        "## Problems",
        f"- Needs you (today): {s['needs_you'] or 'none'}  open now: {s['open_needs_you']}",
        f"- Failures by channel: {s['failed_by_channel'] or 'none'}",
        f"- Top dealbreakers when scoring: {s['dealbreakers'] or 'none'}",
        f"- {engine_label()} usage: {s['claude']['calls']} calls {s['claude']['by_kind']} "
        f"(API-equivalent ${s['claude']['api_equivalent_usd']}; on your subscription this is quota, not money). "
        f"Usage-limit pauses: {s['usage_limited']}",
        "",
        "## What to improve",
        *[f"- {x}" for x in suggestions(s, goal)],
        "",
        "## Raising the goal",
        f"- Ready to raise the daily cap: {'YES' if raise_check[0] else 'not yet'} ({raise_check[1]}).",
        f"- Rule: {RAISE_RULES['min_days_at_goal']} days in a row at goal, >= {RAISE_RULES['min_confirm_rate']:.0%} "
        f"confirmed, <= {RAISE_RULES['max_needs_you_share']:.0%} needing you. Then set apply.daily_cap.total "
        f"(LinkedIn stays at daily_cap.linkedin).",
    ]
    return "\n".join(lines) + "\n"


def run_report(day: date | None = None, notify_phone: bool = False) -> tuple[str, Path]:
    conn = db.connect()
    day = day or date.today()
    goal = int((settings().section("apply").get("daily_cap") or {}).get("total", 30))
    s = day_stats(conn, day)
    text = render(s, goal, ready_to_raise(conn, goal))
    path = data_path("reports", f"{day.isoformat()}.md")
    path.write_text(text)
    if notify_phone:
        from .notify import notify
        tips = suggestions(s, goal)
        notify("report", f"Applied {s['applied']}/{goal} today",
               f"Matched {s['matched']}, tailored {s['tailored']}, needs you {s['open_needs_you']}.\n{tips[0][:250]}")
    return text, path
