"""LinkedIn Easy Apply layer.

A vendored, adapted copy of GodsScion/Auto_job_applier_linkedIn (MIT, vendor/linkedin-applier)
runs as a subprocess on a persistent Chrome profile you sign in to once by hand. Unknown
questions are answered by Claude Code headless (`claude -p`) from config/profile.yaml,
config/answers.yaml and a resume summary. Results land in the shared SQLite ledger.

    run_linkedin(conn, dry_run, limit) -> dict     one run (dry run fills and discards)
    open_linkedin_login() -> None                  one-time manual sign-in
"""

from .run import open_linkedin_login, run_linkedin

__all__ = ["run_linkedin", "open_linkedin_login"]
