"""The autopilot's own Chrome instances (one per worker), reachable over CDP.

Each worker has its own profile under data/browser/worker-<n>. Your everyday Chrome profile is never touched.
Sign in to sites that need a session (Indeed, Gmail web if wanted) once with `ap login`.
"""

from __future__ import annotations

import json
import subprocess
import time
import urllib.request
from pathlib import Path

from ..config import data_path, settings

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
BASE_PORT = 9310


LINKEDIN_WORKER = 50  # the signed-in LinkedIn profile (data/browser/linkedin), shared with `ap login --linkedin`


def profile_dir(worker: int) -> Path:
    name = "linkedin" if worker == LINKEDIN_WORKER else f"worker-{worker}"
    p = data_path("browser", name, "x").parent
    p.mkdir(parents=True, exist_ok=True)
    return p


def cdp_port(worker: int) -> int:
    return BASE_PORT + worker


def endpoint(worker: int) -> str:
    return f"http://127.0.0.1:{cdp_port(worker)}"


def _alive(worker: int) -> bool:
    try:
        with urllib.request.urlopen(endpoint(worker) + "/json/version", timeout=2) as r:
            return "webSocketDebuggerUrl" in json.loads(r.read())
    except Exception:
        return False


def headless_default(worker: int) -> bool:
    """apply.headless (default true) hides the autopilot's Chrome; apply.headless_linkedin (default false)
    does the same for the signed-in LinkedIn profile, which stays a normal window unless you opt in."""
    a = settings().section("apply")
    if worker == LINKEDIN_WORKER:
        return bool(a.get("headless_linkedin", False))
    return bool(a.get("headless", True))


def is_headless(worker: int) -> bool | None:
    """True/False for a running Chrome, None when this worker's Chrome is not running."""
    if not _alive(worker):
        return None
    # Read the launch flags: the version endpoint says "Chrome/..." either way.
    out = subprocess.run(["pgrep", "-lf", f"remote-debugging-port={cdp_port(worker)}"],
                         capture_output=True, text=True).stdout
    return "--headless" in out


# Fewer background services: less CPU and memory while forms are filled. Nothing here hides automation.
LOW_CPU_FLAGS = [
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-sync",
    "--mute-audio",
    "--no-pings",
    "--renderer-process-limit=4",
]


class VisibleWindowOpen(RuntimeError):
    """You have a visible window open on this worker's profile; the autopilot waits instead of closing it."""


def ensure_chrome(worker: int = 0, url: str = "about:blank", headless: bool | None = None) -> str:
    """Start this worker's Chrome if it is not running. Returns the CDP endpoint.

    headless=None uses the configured default. Asking for a visible window while a hidden one runs (or the
    reverse) restarts Chrome on the same profile, so cookies and sign-ins carry over.
    """
    want = headless_default(worker) if headless is None else headless
    running = is_headless(worker)
    if running is not None:
        if running == want:
            return endpoint(worker)
        if running is False and headless is None:
            # A visible window on this profile is yours (ap login, ap needs open): never close it to run hidden.
            raise VisibleWindowOpen(f"a visible Chrome window is open on worker {worker}")
        close_chrome(worker)
    if not Path(CHROME).exists():
        raise RuntimeError("Google Chrome not found at /Applications/Google Chrome.app")
    args = [
        CHROME,
        f"--remote-debugging-port={cdp_port(worker)}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile_dir(worker)}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate,AutofillServerCommunication",
        "--disable-session-crashed-bubble",
        "--window-size=1400,1000",
        *LOW_CPU_FLAGS,
    ]
    if want:
        args.append("--headless=new")
    args.append(url)
    log = data_path("logs", f"chrome-worker-{worker}.log").open("a")
    subprocess.Popen(args, stdout=log, stderr=log, start_new_session=True)
    for _ in range(60):
        if _alive(worker):
            return endpoint(worker)
        time.sleep(0.5)
    raise RuntimeError(f"Chrome for worker {worker} did not open its debugging port {cdp_port(worker)}")


def close_chrome(worker: int, wait_s: float = 20.0) -> bool:
    """Quit this worker's Chrome cleanly (it saves cookies on exit). Returns True if one was running."""
    if not _alive(worker):
        return False
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            b = pw.chromium.connect_over_cdp(endpoint(worker))
            b.new_browser_cdp_session().send("Browser.close")
    except Exception:
        subprocess.run(["pkill", "-TERM", "-f", f"remote-debugging-port={cdp_port(worker)}"], capture_output=True)
    deadline = time.time() + wait_s
    while time.time() < deadline and _alive(worker):
        time.sleep(0.5)
    if _alive(worker):
        subprocess.run(["pkill", "-KILL", "-f", f"remote-debugging-port={cdp_port(worker)}"], capture_output=True)
    time.sleep(1.0)  # let Chrome release the profile lock
    return True


def reset_tabs(worker: int) -> None:
    """Close every tab but one and leave it blank, so the next job starts clean."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(endpoint(worker))
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            pages = ctx.pages or [ctx.new_page()]
            for p in pages[1:]:
                p.close()
            pages[0].goto("about:blank")
    except Exception:
        pass


def landing_url(worker: int, url: str, wait_s: float = 15.0) -> str:
    """Open `url` in the worker's Chrome, follow HTTP and JavaScript redirects, return where it settles."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(endpoint(worker))
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            pass
        deadline, last, stable_since = time.time() + wait_s, page.url, time.time()
        while time.time() < deadline:
            time.sleep(0.5)
            if page.url != last:
                last, stable_since = page.url, time.time()
            elif time.time() - stable_since >= 2.5 and not last.startswith("about:"):
                break
        return page.url


LOGIN_HOLD_KEY = "login_hold_until"


def open_login_browser(worker: int = 0) -> None:
    """Open a visible window of the worker's Chrome on Indeed's sign-in page and wait until you are done.

    While it is open the background apply job holds off (it would otherwise reuse or close this window). When you
    press Enter (or the hold expires after 2 hours) the window quits cleanly, saving the sign-in, and the
    autopilot goes back to its hidden browser.
    """
    import sys

    from .. import db

    conn = db.connect()
    busy = conn.execute("SELECT company FROM jobs WHERE status='applying' AND locked_by=?", (f"worker-{worker}",)).fetchone()
    if busy:
        print(f"The autopilot is applying to {busy['company']} in that browser right now. Try again in a few minutes.")
        return
    db.kv_set(conn, LOGIN_HOLD_KEY, str(time.time() + 2 * 3600))
    try:
        ensure_chrome(worker, "https://secure.indeed.com/auth", headless=False)
        print("A Chrome window opened on Indeed's sign-in page (the autopilot's own browser, not your everyday Chrome).")
        print("Sign in to Indeed there with your email and the code Indeed sends you.")
        print("Never use \"Continue with Google/Apple\" on employer sites later: the agent makes site accounts itself.")
        print("When you are signed in, press Enter here.")
        try:
            sys.stdin.readline()
        except (KeyboardInterrupt, EOFError):
            pass
    finally:
        close_chrome(worker)
        db.kv_set(conn, LOGIN_HOLD_KEY, "0")
        conn.close()
    print("Saved. The autopilot will use this Indeed sign-in for Indeed Apply.")
