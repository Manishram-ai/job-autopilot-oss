"""Entry point for Task Scheduler runs on Windows (`ap schedule install` registers these):

    pythonw.exe -X utf8 -m autopilot.winrun <log file> <ap arguments...>

pythonw has no console, so output goes to the log file, and every console program started from here (claude, node,
PowerShell) gets CREATE_NO_WINDOW, so no window flashes up every few minutes.
"""

from __future__ import annotations

import subprocess
import sys


def main() -> None:
    log_path, args = sys.argv[1], sys.argv[2:]
    log = open(log_path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115  (lives as long as the process)
    sys.stdout = sys.stderr = log

    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    original_init = subprocess.Popen.__init__

    def popen_init(self, *a, **kw):
        if not kw.get("creationflags"):
            kw["creationflags"] = no_window
        original_init(self, *a, **kw)

    subprocess.Popen.__init__ = popen_init

    from .cli import app

    try:
        app(args=args, prog_name="ap")
    except SystemExit as e:
        log.flush()
        raise SystemExit(e.code) from None


if __name__ == "__main__":
    main()
