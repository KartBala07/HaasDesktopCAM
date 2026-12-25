"""Facing, pocket, step, rest and contour toolpaths.

Every cutting depth is cleared inside `ctx.free(...)`: the area the tool centre may occupy
without its cutting edge crossing the forbidden projection of the part.
"""

from __future__ import annotations

import math

import shapely
from shapely.geometry import LineString, Point, Polygon, box
from shapely.geometry.polygon import orient
from shapely.ops import unary_union

from ..models import CuttingData, Feature, Tool
from .common import (FLOOR_ALLOWANCE, MARGIN, MAX_STEPOVER, MIN_FRAME, MIN_FRAME_AREA,
                     QUAD_SEGS, SLOT_FEED, WALL_ALLOWANCE, Refusal, finding, levels, radius)
from .geom import Ctx, Loop, polygons
from .holes import check_depth
from .moves import Path


def make_loop(ring) -> Loop:
    return Loop(LineString(ring).simplify(1.5e-4).coords)


def same_loop(path: Path, ring) -> Loop:
    """The loop for this ring, reusing the exact vertices of a matching ring at another depth.

    Without this, identical outlines are simplified from different start points and leave
    hair-thin slivers that the next level then meets at double depth.
    """
    loop = make_loop(ring.coords)
    if loop.length <= 0 or len(loop.points) < 3:
        return loop
    line = loop.line()
    clockwise = not shapely.is_ccw(line)
    for bounds, other in path.rings:
        if (max(abs(a - b) for a, b in zip(bounds, line.bounds)) < 5e-4
                and line.hausdorff_distance(other.line()) < 4e-4):
            if shapely.is_ccw(other.line()) != clockwise:
                return other
            return Loop(other.points[::-1])
    path.rings.append((line.bounds, loop))
    return loop


def region_of(feature: Feature):
    shapes = [Polygon(p.outer) for p in feature.region if len(p.outer) >= 3]
    shapes = [s if s.is_valid else s.buffer(0) for s in shapes]
    if not shapes or unary_union(shapes).area <= 1e-6:
        raise Refusal("the feature has no area to clear")
    return unary_union(shapes)


def stepover_of(tool: Tool, params: CuttingData) -> float:
    dia = 2 * radius(tool)
    return min(max(params.stepover, 0.05 * dia), MAX_STEPOVER * dia)


def _clear_of_stock(ctx: Ctx, p, r: float) -> float:
    """How far outside the stock footprint the point is beyond the cutter radius."""
    outside = max(-p[0], p[0] - ctx.stock[0], -p[1], p[1] - ctx.stock[1])
    return outside - r - 0.01


def _outside_start(ctx: Ctx, loop: Loop, r: float) -> float | None:
    best, found = 0.0, None
    samples = int(min(400, max(16, loop.length / 0.05)))
    spots = [(loop.cum[i], p) for i, p in enumerate(loop.points)]
    spots += [(loop.length * i / samples, loop.at(loop.length * i / samples)) for i in range(samples)]
    for s, p in spots:
        room = _clear_of_stock(ctx, p, r)
        if room >= best:
            best, found = room, s
    return found


def _nodes(root: Polygon, step: float, outer_first: bool):
    """Concentric inward offsets of `root`, ordered inside-out (or outside-in)."""
    stack = [(root, False)]
    while stack:
        node, expanded = stack.pop()
        if expanded:
            yield node
            continue
        children = polygons(node.buffer(-step, quad_segs=8))
        if outer_first:
            yield node
            stack.extend((c, False) for c in children)
        else:
            stack.append((node, True))
            stack.extend((c, False) for c in children)


def clear_level(ctx: Ctx, path: Path, tool: Tool, params: CuttingData, allowed, z: float,
                z_prev: float, outside_first: bool, engagement: float = 1.0) -> list[LineString]:
    """Clear `allowed` (tool centre area) at depth z. Returns the loops actually cut."""
    r = radius(tool)
    step = stepover_of(tool, params)
    done: list[LineString] = []
    path.level = z
    for component in polygons(allowed):
        cover = component.buffer(2e-4)
        shapely.prepare(cover)
        cutting = False
        for node in _nodes(component, step, outside_first):
            # climb milling: walls on the right; reversed when working inward from open sides
            shaped = orient(node, -1.0 if outside_first else 1.0)
            for ring in [shaped.exterior, *shaped.interiors]:
                loop = same_loop(path, ring)
                if loop.length < 0.02:
                    continue
                feed = params.feed * engagement
                if cutting:
                    s, gap = loop.nearest((path.x, path.y))
                    target = loop.at(s)
                    if gap <= 4 * r and (gap < 1e-5 or cover.covers(LineString([(path.x, path.y), target]))):
                        link = feed * (SLOT_FEED if gap > 1.5 * step else 1.0)
                        path.feed(*target, z, link)
                        path.follow(loop, s, s + loop.length, feed)
                        done.append(loop.line())
                        continue
                start = _outside_start(ctx, loop, r) if outside_first else None
                if start is not None:
                    path.goto(*loop.at(start))
                    path.down(z)
                    path.follow(loop, start, start + loop.length, feed * SLOT_FEED)
                else:
                    if loop.length < 0.25 * 2 * r:
                        continue  # too short to ramp into without plunging
                    path.goto(*loop.at(0.0))
                    path.down(min(z_prev + 0.02, ctx.settings.retract_z))
                    s = path.ramp(loop, 0.0, z, params.feed * SLOT_FEED)
                    path.follow(loop, s, s + loop.length, feed * SLOT_FEED)
                done.append(loop.line())
                cutting = True
    path.retract()
    path.level = None
    return done


def pocket_setup(ctx: Ctx, feature: Feature, tool: Tool):
    """(floor depth, open sides, bound for the cutting edge, bound for the tool centre)."""
    if tool.kind != "flat":
        raise Refusal("pockets and steps need a flat end mill")
    floor = feature.z_bottom
    if feature.through:
        floor = ctx.bottom - ctx.breakthrough
    if floor >= -1e-6:
        raise Refusal("the floor is not below the stock top")
    check_depth(ctx, tool, floor)
    r = radius(tool)
    region = region_of(feature)
    is_open = feature.open_sides or feature.kind == "step"

    def bound(allowance: float, cutter: float = r):
        if is_open:
            return _open_bound(ctx, region, cutter)
        return region.buffer(-(cutter + allowance) + 2e-4, quad_segs=QUAD_SEGS)

    return floor, is_open, region, bound


def _open_bound(ctx: Ctx, region, r: float):
    """Tool centres for an area open to the outside: just past the stock, not out where the
    clamps and vises are."""
    reach = r + 0.04
    beside = box(-reach, -reach, ctx.stock[0] + reach, ctx.stock[1] + reach)
    return region.buffer(ctx.settings.margin_xy + 2 * r + 0.05, quad_segs=8).intersection(beside)


def pocket(ctx: Ctx, path: Path, feature: Feature, tool: Tool, params: CuttingData):
    floor, is_open, region, bound = pocket_setup(ctx, feature, tool)
    r = radius(tool)
    final = ctx.free(bound(0.0), floor, r)
    if not polygons(final):
        raise Refusal(f"T{tool.t} does not fit into this area")
    two_stage = -floor > 0.03 and not feature.through
    rough_floor = floor + FLOOR_ALLOWANCE if two_stage else floor

    previous = 0.0
    cut: list[LineString] = []  # loops cut at the deepest level: the only safe places to step down
    for z in levels(0.0, rough_floor, params.stepdown):
        allowed = ctx.free(bound(WALL_ALLOWANCE), z, r, WALL_ALLOWANCE)
        cut = clear_level(ctx, path, tool, params, allowed, z, previous, is_open)
        previous = z
    if two_stage:  # floor finish
        allowed = ctx.free(bound(WALL_ALLOWANCE), floor, r, WALL_ALLOWANCE)
        cut = clear_level(ctx, path, tool, params, allowed, floor, previous, is_open)

    # wall finish, stepping down
    finish_levels = levels(0.0, floor, params.stepdown)
    previous = 0.0
    for z in finish_levels:
        for component in polygons(ctx.free(bound(0.0), z, r)):
            shaped = orient(component, 1.0)
            for ring in [shaped.exterior, *shaped.interiors]:
                _finish_ring(ctx, path, tool, params, component, same_loop(path, ring), cut,
                             z, previous, is_open)
        previous = z

    notes = []
    reach = unary_union([p.buffer(r + 2 * MARGIN, quad_segs=QUAD_SEGS) for p in polygons(final)])
    missed = region.difference(ctx.forbidden(floor).buffer(0.003)).difference(reach)
    if any(p.area > 0.004 and not p.buffer(-0.02).is_empty for p in polygons(missed)):
        notes.append(finding("info", "pocket-corners-left",
                             f"T{tool.t} cannot reach every part of this area on its own."))
    return notes


def _finish_ring(ctx, path, tool, params, component, loop, cut, z, z_prev, is_open) -> None:
    if loop.length < 0.02:
        return
    r = radius(tool)
    path.level = z
    start = _outside_start(ctx, loop, r) if is_open else None
    if start is not None:
        path.goto(*loop.at(start))
        path.down(z)
        path.follow(loop, start, start + loop.length)
    else:
        lead = None  # a point already roughed, to step down in and feed out to the wall from
        here = Point(loop.points[0])
        for ring in sorted(cut, key=here.distance):
            near = ring.interpolate(ring.project(here))
            if component.buffer(2e-4).covers(LineString([near, here])) and near.distance(here) < 0.15:
                lead = (near.x, near.y)
                break
        if lead is not None:
            path.goto(*lead)
            path.down(z)
            path.feed(*loop.points[0])
            path.follow(loop, 0.0, loop.length)
            path.feed(*lead)
        elif loop.length >= 0.5 * r:
            path.goto(*loop.points[0])
            path.down(min(z_prev + 0.02, ctx.settings.retract_z))
            s = path.ramp(loop, 0.0, z, params.feed * SLOT_FEED)
            path.follow(loop, s, s + loop.length, params.feed * SLOT_FEED)
    path.retract()
    path.level = None


def pocket_rest(ctx: Ctx, path: Path, feature: Feature, tool: Tool, params: CuttingData,
                prior_radius: float | None):
    """Clear what a larger cutter of `prior_radius` could not reach."""
    if prior_radius is None:
        return pocket(ctx, path, feature, tool, params)
    floor, is_open, region, bound = pocket_setup(ctx, feature, tool)
    r = radius(tool)
    if r >= prior_radius - 1e-6:
        return []
    mine = ctx.free(bound(0.0), floor, r)
    if not polygons(mine):
        raise Refusal(f"T{tool.t} does not fit into this area")
    prior_bound = bound(0.0, prior_radius)
    before = unary_union([p.buffer(prior_radius, quad_segs=QUAD_SEGS)
                          for p in polygons(ctx.free(prior_bound, floor, prior_radius))])
    reach = unary_union([p.buffer(r, quad_segs=QUAD_SEGS) for p in polygons(mine)])
    left = reach.difference(before.buffer(0.001)).intersection(region.buffer(0.001))
    left = [p for p in polygons(left) if not p.buffer(-0.0015).is_empty]
    if not left:
        return []
    centres = mine.intersection(unary_union(left).buffer(0.9 * r, quad_segs=8))
    previous = 0.0
    for z in levels(0.0, floor, params.stepdown):
        clear_level(ctx, path, tool, params, centres, z, previous, False, SLOT_FEED)
        previous = z
    return []


def face(ctx: Ctx, path: Path, tool: Tool, params: CuttingData):
    """Zigzag the stock top down to the part top."""
    if tool.kind != "flat":
        raise Refusal("facing needs a flat end mill")
    if ctx.ta <= 1e-6:
        raise Refusal("there is no top allowance to face off")
    check_depth(ctx, tool, ctx.part_top)
    r = radius(tool)
    sx, sy = ctx.stock[0], ctx.stock[1]
    x0, x1, y0, y1 = ctx.window
    xa, xb = max(-r - 0.05, x0), min(sx + r + 0.05, x1)
    ya, yb = max(min(0.8 * r, sy / 2), y0), min(max(sy - 0.8 * r, sy / 2), y1)
    step = stepover_of(tool, params)
    if xa > r or xb < sx - r or ya > r or yb < sy - r:
        raise Refusal("the stock is larger than the travel, so it cannot be faced")
    count = max(1, math.ceil((yb - ya) / step - 1e-9)) + 1
    rows = [ya + (yb - ya) * i / max(count - 1, 1) for i in range(count)]
    previous = 0.0
    for z in levels(0.0, ctx.part_top, params.stepdown):
        path.level = z
        ends = [xa, xb]
        path.goto(xa, rows[0])
        if _clear_of_stock(ctx, (xa, rows[0]), r) >= 0:
            path.down(z)
        else:  # no room to start in air: ramp in along the first pass
            path.down(previous + 0.02)
            s = path.ramp(Loop.out_and_back([(xa, rows[0]), (xb, rows[0])]), 0.0, z,
                          params.feed * SLOT_FEED)
            path.follow(Loop.out_and_back([(xa, rows[0]), (xb, rows[0])]), s, _next_start(s, xb - xa))
        for i, y in enumerate(rows):
            if i:
                path.feed(ends[0], y, z)  # step over, clear of the stock in X when travel allows
            path.feed(ends[1], y, z, params.feed * (SLOT_FEED if i == 0 else 1.0))
            ends.reverse()
        path.retract()
        path.level = None
        previous = z
    return []


def _next_start(s: float, width: float) -> float:
    """Arc length of the next return to the start of an out-and-back pass."""
    return math.ceil(s / (2 * width) - 1e-9) * 2 * width


# contour ---------------------------------------------------------------------


def _frame(ctx: Ctx, loop: Loop, r: float) -> list:
    """Pieces of stock left outside the contour slot that are big enough to hold a tab."""
    slot_outer = Polygon(loop.points).buffer(r, quad_segs=8)
    rest = box(0, 0, ctx.stock[0], ctx.stock[1]).difference(slot_outer)
    return [p for p in polygons(rest) if p.area >= MIN_FRAME_AREA and not p.buffer(-0.45 * MIN_FRAME).is_empty]


def _tab_positions(ctx: Ctx, loop: Loop, r: float, count: int, half: float):
    """Arc lengths of tab centres: evenly spaced, preferring straight places with stock to hold."""
    footprint = ctx.footprint
    shapely.prepare(footprint)
    frame = unary_union(_frame(ctx, loop, r))
    shapely.prepare(frame)
    total = loop.length
    number = 240 if total < 24 else int(total * 10)

    def heading(s):
        a, b = loop.at(s - 0.002), loop.at(s + 0.002)
        return math.atan2(b[1] - a[1], b[0] - a[0])

    candidates = []
    for i in range(number):
        s = total * i / number
        p = loop.at(s)
        h = heading(s)
        nx, ny = -math.sin(h), math.cos(h)  # left of a clockwise path points away from the part
        step_in = r + WALL_ALLOWANCE + 0.006
        inner = Point(p[0] - nx * step_in, p[1] - ny * step_in)
        if footprint.distance(inner) > 0.004:
            continue  # nothing at the bottom of the part for a tab to hold
        turns = [abs(math.remainder(heading(s + d) - h, math.tau)) for d in (-half, -half / 2, half / 2, half)]
        framed = frame.intersects(Point(p[0] + nx * (r + 0.01), p[1] + ny * (r + 0.01)))
        candidates.append((s, max(turns) < math.radians(4), framed))
    if not candidates:
        raise Refusal("there is no place on the outline where a holding tab would touch the part")

    def gap(a, b):
        d = abs(a - b) % total
        return min(d, total - d)

    best = None
    for want_framed, want_straight in ((True, True), (True, False), (False, True), (False, False)):
        pool = [s for s, straight, framed in candidates
                if (framed or not want_framed) and (straight or not want_straight)]
        if not pool:
            continue
        for shift in range(8):
            chosen: list[float] = []
            score = 0.0
            for i in range(count):
                target = total * (i + shift / 8) / count
                free = [s for s in pool if all(gap(s, c) >= 2 * half + 0.15 for c in chosen)]
                if not free:
                    break
                pick = min(free, key=lambda s: gap(s, target))
                chosen.append(pick)
                score += gap(pick, target)
            # a tab set that is bunched on one side does not hold a part
            if len(chosen) == count and score / count < total / count * 0.35:
                if best is None or score < best[0]:
                    best = (score, sorted(chosen), want_framed)
        if best:
            return best[1], best[2]
    pool = [s for s, _, _ in candidates]
    chosen = []
    for i in range(count):
        free = [s for s in pool if all(gap(s, c) >= 2 * half + 0.1 for c in chosen)]
        if free:
            chosen.append(min(free, key=lambda s: gap(s, total * i / count)))
    return sorted(chosen), False


def contour(ctx: Ctx, path: Path, tool: Tool, params: CuttingData):
    """Profile the outside of the part, leaving holding tabs: rough 0.010 oversize, then finish."""
    if tool.kind != "flat":
        raise Refusal("the outside contour needs a flat end mill")
    final = ctx.bottom - ctx.breakthrough
    check_depth(ctx, tool, final)
    r = radius(tool)
    outline = polygons(unary_union([Polygon(p.exterior) for p in polygons(ctx.silhouette)]))
    if len(outline) != 1:
        raise Refusal("the part outline is not one single shape")
    def offset(allowance: float) -> Loop:
        grown = outline[0].buffer(r + MARGIN + allowance, quad_segs=QUAD_SEGS)
        return make_loop(orient(Polygon(grown.exterior), -1.0).exterior.coords)

    loop, fine = offset(WALL_ALLOWANCE), offset(0.0)
    if not ctx.window_poly.buffer(1e-6).covers(loop.line()):
        raise Refusal("the outline plus the cutter does not fit inside the machine travel")

    notes = []
    settings = ctx.settings
    vise = settings.workholding == "vise"
    margin = settings.margin_xy
    if not vise and margin <= 2 * r + WALL_ALLOWANCE + 1e-6:
        notes.append(finding(
            "info", "contour-breaks-out",
            f"The stock margin ({margin:.3f} in) is not more than the {2 * r + WALL_ALLOWANCE:.3f} in "
            "outline slot, so the slot breaks out of the edge of the stock."))

    tabs: list[float] = []
    half = (settings.tab_width + 2 * r) / 2
    tab_height = min(settings.tab_height, 0.6 * ctx.height)
    tab_top = ctx.bottom + tab_height
    count = 0 if vise else settings.tabs
    if count:
        room = int(0.6 * loop.length / (2 * half))
        if room < 1:
            raise Refusal("the outline is too short to carry even one holding tab")
        if room < count:
            notes.append(finding("warning", "tabs-reduced",
                                 f"Only {room} tabs of this width fit on the outline instead of {count}."))
            count = room
        tabs, framed = _tab_positions(ctx, loop, r, count, half)
        if len(tabs) < count:
            notes.append(finding("warning", "tabs-reduced",
                                 f"Only {len(tabs)} usable tab places were found instead of {count}."))
        if framed and len(_frame(ctx, loop, r)) > 1:
            notes.append(finding(
                "warning", "tabs-frame-in-pieces",
                "The stock left around the part is in separate pieces. Hold every piece down, or the "
                "tabs will not hold the part."))
        if not framed:  # tabs attached to nothing would let the part fly out: blocks export
            needed = math.ceil((2 * r + WALL_ALLOWANCE + MIN_FRAME) * 1000 - 1e-6) / 1000
            notes.append(finding(
                "error", "tabs-no-frame",
                f"The T{tool.t} slot leaves no stock around the part for the holding tabs to hold on "
                f"to. Raise the stock margin to at least {needed:.3f} in, or turn tabs off and tape "
                "the whole bottom face down."))
    else:
        if not vise:
            notes.append(finding("warning", "no-tabs",
                                 "Holding tabs are off: the part comes free on the last pass. Hold the "
                                 "bottom face down (double-sided tape) or turn tabs on."))

    step = params.stepdown
    if tabs:
        depths = levels(0.0, tab_top, step) + levels(tab_top, final, step)
    else:
        depths = levels(0.0, final, step)
    continuous = [z for z in depths if not tabs or z >= tab_top - 1e-9]
    tabbed = [z for z in depths if z not in continuous]

    path.level = final
    s = 0.0
    previous = 0.0
    path.goto(*loop.at(s))
    path.down(0.02)
    for z in continuous:
        path.level = z
        s = path.ramp(loop, s, z, params.feed * SLOT_FEED)
        path.follow(loop, s, s + loop.length, params.feed * SLOT_FEED)
        s += loop.length
        previous = z

    total = loop.length
    segments = [(t + half, tabs[(i + 1) % len(tabs)] - half + (total if i == len(tabs) - 1 else 0))
                for i, t in enumerate(tabs)]
    for z in tabbed:
        for a, b in segments:
            # travel along the already cut slot at tab height to the start of the next segment
            while a < s - 1e-9:
                a, b = a + total, b + total
            path.level = final
            path.follow(loop, s, a, params.feed)
            path.down(previous)
            piece = Loop.out_and_back([loop.at(a)] + [(x, y) for x, y, _ in loop.walk(a, b)])
            width = piece.length / 2
            path.level = z
            at = path.ramp(piece, 0.0, z, params.feed * SLOT_FEED)
            back = _next_start(at, width)
            path.follow(piece, at, back, params.feed * SLOT_FEED)  # removes the ramp wedge
            path.follow(piece, back, back + width, params.feed * SLOT_FEED)
            path.feed(path.x, path.y, tab_top, params.plunge)
            s = b
        previous = z
    _finish_outline(ctx, path, params, loop, fine, depths, tabs, half, tab_top, final)
    path.retract()
    path.level = None
    return notes


def _finish_outline(ctx: Ctx, path: Path, params: CuttingData, rough: Loop, fine: Loop,
                    depths: list[float], tabs: list[float], half: float, tab_top: float,
                    final: float) -> None:
    """Take the last 0.010 off the outline, a step at a time, over the same tabs.

    The tool always moves down inside the roughed slot and then feeds sideways onto the
    finished size, so it never plunges into the allowance.
    """
    total = rough.length
    wide = half + 0.02  # step down well inside the slot the roughing pass cleared
    segments = [(t + wide, tabs[(i + 1) % len(tabs)] - wide + (total if i == len(tabs) - 1 else 0))
                for i, t in enumerate(tabs)]
    if any(b <= a for a, b in segments):
        raise Refusal("the holding tabs are too close together to finish between them")

    def onto(s: float) -> float:
        return fine.nearest(rough.at(s))[0]

    def cut(a: float, b: float, z: float) -> None:
        """From the slot at rough arc a: step down, move onto size, follow to b, back off."""
        path.down(z)
        start, end = onto(a), onto(b)
        if end <= start + 1e-3:
            end += fine.length
        path.feed(*fine.at(start))
        path.follow(fine, start, end, params.feed)
        path.feed(*rough.at(b))

    s = segments[0][0] if tabs else 0.0
    path.level = None
    path.goto(*rough.at(s))
    path.level = final
    for z in depths:
        if not tabs or z >= tab_top - 1e-9:
            cut(s, s + total, z)
            s += total
            continue
        for a, b in segments:
            while a < s - 1e-4:
                a, b = a + total, b + total
            path.feed(path.x, path.y, tab_top, params.plunge)
            path.follow(rough, s, a, params.feed)
            cut(a, b, z)
            s = b
