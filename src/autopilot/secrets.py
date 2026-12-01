"""Secret storage for site passwords and tokens: macOS Keychain (via the `security` CLI) or, on Windows, the
Windows Credential Manager (generic credentials named "<service>:<account>").

Service names:
  job-autopilot            account = site host (e.g. acme.wd5.myworkdayjobs.com)
  job-autopilot-secret     account = secret name (imap-password, telegram-bot-token)
"""

from __future__ import annotations

import secrets as _secrets
import string
import subprocess

from .osutil import IS_WINDOWS

SITE_SERVICE = "job-autopilot"
SECRET_SERVICE = "job-autopilot-secret"


def _get(service: str, account: str) -> str | None:
    if IS_WINDOWS:
        return _wincred_read(f"{service}:{account}")
    r = subprocess.run(
        ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
        capture_output=True, text=True,
    )
    return r.stdout.rstrip("\n") if r.returncode == 0 else None


def _set(service: str, account: str, value: str) -> None:
    if IS_WINDOWS:
        _wincred_write(f"{service}:{account}", account, value)
        return
    subprocess.run(
        ["security", "add-generic-password", "-U", "-s", service, "-a", account, "-w", value],
        check=True, capture_output=True, text=True,
    )


# ------------------------------------------------------------------ Windows Credential Manager (advapi32)

def _wincred():
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD]
    advapi.CredWriteW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    advapi.CredFree.restype = None
    return ctypes, CREDENTIAL, advapi


_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2


def _wincred_read(target: str) -> str | None:
    ctypes, CREDENTIAL, advapi = _wincred()
    pcred = ctypes.POINTER(CREDENTIAL)()
    if not advapi.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(pcred)):
        return None  # ERROR_NOT_FOUND, or no access
    try:
        cred = pcred.contents
        blob = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        return blob.decode("utf-16-le")
    finally:
        advapi.CredFree(pcred)


def _wincred_write(target: str, user: str, value: str) -> None:
    ctypes, CREDENTIAL, advapi = _wincred()
    data = value.encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    cred = CREDENTIAL()
    cred.Type = _CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.UserName = user
    cred.CredentialBlobSize = len(data)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
    if not advapi.CredWriteW(ctypes.byref(cred), 0):
        raise OSError(ctypes.get_last_error(), f"could not save {target} in Windows Credential Manager")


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
    `ap secret show-site-password` (macOS: also `security find-generic-password -s job-autopilot -a _ats-accounts
    -w`; Windows: Credential Manager, "job-autopilot:_ats-accounts"). A host-specific entry, if you stored one
    yourself, wins.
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
