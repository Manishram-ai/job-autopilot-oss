'''
Author:     Sai Vignesh Golla
LinkedIn:   https://www.linkedin.com/in/saivigneshgolla/

Copyright (c) 2024-2026 Sai Vignesh Golla

License:    MIT License
            https://opensource.org/license/mit

GitHub:     https://github.com/GodsScion/Auto_job_applier_linkedIn

Support me: https://github.com/sponsors/GodsScion

version:    26.01.20.5.08

Modified for job-autopilot (see NOTICE.md). In short: runs unattended as a subprocess of
`autopilot.linkedin.run_linkedin`, on a persistent Chrome profile the user signed in to
by hand (it never types a password), answers unknown questions with Claude Code headless,
honours never_answer / EEO / salary-history rules, and reports every job as JSON lines
(`results_file`) that job-autopilot ingests into its SQLite ledger.

Exit codes: 0 done, 3 not signed in to LinkedIn, 4 Chrome failed, 5 bad config, 1 crash.
'''


# Imports
import os
import re
import sys
import csv
import signal

# Raise the CSV field-size cap so very long job descriptions don't trip the writer.
csv.field_size_limit(1000000)

from random import shuffle
from datetime import datetime
from urllib.parse import urlencode, quote

from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support.select import Select
from selenium.webdriver.remote.webelement import WebElement
from selenium.common.exceptions import NoSuchElementException, ElementClickInterceptedException, NoSuchWindowException, ElementNotInteractableException, WebDriverException

from config.personals import *
from config.questions import *
from config.search import *
from config.secrets import use_AI, ai_provider
from config.settings import *

from modules.helpers import *
from modules.validator import validate_config

EXIT_OK, EXIT_CRASH, EXIT_NOT_SIGNED_IN, EXIT_CHROME_FAILED, EXIT_BAD_CONFIG = 0, 1, 3, 4, 5

if __name__ == "__main__":
    # Validate BEFORE modules.open_chrome starts Chrome: a bad generated config must not
    # leave a browser window behind.
    try:
        validate_config()
    except Exception as _e:
        logger.error("Invalid generated config: %s", _e)
        emit({"type": "run", "event": "config_invalid", "error": str(_e)[:500]})
        sys.exit(EXIT_BAD_CONFIG)
    if not default_resume_path or not os.path.exists(default_resume_path):
        emit({"type": "run", "event": "resume_missing", "path": default_resume_path})
        sys.exit(EXIT_BAD_CONFIG)

from modules.open_chrome import *
from modules.clickers_and_finders import *

if use_AI:
    from modules.ai.connections import (create_ai_client, extract_skills, answer_question, close_ai_client,
                                        set_current_job, precheck, NeverAnswer, AIUnavailable)
else:
    class NeverAnswer(Exception): pass          # never raised without the AI layer
    class AIUnavailable(Exception): pass
    def precheck(*args, **kwargs): return None
    def set_current_job(*args, **kwargs): return None

from typing import Literal


#< Global Variables and logics

if run_in_background == True:
    run_non_stop = False

# Unattended only: every dialog the upstream bot could raise (pause before submit, pause at
# a failed question, pause after filters, alerts) is gone. Nothing here waits for a human.
pause_at_failed_question = False
pause_before_submit = False
pause_after_filters = False

first_name = first_name.strip()
middle_name = middle_name.strip()
last_name = last_name.strip()
full_name = first_name + " " + middle_name + " " + last_name if middle_name else first_name + " " + last_name

useNewResume = True
randomly_answered_questions = set()
# Questions the LAST `answer_questions` pass could not answer at all - reset every pass.
# Two identical passes in a row means the form can never advance on its own.
unanswered_questions = set()
# job-autopilot: the subset LinkedIn marks as required (or that we cannot tell). Any of
# these left on the final page means "do not submit": the job goes to needs-you.
required_unanswered = set()

class StoppedBeforeSubmit(Exception):
    '''
    Raised when `stop_before_submit` (dry run) deliberately halts a fully-filled
    application at the Review step. Nothing failed - it is reported as "dry_run".
    '''


class UnansweredQuestions(Exception):
    '''
    Raised when required questions have no truthful answer. The job goes to the user's
    needs-you list - there is nothing broken to retry, the user has to answer.
    '''


class StopRun(BaseException):
    '''
    Ends the whole run: per-run attempt limit, today's submission cap, LinkedIn's daily
    Easy Apply limit, or Claude Code unavailable. A BaseException so none of the many
    `except Exception` blocks below can swallow it.
    '''
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


tabs_count = 1
easy_applied_count = 0
external_jobs_count = 0
failed_count = 0
skip_count = 0
dry_run_count = 0
needs_user_count = 0
attempts_count = 0
submitted_count = 0
dailyEasyApplyLimitReached = False

re_experience = re.compile(r'[(]?\s*(\d+)\s*[)]?\s*[-to]*\s*\d*[+]*\s*year[s]?', re.IGNORECASE)

# Desired salary from config/profile.yaml (preferences.desired_salary). Empty = leave
# salary fields blank. Current/previous pay (salary history) is never answered at all.
_desired_salary_number = int(re.sub(r"[^\d]", "", desired_salary) or 0) if isinstance(desired_salary, str) else int(desired_salary or 0)
desired_salary = str(_desired_salary_number) if _desired_salary_number else ""
desired_salary_lakhs = str(round(_desired_salary_number / 100000, 2)) if _desired_salary_number else ""
desired_salary_monthly = str(round(_desired_salary_number / 12)) if _desired_salary_number else ""

# notice_period is in days; -1 = unknown (Claude reads the profile's wording instead).
notice_period_months = str(notice_period//30) if notice_period >= 0 else ""
notice_period_weeks = str(notice_period//7) if notice_period >= 0 else ""
notice_period = str(notice_period) if notice_period >= 0 else ""

aiClient = None
about_company_for_ai = None  # filled in later, once we're processing a specific job

# Dry run: fill everything in, reach the Review step, then discard instead of submitting.
stop_before_submit = globals().get("stop_before_submit", True)

# "Are you legally authorized to work here?" is a different question from "do you need
# sponsorship?". Read defensively so an older config keeps working.
legally_authorized = globals().get("legally_authorized", "Yes")

title_include_res = [re.compile(p, re.I) for p in title_include]
title_exclude_res = [re.compile(p, re.I) for p in title_exclude]

#>


#< Login detection
# The bot never logs in and never types a password. It runs on the persistent Chrome
# profile (`chrome_user_data_dir`) the user signed in to by hand with
# `autopilot.linkedin.open_linkedin_login()`, and stops when that session is gone.
#
# The login page is React now: no <form>, no button[type=submit], ids regenerated per
# render. The exact-text "Sign in" button is the stable handle, and it has to be an EXACT
# match - "Sign in with Apple" sits above the real button in the DOM.
sign_in_button_xpath = '//button[normalize-space(.)="Sign in"]'


def is_logged_in_LN() -> bool:
    '''
    Function to check if user is logged-in in LinkedIn
    * Returns: `True` if user is logged-in or `False` if not
    '''
    # The feed URL now carries query params (?trk=...), so match a prefix, not the whole URL.
    if driver.current_url.startswith("https://www.linkedin.com/feed"): return True
    if try_linkText(driver, "Sign in"): return False
    # click=False: this is a check, it must not press Sign in as a side effect.
    if try_xp(driver, sign_in_button_xpath, False):  return False
    if try_linkText(driver, "Join now"): return False
    print_lg("Didn't find Sign in link, so assuming user is logged in!")
    return True


def linkedin_session_state() -> str:
    '''
    "signed_in", "not_signed_in" or "checkpoint" (LinkedIn wants a security check).
    Opens the feed: a live session stays there, a dead one is redirected to login/authwall.
    '''
    driver.get("https://www.linkedin.com/feed/")
    buffer(3)
    url = (driver.current_url or "").lower()
    if "/checkpoint" in url or "/challenge" in url:
        return "checkpoint"
    if url.startswith("https://www.linkedin.com/feed"):
        return "signed_in"
    if any(part in url for part in ("/login", "/authwall", "/uas/", "/signup", "/start/join", "/signin")):
        return "not_signed_in"
    return "signed_in" if is_logged_in_LN() else "not_signed_in"
#>



def get_applied_job_ids() -> set[str]:
    '''
    Function to get a `set` of applied job's Job IDs
    * Returns a set of Job IDs from existing applied jobs history csv file
    '''
    job_ids: set[str] = set()
    try:
        with open(file_name, 'r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for row in reader:
                if row: job_ids.add(row[0])
    except FileNotFoundError:
        print_lg(f"The CSV file '{file_name}' does not exist.")
    return job_ids



def search_url(term: str) -> str:
    '''
    job-autopilot: the job search URL with every filter we use encoded in it, so nothing
    depends on the "All filters" panel. f_AL=true is Easy Apply only, f_TPR=r3600 posted in
    the past hour (the panel offers nothing fresher than "Past 24 hours"), sortBy=DD most
    recent first.
    '''
    params = {"keywords": term}
    if search_location.strip(): params["location"] = search_location.strip()
    if url_filters:
        if easy_apply_only: params["f_AL"] = "true"
        if time_posted_seconds: params["f_TPR"] = f"r{int(time_posted_seconds)}"
        if sort_by == "Most recent": params["sortBy"] = "DD"
        elif sort_by == "Most relevant": params["sortBy"] = "R"
    return "https://www.linkedin.com/jobs/search/?" + urlencode(params, quote_via=quote)



def set_search_location() -> None:
    '''
    Function to set search location
    '''
    if search_location.strip():
        try:
            print_lg(f'Setting search location as: "{search_location.strip()}"')
            search_location_ele = try_xp(driver, ".//input[@aria-label='City, state, or zip code'and not(@disabled)]", False) #  and not(@aria-hidden='true')]")
            text_input(actions, search_location_ele, search_location, "Search Location")
        except ElementNotInteractableException:
            try_xp(driver, ".//label[@class='jobs-search-box__input-icon jobs-search-box__keywords-label']")
            actions.send_keys(Keys.TAB, Keys.TAB).perform()
            actions.key_down(Keys.COMMAND if sys.platform == "darwin" else Keys.CONTROL).send_keys("a").key_up(Keys.COMMAND if sys.platform == "darwin" else Keys.CONTROL).perform()
            human_type(actions, search_location.strip())
            sleep(2)
            actions.send_keys(Keys.ENTER).perform()
            try_xp(driver, ".//button[@aria-label='Cancel']")
        except Exception as e:
            try_xp(driver, ".//button[@aria-label='Cancel']")
            logger.warning("Failed to update search location, continuing with default location! %s", e)


def recommended_filter_wait(gap: int) -> int:
    '''Pause between filter sections; only skipped when the user asked for no click gap at all.'''
    return 0 if gap < 1 else 1


def apply_filters() -> None:
    '''
    Function to apply job search filters through the "All filters" panel.
    Only used when `url_filters` is False (the URL already carries them otherwise).
    '''
    set_search_location()

    try:
        recommended_wait = recommended_filter_wait(click_gap)

        # element_to_be_clickable, not presence: the filters button renders before it's usable.
        wait.until(EC.element_to_be_clickable((By.XPATH, '//button[normalize-space()="All filters"]'))).click()
        buffer(recommended_wait)

        wait_span_click(driver, sort_by)
        wait_span_click(driver, date_posted)
        buffer(recommended_wait)

        multi_sel_noWait(driver, experience_level)
        multi_sel_noWait(driver, companies, actions)
        if experience_level or companies: buffer(recommended_wait)

        multi_sel_noWait(driver, job_type)
        multi_sel_noWait(driver, on_site)
        if job_type or on_site: buffer(recommended_wait)

        if easy_apply_only: boolean_button_click(driver, actions, "Easy Apply")

        multi_sel_noWait(driver, location)
        multi_sel_noWait(driver, industry)
        if location or industry: buffer(recommended_wait)

        multi_sel_noWait(driver, job_function)
        multi_sel_noWait(driver, job_titles)
        if job_function or job_titles: buffer(recommended_wait)

        if under_10_applicants: boolean_button_click(driver, actions, "Under 10 applicants")
        if in_your_network: boolean_button_click(driver, actions, "In your network")
        if fair_chance_employer: boolean_button_click(driver, actions, "Fair Chance Employer")

        wait_span_click(driver, salary)
        buffer(recommended_wait)

        multi_sel_noWait(driver, benefits)
        multi_sel_noWait(driver, commitments)
        if benefits or commitments: buffer(recommended_wait)

        show_results_button: WebElement = wait.until(EC.element_to_be_clickable((By.XPATH, '//button[contains(translate(@aria-label, "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "apply current filters to show")]')))
        show_results_button.click()
        buffer(3)   # let the results reload settle before anything reads the list

    except Exception as e:
        # Upstream raised a blocking dialog here. Unattended: log and carry on with
        # whatever the search page shows (the URL already has keywords and location).
        logger.warning("Setting the search filters failed, continuing with the unfiltered results. %s", e)



def get_page_info() -> tuple[WebElement | None, int | None]:
    '''
    Function to get pagination element and current page number
    '''
    try:
        pagination_element = try_find_by_classes(driver, ["jobs-search-pagination__pages", "artdeco-pagination", "artdeco-pagination__pages"])
        scroll_to_view(driver, pagination_element)
        # ".//" keeps this inside the pagination element; a leading "//" searches the whole document.
        current_page = int(pagination_element.find_element(By.XPATH, ".//button[contains(@class, 'active')]").text)
    except Exception as e:
        print_lg("No pagination element (a single page of results).")
        pagination_element = None
        current_page = None
    return pagination_element, current_page



def title_filter_reason(title: str) -> str | None:
    '''job-autopilot: search.title_include / title_exclude regexes on the card title.'''
    if title_include_res and not any(r.search(title or "") for r in title_include_res):
        return "title matches none of search.title_include"
    for r in title_exclude_res:
        if r.search(title or ""):
            return f'title matches search.title_exclude "{r.pattern}"'
    return None


def gate_skip_reason(job_id: str, title: str, company: str) -> str | None:
    '''
    job-autopilot: ask the SQLite ledger whether this job must be skipped (already applied
    to, same company + title applied elsewhere in the last 30 days, waiting on the user,
    per-company cap). Fails closed: if the ledger can't be read the job is skipped.
    '''
    try:
        from autopilot.linkedin.gate import skip_reason
        return skip_reason(db_path, job_id, company, title, dry_run=stop_before_submit,
                           per_company_cap=per_company_cap)
    except Exception as e:
        logger.warning("Could not check the job ledger (%s), skipping the job to be safe.", e)
        return f"ledger check failed: {e}"


def get_job_main_details(job: WebElement, blacklisted_companies: set, rejected_jobs: set) -> tuple[str, str, str, str, str, bool]:
    '''
    # Function to get job main details.
    Returns a tuple of (job_id, title, company, work_location, work_style, skip)
    * job_id: Job ID
    * title: Job title
    * company: Company name
    * work_location: Work location of this job
    * work_style: Work style of this job (Remote, On-site, Hybrid)
    * skip: A boolean flag to skip this job
    '''
    skip = False
    # Every class on a job card that carried data is now a rotating random string, so anchor
    # on the artdeco lockup structure instead. The title link is no longer the card's first
    # <a> in every layout either, so address it through the lockup title too.
    job_details_button = job.find_element(By.XPATH, ".//div[contains(@class,'artdeco-entity-lockup__title')]//a")
    scroll_to_view(driver, job_details_button, True)
    job_id = job.get_dom_attribute('data-occludable-job-id')
    # aria-label is the whole title; .text of the link also drags in the verified-badge node,
    # and slicing at the first "\n" silently ate the last character when there wasn't one.
    title = job_details_button.get_dom_attribute('aria-label') or job_details_button.text
    title = title.split("\n")[0].removesuffix(" with verification").strip()
    # The subtitle used to read "Company · Location (Style)". It is now the company alone,
    # and the location moved into its own metadata list.
    company = job.find_element(By.XPATH, ".//div[contains(@class,'artdeco-entity-lockup__subtitle')]").text.strip()
    location_ele = try_xp(job, ".//ul[contains(@class,'job-card-container__metadata-wrapper')]//span[@dir='ltr']", False)
    work_location = location_ele.text.strip() if location_ele else "Unknown"
    work_style = "Unknown"
    if '(' in work_location and ')' in work_location:
        work_style = work_location[work_location.rfind('(')+1:work_location.rfind(')')]
        work_location = work_location[:work_location.rfind('(')].strip()

    # Skip if previously rejected due to blacklist or already applied
    title_reason = title_filter_reason(title)
    if title_reason:
        print_lg(f'Skipping "{title} | {company}" ({title_reason}). Job ID: {job_id}')
        skip = True
    elif company in blacklisted_companies:
        print_lg(f'Skipping "{title} | {company}" job (Blacklisted Company). Job ID: {job_id}!')
        skip = True
    elif job_id in rejected_jobs:
        print_lg(f'Skipping previously rejected "{title} | {company}" job. Job ID: {job_id}!')
        skip = True
    try:
        if not skip and job.find_element(By.CLASS_NAME, "job-card-container__footer-job-state").text == "Applied":
            skip = True
            print_lg(f'Already applied to "{title} | {company}" job. Job ID: {job_id}!')
    except: pass
    if not skip:
        reason = gate_skip_reason(job_id, title, company)
        if reason:
            print_lg(f'Skipping "{title} | {company}": {reason}. Job ID: {job_id}')
            skip = True
    try:
        if not skip: job_details_button.click()
    except Exception as e:
        logger.warning('Failed to click "%s | %s" job on details button. Job ID: %s!', title, company, job_id)
        discard_job()
        job_details_button.click() # To pass the error outside
    buffer(click_gap)
    return (job_id,title,company,work_location,work_style,skip)


def find_bad_word(text: str, words: list[str]) -> str | None:
    '''
    Returns the first entry of `words` that appears in `text` as a whole word, else None.
    A plain substring scan made "java" skip every JavaScript role, so boundaries are
    applied - but only on the alphanumeric edges of the phrase, so ".NET" still matches
    ".NET" and "ASP.NET" while not matching ".NETWORK".
    '''
    for word in words:
        word = str(word).strip()
        if not word: continue
        left = r'(?<!\w)' if word[0].isalnum() or word[0] == '_' else ''
        right = r'(?!\w)' if word[-1].isalnum() or word[-1] == '_' else ''
        if re.search(left + re.escape(word) + right, text, re.IGNORECASE):
            return word
    return None


def label_has(label: str, *words: str) -> bool:
    '''
    Whole-word test for a question label, reusing `find_bad_word`'s boundary rules.
    A plain `'state' in label` matched "...authorized to work in the United States?" and
    answered a work-authorization question with the user's state of residence.
    Word-boundary matching on "state" deliberately does NOT match "States".
    '''
    return find_bad_word(label, list(words)) is not None


# Work-authorization wording overlaps the location questions ("United States" contains
# "state") and the two families collide in every branch below, so it is classified first.
visa_terms = ['sponsor', 'sponsors', 'sponsorship', 'visa', 'visas', 'work permit', 'h-1b', 'h1b']
# "Do you already have permission to work here?" - a Yes/No question.
authorization_terms = ['employment eligibility', 'legally authorized', 'legally authorised',
                       'authorized to work', 'authorised to work', 'work authorization',
                       'work authorisation', 'right to work']
citizenship_terms = ['citizen', 'citizens', 'citizenship']

# Answer -> dropdown option mapping (see the NoSuchElementException fallback in
# `answer_questions`). Matched with `find_bad_word`, i.e. whole words: 'no' as a substring
# lives inside "**No**n-citizen ...", "not", "none" and "know".
decline_terms = ['decline', 'prefer not', 'not wish', "don't wish", 'not want', 'rather not',
                 'choose not', 'not to answer', 'not to say', 'not to disclose', 'not to self-identify']
negation_terms = ['no', 'not', 'never', "don't", "doesn't", "won't", "can't", 'cannot',
                  'disagree', 'decline']

# Checkbox labels that carry legal weight: attestations, certifications, consents,
# agreements, acknowledgements, authorisations. None of these is ever auto-ticked - and
# neither is a checkbox that matches nothing, because a box we cannot classify is unsafe
# too. So this list changes no decision; it names *why* a box was left for the user.
masters_terms = ['master', 'masters', "master's", 'ms', 'm.s.', 'msc', 'm.sc.', 'graduate degree']
clearance_terms = ['polygraph', 'clearance', 'secret', 'top secret', 'ts/sci', 'sci']
attestation_terms = ['certify', 'certifies', 'certification', 'attest', 'attestation',
                     'consent', 'consents', 'agree', 'agreement', 'terms', 'conditions',
                     'policy', 'acknowledge', 'acknowledgement', 'acknowledgment',
                     'authorize', 'authorise', 'authorization', 'authorisation',
                     'background check', 'drug test', 'drug screen', 'drug screening',
                     'accurate', 'accuracy', 'true and complete', 'eligible', 'eligibility',
                     'citizen', 'citizenship', 'clearance', 'i understand', 'i confirm']

# `years_of_experience` is a TOTAL, so it only answers a question that asks for the total.
total_experience_terms = ['years of experience', 'years experience', 'work experience',
                          'working experience', 'professional experience', 'total experience',
                          'overall experience', 'industry experience', 'years of work',
                          'technical experience', 'years of technical', 'engineering experience']
# ...and not when that question is narrowed to one skill: "years of Kubernetes experience",
# "years of experience IN Kubernetes", "experience WITH Python", "how many years USING AWS".
skill_qualifier_terms = ['in', 'with', 'using', 'on']

def work_authorization_answer(label: str) -> str | None:
    '''
    The configured answer for a visa / authorization / citizenship question, else `None`.
    Three distinct questions, and a work-visa holder answers them differently:
      "will you require sponsorship / a new or transferred visa" -> `require_visa`      Yes
      "are you legally authorized to work here"                  -> `legally_authorized` Yes
      "what is your citizenship status"                          -> `us_citizenship`     a status
    Order matters. Sponsorship first: "sponsor a new U.S. work visa or work authorization"
    is a sponsorship question, not an authorization one. Authorization before citizenship:
    "are you a citizen or otherwise legally authorized to work" is a Yes/No question.
    job-autopilot: `us_citizenship` is "" unless profile work_authorization.citizenship is
    set, and "" means "do not guess" (the caller leaves the field for the user).
    '''
    if find_bad_word(label, visa_terms): return require_visa
    if find_bad_word(label, authorization_terms): return legally_authorized
    if find_bad_word(label, citizenship_terms): return us_citizenship
    return None


def match_answer_to_option(answer: str | None, option_texts: list[str]) -> int | None:
    '''
    Index of the option that honestly carries `answer`, else `None`. One mapper, called by
    both the `<select>` and the radio branch of `answer_questions`, so a fix lands in both.

    Whole words only, in both directions. `None` means no honest match - the caller must
    leave the control alone, never fall back to the first option.
    '''
    if not answer: return None
    want_negative = None            # None = the answer has no Yes/No polarity
    if find_bad_word(answer, decline_terms):
        candidate_phrases = ["Decline", "not wish", "don't wish", "Prefer not", "not want",
                             "rather not", "choose not", "not to answer", "not to say", "not to disclose"]
    elif find_bad_word(answer, ['yes']):
        candidate_phrases = ["Yes", "Agree", "I do", "I have"]
        want_negative = False
    elif find_bad_word(answer, ['no']):
        candidate_phrases = ["No", "Disagree", "I don't", "I do not"]
        want_negative = True
    else:
        candidate_phrases = [answer, answer.lower(), answer.upper(),
                             ''.join(ch for ch in answer if ch.isalnum())]
    for phrase in candidate_phrases:
        for i, option in enumerate(option_texts):
            if not (find_bad_word(option, [phrase]) or find_bad_word(phrase, [option])):
                continue
            # A Yes must never land on a negated option and vice versa:
            # "I do" is a whole-word prefix of "I do not wish to answer".
            if want_negative is not None and want_negative != (find_bad_word(option, negation_terms) is not None):
                continue
            return i
    return None


# Function to check for Blacklisted words in About Company
def check_blacklist(rejected_jobs: set, job_id: str, company: str, blacklisted_companies: set) -> tuple[set, set, WebElement] | ValueError:
    jobs_top_card = try_find_by_classes(driver, ["job-details-jobs-unified-top-card__primary-description-container","job-details-jobs-unified-top-card__primary-description","jobs-unified-top-card__primary-description","jobs-details__main-content"])
    about_company_org = find_by_class(driver, "jobs-company__box")
    scroll_to_view(driver, about_company_org)
    about_company_org = about_company_org.text
    about_company = about_company_org.lower()
    skip_checking = False
    for word in about_company_good_words:
        if word.lower() in about_company:
            print_lg(f'Found the word "{word}". So, skipped checking for blacklist words.')
            skip_checking = True
            break
    if not skip_checking:
        word = find_bad_word(about_company_org, about_company_bad_words)
        if word:
            rejected_jobs.add(job_id)
            blacklisted_companies.add(company)
            raise ValueError(f'\n"{about_company_org}"\n\nContains "{word}".')
    buffer(click_gap)
    scroll_to_view(driver, jobs_top_card)
    return rejected_jobs, blacklisted_companies, jobs_top_card



# Function to extract years of experience required from About Job
def extract_years_of_experience(text: str) -> int:
    # Extract all patterns like '10+ years', '5 years', '3-5 years', etc.
    matches = re.findall(re_experience, text)
    plausible = [int(match) for match in matches if int(match) <= 12]
    if not plausible:
        print_lg("Couldn't find an experience requirement in About the Job.")
        return 0
    return max(plausible)



def get_job_description(
) -> tuple[
    str | Literal['Unknown'],
    int | Literal['Unknown'],
    bool,
    str | None,
    str | None
    ]:
    '''
    # Job Description
    Function to extract job description from About the Job.
    ### Returns:
    - `jobDescription: str | 'Unknown'`
    - `experience_required: int | 'Unknown'`
    - `skip: bool`
    - `skipReason: str | None`
    - `skipMessage: str | None`
    '''
    # Initialise every return value before the try, so an early failure (e.g. the
    # description element not being found) can never leave them unbound.
    jobDescription = "Unknown"
    experience_required = "Unknown"
    skip = False
    skipReason = None
    skipMessage = None
    try:
        found_masters = 0
        jobDescription = find_by_class(driver, "jobs-box__html-content").text
        jobDescriptionLow = jobDescription.lower()
        bad_word = find_bad_word(jobDescription, bad_words)
        if bad_word:
            skipMessage = f'Contains bad word "{bad_word}". Skipping this job!'
            skipReason = f'Found the bad word "{bad_word}" in About Job'
            skip = True
        # Sponsorship, tier 1: only what THIS posting says. Offers are checked FIRST and an
        # offer always wins, because real postings say both. Silence means APPLY by default.
        if (not skip and require_visa == "Yes" and skip_non_sponsoring_jobs
                and not find_bad_word(jobDescription, sponsorship_offered_phrases)):
            no_sponsorship = find_bad_word(jobDescription, sponsorship_unavailable_phrases)
            if no_sponsorship:
                skipMessage = f'Says "{no_sponsorship}" and offers no sponsorship. Skipping this job!'
                skipReason = f'Job description excludes visa sponsorship ("{no_sponsorship}")'
                skip = True
            elif skip_jobs_without_sponsorship:
                skipMessage = 'Says nothing either way about sponsorship. Skipping this job (strict mode)!'
                skipReason = "Job description is silent on visa sponsorship (not a refusal)"
                skip = True
        # Whole words: substring 'clearance' matched "clearance sale" and 'secret' matched
        # "secretary", skipping jobs that had nothing to do with a clearance.
        if not skip and security_clearance == False and find_bad_word(jobDescriptionLow, clearance_terms):
            skipMessage = 'Found "Clearance" or "Polygraph". Skipping this job!'
            skipReason = "Asking for Security clearance"
            skip = True
        if not skip:
            if did_masters and find_bad_word(jobDescriptionLow, masters_terms):
                print_lg('Found the word "master" in the job description.')
                found_masters = 2
            experience_required = extract_years_of_experience(jobDescription)
            if current_experience > -1 and experience_required > current_experience + found_masters:
                skipMessage = f'Experience required {experience_required} > Current Experience {current_experience + found_masters}. Skipping this job!'
                skipReason = "Required experience is high"
                skip = True
    except Exception as e:
        if jobDescription == "Unknown":
            # We never read the description, so the bad words, security clearance and
            # experience filters never ran. Skip instead of applying to an unread job.
            logger.warning("Unable to extract job description! %s", e)
            skipReason = "Unable to read the job description"
            skipMessage = f'Couldn\'t read the job description, so none of the skip filters could run. Skipping this job! {e}'
            skip = True
        else:
            experience_required = "Error in extraction"
            logger.warning("Unable to extract years of experience required! %s", e)
    return jobDescription, experience_required, skip, skipReason, skipMessage



# Function to upload resume
def upload_resume(modal: WebElement, resume: str) -> tuple[bool, str]:
    try:
        modal.find_element(By.NAME, "file").send_keys(os.path.abspath(resume))
        return True, os.path.basename(default_resume_path)
    except: return False, "Previous resume"

# Function to answer common questions for Easy Apply
def answer_common_questions(label: str, answer: str | None) -> str | None:
    auth_answer = work_authorization_answer(label)
    return auth_answer if auth_answer is not None else answer


# job-autopilot: how LinkedIn marks a required field, from the captured modal markup
# (tests/test_selectors_groundtruth.py): `required` on text inputs, the
# "...label-title--is-required" label class and a hidden "Required" span on dropdowns.
required_marker_xpaths = (
    ".//*[@required or @aria-required='true']",
    ".//*[contains(@class,'label-title--is-required')]",
    ".//*[@data-test-text-entity-list-form-required]",
    ".//*[contains(@class,'state-required')]",
)


def question_is_required(Question, assume_required: bool = False) -> bool:
    for xpath in required_marker_xpaths:
        try:
            if Question.find_elements(By.XPATH, xpath): return True
        except Exception:
            pass
    return assume_required


def mark_unanswered(Question, key: str, assume_required: bool = False) -> None:
    '''Record a question left empty; radios and checkboxes (no captured markup) count as required.'''
    unanswered_questions.add(key)
    if question_is_required(Question, assume_required):
        required_unanswered.add(key)


def ai_answer_for(question: str, question_type: str, options: list[str] | None = None, job_description: str | None = None) -> str:
    '''
    job-autopilot: Claude's answer through modules/ai/connections.py (answer bank, profile,
    resume summary). "" when AI is off or nothing truthful can be said. NeverAnswer (skip
    the job) and AIUnavailable (stop the run) are re-raised, never swallowed.
    '''
    if not (use_AI and aiClient) or not question or question == "Unknown":
        return ""
    try:
        return answer_question(aiClient, question, options=options, question_type=question_type,
                               job_description=job_description, user_information_all=user_information_all) or ""
    except (NeverAnswer, AIUnavailable):
        raise
    except Exception as e:
        logger.warning("Failed to get AI answer! %s", e)
        return ""


# Function to answer the questions for Easy Apply
def answer_questions(modal: WebElement, questions_list: set, work_location: str, job_description: str | None = None ) -> set:
    # Get all questions from the page

    # The container class churns (it is `fb-dash-form-element` today, paired with a random
    # class). `data-test-form-element` is the attribute that has survived every restyle.
    all_questions = modal.find_elements(By.XPATH, ".//div[@data-test-form-element]")
    # Per-pass, not cumulative: the caller compares consecutive passes to spot a stall.
    unanswered_questions.clear()
    required_unanswered.clear()

    for Question in all_questions:
        # Only the typeahead text inputs need the follow-up ARROW_DOWN + ENTER.
        do_actions = False
        # Check if it's a select Question
        select = try_xp(Question, ".//select", False)
        if select:
            label_org = "Unknown"
            try:
                label = Question.find_element(By.TAG_NAME, "label")
                label_org = label.find_element(By.TAG_NAME, "span").text
            except: pass
            # No default answer. An unclassified dropdown is never answered "Yes".
            answer = None
            label = label_org.lower()
            select = Select(select)
            selected_option = select.first_selected_option.text
            optionsText = []
            options = '"List of phone country codes"'
            if label != "phone country code":
                optionsText = [option.text for option in select.options]
                options = "".join([f' "{option}",' for option in optionsText])
            prev_answer = selected_option
            # job-autopilot: never_answer (raises), EEO and salary history win over every
            # keyword rule below.
            pre = precheck(aiClient, label_org, optionsText) if optionsText and label_org != "Unknown" else None
            if overwrite_previous_answers or selected_option == "Select an option":
                skip_ai = False
                if pre is not None:
                    answer = pre.text or None
                    skip_ai = True
                else:
                    # Whole words only, and work authorization first: "Are you currently legally
                    # authorized to work in the United States?" contains "state".
                    auth_answer = work_authorization_answer(label)
                    if auth_answer is not None:
                        answer = auth_answer or None
                        skip_ai = not auth_answer      # citizenship not in the profile: never guessed
                    elif label_has(label, 'email', 'phone'):
                        answer = prev_answer
                    elif label_has(label, 'hear', 'heard', 'come across', 'find out about', 'learn about'):
                        answer = "LinkedIn"
                    elif label_has(label, 'location', 'city', 'state', 'country'):
                        if label_has(label, 'country'):
                            answer = country or None
                        elif label_has(label, 'state'):
                            answer = state or None
                        elif label_has(label, 'city'):
                            answer = current_city if current_city else work_location
                        else:
                            answer = work_location
                    else:
                        answer = answer_common_questions(label, answer)
                if answer is None and not skip_ai and optionsText:
                    answer = ai_answer_for(label_org, "single_select",
                                           [o for o in optionsText if o != "Select an option"], job_description) or None
                try:
                    if answer is None: raise NoSuchElementException(label_org)
                    select.select_by_visible_text(answer)
                except NoSuchElementException:
                    # The exact text isn't an option; map our answer onto the nearest option.
                    matched = match_answer_to_option(answer, optionsText)
                    if matched is not None:
                        select.select_by_visible_text(optionsText[matched])
                        answer = optionsText[matched]
                    else:
                        # Never guess: leave the dropdown alone so LinkedIn blocks Next and
                        # the job goes to the user's needs-you list.
                        print_lg(f'No option matched "{answer or "a configured answer"}" for "{label_org}". Leaving it unanswered instead of guessing.')
                        answer = prev_answer
                        randomly_answered_questions.add((f'{label_org} [ {options} ]', "select"))
                        mark_unanswered(Question, f'{label_org} [ {options} ]')
            else: answer = prev_answer
            questions_list.add((f'{label_org} [ {options} ]', answer, "select", prev_answer))
            continue

        # Check if it's a radio Question
        radio = try_xp(Question, './/fieldset[@data-test-form-builder-radio-button-form-component="true"]', False)
        if radio:
            prev_answer = None
            label = try_xp(radio, './/span[@data-test-form-builder-radio-button-form-component__title]', False)
            try: label = find_by_class(label, "visually-hidden", 2.0)
            except: pass
            label_org = label.text if label else "Unknown"
            question_text = label_org
            # No default answer: an unclassified label is never submitted as a Yes.
            answer = None
            label = label_org.lower()

            label_org += ' [ '
            options = radio.find_elements(By.TAG_NAME, 'input')
            options_labels = []
            option_texts = []       # visible label text only: the "<value>" suffix is a urn

            for option in options:
                id = option.get_attribute("id")
                option_label = try_xp(radio, f'.//label[@for="{id}"]', False)
                option_texts.append(option_label.text if option_label else "")
                options_labels.append( f'"{option_label.text if option_label else "Unknown"}"<{option.get_attribute("value")}>' ) # Saving option as "label <value>"
                if option.is_selected(): prev_answer = options_labels[-1]
                label_org += f' {options_labels[-1]},'

            pre = precheck(aiClient, question_text, option_texts) if question_text != "Unknown" else None
            if overwrite_previous_answers or prev_answer is None:
                skip_ai = False
                if pre is not None:
                    answer = pre.text or None
                    skip_ai = True
                else:
                    auth_answer = work_authorization_answer(label)
                    if auth_answer is not None:
                        answer = auth_answer or None
                        skip_ai = not auth_answer
                    elif label_has(label, 'hear', 'heard', 'come across', 'find out about', 'learn about'):
                        answer = "LinkedIn"
                    else: answer = answer_common_questions(label,answer)
                if answer is None and not skip_ai:
                    answer = ai_answer_for(question_text, "single_select", [t for t in option_texts if t], job_description) or None
                foundOption = try_xp(radio, f".//label[normalize-space()='{answer}']", False) if answer and "'" not in answer else False
                if foundOption:
                    actions.move_to_element(foundOption).click().perform()
                else:
                    matched = match_answer_to_option(answer, option_texts)
                    if matched is None:
                        # Never guess: leave the group untouched so the stall guard sends
                        # the job to the needs-you list.
                        print_lg(f'No option matched "{answer}" for "{label_org} ]". Leaving it unanswered instead of guessing.')
                        answer = prev_answer
                        randomly_answered_questions.add((f'{label_org} ]',"radio"))
                        mark_unanswered(Question, f'{label_org} ]', assume_required=True)
                    else:
                        actions.move_to_element(options[matched]).click().perform()
                        answer = options_labels[matched]
            else: answer = prev_answer
            questions_list.add((label_org+" ]", answer, "radio", prev_answer))
            continue

        # Check if it's a text question
        text = try_xp(Question, ".//input[@type='text']", False)
        if text:
            label = try_xp(Question, ".//label[@for]", False)
            try: label = label.find_element(By.CLASS_NAME,'visually-hidden')
            except: pass
            label_org = label.text if label else "Unknown"
            answer = ""
            label = label_org.lower()

            prev_answer = text.get_attribute("value")
            pre = precheck(aiClient, label_org) if label_org != "Unknown" else None
            if pre is not None and pre.source == "salary_history" and prev_answer:
                # Never submit salary history, not even a value LinkedIn remembered.
                text.clear()
                prev_answer = ""
            if not prev_answer or overwrite_previous_answers:
                skip_ai = False
                if pre is not None:
                    answer = pre.text
                    skip_ai = True
                else:
                    auth_answer = work_authorization_answer(label)
                    if auth_answer is not None:
                        answer = auth_answer
                        skip_ai = not auth_answer
                    elif label_has(label, 'experience', 'years'):
                        # Only the total. "How many years of Kubernetes experience do you have?"
                        # asks about ONE skill: Claude estimates that from the resume.
                        if find_bad_word(label, total_experience_terms) and not find_bad_word(label, skill_qualifier_terms):
                            answer = years_of_experience
                    elif label_has(label, 'phone', 'mobile'): answer = phone_number
                    elif label_has(label, 'street'): answer = street
                    elif label_has(label, 'email'):
                        # "Email address" contains the whole word "address": without this guard it
                        # falls through below and types the CITY into the email box. Claude answers
                        # it from the profile instead.
                        pass
                    elif label_has(label, 'city', 'location', 'address'):
                        answer = current_city if current_city else work_location
                        do_actions = True
                    elif label_has(label, 'signature'): answer = full_name
                    elif label_has(label, 'name', 'surname'):
                        # Someone else's name (referrer, manager, school...): Claude or you.
                        if label_has(label, 'referral', 'referred', 'refer', 'reference', 'recruiter', 'manager',
                                     'supervisor', 'school', 'university', 'college', 'company'): pass
                        elif label_has(label, 'employer'): answer = recent_employer
                        elif label_has(label, 'full'): answer = full_name
                        elif label_has(label, 'first') and not label_has(label, 'last'): answer = first_name
                        elif label_has(label, 'middle') and not label_has(label, 'last'): answer = middle_name
                        elif label_has(label, 'last', 'surname') and not label_has(label, 'first'): answer = last_name
                        else: answer = full_name
                    elif label_has(label, 'notice'):
                        if label_has(label, 'month', 'months', 'monthly'):
                            answer = notice_period_months
                        elif label_has(label, 'week', 'weeks', 'weekly'):
                            answer = notice_period_weeks
                        else: answer = notice_period
                    elif label_has(label, 'salary', 'compensation', 'ctc', 'pay'):
                        # Current / previous pay never gets here (precheck: salary history).
                        if label_has(label, 'month', 'months', 'monthly'):
                            answer = desired_salary_monthly
                        elif label_has(label, 'lakh', 'lakhs'):
                            answer = desired_salary_lakhs
                        else:
                            answer = desired_salary
                        skip_ai = True              # never let a model invent a salary
                    elif label_has(label, 'linkedin'): answer = linkedIn
                    elif label_has(label, 'website', 'blog', 'portfolio', 'link', 'links'): answer = website
                    elif label_has(label, 'headline'): answer = linkedin_headline
                    elif label_has(label, 'hear', 'heard', 'come across', 'find out about', 'learn about'): answer = "LinkedIn"
                    elif label_has(label, 'state', 'province'): answer = state
                    elif label_has(label, 'zip', 'zipcode', 'postal', 'postcode', 'zip code', 'postal code'): answer = zipcode
                    elif label_has(label, 'country'): answer = country
                    else: answer = answer_common_questions(label,answer)
                answer = answer or ""
                if answer == "" and not skip_ai:
                    ai_answer = ai_answer_for(label_org, "text", None, job_description)
                    if ai_answer.strip():
                        answer = ai_answer.strip()
                if answer == "":
                    # Leave it empty rather than type a wrong fact. If it is required,
                    # LinkedIn blocks Next and the stall guard sends the job to needs-you.
                    print_lg(f'No answer for the text question "{label_org}". Leaving it empty.')
                    randomly_answered_questions.add((label_org, "text"))
                    mark_unanswered(Question, label_org)
                text.clear()
                human_type(text, answer)
                if do_actions:
                    sleep(2)
                    actions.send_keys(Keys.ARROW_DOWN)
                    actions.send_keys(Keys.ENTER).perform()
            questions_list.add((label, text.get_attribute("value"), "text", prev_answer))
            continue

        # Check if it's a textarea question
        text_area = try_xp(Question, ".//textarea", False)
        if text_area:
            label = try_xp(Question, ".//label[@for]", False)
            label_org = label.text if label else "Unknown"
            label = label_org.lower()
            answer = ""
            prev_answer = text_area.get_attribute("value")
            pre = precheck(aiClient, label_org) if label_org != "Unknown" else None
            if pre is not None and pre.source == "salary_history" and prev_answer:
                text_area.clear()
                prev_answer = ""
            if not prev_answer or overwrite_previous_answers:
                skip_ai = False
                if pre is not None:
                    answer = pre.text
                    skip_ai = True
                elif label_has(label, 'summary'): answer = linkedin_summary
                elif label_has(label, 'cover'): answer = cover_letter
                if answer == "" and not skip_ai:
                    ai_answer = ai_answer_for(label_org, "textarea", None, job_description)
                    if ai_answer.strip():
                        answer = ai_answer.strip()
                if answer == "":
                    randomly_answered_questions.add((label_org, "textarea"))
                    mark_unanswered(Question, label_org)
                text_area.clear()
                human_type(text_area, answer)
            questions_list.add((label, text_area.get_attribute("value"), "textarea", prev_answer))
            continue

        # Check if it's a checkbox question
        checkbox = try_xp(Question, ".//input[@type='checkbox']", False)
        if checkbox:
            # The "Follow <company>" box is the one benign checkbox on this form, and
            # `follow_company()` already drives it from `follow_companies`.
            if checkbox.get_attribute("id") == "follow-company-checkbox": continue
            label = try_xp(Question, ".//span[@class='visually-hidden']", False)
            label_org = label.text if label else "Unknown"
            label = label_org.lower()
            answer = try_xp(Question, ".//label[@for]", False)  # Sometimes multiple checkboxes are given for 1 question, Not accounted for that yet
            answer = answer.text if answer else "Unknown"
            # job-autopilot: a never_answer topic in a checkbox still skips the job.
            if label_org != "Unknown": precheck(aiClient, f"{label_org} {answer}", log=False)
            prev_answer = checkbox.is_selected()
            checked = prev_answer
            if not prev_answer:
                # Never tick a box just because it is there: that silently agreed to whatever
                # it said. An attestation has no honest default and the rest cannot be
                # classified, so both are left alone and reported.
                term = find_bad_word(f'{label_org} {answer}', attestation_terms)
                blocked = f'{label_org} ([ ] {answer})'
                print_lg('Not ticking "{}": it {}. Tick it yourself, it is not something to guess.'.format(
                    blocked, f'is an attestation or consent ("{term}")' if term else 'cannot be classified'))
                randomly_answered_questions.add((blocked, "checkbox"))
                mark_unanswered(Question, blocked, assume_required=True)
            questions_list.add((f'{label} ([X] {answer})', checked, "checkbox", prev_answer))
            continue


    # Select todays date. Scoped to the modal: on `driver` this clicked any date picker
    # anywhere on the page. It does mean to click, so click stays True here.
    try_xp(modal, ".//button[contains(@aria-label, 'This is today')]")

    return questions_list




# The apply button, Easy Apply or external. `id` is stable and semantic; the class is the
# fallback for older renders. Never the design-system size token (artdeco-button--<n>).
apply_button_xpath = ".//button[@id='jobs-apply-button-id' or contains(@class,'jobs-apply-button')]"

# job-autopilot: LinkedIn's daily Easy Apply limit. The exact wording moves; match any of
# the phrasings seen so far in inline feedback, toasts, alerts and the apply modal.
daily_limit_re = re.compile(
    r"daily (application|easy apply|submission)s? limit"
    r"|easy apply (application )?limit"
    r"|application limit for (today|the day)"
    r"|limit daily submissions"
    r"|exceeded the daily"
    r"|reached (the |your )?(daily|today'?s)[^.]{0,30}limit"
    r"|reached (the |your )?(easy apply|application) limit"
    r"|continue applying tomorrow", re.IGNORECASE)


def daily_limit_reached() -> bool:
    '''True when LinkedIn shows its daily Easy Apply limit message anywhere visible.'''
    texts = []
    for by, value in ((By.CLASS_NAME, "artdeco-inline-feedback__message"),
                      (By.XPATH, "//*[contains(@class,'artdeco-toast')]"),
                      (By.XPATH, "//*[@role='alert' or @role='alertdialog']"),
                      (By.CLASS_NAME, "jobs-easy-apply-modal")):
        try:
            texts += [e.text for e in driver.find_elements(by, value)]
        except Exception:
            pass
    return any(daily_limit_re.search(t or "") for t in texts)


def external_apply(pagination_element: WebElement, job_id: str, job_link: str, resume: str, date_listed, application_link: str, screenshot_name: str) -> tuple[bool, str, int]:
    '''
    Not an Easy Apply job. job-autopilot only runs Easy Apply (validated), so this just
    checks for LinkedIn's daily-limit message and skips the job.
    '''
    global tabs_count, dailyEasyApplyLimitReached, skip_count
    if daily_limit_reached(): dailyEasyApplyLimitReached = True
    print_lg("Not an Easy Apply job (easy_apply_only is on), skipping it.")
    skip_count += 1
    return True, application_link, tabs_count



# Easy Apply modal buttons. All of these are `type="button"`, so type is no help, and all of
# them must be searched INSIDE the dialog: document-wide, "Next" also matches the search
# results pagination control (aria-label "View next page").
next_button_xpath = './/button[@aria-label="Continue to next step" or contains(normalize-space(.), "Next")]'
review_button_xpath = './/button[@aria-label="Review your application" or normalize-space(.)="Review"]'
submit_button_xpath = './/button[@aria-label="Submit application" or normalize-space(.)="Submit application"]'

# Easy Apply detection strategies, tried in order, most stable signal first. The button also
# still says "Easy Apply" in its aria-label - the widely repeated claim that LinkedIn dropped
# the word is false - but its design-system classes churn, so no single locator carries this.
# Whatever matches is clicked and then confirmed by the Easy Apply modal actually opening; a
# new browser tab instead means the job was external.
easy_apply_locators = [
    ("apply button id", ".//button[@id='jobs-apply-button-id']"),
    # ponytail: not seen in the captured DOM, kept as a cheap extra shot before the classes.
    ("in-app apply URL flag", ".//a[contains(@href, 'openSDUIApplyFlow=true')]"),
    ("aria-label", ".//button[contains(@class,'jobs-apply-button') and contains(@aria-label, 'Easy Apply')]"),
    ("button label", ".//button[contains(@class,'jobs-apply-button')][.//span[contains(normalize-space(.), 'Easy Apply')]]"),
    ("apply button", apply_button_xpath),
]

# job-autopilot: what LinkedIn shows once an application went through.
application_sent_phrases = ["application was sent", "application sent", "application submitted",
                            "your application was submitted"]


def follow_company(modal: WebDriver = driver) -> None:
    '''
    Function to follow or un-follow easy applied companies based om `follow_companies`
    '''
    try:
        follow_checkbox_input = try_xp(modal, ".//input[@id='follow-company-checkbox' and @type='checkbox']", False)
        if follow_checkbox_input and follow_checkbox_input.is_selected() != follow_companies:
            try_xp(modal, ".//label[@for='follow-company-checkbox']")
    except Exception as e:
        logger.warning("Failed to update follow companies checkbox! %s", e)



#< Failed attempts logging
def failed_job(job_id: str, job_link: str, resume: str, date_listed, error: str, exception: Exception, application_link: str, screenshot_name: str) -> None:
    '''
    Function to update failed jobs list in the bot's CSV (job-autopilot's ledger gets the
    same information through `emit`).
    '''
    try:
        with open(failed_file_name, 'a', newline='', encoding='utf-8') as file:
            fieldnames = ['Job ID', 'Job Link', 'Resume Tried', 'Date listed', 'Date Tried', 'Assumed Reason', 'Stack Trace', 'External Job link', 'Screenshot Name']
            writer = csv.DictWriter(file, fieldnames=fieldnames)
            if file.tell() == 0: writer.writeheader()
            record = {
                'Job ID': job_id, 'Job Link': job_link, 'Resume Tried': resume,
                'Date listed': date_listed, 'Date Tried': datetime.now(),
                'Assumed Reason': error, 'Stack Trace': exception,
                'External Job link': application_link, 'Screenshot Name': screenshot_name,
            }
            writer.writerow({key: truncate_for_csv(value) for key, value in record.items()})
    except Exception as e:
        logger.error("Failed to update failed jobs list!", exc_info=e)


def screenshot(driver: WebDriver, job_id: str, failedAt: str) -> str:
    '''
    Function to to take screenshot for debugging
    - Returns the screenshot path as String ("" if it could not be taken)
    '''
    screenshot_name = "{} - {} - {}.png".format( job_id, failedAt, datetime.now().strftime("%Y-%m-%d %H.%M.%S") )
    path = os.path.join(logs_folder_path, "screenshots", screenshot_name.replace(":", "."))
    try:
        driver.save_screenshot(path)
        return path
    except Exception as e:
        logger.warning("Could not take a screenshot: %s", e)
        return ""
#>



def submitted_jobs(job_id: str, title: str, company: str, work_location: str, work_style: str, description: str, experience_required: int | Literal['Unknown', 'Error in extraction'],
                   skills: list[str] | Literal['In Development'], hr_name: str | Literal['Unknown'], hr_link: str | Literal['Unknown'], resume: str,
                   reposted: bool, date_listed: datetime | Literal['Unknown'], date_applied:  datetime | Literal['Pending'], job_link: str, application_link: str,
                   questions_list: set | None, connect_request: Literal['In Development']) -> None:
    '''
    Function to create or update the Applied jobs CSV file, once the application is submitted successfully
    '''
    try:
        with open(file_name, mode='a', newline='', encoding='utf-8') as csv_file:
            fieldnames = ['Job ID', 'Title', 'Company', 'Work Location', 'Work Style', 'About Job', 'Experience required', 'Skills required', 'HR Name', 'HR Link', 'Resume', 'Re-posted', 'Date Posted', 'Date Applied', 'Job Link', 'External Job link', 'Questions Found', 'Connect Request']
            writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
            if csv_file.tell() == 0: writer.writeheader()
            record = {
                'Job ID': job_id, 'Title': title, 'Company': company, 'Work Location': work_location,
                'Work Style': work_style, 'About Job': description, 'Experience required': experience_required,
                'Skills required': skills, 'HR Name': hr_name, 'HR Link': hr_link, 'Resume': resume,
                'Re-posted': reposted, 'Date Posted': date_listed, 'Date Applied': date_applied,
                'Job Link': job_link, 'External Job link': application_link,
                'Questions Found': questions_list, 'Connect Request': connect_request,
            }
            writer.writerow({key: truncate_for_csv(value) for key, value in record.items()})
    except Exception as e:
        logger.error("Failed to update submitted jobs list!", exc_info=e)



# The "Save this application?" confirmation that the modal's Dismiss button raises.
# `data-control-name` is the language-independent anchor; the text is the fallback.
discard_button_xpath = ".//button[@data-control-name='discard_application_confirm_btn' or contains(normalize-space(.), 'Discard')]"

def easy_apply_modal_is_open() -> bool:
    '''True while an Easy Apply modal is still on screen and swallowing every click.'''
    try: return any(m.is_displayed() for m in driver.find_elements(By.CLASS_NAME, "jobs-easy-apply-modal"))
    except Exception: return False

# Function to discard the job application
def discard_job() -> None:
    '''
    Close the Easy Apply modal and discard the draft.

    ESCAPE alone does not reliably raise the confirmation, and a modal left open makes
    every later click fail with "Other element would receive the click". So: click the
    real Dismiss button, wait out the dialog animation, click Discard, and verify the modal
    is gone. ESCAPE stays as the fallback.
    '''
    for dismiss in (lambda: try_xp(driver, ".//button[@data-test-modal-close-btn]"),
                    lambda: actions.send_keys(Keys.ESCAPE).perform()):
        try: dismiss()
        except Exception as e: logger.warning("Couldn't dismiss the application modal. %s", e)
        wait_xp_click(driver, discard_button_xpath, 5)
        if not easy_apply_modal_is_open(): return
    logger.warning("The Easy Apply modal is still open after trying to discard it.")


def questions_are_stalled(previous_blocked: set | None) -> bool:
    '''
    Called after a pass of `answer_questions`: True when that pass answered nothing new and
    required questions are still unanswered, so LinkedIn will never enable Next.
    '''
    return bool(unanswered_questions) and unanswered_questions == previous_blocked


def form_error_messages(modal) -> list[str]:
    '''job-autopilot: LinkedIn's inline validation messages inside the modal.'''
    try:
        return [e.text.strip() for e in modal.find_elements(By.CLASS_NAME, "artdeco-inline-feedback__message") if e.text.strip()]
    except Exception:
        return []


def application_confirmation(modal, timeout: float = 8.0) -> str:
    '''
    job-autopilot: after Submit, wait for LinkedIn's "application was sent" message.
    Returns the matched text, a note when the Submit button is simply gone, or "".
    '''
    deadline = datetime.now().timestamp() + timeout
    while datetime.now().timestamp() < deadline:
        for phrase in application_sent_phrases:
            for tag in ("h2", "h3", "span", "p"):
                try:
                    hit = pick_first_displayed(driver.find_elements(By.XPATH, text_xpath(tag, phrase)))
                except Exception:
                    hit = None
                if hit:
                    return (hit.text or phrase).strip()[:200]
        sleep(1)
    try:
        still_there = pick_first_displayed(modal.find_elements(By.XPATH, submit_button_xpath))
    except Exception:
        still_there = None
    return "" if still_there else "Submit button gone after the click (no confirmation text found)"


def easy_apply(job: dict, work_location: str, description: str) -> dict:
    '''
    job-autopilot: fill the open Easy Apply modal page by page (deterministic Next / Review /
    Submit, upstream selectors), then submit it - or, on a dry run, discard it at Review.
    Returns the result for `emit`: result is applied | unconfirmed | dry_run | needs_user |
    failed. Always leaves the modal closed. Raises StopRun to end the whole run.
    '''
    global useNewResume, pause_before_submit
    job_id = job["job_id"]
    questions_list = set()
    resume = "Previous resume"
    uploaded = False
    shot = ""
    modal = driver
    try:
        modal = find_by_class(driver, "jobs-easy-apply-modal")
        wait_xp_click(modal, next_button_xpath, 1)
        next_counter = 0
        blocked_questions = None
        try:
            while True:
                next_counter += 1
                if next_counter >= 15:
                    shot = screenshot(driver, job_id, "Stuck in the form")
                    errors = form_error_messages(modal)
                    raise UnansweredQuestions("The form would not advance after 15 tries."
                                              + (f" LinkedIn says: {'; '.join(errors)}" if errors else ""))
                questions_list = answer_questions(modal, questions_list, work_location, job_description=description)
                if questions_are_stalled(blocked_questions):
                    shot = screenshot(driver, job_id, "Unanswered questions")
                    raise UnansweredQuestions(
                        'No truthful answer for:\n  {}'.format("\n  ".join(sorted(unanswered_questions))))
                blocked_questions = set(unanswered_questions)
                if useNewResume and not uploaded: uploaded, resume = upload_resume(modal, default_resume_path)
                # Scoped to the dialog on purpose: a document-wide search for "Next" matches
                # the search results PAGINATION control and paged away mid-application.
                try: next_button = modal.find_element(By.XPATH, review_button_xpath)
                except NoSuchElementException:  next_button = modal.find_element(By.XPATH, next_button_xpath)
                try: next_button.click()
                except ElementClickInterceptedException: break    # Happens when it tries to click Next button in About Company photos section
                buffer(click_gap)
        except NoSuchElementException:
            pass    # neither Review nor Next: the last page, only Submit is left

        if required_unanswered:
            # Single-page forms have no Next for the stall guard to watch: never submit a
            # required field left empty.
            shot = screenshot(driver, job_id, "Unanswered questions")
            raise UnansweredQuestions(
                'No truthful answer for required:\n  {}'.format("\n  ".join(sorted(required_unanswered))))

        if questions_list:
            print_lg("Answered the following questions...", questions_list)
        wait_xp_click(modal, review_button_xpath, 1, scrollTop=True)

        details = {"questions": sorted(str(q) for q in questions_list), "resume": resume}
        if stop_before_submit:
            print_lg('Dry run: reached the Review step with everything filled in. Discarding instead of submitting.')
            discard_job()
            return {"result": "dry_run", **details}

        follow_company(modal)
        if daily_limit_reached():
            discard_job()
            raise StopRun("daily_limit", "LinkedIn showed its daily Easy Apply limit before Submit")
        # Written BEFORE the click: if the process dies right after it, the ledger records an
        # unconfirmed submission that is never retried, instead of a job applied twice.
        emit({"type": "job", "event": "submit_clicked", "job_id": job_id})
        if not wait_xp_click(modal, submit_button_xpath, 2, scrollTop=True):
            shot = screenshot(driver, job_id, "No Submit button")
            discard_job()
            return {"result": "failed", "error": "Submit application button not found", "screenshot": shot, **details}
        confirmation = application_confirmation(modal)
        if not confirmation:
            errors = form_error_messages(modal)
            if errors:
                # LinkedIn refused the form (validation): nothing was submitted.
                shot = screenshot(driver, job_id, "Form rejected")
                discard_job()
                return {"result": "needs_user", "kind": "unanswered_questions", "screenshot": shot,
                        "error": "LinkedIn rejected the form: " + "; ".join(errors)[:500],
                        "unanswered": errors, **details}
        if daily_limit_reached():
            discard_job()
            return {"result": "failed", "error": "LinkedIn's daily Easy Apply limit refused the submission",
                    "daily_limit": True, **details}
        if not wait_span_click(driver, "Done", 2): actions.send_keys(Keys.ESCAPE).perform()
        if uploaded: useNewResume = False
        if confirmation:
            return {"result": "applied", "confirmation": confirmation, **details}
        shot = screenshot(driver, job_id, "Submitted without confirmation")
        return {"result": "unconfirmed", "error": "Submit clicked, no confirmation seen", "screenshot": shot, **details}

    except StopRun:
        raise
    except NeverAnswer as e:
        print_lg(f"Skipping: {e}")
        discard_job()
        return {"result": "needs_user", "kind": "never_answer", "question": e.question, "topic": e.topic,
                "error": str(e), "questions": sorted(str(q) for q in questions_list)}
    except UnansweredQuestions as e:
        print_lg(str(e))
        discard_job()
        return {"result": "needs_user", "kind": "unanswered_questions", "error": str(e),
                "unanswered": sorted(required_unanswered or unanswered_questions), "screenshot": shot,
                "questions": sorted(str(q) for q in questions_list)}
    except AIUnavailable as e:
        discard_job()
        raise StopRun(f"ai_{e.kind}", e.message)
    except Exception as e:
        logger.warning("Failed to Easy apply!")
        critical_error_log("Somewhere in Easy Apply process", e)
        shot = shot or screenshot(driver, job_id, "Failed")
        failed_job(job_id, job["url"], resume, job.get("date_listed"), "Problem in Easy Applying", e, "Easy Apply", shot)
        discard_job()
        return {"result": "failed", "error": f"{type(e).__name__}: {e}"[:1000], "screenshot": shot,
                "questions": sorted(str(q) for q in questions_list)}



def check_run_limits() -> None:
    '''job-autopilot: stop when this run's attempts or today's submissions are used up.'''
    if attempts_count >= max_attempts:
        raise StopRun("limit", f"{attempts_count} Easy Apply attempts this run (limit {max_attempts})")
    if not stop_before_submit and submitted_count >= max_submissions:
        raise StopRun("daily_cap", f"{submitted_count} submissions this run (cap left today: {max_submissions})")


def pace_after_attempt() -> None:
    '''job-autopilot: randomized human-like pause between applications, with longer breaks.'''
    if long_break_every and attempts_count % long_break_every == 0:
        human_pause(long_break_seconds, "(longer break)")
    else:
        human_pause(job_gap_seconds, "before the next job")


# Function to apply to jobs
def apply_to_jobs(search_terms: list[str]) -> None:
    applied_jobs = get_applied_job_ids()
    rejected_jobs = set()
    blacklisted_companies = set()
    global current_city, failed_count, skip_count, easy_applied_count, external_jobs_count, tabs_count, useNewResume
    global attempts_count, submitted_count, dry_run_count, needs_user_count, dailyEasyApplyLimitReached
    current_city = current_city.strip()

    if randomize_search_order:  shuffle(search_terms)
    for term_index, searchTerm in enumerate(search_terms):
        check_run_limits()
        if term_index: human_pause(search_gap_seconds, "before the next search")
        driver.get(search_url(searchTerm))
        print_lg("\n________________________________________________________________________________________________________________________\n")
        print_lg(f'\n>>>> Now searching for "{searchTerm}" <<<<\n\n')

        if not url_filters: apply_filters()
        else: buffer(3)

        current_count = 0
        pages_seen = 0
        try:
            while current_count < switch_number:
                pages_seen += 1
                if pages_seen > max_result_pages:
                    print_lg(f"Looked through {max_result_pages} result pages for \"{searchTerm}\", moving on.")
                    break
                # Wait until job listings are loaded
                try:
                    wait.until(EC.presence_of_all_elements_located((By.XPATH, "//li[@data-occludable-job-id]")))
                except Exception:
                    print_lg(f'No jobs listed for "{searchTerm}" with these filters.')
                    break

                pagination_element, current_page = get_page_info()

                # Find all job listings in current page
                buffer(3)
                job_index = 0
                while True:
                    # LinkedIn virtualises this list: off-screen <li>s aren't in the DOM yet and
                    # rendered ones go stale as we scroll. Re-query each time.
                    job_listings = driver.find_elements(By.XPATH, "//li[@data-occludable-job-id]")
                    if job_index >= len(job_listings): break
                    job = job_listings[job_index]
                    job_index += 1
                    check_run_limits()
                    if current_count >= switch_number: break
                    print_lg("\n-@-\n")

                    job_id,title,company,work_location,work_style,skip = get_job_main_details(job, blacklisted_companies, rejected_jobs)

                    if skip: continue
                    # Redundant fail safe check for applied jobs!
                    try:
                        if job_id in applied_jobs or find_by_class(driver, "jobs-s-apply__application-link", 2):
                            print_lg(f'Already applied to "{title} | {company}" job. Job ID: {job_id}!')
                            continue
                    except Exception as e:
                        print_lg(f'Trying to Apply to "{title} | {company}" job. Job ID: {job_id}')

                    job_link = "https://www.linkedin.com/jobs/view/"+job_id
                    date_listed = "Unknown"
                    skills = "Needs an AI"
                    reposted = False
                    jobs_top_card = None
                    job_info = {"job_id": job_id, "url": job_link, "title": title, "company": company,
                                "location": work_location, "work_style": work_style}

                    try:
                        rejected_jobs, blacklisted_companies, jobs_top_card = check_blacklist(rejected_jobs,job_id,company,blacklisted_companies)
                    except ValueError as e:
                        print_lg('Skipping this job (blacklisted words in About Company).')
                        failed_job(job_id, job_link, "", date_listed, "Found Blacklisted words in About Company", e, "Skipped", "")
                        emit({"type": "skip", **job_info, "reason": "about_company_bad_words"})
                        skip_count += 1
                        continue
                    except Exception as e:
                        logger.warning("Failed to scroll to About Company!")

                    # Calculation of date posted
                    try:
                        time_posted_text = jobs_top_card.find_element(By.XPATH, './/span[contains(normalize-space(), " ago")]').text
                        print_lg("Time Posted: " + time_posted_text)
                        if "Reposted" in time_posted_text:
                            reposted = True
                            time_posted_text = time_posted_text.replace("Reposted", "")
                        date_listed = calculate_date_posted(time_posted_text.strip()) or "Unknown"
                    except Exception as e:
                        logger.warning("Failed to calculate the date posted! %s", e)
                    job_info.update(date_listed=date_listed if date_listed != "Unknown" else None, reposted=reposted)

                    description, experience_required, skip, reason, message = get_job_description()
                    job_info["description"] = description[:20000] if description != "Unknown" else None
                    if skip:
                        print_lg(message)
                        failed_job(job_id, job_link, "", date_listed, reason, message, "Skipped", "")
                        emit({"type": "skip", **job_info, "reason": reason})
                        rejected_jobs.add(job_id)
                        skip_count += 1
                        continue

                    if use_AI and aiClient and extract_skills_with_ai and description != "Unknown":
                        try:
                            skills = extract_skills(aiClient, description)
                        except AIUnavailable as e:
                            raise StopRun(f"ai_{e.kind}", e.message)
                        except Exception as e:
                            logger.warning("Failed to extract skills: %s", e)
                            skills = "Error extracting skills"

                    if daily_limit_reached():
                        dailyEasyApplyLimitReached = True
                        raise StopRun("daily_limit", "LinkedIn shows its daily Easy Apply limit")

                    # Is this an Easy Apply job? Try each locator in `easy_apply_locators` in
                    # turn and confirm by the modal opening; a new browser tab means external.
                    is_easy_apply = False
                    for how, xpath in easy_apply_locators:
                        apply_button = try_xp(driver, xpath, False)  # detect only, never click
                        if not apply_button: continue
                        try:
                            tabs_open = len(driver.window_handles)
                            apply_button.click()
                            buffer(click_gap)
                            if len(driver.window_handles) > tabs_open:
                                # A new tab opened -> external apply. Close it and return to LinkedIn.
                                driver.switch_to.window(driver.window_handles[-1])
                                if close_tabs and driver.current_window_handle != linkedIn_tab:
                                    driver.close()
                                driver.switch_to.window(linkedIn_tab)
                                print_lg(f"A new tab opened ({how}) - external application.")
                                break
                            find_by_class(driver, "jobs-easy-apply-modal", 3)
                            is_easy_apply = True
                            print_lg(f"Easy Apply detected ({how}).")
                            break
                        except Exception as e:
                            print_lg(f"Easy Apply check '{how}' didn't pan out.", e)
                            # Dismiss whatever popped up and let the next strategy try.
                            try: actions.send_keys(Keys.ESCAPE).perform()
                            except: pass
                    if not is_easy_apply:
                        external_apply(pagination_element, job_id, job_link, "", date_listed, "", "")
                        if dailyEasyApplyLimitReached:
                            print_lg("\n###############  Daily application limit for Easy Apply is reached!  ###############\n")
                            raise StopRun("daily_limit", "LinkedIn shows its daily Easy Apply limit")
                        continue

                    attempts_count += 1
                    set_current_job(aiClient, job_info)
                    emit({"type": "job", "event": "start", **job_info})
                    job_ref = {k: v for k, v in job_info.items() if k != "description"}
                    try:
                        result = easy_apply(job_info, work_location, description)
                    except StopRun as e:
                        # Not submitted: recorded as interrupted, so the job is tried again later.
                        emit({"type": "result", **job_ref, "result": "failed",
                              "error": f"interrupted: {e.reason} {e.detail}"[:500]})
                        raise
                    emit({"type": "result", **job_ref, **result})
                    outcome = result["result"]
                    if outcome in ("applied", "unconfirmed"):
                        submitted_count += 1
                        easy_applied_count += 1
                        submitted_jobs(job_id, title, company, work_location, work_style, description, experience_required, skills, "Unknown", "Unknown", result.get("resume", ""), reposted, date_listed, datetime.now(), job_link, "Easy Applied", result.get("questions"), "In Development")
                        applied_jobs.add(job_id)
                        print_lg(f'Applied to "{title} | {company}". Job ID: {job_id}')
                    elif outcome == "dry_run": dry_run_count += 1
                    elif outcome == "needs_user": needs_user_count += 1
                    else: failed_count += 1
                    current_count += 1
                    if result.get("daily_limit"):
                        dailyEasyApplyLimitReached = True
                        raise StopRun("daily_limit", "LinkedIn refused a submission: daily Easy Apply limit")
                    check_run_limits()
                    pace_after_attempt()


                # Switching to next page
                if pagination_element == None:
                    print_lg("Couldn't find pagination element, probably at the end page of results!")
                    break
                try:
                    pagination_element.find_element(By.XPATH, f".//button[@aria-label='Page {current_page+1}']").click()
                    print_lg(f"\n>-> Now on Page {current_page+1} \n")
                    buffer(click_gap)
                except NoSuchElementException:
                    print_lg(f"\n>-> Didn't find Page {current_page+1}. Probably at the end page of results!\n")
                    break

        except (NoSuchWindowException, WebDriverException) as e:
            logger.error("The browser window was closed or the session became invalid. Stopping.", exc_info=e)
            raise e  # let the outer handler deal with it
        except Exception as e:
            logger.error("Could not read the job listings.")
            critical_error_log("In Applier", e)
            screenshot(driver, "search", "Could not read the job listings")


def run(total_runs: int) -> int:
    if dailyEasyApplyLimitReached:
        return total_runs
    print_lg("\n########################################################################################################################\n")
    print_lg(f"Date and Time: {datetime.now()}")
    print_lg(f"Looking for Easy Apply jobs posted within {time_posted_seconds}s ({'dry run' if stop_before_submit else 'LIVE: submits'})")
    apply_to_jobs(search_terms)
    print_lg("########################################################################################################################\n")
    return total_runs + 1



linkedIn_tab = False


def _terminate(signum, frame):
    '''SIGTERM (job-autopilot timeout) -> SystemExit, so `finally` still quits Chrome.'''
    raise SystemExit(128 + signum)


def main() -> int:
    total_runs = 1
    exit_code = EXIT_OK
    stop_reason, stop_detail = "done", ""
    global linkedIn_tab, tabs_count, useNewResume, aiClient
    signal.signal(signal.SIGTERM, _terminate)
    try:
        tabs_count = len(driver.window_handles)
        state = linkedin_session_state()
        if state != "signed_in":
            print_lg(f"LinkedIn session: {state}. Sign in once by hand with `open_linkedin_login()` / `ap login`.")
            emit({"type": "run", "event": state, "url": (driver.current_url or "")[:200]})
            stop_reason = state
            return EXIT_NOT_SIGNED_IN
        emit({"type": "run", "event": "signed_in"})

        linkedIn_tab = driver.current_window_handle

        if use_AI:
            aiClient = create_ai_client()

        driver.switch_to.window(linkedIn_tab)
        try:
            total_runs = run(total_runs)
        except StopRun as e:
            stop_reason, stop_detail = e.reason, e.detail
            print_lg(f"Stopping the run: {e.reason} {e.detail}")
            if e.reason == "daily_limit":
                emit({"type": "run", "event": "daily_limit", "detail": e.detail})
            elif e.reason.startswith("ai_"):
                emit({"type": "run", "event": e.reason, "detail": e.detail[:500]})

    except (NoSuchWindowException, WebDriverException) as e:
        logger.error("The browser window was closed or the session became invalid. Exiting.", exc_info=e)
        stop_reason, stop_detail, exit_code = "browser_closed", f"{type(e).__name__}", EXIT_CRASH
    except Exception as e:
        critical_error_log("In Applier Main", e)
        stop_reason, stop_detail, exit_code = "crash", f"{type(e).__name__}: {e}"[:500], EXIT_CRASH
    finally:
        counts = {"attempted": attempts_count, "applied": easy_applied_count, "dry_run": dry_run_count,
                  "needs_user": needs_user_count, "failed": failed_count, "skipped": skip_count}
        print_lg(f"Summary: {counts}")
        if randomly_answered_questions:
            print_lg("\n\nQuestions left for you:\n  {}  \n\n".format(";\n".join(str(question) for question in randomly_answered_questions)))
        emit({"type": "run", "event": "done", "counts": counts, "stop_reason": stop_reason, "detail": stop_detail})
        if use_AI and aiClient:
            try:
                close_ai_client(aiClient)
            except Exception as e:
                logger.warning("Failed to close AI client: %s", e)
        try:
            if driver:
                driver.quit()
        except WebDriverException as e:
            print_lg("Browser already closed.", e)
        except Exception as e:
            critical_error_log("When quitting...", e)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
