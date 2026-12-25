"""Stock removal on a height map, and the material checks that need it.

The tool's lower surface is evaluated analytically at every cell centre for each straight
move (level, plunge or ramp), so there is no along-path sampling error.
"""

from __future__ import annotations

import math

import numpy as np
import shapely

from .. import machine, materials
from ..models import Material, Tool
from ..tools import effective_diameter
from .interpreter import Move
from .surface import Grid, Outlines

NUT_RADIUS = 0.32  # ER11 collet nut
DEPTH_TOLERANCE = 0.003  # gouge below the finished surface
LATERAL_TOLERANCE = 0.002  # gouge into a wall
TOUCH = 0.0005  # a rapid this close to stock counts as touching it
_SHRINK = 1e-7  # cells exactly on the tool periphery are not cut
STEPDOWN_TOLERANCE = 0.003
# Depth of cut counts only this far inside the cutter's edge: thinner slivers against an older
# wall are chord and rounding noise, not engagement.
ENGAGEMENT_INSET = 0.003
_PROBE_INSET = 0.0035  # where the exact side probes sit, inside the edge
_PROBE_STEP = 0.02  # spacing of the probes along the cutting path
_PROBE_CHUNK = 5_000
PLUNGE_ANGLE = 10.0  # degrees from horizontal; steeper through stock is a plunge cut
PLUNGE_BITE = 0.003  # a flat end mill removing more than this on a steep descent is plunging
BALL_PLUNGE_FACTOR = 0.25  # x diameter a ball may remove on a steep descent (surfacing)
PLUNGE_FEED_FACTOR = 1.25  # x the library plunge feed before warning
_LOWERED = 5e-5  # a cell counts as cut by a move if it goes down by at least this


class Cutter:
    def __init__(self, tool: Tool, material: Material) -> None:
        self.tool = tool
        self.radius = effective_diameter(tool) / 2
        self.kind = tool.kind
        self.end_mill = tool.kind in ("flat", "ball")
        self.max_depth = materials.max_stepdown(material, 2 * self.radius) if self.end_mill else math.inf
        data = tool.cutting.get(material)
        self.plunge_feed = data.plunge if data is not None else None
        self.shank = tool.shank_diameter / 2
        self.tip_radius = 0.0
        self.slope = 0.0  # height per radial distance, cone tools
        if tool.kind in ("drill", "spot", "chamfer"):
            angle = tool.tip_angle or (118.0 if tool.kind == "drill" else 90.0)
            self.slope = 1.0 / math.tan(math.radians(angle) / 2)
            self.tip_radius = min(tool.tip_diameter / 2, self.radius)

    @property
    def profile_height(self) -> float:
        """Height above the tip from which the tool is a full-diameter cylinder."""
        if self.kind == "flat":
            return 0.0
        if self.kind == "ball":
            return self.radius
        return (self.radius - self.tip_radius) * self.slope

    def profile(self, d2: np.ndarray) -> np.ndarray | float:
        """Height of the tool surface above the tip at squared radius d2."""
        if self.kind == "flat":
            return 0.0
        if self.kind == "ball":
            return self.radius - np.sqrt(np.maximum(self.radius**2 - d2, 0.0))
        return self.slope * np.maximum(np.sqrt(d2) - self.tip_radius, 0.0)

    def sweep(self, qx, qy, dx, dy, z0, dz):
        """Lowest tool surface over a ramp from (0,0,z0) by (dx,dy,dz), at offsets q.

        Returns (mask, surface).
        """
        radius = self.radius - _SHRINK
        length2 = dx * dx + dy * dy
        length = math.sqrt(length2)
        ts = (qx * dx + qy * dy) / length2
        perp2 = np.maximum(qx * qx + qy * qy - ts * ts * length2, 0.0)
        a2 = radius * radius - perp2
        half = np.sqrt(np.maximum(a2, 0.0)) / length
        low = np.maximum(ts - half, 0.0)
        high = np.minimum(ts + half, 1.0)
        mask = (a2 > 0) & (high > low)
        high = np.maximum(high, low)
        if self.kind == "flat":
            return mask, z0 + dz * (high if dz < 0 else low)
        if self.kind == "ball":
            offset = -dz * np.sqrt(np.maximum(a2, 0.0)) / (length * math.sqrt(length2 + dz * dz))
            t = np.minimum(np.maximum(ts + offset, low), high)
            d2 = perp2 + length2 * (t - ts) ** 2
            return mask, z0 + dz * t + self.radius - np.sqrt(np.maximum(self.radius**2 - d2, 0.0))

        # cone with an optional flat tip: convex in t, so test every candidate minimum
        def height(t):
            t = np.minimum(np.maximum(t, low), high)
            distance = np.sqrt(perp2 + length2 * (t - ts) ** 2)
            return z0 + dz * t + self.slope * np.maximum(distance - self.tip_radius, 0.0)

        best = np.minimum(height(low), height(high))
        if self.tip_radius > 0:
            edge = np.sqrt(np.maximum(self.tip_radius**2 - perp2, 0.0)) / length
            best = np.minimum(best, height(ts + edge if dz < 0 else ts - edge))
        m = -dz / (self.slope * length)
        if abs(m) < 1:
            best = np.minimum(best, height(ts + m * np.sqrt(perp2) / (math.sqrt(1 - m * m) * length)))
        return mask, best


class Events:
    def __init__(self) -> None:
        # (program, line) -> worst value
        self.rapid: dict[tuple[int, int], tuple[float, float, float]] = {}
        self.gouge: dict[tuple[int, int], tuple[float, float, float]] = {}
        self.lateral: dict[tuple[int, int], tuple[float, float, float]] = {}
        self.holder: dict[tuple[int, int], tuple[float, str]] = {}
        self.sidecut: set[tuple[int, int]] = set()
        self.stepdown: dict[tuple[int, int], tuple[float, float, float]] = {}  # (depth - cap, x, y)
        self.caps: dict[tuple[int, int], tuple[float, float]] = {}  # (depth, cap)
        self.plunge: dict[tuple[int, int], tuple[float, float, float]] = {}  # (angle)
        self.plunge_bite: dict[tuple[int, int], float] = {}
        self.plunge_feed: dict[tuple[int, int], tuple[float, float]] = {}  # (feed, library plunge)
        self.holes: list[tuple[Move, float, Cutter]] = []  # (move, depth, cutter)

    def too_deep(self, key, depth: float, cap: float, x: float, y: float) -> None:
        """Record a stepdown violation if `depth` is over the cap."""
        over = depth - cap - STEPDOWN_TOLERANCE
        if over <= 0:
            return
        _keep_worst(self.stepdown, key, over, x, y)
        if depth >= self.caps.get(key, (0.0, 0.0))[0]:
            self.caps[key] = (depth, cap)


def _keep_worst(table: dict, key, value: float, x: float, y: float) -> None:
    if key not in table or value > table[key][0]:
        table[key] = (value, x, y)


class Simulator:
    def __init__(self, grid: Grid, stock_x: float, stock_y: float, floor: np.ndarray) -> None:
        self.grid = grid
        self.floor = floor  # finished surface with the lateral tolerance already applied
        self.heights = np.zeros((grid.ny, grid.nx))
        self.stock = (stock_x, stock_y)
        self.events = Events()
        # Descents split into many small moves are measured as one: for each cell, the height
        # before the current run of descending cuts, and the cutting path length where it began.
        self.before = np.zeros((grid.ny, grid.nx))
        self.since = np.full((grid.ny, grid.nx), -np.inf)
        self.path = 0.0  # cutting path length so far
        self.probes: list[np.ndarray] = []  # rows of x, y, tool surface there, move index
        self.heading: float | None = None
        self.plunged: tuple[float, float, float] | None = None  # x, y, z last probed on a plunge

    def _clip(self, x0, y0, x1, y1, reach):
        """Parameter range of the segment that can touch the stock at all (Liang-Barsky)."""
        t0, t1 = 0.0, 1.0
        for p, d, high in ((x0, x1 - x0, self.stock[0]), (y0, y1 - y0, self.stock[1])):
            if abs(d) < 1e-12:
                if p < -reach or p > high + reach:
                    return None
                continue
            a, b = (-reach - p) / d, (high + reach - p) / d
            if a > b:
                a, b = b, a
            t0, t1 = max(t0, a), min(t1, b)
        return (t0, t1) if t0 <= t1 else None

    def run(self, moves: list[Move], cutters: dict[int, Cutter]) -> None:
        loaded = None
        for index, move in enumerate(moves):
            if (move.prog, move.tool) != loaded:
                loaded = (move.prog, move.tool)
                self.path += 1000.0  # another tool: any run of cuts has ended
            cutter = cutters.get(move.tool)
            if cutter is not None:
                if move.kind != "rapid" and cutter.end_mill:
                    self._side_probes(index, move, cutter)
                self.move(move, cutter)
            if move.kind != "rapid":
                self.path += math.dist((move.x0, move.y0, move.z0), (move.x1, move.y1, move.z1))

    def _window(self, x0, y0, x1, y1, reach):
        """Cells near a segment: (indices, qx, qy, squared distance to the segment)."""
        grid = self.grid
        box = grid.window(min(x0, x1) - reach, max(x0, x1) + reach, min(y0, y1) - reach, max(y0, y1) + reach)
        if box is None:
            return None
        i0, i1, j0, j1 = box
        qx = grid.xs[i0:i1] - x0
        qy = (grid.ys[j0:j1] - y0)[:, None]
        dx, dy = x1 - x0, y1 - y0
        length2 = dx * dx + dy * dy
        if length2 < 1e-14:
            d2 = qx * qx + qy * qy
        else:
            t = np.minimum(np.maximum((qx * dx + qy * dy) / length2, 0.0), 1.0)
            d2 = (qx - t * dx) ** 2 + (qy - t * dy) ** 2
        return box, qx, qy, d2

    def _side_probes(self, index: int, move: Move, cutter: Cutter) -> None:
        """Pick points just inside both edges of this move where a thin slice could be standing."""
        _, _, _, _, x0, y0, z0, x1, y1, z1, _, _, _ = move
        inset = cutter.radius - _PROBE_INSET
        limit = cutter.max_depth + STEPDOWN_TOLERANCE
        if inset <= 0 or min(z0, z1) > -limit:
            return  # nothing this shallow can be deeper than the cap
        dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
        length = math.hypot(dx, dy)
        lift = cutter.profile(inset**2)
        if length < 1e-9:
            self.heading = None
            last = self.plunged
            # a plunge in many steps is probed every quarter cap, not at every step
            if dz >= 0 or (last is not None and last[:2] == (x1, y1) and last[2] - z1 < cutter.max_depth / 4):
                return
            self.plunged = (x1, y1, z1)
            angle = np.linspace(0, 2 * math.pi, 24, endpoint=False)
            x, y = x0 + inset * np.cos(angle), y0 + inset * np.sin(angle)
            z = np.full(len(angle), z1 + lift)
        else:
            direction = math.atan2(dy, dx)
            turned = self.heading is None or abs(math.remainder(direction - self.heading, math.tau)) > 0.35
            self.heading = direction
            # evenly spaced along the whole path (short moves share probes), and at corners
            start, travelled = self.path, self.path + math.hypot(length, dz)
            first, last = math.ceil(start / _PROBE_STEP), math.floor(travelled / _PROBE_STEP)
            spots = [(k * _PROBE_STEP - start) / (travelled - start) for k in range(first, last + 1)]
            if turned:
                spots += [0.0, min(1.0, _PROBE_STEP / 2 / length)]
            if length > _PROBE_STEP:
                spots.append(1.0)
            if not spots:
                return
            t = np.array(spots)
            nx, ny = -dy / length * inset, dx / length * inset
            x = np.concatenate([x0 + dx * t + nx, x0 + dx * t - nx])
            y = np.concatenate([y0 + dy * t + ny, y0 + dy * t - ny])
            z = np.tile(z0 + dz * t + lift, 2)
        keep = (x > 0) & (y > 0) & (x < self.stock[0]) & (y < self.stock[1]) & (z < -limit)
        if not keep.any():
            return
        x, y, z = x[keep], y[keep], z[keep]
        # A slice against an older wall has that wall standing right beside it, so only points
        # with tall stock within two cells need the exact test.
        cell = self.grid.cell
        around = np.arange(-2, 3, dtype=np.intp)
        i = np.clip((x / cell).astype(np.intp)[:, None, None] + around[None, None, :], 0, self.grid.nx - 1)
        j = np.clip((y / cell).astype(np.intp)[:, None, None] + around[None, :, None], 0, self.grid.ny - 1)
        near = self.heights[j, i].max(axis=(1, 2)) > z + limit
        if near.any():
            count = int(near.sum(dtype=np.int64))
            self.probes.append(np.column_stack([x[near], y[near], z[near], np.full(count, index)]))

    def move(self, move: Move, cutter: Cutter) -> None:
        _, line, _, kind, x0, y0, z0, x1, y1, z1, feed, hole_bottom, _ = move
        key = (move.prog, line)
        tool = cutter.tool
        if hole_bottom is not None:
            self._hole(move, cutter)
        low = min(z0, z1)
        if low > TOUCH:
            return
        rapid = kind == "rapid"
        vertical = abs(x1 - x0) < 1e-9 and abs(y1 - y0) < 1e-9
        if vertical and z1 > z0:
            return  # straight retract along the path the tool came in by
        reach = max(cutter.radius, cutter.shank, NUT_RADIUS)
        span = self._clip(x0, y0, x1, y1, reach)
        if span is None:
            return
        t0, t1 = span
        dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
        # split long diagonals (small windows) and, for the shank test, steep ramps
        step = max(2 * cutter.radius, 0.1)
        pieces = max(1, math.ceil(min(abs(dx), abs(dy)) * (t1 - t0) / step))
        if not vertical and dz and low + min(tool.flute_length, tool.stickout) < 0:
            pieces = max(pieces, min(400, math.ceil(abs(dz) * (t1 - t0) / 0.02)))
        spans = [(t0 + (t1 - t0) * k / pieces, t0 + (t1 - t0) * (k + 1) / pieces) for k in range(pieces)]
        ends = [(x0 + dx * a, y0 + dy * a, z0 + dz * a, x0 + dx * b, y0 + dy * b, z0 + dz * b)
                for a, b in spans]
        engaged = not rapid and cutter.end_mill
        descending = dz < -1e-9
        bite = (-math.inf, 0.0, 0.0)  # deepest axial cut of this move: (depth, x, y)
        if engaged and pieces > 1:  # measure it all against the stock as it was before the move
            for end in ends:
                bite = max(bite, self._bite(cutter, vertical, descending, *end))
        for end in ends:
            found = self._piece(key, cutter, rapid, vertical, *end, engaged and pieces == 1, descending)
            if found is not None:
                bite = max(bite, found)
        if engaged and bite[0] > PLUNGE_BITE:
            self._engagement(key, cutter, bite, -dz, math.hypot(dx, dy), feed)

    def _engagement(self, key, cutter, bite, drop, run, feed) -> None:
        depth, x, y = bite
        self.events.too_deep(key, depth, cutter.max_depth, x, y)
        if drop <= 1e-6:
            return
        angle = math.degrees(math.atan2(drop, run))
        if angle <= PLUNGE_ANGLE + 0.01:
            return
        limit = BALL_PLUNGE_FACTOR * 2 * cutter.radius if cutter.kind == "ball" else PLUNGE_BITE
        if depth > limit:
            _keep_worst(self.events.plunge, key, angle, x, y)
            self.events.plunge_bite[key] = max(depth, self.events.plunge_bite.get(key, 0.0))
        library = cutter.plunge_feed
        if feed is not None and library is not None and feed > library * PLUNGE_FEED_FACTOR + 1e-3:
            self.events.plunge_feed[key] = (feed, library)

    def _surface(self, cutter, rapid, vertical, x0, y0, z0, x1, y1, z1):
        """(window indices, mask, lowest tool surface, engagement mask) for one straight piece.

        None if the piece touches no cell.
        """
        found = self._window(x0, y0, x1, y1, cutter.radius)
        if found is None:
            return None
        box, qx, qy, d2 = found
        dz = z1 - z0
        # A rapid that changes height may dog-leg, so it is judged at its lowest point.
        if rapid or vertical or abs(dz) < 1e-9:
            mask = d2 < (cutter.radius - _SHRINK) ** 2
            surface = min(z0, z1) + cutter.profile(d2)
        else:
            mask, surface = cutter.sweep(qx, qy, x1 - x0, y1 - y0, z0, dz)
        if not mask.any():
            return None
        inner = mask & (d2 < max(cutter.radius - ENGAGEMENT_INSET, 0.0) ** 2)
        return box, mask, surface, inner

    def _deepest(self, cutter, box, surface, inner, descending) -> tuple[float, float, float]:
        """Deepest axial cut of a move: (depth, x, y).

        A descending move is measured from the stock as it was when the current run of
        descending cuts at that cell began (within one tool diameter of cutting path), so that
        a plunge split into small steps reads the same as one move.
        """
        i0, i1, j0, j1 = box
        heights = self.heights[j0:j1, i0:i1]
        if descending:
            lowered = inner & (heights > surface + _LOWERED)
            since, before = self.since[j0:j1, i0:i1], self.before[j0:j1, i0:i1]
            fresh = lowered & (self.path - since > 2 * cutter.radius)
            np.copyto(before, heights, where=fresh)
            since[fresh] = self.path
            depth = np.where(lowered, before - surface, -np.inf)
        else:
            depth = np.where(inner, heights - surface, -np.inf)
        j, i = divmod(int(depth.argmax()), depth.shape[1])
        return float(depth[j, i]), float(self.grid.xs[i0 + i]), float(self.grid.ys[j0 + j])

    def _bite(self, cutter, vertical, descending, x0, y0, z0, x1, y1, z1) -> tuple[float, float, float]:
        found = self._surface(cutter, False, vertical, x0, y0, z0, x1, y1, z1)
        if found is None:
            return -math.inf, 0.0, 0.0
        box, _, surface, inner = found
        return self._deepest(cutter, box, surface, inner, descending)

    def _piece(self, key, cutter, rapid, vertical, x0, y0, z0, x1, y1, z1, measure, descending):
        low = min(z0, z1)
        tool = cutter.tool
        if low + min(tool.flute_length, tool.stickout) < -DEPTH_TOLERANCE:
            self._body(key, cutter, x0, y0, x1, y1, low)
        found = self._surface(cutter, rapid, vertical, x0, y0, z0, x1, y1, z1)
        if found is None:
            return None
        (i0, i1, j0, j1), mask, surface, inner = found
        bite = self._deepest(cutter, found[0], surface, inner, descending) if measure else None
        heights = self.heights[j0:j1, i0:i1]
        if rapid:
            excess = np.where(mask, heights - surface, -np.inf)
            worst = excess.max()
            if worst > -TOUCH:
                j, i = divmod(int(excess.argmax()), excess.shape[1])
                _keep_worst(self.events.rapid, key, max(float(worst), 0.0), self.grid.xs[i0 + i], self.grid.ys[j0 + j])
        elif cutter.kind == "drill" and not vertical:
            if np.any(mask & (heights > surface + 0.001)):
                self.events.sidecut.add(key)

        below = np.where(mask, self.floor[j0:j1, i0:i1] - surface, -np.inf)
        worst = below.max()
        if worst > DEPTH_TOLERANCE:
            j, i = divmod(int(below.argmax()), below.shape[1])
            _keep_worst(self.events.gouge, key, float(worst), self.grid.xs[i0 + i], self.grid.ys[j0 + j])
        np.minimum(heights, surface, out=heights, where=mask)
        return bite

    def _body(self, key, cutter, x0, y0, x1, y1, low) -> None:
        """Flute length, shank and collet nut against the stock left before this move."""
        tool = cutter.tool
        radius = max(cutter.radius, cutter.shank)
        parts = (
            (radius, low + tool.flute_length, "the shank (deeper than the flute length)"),
            (NUT_RADIUS, low + tool.stickout, "the collet nut"),
        )
        for reach, level, what in parts:
            if level >= -DEPTH_TOLERANCE:
                continue
            found = self._window(x0, y0, x1, y1, reach)
            if found is None:
                continue
            (i0, i1, j0, j1), _, _, d2 = found
            mask = d2 < (reach - _SHRINK) ** 2
            if not mask.any():
                continue
            over = float(self.heights[j0:j1, i0:i1][mask].max()) - level
            if over > DEPTH_TOLERANCE and (key not in self.events.holder or over > self.events.holder[key][0]):
                self.events.holder[key] = (over, what)

    def _hole(self, move: Move, cutter: Cutter) -> None:
        found = self._window(move.x1, move.y1, move.x1, move.y1, cutter.radius)
        if found is None:
            return
        (i0, i1, j0, j1), _, _, d2 = found
        mask = d2 < cutter.radius**2
        if mask.any():
            top = float(self.heights[j0:j1, i0:i1][mask].max())
            self.events.holes.append((move, top - move.hole_bottom, cutter))


def _covered_height(px, py, order, cutters, trees) -> np.ndarray:
    """Exact stock height at each point left by the cuts before move number `order`."""
    heights = np.zeros(len(px))
    points = shapely.points(px, py)
    for number, (tree, indexes, data) in trees.items():
        cutter = cutters[number]
        point, member = tree.query(points, predicate="dwithin", distance=cutter.radius)
        point = point.astype(np.intp, copy=False)
        member = member.astype(np.intp, copy=False)
        earlier = indexes[member] < order[point]
        point, member = point[earlier], member[earlier]
        x0, y0, z0, x1, y1, z1 = data[member].T
        dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
        qx, qy = px[point] - x0, py[point] - y0
        length2 = dx * dx + dy * dy
        sloped = length2 > 1e-14
        safe = np.where(sloped, length2, 1.0)
        along = np.where(sloped, (qx * dx + qy * dy) / safe, 0.0)
        nearest = np.clip(along, 0.0, 1.0)
        d2 = (qx - nearest * dx) ** 2 + (qy - nearest * dy) ** 2
        inside = d2 < (cutter.radius - _SHRINK) ** 2
        surface = np.minimum(z0, z1) + cutter.profile(d2)
        if cutter.kind == "flat":  # ramps exactly: lowest end of the stretch that covers the point
            perp2 = np.maximum(qx * qx + qy * qy - along * along * length2, 0.0)
            half = np.sqrt(np.maximum(cutter.radius**2 - perp2, 0.0) / safe)
            t = np.clip(along + np.where(dz < 0, half, -half), 0.0, 1.0)
            surface = np.where(sloped, z0 + dz * t, surface)
        np.minimum.at(heights, point[inside], surface[inside])
    return heights


def side_engagement(moves: list[Move], cutters: dict[int, Cutter], simulator: Simulator) -> None:
    """Depth of cut along the cutter's sides, measured exactly.

    The height map samples every cell width, so it can step over a narrow full-depth slice left
    on an older wall. The probes gathered during the simulation are compared here with the
    stock that all earlier cuts left at exactly that point.
    """
    if not simulator.probes:
        return
    probes = np.concatenate(simulator.probes)
    # a point visited again at the same depth: the first visit has the most stock, keep that one
    keys = np.round(probes[:, :3] / (0.0005, 0.0005, 0.01)).astype(np.int64)
    probes = probes[np.sort(np.unique(keys, axis=0, return_index=True)[1])]
    px, py, surface = probes[:, 0], probes[:, 1], probes[:, 2]
    order = probes[:, 3].astype(np.intp)
    caps = np.array([cutters[moves[i].tool].max_depth for i in order])

    cutting = [(i, m) for i, m in enumerate(moves) if m.kind != "rapid" and m.tool in cutters]
    trees = {}
    for number in {m.tool for _, m in cutting}:
        indexes = np.array([i for i, m in cutting if m.tool == number], dtype=np.intp)
        data = np.array([moves[i][4:10] for i in indexes], dtype=float)
        ends = data[:, [0, 1, 3, 4]]
        still = np.hypot(ends[:, 2] - ends[:, 0], ends[:, 3] - ends[:, 1]) < 1e-9
        shapes = np.empty(len(data), dtype=object)
        if (~still).any():
            shapes[~still] = shapely.linestrings(ends[~still].reshape(-1, 2, 2))
        if still.any():
            shapes[still] = shapely.points(ends[still, :2])
        trees[number] = (shapely.STRtree(shapes), indexes, data)

    for first in range(0, len(px), _PROBE_CHUNK):
        part = slice(first, first + _PROBE_CHUNK)
        depth = _covered_height(px[part], py[part], order[part], cutters, trees) - surface[part]
        for k in np.nonzero(depth > caps[part] + STEPDOWN_TOLERANCE)[0].tolist():
            index = first + k
            move = moves[order[index]]
            simulator.events.too_deep((move.prog, move.line), float(depth[k]), float(caps[index]),
                                      float(px[index]), float(py[index]))


def wall_check(moves: list[Move], cutters: dict[int, Cutter], outlines: Outlines, events: Events) -> None:
    """Exact lateral test: the tool cylinder against the material outline at its height."""
    rows: list[tuple[float, float, float, float, float]] = []
    owners: list[tuple[int, int, int]] = []
    for move in moves:
        cutter = cutters.get(move.tool)
        if cutter is None:
            continue
        _, _, _, _, x0, y0, z0, x1, y1, z1, _, _, _ = move
        lift = cutter.profile_height
        if min(z0, z1) + lift + DEPTH_TOLERANCE >= outlines.top:
            continue
        dz = z1 - z0
        vertical = abs(x1 - x0) < 1e-9 and abs(y1 - y0) < 1e-9
        if vertical and dz > 0:
            continue
        pieces = 1
        if not vertical and dz and move.kind != "rapid":
            pieces = min(1000, max(1, math.ceil(abs(dz) / DEPTH_TOLERANCE)))
        owner = (move.tool, move.prog, move.line)
        for k in range(pieces):
            a, b = k / pieces, (k + 1) / pieces
            level = min(z0 + dz * a, z0 + dz * b) if move.kind != "rapid" else min(z0, z1)
            rows.append((x0 + (x1 - x0) * a, y0 + (y1 - y0) * a, x0 + (x1 - x0) * b, y0 + (y1 - y0) * b,
                         level + lift))
            owners.append(owner)
    if not rows:
        return
    data = np.array(rows)
    levels = data[:, 4]
    # round levels up (never adds material), coarser only if there are very many
    for quantum in (0.001, 0.005, 0.02, 0.05):
        keys = np.ceil(levels / quantum - 1e-6).astype(np.int64)
        if len(np.unique(keys)) <= 300:
            break

    lengths = np.hypot(data[:, 2] - data[:, 0], data[:, 3] - data[:, 1])
    geometry = np.empty(len(data), dtype=object)
    lines = lengths > 1e-9
    if lines.any():
        geometry[lines] = shapely.linestrings(data[lines, :4].reshape(-1, 2, 2))
    if (~lines).any():
        geometry[~lines] = shapely.points(data[~lines, :2])

    groups: dict[tuple[int, int], list[int]] = {}
    for index, key in enumerate(keys.tolist()):
        groups.setdefault((owners[index][0], key), []).append(index)
    materials: dict[int, shapely.Geometry] = {}
    for (number, key), members in sorted(groups.items(), key=lambda g: (-g[0][1], g[0][0])):
        if key not in materials:
            materials[key] = outlines.above(key * quantum + DEPTH_TOLERANCE)
        material = materials[key]
        if material.is_empty:
            continue
        radius = cutters[number].radius
        if radius <= LATERAL_TOLERANCE:
            continue
        zone = material.buffer(radius - LATERAL_TOLERANCE, quad_segs=32)
        shapely.prepare(zone)
        indexes = np.array(members, dtype=np.intp)
        hits = indexes[shapely.intersects(zone, geometry[indexes])]
        if len(hits) == 0:
            continue
        hit_distance = shapely.distance(material, geometry[hits])
        for index, distance in zip(hits.tolist(), hit_distance.tolist()):
            amount = radius - distance
            if amount > LATERAL_TOLERANCE:
                _, prog, line = owners[index]
                if distance <= 0 and (prog, line) in events.gouge:
                    continue  # the axis is over material: a depth error, already measured
                _keep_worst(events.lateral, (prog, line), amount,
                            (data[index, 0] + data[index, 2]) / 2, (data[index, 1] + data[index, 3]) / 2)
    # For a move that cuts into a wall the height map reads the whole wall height; the exact
    # sideways amount is the useful number, so it replaces that reading.
    for key in events.lateral:
        events.gouge.pop(key, None)


def cell_size(cutters: dict[int, Cutter], stock_x: float, stock_y: float) -> tuple[float, bool]:
    """0.01 in, finer for small tools; coarsened only for stock far beyond the machine."""
    wanted = 0.01
    if cutters:
        wanted = min(wanted, min(c.radius for c in cutters.values()) / 3)
    most = 6_000_000
    needed = math.sqrt(max(stock_x * stock_y, 0.0) / most)
    if needed > wanted:
        oversize = stock_x > machine.TRAVEL_X + 2 or stock_y > machine.TRAVEL_Y + 2
        return needed, not oversize
    return wanted, False
