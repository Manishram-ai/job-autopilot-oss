# Attributions

The prompts in this directory, `templates/resume.html.j2` and parts of
`src/autopilot/tailor/` adapt ideas and some wording from the projects below. Each is used under
its license; the license notices are reproduced here as those licenses require. The text was
rewritten for this project (bold tailoring mode, locked facts and claims enforced in code), so
no file is a verbatim copy.

## JobPilot (suxrobGM/jobpilot), MIT License

Copyright (c) 2026 Sukhrob Ilyosbekov

Adapted from:
- `plugin/skills/humanizer/SKILL.md` (itself derived from blader/humanizer, MIT, based on
  Wikipedia's "Signs of AI writing"): the banned-word list, AI-tell patterns, plain-ASCII rule and
  final-pass checklist in `_style_rules.md` and `cover_letter.md`.
- `plugin/skills/cover-letter/SKILL.md`: the 150-250 word letter shape (lead, proof, close), and
  comparing against the last five letters so first/last sentences and leads don't repeat
  (`<recent_letters>` in `cover_letter.md`, `_recent_letters()` in `pipeline.py`).
- `plugin/skills/tailor-resume/SKILL.md`: stock-phrase list and "concrete nouns stay concrete".
- `apps/api/src/modules/resume/tailoring/guards.ts` and `facts.ts`: deterministic post-generation
  guards, number extraction with and without units, stock-phrase detection
  (`guards.py`, `claims.py`, `text.py`).

## Resume-Matcher (srbhr/Resume-Matcher), Apache License 2.0

Copyright Saurabh Rai and contributors. Licensed under the Apache License, Version 2.0
(http://www.apache.org/licenses/LICENSE-2.0). Changes: ideas re-expressed for a different
policy; no source file is redistributed.

Adapted from `apps/backend/app/prompts/templates.py`: the "full" and "heavy" edit-intensity
levels (rewrite every bullet with a strong verb and the result first, rewrite the summary as a
positioning statement, reorder bullets by relevance, copy dates exactly, no em dashes) in
`tailor_draft.md`, and the cover letter prompt's "reframe real work in the job's terminology" and
"no invented company facts" rules in `cover_letter.md`.

## career-ops (career-ops-hq/career-ops), MIT License

Copyright (c) 2026 Santiago Fernandez de Valderrama

Adapted from:
- `modes/oferta.md` Block B: fill requirement, JD signal and importance from the posting before
  reading the CV, then map evidence; importance bands; "missing data is not a negative"
  (`score.md`, `schemas.SCORE` field order).
- `modes/pdf.md` ATS rules: single column, standard headings, no text in images, no letter-spacing
  or small caps on headings, ligatures off, keywords in summary / first bullets / skills
  (`templates/resume.html.j2`, `tailor_draft.md`).
- `templates/cv-template.jake.html` (an HTML port of "Jake's Resume"): the two-row role header
  layout of `templates/resume.html.j2`.
- `modes/cover.md` and `modes/_writing.md`: mirror the posting's vocabulary, not its structure;
  voice calibration from a writing sample (style only, never content).

## ai-job-search (ai-job-search-dev/ai-job-search), MIT License

Copyright (c) 2026 Mads Lorentzen

Adapted from `.claude/agents/application-reviewer.md` (a hiring-manager reviewer that returns
concrete `old`/`new` edits instead of rewriting) and
`.claude/skills/job-application-assistant/03-writing-style.md` (the "interview backtrack test")
in `tailor_review.md` and `tailor_draft.md`.

## MIT License text (applies to the MIT-licensed sources above)

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and
associated documentation files (the "Software"), to deal in the Software without restriction,
including without limitation the rights to use, copy, modify, merge, publish, distribute,
sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or
substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT
NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM,
DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT
OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

## Not used

Nothing was taken from OjasMishra32/applytwin (PolyForm Strict License, which forbids reuse).
