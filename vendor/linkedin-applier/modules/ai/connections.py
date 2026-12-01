'''
Author:     Sai Vignesh Golla
LinkedIn:   https://www.linkedin.com/in/saivigneshgolla/

Copyright (c) 2024-2026 Sai Vignesh Golla

License:    MIT License
            https://opensource.org/license/mit

GitHub:     https://github.com/GodsScion/Auto_job_applier_linkedIn

------------------------------------------------------------------------------
Modified for job-autopilot (see NOTICE.md).

The LangChain/LangGraph layer is gone. Every AI call is one headless Claude Code turn
(`claude -p`, tools disabled, JSON-schema output) on the user's subscription, through
autopilot.llm.run_claude; the decision logic lives in autopilot.linkedin.answers so it can
be tested without a browser.

Public interface (used by runAiBot.py), same names as upstream:
    create_ai_client()  -> AIClient | None
    extract_skills(client, job_description) -> dict
    answer_question(client, question, ...)  -> str
    close_ai_client(client) -> None
Additions:
    set_current_job(client, job)            -> which job answers are logged against
    precheck(client, question, options)     -> Answer | None, raises NeverAnswer
    NeverAnswer, AIUnavailable
------------------------------------------------------------------------------
'''

from __future__ import annotations

from typing import Optional

from config.autopilot import ai_context
from config.secrets import use_AI, llm_model
from modules.helpers import print_lg, logger, emit

from autopilot import llm
from autopilot.linkedin import answers as _answers
from autopilot.linkedin.answers import Answer, NeverAnswer

__all__ = ["AIClient", "AIUnavailable", "NeverAnswer", "create_ai_client", "set_current_job", "precheck",
           "extract_skills", "answer_question", "close_ai_client"]


class AIUnavailable(Exception):
    '''Claude Code cannot answer for the rest of this run (not signed in, usage limit).'''

    def __init__(self, kind: str, message: str):
        super().__init__(f"{kind}: {message}")
        self.kind = kind            # "not_logged_in" | "usage_limited"
        self.message = message


class AIClient:
    '''Holds the answer context and per-run state (current job, answer cache, what was logged).'''

    def __init__(self, ctx: dict):
        self.ctx = dict(ctx or {})
        self.ctx.setdefault("model", llm_model)
        self.job: dict = {}
        self._cache: dict[tuple, Answer] = {}
        self._logged: set[tuple] = set()


def create_ai_client() -> Optional[AIClient]:
    '''Returns an AIClient over the generated `ai_context`, or None when AI is off.'''
    if not use_AI:
        print_lg("AI is turned off for this run.")
        return None
    print_lg(f"AI answers: Claude Code headless (claude -p), model {ai_context.get('model') or llm_model}")
    return AIClient(ai_context)


def close_ai_client(client: Optional[AIClient]) -> None:
    '''Nothing to close: every call is its own `claude -p` process.'''
    return None


def set_current_job(client: Optional[AIClient], job: dict) -> None:
    if client is not None:
        client.job = dict(job or {})


def _log(client: AIClient, question: str, ans: Answer) -> None:
    '''One "answer" event per job and question, for db.log_answer.'''
    job_id = client.job.get("job_id")
    key = (job_id, question)
    if key in client._logged:
        return
    client._logged.add(key)
    emit({"type": "answer", "job_id": job_id, "question": question, "answer": ans.text,
          "source": ans.source, "detail": ans.detail})


def precheck(client: Optional[AIClient], question: str, options: Optional[list] = None, log: bool = True) -> Optional[Answer]:
    '''
    never_answer / EEO / salary-history decisions that must run BEFORE the bot's own
    keyword rules. Raises NeverAnswer. Works without Claude (pure rules).
    '''
    if client is None or not question:
        return None
    ans = _answers.precheck(client.ctx, question, list(options or []))
    if log and ans is not None and ans.source in ("eeo", "salary_history"):
        _log(client, question, ans)
    return ans


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except llm.NotLoggedIn as e:
        raise AIUnavailable("not_logged_in", str(e)) from e
    except llm.UsageLimited as e:
        raise AIUnavailable("usage_limited", str(e)) from e


def extract_skills(client: Optional[AIClient], job_description: str, stream: bool = False) -> dict:
    '''Skills grouped in five buckets, or {"error": ...}.'''
    if not client or not job_description:
        return {"error": "AI client unavailable or empty job description."}
    try:
        return _call(_answers.extract_skills, client.ctx, job_description)
    except AIUnavailable:
        raise
    except Exception as e:
        logger.warning("Could not extract skills: %s", e)
        return {"error": str(e)}


def answer_question(
    client: Optional[AIClient],
    question: str,
    options: Optional[list] = None,
    question_type: str = "text",
    job_description: Optional[str] = None,
    about_company: Optional[str] = None,
    user_information_all: Optional[str] = None,
    stream: bool = False,
) -> str:
    '''
    Answer one form question: never_answer check, EEO, salary history, answer bank, then
    Claude. Returns "" when nothing truthful can be said (the bot then leaves the field
    empty and the job goes to the needs-you list if the field is required).
    Raises NeverAnswer (skip the job) and AIUnavailable (stop the run).
    '''
    if not client or not question:
        return ""
    opts = [o for o in (options or []) if o]
    key = (question.strip().lower(), tuple(opts), question_type, client.job.get("company"))
    ans = client._cache.get(key)
    if ans is None:
        try:
            ans = _call(_answers.answer, client.ctx, question, question_type, opts, client.job, job_description)
        except (NeverAnswer, AIUnavailable):
            raise
        except Exception as e:
            logger.warning('Claude could not answer "%s": %s', question, e)
            ans = Answer("", "none", f"error: {e}"[:200])
        client._cache[key] = ans
    _log(client, question, ans)
    if ans.text:
        print_lg(f'Answered "{question}" -> "{ans.text}" ({ans.source})')
    return ans.text
