# job-autopilot: notes for coding agents

Job-search autopilot: discover fresh postings, score them against the user's resume, tailor a resume and cover
letter, and fill and send applications. All model calls go through the user's Claude Code plan with headless
`claude -p` (no API key). Python 3.12 (uv) + Node 20+. macOS only (Keychain, launchd).

## First run

If `config/profile.yaml` does not exist, this is a fresh clone and nobody has set it up yet. Before other work,
tell the user and offer to set it up by following `.claude/skills/onboard/SKILL.md` step by step (in Claude Code
that is the `onboard` skill, `/onboard`). The same applies when `uv run ap doctor` shows red rows.

## Layout
- `src/autopilot/cli.py`: the `ap` command (init, doctor, discover, add, score, tailor, apply, linkedin, login, tick, run, status, jobs, report, tracker, needs, claims, secret, schedule)
- `src/autopilot/db.py`: SQLite ledger in `data/autopilot.db`; the job status flow is documented at the top
- `src/autopilot/llm.py`: the only place that calls `claude -p` (isolated cwd, no user/project settings, JSON schema output)
- `src/autopilot/discovery/`: career-page scanners (vendored career-ops providers via `scripts/scan_ats.mjs`), JobSpy boards, the SimplifyJobs new-grad list, prefilter and baseline
- `src/autopilot/tailor/`: scoring, bold tailoring with locked fields and a claims ledger, PDF rendering; prompts in `prompts/`
- `src/autopilot/apply/`: form-filling agent: Chrome per worker over CDP, Playwright MCP (`node_modules/.bin/playwright-mcp`), per-ATS guides in `playbooks/`, code-side send and verify
- `src/autopilot/linkedin/`: LinkedIn Easy Apply (the apply agent by default; the vendored GodsScion bot in `vendor/linkedin-applier/` as an option)
- `src/autopilot/watchdog.py`: frees jobs left by a dead apply run and restarts a stalled cycle
- `config/*.example.yaml`, `config/portals.example.yml`: committed templates. Everything else in `config/` and all of `data/` is the user's personal data and git-ignored

## Rules for changes
- Never commit personal data: nothing in `config/` except the examples, nothing in `data/`, no real names, emails,
  phone numbers, addresses or employers in tests, prompts, playbooks or comments. Use Jane Doe / Acme.
- The apply agent never clicks the final send; `apply/verify.py` does, and an unconfirmed click is never retried.
- Locked resume fields (company, title, dates, school, degree, certifications) are enforced in code, not only in prompts.
- Secrets live in macOS Keychain (`ap secret set`). The model never sees site passwords: it types the placeholder
  `SITE_PASSWORD` and the browser tool substitutes the real one.
- No CAPTCHA solving services. Puzzles go to the needs-you queue.
- Vendored code keeps its LICENSE and a NOTICE listing changes. Do not copy from applytwin (PolyForm Strict).
- Tests must not touch the user's live autopilot: no real Keychain writes, no launchctl, and never the worker
  Chrome ports (9310+). Stub `browser.ensure_chrome` / `close_chrome` and `watchdog._kickstart`.

## Tests
`uv run pytest` (no network, no LLM). Real agent against the local mock ATS: `uv run python scripts/e2e_mock.py`.
