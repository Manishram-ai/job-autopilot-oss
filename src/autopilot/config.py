"""Paths and YAML config loading.

The project root is the repo checkout (or $AP_HOME). Personal config lives in config/*.yaml
(git-ignored); runtime state lives in data/ (git-ignored).
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(os.environ.get("AP_HOME") or Path(__file__).resolve().parents[2])
CONFIG_DIR = ROOT / "config"
DATA_DIR = Path(os.environ.get("AP_DATA") or ROOT / "data")
PROMPTS_DIR = ROOT / "prompts"
PLAYBOOKS_DIR = ROOT / "playbooks"
VENDOR_DIR = ROOT / "vendor"
SCRIPTS_DIR = ROOT / "scripts"
TEMPLATES_DIR = ROOT / "templates"

PERSONAL_FILES = ["search", "profile", "resume", "claims", "answers"]


def data_path(*parts: str) -> Path:
    p = DATA_DIR.joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def config_file(name: str) -> Path:
    return CONFIG_DIR / f"{name}.yaml"


def ensure_config_files() -> list[str]:
    """Copy *.example.yaml to *.yaml where missing. Returns the names created."""
    created = []
    for name in PERSONAL_FILES:
        dst = config_file(name)
        src = CONFIG_DIR / f"{name}.example.yaml"
        if not dst.exists() and src.exists():
            shutil.copyfile(src, dst)
            created.append(name)
    return created


def load_yaml(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open() as f:
        data = yaml.safe_load(f)
    return default if data is None else data


def save_yaml(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w") as f:
        yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True, width=100)
    tmp.replace(path)


def _load(name: str) -> dict:
    path = config_file(name)
    if not path.exists():
        example = CONFIG_DIR / f"{name}.example.yaml"
        path = example if example.exists() else path
    return load_yaml(path, {}) or {}


@dataclass
class Settings:
    """Lazy accessors for each config file."""

    @cached_property
    def search(self) -> dict:
        return _load("search")

    @cached_property
    def profile(self) -> dict:
        return _load("profile")

    @cached_property
    def resume(self) -> dict:
        return _load("resume")

    @cached_property
    def answers(self) -> dict:
        return _load("answers")

    def section(self, name: str) -> dict:
        return self.search.get(name, {}) or {}

    def using_examples(self) -> list[str]:
        return [n for n in PERSONAL_FILES if not config_file(n).exists()]


def settings() -> Settings:
    return Settings()
