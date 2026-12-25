"""Dry-cutting data for wax and plastics on the Haas Desktop Mill.

Values are conservative starting points for a light machine with no coolant.
Lengths in inches, surface speed in ft/min, feeds in in/min.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from . import machine
from .models import CuttingData, Material


@dataclass(frozen=True)
class MaterialInfo:
    key: Material
    name: str
    notes: tuple[str, ...]
    max_stepdown_factor: float  # x diameter, hard cap for flat/ball
    default_stepdown_factor: float  # x diameter, used for starting data
    mill_sfm: tuple[float, float]  # end mill surface speed range
    drill_sfm: tuple[float, float]  # drill / spot surface speed range
    peck_factor: float  # x diameter, <= 1.0


MATERIALS: dict[Material, MaterialInfo] = {
    "wax": MaterialInfo(
        key="wax",
        name="Machinable wax",
        notes=(
            "Clear chips often: wax gums up flutes and packs into pockets.",
            "Keep the chip load up. Rubbing softens the wax and welds it to the cutter.",
            "Cut dry. No coolant; use a brush or low-pressure air.",
        ),
        max_stepdown_factor=1.0,
        default_stepdown_factor=0.75,
        mill_sfm=(600, 1500),
        drill_sfm=(250, 500),
        peck_factor=0.75,
    ),
    "acetal": MaterialInfo(
        key="acetal",
        name="Acetal (Delrin)",
        notes=(
            "Cuts cleanly with sharp tools and makes stringy chips; clear them before they wrap.",
            "Do not dwell. Heat from rubbing melts the surface and relaxes dimensions.",
            "Cut dry. No coolant.",
        ),
        max_stepdown_factor=0.5,
        default_stepdown_factor=0.45,
        mill_sfm=(500, 900),
        drill_sfm=(200, 400),
        peck_factor=1.0,
    ),
    "hdpe": MaterialInfo(
        key="hdpe",
        name="HDPE",
        notes=(
            "Soft and gummy: use very sharp, polished cutters and a healthy chip load.",
            "Long chips wrap the tool and re-cut chips melt. Keep clearing them.",
            "Cut dry. No coolant.",
        ),
        max_stepdown_factor=1.0,
        default_stepdown_factor=0.5,
        mill_sfm=(500, 900),
        drill_sfm=(200, 400),
        peck_factor=0.75,
    ),
    "acrylic": MaterialInfo(
        key="acrylic",
        name="Acrylic (PMMA)",
        notes=(
            "Brittle: cracks and chips if fed too hard or if a drill grabs on breakthrough.",
            "Melts if rubbed or if chips are re-cut. Keep feeding and clear chips continuously.",
            "Support the part fully and take shallow passes. Cut dry. No coolant.",
        ),
        max_stepdown_factor=0.5,
        default_stepdown_factor=0.3,
        mill_sfm=(350, 700),
        drill_sfm=(150, 300),
        peck_factor=0.5,
    ),
    "abs": MaterialInfo(
        key="abs",
        name="ABS",
        notes=(
            "Melts and smears easily: keep surface speed moderate and never dwell.",
            "Clear chips from pockets so they are not re-cut and fused back on.",
            "Cut dry. No coolant. Ventilate, hot ABS gives off fumes.",
        ),
        max_stepdown_factor=0.5,
        default_stepdown_factor=0.35,
        mill_sfm=(400, 800),
        drill_sfm=(150, 350),
        peck_factor=0.75,
    ),
}

# End mill chip load per tooth by cutter diameter: (diameter up to, low, high)
CHIP_LOAD: tuple[tuple[float, float, float], ...] = (
    (0.040, 0.0003, 0.0008),
    (0.080, 0.0007, 0.0015),
    (0.150, 0.0012, 0.0025),
    (0.200, 0.0016, 0.0035),
    (math.inf, 0.0020, 0.0045),
)

# Drill feed per revolution by diameter: (diameter up to, in/rev)
DRILL_IPR: tuple[tuple[float, float], ...] = (
    (0.100, 0.0020),
    (0.140, 0.0030),
    (0.180, 0.0035),
    (0.220, 0.0040),
    (0.260, 0.0050),
    (math.inf, 0.0060),
)

SPOT_IPR = 0.002
PLUNGE_FRACTION = 0.33  # of feed, for end mills (must stay <= MAX_PLUNGE_FRACTION)
MAX_PLUNGE_FRACTION = 0.40
_SPEED_POSITION = 0.35  # where in each range the starting value sits (0 = low end)


def _floor(value: float, places: int) -> float:
    scale = 10**places
    return math.floor(value * scale + 1e-9) / scale


def _within(bounds: tuple[float, float]) -> float:
    low, high = bounds
    return low + _SPEED_POSITION * (high - low)


def _rpm_for(sfm: float, diameter: float) -> int:
    return machine.clamp_rpm(round(sfm * 12 / (math.pi * diameter), -2))


def chip_load_range(diameter: float) -> tuple[float, float]:
    """End mill chip load per tooth (low, high) for a cutter diameter."""
    for limit, low, high in CHIP_LOAD:
        if diameter <= limit:
            return low, high
    raise ValueError(f"Invalid diameter {diameter}")


def drill_feed_per_rev(diameter: float) -> float:
    for limit, ipr in DRILL_IPR:
        if diameter <= limit:
            return ipr
    raise ValueError(f"Invalid diameter {diameter}")


def max_stepdown(material: Material, diameter: float) -> float:
    """Dry step-down cap in inches for a flat or ball end mill."""
    return MATERIALS[material].max_stepdown_factor * diameter


def starting_cutting_data(kind: str, diameter: float, flutes: int, material: Material) -> CuttingData:
    """Conservative dry starting values, always inside the spindle and feed limits.

    Drills and spot drills: feed = plunge = rpm x feed per rev, stepover 0.
    """
    if diameter <= 0 or flutes < 1:
        raise ValueError(f"Invalid cutter: diameter {diameter}, flutes {flutes}")
    info = MATERIALS[material]

    if kind in ("drill", "spot"):
        rpm = _rpm_for(_within(info.drill_sfm), diameter)
        ipr = drill_feed_per_rev(diameter) if kind == "drill" else SPOT_IPR
        feed = _floor(machine.clamp_feed(rpm * ipr), 1)
        if kind == "drill":
            peck = _floor(diameter * min(info.peck_factor, machine.MAX_PECK_FACTOR), 4)
            return CuttingData(rpm=rpm, feed=feed, plunge=feed, stepdown=peck, stepover=0.0, peck=peck)
        return CuttingData(
            rpm=rpm, feed=feed, plunge=feed, stepdown=_floor(diameter / 2, 4), stepover=0.0
        )

    if kind not in ("flat", "ball", "chamfer"):
        raise ValueError(f"Unknown tool kind {kind!r}")

    rpm = _rpm_for(_within(info.mill_sfm), diameter)
    chip = _within(chip_load_range(diameter))
    if kind == "chamfer":
        chip *= 0.6  # the cut is near the small tip, so the effective diameter is less
    wanted = rpm * flutes * chip
    if wanted > machine.FEED_MAX:
        # Slow the spindle rather than thin the chip, so the plastic does not melt.
        rpm = machine.clamp_rpm(math.floor(machine.FEED_MAX / (flutes * chip) / 100) * 100)
    feed = _floor(machine.clamp_feed(rpm * flutes * chip), 1)
    fraction = 0.40 if material == "wax" else PLUNGE_FRACTION
    plunge = _floor(feed * fraction, 1)

    if kind == "flat":
        factor, stepover = info.default_stepdown_factor, 0.40
    elif kind == "ball":
        factor, stepover = info.default_stepdown_factor, 0.10  # fine raster for surfacing
    else:
        factor, stepover = info.default_stepdown_factor, 0.25
    return CuttingData(
        rpm=rpm,
        feed=feed,
        plunge=plunge,
        stepdown=_floor(diameter * factor, 4),
        stepover=_floor(diameter * stepover, 4),
    )
