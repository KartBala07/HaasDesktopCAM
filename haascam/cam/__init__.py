"""CAM: rule-based planning, toolpaths, Haas posting and the tool setup sheet (DESIGN.md 5)."""

from .common import CamError, comment_text
from .planner import baseline_plan, candidate_tools
from .post import generate
from .sanitize import sanitize_plan
from .setup import setup_sheet

__all__ = [
    "CamError",
    "baseline_plan",
    "candidate_tools",
    "comment_text",
    "generate",
    "sanitize_plan",
    "setup_sheet",
]
