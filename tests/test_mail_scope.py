"""apply.restrict_email_senders: the agent's wait_for_email reads only mail from this job's applicant system, the
sites the application runs on and the employer's own domain. No network: IMAP is faked. Every address is fictional
(example-* domains); real-world services appear only as the domains the code itself lists."""

from __future__ import annotations

import time
from email.message import EmailMessage
from email.utils import formatdate

import pytest

from autopilot.apply import mailbox
from autopilot.apply.mailbox import allowed_sender_domains, base_domain, sender_allowed, sender_domain


def test_base_domain():
    assert base_domain("acme.wd5.myworkdayjobs.com") == "myworkdayjobs.com"
    assert base_domain("careers.acme.co.uk") == "acme.co.uk"
    assert base_domain("www.acme.com") == "acme.com"
    assert base_domain("boards.greenhouse.io:443") == "greenhouse.io"


def test_scope_is_this_jobs_system_only():
    allowed = allowed_sender_domains(["https://acme.wd5.myworkdayjobs.com/job/1"], ["mail.example-ats.io"],
                                     ats={"workday"})
    assert allowed[0] == "myworkdayjobs.com"
    assert "myworkday.com" in allowed and "mail.example-ats.io" in allowed
    # HR / payroll platforms people use at their current job are not in scope for a Workday job...
    for other in ("rippling.com", "bamboohr.com", "paylocity.com", "greenhouse-mail.io"):
        assert other not in allowed
    # ...and Workday's own mail is not in scope for a Greenhouse job.
    gh = allowed_sender_domains(["https://job-boards.greenhouse.io/acme/jobs/1"], ats={"greenhouse"})
    assert "greenhouse-mail.io" in gh and "myworkday.com" not in gh


def test_job_boards_and_webmail_never_count_unless_added_by_hand():
    allowed = allowed_sender_domains(["https://www.linkedin.com/jobs/view/1", "click.appcast.io/t/x",
                                      "https://github.com/example/jobs"], ats={"linkedin", "other"})
    assert allowed == []
    assert not sender_allowed("LinkedIn <security-noreply@linkedin.com>", allowed, company_word="LinkedIn")
    added = allowed_sender_domains([], ["linkedin.com"])
    assert sender_allowed("LinkedIn <jobs-noreply@linkedin.com>", added)


def test_employer_name_must_match_the_whole_domain_label():
    allowed: list[str] = []
    assert sender_allowed("Acme Talent <talent@acmecorp.com>", allowed, company_word="Acme Corp")
    assert sender_allowed("Acme <jobs@acme-careers.com>", allowed, company_word="Acme, Inc.")
    assert sender_allowed("x <jobs@blueharbor.com>", allowed, company_word="The Blue Harbor Company")
    # a famous brand that only shares the employer's first word is not the employer
    assert not sender_allowed("x <no-reply@example-bluecross.com>", allowed, company_word="The Blue Harbor Company")
    assert not sender_allowed("x <no-reply@bluecross.com>", allowed, company_word="The Blue Harbor Company")
    assert not sender_allowed("Apple <no-reply@apple.com>", allowed, company_word="Apple Leisure Group")
    assert not sender_allowed("x@ab.com", allowed, company_word="AB")  # too short to match by name
    assert not sender_allowed("no address", allowed)
    assert sender_allowed("anyone@anywhere.example", None)  # restriction off


def test_sender_is_read_from_the_raw_header():
    raw = "=?UTF-8?Q?Acme=2C_Inc=2E?= <talent@example-ats.io>"  # decodes to an unquoted "Acme, Inc."
    assert sender_domain(raw) == "example-ats.io"
    assert sender_allowed(raw, ["example-ats.io"])
    assert sender_domain("Acme, Inc. <talent@example-ats.io>") == "example-ats.io"  # unquoted: angle address
    assert sender_domain('"Acme Hiring" <talent@example-ats.io>') == "example-ats.io"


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


@pytest.fixture
def inbox(monkeypatch):
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", _FakeIMAP)
    monkeypatch.setattr(mailbox, "get_secret", lambda name: "app password")

    class _S:
        profile = {"email_imap": {"host": "imap.example.com", "user": "jane@example.com"}}

    monkeypatch.setattr(mailbox, "settings", lambda: _S())
    return _FakeIMAP


def test_wait_for_email_skips_senders_outside_the_scope(inbox):
    # oldest first; the reader scans newest first, so the identity-provider code would win without the restriction
    inbox.messages = [
        _mail("Workday <acme@myworkday.com>", "Verify your account", "Your verification code is 482913"),
        _mail("Example ID <no-reply@accounts.example-idp.com>", "Acme sign-in code", "Your verification code is 111222"),
    ]
    allowed = allowed_sender_domains(["https://acme.wd5.myworkdayjobs.com/job/1"], ats={"workday"})
    got = mailbox.wait_for_email("acme", since_ts=time.time() - 60, timeout_seconds=10, poll_seconds=1,
                                 allowed_domains=allowed, company_word="Acme")
    assert got["found"] and got["code"] == "482913"

    unrestricted = mailbox.wait_for_email("acme", since_ts=time.time() - 60, timeout_seconds=10, poll_seconds=1)
    assert unrestricted["code"] == "111222"  # what an unrestricted read would hand the agent


@pytest.mark.parametrize("from_line", [
    "=?UTF-8?Q?Acme=2C_Inc=2E?= <no-reply@us.greenhouse-mail.io>",  # as sent: an encoded word
    "Acme, Inc. <no-reply@us.greenhouse-mail.io>",                    # already decoded and unquoted by some relay
])
def test_wait_for_email_accepts_a_display_name_with_a_comma(inbox, from_line):
    inbox.messages = [(f"From: {from_line}\r\nSubject: Security code\r\nDate: {formatdate(time.time())}\r\n"
                       "Content-Type: text/plain\r\n\r\nYour code is 55667788\r\n").encode()]
    allowed = allowed_sender_domains(["https://job-boards.greenhouse.io/acme/jobs/1"], ats={"greenhouse"})
    got = mailbox.wait_for_email("acme", since_ts=time.time() - 60, timeout_seconds=10, poll_seconds=1,
                                 allowed_domains=allowed, company_word="Acme")
    assert got["found"] and got["code"] == "55667788"


def test_agent_scope_uses_the_apply_link_not_the_board_listing(monkeypatch):
    from autopilot.apply import tools_server as ts

    class _S:
        def section(self, name):
            return {"restrict_email_senders": True, "email_allowed_senders": []} if name == "apply" else {}

    job = {"url": "https://www.linkedin.com/jobs/view/1", "apply_url": "https://acme.wd5.myworkdayjobs.com/x/job/1",
           "ats": "workday", "company": "Acme"}
    monkeypatch.setattr(ts, "settings", lambda: _S())
    monkeypatch.setattr(ts, "JOB_ID", 1)
    monkeypatch.setattr(ts, "TARGET_HOST", "acme.wd5.myworkdayjobs.com")
    monkeypatch.setattr(ts.db, "connect", lambda: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(ts.db, "get_job", lambda conn, jid: job)
    allowed, company = ts._mail_scope()
    assert company == "Acme" and "myworkday.com" in allowed and "linkedin.com" not in allowed
