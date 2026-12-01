'''
Author:     Sai Vignesh Golla
LinkedIn:   https://www.linkedin.com/in/saivigneshgolla/

Copyright (c) 2024-2026 Sai Vignesh Golla

License:    MIT License
            https://opensource.org/license/mit

GitHub:     https://github.com/GodsScion/Auto_job_applier_linkedIn

version:    26.01.20.5.08

Modified for job-autopilot (see NOTICE.md). Values are generated per run from
config/search.yaml: titles -> search_terms, discovery.boards_location -> search_location.
'''

# >>>>>>>>>>> Search <<<<<<<<<<<

search_terms = []                   # search.titles
search_location = ""                # discovery.boards_location
switch_number = 1                   # max Easy Apply attempts per search term
randomize_search_order = False

# Encode the filters in the search URL (keywords, location, f_AL=true, f_TPR, sortBy)
# instead of clicking through the "All filters" panel.
url_filters = True
# f_TPR=r<seconds>: 3600 = posted in the past hour. 0 disables it.
time_posted_seconds = 3600

# Used only when url_filters is False (the UI panel has no "past hour" option).
sort_by = "Most recent"             # "Most recent", "Most relevant" or ""
date_posted = "Past 24 hours"       # "Any time", "Past month", "Past week", "Past 24 hours" or ""
salary = ""

easy_apply_only = True

experience_level = []
job_type = []
on_site = []
companies = []
location = []
industry = []
job_function = []
job_titles = []
benefits = []
commitments = []
under_10_applicants = False
in_your_network = False
fair_chance_employer = False

pause_after_filters = False         # no dialogs in unattended runs


# >>>>>>>>>>> SKIP IRRELEVANT JOBS <<<<<<<<<<<

about_company_bad_words = []
about_company_good_words = []
bad_words = []

# Card-title filters (job-autopilot addition): case-insensitive regexes from
# search.title_include / search.title_exclude.
title_include = []
title_exclude = []

skip_non_sponsoring_jobs = False
sponsorship_offered_phrases = ["visa sponsorship available", "sponsorship available", "sponsorship is available", "we sponsor", "we do sponsor", "will sponsor", "open to sponsorship", "h-1b transfer", "h1b transfer", "cap-exempt", "cap exempt"]
sponsorship_unavailable_phrases = ["will not sponsor", "do not sponsor", "does not sponsor", "cannot sponsor", "unable to sponsor", "not able to sponsor", "not offer sponsorship", "not provide sponsorship", "does not provide immigration", "no visa sponsorship", "without sponsorship", "without the need for sponsorship", "sponsorship not available", "sponsorship is not available", "not eligible for visa sponsorship", "must be a us citizen", "must be a u.s. citizen"]
skip_jobs_without_sponsorship = False

security_clearance = False          # False: skip postings that ask for a clearance / polygraph
did_masters = False
current_experience = -1             # total years from resume.yaml; -1 disables the experience filter


from config import _overrides as _o
_o.apply(__name__, globals())
