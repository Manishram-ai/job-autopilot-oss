"""apply.restrict_email_senders: the agent's wait_for_email reads only mail from the job's sites, the employer and
applicant systems. No network: IMAP is faked."""

from __future__ import annotations

import time
from email.message import EmailMessage
from email.utils import formatdate

from autopilot.apply import mailbox
from autopilot.apply.mailbox import allowed_sender_domains, base_domain, sender_allowed


def test_base_domain():
    assert base_domain("acme.wd5.myworkdayjobs.com") == "myworkdayjobs.com"
    assert base_domain("careers.acme.co.uk") == "acme.co.uk"
    assert base_domain("www.acme.com") == "acme.com"
    assert base_domain("boards.greenhouse.io:443") == "greenhouse.io"


def test_allowed_domains_cover_job_sites_and_ats():
    allowed = allowed_sender_domains(["https://careers.acme.com/jobs/1", "acme.wd5.myworkdayjobs.com"], ["mail.x.io"])
    assert allowed[:2] == ["acme.com", "myworkdayjobs.com"]
    assert "myworkday.com" in allowed and "greenhouse.io" in allowed and "mail.x.io" in allowed


def test_sender_allowed():
    allowed = allowed_sender_domains(["https://boards.greenhouse.io/acme/jobs/1"])
    assert sender_allowed("Acme Hiring <no-reply@us.greenhouse-mail.io>", allowed)
    assert sender_allowed("Workday <acme@myworkday.com>", allowed)
    assert sender_allowed("Acme Talent <talent@acmecorp.com>", allowed, company_word="Acme Corp")
    assert not sender_allowed("Google <no-reply@accounts.google.com>", allowed, company_word="Acme Corp")
    assert not sender_allowed("Chase <alerts@chase.com>", allowed)
    assert not sender_allowed("no address", allowed)
    assert sender_allowed("anyone@anywhere.com", None)  # restriction off
    assert not sender_allowed("x@ab.com", allowed, company_word="AB")  # too short to match by name
    assert sender_allowed("jobs@blueharbor.com", allowed, company_word="The Blue Harbor Company")
    assert not sender_allowed("x@harborfreight.com", allowed, company_word="The Blue Harbor Company")


class _FakeIMAP:
    messages: list[bytes] = []

    def __init__(self, host):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, password):
        pass

    def select(self, box, readonly=True):
        assert readonly

    def search(self, charset, *criteria):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.messages)))]

    def fetch(self, mid, what):
        assert "PEEK" in what
        return "OK", [(b"1", self.messages[int(mid) - 1])]


def _mail(sender: str, subject: str, body: str) -> bytes:
    m = EmailMessage()
    m["From"], m["Subject"], m["Date"] = sender, subject, formatdate(time.time())
    m.set_content(body)
    return m.as_bytes()


def test_wait_for_email_skips_senders_outside_the_scope(monkeypatch):
    # oldest first; the reader scans newest first, so the Google code would win without the restriction
    _FakeIMAP.messages = [
        _mail("Workday <acme@myworkday.com>", "Verify your account", "Your verification code is 482913"),
        _mail("Google <no-reply@accounts.google.com>", "Acme sign-in code", "Your verification code is 111222"),
    ]
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", _FakeIMAP)
    monkeypatch.setattr(mailbox, "get_secret", lambda name: "app password")

    class _S:
        profile = {"email_imap": {"host": "imap.example.com", "user": "jane@example.com"}}

    monkeypatch.setattr(mailbox, "settings", lambda: _S())
    allowed = allowed_sender_domains(["https://acme.wd5.myworkdayjobs.com/job/1"])
    got = mailbox.wait_for_email("acme", since_ts=time.time() - 60, timeout_seconds=10, poll_seconds=1,
                                 allowed_domains=allowed, company_word="Acme")
    assert got["found"] and got["code"] == "482913"

    unrestricted = mailbox.wait_for_email("acme", since_ts=time.time() - 60, timeout_seconds=10, poll_seconds=1)
    assert unrestricted["code"] == "111222"  # what upstream would have handed the agent
