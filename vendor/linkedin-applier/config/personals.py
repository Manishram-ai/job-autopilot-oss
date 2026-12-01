'''
Author:     Sai Vignesh Golla
LinkedIn:   https://www.linkedin.com/in/saivigneshgolla/

Copyright (c) 2024-2026 Sai Vignesh Golla

License:    MIT License
            https://opensource.org/license/mit

GitHub:     https://github.com/GodsScion/Auto_job_applier_linkedIn

version:    2024.11.28.16.00

Modified for job-autopilot (see NOTICE.md). Values are generated per run from
config/profile.yaml (personal, eeo).
'''

first_name = ""
middle_name = ""
last_name = ""
phone_number = ""
current_city = ""
street = ""
state = ""
zipcode = ""
country = ""

# Voluntary self-identification. "Decline" picks the decline / prefer-not-to-say option.
ethnicity = "Decline"
gender = "Decline"
disability_status = "Decline"
veteran_status = "Decline"


from config import _overrides as _o
_o.apply(__name__, globals())
