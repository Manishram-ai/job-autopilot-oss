"""The vendored bot's own logic, offline: no Chrome, no LinkedIn, no claude.

runAiBot is imported with a stubbed browser; the Easy Apply modal is a small fake DOM that
answers exactly the locators the bot uses. run_claude is mocked.
"""

import json
import os
import sys
import tempfile
import types
from pathlib import Path

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))

import pytest
import yaml
from selenium.common.exceptions import NoSuchElementException
from selenium.webdriver.common.by import By

from autopilot import llm
from autopilot.linkedin import answers as A

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "linkedin-applier"


def import_vendored(name: str):
    """Import a vendored bot module with vendor/linkedin-applier on sys.path only while importing."""
    import importlib
    added = str(VENDOR) not in sys.path
    if added:
        sys.path.insert(0, str(VENDOR))
    try:
        return importlib.import_module(name)
    finally:
        if added:
            sys.path.remove(str(VENDOR))


@pytest.fixture(scope="module")
def bot():
    if "runAiBot" not in sys.modules:
        fake_chrome = types.ModuleType("modules.open_chrome")
        fake_chrome.options = fake_chrome.driver = fake_chrome.actions = fake_chrome.wait = None
        sys.modules["modules.open_chrome"] = fake_chrome
    return import_vendored("runAiBot")


# ----------------------------------------------------------------------------- fake DOM

class El:
    def __init__(self, tag="div", text="", attrs=None, kids=None, on_click=None, parent=None):
        self.tag_name, self.text, self.attrs = tag, text, dict(attrs or {})
        self.kids = dict(kids or {})
        self.value = self.attrs.get("value", "")
        self.selected = False
        self.clicks = 0
        self.on_click = on_click
        self.parent = parent

    def find_elements(self, by, value):
        hit = self.kids.get((by, value), self.kids.get(value))
        if hit is None:
            return []
        return list(hit) if isinstance(hit, list) else [hit]

    def find_element(self, by, value):
        found = self.find_elements(by, value)
        if not found:
            raise NoSuchElementException(f"{by} {value}")
        return found[0]

    def get_attribute(self, name):
        return self.value if name == "value" else self.attrs.get(name)

    def get_dom_attribute(self, name):
        return self.attrs.get(name)

    def is_selected(self): return self.selected
    def is_enabled(self): return True
    def is_displayed(self): return True
    def value_of_css_property(self, name): return "visible"
    def clear(self): self.value = ""
    def send_keys(self, s): self.value += s

    def click(self):
        self.clicks += 1
        self.selected = True
        if self.on_click:
            self.on_click()


class Option(El):
    def __init__(self, text, select):
        super().__init__("option", text)
        self.select = select

    def click(self):
        for o in self.select.options:
            o.selected = False
        self.selected = True


class SelectEl(El):
    def __init__(self, texts):
        super().__init__("select")
        self.options = [Option(t, self) for t in texts]
        self.options[0].selected = True

    def find_elements(self, by, value):
        if by == By.TAG_NAME and value == "option":
            return self.options
        prefix = ".//option[normalize-space(.) = "
        if by == By.XPATH and value.startswith(prefix):
            want = value[len(prefix):-1].strip("\"'")
            return [o for o in self.options if " ".join(o.text.split()) == want]
        return []

    @property
    def chosen(self):
        return next(o.text for o in self.options if o.selected)


REQUIRED = ".//*[@required or @aria-required='true']"     # first of runAiBot.required_marker_xpaths


def text_q(label, value="", required=False):
    inp = El("input", attrs={"type": "text", "value": value})
    kids = {".//input[@type='text']": inp, ".//label[@for]": El("label", label)}
    if required:
        kids[REQUIRED] = inp
    return El(kids=kids), inp


def select_q(label, options):
    sel = SelectEl(options)
    lab = El("label", kids={(By.TAG_NAME, "span"): El("span", label)})
    return El(kids={".//select": sel, (By.TAG_NAME, "label"): lab}), sel


def radio_q(label, options):
    inputs = [El("input", attrs={"id": f"r{i}", "value": f"urn:{i}"}) for i in range(len(options))]
    kids = {f'.//label[@for="r{i}"]': El("label", t) for i, t in enumerate(options)}
    kids['.//span[@data-test-form-builder-radio-button-form-component__title]'] = El(
        "span", kids={(By.CLASS_NAME, "visually-hidden"): El("span", label)})
    kids[(By.TAG_NAME, "input")] = inputs
    fieldset = El("fieldset", kids=kids)
    return El(kids={'.//fieldset[@data-test-form-builder-radio-button-form-component="true"]': fieldset}), inputs


def checkbox_q(label, box_label):
    box = El("input", attrs={"type": "checkbox", "id": "cb1"})
    return El(kids={".//input[@type='checkbox']": box, ".//span[@class='visually-hidden']": El("span", label),
                    ".//label[@for]": El("label", box_label)}), box


class FakeActions:
    def __init__(self):
        self.target = None

    def move_to_element(self, el):
        self.target = el
        return self

    def click(self):
        self.target.click()
        return self

    def send_keys(self, *keys):
        return self

    def perform(self):
        return None


class FakeClaude:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, prompt, **kw):
        self.calls.append(prompt)
        a = self.answers.pop(0) if self.answers else ""
        data = {"answer": a, "source": "resume", "never_answer_topic": "", "salary_history": False}
        return llm.LLMResult(data=data, text=json.dumps(data), session_id=None)


def ctx(**over):
    load = lambda n: yaml.safe_load((ROOT / "config" / f"{n}.example.yaml").read_text())
    c = A.build_context(load("profile"), load("answers"), load("resume"))
    c.update(over)
    return c


@pytest.fixture
def form(bot, monkeypatch, tmp_path):
    """Bot wired to fakes: typing is instant, Claude is mocked, events go to a temp file."""
    bot_settings = import_vendored("config.settings")
    connections = import_vendored("modules.ai.connections")
    cf = import_vendored("modules.clickers_and_finders")
    results = tmp_path / "results.jsonl"
    monkeypatch.setattr(bot_settings, "results_file", str(results))
    monkeypatch.setattr(bot, "human_type", lambda target, text: target.send_keys(text) if text else None)
    monkeypatch.setattr(bot, "buffer", lambda *a: None)
    monkeypatch.setattr(cf, "buffer", lambda *a: None)
    monkeypatch.setattr(bot, "actions", FakeActions())
    monkeypatch.setattr(bot, "first_name", "Jane")
    monkeypatch.setattr(bot, "last_name", "Doe")
    monkeypatch.setattr(bot, "full_name", "Jane Doe")
    claude = FakeClaude()
    monkeypatch.setattr(llm, "run_claude", claude)

    def make(**over):
        client = connections.AIClient(ctx(**over))
        connections.set_current_job(client, {"job_id": "9001", "title": "Backend Engineer", "company": "Initech"})
        monkeypatch.setattr(bot, "aiClient", client)
        return client

    make()
    ns = types.SimpleNamespace(bot=bot, claude=claude, results=results, make=make,
                               events=lambda: [json.loads(l) for l in results.read_text().splitlines()] if results.exists() else [])
    return ns


def modal(*questions):
    return El(kids={".//div[@data-test-form-element]": [q for q, _ in questions]})


# ----------------------------------------------------------------------------- plain functions

def test_search_url_carries_every_filter(bot):
    url = bot.search_url("Backend Engineer")
    assert url.startswith("https://www.linkedin.com/jobs/search/?keywords=Backend%20Engineer")
    for part in ("f_AL=true", "f_TPR=r3600", "sortBy=DD"):
        assert part in url


@pytest.mark.parametrize("text,hit", [
    ("You've reached today's Easy Apply limit. Save this job and continue applying tomorrow.", True),
    ("You have exceeded the daily application limit", True),
    ("We limit daily submissions to help ensure each application gets the right attention.", True),
    ("You've reached the character limit for this field", False),
    ("Enter a whole number between 0 and 99", False),
])
def test_daily_limit_message(bot, text, hit):
    assert bool(bot.daily_limit_re.search(text)) is hit


def test_title_filter(bot, monkeypatch):
    import re
    monkeypatch.setattr(bot, "title_include_res", [re.compile("engineer", re.I)])
    monkeypatch.setattr(bot, "title_exclude_res", [re.compile(r"\bmanager\b", re.I)])
    assert bot.title_filter_reason("Backend Engineer") is None
    assert "title_include" in bot.title_filter_reason("Data Scientist")
    assert "title_exclude" in bot.title_filter_reason("Engineering Manager")


def test_decline_options_map(bot):
    opts = ["Male", "Female", "I don't wish to answer"]
    assert bot.match_answer_to_option("Decline", opts) == 2
    assert bot.match_answer_to_option("Prefer not to say", ["Yes", "No", "Prefer not to say"]) == 2
    assert bot.match_answer_to_option("Yes", ["Yes", "No"]) == 0


# ----------------------------------------------------------------------------- answer_questions

def test_never_answer_question_raises(form):
    q = text_q("What is your current salary?")
    with pytest.raises(form.bot.NeverAnswer):
        form.bot.answer_questions(modal(q), set(), "New York")


def test_salary_history_left_blank_and_prefill_cleared(form):
    form.make(never_answer=[])
    q, inp = text_q("What is your current salary?", value="95000")
    form.bot.answer_questions(modal((q, inp)), set(), "New York")
    assert inp.value == ""
    assert "What is your current salary?" in form.bot.unanswered_questions
    assert form.claude.calls == []
    assert [e["source"] for e in form.events()] == ["salary_history"]


def test_mixed_form(form):
    name = text_q("First name")
    kafka = text_q("How many years of experience do you have with Kafka?")
    gender = select_q("Gender", ["Select an option", "Male", "Female", "Decline to self-identify"])
    k8s = radio_q("Do you have experience with Kubernetes?", ["Yes", "No"])
    hear = select_q("How did you hear about this job?", ["Select an option", "Indeed", "LinkedIn", "Referral"])
    consent = checkbox_q("Consent", "I certify that the information above is true and complete")
    form.claude.answers = ["4", "Yes"]
    form.bot.answer_questions(modal(name, kafka, gender, k8s, hear, consent), set(), "New York")
    assert name[1].value == "Jane"                                  # deterministic profile rule
    assert kafka[1].value == "4"                                    # Claude, from the resume
    assert gender[1].chosen == "Decline to self-identify"           # EEO default, no Claude
    assert [i.clicks for i in k8s[1]] == [1, 0]                     # Claude "Yes" -> first radio
    assert hear[1].chosen == "LinkedIn"
    assert consent[1].clicks == 0                                   # attestation never ticked
    assert any("certify" in u for u in form.bot.unanswered_questions)
    assert len(form.claude.calls) == 2
    sources = {e["question"]: e["source"] for e in form.events()}
    assert sources == {"How many years of experience do you have with Kafka?": "ai", "Gender": "eeo",
                       "Do you have experience with Kubernetes?": "ai"}


def test_unknown_citizenship_is_never_guessed(form):
    q = radio_q("Are you a U.S. citizen?", ["Yes", "No"])
    form.bot.answer_questions(modal(q), set(), "New York")
    assert [i.clicks for i in q[1]] == [0, 0]
    assert form.claude.calls == []


# ----------------------------------------------------------------------------- easy_apply flow

class FakeDriver(El):
    """Driver-level elements the Easy Apply flow touches."""

    def __init__(self, modal_el):
        super().__init__("html")
        self.modal = modal_el
        self.modal_open = True
        self.submitted = False
        self.discarded = False

        def discard():
            self.discarded = True
            self.modal_open = False

        self.close_btn = El("button", parent=self)
        self.discard_btn = El("button", "Discard", on_click=discard, parent=self)
        self.done_btn = El("span", "Done", parent=self)
        self.sent = El("h2", "Your application was sent to Initech", parent=self)

    def find_elements(self, by, value):
        b = sys.modules["runAiBot"]
        if by == By.CLASS_NAME and value == "jobs-easy-apply-modal":
            return [self.modal] if self.modal_open else []
        if value == ".//button[@data-test-modal-close-btn]":
            return [self.close_btn]
        if value == b.discard_button_xpath:
            return [self.discard_btn]
        if value == b.text_xpath("h2", "application was sent") and self.submitted:
            return [self.sent]
        if value == b.text_xpath("span", "Done"):
            return [self.done_btn]
        return []

    def execute_script(self, *args):
        return None

    def save_screenshot(self, path):
        return True


def apply_modal(bot, driver, *questions, reject=None):
    m = modal(*questions)
    resume_input = El("input", attrs={"type": "file"})
    m.kids[(By.NAME, "file")] = resume_input

    def submit():
        if reject:      # LinkedIn's validation refuses the form: the modal stays, an error shows
            m.kids[(By.CLASS_NAME, "artdeco-inline-feedback__message")] = El("span", reject)
            return
        driver.submitted = True
        driver.modal_open = False

    m.kids[bot.submit_button_xpath] = El("button", "Submit application", on_click=submit, parent=driver)
    driver.modal = m
    return m, resume_input


@pytest.fixture
def flow(form, monkeypatch, tmp_path):
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(form.bot, "default_resume_path", str(pdf))
    monkeypatch.setattr(form.bot, "useNewResume", True)

    original = form.bot.application_confirmation
    monkeypatch.setattr(form.bot, "application_confirmation", lambda m, timeout=8.0: original(m, 0.2))

    def start(*questions, dry_run, reject=None):
        driver = FakeDriver(None)
        m, resume_input = apply_modal(form.bot, driver, *questions, reject=reject)
        monkeypatch.setattr(form.bot, "driver", driver)
        monkeypatch.setattr(form.bot, "stop_before_submit", dry_run)
        job = {"job_id": "9001", "url": "https://www.linkedin.com/jobs/view/9001", "title": "Backend Engineer",
               "company": "Initech"}
        result = form.bot.easy_apply(job, "New York", "We use Go and Kafka.")
        return result, driver, resume_input

    form.start = start
    form.pdf = pdf
    return form


def test_dry_run_fills_then_discards(flow):
    result, driver, resume_input = flow.start(text_q("First name"), dry_run=True)
    assert result["result"] == "dry_run"
    assert driver.discarded and not driver.submitted
    assert resume_input.value == str(flow.pdf)                    # resume uploaded in the modal
    assert any("jane" in q.lower() for q in result["questions"])
    assert not any(e.get("event") == "submit_clicked" for e in flow.events())


def test_live_submits_and_confirms(flow):
    result, driver, _ = flow.start(text_q("First name"), dry_run=False)
    assert driver.submitted and not driver.discarded
    assert result["result"] == "applied"
    assert result["confirmation"] == "Your application was sent to Initech"
    assert [e["event"] for e in flow.events() if e["type"] == "job"] == ["submit_clicked"]


def test_never_answer_discards_and_needs_user(flow):
    result, driver, _ = flow.start(text_q("Have you ever been convicted of a felony?"), dry_run=False)
    assert result["result"] == "needs_user" and result["kind"] == "never_answer"
    assert result["topic"] == "criminal record or convictions"
    assert driver.discarded and not driver.submitted


def test_unanswerable_required_question_needs_user(flow):
    flow.claude.answers = ["", ""]
    result, driver, _ = flow.start(text_q("What is your CPA license number?", required=True), dry_run=False)
    assert result["result"] == "needs_user" and result["kind"] == "unanswered_questions"
    assert result["unanswered"] == ["What is your CPA license number?"]
    assert driver.discarded and not driver.submitted
    assert not any(e.get("event") == "submit_clicked" for e in flow.events())


def test_optional_blank_question_still_submits(flow):
    flow.claude.answers = [""]
    result, driver, _ = flow.start(text_q("Anything else you'd like to share?"), dry_run=False)
    assert result["result"] == "applied" and driver.submitted


def test_unanswered_radio_counts_as_required(flow):
    flow.claude.answers = [""]
    result, driver, _ = flow.start(radio_q("Do you hold a CPA license?", ["Yes", "No"]), dry_run=True)
    assert result["result"] == "needs_user" and not driver.submitted


def test_form_rejected_after_submit_is_not_unconfirmed(flow):
    result, driver, _ = flow.start(text_q("First name"), dry_run=False, reject="Please enter a valid answer")
    assert result["result"] == "needs_user"
    assert "Please enter a valid answer" in result["error"]
    assert driver.discarded and not driver.submitted


def test_every_global_name_in_the_bot_resolves(bot):
    """Typos in code paths only a live session reaches (apply_to_jobs, main) fail here instead."""
    import builtins
    import dis

    def missing(mod):
        out = set()

        def walk(code, where):
            for ins in dis.get_instructions(code):
                if ins.opname in ("LOAD_GLOBAL", "LOAD_NAME") and ins.argval not in vars(mod) \
                        and not hasattr(builtins, ins.argval):
                    out.add((where, ins.argval))
            for const in code.co_consts:
                if isinstance(const, types.CodeType):
                    walk(const, f"{where}.{const.co_name}")

        for name, obj in vars(mod).items():
            if isinstance(obj, types.FunctionType) and obj.__module__ == mod.__name__:
                walk(obj.__code__, name)
        return out

    for name in ("runAiBot", "modules.helpers", "modules.clickers_and_finders", "modules.ai.connections",
                 "modules.validator"):
        assert missing(import_vendored(name)) == set(), name
