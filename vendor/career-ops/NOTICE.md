# Vendored: career-ops providers

Source: https://github.com/career-ops-hq/career-ops, version 1.40.0
(commit 39c123401ac4ce1ba800db74dd9cd8df7b2a183d, 2026-11-18). License: MIT, see `LICENSE` in this
directory (Copyright (c) 2026 Santiago Fernández de Valderrama).

Used by `scripts/scan_ats.mjs`, which imports the provider modules directly. Nothing here is executed
except through that script. No npm packages are needed.

## What was copied

Only the provider modules job-autopilot scans and exactly the files they import (computed from their
`import` statements):

- `providers/`: greenhouse, lever, ashby, workday, smartrecruiters, icims, workable, bamboohr, recruitee,
  teamtailor, breezy, personio, jazzhr, jobvite, paylocity, taleo, rippling
- `providers/` career-site front ends (added 2026-11-18, same commit): eightfold, phenom, avature,
  successfactors, oraclecloud, radancy, jibeapply, apple, amazon, google, ibm. Their imports were already
  vendored (`_http.mjs`, `_html-entities.mjs`, `_html-to-text.mjs`, `_ids.mjs`, `_safe-url.mjs`,
  `lib/board-truncation.mjs`, `lib/parse-date.mjs`); radancy also uses `node:crypto`.
- `providers/` helpers: `_http.mjs`, `_http-cache.mjs`, `_connection-scope.mjs`, `_html-to-text.mjs`,
  `_html-entities.mjs`, `_html-entity-table.mjs`, `_ids.mjs`, `_config-utils.mjs`, `_safe-url.mjs`,
  `_employment-type.mjs`, `_workplace-type.mjs`, `_types.js` (JSDoc type catalog, never imported at runtime)
- `lib/board-truncation.mjs`, `lib/posting-close.mjs`, `lib/parse-date.mjs`
- `user-agent.mjs`

Unchanged files are byte-identical to upstream. The files were read before vendoring: they make HTTP
requests only to the ATS hosts named in each provider, and none of them spawn processes or evaluate code.
The only environment variables read are `CAREER_OPS_HTTP_TIMEOUT_MS`, `CAREER_OPS_CONNECTION_SCOPE` and the
`*_proxy` variables (only to word an error message). The only file writes are in `_http-cache.mjs`, which
stores response bodies in the directory the caller passes (scan_ats.mjs: `data/cache/http`).

## What was changed

Every change is marked in the source with a `job-autopilot` comment.

- `providers/_http.mjs`: removed the imports of `_dns-cache.mjs` (process-wide `dns.lookup` patch),
  `_ip-guard.mjs` (DNS-time SSRF guard), `../url-key.mjs` and the optional `undici` package (trusted proxy
  egress). Requests use Node's built-in `fetch` directly. A reduced guard remains: only http(s) URLs, and
  literal loopback/private/link-local addresses and `localhost` are refused; `redirect: 'error'` is still the
  default. `makeHttpCtx()` no longer exposes `normalizePostingUrl` / `aggregatorPostingId` (no vendored
  provider uses them).
- `providers/_connection-scope.mjs`: the lazy `import('undici')` is gone; `withConnectionScope()` always runs
  on Node's default pool and only carries the per-board abort signal.
- `providers/workday.mjs`: `parsePostedOn()` no longer turns "Posted Today" into `Date.now()` (and "N Days Ago"
  into now minus N×24h). It returns local midnight of the named day, and every Workday job carries
  `postedPrecision: 'day'`. `parsePostedOn` and `resolveEndpoint` are exported (tests, detail URLs).
- `providers/greenhouse.mjs`: new opt-in `greenhouse: { listOnly: true }` on an entry reads the plain job list
  (no `content=true`, no `/offices` lookup). scan_ats.mjs sets it so each poll downloads titles, URLs and dates
  only; descriptions come from one detail request per new, title-matched posting.
- `providers/eightfold.mjs`: optional `eightfold: { sort_by: 'timestamp' }` on an entry adds `sort_by` to the
  v2 and PCSX list URLs (the career site's own newest-first sort), so a poll reads a few pages instead of
  the whole board at 10 rows per page.
- `providers/apple.mjs`: optional `apple: { sort: 'newest' }` sends `sort=newest` instead of `sort=relevance`
  for text queries.
- `providers/ibm.mjs`: optional `ibm: { sort: 'newest' }` sorts the search by `dcdate` descending instead of
  score/pageviews.
- `lib/posting-close.mjs`: trimmed to `closesAtIso()` and its helpers (used by icims.mjs). The scan-history
  readers and their imports of `scan-history-columns.mjs` and `../url-key.mjs` were removed.

## Updating

Copy the same file list from a newer career-ops checkout, re-apply the changes above, and run
`uv run pytest tests/test_discovery*.py`.
