"""Shared constants and small helpers for the CAM package."""

from __future__ import annotations

import math
import re
import unicodedata

from .. import machine, materials
from ..models import CuttingData, Finding, JobSettings, Tool
from ..tools import effective_diameter

MARGIN = 0.0006  # in, extra XY clearance that covers mesh chord error and arc approximation
QUAD_SEGS = 32
RAMP_DEG = 2.8  # ramp and helix angle, kept under the 3 degree limit after rounding
TAN_RAMP = math.tan(math.radians(RAMP_DEG))
WALL_ALLOWANCE = 0.010
FLOOR_ALLOWANCE = 0.005
SURFACE_STOCK = 0.010
SLOT_FEED = 0.70  # fraction of feed when the cutter is buried full width
DRILL_MATCH = 0.002
MAX_STEPOVER = 0.45  # x diameter
MIN_FRAME = 0.05  # narrowest stock left outside the contour slot that can hold a tab
MIN_FRAME_AREA = 0.10  # in^2


def bottom_allowance(settings: JobSettings) -> float:
    """Stock below the part bottom: none on the board, grip depth plus jaw gap in a vise."""
    if settings.workholding == "vise":
        return settings.grip_depth + machine.VISE_JAW_GAP
    return 0.0


class CamError(ValueError):
    """A plan cannot be turned into G-code."""


class Refusal(Exception):
    """This operation must not be generated; the message says why, in plain words."""


class TooShort(Refusal):
    """The tool's flutes do not reach. args: (message, flute length needed)."""

    @property
    def need(self) -> float:
        return self.args[1]

    def __str__(self) -> str:
        return self.args[0]


def finding(severity: str, code: str, message: str, feature_id: str | None = None,
            op_id: str | None = None) -> Finding:
    return Finding(severity=severity, code=code, message=message, source="planner",
                   feature_id=feature_id, op_id=op_id)


def comment_text(text: object, limit: int = 60) -> str:
    """Make any string safe inside a G-code comment (DESIGN.md section 9)."""
    plain = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    plain = re.sub(r"[^A-Z0-9 .\-/+=:,#]", " ", plain.upper())
    return re.sub(r" +", " ", plain).strip()[:limit].rstrip()


def radius(tool: Tool) -> float:
    return effective_diameter(tool) / 2


def levels(start: float, end: float, step: float) -> list[float]:
    """Depths below `start` down to and including `end`, no further apart than `step`."""
    if end >= start - 1e-9:
        return []
    count = max(1, math.ceil((start - end) / step - 1e-9))
    return [start - (start - end) * i / count for i in range(1, count + 1)]


def library_cutting(tool: Tool, material: str) -> CuttingData:
    data = tool.cutting.get(material)
    return data if data is not None else materials.starting_cutting_data(
        tool.kind, tool.diameter, tool.flutes, material)


def _number(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def clamp_params(params: object, tool: Tool, settings: JobSettings) -> tuple[CuttingData, list[str]]:
    """Force cutting parameters inside machine, material and library limits.

    rpm and feeds may be at most 1.25 x the library value, step-down and peck 1.0 x. Very
    small values are raised to 0.2 x the library value: they melt plastic by rubbing and
    produce endless programs.
    """
    lib = library_cutting(tool, settings.material)
    notes: list[str] = []

    def fit(name: str, low: float, high: float, fallback: float) -> float:
        raw = getattr(params, name, None)
        value = _number(raw)
        if value is None:
            if not (name == "stepover" and tool.kind in ("drill", "spot")):
                notes.append(f"{name} {raw!r} is not usable, used {fallback:g}")
            return fallback
        fixed = min(max(value, min(low, high)), high)
        if abs(fixed - value) > 1e-9:
            notes.append(f"{name} {value:g} changed to {fixed:g}")
        return fixed

    rpm_high = min(machine.RPM_MAX, max(machine.RPM_MIN, lib.rpm * 1.25))
    rpm = int(math.floor(fit("rpm", machine.RPM_MIN, rpm_high, min(rpm_high, max(machine.RPM_MIN, lib.rpm)))))
    feed_high = min(machine.FEED_MAX, lib.feed * 1.25)
    feed = fit("feed", lib.feed * 0.2, feed_high, min(lib.feed, feed_high))
    plunge_high = min(machine.FEED_MAX, lib.plunge * 1.25)
    plunge = fit("plunge", lib.plunge * 0.2, plunge_high, min(lib.plunge, plunge_high))
    dia = effective_diameter(tool)
    step_high = lib.stepdown
    if tool.kind in ("flat", "ball"):
        step_high = min(step_high, materials.max_stepdown(settings.material, dia))
    stepdown = fit("stepdown", step_high * 0.2, step_high, step_high)
    if tool.kind in ("drill", "spot"):
        stepover = 0.0
    else:
        over_high = min(dia * MAX_STEPOVER, max(lib.stepover, dia * 0.05) * 1.25)
        stepover = fit("stepover", max(lib.stepover, dia * 0.05) * 0.2, over_high,
                       min(lib.stepover or over_high, over_high))
    peck = None
    if tool.kind == "drill":
        lib_peck = min(lib.peck or lib.stepdown, dia * machine.MAX_PECK_FACTOR)
        if getattr(params, "peck", None) is None:
            peck = lib_peck
        else:
            peck = fit("peck", lib_peck * 0.2, lib_peck, lib_peck)
    return CuttingData(rpm=rpm, feed=feed, plunge=plunge, stepdown=stepdown,
                       stepover=stepover, peck=peck), notes
