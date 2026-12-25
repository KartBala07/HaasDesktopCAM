"""Preflight findings (DESIGN.md sections 5 and 9). Messages say what to do, with numbers."""

from __future__ import annotations

from ..machine import SPINDLE_NOSE_MAX, TRAVEL_X, TRAVEL_Y, check_envelope
from ..models import Feature, Finding, JobSettings

LARGEST_CUTTER_RADIUS = 0.125  # 1/4 in end mill
SHORT_STICKOUT = 0.5  # shortest practical tool
TYPICAL_STICKOUT = 1.0
TINY_PART = 0.2
HUGE_PART = 24.0


def _finding(severity, code, message, feature_id=None) -> Finding:
    return Finding(severity=severity, code=code, message=message, source="preflight", feature_id=feature_id)


def stack_height(stock_z: float, settings: JobSettings, stickout: float) -> float:
    """Spindle nose height above the table needed to rapid over the stock with this stickout.

    `stock_z` is the whole stock height including any stock under the part (DESIGN.md 10).
    """
    return settings.fixture_height + stock_z + settings.clearance_z + stickout


def preflight(
    size: tuple[float, float, float],
    stock: tuple[float, float, float],
    settings: JobSettings,
    features: list[Feature],
    unreachable: list[tuple[Feature, str, str]],
    source_units: str,
    solids: int,
    closed: bool,
) -> list[Finding]:
    findings = []
    if not closed or solids == 0:
        findings.append(_finding(
            "error", "not-solid",
            "The model is not a closed solid (it has gaps or only surfaces). Stitch the surfaces into "
            "a solid in your CAD program and export it again.",
        ))
    if solids > 1:
        findings.append(_finding(
            "error", "multiple-solids",
            f"The file contains {solids} separate solids. Export one part per file, or join the bodies.",
        ))
    largest = max(size)
    if largest < TINY_PART or largest > HUGE_PART or source_units == "unknown" or source_units.startswith("mixed"):
        findings.append(_finding(
            "warning", "units-suspect",
            f"The part measures {size[0]:.3f} x {size[1]:.3f} x {size[2]:.3f} in and the file declares "
            f"'{source_units}' units. Check the size; if it is wrong, export again with the correct units.",
        ))
    findings += check_envelope(size)

    over = [
        f"{axis} {value + LARGEST_CUTTER_RADIUS:.3f} in (travel {limit:.2f} in)"
        for axis, value, limit in (("X", stock[0], TRAVEL_X), ("Y", stock[1], TRAVEL_Y))
        if value + LARGEST_CUTTER_RADIUS > limit
    ]
    if over:
        findings.append(_finding(
            "warning", "envelope-tool-clearance",
            f"Stock plus the radius of a 1/4 in cutter needs {' and '.join(over)}. Reduce the XY margin "
            "(now "
            f"{settings.margin_xy:.3f} in) or turn the part 90 degrees, then check the toolpath travel.",
        ))

    vise = settings.workholding == "vise"
    if vise:
        findings.append(_finding(
            "warning", "vise-height",
            f"This job assumes the stock underside sits {settings.fixture_height:.3f} in above the "
            "table (vise bed plus parallels). Measure yours and change \"Table to stock underside\" "
            "on the Part tab if it differs: it decides whether every tool can clear the part.",
        ))
    short = stack_height(stock[2], settings, SHORT_STICKOUT)
    typical = stack_height(stock[2], settings, TYPICAL_STICKOUT)
    support = "vise" if vise else "fixture"
    thinner = "Use a thinner vise setup, lay the part on another side, or make it shorter." if vise \
        else "Use a thinner fixture, lay the part on another side, or make it shorter."
    parts = (
        f"{support} {settings.fixture_height:.3f} + stock {stock[2]:.3f} + clearance {settings.clearance_z:.3f}"
    )
    if short > SPINDLE_NOSE_MAX + 1e-6:
        findings.append(_finding(
            "error", "z-stack",
            f"Too tall: {parts} + a {SHORT_STICKOUT:.1f} in tool is {short:.3f} in, but the spindle nose "
            f"is only {SPINDLE_NOSE_MAX:.1f} in above the table. {thinner}",
        ))
    elif typical > SPINDLE_NOSE_MAX + 1e-6:
        room = SPINDLE_NOSE_MAX - typical + TYPICAL_STICKOUT
        thinner_short = "use a thinner vise setup" if vise else "use a thinner fixture"
        findings.append(_finding(
            "warning", "z-stack-tight",
            f"Little headroom: {parts} leaves {room:.3f} in for tool stickout. Set every tool no longer "
            f"than {room:.3f} in out of the collet nut, or {thinner_short}.",
        ))

    for feature, code, message in unreachable:
        findings.append(_finding("warning", code, message, feature.id))
    for feature in features:
        if feature.corner_radius == 0.0:
            findings.append(_finding(
                "warning", "sharp-internal-corner",
                f"{feature.label} ({feature.id}) has square internal corners. A round cutter leaves a "
                "radius there (0.032 in with a 1/16 in end mill). Add corner radii in CAD, or accept it.",
                feature.id,
            ))
    return findings
