"""`ap add <url>`: read one posting you picked by hand and put it in the ledger.

Known hosts are read through their public JSON (Workday CXS, Ashby, Greenhouse, Lever). Anything else is rendered
in the autopilot's hidden Chrome; if the page embeds an Ashby, Greenhouse or Lever form, that form's posting is used.
"""

from __future__ import annotations

import html
import json
import re
import urllib.parse
import urllib.request
from typing import Any

from ..ats import detect_ats

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) job-autopilot"


def _get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def html_to_text(s: str) -> str:
    s = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>|</div>", "\n", s or "")
    s = re.sub(r"(?i)<li[^>]*>", "- ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", s)).strip()


def _workday(url: str) -> dict | None:
    u = urllib.parse.urlsplit(url)
    if "myworkdaysite.com" in u.netloc:  # wd5.myworkdaysite.com/[xx-XX/]recruiting/<tenant>/<site>/job/...
        m = re.match(r"(?:/[a-z]{2}-[A-Z]{2})?/recruiting/([^/]+)/([^/]+)/job/(.+)", u.path)
        if not m:
            return None
        tenant, site, rest = m.groups()
    elif "myworkdayjobs.com" in u.netloc:  # <tenant>.wdN.myworkdayjobs.com/[xx-XX/]<site>/job/...
        m = re.match(r"(?:/[a-z]{2}-[A-Z]{2})?/([^/]+)/job/(.+)", u.path)
        if not m:
            return None
        tenant, (site, rest) = u.netloc.split(".")[0], m.groups()
    else:
        return None
    d = _get_json(f"https://{u.netloc}/wday/cxs/{tenant}/{site}/job/{rest}")
    i = d["jobPostingInfo"]
    org = re.sub(r"^[A-Z]*\d+\s+", "", (d.get("hiringOrganization") or {}).get("name") or tenant)
    return {
        "url": i.get("externalUrl") or url, "apply_url": i.get("externalUrl") or url, "ats": "workday",
        "company": org, "title": i["title"], "location": i.get("location"),
        "remote": "remote" in (i.get("remoteType") or "").lower() or None,
        "description": html_to_text(i.get("jobDescription", "")),
        "raw_json": {k: v for k, v in i.items() if k != "jobDescription"},
    }


def _ashby(url: str) -> dict | None:
    m = re.search(r"jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})", url)
    if not m:
        return None
    org, jid = urllib.parse.unquote(m.group(1)), m.group(2)
    d = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(org)}?includeCompensation=true")
    j = next((j for j in d.get("jobs", []) if j["id"] == jid), None)
    if j is None:
        raise LookupError(f"Ashby board {org!r} has no open posting {jid} (it may be closed)")
    return {
        "url": j.get("jobUrl") or url, "apply_url": j.get("applyUrl") or url, "ats": "ashby",
        "company": org, "title": j["title"], "location": j.get("location"), "remote": j.get("isRemote"),
        "description": j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml", "")),
        "raw_json": {k: v for k, v in j.items() if not k.startswith("description")},
    }


def _greenhouse(url: str) -> dict | None:
    m = re.search(r"(?:job-boards|boards)\.greenhouse\.io/(?:embed/job_app\?for=)?([^/?#&]+)/jobs/(\d+)", url) \
        or re.search(r"greenhouse\.io/embed/job_app\?for=([^&]+)&token=(\d+)", url)
    if not m:
        return None
    board, jid = m.groups()
    j = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{jid}")
    return {
        "url": j.get("absolute_url") or url, "apply_url": j.get("absolute_url") or url, "ats": "greenhouse",
        "company": j.get("company_name") or board, "title": j["title"],
        "location": (j.get("location") or {}).get("name"), "description": html_to_text(html.unescape(j.get("content", ""))),
    }


def _lever(url: str) -> dict | None:
    m = re.search(r"jobs\.lever\.co/([^/?#]+)/([0-9a-f-]{36})", url)
    if not m:
        return None
    org, jid = m.groups()
    j = _get_json(f"https://api.lever.co/v0/postings/{org}/{jid}")
    return {
        "url": j.get("hostedUrl") or url, "apply_url": j.get("applyUrl") or url, "ats": "lever", "company": org,
        "title": j["text"], "location": (j.get("categories") or {}).get("location"),
        "description": j.get("descriptionPlain", "") + "\n\n" + "\n".join(
            f"{x.get('text')}\n{html_to_text(x.get('content', ''))}" for x in j.get("lists", [])),
    }


def _linkedin(url: str) -> dict | None:
    """Public job page (no sign-in). Applying goes through the signed-in LinkedIn browser, which finds out whether
    it is Easy Apply or a company-site redirect."""
    m = re.search(r"linkedin\.com/jobs/(?:view/(?:[^/?#]*?-)?|search.*?currentJobId=|collections.*?currentJobId=)(\d+)", url)
    if not m:
        return None
    jid = m.group(1)
    req = urllib.request.Request(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        s = r.read().decode("utf-8", "replace")

    def grab(pat: str) -> str | None:
        mm = re.search(pat, s, re.S)
        return html_to_text(mm.group(1)) if mm else None

    title = grab(r'top-card-layout__title[^>]*>(.*?)</h2>')
    if not title:
        raise LookupError("LinkedIn did not return this posting (closed, or rate-limited: try again later)")
    view = f"https://www.linkedin.com/jobs/view/{jid}/"
    return {
        "url": view, "apply_url": view, "ats": "linkedin", "title": title,
        "company": grab(r'topcard__org-name-link[^>]*>(.*?)</a>') or grab(r'topcard__flavor[^>]*>(.*?)</span>'),
        "location": grab(r'topcard__flavor--bullet[^>]*>(.*?)</span>'),
        "description": grab(r'show-more-less-html__markup[^>]*>(.*?)</div>') or "",
    }


READERS = (_workday, _ashby, _greenhouse, _lever, _linkedin)
EMBED = re.compile(r"jobs\.ashbyhq\.com/[^/]+/[0-9a-f-]{36}|greenhouse\.io/(?:embed/job_app|[^/]+/jobs/\d+)|"
                   r"jobs\.lever\.co/[^/]+/[0-9a-f-]{36}|myworkday(?:jobs|site)\.com/")


def _rendered(url: str) -> dict:
    """Render in the hidden Chrome. Follow an embedded ATS form if there is one, else read the page text."""
    from playwright.sync_api import sync_playwright

    from ..apply import browser

    worker = 9  # its own profile: never disturbs a running application
    browser.ensure_chrome(worker, "about:blank", headless=True)
    try:
        with sync_playwright() as pw:
            b = pw.chromium.connect_over_cdp(browser.endpoint(worker))
            page = b.contexts[0].pages[0] if b.contexts[0].pages else b.contexts[0].new_page()
            page.goto(url, wait_until="load", timeout=60000)
            page.wait_for_timeout(5000)
            for f in [page.url, *(fr.url for fr in page.frames)]:
                if EMBED.search(f):
                    for read in READERS:
                        got = read(f)
                        if got:
                            got["url"] = url  # keep the employer page as the posting link
                            return got
            title = (page.locator("h1").first.inner_text(timeout=3000) if page.locator("h1").count() else page.title())
            return {"url": page.url, "apply_url": page.url, "ats": detect_ats(page.url), "company": None,
                    "title": title.strip(), "description": page.locator("body").inner_text()[:30000]}
    finally:
        browser.close_chrome(worker)


def fetch_posting(url: str) -> dict:
    for read in READERS:
        got = read(url)
        if got:
            return got
    return _rendered(url)
