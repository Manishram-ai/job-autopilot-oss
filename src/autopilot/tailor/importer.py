"""`ap init --resume`: convert an existing resume (PDF, DOCX, MD, TXT) into config/resume.yaml."""

from __future__ import annotations

import shutil
import zipfile
from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET

import yaml
from pypdf import PdfReader

from .. import config, llm
from . import schemas
from .prompts import block, render_prompt
from .resume import from_llm

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    lines = []
    for p in root.iter(f"{_W}p"):
        parts = []
        for node in p.iter():
            tag = node.tag
            if tag == f"{_W}t":
                parts.append(node.text or "")
            elif tag == f"{_W}tab":
                parts.append("\t")
            elif tag in (f"{_W}br", f"{_W}cr"):
                parts.append("\n")
        line = "".join(parts).strip()
        if line and p.find(f".//{_W}numPr") is not None:
            line = "- " + line
        lines.append(line)
    return "\n".join(lines)


def extract_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        text = "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    elif suffix == ".docx":
        text = _docx_text(path)
    elif suffix in (".md", ".markdown", ".txt", ".text"):
        text = path.read_text(errors="replace")
    else:
        raise ValueError(f"Unsupported resume format {suffix!r}: use PDF, DOCX, MD or TXT")
    text = text.replace("\x00", "").strip()
    if len(text) < 200:
        raise ValueError(f"Could not read enough text from {path.name} (a scanned PDF?). "
                         "Export a text-based PDF or a DOCX and try again.")
    return text


def _write_resume_yaml(dst: Path, data: dict, source: str) -> None:
    header = (f"# Master resume imported from {source} on {date.today().isoformat()}.\n"
              "# Check every line: tailored versions never change companies, titles, dates, schools,\n"
              "# degrees or certifications, so they must be right here.\n\n")
    body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".yaml.tmp")
    tmp.write_text(header + body)
    tmp.replace(dst)


def import_resume(path: Path) -> Path:
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    text = extract_text(path)
    model = config.settings().section("tailoring").get("model") or "sonnet"
    res = llm.run_claude(
        block("resume_text", text[:30000]) + "\n\nConvert this resume to the JSON schema. Return the JSON object.",
        schema=schemas.IMPORT, model=model, system=render_prompt("import_resume.md"), tools=None,
        log_name="import-resume",
    )
    if not isinstance(res.data, dict):
        raise llm.LLMError(f"import: expected a JSON object, got {str(res.data)[:200]}")
    data = from_llm(res.data)
    if not data["experience"] and not data["education"]:
        raise llm.LLMError("import: no experience or education found in the converted resume")
    dst = config.config_file("resume")
    if dst.exists():
        shutil.copy2(dst, dst.with_name("resume.yaml.bak"))
    _write_resume_yaml(dst, data, path.name)
    return dst
