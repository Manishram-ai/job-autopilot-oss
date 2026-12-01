"""Vendored selector ground truth (LinkedIn markup captured 2026-09-09), run with the main suite.

The tests live in vendor/linkedin-applier/tests/test_selectors_groundtruth.py (also runnable on
their own: uv run pytest vendor/linkedin-applier/tests). Offline: stdlib html.parser on fixtures,
and the bot is imported with a stubbed browser.
"""

import importlib.util
import os
import sys
import tempfile
import types
from pathlib import Path

os.environ.setdefault("AP_DATA", tempfile.mkdtemp(prefix="ap-test-data-"))

import pytest

VENDOR = Path(__file__).resolve().parents[1] / "vendor" / "linkedin-applier"


def import_vendored(name: str):
    """Import a vendored bot module with vendor/linkedin-applier on sys.path only while importing."""
    import importlib
    added = str(VENDOR) not in sys.path
    if added:
        sys.path.insert(0, str(VENDOR))
    try:
        return importlib.import_module(name)
    finally:
        if added:
            sys.path.remove(str(VENDOR))

_spec = importlib.util.spec_from_file_location(
    "linkedin_selectors_groundtruth", VENDOR / "tests" / "test_selectors_groundtruth.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

# Re-export the vendored tests and fixtures so pytest collects them here.
globals().update({k: v for k, v in vars(_mod).items() if not k.startswith("__")})


@pytest.fixture(scope="module")
def bot():
    """The vendored fixture, without leaving the vendor dir on sys.path for other test files."""
    if "runAiBot" not in sys.modules:
        fake_chrome = types.ModuleType("modules.open_chrome")
        fake_chrome.options = fake_chrome.driver = fake_chrome.actions = fake_chrome.wait = None
        sys.modules["modules.open_chrome"] = fake_chrome
    return import_vendored("runAiBot")
