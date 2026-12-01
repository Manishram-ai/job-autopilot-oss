"""macOS Keychain storage for site passwords and tokens (via the `security` CLI).

Service names:
  job-autopilot            account = site host (e.g. acme.wd5.myworkdayjobs.com)
  job-autopilot-secret     account = secret name (imap-password, telegram-bot-token)
"""

from __future__ import annotations

import secrets as _secrets
import string
import subprocess

SITE_SERVICE = "job-autopilot"
SECRET_SERVICE = "job-autopilot-secret"


def _get(service: str, account: str) -> str | None:
    r = subprocess.run(
        ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
        capture_output=True, text=True,
    )
    return r.stdout.rstrip("\n") if r.returncode == 0 else None


def _set(service: str, account: str, value: str) -> None:
    subprocess.run(
        ["security", "add-generic-password", "-U", "-s", service, "-a", account, "-w", value],
        check=True, capture_output=True, text=True,
    )


def get_secret(name: str) -> str | None:
    return _get(SECRET_SERVICE, name)


def set_secret(name: str, value: str) -> None:
    _set(SECRET_SERVICE, name, value)


# Specials every major ATS accepts (Taleo, for one, rejects ^). 16 chars fits the strictest maximums seen.
PASSWORD_SPECIALS = "!%&*?@"  # no # or $: they break .env parsing


def generate_password(length: int = 16) -> str:
    """Meets the strictest common ATS rules: upper, lower, digit, a safe special, starts with a letter,
    no character three times in a row."""
    alphabet = string.ascii_letters + string.digits + PASSWORD_SPECIALS
    while True:
        pw = _secrets.choice(string.ascii_letters) + "".join(_secrets.choice(alphabet) for _ in range(length - 1))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw)
                and any(c in PASSWORD_SPECIALS for c in pw)
                and not any(pw[i] == pw[i + 1] == pw[i + 2] for i in range(len(pw) - 2))):
            return pw


SHARED_ACCOUNT = "_ats-accounts"


def site_password(host: str, create: bool = True) -> tuple[str | None, bool]:
    """Return (password, created_now) for candidate accounts on employer sites.

    One strong random password is shared by every applicant-system account (Workday tenants, iCIMS, Taleo ...):
    the agent often learns the real host only after a redirect, and you can sign in to any of them by hand with
    `security find-generic-password -s job-autopilot -a _ats-accounts -w`. A host-specific entry, if you stored
    one yourself, wins.
    """
    pw = _get(SITE_SERVICE, host) if host else None
    if pw:
        return pw, False
    pw = _get(SITE_SERVICE, SHARED_ACCOUNT)
    if pw or not create:
        return pw, False
    pw = generate_password()
    _set(SITE_SERVICE, SHARED_ACCOUNT, pw)
    return pw, True
