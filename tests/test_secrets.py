"""Generated site passwords must satisfy the strictest ATS rules (Taleo's character set, no triple repeats)."""

import re

from autopilot.secrets import generate_password

TALEO_ALLOWED = set("!#$%&()*+,-./0123456789:;<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[\\]_`abcdefghijklmnopqrstuvwxyz{|}~")


def test_generated_passwords_meet_taleo_rules():
    for _ in range(2000):
        pw = generate_password()
        assert 6 <= len(pw) <= 32 and set(pw) <= TALEO_ALLOWED
        assert re.search(r"[A-Z]", pw) and re.search(r"[a-z]", pw) and re.search(r"\d", pw)
        assert not re.search(r"(.)\1\1", pw)
        assert pw[0].isalpha()


def test_generated_passwords_survive_dotenv():
    """The password is written to a .env file for Playwright MCP: no comment, expansion or quote characters."""
    for _ in range(2000):
        assert not set(generate_password()) & set("#$'\"`\\ ")
