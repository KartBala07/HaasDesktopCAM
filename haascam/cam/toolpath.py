"""One operation on one feature -> moves, with a self check of the result."""

from __future__ import annotations

import math
from collections import defaultdict

import shapely

from .. import machine
from ..models import CuttingData, Feature, Finding, Tool
from . import forms, holes, milling
from .common import Refusal, radius
from .geom import Ctx
from .moves import Cycle, Move, Path

FEATURE_KINDS = {
    "face": ("contour",),
    "spot": ("hole",),
    "drill": ("hole",),
    "bore": ("hole",),
    "pocket": ("pocket", "step"),
    "pocket_rest": ("pocket", "step"),
    "contour": ("contour",),
    "chamfer": ("chamfer",),
    "surface": ("surface",),
}
TOOL_KINDS = {
    "face": ("flat",),
    "spot": ("spot", "chamfer"),
    "drill": ("drill",),
    "bore": ("flat",),
    "pocket": ("flat",),
    "pocket_rest": ("flat",),
    "contour": ("flat",),
    "chamfer": ("chamfer", "spot"),
    "surface": ("flat", "ball"),
}


def check_tool(ctx: Ctx, tool: Tool) -> None:
    if not tool.enabled:
        raise Refusal(f"T{tool.t} is disabled in the tool library")
    if tool.h != tool.t:
        raise Refusal(f"T{tool.t} uses H{tool.h}; H must equal T before it can be used")
    if tool.shank_diameter > machine.ER11_MAX_SHANK + 1e-6:
        raise Refusal(f"T{tool.t} shank does not fit the ER11 collet")
    need = ctx.settings.fixture_height + ctx.stock[2] + ctx.settings.clearance_z
    if machine.SPINDLE_NOSE_MAX - tool.stickout < need - 1e-9:
        raise Refusal(f"T{tool.t} cannot clear the stock: it needs {need:.2f} in under the tool but the "
                      f"machine gives {machine.SPINDLE_NOSE_MAX - tool.stickout:.2f} in")


def build(ctx: Ctx, kind: str, feature: Feature, tool: Tool, params: CuttingData,
          prior_radius: float | None = None, rough: tuple[Tool, CuttingData] | None = None,
          spot: tuple[float, bool] | None = None) -> tuple[list, list[Finding]]:
    """Moves and notes for one operation on one feature. Raises Refusal.

    prior_radius: the smallest pocket cutter already used here (rest machining).
    rough: the flat tool that already roughed this surface (ball finishing).
    spot: (current stock surface, whether the stock above the hole is already cut).
    """
    key = (kind, feature.model_dump_json(), tool.model_dump_json(), params.model_dump_json(),
           prior_radius, rough and (rough[0].model_dump_json(), rough[1].model_dump_json()), spot)
    found = ctx.paths.get(key)
    if found is None:
        try:
            found = _build(ctx, kind, feature, tool, params, prior_radius, rough, spot)
        except Refusal as exc:
            found = exc
        except (ValueError, ArithmeticError, IndexError, shapely.errors.GEOSException) as exc:
            found = Refusal(f"the geometry could not be processed ({type(exc).__name__})")
        ctx.paths[key] = found
    if isinstance(found, Refusal):
        raise type(found)(*found.args)
    items, notes = found
    return items, [n.model_copy(update={"feature_id": n.feature_id or feature.id}) for n in notes]


def _build(ctx, kind, feature, tool, params, prior_radius, rough, spot):
    if ctx.broken:
        raise Refusal(ctx.broken)
    if feature.kind not in FEATURE_KINDS.get(kind, ()):
        raise Refusal(f"a {kind} operation does not apply to a {feature.kind}")
    if tool.kind not in TOOL_KINDS[kind]:
        raise Refusal(f"a {tool.kind} tool cannot do a {kind} operation")
    check_tool(ctx, tool)
    params = params.model_copy(update={"feed": min(params.feed, machine.FEED_MAX),
                                       "plunge": min(params.plunge, machine.FEED_MAX)})
    s = ctx.settings
    path = Path(s.clearance_z, s.retract_z, params.feed, params.plunge)

    if kind == "drill":
        items, notes = holes.drill(ctx, feature, tool, params)
    elif kind == "spot":
        items, notes = holes.spot(ctx, feature, tool, params, *(spot or (ctx.part_top, False)))
    else:
        if kind == "bore":
            notes = holes.bore(ctx, path, feature, tool, params)
        elif kind == "face":
            notes = milling.face(ctx, path, tool, params)
        elif kind == "pocket":
            notes = milling.pocket(ctx, path, feature, tool, params)
        elif kind == "pocket_rest":
            notes = milling.pocket_rest(ctx, path, feature, tool, params, prior_radius)
        elif kind == "contour":
            notes = milling.contour(ctx, path, tool, params)
        elif kind == "chamfer" and feature.center is not None and feature.diameter:
            notes = holes.countersink(ctx, path, feature, tool, params)
        elif kind == "chamfer":
            notes = forms.chamfer(ctx, path, feature, tool, params)
        elif tool.kind == "flat":
            notes = forms.surface_rough(ctx, path, feature, tool, params)
        else:
            if rough is None:
                raise Refusal("ball finishing needs the surface to be roughed with a flat tool first")
            roughing, _ = build(ctx, "surface", feature, *rough)
            notes = forms.surface_finish(ctx, path, feature, tool, params, roughing, radius(rough[0]))
        items = path.items
    verify(ctx, kind, tool, items)
    return items, notes


def verify(ctx: Ctx, kind: str, tool: Tool, items: list) -> None:
    """Last line of defence inside CAM: limits for every move, no gouging for flat cutters."""
    x0, x1, y0, y1 = ctx.window
    lines = defaultdict(list)
    previous = None
    for item in items:
        if not (x0 - 1e-6 <= item.x <= x1 + 1e-6 and y0 - 1e-6 <= item.y <= y1 + 1e-6):
            raise Refusal("the toolpath would leave the machine travel")
        if item.z < ctx.z_limit - 1e-6:
            if ctx.settings.workholding == "vise":
                raise Refusal("the toolpath would go below the vise jaw tops")
            raise Refusal("the toolpath would cut too deep into the spoilboard")
        if isinstance(item, Cycle):
            previous = None
            continue
        if item.kind == "rapid" and item.z < ctx.settings.retract_z - 1e-9:
            raise Refusal("internal error: rapid move below the retract plane")
        if item.kind == "arc":
            rho = math.hypot(item.x - item.cx, item.y - item.cy)
            if not (x0 - 1e-6 <= item.cx - rho and item.cx + rho <= x1 + 1e-6
                    and y0 - 1e-6 <= item.cy - rho and item.cy + rho <= y1 + 1e-6):
                raise Refusal("the toolpath would leave the machine travel")
        if tool.kind == "flat" and item.kind != "rapid" and item.level < ctx.part_top - 1e-6:
            if item.kind == "arc":
                rho = math.hypot(item.x - item.cx, item.y - item.cy)
                start = math.atan2(item.y - item.cy, item.x - item.cx)
                lines[round(item.level, 4)].append(
                    [(item.cx + rho * math.cos(start + i * math.pi / 36),
                      item.cy + rho * math.sin(start + i * math.pi / 36)) for i in range(73)])
            elif previous is not None:
                lines[round(item.level, 4)].append([(previous.x, previous.y), (item.x, item.y)])
        previous = item
    r = radius(tool)
    for level, pieces in lines.items():
        geometry = shapely.multilinestrings([shapely.linestrings(p) for p in pieces])
        if ctx.forbidden(level).distance(geometry) < r - 0.0015:
            raise Refusal("the generated path would cut into the part")


__all__ = ["build", "check_tool", "verify", "Move", "Cycle", "FEATURE_KINDS", "TOOL_KINDS"]
