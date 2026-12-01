"""Read-only IMAP access for verification codes and confirmation links. Never sends or deletes mail."""

from __future__ import annotations

import email
import imaplib
import re
import time
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from html import unescape

from ..config import settings
from ..secrets import get_secret

LINK_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
LINK_HINTS = ("verify", "confirm", "activate", "validation", "validate", "registration")


def _text_of(msg: email.message.Message) -> str:
    parts = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True) or b""
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/html":
            text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
            text = re.sub(r"(?s)<a [^>]*href=[\"']([^\"']+)[\"'][^>]*>", r" \1 ", text)
            text = unescape(re.sub(r"<[^>]+>", " ", text))
        parts.append(text)
    return re.sub(r"[ \t]+", " ", "\n".join(parts))


# "Copy and paste this code into the security code field on your application: 43704692" (Greenhouse): the code
# follows a colon a few words after "code".
CODE_AFTER_COLON = re.compile(r"(?i)\b(?:code|passcode|otp)\b[^:\n]{0,60}:\s*([A-Za-z0-9]{4,10})\b")


def _looks_like_code(cand: str) -> bool:
    return any(c.isdigit() for c in cand) or (len(cand) == 8 and cand != cand.lower() and cand != cand.upper())


def extract(text: str, subject: str = "") -> dict:
    links = [l.rstrip(").,;") for l in LINK_RE.findall(text) if any(h in l.lower() for h in LINK_HINTS)]
    code = None
    m = CODE_AFTER_COLON.search(text)
    if m and _looks_like_code(m.group(1)):
        code = m.group(1)
    for source in (subject, text) if not code else ():
        for m in re.finditer(r"(?i)(code|passcode|pin|otp|verification)[^\n]{0,40}?\b([A-Z0-9]{4,8})\b", source):
            cand = m.group(2)
            if any(c.isdigit() for c in cand):
                code = cand
                break
        if code:
            break
    if not code:
        digits = re.findall(r"(?<!\d)(\d{6})(?!\d)", text)
        code = digits[0] if digits else None
    return {"code": code, "links": links[:3]}


def wait_for_email(sender_hint: str, subject_hint: str = "", since_ts: float | None = None,
                   timeout_seconds: int = 180, poll_seconds: int = 10, skip_codes: tuple[str, ...] = ()) -> dict:
    """Poll the inbox for a message from `sender_hint` (domain or name) received after since_ts. Messages whose code is
    in skip_codes (already tried) are passed over."""
    cfg = settings().profile.get("email_imap") or {}
    host, user = cfg.get("host"), cfg.get("user")
    password = (get_secret("imap-password") or "").replace(" ", "")  # Google shows it in 4 groups
    if not (host and user and password):
        return {"found": False, "error": "IMAP not configured: set profile email_imap and `ap secret set imap-password`"}
    since_ts = since_ts or (time.time() - 600)
    deadline = time.time() + max(10, min(timeout_seconds, 600))
    hint = sender_hint.lower().strip()
    sub_hint = subject_hint.lower().strip()
    while True:
        try:
            with imaplib.IMAP4_SSL(host) as imap:
                imap.login(user, password)
                imap.select("INBOX", readonly=True)
                day = time.strftime("%d-%b-%Y", time.gmtime(since_ts - 86400))
                _, data = imap.search(None, "SINCE", day)
                ids = (data[0] or b"").split()[-40:]
                for mid in reversed(ids):
                    _, msg_data = imap.fetch(mid, "(BODY.PEEK[])")
                    msg = email.message_from_bytes(msg_data[0][1])
                    sender = str(make_header(decode_header(msg.get("From", "")))).lower()
                    subject = str(make_header(decode_header(msg.get("Subject", ""))))
                    try:
                        sent = parsedate_to_datetime(msg.get("Date")).timestamp()
                    except Exception:
                        sent = time.time()
                    if sent < since_ts - 120:
                        continue
                    if hint and hint not in sender and hint not in subject.lower():
                        continue
                    if sub_hint and sub_hint not in subject.lower():
                        continue
                    body = _text_of(msg)
                    found = extract(body, subject)
                    if found["code"] and found["code"] in skip_codes:
                        continue
                    if found["code"] or found["links"]:
                        return {"found": True, "from": sender, "subject": subject, **found}
        except imaplib.IMAP4.error as e:
            return {"found": False, "error": f"IMAP error: {e}"}
        except OSError as e:
            if time.time() >= deadline:
                return {"found": False, "error": f"network error: {e}"}
        if time.time() >= deadline:
            return {"found": False, "error": f"no matching email from '{sender_hint}' within {timeout_seconds}s"}
        time.sleep(poll_seconds)
