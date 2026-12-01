"""Send-and-verify against the local mock ATS, in a real headless Chrome over CDP. No LLM, no network."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_ats import server as mock  # noqa: E402

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
pytestmark = pytest.mark.skipif(not Path(CHROME).exists(), reason="Google Chrome not installed")


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def chrome():
    # A fresh port per run: a Chrome from a previous run that is still shutting down can't answer for this one.
    port = _free_port()
    profile = tempfile.mkdtemp(prefix="ap-test-chrome-")
    proc = subprocess.Popen([CHROME, "--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                             "--no-first-run", "--no-default-browser-check", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ep = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            urllib.request.urlopen(ep + "/json/version", timeout=1)
            break
        except Exception:
            time.sleep(0.25)
    yield ep
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture(scope="module")
def site():
    srv, port = mock.start()
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()


@pytest.fixture
def resume_pdf(tmp_path):
    p = tmp_path / "Jane-Doe-Resume.pdf"
    p.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
    return p


def _fill(ep: str, url: str, resume: Path, phone: str = "+1 555 555 0100") -> str:
    """Do what the agent would do: open the form and fill everything except sending."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        b = pw.chromium.connect_over_cdp(ep)
        ctx = b.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url)
        page.fill("#first_name", "Jane")
        page.fill("#last_name", "Doe")
        page.fill("#email", "jane@example.com")
        page.fill("#phone", phone)
        page.set_input_files("#resume", str(resume))
        page.select_option("#country", "United States")
        page.select_option("#q_auth", "Yes")
        page.select_option("#q_sponsor", "No")
        page.fill("#q_why", "I build payment systems and want to work on Acme's ledger.")
        page.fill("#q_years_go", "4")
        page.check("#consent")
        return page.url


def test_classify_patterns():
    from autopilot.apply.verify import classify

    assert classify("https://jobs.lever.co/acme/123/thanks", "")[0] == "submitted"
    assert classify("https://x.com/a", "Thank you for applying! We'll be in touch.")[0] == "submitted"
    assert classify("https://x.com/a", "Your application has been submitted.")[0] == "submitted"
    assert classify("https://x.com/a", "Phone: This field is required")[0] == "rejected"
    assert classify("https://x.com/a", "Senior Backend Engineer. Apply now.")[0] == "unknown"


def test_submit_confirmed(chrome, site, resume_pdf, tmp_path):
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/101", resume_pdf)
    res = submit_and_verify(chrome, url, "#submit_app", "Submit application", "", tmp_path / "s.png", wait_s=15)
    assert res.outcome == "submitted", res
    assert any(s["job"] == "101" for s in mock.SUBMISSIONS)
    sub = next(s for s in mock.SUBMISSIONS if s["job"] == "101")
    assert sub["fields"]["resume"]["filename"] == "Jane-Doe-Resume.pdf"


def test_server_side_rejection(chrome, site, resume_pdf, tmp_path):
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/strict/202", resume_pdf)
    res = submit_and_verify(chrome, url, "#submit_app", "Submit application", "", tmp_path / "s.png", wait_s=10)
    assert res.outcome == "rejected", res
    assert not any(s["job"] == "202" for s in mock.SUBMISSIONS)


def test_browser_validation_blocks_send(chrome, site, resume_pdf, tmp_path):
    """A required field left empty: the browser blocks the send, nothing leaves the page."""
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/303", resume_pdf)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        page = pw.chromium.connect_over_cdp(chrome).contexts[0].pages[0]
        page.fill("#q_why", "")
    res = submit_and_verify(chrome, url, "#submit_app", "Submit application", "", tmp_path / "s.png", wait_s=6)
    assert res.outcome in ("rejected", "unconfirmed"), res
    assert any("Why" in f or "q_why" in f for f in res.invalid), res.invalid
    assert not any(s["job"] == "303" for s in mock.SUBMISSIONS)


def test_disabled_button_never_clicked(chrome, site, resume_pdf, tmp_path):
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/disabled/404", resume_pdf)
    res = submit_and_verify(chrome, url, "#submit_app", "Submit application", "", tmp_path / "s.png", wait_s=5)
    assert res.outcome == "never_clicked", res


def test_ambiguous_selector(chrome, site, resume_pdf, tmp_path):
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/505", resume_pdf)
    res = submit_and_verify(chrome, url, "input", "", "", tmp_path / "s.png", wait_s=5)
    assert res.outcome == "ambiguous", res


def _inject(ep: str, js: str) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        pw.chromium.connect_over_cdp(ep).contexts[0].pages[0].evaluate(js)


def test_same_send_button_shown_twice_is_clicked_once(chrome, site, resume_pdf, tmp_path):
    """Brassring's review page shows "Send my application" at the top and the bottom: one action, not ambiguous."""
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/606", resume_pdf)
    _inject(chrome, """() => { document.getElementById('submit_app').classList.add('send');
        document.body.insertAdjacentHTML('afterbegin',
          '<button type="submit" form="application_form" class="send">Submit application</button>'); }""")
    res = submit_and_verify(chrome, url, "button.send", "Submit application", "", tmp_path / "s.png", wait_s=15)
    assert res.outcome == "submitted", res
    assert sum(s["job"] == "606" for s in mock.SUBMISSIONS) == 1


def test_different_buttons_matching_stay_ambiguous(chrome, site, resume_pdf, tmp_path):
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/607", resume_pdf)
    _inject(chrome, """() => { document.getElementById('submit_app').classList.add('send');
        document.body.insertAdjacentHTML('afterbegin', '<button type="button" class="send">Save draft</button>'); }""")
    res = submit_and_verify(chrome, url, "button.send", "", "", tmp_path / "s.png", wait_s=5)
    assert res.outcome == "ambiguous", res
    assert not any(s["job"] == "607" for s in mock.SUBMISSIONS)


BANNER = """(decline) => {{ document.body.insertAdjacentHTML('beforeend',
  '<input type="hidden" id="cookie_choice" name="cookie_choice" form="application_form" value="none">' +
  '<div id="ccpaCookieBanner" style="position:fixed;inset:0;background:#fff;z-index:99">' +
  '<p>We use cookies to show you personalized ads.</p>' +
  {decline} +
  '<button type="button" onclick="document.getElementById(\\'cookie_choice\\').value=\\'accepted\\';' +
  'this.parentElement.remove()">Yes, I accept</button></div>'); }}"""
DECLINE_BTN = ("'<button type=\"button\" id=\"bannerDeclineButton\" onclick=\"document.getElementById(\\'cookie_choice\\')"
               ".value=\\'declined\\';this.parentElement.remove()\">No, I decline</button>'")


def test_cookie_banner_over_send_is_declined_then_sent(chrome, site, resume_pdf, tmp_path):
    """A pinned cookie banner sits on top of Submit. Decline it (never accept), then send."""
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/708", resume_pdf)
    _inject(chrome, BANNER.format(decline=DECLINE_BTN))
    res = submit_and_verify(chrome, url, "#submit_app", "Submit application", "", tmp_path / "s.png", wait_s=15)
    assert res.outcome == "submitted", res
    sub = next(s for s in mock.SUBMISSIONS if s["job"] == "708")
    assert sub["fields"]["cookie_choice"] == "declined"


def test_cookie_banner_without_decline_is_hidden_not_accepted(chrome, site, resume_pdf, tmp_path):
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/709", resume_pdf)
    _inject(chrome, BANNER.format(decline="''"))
    res = submit_and_verify(chrome, url, "#submit_app", "Submit application", "", tmp_path / "s.png", wait_s=15)
    assert res.outcome == "submitted", res
    sub = next(s for s in mock.SUBMISSIONS if s["job"] == "709")
    assert sub["fields"]["cookie_choice"] == "none"


def test_other_overlay_over_send_is_not_clicked_through(chrome, site, resume_pdf, tmp_path):
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/710", resume_pdf)
    _inject(chrome, """() => document.body.insertAdjacentHTML('beforeend',
        '<div id="modal" style="position:fixed;inset:0;background:#fff;z-index:99">Are you sure?</div>')""")
    res = submit_and_verify(chrome, url, "#submit_app", "Submit application", "", tmp_path / "s.png", wait_s=5)
    assert res.outcome == "never_clicked", res
    assert "intercepts pointer events" in res.evidence
    assert not any(s["job"] == "710" for s in mock.SUBMISSIONS)


def _fill_frame(ep: str, url: str, resume: Path) -> str:
    """Fill the Greenhouse form embedded in a careers page's iframe; returns the careers page's address."""
    import re as _re

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        page = pw.chromium.connect_over_cdp(ep).contexts[0].pages[0]
        page.goto(url)
        page.wait_for_selector("#grnhse_iframe")
        fr = None
        for _ in range(40):
            fr = page.frame(url=_re.compile(r"/gh/\d+$"))
            if fr and fr.query_selector("#first_name"):
                break
            page.wait_for_timeout(250)
        fr.fill("#first_name", "Jane")
        fr.fill("#last_name", "Doe")
        fr.fill("#email", "jane@example.com")
        fr.fill("#phone", "+1 555 555 0100")
        fr.set_input_files("#resume", str(resume))
        fr.select_option("#country", "United States")
        fr.select_option("#q_auth", "Yes")
        fr.select_option("#q_sponsor", "No")
        fr.fill("#q_why", "I build payment systems.")
        fr.fill("#q_years_go", "4")
        fr.check("#consent")
        return page.url


def test_form_in_an_iframe_behind_a_hidden_lone_match_is_sent(chrome, site, resume_pdf, tmp_path):
    """A careers page that embeds Greenhouse: button[type='submit'] finds only the careers page's hidden search button; the real form is the
    embedded Greenhouse iframe, and its confirmation shows inside the frame."""
    from autopilot.apply.verify import submit_and_verify

    url = _fill_frame(chrome, f"{site}/embed/811", resume_pdf)
    res = submit_and_verify(chrome, url, "button[type='submit']", "Submit application", "", tmp_path / "s.png",
                            wait_s=15)
    assert res.outcome == "submitted", res
    assert sum(s["job"] == "811" for s in mock.SUBMISSIONS) == 1


def test_small_floating_widget_over_send_is_hidden(chrome, site, resume_pdf, tmp_path):
    """A chat-assistant bubble is pinned over Submit."""
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/812", resume_pdf)
    _inject(chrome, """() => { const b = document.getElementById('submit_app');
        b.scrollIntoView({block: 'center'}); const r = b.getBoundingClientRect();
        document.body.insertAdjacentHTML('beforeend', `<div id="copilot" style="position:fixed;z-index:99;
          left:${r.x - 20}px;top:${r.y - 20}px;width:${r.width + 120}px;height:${r.height + 60}px;background:#eef">
          <p>Hi, are you looking for a job?</p><button type="button">Ask a question</button></div>`); }""")
    res = submit_and_verify(chrome, url, "#submit_app", "Submit application", "", tmp_path / "s.png", wait_s=15)
    assert res.outcome == "submitted", res


CODE_BOXES = """() => { const f = document.getElementById('application_form');
  document.getElementById('first_name').insertAdjacentHTML('beforebegin',
    '<label>What is your home Zip Code? <input id="q_zip" aria-label="What is your home Zip Code?" value="10001"></label>');
  let html = '<fieldset id="email-verification"><legend>A verification code was sent to jane@example.com. To submit ' +
             'your application, enter the 8-character code to confirm you are a human.</legend>';
  for (let i = 0; i < 8; i++) html += `<input id="security-input-${i}" maxlength="1" type="text">`;
  f.insertAdjacentHTML('beforeend', html + '</fieldset>');
  const btn = document.getElementById('submit_app'); btn.disabled = true;
  const boxes = [...document.querySelectorAll('[id^=security-input-]')];
  boxes.forEach((b, i) => b.addEventListener('input', () => {
    if (b.value && boxes[i + 1]) boxes[i + 1].focus();
    btn.disabled = boxes.map(x => x.value).join('').length !== 8; })); }"""


def test_code_goes_into_the_code_boxes_not_a_zip_code_field(chrome, site, resume_pdf, tmp_path):
    """A "Zip Code" question above Greenhouse's 8 boxes must not take the code; Submit enables once typed."""
    from playwright.sync_api import sync_playwright

    from autopilot.apply.verify import enter_code

    url = _fill(chrome, f"{site}/gh/813", resume_pdf)
    _inject(chrome, CODE_BOXES)
    assert enter_code(chrome, url, "Ab3dE6gH") == ""
    with sync_playwright() as pw:
        page = pw.chromium.connect_over_cdp(chrome).contexts[0].pages[0]
        assert "".join(page.input_value(f"#security-input-{i}") for i in range(8)) == "Ab3dE6gH"
        assert page.input_value("#q_zip") == "10001"
        assert page.is_enabled("#submit_app")


def test_code_that_does_not_stick_is_reported(chrome, site, resume_pdf, tmp_path):
    from autopilot.apply.verify import enter_code

    url = _fill(chrome, f"{site}/gh/814", resume_pdf)
    _inject(chrome, CODE_BOXES)
    _inject(chrome, """() => document.querySelectorAll('[id^=security-input-]').forEach(
        b => b.addEventListener('input', () => { b.value = ''; }))""")
    assert "did not land" in enter_code(chrome, url, "Ab3dE6gH")


def test_code_prompt_already_showing_hands_over_to_the_code_step(chrome, site, resume_pdf, tmp_path):
    """On retry the page still shows the code prompt and Submit is disabled until the code is typed."""
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/815", resume_pdf)
    _inject(chrome, CODE_BOXES)
    res = submit_and_verify(chrome, url, "#submit_app", "Submit application", "", tmp_path / "s.png", wait_s=5)
    assert res.outcome == "code_required", res
    assert not any(s["job"] == "815" for s in mock.SUBMISSIONS)


PUZZLE_AFTER_SEND = """() => { const f = document.getElementById('application_form');
  f.addEventListener('submit', (e) => {
    if (f.dataset.solved) return;
    e.preventDefault();
    document.body.insertAdjacentHTML('beforeend', '<iframe id="hc" title="Main content of the hCaptcha challenge" ' +
      'srcdoc="<p>Tap every object that soaks up water</p>" ' +
      'style="position:fixed;top:10%;left:10%;width:400px;height:400px;z-index:99999;background:#fff"></iframe>');
    setTimeout(() => { document.getElementById('hc').remove(); f.dataset.solved = '1'; f.submit(); }, 6000);
  }, true);
}"""


def test_puzzle_after_send_waits_for_the_person_when_they_can_see_it(chrome, site, resume_pdf, tmp_path):
    """Recruitee: an hCaptcha puzzle opens only after Submit. In a visible window the send step
    asks the person once and waits for them (the page's own timer stands in for them here) instead of giving up."""
    from autopilot.apply.verify import submit_and_verify

    url = _fill(chrome, f"{site}/gh/816", resume_pdf)
    _inject(chrome, PUZZLE_AFTER_SEND)
    asked = []
    res = submit_and_verify(chrome, url, "#submit_app", "Submit application", "", tmp_path / "s.png", wait_s=2,
                            human_wait_s=30, on_challenge=lambda: asked.append(1))
    assert res.outcome == "submitted", res
    assert asked == [1]
    assert any(s["job"] == "816" for s in mock.SUBMISSIONS)
