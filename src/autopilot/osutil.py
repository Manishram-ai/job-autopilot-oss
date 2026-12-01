"""Operating-system differences in one place: macOS (the original target) and Windows.

Everything else calls these helpers instead of `fcntl`, `pkill`, `security`, `open` or fixed /Applications paths.
Linux mostly works through the POSIX branches but is not a supported target (no scheduler, no secret store).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import IO

IS_WINDOWS = os.name == "nt"
IS_MAC = sys.platform == "darwin"

# subprocess flag that keeps a console program from flashing a window when started from a windowless process.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ------------------------------------------------------------------ Chrome

def chrome_candidates() -> list[str]:
    if IS_WINDOWS:
        roots = [os.environ.get(k, "") for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        return [str(Path(r) / "Google/Chrome/Application/chrome.exe") for r in roots if r]
    if IS_MAC:
        return ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    return []


def chrome_path() -> str | None:
    """Google Chrome's executable, or None when it isn't installed."""
    for c in chrome_candidates():
        if Path(c).exists():
            return c
    for name in ("google-chrome", "google-chrome-stable", "chrome"):
        if found := shutil.which(name):
            return found
    return None


# ------------------------------------------------------------------ processes

def find_processes(pattern: str) -> list[tuple[int, str]]:
    """(pid, command line) of every process whose command line contains `pattern`."""
    if IS_WINDOWS:
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -and "
              f"$_.CommandLine.Contains('{pattern}') }} | ForEach-Object {{ \"$($_.ProcessId) $($_.CommandLine)\" }}")
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                             text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW).stdout
    else:
        out = subprocess.run(["pgrep", "-lf", pattern], capture_output=True, text=True).stdout
    procs = []
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if pid.isdigit():
            procs.append((int(pid), cmd))
    return procs


def kill_matching(pattern: str, force: bool = False) -> None:
    """Stop every process whose command line contains `pattern` (politely unless `force`)."""
    if IS_WINDOWS:
        for pid, _ in find_processes(pattern):
            subprocess.run(["taskkill", "/PID", str(pid), "/T", *(["/F"] if force else [])], capture_output=True,
                           creationflags=NO_WINDOW)
        return
    subprocess.run(["pkill", "-KILL" if force else "-TERM", "-f", pattern], capture_output=True)


def detached() -> dict:
    """Popen keyword arguments for a program that should outlive this process (Chrome)."""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW}
    return {"start_new_session": True}


def open_path(path: Path | str) -> None:
    """Open a file with its default app (Excel for the tracker, a PDF viewer...)."""
    if IS_WINDOWS:
        os.startfile(str(path))  # noqa: S606  (Windows-only API)
    elif IS_MAC:
        subprocess.run(["open", str(path)])
    else:
        subprocess.run(["xdg-open", str(path)])


def keep_awake(pid: int) -> None:
    """Keep the computer from sleeping while process `pid` runs (macOS only; a no-op elsewhere)."""
    if IS_MAC and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-w", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def node_bin(root: Path, name: str) -> Path:
    """An npm-installed command in node_modules/.bin (`name.cmd` on Windows)."""
    base = root / "node_modules" / ".bin"
    return base / f"{name}.cmd" if IS_WINDOWS else base / name


def cli_command(path: str) -> list[str]:
    """How to start a CLI found on PATH (claude, codex). On Windows an npm `.cmd` shim becomes `node <script>`:
    cmd.exe re-parses a batch file's arguments and mangles the quotes, newlines and parentheses in prompts and
    `-c key=value` overrides. Anything else (a native .exe, macOS) is started as is."""
    if IS_WINDOWS and path.lower().endswith((".cmd", ".bat")):
        try:
            shim = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return [path]
        m = re.search(r'"%~?dp0%\\?([^"%]+?\.[cm]?js)"', shim)
        node = shutil.which("node")
        if m and node:
            script = Path(path).parent.joinpath(*re.split(r"[\\/]", m.group(1)))
            if script.exists():
                return [node, str(script)]
    return [path]


def mcp_command(executable: Path | str, args: list[str]) -> tuple[str, list[str]]:
    """(command, args) for an MCP server entry. Windows can't start a .cmd shim directly from an MCP client, so it
    goes through `cmd /c`."""
    exe = str(executable)
    if IS_WINDOWS and exe.lower().endswith((".cmd", ".bat")):
        return "cmd", ["/c", exe, *args]
    return exe, list(args)


# ------------------------------------------------------------------ file locks

def try_lock(f: IO) -> bool:
    """Take an exclusive lock on an open file without waiting. False when another process holds it."""
    if IS_WINDOWS:
        import msvcrt

        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def lock(f: IO) -> None:
    """Take an exclusive lock on an open file, waiting as long as it takes."""
    if IS_WINDOWS:
        while not try_lock(f):
            time.sleep(0.2)
        return
    import fcntl

    fcntl.flock(f, fcntl.LOCK_EX)


def unlock(f: IO) -> None:
    if IS_WINDOWS:
        import msvcrt

        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    fcntl.flock(f, fcntl.LOCK_UN)
