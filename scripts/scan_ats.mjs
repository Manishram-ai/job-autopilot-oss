#!/usr/bin/env node
// scan_ats.mjs — company career-page scanner for job-autopilot.
//
// Reads one JSON request (stdin, or --input <file>) and writes JSON Lines to
// stdout. No npm dependencies: it uses Node's built-in fetch through the
// career-ops providers vendored in vendor/career-ops/ (MIT, see NOTICE.md).
// Provider log chatter goes to stderr.
//
// Request:
//   {
//     "mode": "list" | "details",
//     "companies": [ { "name", "careers_url", "api"?, "provider"?, ... } ],   // list mode
//     "jobs": [ { "id", "provider", "url", "board"?, "external_id"?, "entry" } ], // details mode
//     "options": {
//       "concurrency": 10,            // companies (or detail requests) in flight overall
//       "hostConcurrency": { "boards-api.greenhouse.io": 6, ... },   // overrides
//       "cacheDir": "data/cache/http", // HTTP cache (ETag revalidation); omit to disable
//       "cacheTtlMs": 240000,         // keep below the poll interval
//       "companyTimeoutMs": 90000,
//       "deadlineMs": 480000,         // stop starting new companies after this
//       "workdaySinceMs": 1731900000000, // Workday early-stop window (newest-first boards)
//       "detailDelayMs": 250          // pause between detail requests to one host
//     }
//   }
//
// Output lines (one JSON object each):
//   {"type":"job", "portal_index", "provider", "company", "title", "url", "apply_url",
//    "location", "remote", "description", "postedAt", "postedPrecision",
//    "salary_min", "salary_max", "salary_currency", "board", "external_id", ...}
//   {"type":"error", "portal_index", "company", "provider", "error", "status"}
//   {"type":"company", "portal_index", "company", "provider", "count", "ms", "truncated"}
//   {"type":"detail", "id", "description"?, "location"?, "postedAt"?, "postedPrecision"?, "apply_url"?}
//   {"type":"detail_error", "id", "error", "status"}
//   {"type":"summary", ...}

import { readFileSync, realpathSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const VENDOR = path.resolve(HERE, '..', 'vendor', 'career-ops', 'providers');

// Applicant tracking systems, in detect() order.
const ATS_PROVIDER_IDS = [
  'greenhouse', 'lever', 'ashby', 'workday', 'smartrecruiters', 'icims', 'workable',
  'bamboohr', 'recruitee', 'teamtailor', 'breezy', 'personio', 'jazzhr', 'jobvite',
  'paylocity', 'taleo', 'rippling',
];
// Career-site front ends (branded sites, big-tech job search). They list postings, but applying
// happens wherever their link leads (often Workday), so Python sets ats from the link, not from here.
// phenom, ibm and radancy have no host-based detect(): those entries need an explicit `provider:`.
const SITE_PROVIDER_IDS = [
  'eightfold', 'phenom', 'avature', 'successfactors', 'oraclecloud', 'radancy', 'jibeapply',
  'apple', 'amazon', 'google', 'ibm',
];
const PROVIDER_IDS = [...ATS_PROVIDER_IDS, ...SITE_PROVIDER_IDS];

// Providers whose dates only ever name a calendar day.
const DAY_PROVIDERS = new Set([
  'workday', 'jobvite', 'taleo', 'bamboohr', 'icims', 'jazzhr',
  'avature', 'successfactors', 'amazon', 'ibm',
]);

// Several boards are served from one API host. Lever and Ashby throttle full
// sweeps from a single client (career-ops scan-ats-full.mjs notes lever
// unreachable counts doubling at 20 in flight), so these stay low.
const DEFAULT_HOST_CONCURRENCY = {
  'boards-api.greenhouse.io': 6,
  'api.lever.co': 4,
  'api.eu.lever.co': 2,
  'api.ashbyhq.com': 3,
  'jobs.ashbyhq.com': 2,
  'api.smartrecruiters.com': 3,
  'apply.workable.com': 1,
  'recruiting.paylocity.com': 2,
  'ats.rippling.com': 2,
  'app.jobvite.com': 1,
  'jobs.jobvite.com': 1,
  'www.amazon.jobs': 1,
  'jobs.apple.com': 1,
  'www.google.com': 1,
  'www-api.ibm.com': 1,
};
const DEFAULT_PER_HOST = 2;

function out(obj) {
  process.stdout.write(`${JSON.stringify(obj)}\n`);
}

function parseArgs(argv) {
  const args = { input: null };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--input') args.input = argv[++i];
  }
  return args;
}

async function readRequest(args) {
  if (args.input) return JSON.parse(readFileSync(args.input, 'utf8'));
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  return JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
}

// ---------------------------------------------------------------- concurrency

function makeLimiter(limit) {
  let active = 0;
  const queue = [];
  const next = () => {
    if (active >= limit || queue.length === 0) return;
    active++;
    const { fn, resolve, reject } = queue.shift();
    Promise.resolve().then(fn).then(resolve, reject).finally(() => { active--; next(); });
  };
  return (fn) => new Promise((resolve, reject) => { queue.push({ fn, resolve, reject }); next(); });
}

function hostLimiters(overrides = {}) {
  const limits = { ...DEFAULT_HOST_CONCURRENCY, ...overrides };
  const map = new Map();
  return (host) => {
    if (!map.has(host)) map.set(host, makeLimiter(Math.max(1, Number(limits[host]) || DEFAULT_PER_HOST)));
    return map.get(host);
  };
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------------------------------------------------------------- providers

export async function loadProviders() {
  const mods = {};
  for (const id of PROVIDER_IDS) {
    mods[id] = await import(pathToFileURL(path.join(VENDOR, `${id}.mjs`)).href);
  }
  return mods;
}

export function resolveProvider(entry, mods) {
  if (entry.provider) {
    const mod = mods[entry.provider];
    if (!mod) return { error: `unknown provider "${entry.provider}"` };
    let hit = null;
    try { hit = mod.default.detect?.(entry) ?? null; } catch { hit = null; }
    return { id: entry.provider, mod, hit };
  }
  for (const id of PROVIDER_IDS) {
    const mod = mods[id];
    let hit = null;
    try { hit = mod.default.detect?.(entry) ?? null; } catch { hit = null; }
    if (hit) return { id, mod, hit };
  }
  return { error: 'no provider recognises this careers_url (set provider: explicitly)' };
}

function hostOf(url) {
  try { return new URL(url).hostname.toLowerCase(); } catch { return ''; }
}

// ---------------------------------------------------------------- normalisation

function looksLikeMidnight(ms) {
  const d = new Date(ms);
  const utc = d.getUTCHours() === 0 && d.getUTCMinutes() === 0 && d.getUTCSeconds() === 0 && d.getUTCMilliseconds() === 0;
  const local = d.getHours() === 0 && d.getMinutes() === 0 && d.getSeconds() === 0 && d.getMilliseconds() === 0;
  return utc || local;
}

export function precisionOf(providerId, job) {
  if (typeof job.postedAt !== 'number' || !Number.isFinite(job.postedAt)) return 'none';
  if (job.postedPrecision === 'day' || job.postedPrecision === 'exact') return job.postedPrecision;
  if (DAY_PROVIDERS.has(providerId)) return 'day';
  // A bare date parsed by Date.parse lands on a midnight; real publish times
  // essentially never do.
  return looksLikeMidnight(job.postedAt) ? 'day' : 'exact';
}

function precisionOfString(raw) {
  if (typeof raw !== 'string') return 'none';
  return /T\d{2}:\d{2}/.test(raw) ? 'exact' : (/^\d{4}-\d{2}-\d{2}/.test(raw) ? 'day' : 'none');
}

function isRemote(job) {
  const wt = typeof job.workplaceType === 'string' ? job.workplaceType.toLowerCase() : '';
  const loc = String(job.location || '');
  if (/\bremote\b/i.test(loc) || wt === 'remote') return true;
  if (wt === 'onsite' || wt === 'hybrid') return false;
  return null;
}

function applyUrlFor(providerId, job) {
  const url = job.url;
  const ident = job.listingIdentity;
  if (providerId === 'greenhouse' && ident?.board_slug && ident?.posting_id) {
    return `https://job-boards.greenhouse.io/${ident.board_slug}/jobs/${ident.posting_id}`;
  }
  if (providerId === 'lever' && /^https:\/\/jobs\.(eu\.)?lever\.co\//.test(url)) return `${url.replace(/\/+$/, '')}/apply`;
  if (providerId === 'ashby' && /^https:\/\/jobs\.ashbyhq\.com\//.test(url)) return `${url.replace(/\/+$/, '')}/application`;
  return url;
}

function toJobLine(portalIndex, providerId, entry, job) {
  const salary = job.salary && typeof job.salary === 'object' ? job.salary : null;
  const ident = job.listingIdentity || null;
  const postedAt = typeof job.postedAt === 'number' && Number.isFinite(job.postedAt) ? job.postedAt : null;
  return {
    type: 'job',
    portal_index: portalIndex,
    provider: providerId,
    company: job.company || entry.name || '',
    title: String(job.title || '').trim(),
    url: job.url,
    apply_url: applyUrlFor(providerId, job),
    location: job.location || '',
    locations: Array.isArray(job.locations) ? job.locations : undefined,
    remote: isRemote(job),
    description: typeof job.description === 'string' && job.description.trim() ? job.description : null,
    postedAt,
    postedPrecision: precisionOf(providerId, { ...job, postedAt }),
    salary_min: Number.isFinite(salary?.min) ? salary.min : null,
    salary_max: Number.isFinite(salary?.max) ? salary.max : null,
    salary_currency: salary?.currency || null,
    salary_period: salary?.period || null,
    board: ident?.board_slug ?? null,
    external_id: ident?.posting_id ?? job.externalId ?? null,
    requisition_id: job.requisitionId ?? null,
    employment_type: job.employmentType ?? null,
    workplace_type: job.workplaceType ?? null,
  };
}

function truncationOf(jobs) {
  if (!Array.isArray(jobs)) return null;
  if (jobs.truncated) return typeof jobs.truncated === 'object' ? jobs.truncated.reason || 'truncated' : String(jobs.truncated);
  for (const key of Object.keys(jobs)) {
    if (/^[a-z][A-Za-z0-9]*(?:Truncated|Incomplete)$/.test(key)) return `${key}:${jobs[key]}`;
  }
  return null;
}

// ---------------------------------------------------------------- list mode

/** Per-provider additions to the list-mode ctx. */
export function ctxOverrides(providerId, entry) {
  // amazon.jobs pages newest-first but ignores max_pages on the entry; its only page cap is ctx.maxPages.
  if (providerId === 'amazon' && Number.isInteger(entry.max_pages) && entry.max_pages > 0) return { maxPages: entry.max_pages };
  return {};
}

async function runList(req, http, mods) {
  const opts = req.options || {};
  const companies = Array.isArray(req.companies) ? req.companies : [];
  const global = makeLimiter(Math.max(1, Number(opts.concurrency) || 10));
  const forHost = hostLimiters(opts.hostConcurrency || {});
  const timeoutMs = Number(opts.companyTimeoutMs) || 90_000;
  const started = Date.now();
  const deadline = Number(opts.deadlineMs) > 0 ? started + Number(opts.deadlineMs) : Infinity;
  const { withAbortScope } = await import(pathToFileURL(path.join(VENDOR, '_connection-scope.mjs')).href);
  const counts = { companies: companies.length, ok: 0, failed: 0, skipped: 0, jobs: 0 };

  await Promise.all(companies.map((rawEntry, portalIndex) => {
    const entry = { ...rawEntry };
    // Read Greenhouse boards without inline bodies (see vendored greenhouse.mjs).
    if (entry.greenhouse == null || typeof entry.greenhouse !== 'object') entry.greenhouse = {};
    if (entry.greenhouse.listOnly === undefined) entry.greenhouse = { ...entry.greenhouse, listOnly: true };
    const resolved = resolveProvider(entry, mods);
    if (resolved.error) {
      counts.failed++;
      out({ type: 'error', portal_index: portalIndex, company: entry.name, provider: entry.provider || null, error: resolved.error, status: null });
      return null;
    }
    const providerId = resolved.id;
    const host = hostOf(resolved.mod.default.fetchHost?.(entry) || resolved.hit?.url || entry.api || entry.careers_url || '');
    return forHost(host)(() => global(async () => {
      if (Date.now() > deadline) {
        counts.skipped++;
        out({ type: 'error', portal_index: portalIndex, company: entry.name, provider: providerId, error: 'skipped: scan deadline reached', status: null });
        return;
      }
      const t0 = Date.now();
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      const ctx = {
        ...http.makeHttpCtx(),
        // Workday: stop paginating once a page is past this window.
        sinceMs: typeof opts.workdaySinceMs === 'number' ? opts.workdaySinceMs : undefined,
        // No per-posting detail requests during the list pass (Workday
        // multi-location placeholders, Greenhouse fetchDetails): run_discovery
        // asks for details only for new postings that pass the title filter.
        titleWanted: () => false,
      };
      Object.assign(ctx, ctxOverrides(providerId, entry));
      try {
        const work = withAbortScope(controller.signal, () => resolved.mod.default.fetch(entry, ctx));
        const timeout = new Promise((_, reject) => {
          controller.signal.addEventListener('abort', () => reject(Object.assign(new Error(`timed out after ${timeoutMs} ms`), { timedOut: true })), { once: true });
        });
        const jobs = await Promise.race([work, timeout]);
        if (!Array.isArray(jobs)) throw new Error('provider returned a non-array');
        let n = 0;
        for (const job of jobs) {
          if (!job || !job.url || !String(job.title || '').trim()) continue;
          out(toJobLine(portalIndex, providerId, entry, job));
          n++;
        }
        counts.ok++;
        counts.jobs += n;
        out({ type: 'company', portal_index: portalIndex, company: entry.name, provider: providerId, count: n, ms: Date.now() - t0, truncated: truncationOf(jobs) });
      } catch (err) {
        counts.failed++;
        out({ type: 'error', portal_index: portalIndex, company: entry.name, provider: providerId, error: String(err?.message || err).slice(0, 500), status: typeof err?.status === 'number' ? err.status : null, ms: Date.now() - t0 });
      } finally {
        clearTimeout(timer);
      }
    }));
  }));
  return counts;
}

// ---------------------------------------------------------------- details mode

function jsonLdNodes(html) {
  const nodes = [];
  for (const [, raw] of String(html).matchAll(/<script\b[^>]*(?<![\w-])type=["']application\/ld\+json["'][^>]*>([\s\S]*?)<\/script>/gi)) {
    let data;
    try { data = JSON.parse(raw.trim()); } catch { continue; }
    if (Array.isArray(data)) nodes.push(...data);
    else if (Array.isArray(data?.['@graph'])) nodes.push(...data['@graph']);
    else if (data) nodes.push(data);
  }
  return nodes;
}

function jobPostingNode(nodes) {
  for (const n of nodes) {
    const t = n?.['@type'];
    if (t === 'JobPosting' || (Array.isArray(t) && t.includes('JobPosting'))) return n;
  }
  return null;
}

function ldLocation(node) {
  const places = Array.isArray(node?.jobLocation) ? node.jobLocation : (node?.jobLocation ? [node.jobLocation] : []);
  const out = [];
  for (const place of places) {
    const a = place?.address;
    if (!a || typeof a !== 'object') continue;
    const clean = (v) => { const s = String(v ?? '').trim(); return !s || /^unavailable$/i.test(s) ? '' : s; };
    const parts = [clean(a.addressLocality), clean(a.addressRegion), clean(a.addressCountry?.name ?? a.addressCountry)].filter(Boolean);
    if (parts.length) out.push(parts.join(', '));
  }
  if (node?.jobLocationType === 'TELECOMMUTE') out.push('Remote');
  return [...new Set(out)].join(' · ');
}

function fromJsonLd(html, htmlToText) {
  const node = jobPostingNode(jsonLdNodes(html));
  if (!node) return {};
  const res = {};
  if (typeof node.description === 'string' && node.description.trim()) res.description = htmlToText(node.description);
  if (typeof node.datePosted === 'string') {
    const ms = Date.parse(node.datePosted);
    if (Number.isFinite(ms)) { res.postedAt = ms; res.postedPrecision = precisionOfString(node.datePosted.trim()); }
  }
  const loc = ldLocation(node);
  if (loc) res.location = loc;
  return res;
}

function workdayPlaces(info) {
  const places = [];
  if (typeof info?.location === 'string' && info.location.trim()) places.push(info.location.trim());
  for (const extra of Array.isArray(info?.additionalLocations) ? info.additionalLocations : []) {
    if (typeof extra === 'string' && extra.trim()) places.push(extra.trim());
  }
  let loc = [...new Set(places)].join(' · ');
  if (/remote/i.test(String(info?.remoteType || '')) && !/remote/i.test(loc)) loc = loc ? `${loc} · Remote` : 'Remote';
  return loc;
}

async function detailFor(job, http, mods, helpers) {
  const ctx = http.makeHttpCtx();
  const { htmlToText, BROWSER_UA } = helpers;
  const entry = job.entry || {};
  switch (job.provider) {
    case 'greenhouse': {
      if (!job.board || !job.external_id) break;
      const url = `https://boards-api.greenhouse.io/v1/boards/${encodeURIComponent(job.board)}/jobs/${encodeURIComponent(job.external_id)}`;
      const d = await http.fetchJsonWithRetry(ctx, url, { redirect: 'error' });
      const res = {};
      if (typeof d?.content === 'string') res.description = htmlToText(d.content);
      const offices = Array.isArray(d?.offices) ? d.offices.map((o) => String(o?.name || '').trim()).filter(Boolean) : [];
      const base = String(d?.location?.name || '').trim();
      if (offices.length && (!base || /^(hybrid|in[- ]?office|on[- ]?site|distributed|remote|flexible)(;\s*\w+)*$/i.test(base))) {
        res.location = [base, ...[...new Set(offices)].sort()].filter(Boolean).join(' · ');
      }
      if (typeof d?.first_published === 'string') {
        const ms = Date.parse(d.first_published);
        if (Number.isFinite(ms)) { res.postedAt = ms; res.postedPrecision = precisionOfString(d.first_published); }
      }
      return res;
    }
    case 'workday': {
      const ep = mods.workday.resolveEndpoint(entry);
      if (!ep || !job.url.startsWith(`${ep.jobBase}/`)) break;
      const externalPath = job.url.slice(ep.jobBase.length);
      const d = await http.fetchJsonWithRetry(ctx, `${ep.cxsBase}${externalPath}`, {
        redirect: 'error',
        headers: { accept: 'application/json', 'user-agent': BROWSER_UA, 'accept-language': 'en-US,en;q=0.9', referer: `${ep.jobBase}/` },
      }, { retries: 2 });
      const info = d?.jobPostingInfo || {};
      const res = {};
      if (typeof info.jobDescription === 'string') res.description = htmlToText(info.jobDescription);
      const loc = workdayPlaces(info);
      if (loc) res.location = loc;
      const posted = mods.workday.postedAtFromDetail(d);
      if (posted !== undefined) { res.postedAt = posted; res.postedPrecision = precisionOfString(String(info.startDate || '').trim()); }
      if (typeof info.externalUrl === 'string' && /^https:\/\//.test(info.externalUrl)) res.apply_url = info.externalUrl;
      return res;
    }
    case 'smartrecruiters': {
      if (!job.board || !job.external_id) break;
      const url = `https://api.smartrecruiters.com/v1/companies/${encodeURIComponent(job.board)}/postings/${encodeURIComponent(job.external_id)}`;
      const d = await http.fetchJsonWithRetry(ctx, url, { redirect: 'error' });
      const res = {};
      const description = mods.smartrecruiters.extractDescription(d);
      if (description) res.description = description;
      if (typeof d?.applyUrl === 'string' && /^https:\/\//.test(d.applyUrl)) res.apply_url = d.applyUrl;
      return res;
    }
    case 'bamboohr': {
      const d = await http.fetchJsonWithRetry(ctx, `${job.url.replace(/\/+$/, '')}/detail`, { redirect: 'error' });
      const o = d?.result?.jobOpening || {};
      const res = {};
      if (typeof o.description === 'string') res.description = htmlToText(o.description);
      if (typeof o.datePosted === 'string') {
        const ms = Date.parse(o.datePosted);
        if (Number.isFinite(ms)) { res.postedAt = ms; res.postedPrecision = precisionOfString(o.datePosted); }
      }
      return res;
    }
    case 'icims': {
      const sep = job.url.includes('?') ? '&' : '?';
      const html = await http.fetchTextWithRetry(ctx, `${job.url}${sep}in_iframe=1`, {
        redirect: 'error', headers: { 'user-agent': BROWSER_UA, 'accept-language': 'en-US,en;q=0.9' },
      });
      return fromJsonLd(html, htmlToText);
    }
    default:
      break;
  }
  // Generic: the posting page's schema.org JobPosting, when it has one.
  const html = await http.fetchTextWithRetry(ctx, job.url, {
    redirect: 'error', headers: { 'user-agent': BROWSER_UA, 'accept-language': 'en-US,en;q=0.9' },
  });
  return fromJsonLd(html, htmlToText);
}

async function runDetails(req, http, mods) {
  const opts = req.options || {};
  const jobs = Array.isArray(req.jobs) ? req.jobs : [];
  const global = makeLimiter(Math.max(1, Number(opts.concurrency) || 6));
  const forHost = hostLimiters(opts.hostConcurrency || {});
  const delay = Number(opts.detailDelayMs) >= 0 ? Number(opts.detailDelayMs) : 250;
  const { htmlToText } = await import(pathToFileURL(path.join(VENDOR, '_html-to-text.mjs')).href);
  const helpers = { htmlToText, BROWSER_UA: http.BROWSER_LIKE_USER_AGENT };
  const counts = { requested: jobs.length, ok: 0, failed: 0 };
  await Promise.all(jobs.map((job) => forHost(hostOf(job.url))(() => global(async () => {
    try {
      const res = await detailFor(job, http, mods, helpers);
      out({ type: 'detail', id: job.id, ...res });
      counts.ok++;
    } catch (err) {
      counts.failed++;
      out({ type: 'detail_error', id: job.id, error: String(err?.message || err).slice(0, 300), status: typeof err?.status === 'number' ? err.status : null });
    }
    if (delay) await sleep(delay);
  }))));
  return counts;
}

// ---------------------------------------------------------------- main

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const req = await readRequest(args);
  const opts = req.options || {};
  const http = await import(pathToFileURL(path.join(VENDOR, '_http.mjs')).href);
  const cache = await import(pathToFileURL(path.join(VENDOR, '_http-cache.mjs')).href);
  const loaded = await loadProviders();
  const mods = Object.fromEntries(Object.entries(loaded).map(([id, m]) => [id, { ...m, default: m.default }]));
  const started = Date.now();
  const run = async () => (req.mode === 'details' ? runDetails(req, http, mods) : runList(req, http, mods));
  let counts;
  let cacheStats = null;
  const ttlMs = cache.resolveHttpCacheTtlMs(opts.cacheTtlMs ?? process.env.CAREER_OPS_HTTP_CACHE_TTL_MS);
  if (opts.cacheDir && req.mode !== 'details') {
    counts = await cache.withHttpCache({ dir: path.resolve(opts.cacheDir), ttlMs }, async () => {
      const c = await run();
      cacheStats = cache.httpCacheStats();
      return c;
    });
  } else {
    counts = await run();
  }
  out({ type: 'summary', mode: req.mode || 'list', ms: Date.now() - started, cache_ttl_ms: opts.cacheDir ? ttlMs : null, cache: cacheStats, ...counts });
}

function isMainModule() {
  if (!process.argv[1]) return false;
  // Compare real paths: the script may be reached through a symlink (macOS /tmp, a linked checkout).
  try { return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url)); } catch { return false; }
}
const isMain = isMainModule();
if (isMain) {
  main().catch((err) => {
    out({ type: 'fatal', error: String(err?.stack || err).slice(0, 2000) });
    process.exitCode = 1;
  });
}
