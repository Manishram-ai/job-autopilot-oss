# Prompts

System prompts for the scoring and tailoring layer (`src/autopilot/tailor/`). Each file is a Jinja2
template passed to `claude -p` with `--append-system-prompt`; the user message is built in code
from tagged data blocks (`<job>`, `<resume>`, `<master_resume>`, `<approved_claims>` ...). Every call
runs with no tools and a JSON schema (`src/autopilot/tailor/schemas.py`), so the answer is
structured output, never free text.

The job posting is always treated as untrusted data: every prompt tells the model to ignore
instructions found inside it.

None of these prompts have been run against the real CLI yet (it wasn't signed in when they
were written). After the first real runs, read `data/logs/llm/*.json` and `data/out/<job>/analysis.json`
and tune.

| File | Call | Model setting | Output schema |
| --- | --- | --- | --- |
| `score.md` | `ap score`, one call per candidate job | `scoring.model` | `SCORE` |
| `tailor_draft.md` | `ap tailor` step 1 (and the single retry) | `tailoring.model` | `DRAFT` |
| `tailor_review.md` | `ap tailor` step 2 (if `tailoring.review`) | `tailoring.model` | `REVIEW` |
| `cover_letter.md` | `ap tailor` step 3 (if `tailoring.cover_letter`) | `tailoring.model` | `COVER` |
| `import_resume.md` | `ap init --resume FILE` | `tailoring.model` | `IMPORT` |
| `_style_rules.md` | included by the draft, review and cover prompts | | |

## score.md

Screens one posting. Input: the job (title, company, location, salary, posting trimmed to ~7k
characters with EEO/benefits boilerplate dropped first), `<candidate_facts>` (years of experience
computed from resume dates, location, work modes, relocation, sponsorship from
`config/profile.yaml`) and a compact text resume.

Method: the requirements table is filled from the posting **before** the resume is read
(requirement, verbatim JD signal, importance), then evidence and verdict; the schema's field order
enforces this. Dealbreakers (sponsorship, citizenship, clearance, location, seniority,
years of experience, other) are only `hard` when the posting states them and the candidate facts
confirm the conflict. Score 0-100 with a rubric; one-line rationale.

Code then decides: `matched` if `score >= scoring.min_score` and no hard dealbreaker, else
`low_score`. A sponsorship dealbreaker never blocks a candidate whose profile says they don't need
sponsorship.

## tailor_draft.md

Bold-mode tailoring. Input: job (posting ~8k chars), the requirements table from scoring,
approved / pending / rejected claims, the full master resume as JSON. Encourages strong verbs,
impact-first bullets, a fair share of team wins, senior positioning, exact JD keywords for skills
the candidate has used (or closely adjacent ones), and rounded or estimated numbers that pass the
"interview backtrack test". Lists the locked facts (code enforces them anyway). Returns the
tailored resume, JD keywords, a `cut_order` (bullets to drop first if the page overflows),
3-5 highlights and draft `why_company` / `pitch` answers (used when the cover letter is off).

On retry the user message adds `<previous_attempt_problems>` listing the locked-fact violations
that code could not repair.

## tailor_review.md

A hiring-manager pass over the draft. Input: job, requirements, approved and rejected claims,
`<style_flags>` (stock phrases the code detected), master and tailored resume JSON. Returns up to 12
`{old, new, reason}` edits (or `approved: true`). It is told not to soften bold framing, only to
fix what fails the interview backtrack test, surface buried critical requirements, and clean up AI
tells. Code applies edits to the headline, summary, bullets and skill items only, so an edit can
never touch a locked field.

## cover_letter.md

One call for the cover letter (150-250 word body), `why_company` (2-3 sentences), `pitch`
(1-2 sentences) and `lead` (what the letter led with). Input: job, the final tailored resume as
text, approved and rejected claims, `<recent_letters>` (lead, first and last sentence of the last
five letters, so shapes don't repeat), and `<writing_sample>` when
`profile.documents.writing_sample` points to an existing file (voice only, never content).

## import_resume.md

Converts extracted resume text into the `config/resume.yaml` schema, verbatim: no rewording,
dates as `YYYY-MM` / `present`, skills grouped as on the resume.

## _style_rules.md

Shared humanizer rules: plain words, a banned-word list, no "not X but Y" contrasts, tie-backs,
closers or reflexive groups of three, varied verbs, plain ASCII punctuation (no em dashes). Code
also applies safe swaps (spearheaded -> led, leveraged -> used, utilize -> use) and ASCII
punctuation after every call, and passes any remaining stock phrases to the reviewer.

Sources and licenses: see `NOTICE.md`.
