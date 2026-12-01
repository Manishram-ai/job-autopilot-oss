'''
Author:     Sai Vignesh Golla
LinkedIn:   https://www.linkedin.com/in/saivigneshgolla/

Copyright (c) 2024-2026 Sai Vignesh Golla

License:    MIT License
            https://opensource.org/license/mit

GitHub:     https://github.com/GodsScion/Auto_job_applier_linkedIn

version:    26.01.20.5.08

Modified for job-autopilot (see NOTICE.md). Values are generated per run from
config/profile.yaml and config/resume.yaml. Empty means "unknown": the bot leaves the
field for Claude (with the profile, answer bank and resume) or, for facts that must not be
guessed, leaves it blank so the job goes to the needs-you list.
'''

# Resume PDF uploaded in the Easy Apply modal (autopilot.tailor.render_base_resume(),
# else profile documents.resume_pdf).
default_resume_path = ""

years_of_experience = ""            # total years, from resume.yaml experience dates
require_visa = "No"                 # profile work_authorization.requires_sponsorship_now/_future
website = ""
linkedIn = ""
legally_authorized = "Yes"          # profile work_authorization.authorized_to_work
us_citizenship = ""                 # profile work_authorization.citizenship ("" = never guessed)

# Desired salary as typed into "expected salary" fields. "" = leave blank.
desired_salary = ""
# Current / previous compensation (salary history) is never answered: no setting.

notice_period = -1                  # days; -1 = unknown
linkedin_headline = ""
linkedin_summary = ""
cover_letter = ""
user_information_all = ""           # compact resume summary
recent_employer = ""
confidence_level = ""

# Unattended: never pause.
pause_before_submit = False
pause_at_failed_question = False
overwrite_previous_answers = False


from config import _overrides as _o
_o.apply(__name__, globals())
