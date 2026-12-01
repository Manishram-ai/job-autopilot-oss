# linkedin-applier (vendored)

Source: GodsScion/Auto_job_applier_linkedIn, commit `e0b2401a7a7b333eab0b518e80be5285c3ee85c5`
(2026-09-10, version 26.01.20.5.08). MIT License, Copyright (c) 2024-2026 Sai Vignesh Golla:
see `LICENSE` (unchanged) and the upstream `NOTICE` (unchanged).

job-autopilot runs this bot as a subprocess of `autopilot.linkedin.run_linkedin`
(src/autopilot/linkedin/). Everything below is a change made for job-autopilot; the
deterministic Easy Apply navigation (Next / Review / Submit inside the modal), the 2026-09-09
selectors, the question classification rules and the "never guess" option mapping are upstream.

## Kept

- `runAiBot.py` (modified), `modules/helpers.py`, `modules/clickers_and_finders.py` (unchanged),
  `modules/open_chrome.py`, `modules/validator.py`, `modules/ai/connections.py` (rewritten),
  `config/*.py` (now inert defaults), `tests/test_selectors_groundtruth.py` + `tests/fixtures/`.

## Removed

- `app.py` (Flask history UI), `templates/`, `modules/updater.py` (auto-updater),
  `config_schema.py`, `modules/ai/prompts.py`, start/run scripts, docs, the other upstream tests,
  `requirements*.txt`.
- Every `pyautogui` use: the sponsor/exit/missing-resume alerts, "pause after filters",
  "pause before submit", "pause at failed question", the login-confirmation dialog and
  `keep_screen_awake`. Unattended runs log instead; job-autopilot wraps the run in `caffeinate`.
- LangChain / LangGraph and every API-key setting.
- Password login: `login_LN`, `fill_visible_input`, `manual_login_retry`, the username/password
  settings and the guest-profile / safe-mode fallback.

## Changed

- **Config** (`config/_overrides.py`): values come from the JSON named by `$AP_LINKEDIN_CONFIG`,
  generated per run from config/{search,profile,answers,resume}.yaml by
  `src/autopilot/linkedin/botconfig.py`. Without it the defaults are inert (dry run, no search
  terms, temp-dir logs). New modules `config/__init__.py`, `config/autopilot.py` (AI context);
  `modules/__init__.py`, `modules/ai/__init__.py` make them regular packages.
- **Session** (`modules/open_chrome.py`, `runAiBot.linkedin_session_state`): Chrome always runs
  on the persistent profile `chrome_user_data_dir` (data/browser/linkedin) that the user signs in
  to by hand. The bot opens the feed; a redirect to login/authwall/checkpoint ends the run with a
  `not_signed_in` / `checkpoint` event (exit code 3). It never types credentials.
- **AI** (`modules/ai/connections.py`): same public functions (`create_ai_client`,
  `extract_skills`, `answer_question`, `close_ai_client`), implemented with
  `autopilot.llm.run_claude` (Claude Code headless, tools off, JSON schema, model `apply.model`).
  Decision logic lives in `autopilot.linkedin.answers`: never_answer topics (raise `NeverAnswer`:
  the job is discarded and goes to needs-you), EEO from profile `eeo` (default: the decline
  option), salary history always blank, answer bank, then Claude with profile + answer bank +
  resume summary. Added `precheck` (runs before the bot's keyword rules) and `set_current_job`.
  Claude unavailable (`NotLoggedIn` / `UsageLimited`) stops the run (`AIUnavailable`).
- **Questions** (`runAiBot.answer_questions`): precheck first in every branch; dropdowns and radios
  now ask Claude when no rule applies (upstream left them for the user); "How did you hear" is
  "LinkedIn" (upstream typed the project's GitHub URL); the language-proficiency and "confidence
  1-10" guesses are gone; salary fields use only the profile's desired salary and never a model;
  current/previous pay is never typed and a remembered value is cleared; an unknown citizenship
  is never guessed; other people's names (referrer, manager, school) are not filled with yours.
  Required fields left blank (markers from the captured modal: `required`, the
  `label-title--is-required` class, the hidden "Required" span; radios and checkboxes count as
  required) block submission even on single-page forms.
- **Easy Apply flow** (new `easy_apply()`, out of `apply_to_jobs`): no exception can trigger a
  Submit any more (upstream ran Submit from a `finally`); dry run (`stop_before_submit`) fills
  every page, clicks Review, then Dismiss + Discard; live runs write `submit_clicked` before the
  click, look for LinkedIn's "application was sent" confirmation, and treat inline validation
  errors after Submit as needs-you instead of applied. Returns applied / unconfirmed / dry_run /
  needs_user / failed.
- **Search** (`search_url`): keywords, location, `f_AL=true` (Easy Apply), `f_TPR=r3600` (past hour)
  and `sortBy=DD` in the URL; the "All filters" panel is only used when `url_filters` is off.
  Card titles are filtered by search.title_include / title_exclude; at most `max_result_pages`
  pages per term.
- **Ledger gate** (`gate_skip_reason`): every card is checked against job-autopilot's SQLite ledger
  (`autopilot.linkedin.gate`): already applied, same company + title applied elsewhere in 30
  days, open needs-you item, already dry-run, failed twice, per-company daily cap. Fails closed.
- **Caps and pacing**: `max_attempts` (per-run limit) and `max_submissions` (rest of today's cap)
  end the run (`StopRun`); randomized pauses between jobs (`job_gap_seconds`), longer breaks
  every `long_break_every` jobs, pauses between searches. LinkedIn's daily-limit message (broader
  pattern, checked before applying and after Submit) ends the run with a `daily_limit` event.
- **Results** (`modules/helpers.emit`): JSONL events (run / job / answer / result / skip) in
  `results_file`, ingested by `autopilot.linkedin.ingest`. The CSV history is kept under
  data/linkedin/history/. Screenshots are kept; page-source dumps to the log are not.
- **Process**: config is validated and the resume checked before Chrome starts (exit code 5);
  SIGTERM becomes SystemExit so Chrome is always quit; one pass per run (no run_non_stop loop).
- `modules/validator.py`: no secrets checks, free-text profile values, unattended-only rules,
  job-autopilot settings checked.
- `extract_years_of_experience`: no crash when every match is above 12.
- `tests/test_selectors_groundtruth.py`: login *code* checks replaced by "never types
  credentials" checks (fixture checks kept, `sign_in_button_xpath` still detects a dead session);
  the Next/Review/Submit scoping check reads `easy_apply`; new check for the required-field markers.

Python 3.12: runs as is (undetected-chromedriver 3.5.5 imports `distutils`, provided by
setuptools' shim, which is a project dependency).
