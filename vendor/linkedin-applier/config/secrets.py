'''
Author:     Sai Vignesh Golla
LinkedIn:   https://www.linkedin.com/in/saivigneshgolla/

Copyright (c) 2024-2026 Sai Vignesh Golla

License:    MIT License
            https://opensource.org/license/mit

GitHub:     https://github.com/GodsScion/Auto_job_applier_linkedIn

version:    24.12.3.10.30

Modified for job-autopilot (see NOTICE.md). This file no longer holds any secret:
  * no LinkedIn username/password - the bot only uses the persistent Chrome profile
    you signed in to by hand (`open_linkedin_login()`), and never types a password;
  * no API key - AI answers run through Claude Code headless (`claude -p`) on your
    subscription, via autopilot.llm.run_claude.
The file name is kept so upstream diffs stay readable.
'''

use_AI = True
ai_provider = "claude-code"
llm_model = "sonnet"                # apply.model in config/search.yaml


from config import _overrides as _o
_o.apply(__name__, globals())
