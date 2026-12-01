"""Scoring and tailoring layer.

score_candidates   candidate -> matched | low_score       (1 claude call per job)
tailor_matched     matched   -> tailored | tailor_failed  (<= 4 claude calls per job)
render_base_resume untailored PDF of config/resume.yaml (LinkedIn Easy Apply)
import_resume      PDF/DOCX/MD/TXT -> config/resume.yaml  (1 claude call)
review_claims      interactive approve/reject of numbers tailoring introduced
"""

from __future__ import annotations

from .claims import review_claims
from .importer import import_resume
from .pipeline import tailor_matched
from .render import render_base_resume
from .scoring import score_candidates

__all__ = ["score_candidates", "tailor_matched", "render_base_resume", "import_resume", "review_claims"]
