'''
Author:     Sai Vignesh Golla
LinkedIn:   https://www.linkedin.com/in/saivigneshgolla/

Copyright (c) 2024-2026 Sai Vignesh Golla

License:    MIT License
            https://opensource.org/license/mit

GitHub:     https://github.com/GodsScion/Auto_job_applier_linkedIn

version:    26.01.20.5.08

Modified for job-autopilot (see NOTICE.md). Do not edit values here: every run overrides
them from the JSON that src/autopilot/linkedin/botconfig.py generates.
'''

# >>>>>>>>>>> LinkedIn Settings <<<<<<<<<<<

close_tabs = True                   # close external-application tabs right away
follow_companies = False            # leave "Follow <company>" unticked
run_non_stop = False                # one pass per run; job-autopilot schedules the runs
alternate_sortby = False
cycle_date_posted = False
stop_date_cycle_at_24hr = True


# >>>>>>>>>>> RESUME GENERATOR (removed) <<<<<<<<<<<


# >>>>>>>>>>> Global Settings <<<<<<<<<<<

# The bot's own CSV history (job-autopilot's SQLite ledger is the source of truth).
# Defaults point at a temp dir so importing the bot without a generated config (tests)
# never writes into the checkout; every real run overrides them under data/linkedin/.
import os as _os, tempfile as _tempfile
_scratch = _os.path.join(_tempfile.gettempdir(), "linkedin-applier")
file_name = _os.path.join(_scratch, "history", "applied.csv")
failed_file_name = _os.path.join(_scratch, "history", "failed.csv")
logs_folder_path = _os.path.join(_scratch, "logs")
log_level = "INFO"

# Max seconds between clicks; helpers.buffer() randomizes inside the band.
click_gap = 2

run_in_background = False           # headless Chrome is easier to fingerprint; stay headed
disable_extensions = False

# Dry run: fill every step, reach Review, then discard instead of submitting.
stop_before_submit = True

safe_mode = False                   # unused: the profile is always `chrome_user_data_dir`
smooth_scroll = False
keep_screen_awake = False           # removed (pyautogui); job-autopilot wraps the run in `caffeinate`
auto_manage_driver = True
showAiErrorAlerts = False           # dialogs removed; AI errors are logged


# >>>>>>>>>>> job-autopilot additions <<<<<<<<<<<

# Persistent Chrome profile the user signed in to by hand (data/browser/linkedin).
# The bot never types a password; without this profile it stops.
chrome_user_data_dir = ""
# JSONL file the bot appends job/answer/result events to; job-autopilot ingests it.
# Empty: events are not written (imports in tests).
results_file = ""
# SQLite ledger used to skip jobs already applied to (same LinkedIn job, or same
# company + title elsewhere in the last 30 days).
db_path = ""
# Easy Apply modals opened per run (applied, dry run, needs-you and failed all count).
max_attempts = 0
# Submissions allowed this run (the rest of today's LinkedIn cap).
max_submissions = 0
# Per-company daily cap (apply.daily_cap.per_company).
per_company_cap = 0
# Randomized pauses, [min, max] seconds.
job_gap_seconds = [25, 70]
search_gap_seconds = [15, 45]
long_break_every = 4
long_break_seconds = [90, 240]
# Result pages read per search term (the past-hour filter rarely yields more than one or two).
max_result_pages = 5
# One extra Claude call per job only to list skills for the CSV: off by default.
extract_skills_with_ai = False


from config import _overrides as _o
_o.apply(__name__, globals())
