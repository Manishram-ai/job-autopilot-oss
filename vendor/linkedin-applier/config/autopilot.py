'''
job-autopilot addition (MIT, see NOTICE.md).

Context for the Claude-backed answer functions in modules/ai/connections.py, generated
per run by src/autopilot/linkedin/botconfig.py from config/profile.yaml,
config/answers.yaml and config/resume.yaml:

  ai_context = {
      "model": "sonnet",
      "profile": {...},            # personal, work_authorization, preferences
      "eeo": {...},                # profile eeo ("Decline" = decline option)
      "answers": [{"q": ..., "a": ...}, ...],
      "never_answer": [...],       # topics: skip the job, add a needs-you item
      "resume_summary": "...",
  }
'''

ai_context = {}


from config import _overrides as _o
_o.apply(__name__, globals())
