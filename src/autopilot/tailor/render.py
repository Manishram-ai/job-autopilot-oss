"""HTML templates -> PDF with Playwright (system Google Chrome, else bundled Chromium).

Page fitting: render, count pages with pypdf, step the font size and spacing down, then drop the
lowest-priority bullets (the model's `cut_order`, then a heuristic) until the resume fits
tailoring.max_pages. Finally the largest style that still fits is used.
"""

from __future__ import annotations

import copy
import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path

import jinja2
from pypdf import PdfReader

from .. import config
from .resume import date_range, format_date, normalize_resume, resume_text, s, skill_label

_REPO = Path(__file__).resolve().parents[3]

STYLE_STEPS = [
    {"font": 10.5, "line": 1.3, "gap": 7, "bullet_gap": 1.0, "margin": 0.6},
    {"font": 10.25, "line": 1.25, "gap": 6, "bullet_gap": 0.7, "margin": 0.55},
    {"font": 10.0, "line": 1.22, "gap": 5, "bullet_gap": 0.5, "margin": 0.5},
    {"font": 9.75, "line": 1.18, "gap": 4, "bullet_gap": 0.3, "margin": 0.45},
    {"font": 9.5, "line": 1.15, "gap": 3.5, "bullet_gap": 0.2, "margin": 0.4},
]
COVER_STEPS = [
    {"font": 11, "line": 1.42, "margin": 1.0},
    {"font": 10.5, "line": 1.36, "margin": 0.85},
    {"font": 10, "line": 1.3, "margin": 0.7},
]


class RenderUnavailable(RuntimeError):
    """No usable browser for PDF rendering (an environment problem, not a job problem)."""


def templates_dir() -> Path:
    d = config.ROOT / "templates"
    return d if (d / "resume.html.j2").exists() else _REPO / "templates"


def _env() -> jinja2.Environment:
    return jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(templates_dir())),
        autoescape=jinja2.select_autoescape(["html", "j2"]),
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )


def page_count(path: Path) -> int:
    return len(PdfReader(str(path)).pages)


def paper_format() -> str:
    cfg = config.settings()
    paper = s(cfg.section("tailoring").get("paper"))
    if paper:
        return paper
    country = s((cfg.profile.get("personal") or {}).get("country")).lower()
    return "Letter" if not country or country in ("us", "usa", "united states", "united states of america", "canada",
                                                   "ca", "mexico") else "A4"


def _bare(url: str) -> str:
    import re

    return re.sub(r"^https?://(www\.)?", "", url or "").rstrip("/")


def contact_items(basics: dict) -> list[dict]:
    items = []
    if basics.get("location"):
        items.append({"text": basics["location"], "href": None})
    if basics.get("email"):
        items.append({"text": basics["email"], "href": f"mailto:{basics['email']}"})
    if basics.get("phone"):
        items.append({"text": basics["phone"], "href": None})
    for link in basics.get("links") or []:
        href = link if link.startswith(("http://", "https://")) else f"https://{link}"
        items.append({"text": _bare(link), "href": href})
    return items


def resume_html(resume: dict, style: dict) -> str:
    r = normalize_resume(resume)
    return _env().get_template("resume.html.j2").render(
        r=r, st=style, contact=contact_items(r["basics"]), dr=date_range, fd=format_date, bare=_bare,
        label=skill_label,
    )


def cover_html(letter: dict, basics: dict, style: dict, company: str, role: str) -> str:
    return _env().get_template("cover_letter.html.j2").render(
        name=basics.get("name", ""), contact=contact_items(basics), st=style,
        today=date.today().strftime("%B %-d, %Y"), company=company, role=role,
        greeting=letter.get("greeting") or "Dear Hiring Manager,", paragraphs=letter.get("paragraphs") or [],
        sign_off=letter.get("sign_off") or "Best regards,",
    )


class Renderer:
    """One headless browser reused for every PDF in a batch.

    Every Playwright call runs on one private worker thread, so rendering works even when the
    caller already has a sync Playwright session or an asyncio loop running (e.g. the LinkedIn
    engine calling render_base_resume() mid-session).
    """

    def __init__(self) -> None:
        self._pool: ThreadPoolExecutor | None = None
        self._pw = None
        self._browser = None
        self._page = None

    def __enter__(self) -> "Renderer":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _run(self, fn, *args):
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ap-render")
        return self._pool.submit(fn, *args).result()

    def _ensure(self) -> None:
        self._run(self._start)

    def _start(self) -> None:
        if self._page is not None:
            return
        try:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
        except Exception as e:
            raise RenderUnavailable(f"Playwright failed to start: {e}") from e
        errors = []
        for kwargs in ({"channel": "chrome"}, {}):
            try:
                self._browser = self._pw.chromium.launch(headless=True, **kwargs)
                break
            except Exception as e:
                errors.append(str(e).splitlines()[0][:200])
        if self._browser is None:
            self._stop()
            raise RenderUnavailable("No browser for PDF rendering (install Google Chrome, or run "
                                    "`uv run playwright install chromium`): " + " | ".join(errors))
        self._page = self._browser.new_page()

    def pdf(self, html: str, path: Path, paper: str, margin_in: float) -> int:
        return self._run(self._pdf, html, Path(path), paper, margin_in)

    def _pdf(self, html: str, path: Path, paper: str, margin_in: float) -> int:
        try:
            return self._pdf_once(html, path, paper, margin_in)
        except Exception as e:
            # The renderer's own headless browser can crash or close mid-job ("Target page, context or browser has
            # been closed", a stuck set_content). Start a fresh one and try once more before failing the job.
            if not ("closed" in str(e).lower() or "timeout" in type(e).__name__.lower() or "timeout" in str(e).lower()):
                raise
            self._stop()
            return self._pdf_once(html, path, paper, margin_in)

    def _pdf_once(self, html: str, path: Path, paper: str, margin_in: float) -> int:
        self._start()
        self._page.set_content(html, wait_until="load")
        m = f"{margin_in}in"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._page.pdf(path=str(path), format=paper, print_background=True,
                       margin={"top": m, "bottom": m, "left": m, "right": m})
        return page_count(path)

    def _stop(self) -> None:
        for obj, method in ((self._browser, "close"), (self._pw, "stop")):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
        self._pw = self._browser = self._page = None

    def close(self) -> None:
        if self._pool is not None:
            self._run(self._stop)
            self._pool.shutdown(wait=True)
            self._pool = None


# ------------------------------------------------------------------ fitting

@dataclass
class FitResult:
    resume: dict
    pages: int
    style_level: int
    dropped: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    ok: bool = True


def _bullet_lists(r: dict) -> list[tuple[str, int, list[str]]]:
    return [("experience", i, e["bullets"]) for i, e in enumerate(r["experience"])] + [
        ("projects", j, p["bullets"]) for j, p in enumerate(r["projects"])
    ]


def _floor(section: str, index: int) -> int:
    if section == "projects":
        return 0
    return 2 if index == 0 else 1


def _drop_named(r: dict, text: str) -> str | None:
    best, best_ratio = None, 0.0
    for section, idx, bullets in _bullet_lists(r):
        for bi, b in enumerate(bullets):
            ratio = 1.0 if b == text else SequenceMatcher(None, b, text).ratio()
            if ratio > best_ratio:
                best, best_ratio = (section, idx, bi), ratio
    if not best or best_ratio < 0.75:
        return None
    section, idx, bi = best
    bullets = r[section][idx]["bullets"]
    if len(bullets) <= _floor(section, idx):
        return None
    removed = bullets.pop(bi)
    if section == "projects" and not bullets:
        r["projects"].pop(idx)
    return removed


def _soft_floor(section: str, index: int) -> int:
    if section == "projects":
        return 1
    return {0: 3, 1: 2}.get(index, 1)


def _drop_heuristic(r: dict) -> str | None:
    """Drop the last (least relevant) bullet of the oldest entry that can spare one.

    Recent roles keep their detail longest: projects and old roles go down to one bullet first,
    then whole projects go, then the two most recent roles shrink to their hard floor (2 and 1).
    """
    n_exp = len(r["experience"])

    def oldest_over(floor_fn) -> str | None:
        cands = [(idx if section == "experience" else n_exp + idx, section, idx)
                 for section, idx, bullets in _bullet_lists(r) if len(bullets) > floor_fn(section, idx)]
        if not cands:
            return None
        _, section, idx = max(cands)
        return r[section][idx]["bullets"].pop()

    removed = oldest_over(_soft_floor)
    if removed is None and r["projects"]:
        removed = f"[project] {r['projects'].pop()['name']}"
    if removed is None:
        removed = oldest_over(_floor)
    return removed


def fit_resume(renderer: Renderer, resume: dict, pdf_path: Path, max_pages: int, paper: str,
               cut_order: list[str] | tuple = ()) -> FitResult:
    r = normalize_resume(copy.deepcopy(resume))
    log: list[str] = []

    def render(level: int) -> int:
        st = STYLE_STEPS[level]
        n = renderer.pdf(resume_html(r, st), pdf_path, paper, st["margin"])
        log.append(f"style {level} ({st['font']}pt): {n} page(s)")
        return n

    for level in range(len(STYLE_STEPS)):
        pages = render(level)
        if pages <= max_pages:
            return FitResult(r, pages, level, [], log)

    last = len(STYLE_STEPS) - 1
    queue = [s(x) for x in cut_order if s(x)]
    dropped: list[str] = []
    while pages > max_pages and len(dropped) < 60:
        removed = None
        while queue and removed is None:
            removed = _drop_named(r, queue.pop(0))
        if removed is None:
            removed = _drop_heuristic(r)
        if removed is None:
            break
        dropped.append(removed)
        pages = render(last)
    if pages > max_pages:
        return FitResult(r, pages, last, dropped, log, ok=False)

    for level in range(last):  # largest style that still fits
        pages = render(level)
        if pages <= max_pages:
            return FitResult(r, pages, level, dropped, log)
    pages = render(last)
    return FitResult(r, pages, last, dropped, log)


def render_cover(renderer: Renderer, letter: dict, basics: dict, pdf_path: Path, paper: str,
                 company: str, role: str) -> int:
    pages = 0
    for st in COVER_STEPS:
        pages = renderer.pdf(cover_html(letter, basics, st, company, role), pdf_path, paper, st["margin"])
        if pages <= 1:
            break
    return pages


# ------------------------------------------------------------------ base resume

def render_base_resume() -> Path:
    """Untailored PDF of config/resume.yaml at data/out/base/resume.pdf, re-rendered only on change."""
    src = config.config_file("resume")
    if not src.exists():
        raise FileNotFoundError(f"{src} not found. Run: ap init --resume path/to/resume.pdf")
    out = config.data_path("out", "base", "resume.pdf")
    max_pages = int(config.settings().section("tailoring").get("max_pages", 1) or 1)
    paper = paper_format()
    tpl = templates_dir() / "resume.html.j2"
    digest = hashlib.sha256(src.read_bytes() + tpl.read_bytes() + f"|{max_pages}|{paper}".encode()).hexdigest()
    stamp = out.with_name(".source.sha256")
    if out.exists() and stamp.exists() and stamp.read_text().strip() == digest:
        return out.resolve()
    master = normalize_resume(config.load_yaml(src, {}))
    with Renderer() as rnd:
        fit = fit_resume(rnd, master, out, max_pages, paper)
    out.with_name("resume.txt").write_text(resume_text(fit.resume))
    stamp.write_text(digest)
    return out.resolve()
