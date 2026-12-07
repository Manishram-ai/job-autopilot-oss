# Honesty and safety controls

Changes on top of upstream job-autopilot. Every new option is off or keeps upstream behaviour unless noted, so
existing setups run exactly as before.

## 1. `tailoring.mode: balanced`
`tailoring.mode` was documented but never read; every resume used the bold prompt. It is now read:

- `bold` (default): unchanged upstream prompts.
- `balanced`: same structure and keyword matching, but numbers stay exactly as in the master resume or approved
  claims (no rounding, converting or estimating), team work says what the candidate did, and only skills the
  master resume shows are added. The reviewer pass removes anything beyond that instead of protecting it.

Files: `prompts/tailor_draft.md`, `prompts/tailor_review.md`, `src/autopilot/tailor/pipeline.py`.

## 2. `tailoring.hold_unapproved_claims` (default false)
Upstream records new numbers in `config/claims.yaml` as pending but still sends them. With this on, a job whose
documents contain a number that is not in the master resume or `approved` waits as `awaiting_claims` (plus a
`claims_review` needs-you item). After `ap claims review` (or editing claims.yaml by hand; every pipeline cycle
re-checks):

- all numbers approved: back to `tailored`, the apply queue;
- any number rejected: back to `matched`, tailored again with the figure stripped;
- otherwise it keeps waiting.

Files: `src/autopilot/tailor/pipeline.py`, `cli.py` (`claims review`, `add`, `tick`), `db.py` (status doc),
`discovery/prefilter.py`, `report.py`.

## 3. `apply.restrict_email_senders` (default true) and `apply.email_allowed_senders`
The agent's `wait_for_email` tool could return a code or link from any sender in the inbox. It now reads only mail
from the job's own sites, the employer's domain (matched by name, e.g. acmecorp.com for Acme Corp) and known
applicant systems (Workday, iCIMS, Greenhouse, Lever, ...). A hostile page can no longer ask the agent to fetch
a Google, bank or other code. Set `restrict_email_senders: false` for the old behaviour, or add domains to
`email_allowed_senders`. The code-side Greenhouse code reader is unchanged.

Files: `src/autopilot/apply/mailbox.py`, `src/autopilot/apply/tools_server.py`.

## 4. `work_authorization.requires_sponsorship_future: ask`
The profile only allowed true or false. `ask` is for answers that depend on the wording (for example F-1 OPT with
the STEM extension): future-sponsorship questions, including combined "now or in the future" ones, join the
never-answer list for both apply engines, and a posting's "no sponsorship" line is not a scoring dealbreaker.

Files: new `src/autopilot/workauth.py`; `tailor/scoring.py`, `apply/prompt.py`, `linkedin/answers.py`,
`linkedin/botconfig.py`.

## 5. `ap add-list FILE`
Adds and scores many hand-picked postings (one link per line, `#` comments), for example "Job Posting" links
copied from HiringCafe or Simplify. Matches are tailored by the next cycle, or now with `--tailor`. Nothing is
applied by this command. HiringCafe's own pages are skipped with a hint to copy the employer link.

## 6. `config/cautious.example.yaml`
Suggested first-week settings: no job boards, SimplifyJobs on, balanced mode with the claims hold, dry run, visible
browser, no account creation, low daily cap, `requires_sponsorship_future: ask`, a separate inbox.

## Tests
`tests/test_honesty_controls.py` (modes, holding and releasing) and `tests/test_mail_scope.py` (sender scope,
including a faked inbox where an unrestricted read would hand the agent a Google code). Not yet covered by a test:
`ap add-list` and the `ap claims review` hook (they need typer and rich, which the test environment did not have).
