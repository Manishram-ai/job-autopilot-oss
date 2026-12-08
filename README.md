# job-autopilot

A job-search autopilot that runs on your own **Claude Code** or **OpenAI Codex** plan (no API key). It finds postings minutes after they go
up, scores them against your resume, writes a tailored resume and cover letter for the good ones, and fills and
sends the application in its own Chrome.

1. **Discover** fresh postings every few minutes: company career pages (Greenhouse, Lever, Ashby, Workday,
   SmartRecruiters, iCIMS, Workable, BambooHR, Recruitee, Teamtailor, Breezy, Personio, Jobvite, Rippling, Eightfold,
   Phenom, Oracle Cloud, SuccessFactors, ...), LinkedIn / Indeed / ZipRecruiter, and optionally the SimplifyJobs
   new-grad list.
2. **Score** each one against your resume.
3. **Tailor** a one-page resume, cover letter and answers for good matches. Framing is bold, but employers, titles,
   dates, schools and degrees are locked in code, and every new number goes to a claims list you approve.
4. **Apply**: an agent fills the form, creates site accounts where needed (Workday, iCIMS), reads one-time codes from
   your inbox, and the code (not the model) clicks Submit and checks the confirmation page.
5. **Track** everything in a local SQLite ledger and an Excel tracker, with a "needs you" queue for anything it
   can't finish (CAPTCHAs, unknown questions).

> **You are applying under your own name.** Read the dry-run screenshots before you let it send anything, check
> what it writes for you, and respect each site's terms. LinkedIn and Indeed forbid automated applying; both are off
> by default.

## Requirements

- **macOS** or **Windows 10/11** (Windows support is new: please open an issue if something breaks).
- Google Chrome, Node 20+ and [uv](https://docs.astral.sh/uv/).
- One AI engine, signed in to a plan with enough usage:
  - [Claude Code](https://claude.com/claude-code) on a Claude Pro / Max plan (`claude auth login`). On Windows it also
    needs Git for Windows.
  - [OpenAI Codex CLI](https://github.com/openai/codex) on a ChatGPT plan (`npm install -g @openai/codex`, then
    `codex login`). Tested with Codex 0.147.

A form takes the agent 3 to 25 minutes; expect a few dozen applications a day before your plan's limit pauses it.

| | macOS | Windows (PowerShell) |
|---|---|---|
| Chrome | google.com/chrome | `winget install Google.Chrome` |
| Node | `brew install node` | `winget install OpenJS.NodeJS.LTS` |
| uv | `brew install uv` | `winget install astral-sh.uv` |
| Git | preinstalled | `winget install Git.Git` |
| Secrets stored in | Keychain | Windows Credential Manager |
| Background runs via | launchd | Task Scheduler (`\job-autopilot\` tasks, no console window) |

## Set up with an agent (recommended)

```bash
git clone https://github.com/Manishram-ai/job-autopilot-oss.git
cd job-autopilot-oss
claude        # or: codex
```

Then say **"set me up"** (or run `/onboard` in Claude Code, `$onboard` in Codex). The agent installs dependencies, imports your resume, asks you about
your contact details, work authorization, the roles you want and your answers to common questions, writes your
`config/` files, has you store your passwords in Keychain yourself, runs the checks and does one dry-run
application with you. Auto-apply stays off until you turn it on.

The steps live in one file, [.agents/skills/onboard/SKILL.md](.agents/skills/onboard/SKILL.md), which Codex reads
directly and Claude Code reaches through `.claude/skills/onboard/`. Other agents (Cursor, ...) find it through
[AGENTS.md](AGENTS.md). The agent that runs the setup and the engine that runs the autopilot are separate choices.

## Set up by hand

```bash
uv sync
npm install
claude auth login                       # or: codex login
uv run ap init --engine claude --resume ~/path/to/your-resume.pdf     # or --engine codex
```

Then edit:

| File | What |
|---|---|
| `config/profile.yaml` | contact details, work authorization, salary, EEO answers (default Decline), IMAP account |
| `config/resume.yaml` | your master resume (check the import: tailoring never changes companies, titles or dates) |
| `config/search.yaml` | AI engine (`llm.engine`), titles, locations, freshness window, score threshold, daily caps, channels |
| `config/answers.yaml` | your answers to common application questions |
| `config/portals.yml` | the company career pages to scan |

Secrets go to macOS Keychain or Windows Credential Manager, never to files:

```bash
uv run ap secret set imap-password        # e.g. a Gmail App Password, for one-time codes (read-only)
uv run ap secret set telegram-bot-token   # optional, for phone alerts
uv run ap doctor                          # check everything
```

## Running it

Step by step (good for the first days):

```bash
uv run ap discover                     # scan, keep postings newer than max_age_minutes
uv run ap jobs                         # what it found
uv run ap score                        # Claude scores candidates
uv run ap tailor                       # resume + cover letter for matches -> data/out/<job id>/
uv run ap apply --job 42 --dry-run     # fill one form, don't send; screenshot in data/runs/
uv run ap apply --job 42 --submit      # send it
uv run ap add <posting url>            # one posting you picked: score, tailor and apply now
uv run ap add-list links.txt           # many links (one per line): score them; matches join the queue
```

In the background (every few minutes, while the computer is awake and you are signed in):

```bash
uv run ap schedule install
uv run ap status
uv run ap needs list
uv run ap report
uv run ap schedule uninstall
```

Auto-apply is **off** until you set `apply.enabled: true` in `config/search.yaml`, and stays in **dry run** (fills,
never sends) until you set `apply.dry_run: false`.

## Where your data lives

- `config/` (except the `*.example.*` templates) and `data/` are git-ignored: your profile, resume, answers, the
  ledger, tailored documents and screenshots never leave your machine through git.
- Passwords and tokens are in macOS Keychain under `job-autopilot` / `job-autopilot-secret`, or in Windows
  Credential Manager as `job-autopilot:<name>` / `job-autopilot-secret:<name>`.
- Your resume and job descriptions are sent to Anthropic or OpenAI through your own Claude Code or Codex CLI; your
  answers are typed into employer sites. Nothing else is sent anywhere.

## Safety and limits

- **Never sends twice**: a submit the page doesn't confirm becomes `unconfirmed` and is never retried automatically.
  Same company and same title is skipped for 30 days across sources.
- **Accounts**: Workday, iCIMS, Taleo and other sites that need one get an account with your email and one strong
  random password shared by all of them, stored in Keychain / Credential Manager (see it with
  `uv run ap secret show-site-password`). The agent types the placeholder `SITE_PASSWORD`; the browser tool
  substitutes the real one, so the model never sees it. Creating an account accepts that employer's site terms on your behalf
  (`apply.create_accounts: false` to stop that).
- **Redirects**: tracking links (Appcast, Indeed) and branded career sites are followed to the real applicant
  system, so the right site guide is used.
- **No CAPTCHA solving**: puzzles go to `ap needs list`, and `ap needs open <id>` shows you the page to solve.
- **Prompt injection**: the agent only has browser tools plus a few helper tools (read-only email, account
  bookkeeping, answer log). It cannot run commands, read files beyond the upload folder, or send email. On Codex the
  same holds: shell, web search, file edits and every other built-in tool are switched off, the sandbox is
  read-only, and `--strict-config` makes a call fail rather than run with a setting a newer Codex no longer knows.

## Honesty and safety options

Off unless noted, so the defaults behave as described above. [config/cautious.example.yaml](config/cautious.example.yaml)
collects suggested settings for your first week.

- **`tailoring.mode: balanced`** (default `bold`). Same structure and keyword matching, but numbers stay exactly as
  in your master resume or approved claims (no rounding, converting or estimating), team work says what you did, and
  only skills your resume shows are added. The reviewer pass removes anything beyond that.
- **`tailoring.hold_unapproved_claims: true`**. A job whose documents contain a number you have not approved waits
  as `awaiting_claims` instead of being sent. After `ap claims review` (or editing `config/claims.yaml`; every cycle
  re-checks): all numbers approved, it goes back to the queue; a number rejected or reworded, it is tailored again.
  `ap add --dry-run` doesn't wait, since a dry run sends nothing. Turning the option off releases waiting jobs.
- **`apply.restrict_email_senders`** (default **on**). The agent's email tool reads verification mail only from this
  job's applicant system, the site the form is on and the employer's own domain (its exact name, e.g. acmecorp.com
  for Acme Corp). Never from job boards, webmail or other applicant systems: several of those are also the HR and
  payroll portals you sign in to at work, so a hostile page can't make the agent fetch their codes. Add domains with
  `apply.email_allowed_senders`; `false` reads any sender. The code-side Greenhouse code reader is not affected.
- **`work_authorization.requires_sponsorship_future: ask`** (in `config/profile.yaml`). For answers that depend on
  the wording (for example F-1 OPT with the STEM extension): sponsorship questions are never answered automatically
  and come to your needs-you list, and a posting's "no sponsorship" line is not a scoring dealbreaker. Needs the
  default `apply.linkedin_engine: agent`: the `bot` engine answers visa questions itself, so it refuses to run.
- **`ap add-list FILE`**. Adds and scores many postings you picked (one link per line, `#` for comments), for example
  "Job Posting" links copied from HiringCafe or Simplify. Matches are tailored by the next cycle (or now with
  `--tailor`); nothing is applied by the command itself.

## Known gaps

- **Some applicant systems are better tested than others.** Greenhouse, Ashby, LinkedIn Easy Apply and many custom
  career sites have the most confirmed submissions. Workday works but often stops at account or bot checks. The
  guides for Workable, iCIMS, BambooHR, JazzHR, Lever, Rippling and Indeed have not yet produced a confirmed
  submission: keep those in dry run and read the screenshots in `data/runs/`.
- **Workday career pages aren't scanned directly**: most Workday tenants answer scripted requests with a Cloudflare
  bot check. Workday jobs still arrive through LinkedIn, Indeed and company lists, and are applied to on Workday.
- **LinkedIn jobs without Easy Apply** stay on LinkedIn unless `discovery.linkedin_job_pages` is on (rate limited).
- The optional `bot` LinkedIn engine uploads your base resume; the default `agent` engine uploads the tailored one.
- **Codex** is newer here than Claude Code. On Codex 0.147 the form-filling agent passed the fake-job-site tests
  (fill a Greenhouse-style form; get rejected, resume the session, fix the field and send), but most real-site
  experience is on Claude. Codex has no `--append-system-prompt`, so the instructions are sent at
  the top of the prompt.
- **Windows** is tested by simulating it on macOS, not yet on a real Windows machine. Start with `ap doctor`, a dry
  run and `ap schedule install`, and report what breaks. The `bot` LinkedIn engine is untested on Windows.

## Tests

```bash
uv run pytest                              # offline: no network, no LLM
uv run python scripts/e2e_mock.py          # the real agent on a local fake job site (uses your plan)
```

## Contributors

- [@yeonselily](https://github.com/yeonselily): the honesty and safety options above
  ([#1](https://github.com/Manishram-ai/job-autopilot-oss/pull/1)).

## Credits

Built on career-ops (career-page scanners, scoring ideas), JobSpy (job boards), AIHawk (per-site form guides,
send-and-verify design), jobpilot, Resume-Matcher and ai-job-search (tailoring prompts), GodsScion's Auto Job
Applier (LinkedIn Easy Apply) and the SimplifyJobs New-Grad-Positions list. Licenses and changes are in each
`vendor/*/NOTICE.md`, `playbooks/NOTICE.md` and `prompts/NOTICE.md`.

## License

MIT, see [LICENSE](LICENSE). Vendored code keeps its own license.
