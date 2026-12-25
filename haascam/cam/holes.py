"""Spot, drill, helical bore and countersink toolpaths."""

from __future__ import annotations

import math

from shapely.geometry import Point

from .. import machine
from ..models import CuttingData, Feature, Tool
from ..tools import effective_diameter
from .common import (DRILL_MATCH, MAX_STEPOVER, SLOT_FEED, TAN_RAMP, WALL_ALLOWANCE, Refusal,
                     TooShort, finding, radius)
from .geom import Ctx, Hole
from .moves import Cycle, Path


def check_depth(ctx: Ctx, tool: Tool, z_min: float) -> None:
    """Refuse a depth the tool, the spoilboard or the Z travel does not allow."""
    if z_min < ctx.z_limit - 1e-6:
        if ctx.settings.workholding == "vise":
            raise Refusal(f"Z{z_min:.3f} is below the vise jaw top Z{ctx.z_limit:.3f}")
        raise Refusal(f"Z{z_min:.3f} is below the spoilboard limit Z{ctx.z_limit:.3f}")
    if -z_min > tool.flute_length + 1e-6:
        raise TooShort(f"depth {-z_min:.3f} in is more than the {tool.flute_length:.3f} in flute "
                       f"length of T{tool.t}", -z_min)
    tip = ctx.settings.fixture_height + ctx.stock[2] + z_min + tool.stickout
    if tip < machine.SPINDLE_NOSE_MIN - 1e-9:
        raise Refusal(f"T{tool.t} cannot reach Z{z_min:.3f}: the spindle would run out of Z travel")


def _column_clear(ctx: Ctx, hole: Hole, z: float, r: float) -> None:
    if ctx.forbidden(z).distance(Point(hole.x, hole.y)) < r - 0.0015:
        raise Refusal("part material is in the way above the bottom of the hole")


def _drill_point(tool: Tool) -> float:
    angle = tool.tip_angle or 118.0
    return effective_diameter(tool) / 2 / math.tan(math.radians(angle / 2))


def drill_target(ctx: Ctx, hole: Hole, tool: Tool) -> tuple[float, list]:
    """Depth of the drill tip for this hole, with any warnings about it."""
    point = _drill_point(tool)
    notes = []
    if hole.through:
        exit_z = hole.bottom
        tip = exit_z - ctx.breakthrough - point
        limit = ctx.z_limit
        if hole.below is not None:
            limit = max(limit, hole.below)
        if tip < limit - 1e-9:
            tip = limit
            if tip > exit_z - point + 1e-6:
                below = "the jaw top" if ctx.settings.workholding == "vise" else "the spoilboard"
                notes.append(finding(
                    "warning", "hole-may-not-break-through",
                    f"{below.capitalize()} or a surface below limits the drill depth, so this through "
                    "hole may keep a thin skin at the bottom. Check it and ream by hand if needed."))
    elif hole.tip is not None:
        tip = max(hole.bottom - point, hole.tip)
    else:
        tip = hole.bottom
    return tip, notes


def drill(ctx: Ctx, feature: Feature, tool: Tool, params: CuttingData):
    if tool.kind != "drill":
        raise Refusal("a drill cycle needs a twist drill")
    hole = ctx.hole(feature)
    if hole.counterbore:
        raise Refusal("a counterbore has a flat shoulder, so it is bored, not drilled")
    dia = effective_diameter(tool)
    if abs(dia - 2 * hole.r) > DRILL_MATCH + 1e-9:
        raise Refusal(f"drill {dia:.4f} in does not match the {2 * hole.r:.4f} in hole")
    tip, notes = drill_target(ctx, hole, tool)
    check_depth(ctx, tool, tip)
    _column_clear(ctx, hole, hole.bottom + 0.0005, hole.r)
    peck = min(params.peck or params.stepdown, dia * machine.MAX_PECK_FACTOR)
    deep = -tip > dia + 1e-9
    cycle = Cycle(83 if deep else 81, hole.x, hole.y, tip, ctx.settings.retract_z,
                  peck if deep else None, params.feed)
    return [cycle], notes


def spot(ctx: Ctx, feature: Feature, tool: Tool, params: CuttingData, surface: float, cleared: bool):
    """Spot a hole on the stock as it is now.

    surface: top of the stock above an untouched hole. cleared: the counterbore or pocket
    above the hole is already cut, so the spot has to reach down to the hole itself.
    """
    if tool.kind not in ("spot", "chamfer") or not tool.tip_angle:
        raise Refusal("spotting needs a spot drill")
    hole = ctx.hole(feature)
    if hole.counterbore:
        raise Refusal("a counterbore is bored, not drilled, so it is not spotted")
    mouth_dia = min(0.8 * 2 * hole.r, 0.15, 0.9 * effective_diameter(tool))
    if mouth_dia <= tool.tip_diameter + 0.005:
        raise Refusal("the spot drill tip is too wide for this hole")
    depth = (mouth_dia - tool.tip_diameter) / 2 / math.tan(math.radians(tool.tip_angle / 2))
    if cleared and hole.mouth < ctx.part_top - 0.003:
        if ctx.forbidden(hole.mouth + 0.0005).distance(Point(hole.x, hole.y)) < radius(tool) + 0.002:
            raise Refusal("the recess above this hole is already cut and the spot drill would rub its walls")
        surface = hole.mouth
    else:  # the material above is still there (and is removed later), or the hole starts on top
        _column_clear(ctx, hole, hole.mouth + 0.0005, mouth_dia / 2)
    z = surface - depth
    check_depth(ctx, tool, z)
    return [Cycle(81, hole.x, hole.y, z, ctx.settings.retract_z, None, params.feed)], []


def bore(ctx: Ctx, path: Path, feature: Feature, tool: Tool, params: CuttingData):
    """Helical bore: concentric roughing that leaves no core, then a finishing helix."""
    if tool.kind != "flat":
        raise Refusal("a helical bore needs a flat end mill")
    hole = ctx.hole(feature)
    r = radius(tool)
    if 2 * r > 0.8 * 2 * hole.r + 1e-6:
        raise Refusal(f"T{tool.t} is larger than 0.8 x the {2 * hole.r:.3f} in hole")
    notes = []
    if hole.through:
        floor = hole.bottom - ctx.breakthrough
        if hole.below is not None:
            floor = max(floor, hole.below)
    else:
        floor = hole.bottom
    check_depth(ctx, tool, floor)
    _column_clear(ctx, hole, hole.bottom + 0.0005, hole.r)

    final = hole.r - r
    outer = max(final - WALL_ALLOWANCE, final / 2)
    step = min(params.stepover, MAX_STEPOVER * 2 * r)
    if outer <= 0.9 * r:
        rings = [outer]
    else:
        inner = 0.8 * r
        count = max(1, math.ceil((outer - inner) / step - 1e-9))
        rings = [inner + (outer - inner) * i / count for i in range(count + 1)]
    start_z = 0.02
    for number, rho in enumerate([*rings, final]):
        if rho < 0.002:
            raise Refusal(f"T{tool.t} is too close to the hole size to move in a helix")
        pitch = min(params.stepdown, 2 * math.pi * rho * TAN_RAMP)
        turns = max(1, math.ceil((start_z - floor) / pitch - 1e-9))
        engaged = SLOT_FEED if number == 0 else 1.0
        # the programmed feed is at the tool centre; the edge moves faster on an inside circle
        feed = params.feed * engaged * max(0.4, rho / (rho + r))
        path.level = floor
        path.goto(hole.x + rho, hole.y)
        path.down(start_z)
        for turn in range(1, turns + 1):
            path.circle(hole.x, hole.y, start_z + (floor - start_z) * turn / turns, feed)
        path.circle(hole.x, hole.y, floor, feed)
        path.feed(hole.x + max(rho - 0.01, 0.0), hole.y)  # ease off the wall before lifting
        path.retract()
    path.level = None
    return notes


def countersink(ctx: Ctx, path: Path, feature: Feature, tool: Tool, params: CuttingData):
    """Cut a conical hole entry with a V tool of the same angle.

    The feature's diameter is the outer (top) diameter and z_top/z_bottom the cone's extent.
    """
    if tool.kind not in ("chamfer", "spot") or not tool.tip_angle:
        raise Refusal("a countersink needs a chamfer mill or spot drill")
    if feature.center is None or not feature.diameter or not feature.cone_angle:
        raise Refusal("the countersink has no centre, diameter or angle")
    if abs(feature.cone_angle - tool.tip_angle) > 3.0:
        raise Refusal(f"countersink angle {feature.cone_angle:.0f} deg does not match "
                      f"the {tool.tip_angle:.0f} deg tool")
    x, y = feature.center
    outer, surface = feature.diameter / 2, feature.z_top
    tan = math.tan(math.radians(tool.tip_angle / 2))
    inner = outer - (feature.z_top - feature.z_bottom) * tan
    tip_r = tool.tip_diameter / 2
    tool_r = radius(tool)
    if inner <= tip_r or surface > 1e-6:
        raise Refusal("the countersink dimensions are not usable")
    if outer <= tool_r - 0.002:
        rho = 0.0
    else:
        rho = inner - tip_r - 0.005
        if rho <= 0.002 or rho + tool_r < outer + 0.003:
            raise Refusal(f"T{tool.t} is too small for this countersink")
    z = surface - (outer - rho - tip_r) / tan
    check_depth(ctx, tool, z)
    # the whole V profile must miss the part at every height
    for i in range(9):
        h = z + 0.001 + (surface + 0.001 - z) * i / 8
        reach = min(tip_r + (h - z) * tan, tool_r)
        if ctx.forbidden(h).distance(Point(x, y)) < rho + reach - 0.003:
            raise Refusal("the countersink tool would cut into the part")
    path.level = z
    path.goto(x + rho, y)
    if rho == 0.0:
        path.down(z, params.plunge)
    else:
        path.down(0.02)
        turns = max(1, math.ceil((0.02 - z) / (2 * math.pi * rho * TAN_RAMP)))
        for turn in range(1, turns + 1):
            path.circle(x, y, 0.02 + (z - 0.02) * turn / turns, params.feed)
        path.circle(x, y, z, params.feed)
        path.feed(x, y)
    path.retract()
    path.level = None
    return []
