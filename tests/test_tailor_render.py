"""Real Playwright renders (local Chrome or bundled Chromium): page fitting and the base resume."""

from __future__ import annotations

import copy
import os
import shutil
import tempfile
from pathlib import Path

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))  # before autopilot.config

import pytest
import yaml
from pypdf import PdfReader

from autopilot import config
from autopilot.tailor import render
from autopilot.tailor.render import Renderer, fit_resume, page_count, render_base_resume
from autopilot.tailor.resume import normalize_resume

REPO = Path(__file__).resolve().parents[1]
EXAMPLE = REPO / "config" / "resume.example.yaml"
SAMPLE_DIR = Path(os.environ.get("AP_TEST_SAMPLES", tempfile.gettempdir())) / "ap-tailor-samples"


@pytest.fixture(scope="module")
def renderer():
    try:
        with Renderer() as r:
            r._ensure()
            yield r
    except render.RenderUnavailable as e:
        pytest.skip(str(e))


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    d = tmp_path / "config"
    d.mkdir()
    for name in ("search", "profile", "resume"):
        shutil.copyfile(REPO / "config" / f"{name}.example.yaml", d / f"{name}.yaml")
    monkeypatch.setattr(config, "CONFIG_DIR", d)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    return d


def example() -> dict:
    return normalize_resume(yaml.safe_load(EXAMPLE.read_text()))


def inflated() -> dict:
    """The example resume with far too much content for one page."""
    r = example()
    long = ("Designed and shipped {n} with Go, Kafka and Postgres for the payments platform, owning the design, "
            "rollout and on-call, and cut operational toil for three partner teams")
    for e in r["experience"]:
        e["bullets"] += [long.format(n=f"service {i} of the {e['company']} stack") for i in range(6)]
    for i in range(4):
        r["experience"].append({"company": f"Older Co {i}", "title": "Software Engineer", "location": "Remote",
                                "start": f"201{i}-01", "end": f"201{i}-12",
                                "bullets": [long.format(n=f"legacy system {j}") for j in range(4)]})
    r["projects"] += [{"name": f"side-project-{i}", "link": "", "tech": ["Go"],
                       "bullets": [long.format(n="a side project")]} for i in range(3)]
    return r


def test_example_resume_renders_on_one_page(renderer, tmp_path):
    pdf = tmp_path / "resume.pdf"
    fit = fit_resume(renderer, example(), pdf, 1, "Letter")
    assert fit.ok and fit.pages == 1 and fit.style_level == 0 and fit.dropped == []
    assert page_count(pdf) == 1
    text = PdfReader(str(pdf)).pages[0].extract_text()
    # ATS: real text, standard headings, words not split, ligatures off
    for heading in ("Summary", "Experience", "Projects", "Education", "Skills"):
        assert f"\n{heading}\n" in text
    assert "Acme Payments Mar 2022 - Present" in text
    assert "Senior Software Engineer New York, NY" in text
    assert "ﬁ" not in text and "ﬂ" not in text
    SAMPLE_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pdf, SAMPLE_DIR / "example-resume.pdf")


def test_overflow_steps_down_then_drops_cut_order_first(renderer, tmp_path):
    r = inflated()
    first_cut = r["experience"][0]["bullets"][-1]
    pdf = tmp_path / "resume.pdf"
    fit = fit_resume(renderer, r, pdf, 1, "Letter", cut_order=[first_cut])
    assert fit.ok and fit.pages == 1 and page_count(pdf) == 1
    assert fit.dropped and fit.dropped[0] == first_cut
    assert len(fit.log) > len(render.STYLE_STEPS)  # tried every style before dropping
    # roles survive with at least one bullet; the most recent keeps two
    assert [e["company"] for e in fit.resume["experience"]] == [e["company"] for e in r["experience"]]
    assert len(fit.resume["experience"][0]["bullets"]) >= 2
    assert all(len(e["bullets"]) >= 1 for e in fit.resume["experience"][:2])
    SAMPLE_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pdf, SAMPLE_DIR / "overflow-fitted-resume.pdf")


def test_slight_overflow_fits_by_style_alone(renderer, tmp_path):
    r = inflated()
    pdf = tmp_path / "probe.pdf"
    # trim until the default style needs 2 pages but a tighter style fits
    for _ in range(80):
        n0 = renderer.pdf(render.resume_html(r, render.STYLE_STEPS[0]), pdf, "Letter", render.STYLE_STEPS[0]["margin"])
        last = render.STYLE_STEPS[-1]
        n_last = renderer.pdf(render.resume_html(r, last), pdf, "Letter", last["margin"])
        if n0 == 2 and n_last == 1:
            break
        render._drop_heuristic(r)
    else:
        pytest.skip("could not construct a style-only overflow")
    fit = fit_resume(renderer, copy.deepcopy(r), tmp_path / "resume.pdf", 1, "Letter")
    assert fit.ok and fit.pages == 1 and fit.dropped == [] and fit.style_level > 0


def test_two_page_budget(renderer, tmp_path):
    fit = fit_resume(renderer, inflated(), tmp_path / "resume.pdf", 2, "A4")
    assert fit.ok and fit.pages <= 2


def test_render_base_resume_is_cached_until_resume_changes(cfg, renderer):
    out = render_base_resume()
    assert out == (config.DATA_DIR / "out" / "base" / "resume.pdf").resolve() and page_count(out) == 1
    assert (out.parent / "resume.txt").read_text().startswith("Jane Doe")
    mtime = out.stat().st_mtime_ns
    assert render_base_resume() == out and out.stat().st_mtime_ns == mtime
    data = yaml.safe_load((cfg / "resume.yaml").read_text())
    data["basics"]["name"] = "Janet Doe"
    (cfg / "resume.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    render_base_resume()
    assert "Janet Doe" in PdfReader(str(out)).pages[0].extract_text()


def test_render_base_resume_requires_master(cfg):
    (cfg / "resume.yaml").unlink()
    with pytest.raises(FileNotFoundError):
        render_base_resume()


def test_a_closed_render_browser_is_restarted_once(tmp_path):
    """The renderer's headless browser closing mid-job (TargetClosedError) must not fail the tailoring."""
    try:
        r = Renderer()
        r.__enter__()
    except render.RenderUnavailable as e:
        pytest.skip(str(e))
    try:
        r.pdf("<p>warm up</p>", tmp_path / "a.pdf", "Letter", 0.5)
        r._run(lambda: r._browser.close())  # simulate the crash: the page's browser is gone
        assert r.pdf("<p>after the crash</p>", tmp_path / "b.pdf", "Letter", 0.5) == 1
    finally:
        r.close()
