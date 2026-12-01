# Playbooks

Per-ATS guides the apply agent reads before filling a form. `menus.md` is included for every form.

## Origin

These files are copied unchanged from AIHawk (feder-cr/Jobs_Applier_AI_Agent, MIT, see `LICENSE-AIHawk`,
commit in `.aihawk-commit`):

ashby, bamboohr, breezy, greenhouse, icims, jazzhr, lever, menus, paylocity, personio, recruitee,
smartrecruiters, teamtailor, workable, workday

AIHawk's tests behind them are summarized in its `docs/sites.md`: Greenhouse, Lever and Ashby were confirmed
sends; SmartRecruiters, Workable and Personio hit bot challenges; Workday account creation ran once and its
email-verification step was never seen with real mail.

Written for this project (untested, best effort): `generic.md`, `indeed.md`, `jobvite.md`, `rippling.md`,
`taleo.md`.

## Vocabulary mapping

The AIHawk guides were written for AIHawk's own browser tools. The apply system prompt
(`src/autopilot/apply/prompt.py`) maps their terms:

| Guide says | Here |
|---|---|
| call `finish_form` with status ready | finish with JSON `status: "ready"` and the submit selector |
| call `finish_form` with status blocked | finish with JSON `status: "needs_user"` (or `"job_closed"`) |
| `account_password` from the answers | type the literal text `SITE_PASSWORD` (Playwright MCP swaps in the real password) |
| `browser_read_html` | `browser_snapshot`, or `browser_evaluate` returning `outerHTML` |
| `browser_click_at` | `browser_mouse_click_xy` |
| `browser_upload_files` with a selector | click that control, then `browser_file_upload` with the file path |
| read the mailbox / webmail | call the `wait_for_email` tool (IMAP, read-only) |
| test-application.pdf | the resume file name given in the prompt |

To update from upstream, re-copy the files and re-check the mapping table.

## Local changes

- 2026-11-20: bamboohr, jazzhr, lever, workable and indeed: upstream told the agent to tick reCAPTCHA, hCaptcha and
  Cloudflare boxes itself. Replaced with: never touch any captcha or bot check, hand it to the person with
  request_human_help. The autopilot does not solve or click captchas.
