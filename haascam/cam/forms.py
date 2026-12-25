"""Chamfer and surface toolpaths."""

from __future__ import annotations

import math

import numpy as np
import shapely
from shapely.geometry import LineString, Polygon
from shapely.ops import unary_union

from ..models import CuttingData, Feature, Tool
from .common import QUAD_SEGS, SLOT_FEED, SURFACE_STOCK, TAN_RAMP, Refusal, finding, levels, radius
from .geom import Ctx, Loop, polygons
from .holes import check_depth
from .milling import clear_level, region_of, stepover_of
from .moves import Path

RASTER_STEP = 0.01  # largest point spacing along a ball pass
THIN = 0.0003
SURFACE_STEP = 0.015  # roughing stair height: the ball must never meet a tall step
COARSE_STEP = 0.06
STEEP = math.tan(math.radians(8))  # descending faster than this uses the plunge feed
BALL_ENGAGE = 0.35  # x diameter: deepest cut a ball takes in one pass, semi-finishing to get there
BALL_ENGAGE_DOWN = 0.18  # x diameter: the same while descending, where the tip cuts badly
MAX_BALL_PASSES = 60
STOCK_CELL = 0.007
SPAN_PAD = 0.04  # a semi-finishing stroke reaches this far past where it is needed
RAMP_WINDOW = 0.25  # length of the back-and-forth a ball ramps in over
BALL_LINK = 0.3  # stay down and feed across a gap up to this long instead of ramping in again


def _chains(edges) -> list[list[tuple[float, float]]]:
    """Join polylines that share endpoints."""
    pending = [[tuple(map(float, p)) for p in line] for line in edges if len(line) >= 2]
    chains = []
    while pending:
        chain = pending.pop(0)
        grew = True
        while grew and math.dist(chain[0], chain[-1]) > 1e-4:
            grew = False
            for i, other in enumerate(pending):
                for piece in (other, other[::-1]):
                    if math.dist(chain[-1], piece[0]) < 1e-4:
                        chain = chain + piece[1:]
                    elif math.dist(chain[0], piece[-1]) < 1e-4:
                        chain = piece[:-1] + chain
                    else:
                        continue
                    pending.pop(i)
                    grew = True
                    break
                if grew:
                    break
        chains.append(chain)
    return chains


def _uphill_side(ctx: Ctx, chain, z_low: float, tan: float, probe: float) -> int:
    """+1 if the chamfer rises to the left of the chain's direction, -1 if to the right."""
    votes = {1: 0, -1: 0}
    samples = 0
    for a, b in zip(chain, chain[1:]):
        length = math.dist(a, b)
        if length < 1e-4:
            continue
        nx, ny = -(b[1] - a[1]) / length, (b[0] - a[0]) / length
        mx, my = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
        samples += 1
        for side in (1, -1):
            z = ctx.top(mx + side * probe * nx, my + side * probe * ny)
            if z is not None and abs(z - (z_low + probe / tan)) < 0.004:
                votes[side] += 1
    side = 1 if votes[1] >= votes[-1] else -1
    if samples == 0 or votes[side] < 0.6 * samples:
        raise Refusal("the surface at this edge is not a chamfer of the tool's angle")
    return side


def chamfer(ctx: Ctx, path: Path, feature: Feature, tool: Tool, params: CuttingData):
    if tool.kind not in ("chamfer", "spot") or not tool.tip_angle:
        raise Refusal("a chamfer needs a V tool")
    half = math.radians(tool.tip_angle / 2)
    tan = math.tan(half)
    tip_r, tool_r = tool.tip_diameter / 2, radius(tool)
    z_low, z_high = feature.z_bottom, feature.z_top
    rise = z_high - z_low
    if rise <= 1e-4 or not feature.edges:
        raise Refusal("the chamfer has no height or no edges")
    width = rise * tan
    if feature.chamfer_width is not None and width > 0:
        probe_width = min(width, feature.chamfer_width)
    else:
        probe_width = width
    below = min(0.03, (tool_r - tip_r - width) / tan - 0.003 / tan, tool.flute_length + z_low)
    if below < 0.005:
        raise Refusal(f"the chamfer is too wide or deep for T{tool.t}")
    offset = tip_r + below * tan
    z_tip = z_low - below
    check_depth(ctx, tool, z_tip)

    passes = []
    for chain in _chains(feature.edges):
        side = _uphill_side(ctx, chain, z_low, tan, max(0.002, min(0.01, probe_width / 2)))
        closed = len(chain) > 3 and math.dist(chain[0], chain[-1]) < 1e-4
        if closed:
            shape = Polygon(chain)
            if not shape.is_valid or shape.area <= 0:
                raise Refusal("a chamfer edge loop crosses itself")
            ccw = shapely.is_ccw(shape.exterior)
            inside_is_up = (side == 1) == ccw
            grown = shape.buffer(offset if inside_is_up else -offset, quad_segs=QUAD_SEGS)
            found = polygons(grown)
            if len(found) != 1:
                raise Refusal("the tool does not fit along this chamfer loop")
            ring = found[0].exterior
            points = list(ring.coords)
            # climb: material on the right of travel
            if shapely.is_ccw(ring) == inside_is_up:
                points.reverse()
        else:
            line = LineString(chain).offset_curve(-side * offset, quad_segs=QUAD_SEGS)
            if line.geom_type != "LineString" or line.is_empty:
                raise Refusal("the tool does not fit along this chamfer edge")
            points = list(line.coords)
            if (points[0][0] - chain[0][0]) ** 2 + (points[0][1] - chain[0][1]) ** 2 > \
                    (points[-1][0] - chain[0][0]) ** 2 + (points[-1][1] - chain[0][1]) ** 2:
                points.reverse()
            if side == 1:
                points.reverse()
        line = LineString(points).simplify(1.5e-4)
        if not ctx.window_poly.buffer(1e-6).covers(line):
            raise Refusal("this chamfer is outside the machine travel")
        # the whole V profile must miss the part at every height
        for h in np.linspace(z_tip + 0.001, max(z_high, z_tip + 0.002), 9):
            reach = min(tip_r + (h - z_tip) * tan, tool_r)
            if ctx.forbidden(float(h)).distance(line) < reach - 0.0015:
                raise Refusal("the chamfer tool would hit a neighbouring wall")
        passes.append((closed, list(line.coords)))

    for closed, points in passes:
        loop = Loop(points) if closed else Loop.out_and_back(points)
        length = loop.length if closed else loop.length / 2
        if length < 0.02:
            continue
        path.level = z_tip
        path.goto(*points[0])
        path.down(0.02)
        s = path.ramp(loop, 0.0, z_tip, params.plunge)
        if closed:
            path.follow(loop, s, s + loop.length)
        else:
            start = math.ceil(s / loop.length - 1e-9) * loop.length
            path.follow(loop, s, start)
            path.follow(loop, start, start + length)
        path.retract()
        path.level = None
    return []


# surfaces --------------------------------------------------------------------


def surface_rough(ctx: Ctx, path: Path, feature: Feature, tool: Tool, params: CuttingData):
    """Z-level roughing around a curved surface, leaving SURFACE_STOCK everywhere."""
    if tool.kind != "flat":
        raise Refusal("surface roughing needs a flat end mill")
    region = region_of(feature)
    r = radius(tool)
    floor = feature.z_bottom + SURFACE_STOCK
    check_depth(ctx, tool, min(floor, -1e-4))
    bound = region.buffer(r + 0.06, quad_segs=8)  # as far as the finishing ball can touch

    def free(z):
        return ctx.free(bound, z, r, SURFACE_STOCK, SURFACE_STOCK)

    # Coarse levels clear the bulk. The fine levels in between then only shave the band next
    # to the surface, so the ball never meets a tall stair.
    fine = levels(0.0, floor, min(params.stepdown, SURFACE_STEP))
    per_coarse = max(1, int(min(params.stepdown, COARSE_STEP) / SURFACE_STEP))
    previous = 0.0
    for start in range(0, len(fine), per_coarse):
        group = fine[start:start + per_coarse]
        deepest = free(group[-1])
        clear_level(ctx, path, tool, params, deepest, group[-1], previous, True)
        above = previous
        for z in group[:-1]:
            band = free(z).difference(deepest)
            band = unary_union([b for b in polygons(band) if not b.buffer(-0.001).is_empty])
            clear_level(ctx, path, tool, params, band, z, above, False)
            above = z
        previous = group[-1]
    if not path.items:
        raise Refusal(f"T{tool.t} cannot reach this surface to rough it")
    return []


def _thin(points: np.ndarray) -> np.ndarray:
    """Drop points within THIN of the chord between kept neighbours (Douglas-Peucker)."""
    keep = np.zeros(len(points), dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2:
            continue
        a, d = points[i], points[j] - points[i]
        rel = points[i + 1:j] - a
        size = d @ d
        t = np.clip(rel @ d / size, 0, 1) if size > 0 else np.zeros(len(rel))
        gap = np.linalg.norm(rel - np.outer(t, d), axis=1)
        k = int(gap.argmax())
        if gap[k] > THIN:
            keep[i + 1 + k] = True
            stack += [(i, i + 1 + k), (i + 1 + k, j)]
    return points[keep]


class _Stock:
    """Height map of the stock left over a surface, erring towards more stock."""

    def __init__(self, bounds, pad: float):
        x0, y0, x1, y1 = bounds
        self.cell = max(STOCK_CELL, math.sqrt((x1 - x0 + 2 * pad) * (y1 - y0 + 2 * pad) / 1.5e6))
        self.x0, self.y0 = x0 - pad, y0 - pad
        self.masks: dict[float, tuple] = {}
        self.h = np.zeros((int((y1 - y0 + 2 * pad) / self.cell) + 2, int((x1 - x0 + 2 * pad) / self.cell) + 2))

    def _offsets(self, r: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if r not in self.masks:
            k = int(r / self.cell)
            j, i = np.mgrid[-k:k + 1, -k:k + 1]
            d2 = (i * self.cell) ** 2 + (j * self.cell) ** 2
            inside = d2 < (r - 1e-7) ** 2
            self.masks[r] = j[inside], i[inside], d2[inside]
        return self.masks[r]
    def _cells(self, xy: np.ndarray, dj: np.ndarray, di: np.ndarray):
        iy = np.rint((xy[:, 1] - self.y0) / self.cell).astype(np.intp)[:, None] + dj
        ix = np.rint((xy[:, 0] - self.x0) / self.cell).astype(np.intp)[:, None] + di
        return np.clip(iy, 0, self.h.shape[0] - 1), np.clip(ix, 0, self.h.shape[1] - 1)

    def _ball(self, xy: np.ndarray, r: float):
        """Cells under a ball at each point, and the height of the ball above its tip there."""
        dj, di, _ = self._offsets(r + self.cell)
        iy, ix = self._cells(xy, dj, di)
        d2 = (self.x0 + ix * self.cell - xy[:, :1]) ** 2 + (self.y0 + iy * self.cell - xy[:, 1:2]) ** 2
        return iy, ix, np.where(d2 < r * r, r - np.sqrt(np.maximum(r * r - d2, 0)), np.nan)

    def cut_flat(self, items, r: float) -> None:
        """Take off what a flat end mill's moves removed."""
        points = []
        last = None
        for item in items:
            end = np.array([item.x, item.y, item.z])
            if last is not None and getattr(item, "kind", "") == "feed" and min(last[2], end[2]) < 0:
                count = int(math.hypot(*(end - last)[:2]) / max(r / 6, self.cell)) + 2
                points.append(last + (end - last) * np.linspace(0, 1, count)[:, None])
            last = end
        if not points:
            return
        points = np.concatenate(points)
        dj, di, _ = self._offsets(r - self.cell)  # only cells the cutter certainly covered
        for start in range(0, len(points), 512):
            chunk = points[start:start + 512]
            iy, ix = self._cells(chunk[:, :2], dj, di)
            np.minimum.at(self.h, (iy, ix), np.broadcast_to(chunk[:, 2:3], iy.shape))

    def cut_ball(self, xy: np.ndarray, z: np.ndarray, r: float) -> None:
        for start in range(0, len(xy), 512):
            iy, ix, profile = self._ball(xy[start:start + 512], r)
            np.fmin.at(self.h, (iy, ix), z[start:start + 512, None] + profile)

    def rest_height(self, xy: np.ndarray, r: float) -> np.ndarray:
        """Tip height at which a ball here would only just touch the stock."""
        out = np.empty(len(xy))
        for start in range(0, len(xy), 512):
            iy, ix, profile = self._ball(xy[start:start + 512], r)
            out[start:start + 512] = np.nanmax(self.h[iy, ix] - profile, axis=1)
        return out


def _ball_pass(ctx: Ctx, r: float, xy: np.ndarray, floor: float, limit=None) -> np.ndarray:
    """(x, y, z) points along a plan-view polyline that stay gouge free between samples.

    limit: optional lowest height allowed at each point (semi-finishing).
    """
    cutter = ctx.cutter(r)

    def height(at):
        z = np.maximum(cutter.tip(at), floor)
        return z if limit is None else np.maximum(z, limit(at))

    z = height(xy)
    for _ in range(4):  # bisect where the true surface bulges above the chord
        rough = np.where(np.abs(np.diff(z)) > 0.0015)[0]
        if not len(rough):
            break
        mid = (xy[rough] + xy[rough + 1]) / 2
        need = height(mid)
        bad = np.abs(need - (z[rough] + z[rough + 1]) / 2) > 0.0002
        if not bad.any():
            break
        xy = np.insert(xy, rough[bad] + 1, mid[bad], axis=0)
        z = np.insert(z, rough[bad] + 1, need[bad])
    out = [(xy[0, 0], xy[0, 1], z[0])]
    for i in range(1, len(xy)):
        run = math.hypot(*(xy[i] - xy[i - 1]))
        rise = z[i] - z[i - 1]
        if abs(rise) > max(run, 0.0015):  # a wall: move vertically at the low end only
            low = xy[i - 1] if rise > 0 else xy[i]
            out.append((low[0], low[1], max(z[i], z[i - 1])))
        out.append((xy[i, 0], xy[i, 1], z[i]))
    result = _thin(np.array(out))
    result[:, 2] = np.minimum(result[:, 2] + THIN, 0.0)
    return result


def _stretches(wanted: np.ndarray, pad: int) -> list[tuple[int, int]]:
    """Index ranges around the wanted samples, padded and merged."""
    found: list[list[int]] = []
    for i in np.flatnonzero(wanted):
        a, b = max(int(i) - pad, 0), min(int(i) + pad + 1, len(wanted))
        if found and a <= found[-1][1]:
            found[-1][1] = b
        else:
            found.append([a, b])
    return [(a, b) for a, b in found if b - a >= 2]


def surface_finish(ctx: Ctx, path: Path, feature: Feature, tool: Tool, params: CuttingData,
                   roughing: list, rough_radius: float):
    """Ball end mill raster over the surface region, semi-finishing first wherever the
    roughing left more than one pass should take."""
    if tool.kind != "ball":
        raise Refusal("surface finishing needs a ball end mill")
    region = region_of(feature)
    r = radius(tool)
    floor = feature.z_bottom
    check_depth(ctx, tool, min(floor, -1e-4))
    area = region.buffer(0.6 * r, quad_segs=8).intersection(ctx.window_poly)
    if area.is_empty:
        raise Refusal("the surface is outside the machine travel")
    step = stepover_of(tool, params)
    x0, y0, x1, y1 = area.bounds
    count = max(1, math.ceil((y1 - y0 - 0.002) / step - 1e-9)) + 1
    rows = [y0 + 0.001 + (y1 - y0 - 0.002) * i / max(count - 1, 1) for i in range(count)]
    strokes = []
    forward = True
    for y in rows:
        cut = area.intersection(LineString([(x0 - 1, y), (x1 + 1, y)]))
        spans = sorted((g.bounds[0], g.bounds[2]) for g in getattr(cut, "geoms", [cut])
                       if g.geom_type == "LineString" and g.length > 0.005)
        if not forward:
            spans = [(b, a) for a, b in reversed(spans)]
        forward = not forward
        for a, b in spans:
            number = max(2, math.ceil(abs(b - a) / RASTER_STEP) + 1)
            strokes.append(np.column_stack([np.linspace(a, b, number), np.full(number, y)]))

    stock = _Stock(area.bounds, r + 0.01)
    stock.cut_flat(roughing, rough_radius)
    cap = min(params.stepdown, BALL_ENGAGE * 2 * r)
    cap_down = min(params.stepdown, BALL_ENGAGE_DOWN * 2 * r)
    cutter = ctx.cutter(r)
    everything = np.concatenate(strokes)
    final = np.maximum(cutter.tip(everything), floor)
    ends = np.cumsum([len(x) for x in strokes], dtype=np.intp)[:-1]
    downhill = []  # samples where the finishing pass goes down steeply into what it cuts
    for xy, z in zip(strokes, np.split(final, ends)):
        falls = np.diff(z) < -STEEP * np.hypot(*np.diff(xy, axis=0).T)
        marked = np.concatenate([falls, [False]]) | np.concatenate([[False], falls])
        marked[[0, -1]] = True  # a row is entered from above or across from the last one
        downhill.append(marked)
    downhill = np.concatenate(downhill)

    path.level = floor
    last_end = None

    def height_along(xy, limit):
        z = np.maximum(cutter.tip(xy), floor)
        return z if limit is None else np.maximum(z, limit(xy))

    def sweep(pieces, limit, reach):
        """Cut the pieces in order, taking each off the stock map as it goes."""
        nonlocal last_end
        for xy in pieces:
            points = _ball_pass(ctx, r, xy, floor, limit)
            start = points[0]
            linked = False
            if last_end is not None and math.dist(last_end, (start[0], start[1])) <= reach:
                link = np.linspace(last_end, (start[0], start[1]), 12)
                if area.buffer(0.002).covers(LineString(link)):
                    for x, y, z in _ball_pass(ctx, r, link, floor, limit)[1:]:
                        _surface_feed(path, params, x, y, z)
                    linked = True
            if not linked:
                if stock.rest_height(points[:1, :2], r)[0] - points[0][2] <= cap_down:
                    path.goto(start[0], start[1])  # only a light cut: straight down is fine
                    path.down(start[2])
                else:  # ramp, starting just above the stock left here, not above the block
                    top = float(stock.rest_height(xy, r).max()) + 0.01
                    _ball_entry(ctx, path, points, params, min(top, 0.02, ctx.settings.retract_z))
            for x, y, z in points[1:] if linked else points:
                _surface_feed(path, params, x, y, z)
            last_end = (path.x, path.y)
            z = height_along(xy, limit)
            stock.cut_ball(xy, z + THIN, r)

    # Semi-finish at flat levels, one cap apart, only where the pass to the surface would cut
    # too deep. A point still too deep at one level was cut at the level above, so each pass
    # takes no more than the step between levels.
    def too_deep() -> np.ndarray:
        """Samples the pass to the surface would take too much at, run row by row as cut."""
        held = stock.h.copy()
        found = []
        for xy, z, down in zip(strokes, np.split(final, ends), np.split(downhill, ends)):
            rest = stock.rest_height(xy, r)
            found.append((rest - cap > z + 0.0015) | (down & (rest - cap_down > z + 0.0015)))
            stock.cut_ball(xy, z + THIN, r)
        stock.h = held
        return np.concatenate(found)

    for number in range(1, MAX_BALL_PASSES + 2):
        deeper = too_deep()
        if not deeper.any():
            break
        if number > MAX_BALL_PASSES:
            raise Refusal(f"the roughing leaves more stock than T{tool.t} can take in "
                          f"{MAX_BALL_PASSES} passes of {cap_down:.3f} in")
        level = -number * cap_down
        work = deeper & (stock.rest_height(everything, r) > np.maximum(final, level) + 0.001)
        pieces = [xy[a:b] for xy, wanted in zip(strokes, np.split(work, ends))
                  for a, b in _stretches(wanted, math.ceil(SPAN_PAD / RASTER_STEP))]
        sweep(pieces, lambda at, level=level: np.full(len(at), level), max(4 * step, BALL_LINK))
    sweep(strokes, None, max(4 * step, 0.08))
    path.retract()
    path.level = None
    notes = []
    if feature.corner_radius and feature.corner_radius < r - 0.001:
        notes.append(finding(
            "warning", "corner-radius-left",
            f"{feature.label} has a {feature.corner_radius:.3f} in fillet but T{tool.t} has a "
            f"{r:.3f} in tip radius, so some material is left in it.", feature.id))
    return notes


def _surface_feed(path: Path, params: CuttingData, x: float, y: float, z: float) -> None:
    steep = path.z - z > STEEP * math.hypot(x - path.x, y - path.y)
    path.feed(x, y, z, params.plunge if steep else params.feed)


def _ball_entry(ctx: Ctx, path: Path, points: np.ndarray, params: CuttingData, start_z: float) -> None:
    """Ramp down back and forth over the start of a pass instead of plunging into the stock.

    The strokes are kept short and go on until the whole of that start is down to size, so no
    single stroke takes more than a light cut, even over a wall. Ends at the first point.
    """
    path.goto(points[0][0], points[0][1])
    start_z = max(start_z, float(points[0][2]))
    path.down(start_z)
    runs = np.concatenate([[0.0], np.cumsum(np.linalg.norm(np.diff(points[:, :2], axis=0), axis=1))])
    last = max(1, int(np.searchsorted(runs, RAMP_WINDOW, side="right")) - 1)
    target = float(points[:last + 1, 2].min())
    travelled = 0.0
    i, direction = 0, 1
    for _ in range(20000):
        j = i + direction
        if not 0 <= j <= min(last, len(points) - 1):
            direction, j = -direction, i - direction
        travelled += math.dist(points[i][:2], points[j][:2])
        i = j
        limit = start_z - travelled * TAN_RAMP
        z = max(float(points[i][2]), limit)
        steep = path.z - z > STEEP * math.hypot(points[i][0] - path.x, points[i][1] - path.y)
        path.feed(points[i][0], points[i][1], z, params.plunge if steep else params.feed * SLOT_FEED)
        if i == 0 and limit <= target:
            return
    raise Refusal("there is no room to ramp the ball into this surface")
