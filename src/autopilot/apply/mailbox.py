"""Read-only IMAP access for verification codes and confirmation links. Never sends or deletes mail."""

from __future__ import annotations

import email
import imaplib
import re
import time
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from typing import Iterable
from urllib.parse import urlsplit

from ..config import settings
from ..secrets import get_secret

# Where an applicant system sends verification mail from, when that differs from the site the form is on
# (Workday forms live on myworkdayjobs.com, its mail comes from myworkday.com). The agent's wait_for_email reads mail
# only from THIS job's system, the sites the application runs on and the employer's own domain
# (apply.restrict_email_senders). Never every system at once: Workday, Rippling, BambooHR and Paylocity are also the
# HR and payroll portals people sign in to at their current job, and their sign-in codes must stay out of reach.
ATS_MAIL_DOMAINS: dict[str, tuple[str, ...]] = {
    "greenhouse": ("greenhouse.io", "greenhouse-mail.io"),
    "lever": ("lever.co",),
    "ashby": ("ashbyhq.com",),
    "workday": ("myworkday.com", "myworkdayjobs.com", "myworkdaysite.com", "workday.com"),
    "smartrecruiters": ("smartrecruiters.com",),
    "icims": ("icims.com",),
    "workable": ("workable.com", "workablemail.com"),
    "bamboohr": ("bamboohr.com",),
    "recruitee": ("recruitee.com",),
    "teamtailor": ("teamtailor.com", "teamtailor-mail.com"),
    "breezy": ("breezy.hr",),
    "personio": ("personio.de", "personio.com"),
    "jazzhr": ("applytojob.com", "jazzhr.com"),
    "jobvite": ("jobvite.com",),
    "paylocity": ("paylocity.com",),
    "taleo": ("taleo.net", "oraclecloud.com"),
    "rippling": ("rippling.com",),
}
# Job boards, link trackers and code hosts: a job can be found through them, but their own mail (LinkedIn or GitHub
# sign-in codes, say) is never a code for an employer's form, so they are never allowed, even as the target site.
NEVER_ALLOWED_DOMAINS = (
    "linkedin.com", "indeed.com", "ziprecruiter.com", "glassdoor.com", "appcast.io", "simplify.jobs", "hiring.cafe",
    "github.com", "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com",
)
_ANGLE_ADDR = re.compile(r"<([^<>@\s]+@[^<>@\s]+)>\s*$")
_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu", "ne", "or"}
# An employer's own domain may add one of these to its name: acmecareers.com, acme-talent.com, acmecorp.com.
_NAME_SUFFIXES = ("", "careers", "jobs", "talent", "hr", "hiring", "recruiting", "mail", "corp", "inc", "group", "hq")


def base_domain(host: str) -> str:
    """acme.wd5.myworkdayjobs.com -> myworkdayjobs.com; careers.acme.co.uk -> acme.co.uk."""
    host = (host or "").lower().strip().strip(".").split(":")[0].removeprefix("www.")
    labels = [x for x in host.split(".") if x]
    if len(labels) >= 3 and labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def sender_domain(from_header: str) -> str:
    """The domain of a From header. Pass the RAW header: decoding first can turn a display name such as
    =?UTF-8?Q?Acme=2C_Inc?= into an unquoted 'Acme, Inc', which parseaddr then rejects. Some mail arrives with
    that unquoted form already; then the address in angle brackets is used."""
    addr = parseaddr(from_header or "")[1]
    if not addr:
        m = _ANGLE_ADDR.search(from_header or "")
        addr = m.group(1) if m else ""
    return addr.rpartition("@")[2].lower().strip(">").strip()


def _never_allowed(domain: str) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in NEVER_ALLOWED_DOMAINS)


def allowed_sender_domains(urls: list[str], extra: list[str] | None = None, *, ats: Iterable[str] = ()) -> list[str]:
    """Domains mail may come from for one application: the sites the form runs on, the mail domains of this job's
    applicant system(s) (`ats`, ids from autopilot.ats), and any domains you add (apply.email_allowed_senders).
    Job boards and webmail domains never count unless you add them yourself."""
    out: list[str] = []

    def add(d: str, derived: bool = True) -> None:
        d = str(d or "").lower().strip().lstrip("@").strip(".")
        if d and "." in d and d not in out and not (derived and _never_allowed(d)):
            out.append(d)

    for u in urls:
        add(base_domain(urlsplit(u if "//" in (u or "") else f"//{u}").netloc))
    for a in ats:
        for d in ATS_MAIL_DOMAINS.get(str(a or "").lower(), ()):
            add(d)
    for d in extra or []:
        add(d, derived=False)
    return out


def sender_allowed(from_header: str, allowed: list[str] | None, company_word: str = "") -> bool:
    """True when the sender's domain is (a subdomain of) an allowed one, or is the employer's own name with at most a
    hiring suffix (Acme Corp -> acme.com, acmecorp.com, acme-careers.com; never apple.com for "Apple Leisure
    Group"). None = no restriction. Pass the raw From header (see sender_domain)."""
    if allowed is None:
        return True
    dom = sender_domain(from_header)
    if not dom:
        return False
    if any(dom == d or dom.endswith("." + d) for d in allowed):
        return True
    if _never_allowed(dom):
        return False
    words = [w for w in re.sub(r"\b(inc|llc|ltd|corp|corporation|co|company|group|the|gmbh|plc)\b", " ",
                                re.sub(r"[^a-z0-9 ]", " ", (company_word or "").lower())).split()]
    joined = "".join(words)
    if len(joined) < 4:
        return False
    label = base_domain(dom).split(".")[0].replace("-", "")
    return any(label == joined + suffix for suffix in _NAME_SUFFIXES)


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
                   timeout_seconds: int = 180, poll_seconds: int = 10, skip_codes: tuple[str, ...] = (),
                   allowed_domains: list[str] | None = None, company_word: str = "") -> dict:
    """Poll the inbox for a message from `sender_hint` (domain or name) received after since_ts. Messages whose code is
    in skip_codes (already tried) are passed over. With allowed_domains, mail from any other domain is ignored."""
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
                    raw_from = str(msg.get("From", ""))
                    if not sender_allowed(raw_from, allowed_domains, company_word):
                        continue
                    sender = str(make_header(decode_header(raw_from))).lower()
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
