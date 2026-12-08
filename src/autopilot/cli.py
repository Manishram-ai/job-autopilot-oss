"""`ap` command line."""

from __future__ import annotations

import json
import urllib.parse
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import db
from .config import CONFIG_DIR, ROOT, data_path, ensure_config_files, settings
from .osutil import IS_MAC, IS_WINDOWS, chrome_path, open_path, try_lock

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Job search autopilot run by Claude Code or Codex.")
needs_app = typer.Typer(help="Things the autopilot could not finish without you.")
claims_app = typer.Typer(help="Approve or reject numbers the tailoring step introduced.")
secret_app = typer.Typer(help="Store secrets in macOS Keychain or Windows Credential Manager.")
schedule_app = typer.Typer(help="Run the autopilot in the background (launchd on macOS, Task Scheduler on Windows).")
app.add_typer(needs_app, name="needs")
app.add_typer(claims_app, name="claims")
app.add_typer(secret_app, name="secret")
app.add_typer(schedule_app, name="schedule")
console = Console()


def _conn():
    return db.connect()


def _ago(ms: int | None) -> str:
    if not ms:
        return "-"
    mins = (time.time() * 1000 - ms) / 60000
    if mins < 60:
        return f"{mins:.0f}m"
    if mins < 48 * 60:
        return f"{mins / 60:.0f}h"
    return f"{mins / 1440:.0f}d"


# ------------------------------------------------------------------ setup

@app.command()
def init(resume: Optional[Path] = typer.Option(None, help="Your current resume (PDF, DOCX, MD or TXT) to convert into config/resume.yaml."),
         engine: Optional[str] = typer.Option(None, help="AI engine for everything, including this import: claude or codex.")):
    """Create your config files from the examples and (optionally) import your resume."""
    created = ensure_config_files()
    if engine:
        _set_engine(engine)
    portals = CONFIG_DIR / "portals.yml"
    if not portals.exists() and (CONFIG_DIR / "portals.example.yml").exists():
        shutil.copyfile(CONFIG_DIR / "portals.example.yml", portals)
        created.append("portals")
    for name in created:
        console.print(f"created config/{name}.yaml" if name != "portals" else "created config/portals.yml")
    if resume:
        from .tailor import import_resume
        out = import_resume(resume)
        console.print(f"[green]Imported resume into {out}[/green]. Check it: every tailored version is built from it.")
    _conn().close()
    console.print("Next: edit config/profile.yaml, config/search.yaml and config/resume.yaml, then run [bold]ap doctor[/bold].")


def _set_engine(engine: str) -> None:
    """Write llm.engine into config/search.yaml, keeping its comments."""
    import re

    from .llm import ENGINES

    engine = engine.strip().lower()
    if engine not in ENGINES:
        console.print(f"[red]Unknown engine {engine!r}: use {' or '.join(ENGINES)}.[/red]")
        raise typer.Exit(1)
    path = CONFIG_DIR / "search.yaml"
    text = path.read_text(encoding="utf-8")
    if re.search(r"(?m)^llm:\s*$", text):
        text = re.sub(r"(?m)^(llm:\s*\n(?:[ \t]*#.*\n)*?[ \t]+engine:[ \t]*)\S+", lambda m: m.group(1) + engine, text, count=1)
    else:
        text = f"llm:\n  engine: {engine}\n\n" + text
    path.write_text(text, encoding="utf-8")
    console.print(f"AI engine: [bold]{engine}[/bold] (config/search.yaml -> llm.engine)")


@app.command()
def doctor():
    """Check that everything the autopilot needs is installed and configured."""
    from .llm import auth_ok
    from .secrets import get_secret

    s = settings()
    checks: list[tuple[str, bool, str]] = []
    from .llm import engine_label, login_hint

    checks.append((f"{engine_label()} CLI signed in", auth_ok(), f"run: {login_hint()}"))
    if engine_label() == "Codex":
        from .llm import CODEX_TESTED_VERSION, codex_version

        ver = codex_version() or "not found"
        checks.append((f"Codex CLI version {ver}", ver.startswith(CODEX_TESTED_VERSION),
                       f"tested with {CODEX_TESTED_VERSION}.x; other versions may reject a lockdown setting "
                       "(calls then fail loudly, never run unlocked)"))
    checks.append(("Node.js 20+", _node_ok(), "install Node 20+ (career page scanners)"))
    checks.append(("macOS or Windows", IS_MAC or IS_WINDOWS, "this OS is not supported (no secret store or scheduler)"))
    checks.append(("Google Chrome", chrome_path() is not None, "install Google Chrome"))
    missing = s.using_examples()
    checks.append(("Personal config files", not missing, f"run ap init; missing: {', '.join(missing)}"))
    prof = s.profile.get("personal", {})
    checks.append(("Profile filled in", prof.get("email") not in (None, "", "jane@example.com"), "edit config/profile.yaml"))
    resume_name = ((s.resume or {}).get("basics") or {}).get("name", "")
    checks.append(("Resume imported", (CONFIG_DIR / "resume.yaml").exists() and resume_name not in ("", "Jane Doe"),
                   "ap init --resume path/to/resume.pdf"))
    imap_user = (s.profile.get("email_imap") or {}).get("user")
    checks.append(("IMAP password (verification codes)", bool(get_secret("imap-password")) or not imap_user,
                   "ap secret set imap-password  (Gmail App Password)"))
    checks.append(("Portals list", (CONFIG_DIR / "portals.yml").exists(), "ap init"))
    apply_cfg = s.section("apply")
    mode = "OFF" if not apply_cfg.get("enabled") else ("dry run (fills, never submits)" if apply_cfg.get("dry_run", True) else "LIVE: submits")
    t = Table(show_header=False)
    for name, ok, fix in checks:
        t.add_row("[green]ok[/green]" if ok else "[red]x[/red]", name, "" if ok else f"[dim]{fix}[/dim]")
    console.print(t)
    console.print(f"Auto-apply: [bold]{mode}[/bold]  (config/search.yaml -> apply.enabled / apply.dry_run)")


def _node_ok() -> bool:
    try:
        out = subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip()
        return int(out.lstrip("v").split(".")[0]) >= 20
    except Exception:
        return False


# ------------------------------------------------------------------ pipeline stages

@app.command()
def discover(ats: bool = typer.Option(True, help="Scan company career pages."),
             boards: bool = typer.Option(True, help="Scan LinkedIn/Indeed/ZipRecruiter via JobSpy.")):
    """Find new postings and keep the fresh ones that match your search."""
    from .discovery import prefilter, run_discovery

    conn = _conn()
    stats = run_discovery(conn, ats=ats, boards=boards)
    stats.update(prefilter(conn))
    console.print(stats)


@app.command()
def add(url: str = typer.Argument(..., help="Job posting link (company careers page, Workday, Ashby, ...)."),
        company: Optional[str] = typer.Option(None, help="Company name, if the page doesn't say it well."),
        go: bool = typer.Option(True, "--apply/--no-apply", help="Tailor and apply right away."),
        submit: Optional[bool] = typer.Option(None, "--submit/--dry-run", help="Override apply.dry_run.")) -> str:
    """Add one posting you picked yourself: score it, tailor for it and apply now (skips the freshness and score
    thresholds, since you chose it). Returns "added", or "exists" when it was already applied or is being applied."""
    from .ats import detect_ats, url_key
    from .discovery.manual import fetch_posting
    from .tailor import tailor_matched
    from .tailor.scoring import score_candidates

    conn = _conn()
    p = fetch_posting(url)
    if company:
        p["company"] = company
    p["company"] = p.get("company") or urllib.parse.urlsplit(url).netloc.removeprefix("www.").split(".")[0].title()
    p["source"] = "manual"
    p["ats"] = p.get("ats") if p.get("ats") not in (None, "other") else detect_ats(p.get("apply_url"))
    jid, inserted = db.upsert_job(conn, url_key(p["url"]), p)
    job = db.get_job(conn, jid)
    console.print(f"Job {jid}: [bold]{job['title']}[/bold] at {job['company']} ({job['ats']})"
                  + ("" if inserted else f" [dim]already in the ledger as {job['status']}[/dim]"))
    if job["status"] in db.TERMINAL_STATUSES:
        console.print("[yellow]Already applied; nothing to do.[/yellow]")
        return "exists"
    if job["status"] == "applying":
        console.print("[yellow]The autopilot is applying to it right now.[/yellow]")
        return "exists"
    db.set_status(conn, jid, "candidate", "added by hand")
    console.print(score_candidates(conn, job_id=jid))
    job = db.get_job(conn, jid)
    console.print(f"Score {job['score']}: {(json.loads(job['score_json'] or '{}').get('rationale') or '')[:300]}")
    if not go:
        return "added"
    cfg = settings().section("apply")
    dry = (not submit) if submit is not None else bool(cfg.get("dry_run", True))
    # A dry run sends nothing, so it never waits for claim review (and the job ends as dry_run, not queued).
    r = tailor_matched(conn, job_id=jid, hold=False if dry else None)
    if r.get("held"):
        nxt = ("the background autopilot then sends it" if cfg.get("enabled") else
               f"then send it with [bold]ap apply --job {jid} --submit[/bold]")
        console.print("[yellow]Tailored, but the documents contain numbers you have not approved. Run "
                      f"[bold]ap claims review[/bold]; {nxt}.[/yellow]")
        return "added"
    if not r.get("tailored"):
        console.print(f"[red]Tailoring failed:[/red] {r}")
        raise typer.Exit(1)
    from .apply import run_apply

    console.print(run_apply(conn, job_id=jid, dry_run=dry, workers=1, limit=1))
    return "added"


@app.command("add-list")
def add_list(path: Path = typer.Argument(..., help="Text file with one posting link per line (# for comments)."),
             tailor_now: bool = typer.Option(False, "--tailor", help="Also tailor the ones that score as matches.")):
    """Add many postings you picked (for example from HiringCafe or Simplify): each is scored now; matches are
    tailored by the next background cycle (or now with --tailor) and wait in the queue. Nothing is applied here."""
    from .tailor import tailor_matched

    urls = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")]
    conn = _conn()
    started = db.now_ms()
    added, skipped = 0, []
    for u in urls:
        host = urllib.parse.urlsplit(u).netloc.lower()
        if not u.startswith("http"):
            skipped.append((u, "not a link"))
            continue
        if "hiringcafe" in host or "hiring.cafe" in host:
            skipped.append((u, "a HiringCafe page: copy the card's \"Job Posting\" link (the employer's site) instead"))
            continue
        try:
            if add(url=u, company=None, go=False, submit=None) == "added":
                added += 1
            else:
                skipped.append((u, "already applied, or being applied right now"))
        except Exception as e:  # one bad page never stops the list
            skipped.append((u, f"{type(e).__name__}: {str(e)[:120]}"))
    if tailor_now:
        for row in conn.execute("SELECT id FROM jobs WHERE status='matched' AND updated_at>=?", (started,)).fetchall():
            console.print(tailor_matched(conn, job_id=row["id"]))
    console.print(f"Added {added} posting(s).")
    for u, why in skipped:
        console.print(f"[yellow]skipped[/yellow] {u}: {why}")


@app.command()
def score(limit: int = typer.Option(25, help="Max jobs to score this run.")):
    """Score fresh candidate jobs against your resume with the AI engine (Claude Code or Codex)."""
    from .tailor import score_candidates

    console.print(score_candidates(_conn(), limit=limit))


@app.command()
def tailor(job: Optional[int] = typer.Option(None, help="Tailor one job by id (any status)."),
           limit: int = typer.Option(5, help="Max jobs to tailor this run.")):
    """Write a tailored resume, cover letter and answers for matched jobs."""
    from .tailor import tailor_matched

    console.print(tailor_matched(_conn(), limit=limit, job_id=job))


@app.command()
def apply(job: Optional[int] = typer.Option(None, help="Apply to one job by id."),
          submit: Optional[bool] = typer.Option(None, "--submit/--dry-run", help="Override apply.dry_run."),
          workers: Optional[int] = typer.Option(None, help="Parallel browsers (default apply.workers)."),
          limit: int = typer.Option(10, help="Max applications this run."),
          force: bool = typer.Option(False, help="Ignore apply.enabled (for testing one job).")):
    """Fill and (unless dry run) submit applications for tailored jobs."""
    from .apply import run_apply

    cfg = settings().section("apply")
    if not cfg.get("enabled") and not force and job is None:
        console.print("[yellow]apply.enabled is false in config/search.yaml. Nothing submitted.[/yellow]")
        raise typer.Exit(0)
    dry = (not submit) if submit is not None else bool(cfg.get("dry_run", True))
    console.print(run_apply(_conn(), job_id=job, dry_run=dry, workers=workers or int(cfg.get("workers", 1)), limit=limit))


@app.command()
def linkedin(submit: Optional[bool] = typer.Option(None, "--submit/--dry-run"),
             limit: int = typer.Option(10)):
    """LinkedIn Easy Apply (separate engine, slow pacing)."""
    from .linkedin import run_linkedin

    cfg = settings().section("apply")
    dry = (not submit) if submit is not None else bool(cfg.get("dry_run", True))
    console.print(run_linkedin(_conn(), dry_run=dry, limit=limit))


@app.command()
def login(linkedin: bool = typer.Option(False, "--linkedin", help="Sign in to LinkedIn for Easy Apply.")):
    """Open the autopilot's own browser so you can sign in once (Indeed by default, or LinkedIn)."""
    if linkedin:
        from .linkedin import open_linkedin_login

        open_linkedin_login()
        return
    from .apply import open_login_browser

    open_login_browser()


# ------------------------------------------------------------------ background loop

def _due(conn, key: str, minutes: float) -> bool:
    last = float(db.kv_get(conn, key, "0") or 0)
    if time.time() - last >= minutes * 60:
        db.kv_set(conn, key, str(time.time()))
        return True
    return False


@app.command()
def tracker(open_it: bool = typer.Option(False, "--open", help="Open it in Excel afterwards.")):
    """Rebuild the Excel job tracker (data/job-tracker.xlsx). The background jobs do this every cycle."""
    from .tracker import build

    path = build()
    console.print(f"Tracker written: [bold]{path}[/bold]")
    if open_it:
        open_path(path)


def _refresh_tracker() -> None:
    try:
        from .tracker import build

        build()
    except Exception as e:  # the tracker is a convenience: never let it break a cycle
        try:
            db.log_event(_conn(), "tracker_error", str(e)[:300])
        except Exception:
            pass


@app.command()
def tick(stage: str = typer.Option("all", help="discover | pipeline (score+tailor) | apply | all")):
    """One background cycle: whatever is due. launchd / Task Scheduler runs this every few minutes."""
    lock_path = data_path("locks", f"tick-{stage}.lock")
    with open(lock_path, "w") as lock:
        if not try_lock(lock):
            return  # previous cycle still running
        conn = _conn()
        s = settings()
        disc = s.section("discovery")
        from .llm import NotLoggedIn, UsageLimited

        if float(db.kv_get(conn, "paused_until", "0") or 0) > time.time():
            # The person paused everything (discovery and the watchdog too) until this time; each stage resumes on
            # its own once it passes. Apply still stamps its tick so the watchdog sees no stall at resume.
            if stage in ("apply", "all"):
                db.kv_set(conn, "apply_tick_at", str(time.time()))
            return
        if stage in ("discover", "all"):
            try:
                from .watchdog import check as watchdog_check
                watchdog_check(conn)  # notice and fix a stalled apply worker without the person
            except Exception as e:
                db.log_event(conn, "watchdog_error", str(e)[:300])
            from .discovery import prefilter, run_discovery
            do_ats = _due(conn, "last_ats_scan", disc.get("ats_poll_minutes", 10))
            do_boards = _due(conn, "last_boards_scan", disc.get("boards_poll_minutes", 20))
            if do_ats or do_boards:
                stats = run_discovery(conn, ats=do_ats, boards=do_boards)
                stats.update(prefilter(conn))
                db.log_event(conn, "discover", str(stats))
        if stage in ("apply", "all"):
            db.kv_set(conn, "apply_tick_at", str(time.time()))  # the watchdog restarts apply when this goes stale
            _refresh_tracker()  # picks up anything sent by hand (ap add, needs retry) too
            if float(db.kv_get(conn, "login_hold_until", "0") or 0) > time.time():
                return  # you are signing in to a site in the autopilot's browser (ap login)
        if stage in ("pipeline", "apply", "all"):
            if float(db.kv_get(conn, "llm_backoff_until", "0") or 0) > time.time():
                return
            try:
                if stage in ("pipeline", "all"):
                    from .tailor import score_candidates, tailor_matched
                    from .tailor.pipeline import release_held_jobs
                    release_held_jobs(conn)  # picks up claims.yaml edited by hand too
                    score_candidates(conn, limit=15)
                    tailor_matched(conn, limit=4)
                a = s.section("apply")
                if a.get("enabled") and stage in ("apply", "all"):
                    from .apply import run_apply
                    run_apply(conn, job_id=None, dry_run=bool(a.get("dry_run", True)),
                              workers=int(a.get("workers", 1)), limit=3)
                    _refresh_tracker()
                    if a.get("channels", {}).get("linkedin") and a.get("linkedin_engine", "agent") == "bot":
                        from .linkedin import run_linkedin
                        run_linkedin(conn, dry_run=bool(a.get("dry_run", True)), limit=3)
            except UsageLimited as e:
                db.kv_set(conn, "llm_backoff_until", str(time.time() + 10 * 60))
                db.log_event(conn, "usage_limited", str(e)[:300])
            except NotLoggedIn as e:
                db.kv_set(conn, "llm_backoff_until", str(time.time() + 60 * 60))
                db.log_event(conn, "not_logged_in", str(e)[:300])
                from .notify import notify
                from .llm import engine_label, login_hint
                notify("needs_you", f"{engine_label()} signed out", f"Run: {login_hint()}")


@app.command()
def run(interval: int = typer.Option(120, help="Seconds between cycles.")):
    """Run the autopilot in the foreground until Ctrl+C."""
    while True:
        tick("all")
        time.sleep(interval)


PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array><string>{ap}</string><string>tick</string><string>--stage</string><string>{stage}</string></array>
  <key>WorkingDirectory</key><string>{root}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>{interval}</integer>
  <key>ProcessType</key><string>Standard</string>
  <key>Nice</key><integer>10</integer>
  <key>LowPriorityIO</key><true/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>{path}</string></dict>
</dict></plist>
"""


def _plist_paths():
    agents = Path.home() / "Library/LaunchAgents"
    return {stage: agents / f"com.job-autopilot.{stage}.plist" for stage in ("discover", "pipeline", "apply")}


REPORT_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.job-autopilot.report</string>
  <key>ProgramArguments</key><array><string>{ap}</string><string>report</string><string>--notify</string></array>
  <key>WorkingDirectory</key><string>{root}</string>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>21</integer><key>Minute</key><integer>0</integer></dict>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>{path}</string></dict>
</dict></plist>
"""


WINDOWS_TASK_FOLDER = "\\job-autopilot\\"
WINDOWS_TASK_MINUTES = {"discover": 5, "pipeline": 5, "apply": 2}


def _ps_quote(s: object) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _windows_task(name: str, ap_args: list[str], minutes: int | None) -> str:
    """PowerShell that (re)registers one task under \\job-autopilot\\ for the signed-in user: no console window
    (pythonw + autopilot.winrun), output to data/logs/<name>.log, never two runs of the same task at once."""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    log = data_path("logs", f"{name}.log")
    argline = f'-X utf8 -m autopilot.winrun "{log}" ' + " ".join(ap_args)
    trigger = (f"New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes {minutes})"
               if minutes else "New-ScheduledTaskTrigger -Daily -At 9pm")
    return (f"$a = New-ScheduledTaskAction -Execute {_ps_quote(pythonw)} -Argument {_ps_quote(argline)} "
            f"-WorkingDirectory {_ps_quote(ROOT)}; "
            f"$t = {trigger}; "
            "$s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable "
            "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 3); "
            f"Register-ScheduledTask -TaskPath {_ps_quote(WINDOWS_TASK_FOLDER)} -TaskName {_ps_quote(name)} "
            "-Action $a -Trigger $t -Settings $s -Force | Out-Null")


def _powershell(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def _schedule_install_windows() -> None:
    for stage, minutes in WINDOWS_TASK_MINUTES.items():
        r = _powershell(_windows_task(stage, ["tick", "--stage", stage], minutes))
        if r.returncode:
            console.print(f"[red]could not register {stage}:[/red] {r.stderr.strip()[:400]}")
            raise typer.Exit(1)
        console.print(f"registered task {WINDOWS_TASK_FOLDER}{stage} (every {minutes} min)")
    r = _powershell(_windows_task("report", ["report", "--notify"], None))
    if r.returncode:
        console.print(f"[red]could not register report:[/red] {r.stderr.strip()[:400]}")
        raise typer.Exit(1)
    console.print(f"registered task {WINDOWS_TASK_FOLDER}report (daily report at 9 pm)")


@schedule_app.command("install")
def schedule_install():
    """Start background discovery (every 5 min) and pipeline (every 5 min)."""
    if IS_WINDOWS:
        _schedule_install_windows()
        return
    ap_bin = shutil.which("ap") or str(ROOT / ".venv/bin/ap")
    for stage, path in _plist_paths().items():
        path.parent.mkdir(parents=True, exist_ok=True)
        # KeepAlive + ThrottleInterval: launchd starts the next cycle as soon as one ends, at most once per
        # interval. StartInterval timers were skipped for 15-30 min at a time on this Mac; restarts are not.
        interval = 120 if stage == "apply" else 300
        path.write_text(PLIST.format(label=path.stem, ap=ap_bin, stage=stage, root=ROOT, interval=interval,
                                     log=data_path("logs", f"{stage}.log"), path=os.environ.get("PATH", "")))
        subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
        subprocess.run(["launchctl", "load", str(path)], check=True)
        console.print(f"loaded {path.name}")
    rp = Path.home() / "Library/LaunchAgents/com.job-autopilot.report.plist"
    rp.write_text(REPORT_PLIST.format(ap=ap_bin, root=ROOT, log=data_path("logs", "report.log"), path=os.environ.get("PATH", "")))
    subprocess.run(["launchctl", "unload", str(rp)], capture_output=True)
    subprocess.run(["launchctl", "load", str(rp)], check=True)
    console.print(f"loaded {rp.name} (daily report at 9 pm)")


@schedule_app.command("uninstall")
def schedule_uninstall():
    """Stop the background jobs."""
    if IS_WINDOWS:
        r = _powershell(f"Get-ScheduledTask -TaskPath {_ps_quote(WINDOWS_TASK_FOLDER)} -ErrorAction SilentlyContinue "
                        "| Unregister-ScheduledTask -Confirm:$false")
        console.print("removed the job-autopilot tasks" if r.returncode == 0 else f"[red]{r.stderr.strip()[:400]}[/red]")
        return
    for path in [*_plist_paths().values(), Path.home() / "Library/LaunchAgents/com.job-autopilot.report.plist"]:
        if path.exists():
            subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
            path.unlink()
            console.print(f"removed {path.name}")


# ------------------------------------------------------------------ views

@app.command()
def status():
    """Pipeline counts, today's applications and what needs you."""
    conn = _conn()
    t = Table(title="Jobs by status")
    t.add_column("status")
    t.add_column("count", justify="right")
    for r in conn.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status ORDER BY n DESC"):
        t.add_row(r["status"], str(r["n"]))
    console.print(t)
    console.print(f"Applied today: [bold]{db.applied_today(conn)}[/bold]")
    paused = float(db.kv_get(conn, "paused_until", "0") or 0)
    if paused - time.time() > 180 * 86400:
        # A pause with no end date is stored as a far-off time: it lasts until someone clears it.
        console.print("[yellow]Paused until you resume it[/yellow] (everything, discovery included)")
    elif paused > time.time():
        console.print(f"[yellow]Paused until {datetime.fromtimestamp(paused):%a %b %d %I:%M %p}[/yellow] "
                      "(everything, discovery included; resumes on its own)")
    t2 = Table(title="Latest applications")
    for c in ("when", "result", "channel", "company", "title"):
        t2.add_column(c)
    for r in conn.execute("""SELECT a.*, j.company, j.title FROM applications a JOIN jobs j ON j.id=a.job_id
                             ORDER BY a.started_at DESC LIMIT 15"""):
        t2.add_row(_ago(r["started_at"]), r["result"] or "running", r["channel"], r["company"] or "", (r["title"] or "")[:50])
    console.print(t2)
    n = len(db.open_needs_user(conn))
    if n:
        console.print(f"[yellow]{n} item(s) need you: ap needs list[/yellow]")


@app.command()
def jobs(status_: Optional[str] = typer.Option(None, "--status"), limit: int = 30):
    """List jobs, freshest first."""
    conn = _conn()
    q = "SELECT * FROM jobs" + (" WHERE status=?" if status_ else "") + " ORDER BY fresh_at DESC LIMIT ?"
    rows = conn.execute(q, (status_, limit) if status_ else (limit,)).fetchall()
    t = Table()
    for c in ("id", "age", "status", "score", "ats", "company", "title", "location"):
        t.add_column(c)
    for r in rows:
        age = _ago(r["fresh_at"]) + ("" if r["posted_precision"] == "exact" else "*")
        t.add_row(str(r["id"]), age, r["status"], f"{r['score']:.0f}" if r["score"] is not None else "",
                  r["ats"], (r["company"] or "")[:24], (r["title"] or "")[:44], (r["location"] or "")[:24])
    console.print(t)
    console.print("[dim]* age = since first seen (source gives no exact time)[/dim]")


@app.command()
def report(day: Optional[str] = typer.Option(None, help="YYYY-MM-DD (default today)."),
           notify_phone: bool = typer.Option(False, "--notify", help="Also push a summary to your phone.")):
    """Today's funnel: postings -> matches -> applications, problems, and what to change next."""
    from datetime import date as _date

    from .report import run_report

    text, path = run_report(_date.fromisoformat(day) if day else None, notify_phone)
    console.print(text)
    console.print(f"[dim]saved to {path}[/dim]")


@needs_app.command("list")
def needs_list():
    conn = _conn()
    t = Table()
    for c in ("id", "when", "kind", "company", "title", "message", "url"):
        t.add_column(c)
    for r in db.open_needs_user(conn):
        t.add_row(str(r["id"]), _ago(r["created_at"]), r["kind"], r["company"] or "", (r["title"] or "")[:40],
                  r["message"][:80], r["url"] or "")
    console.print(t)


@needs_app.command("resolve")
def needs_resolve(item: int, note: str = typer.Option("done", help="What you did.")):
    """Close an item (e.g. you applied by hand)."""
    db.resolve_needs_user(_conn(), item, note)


def _needs_item(conn, item: int):
    row = conn.execute("SELECT * FROM needs_user WHERE id=?", (item,)).fetchone()
    if row is None:
        console.print(f"[red]No needs-you item {item}[/red]")
        raise typer.Exit(1)
    return row


@needs_app.command("open")
def needs_open(item: int, worker: int = typer.Option(0, help="Which autopilot browser to use.")):
    """Open the job in the autopilot's own Chrome so you can pass a check, sign in or verify an account."""
    import json as _json

    from .apply import browser

    conn = _conn()
    row = _needs_item(conn, item)
    job = db.get_job(conn, row["job_id"]) if row["job_id"] else None
    url = None
    if job:
        last = conn.execute("SELECT details_json FROM applications WHERE job_id=? ORDER BY started_at DESC LIMIT 1",
                            (job["id"],)).fetchone()
        if last and last["details_json"]:
            url = (_json.loads(last["details_json"]) or {}).get("page_url") or None
        url = url or job["apply_url"] or job["url"]
    if not url:
        console.print("[red]This item has no page to open.[/red]")
        raise typer.Exit(1)
    mode = browser.is_headless(worker)
    if mode is True:
        busy = conn.execute("SELECT company FROM jobs WHERE status='applying' AND locked_by=?",
                            (f"worker-{worker}",)).fetchone()
        if busy:
            console.print(f"[yellow]The autopilot is applying to {busy['company']} in that browser right now. "
                          "Try again in a few minutes, or use --worker 1.[/yellow]")
            raise typer.Exit(1)
    if mode is False:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            b = pw.chromium.connect_over_cdp(browser.endpoint(worker))
            ctx = b.contexts[0] if b.contexts else b.new_context()
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.bring_to_front()
    else:
        browser.ensure_chrome(worker, url, headless=False)  # a visible window, even if the autopilot runs hidden
    console.print(f"Opened [bold]{url}[/bold] in the autopilot's Chrome (worker {worker}).")
    console.print(f"Problem: {row['kind']}: {row['message']}")
    console.print("Pass the check / sign in there (the browser keeps it), then run "
                  f"[bold]ap needs retry {item}[/bold] to let the autopilot finish the application.")


@needs_app.command("done")
def needs_done(item: int, gave_up: bool = typer.Option(False, "--gave-up", help="You could not solve it.")):
    """Tell a waiting agent you solved the check in its browser (it continues the application)."""
    conn = _conn()
    _needs_item(conn, item)
    db.resolve_needs_user(conn, item, "gave_up" if gave_up else "solved")
    console.print("Thanks. The agent will continue." if not gave_up else "Noted; the job goes to your needs-you list.")


@needs_app.command("code")
def needs_code(item: int, code: str):
    """Give the autopilot a security code a site emailed you (Greenhouse); it types it and sends the application."""
    conn = _conn()
    row = _needs_item(conn, item)
    if row["kind"] != "security_code" or row["resolved_at"]:
        console.print("[red]That item is not waiting for a code (it may have timed out).[/red]")
        raise typer.Exit(1)
    db.resolve_needs_user(conn, item, f"code:{code.strip()}")
    console.print("Code passed on. The autopilot will type it and send the application.")


@needs_app.command("retry")
def needs_retry(item: int, now: bool = typer.Option(False, "--now", help="Apply right away instead of next cycle.")):
    """Put the job back in the apply queue after you fixed what blocked it."""
    conn = _conn()
    row = _needs_item(conn, item)
    job = db.get_job(conn, row["job_id"]) if row["job_id"] else None
    if job is None:
        console.print("[red]No job attached to this item.[/red]")
        raise typer.Exit(1)
    if job["status"] in db.TERMINAL_STATUSES:
        console.print(f"[yellow]Job {job['id']} is {job['status']}; not retrying (it may already have been sent).[/yellow]")
        raise typer.Exit(1)
    if row["kind"] == "claims_review" or job["status"] == "awaiting_claims":
        console.print("[yellow]This job waits for you to approve new numbers in its documents. Run "
                      "[bold]ap claims review[/bold]; it goes back to the queue once they are approved.[/yellow]")
        raise typer.Exit(1)
    db.resolve_needs_user(conn, item, "retry")
    db.set_status(conn, job["id"], "tailored", "retry after user fixed a blocker", locked_by=None, locked_at=None)
    console.print(f"Job {job['id']} ({job['company']}) is back in the apply queue.")
    if row["kind"] in ("captcha", "human_help"):
        console.print("It will run in a visible Chrome window. When the captcha appears you get a needs-you alert: do "
                      f"the check in that window, then run [bold]ap needs done <item>[/bold].")
    if now:
        from .apply import run_apply

        cfg = settings().section("apply")
        console.print(run_apply(conn, job_id=job["id"], dry_run=bool(cfg.get("dry_run", True)), workers=1, limit=1))


@claims_app.command("review")
def claims_review():
    """Approve or reject numbers that tailoring introduced."""
    from .tailor import review_claims
    from .tailor.pipeline import release_held_jobs

    review_claims()
    stats = release_held_jobs(_conn())
    if any(stats.values()):
        console.print(f"Jobs waiting for claim review: {stats['released']} back in the apply queue, "
                      f"{stats['retailor']} to be tailored again (a number was rejected), {stats['waiting']} still waiting.")


@secret_app.command("set")
def secret_set(name: str = typer.Argument(..., help="imap-password | telegram-bot-token")):
    from .secrets import set_secret

    value = typer.prompt(f"Value for {name}", hide_input=True)
    set_secret(name, value)
    console.print(f"stored {name} in {'Windows Credential Manager' if IS_WINDOWS else 'Keychain'}")


@secret_app.command("show-site-password")
def secret_show_site_password():
    """Print the one password the autopilot uses for your employer-site accounts, to sign in to one by hand."""
    from .secrets import site_password

    pw, _ = site_password("", create=False)
    if pw:
        print(pw)
    else:
        console.print("[yellow]No site password yet: one is made the first time the agent creates an account.[/yellow]")


def main() -> None:
    """The `ap` command. On Windows it re-runs itself in Python's UTF-8 mode: config files, prompts and Claude's
    output are UTF-8, and Windows Python would otherwise read and write text files as cp1252."""
    if IS_WINDOWS and not sys.flags.utf8_mode:
        env = {**os.environ, "PYTHONUTF8": "1"}
        sys.exit(subprocess.call([sys.executable, "-X", "utf8", "-m", "autopilot.cli", *sys.argv[1:]], env=env))
    app()


if __name__ == "__main__":
    main()
