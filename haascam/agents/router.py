"""Which model tier gets a task (DESIGN.md section 7). Pure functions, no I/O."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

Tier = Literal["sonnet", "haiku"]

HAIKU_TASKS = {
    "metadata_summary": "Summarising STEP metadata is a short, low-risk task.",
    "unit_check": "Unit conversion checks are quick lookups.",
    "tool_lookup": "Tool list lookups are quick lookups.",
    "notification": "Formatting a notification is a short task.",
    "syntax_review": "Checking syntax against fixed rules is a short task.",
    "setup_sheet": "Rewording the setup sheet does not change any values.",
}
SONNET_TASKS = {
    "cam_strategy": "Machining strategy and cutting parameters are safety relevant.",
    "gcode_audit": "Auditing G-code is safety relevant.",
    "resolve_findings": "Resolving collision, travel or limit findings is safety relevant.",
}

_CHANGE = re.compile(
    r"\b(chang\w*|increas\w*|decreas\w*|rais\w*|lower\w*|reduc\w*|adjust\w*|overrid\w*|edit\w*|modify\w*|"
    r"bump\w*|boost\w*|turn\s+(it\s+)?(up|down)|speed\w*\s+(it\s+)?up|slow\w*\s+(it\s+)?down|double|halve|"
    r"more|less|higher|faster|slower|deeper|shallower|push\w*|run\s+it\s+at|set\s+(the|it)|can\s+i\s+(use|run|go|take)|"
    r"should\s+i\s+(use|run|go|take))\b",
    re.I,
)
_PARAMETER = re.compile(
    r"\b(speeds?|feeds?|feed\s*rates?|rpm|ipm|spindle|step[\s-]?down\w*|step[\s-]?over\w*|depths?|plunge\w*|"
    r"chip\s*load|pecks?|cut(s|ting)?|pass(es)?)\b",
    re.I,
)
_ALWAYS_CHANGE = re.compile(r"\b(faster|slower|deeper|shallower)\b", re.I)
_INCIDENT = re.compile(
    r"(collid\w*|collision\w*|\bcrash\w*|\balarm\w*|\binterlock\w*|\be[\s-]?stop\w*|lock[\s-]?out|"
    r"\binjur\w*|\bhurt\b|\bbleed\w*|\bsmok\w*|\bfire\b|\bbroke\w*|\bbreak(s|ing)?\b|\bsnap\w*|\bjam(med|s)?\b|"
    r"\bstuck\b|\bhit(s|ting)?\b|\bchatter\w*|\bmelt\w*|\boverheat\w*)",
    re.I,
)


@dataclass(frozen=True)
class Route:
    tier: Tier
    reason: str


def concerns_cutting_changes_or_incidents(question: str) -> bool:
    if _INCIDENT.search(question) or _ALWAYS_CHANGE.search(question):
        return True
    return bool(_CHANGE.search(question) and _PARAMETER.search(question))


def route(task_kind: str, context: dict[str, Any] | None = None) -> Route:
    """Pick the tier for a task.

    context: operator_question uses `question`; geometry_review uses the counts
    `ambiguous`, `undercuts` and `features`.
    """
    context = context or {}
    if task_kind in HAIKU_TASKS:
        return Route("haiku", HAIKU_TASKS[task_kind])
    if task_kind in SONNET_TASKS:
        return Route("sonnet", SONNET_TASKS[task_kind])
    if task_kind == "operator_question":
        if concerns_cutting_changes_or_incidents(str(context.get("question", ""))):
            return Route("sonnet", "The question concerns changing cutting values, a collision, crash or alarm.")
        return Route("haiku", "A simple shop-floor question.")
    if task_kind == "geometry_review":
        ambiguous = int(context.get("ambiguous", 0))
        undercuts = int(context.get("undercuts", 0))
        features = int(context.get("features", 0))
        why = []
        if ambiguous:
            why.append(f"{ambiguous} ambiguous feature(s)")
        if undercuts:
            why.append(f"{undercuts} undercut(s)")
        if features > 12:
            why.append(f"{features} features")
        if why:
            return Route("sonnet", "Geometry needs judgement: " + ", ".join(why) + ".")
        return Route("haiku", "Simple geometry: nothing ambiguous, no undercuts, 12 features or fewer.")
    raise ValueError(f"Unknown task kind {task_kind!r}")
