---
name: onboard
description: First-time setup of job-autopilot for a new user. Installs dependencies, imports their resume, interviews them to fill config/*.yaml, has them store their own secrets, runs the checks and a safe first run. Use when config/profile.yaml does not exist (a fresh clone), when the user says "set me up", "onboard me", "get started" or "how do I use this", or when `ap doctor` shows red rows.
---

# Onboard a new user

You are setting up job-autopilot for the person in front of you. By the end they have their own config, their
secrets in Keychain or Windows Credential Manager, a passing `ap doctor`, and one dry-run application they have
looked at. Auto-apply stays off.

This file is shared by Claude Code (`/onboard`) and Codex (`$onboard`). If you are Codex: your sandbox blocks
network access for commands, so the install steps (`uv sync`, `npm install`) need the user's approval, or they can
run them in their own terminal.

## Ground rules

- **Their data stays on this machine.** Everything you write goes to `config/*.yaml` (git-ignored) or `data/`
  (git-ignored). Never commit those, never paste their contents into issues, PRs or web forms.
- **Never handle secrets.** Passwords and tokens (IMAP app password, Telegram token) are typed by the user into
  `uv run ap secret set <name>` in their own terminal. Never ask for a secret in chat and never pass one on a
  command line. If they paste one into chat anyway, tell them to revoke it and make a new one.
- **Never turn on live applying yourself.** `apply.enabled` and `apply.dry_run: false` change only when the user
  says so in plain words, after the dry run in step 9.
- **The resume is the truth.** Employers, titles, dates, schools, degrees and certifications in
  `config/resume.yaml` are locked: tailoring never changes them. Get them right with the user now.
- **Ask in small batches** (3 to 6 questions), prefill what you already know (the resume gives name, email,
  phone, city, links), and show what you wrote after each batch.
- **Resumable.** Start with step 0 and skip any step that is already done.

## 0. Where are we?

Run `uv run ap doctor` (if `uv` or `.venv` is missing, go to step 1). Commands are the same on macOS and Windows;
on Windows, paths use backslashes (`data\out\<id>\`). Each red row maps to a step below. If every
row is green, ask the user what they want to change and jump to that step.

## 1. Prerequisites

job-autopilot runs on **macOS** (secrets in Keychain, schedule in launchd) and **Windows 10/11** (secrets in
Windows Credential Manager, schedule in Task Scheduler). On Linux, stop and say it isn't supported yet. Windows
support is new: tell Windows users to report anything that breaks.

Check each and tell the user what is missing:

| Need | Check | macOS | Windows (PowerShell) |
|---|---|---|---|
| Google Chrome | `ap doctor` row "Google Chrome" | google.com/chrome | `winget install Google.Chrome` |
| Node 20+ | `node --version` | `brew install node` | `winget install OpenJS.NodeJS.LTS` |
| uv | `uv --version` | `brew install uv` | `winget install astral-sh.uv` |
| Git (Windows: Claude Code needs Git Bash) | `git --version` | (preinstalled) | `winget install Git.Git` |
| The AI engine's CLI, signed in | see below | | |

After a `winget install`, Windows needs a new terminal before the command is found.

**The AI engine.** The autopilot's own AI work (resume import, scoring, tailoring, filling forms) runs on the
user's own plan through a CLI, never an API key. Ask which plan they have; this is separate from which agent is
running this setup:

| Engine | Plan | Install | Sign in | `llm.engine` |
|---|---|---|---|---|
| Claude Code | Claude Pro / Max | claude.com/claude-code | `claude auth login` | `claude` |
| Codex | ChatGPT Plus / Pro / Business | `npm install -g @openai/codex` | `codex login` | `codex` |

Signing in is the user's step (it opens a browser). Tell them each application uses some of their plan's usage and
that the autopilot pauses when the limit is reached. Codex on Windows is the least tested combination.

## 2. Install

```bash
uv sync
npm install
```

## 3. Resume

Ask for the path to their current resume (PDF, DOCX, Markdown or text). Then:

```bash
uv run ap init --engine claude --resume /path/to/their/resume.pdf     # or --engine codex
```

This creates every `config/*.yaml` from the templates, sets `llm.engine` in `config/search.yaml`, and converts the
resume with that engine into `config/resume.yaml`. Read the result back to them as a short list: each job (company, title, dates), each school
(degree, dates), certifications. Ask them to confirm or correct each one, and fix `config/resume.yaml` directly.
Also ask whether there is anything true that the resume leaves out (projects, skills, publications): the master
resume should hold everything they might want on any version, since tailoring only picks from it.

No resume file? Run `uv run ap init --engine <claude|codex>` and build `config/resume.yaml` with them from `config/resume.example.yaml`.

## 4. Profile: `config/profile.yaml`

Everything the apply agent types into a form comes from here, `config/answers.yaml` or the tailored documents.
Batches:

1. **Contact**: confirm name (legal first/last plus a preferred name), email, phone, street address, city, state,
   postal code, country, LinkedIn, GitHub, portfolio. Prefill from the resume.
2. **Work authorization**, for the country they apply in: authorized to work, needs sponsorship now, needs it in
   the future, citizenship and visa status (free text, optional). If the honest answer about future sponsorship
   depends on the wording (F-1 OPT / STEM OPT, for example), set `requires_sponsorship_future: ask`: those
   questions then come to them instead of being answered (keep `apply.linkedin_engine: agent`).
3. **Preferences**: desired salary (empty makes the agent skip optional salary fields and send required ones to
   the needs-you queue), notice period, earliest start, willing to relocate, travel percent, work modes.
4. **Voluntary self-identification (EEO)**: explain that these questions are voluntary and that every answer
   defaults to `Decline`. Change an answer only if the user gives one.
5. **Experience**: `experience_years`, their own count of total experience (forms and scoring use it, not the sum
   of resume dates).
6. **Email for codes**: many sites email a one-time code before you can submit. With IMAP set, the autopilot reads
   the code itself (read-only; it never sends mail). Fill `accounts.email` (the email used for site accounts) and
   `email_imap.host` / `email_imap.user`. For Gmail: host `imap.gmail.com`, and the password is an App Password
   (needs 2-Step Verification; create one at myaccount.google.com/apppasswords). The user stores it in step 7.
   Leave `email_imap.user` empty to skip: code prompts then go to the needs-you queue.
7. **Writing sample** (optional): a few paragraphs they wrote, saved to `config/writing_sample.md`, so cover letters
   sound like them.

## 5. What to look for: `config/search.yaml`

1. **Titles**: the roles they want (`search.titles`, used for job-board searches). Derive `title_include`
   (lowercase regexes a title must match) and `title_exclude` (seniority or roles to skip, e.g. `\bintern\b`,
   `\bprincipal\b`, `\bmanager\b`). Show them the lists.
2. **Locations**: `search.locations` and `remote_ok`.
3. **Freshness**: `max_age_minutes` (default 60: only postings from the last hour, to be an early applicant).
4. **Companies to skip**: `company_exclude`. Always ask about their current employer.
5. **Bar**: `scoring.min_score` (0-100, default 70). New grad or entry level? Then set
   `discovery.simplify.enabled: true` (a public list of new-grad roles) and consider `scoring.min_score_new_grad`.
6. **Honesty**: `tailoring.mode` is `bold` (numbers may be rounded or estimated, team wins claimed) or `balanced`
   (numbers exactly as in their resume, honest credit). Ask which they want. Offer
   `tailoring.hold_unapproved_claims: true` so nothing with a number they haven't approved is sent.
   `config/cautious.example.yaml` has suggested first-week settings.
7. **Volume**: `apply.daily_cap` (default 30 a day, 2 per company) and `apply.workers` (parallel browsers, 1 to
   start).
8. **Site accounts**: Workday, iCIMS and Taleo need an account per employer. With `apply.create_accounts: true` the
   agent creates them with their email and one random password kept in Keychain / Credential Manager, which accepts
   each employer's site terms on their behalf. They can see that password with `uv run ap secret show-site-password`
   (never run it yourself). Ask whether they agree; if not, set it to `false` (those jobs go to the needs-you queue).
9. **LinkedIn and Indeed**: both forbid automated applying and can restrict the account, so
   `apply.channels.linkedin` and `apply.channels.indeed` start off. Jobs found there that link to a company site are
   still applied to on that site. Turn them on only if the user accepts that risk; LinkedIn then needs
   `uv run ap login --linkedin` once.
10. **Notifications** (optional): an ntfy.sh topic (`notify.ntfy_topic`, something unguessable) or Telegram
   (`notify.telegram_chat_id`, token stored in step 7).

## 6. Answers and companies

- **`config/answers.yaml`**: go through the starter answers with them and add their own for questions they expect
  (years with a tool, how they heard about the role, clearances). `GENERATE` means the agent writes a short
  company-specific answer. `never_answer` lists topics the agent leaves to them.
- **`config/portals.yml`**: the company career pages scanned every few minutes. It starts with a long list of tech
  employers. Ask whether to keep it, trim it (by industry or size), or add companies they care about. The file's
  header shows the URL shape for each applicant system. One posting they found themselves can be added any time
  with `uv run ap add <url>`.

## 7. Secrets (the user types these)

They go to macOS Keychain or Windows Credential Manager. Ask the user to run these in their own terminal, not
through you:

```bash
uv run ap secret set imap-password         # only if email_imap.user is set
uv run ap secret set telegram-bot-token    # only for Telegram alerts
```

## 8. Checks

```bash
uv run ap doctor      # every row green
uv run pytest -q      # offline: no network, no AI calls
```

Optional, a few minutes of their plan's usage: `uv run python scripts/e2e_mock.py --dry-run` runs the real
form-filling agent against a local fake job site, with the example profile.

## 9. A safe first run

```bash
uv run ap discover                      # find fresh postings
uv run ap jobs                          # what it found
uv run ap score --limit 5               # the AI engine scores five against the resume
uv run ap tailor --job <id>             # resume + cover letter in data/out/<id>/
uv run ap apply --job <id> --dry-run    # fills the form, never sends; screenshot in data/runs/
```

Open the tailored PDF and the dry-run screenshot with them. Fix anything wrong in `config/` and repeat.
If they would rather start from a posting they picked: `uv run ap add <url> --dry-run`.

## 10. Going live (only on their word)

Explain the switches in `config/search.yaml`, then change them only if they ask:

1. `apply.enabled: true` with `apply.dry_run: true`: the autopilot fills forms in the background but never sends.
   A day of this is a good check.
2. `apply.dry_run: false`: it sends. A send the page does not confirm becomes `unconfirmed` and is never retried.
3. `uv run ap schedule install`: runs every few minutes with launchd on macOS or Task Scheduler on Windows (tasks
   under `\job-autopilot\`, no console window; logs in `data/logs/`). `uv run ap schedule uninstall` stops it.
   The computer has to be awake and signed in for runs to happen.

Day to day: `uv run ap status`, `uv run ap needs list` (CAPTCHAs, unknown questions, logins), `uv run ap report`,
`uv run ap claims review` (numbers the tailoring step wants to use).

## Finish

Summarize in a few lines: what is configured, what is off (and how to turn it on), and the three commands they
will use most. Remind them that `config/` and `data/` hold their personal data and stay out of git.
