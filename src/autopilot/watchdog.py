"""Self-healing for the background autopilot.

The discover tick runs this every few minutes. It notices when the apply worker has stalled and fixes it, so the
person never has to find out by looking:
- a job left in 'applying' with no apply run alive (the run died before recording a result) goes back to the queue;
- an apply cycle that has not started for STALL_MINUTES (launchd or Task Scheduler skipped it) is started again.
Every fix is logged as a 'watchdog' event and sent as a notification.
"""

from __future__ import annotations

import os
import subprocess
import time

from . import db
from .config import data_path, settings
from .osutil import IS_WINDOWS, NO_WINDOW, try_lock, unlock

STALL_MINUTES = 12
APPLY_AGENT = "com.job-autopilot.apply"
WINDOWS_TASK_FOLDER = "\\job-autopilot\\"


def apply_tick_running() -> bool:
    """True while an `ap tick --stage apply` holds its lock."""
    path = data_path("locks", "tick-apply.lock")
    if not path.exists():
        return False
    with open(path, "a") as f:
        if not try_lock(f):
            return True
        unlock(f)
        return False


def _paused(conn) -> bool:
    now = time.time()
    return any(float(db.kv_get(conn, k, "0") or 0) > now
               for k in ("paused_until", "llm_backoff_until", "login_hold_until"))


def _launchctl(*args: str, timeout: int = 15) -> bool:
    try:
        return subprocess.run(["launchctl", *args], capture_output=True, timeout=timeout).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def _kickstart() -> bool:
    if IS_WINDOWS:  # Task Scheduler: start the apply task now (it ignores the request if one is running)
        try:
            return subprocess.run(["schtasks", "/Run", "/TN", WINDOWS_TASK_FOLDER + "apply"], capture_output=True,
                                  timeout=30, creationflags=NO_WINDOW).returncode == 0
        except subprocess.TimeoutExpired:
            return False
    # `launchctl kickstart` blocks on a KeepAlive job that launchd keeps in "spawn scheduled" (seen 2026-11-23: no
    # spawn for 7+ minutes and kickstart hung). Reloading the agent spawns it at once through RunAtLoad, so fall back
    # to that. Only called while no apply tick holds its lock, so the reload never stops a run.
    domain = f"gui/{os.getuid()}"
    if _launchctl("kickstart", f"{domain}/{APPLY_AGENT}"):
        return True
    plist = os.path.expanduser(f"~/Library/LaunchAgents/{APPLY_AGENT}.plist")
    _launchctl("bootout", f"{domain}/{APPLY_AGENT}")
    return _launchctl("bootstrap", domain, plist)


def check(conn, now: float | None = None, running: bool | None = None, kickstart=_kickstart) -> list[str]:
    """Find and fix stalls. Returns what was fixed (empty when all is well)."""
    now = now or time.time()
    a = settings().section("apply")
    if not a.get("enabled") or a.get("dry_run", True) or _paused(conn):
        return []
    running = apply_tick_running() if running is None else running
    fixed: list[str] = []

    if not running:
        # A job stays 'applying' only while a run works on it. Allow the agent's timeout plus a security-code wait
        # (a run waiting for a code has an open security_code item and is left alone).
        limit_ms = (float(a.get("timeout_minutes", 12)) + 8) * 60_000
        rows = conn.execute(
            """SELECT j.id, j.company FROM jobs j WHERE j.status='applying' AND j.locked_at < ?
               AND NOT EXISTS (SELECT 1 FROM needs_user n WHERE n.job_id=j.id AND n.kind='security_code'
                               AND n.resolved_at IS NULL)
               AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.job_id=j.id AND a.started_at >= j.locked_at
                               AND a.result IN ('applied','unconfirmed'))""",
            (now * 1000 - limit_ms,)).fetchall()
        for r in rows:
            db.set_status(conn, r["id"], "tailored", "watchdog: the apply run stopped before recording a result",
                          locked_by=None, locked_at=None)
            fixed.append(f"released stuck job {r['id']} ({r['company']})")

        last = float(db.kv_get(conn, "apply_tick_at", "0") or 0)
        if last and now - last > STALL_MINUTES * 60:
            ok = kickstart()
            fixed.append(f"apply had not run for {int((now - last) // 60)} min: "
                         f"{'restarted it' if ok else 'restart failed'}")

    for msg in fixed:
        db.log_event(conn, "watchdog", msg)
    if fixed:
        try:
            from .notify import notify
            notify("needs_you", "Autopilot fixed a stall", "; ".join(fixed)[:300])
        except Exception:
            pass
    return fixed
