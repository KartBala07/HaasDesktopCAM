"""Part geometry queries: forbidden regions, vertical probes, loops and the drop cutter."""

from __future__ import annotations

import math
import threading
from collections import OrderedDict
from dataclasses import dataclass

import numpy as np
import shapely
from shapely.geometry import LineString, Polygon, box

from .. import machine
from ..models import Feature, JobSettings, PartModel
from .common import MARGIN, QUAD_SEGS, Refusal

_GRID = 1e-6


def polygons(geometry) -> list[Polygon]:
    """The non-degenerate polygons inside any shapely geometry."""
    if geometry is None or geometry.is_empty:
        return []
    if geometry.geom_type == "Polygon":
        return [geometry] if geometry.area > 1e-7 else []
    return [p for part in getattr(geometry, "geoms", []) for p in polygons(part)]


def _union(items) -> shapely.Geometry:
    if len(items) == 0:
        return Polygon()
    return shapely.union_all(items, grid_size=_GRID)


def _triangle_polys(xy: np.ndarray):
    return shapely.polygons(shapely.linearrings(xy))


@dataclass(frozen=True)
class Hole:
    x: float
    y: float
    r: float
    through: bool
    bottom: float  # depth of the full diameter (for through holes: where the hole exits)
    tip: float | None  # model drill point depth, None for a flat or through hole
    mouth: float  # surface height just outside the hole
    counterbore: bool  # a smaller coaxial hole continues below
    below: float | None  # next surface under a through hole that does not exit the part


class Ctx:
    """Everything derived from one (part, settings) pair, with caches."""

    def __init__(self, part: PartModel, settings: JobSettings):
        self.part = part
        self.settings = settings
        self.ta = settings.top_allowance
        self.height = float(part.size[2])
        self.stock = tuple(float(v) for v in part.stock)
        self.part_top = -self.ta
        self.bottom = -(self.ta + self.height)  # part bottom in both workholdings
        if settings.workholding == "vise":
            self.breakthrough = machine.DEFAULT_BREAKTHROUGH
            self.jaw_top = -self.stock[2] + settings.grip_depth  # part bottom - VISE_JAW_GAP
            self.z_limit = self.jaw_top
        else:
            spare = max(0.0, settings.spoilboard_thickness - machine.SPOILBOARD_RESERVE)
            self.breakthrough = min(machine.DEFAULT_BREAKTHROUGH, spare)
            self.jaw_top = None
            self.z_limit = self.bottom - spare
        sx, sy = self.stock[0], self.stock[1]
        self.window = (*self._span(sx, machine.TRAVEL_X), *self._span(sy, machine.TRAVEL_Y))
        x0, x1, y0, y1 = self.window
        self.window_poly = box(x0, y0, x1, y1)

        tri = np.asarray(part.mesh.positions, dtype=float).reshape(-1, 3, 3)
        self.tri = tri
        if len(tri) and (tri[:, :, 2].max() > 1e-3 or tri[:, :, 2].min() < self.bottom - 2e-3):
            self.broken = "the part mesh does not sit in the stock as described"
        elif not len(tri):
            self.broken = "the part has no mesh"
        else:
            self.broken = None
        a, b, c = tri[:, 0], tri[:, 1], tri[:, 2]
        area = (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])
        self.flat_area = area
        solid = np.abs(area) > 1e-9  # vertical triangles add nothing to a projection
        self._zmin = tri[:, :, 2].min(axis=1)
        self._zmax = tri[:, :, 2].max(axis=1)
        self._solid = solid
        ranges = part.mesh.face_ranges or [(0, len(tri))]
        self._faces = []
        for first, count in ranges:
            index = np.arange(first, min(first + count, len(tri)))
            index = index[solid[index]]
            if len(index):
                self._faces.append((index, float(self._zmin[index].min()), float(self._zmax[index].max())))
        self._face_union: dict[int, object] = {}
        self._forbidden: dict[float, object] = {}
        self._keepout: dict[tuple[float, float], object] = {}
        self._xy_min = tri[:, :, :2].min(axis=1)
        self._xy_max = tri[:, :, :2].max(axis=1)
        self._footprint = None
        self._holes: dict[str, Hole] = {}
        self._cutters: dict[float, DropCutter] = {}
        self.paths: dict[tuple, object] = {}

    def _span(self, stock: float, travel: float) -> tuple[float, float]:
        slack = travel - stock
        if slack >= 0:
            return (-slack / 2, stock + slack / 2)
        return (stock / 2 - travel / 2, stock / 2 + travel / 2)

    # projections -------------------------------------------------------------

    def forbidden(self, z: float):
        """XY projection of all part material above z (+1e-4)."""
        cut = z + 1e-4
        key = round(cut, 5)
        found = self._forbidden.get(key)
        if found is not None:
            return found
        pieces = []
        for number, (index, low, high) in enumerate(self._faces):
            if high <= cut:
                continue
            if low > cut:
                union = self._face_union.get(number)
                if union is None:
                    union = _union(_triangle_polys(self.tri[index][:, :, :2]))
                    self._face_union[number] = union
                pieces.append(union)
                continue
            above = index[self._zmin[index] > cut]
            if len(above):
                pieces.extend(_triangle_polys(self.tri[above][:, :, :2]))
            for i in index[(self._zmin[index] <= cut) & (self._zmax[index] > cut)]:
                clipped = _clip_above(self.tri[i], cut)
                if clipped is not None:
                    pieces.append(clipped)
        result = shapely.simplify(_union(pieces), 5e-5)
        self._forbidden[key] = result
        return result

    def keepout(self, z: float, distance: float):
        """Where the centre of a cutter of this reach may not be at depth z."""
        key = (round(z, 5), round(distance, 5))
        found = self._keepout.get(key)
        if found is None:
            found = self.forbidden(z).buffer(distance, quad_segs=QUAD_SEGS)
            self._keepout[key] = found
        return found

    def free(self, bound, z: float, r: float, stock: float = 0.0, z_stock: float = 0.0):
        """Tool centre area inside `bound` at depth z, `stock` away from the part."""
        area = bound.difference(self.keepout(z - z_stock, r + stock + MARGIN))
        return area.intersection(self.window_poly)

    @property
    def footprint(self):
        """XY area of the part's bottom face."""
        if self._footprint is None:
            index = np.where(self._solid & (self._zmax < self.bottom + 2e-3))[0]
            self._footprint = _union(_triangle_polys(self.tri[index][:, :, :2])) if len(index) else Polygon()
        return self._footprint

    @property
    def silhouette(self):
        """Outer outline of the whole part, holes filled."""
        parts = [Polygon(p.exterior) for p in polygons(self.forbidden(self.bottom))]
        for feature in self.part.features:
            if feature.kind == "contour":
                parts += [Polygon(p.outer) for p in feature.region if len(p.outer) >= 3]
        return _union([p if p.is_valid else p.buffer(0) for p in parts])

    # probes ------------------------------------------------------------------

    def heights(self, x: float, y: float) -> list[float]:
        """Z of every surface crossed by the vertical line at (x, y), highest first."""
        hit = np.where(
            self._solid
            & (self._xy_min[:, 0] <= x + 1e-9) & (self._xy_max[:, 0] >= x - 1e-9)
            & (self._xy_min[:, 1] <= y + 1e-9) & (self._xy_max[:, 1] >= y - 1e-9))[0]
        if not len(hit):
            return []
        a, b, c = self.tri[hit, 0], self.tri[hit, 1], self.tri[hit, 2]
        area = self.flat_area[hit]
        u = ((x - a[:, 0]) * (c[:, 1] - a[:, 1]) - (y - a[:, 1]) * (c[:, 0] - a[:, 0])) / area
        v = ((b[:, 0] - a[:, 0]) * (y - a[:, 1]) - (b[:, 1] - a[:, 1]) * (x - a[:, 0])) / area
        inside = (u >= -1e-7) & (v >= -1e-7) & (u + v <= 1 + 1e-7)
        z = a[:, 2] + u * (b[:, 2] - a[:, 2]) + v * (c[:, 2] - a[:, 2])
        return sorted((float(value) for value in z[inside]), reverse=True)

    def top(self, x: float, y: float) -> float | None:
        found = self.heights(x, y)
        return found[0] if found else None

    def _ring(self, x: float, y: float, r: float) -> list[float | None]:
        angles = (0.131 + i * math.pi / 4 for i in range(8))
        return [self.top(x + r * math.cos(t), y + r * math.sin(t)) for t in angles]

    def hole(self, feature: Feature) -> Hole:
        key = feature.model_dump_json()
        found = self._holes.get(key)
        if found is None:
            found = self._holes[key] = self._probe_hole(feature)
        return found

    def _probe_hole(self, feature: Feature) -> Hole:
        if feature.center is None or not feature.diameter or feature.diameter <= 0:
            raise Refusal("the hole has no centre or diameter")
        x, y = feature.center
        r = feature.diameter / 2
        rim = [z for z in self._ring(x, y, 0.96 * r) if z is not None]
        centre = self.top(x, y)
        counterbore = any(
            f.kind == "hole" and f.id != feature.id and f.center and f.diameter
            and math.dist(f.center, feature.center) < 0.003
            and f.diameter < feature.diameter - 0.003 and f.z_bottom < feature.z_bottom - 0.003
            for f in self.part.features)
        below = None
        tip = None
        if feature.through and not counterbore:
            bottom = max(self.bottom, feature.z_bottom)
            if rim and max(rim) > bottom + 0.004:
                raise Refusal("the hole is described as through but there is material inside it")
            if bottom > self.bottom + 0.004:
                under = [z for z in self.heights(x, y) if z < bottom - 0.004]
                below = under[0] if under else self.bottom
            else:
                bottom = self.bottom
            through = True
        else:
            through = False
            if rim:
                floor = float(np.median(rim))
            elif counterbore:
                floor = feature.z_bottom
            else:
                raise Refusal("no floor was found under the blind hole")
            if abs(floor - feature.z_bottom) > 0.5 * r + 0.01:
                raise Refusal("the hole depth does not match the part surface")
            bottom = floor
            if centre is not None and not counterbore and centre < floor - 0.004:
                slope = (floor - centre) / (0.96 * r)
                bottom = floor + 0.04 * r * slope
                tip = centre
            if centre is not None and centre > floor + 0.004:
                raise Refusal("the floor of this hole is not flat or a drill point")
            bottom = max(bottom, feature.z_bottom) if tip is not None else bottom
        mouth_ring = [z for z in self._ring(x, y, r + 0.003) if z is not None]
        mouth = float(np.median(mouth_ring)) if mouth_ring else feature.z_top
        return Hole(x, y, r, through, bottom, tip, mouth, counterbore, below)

    def cutter(self, r: float) -> "DropCutter":
        key = round(r, 6)
        if key not in self._cutters:
            self._cutters[key] = DropCutter(self.tri, r)
        return self._cutters[key]


def _clip_above(tri: np.ndarray, z: float):
    points = []
    for i in range(3):
        a, b = tri[i], tri[(i + 1) % 3]
        if a[2] > z:
            points.append((a[0], a[1]))
        if (a[2] > z) != (b[2] > z):
            t = (z - a[2]) / (b[2] - a[2])
            points.append((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
    if len(points) < 3:
        return None
    polygon = Polygon(points)
    return polygon if polygon.area > 1e-12 else None


_CACHE: "OrderedDict[tuple[int, str], Ctx]" = OrderedDict()
_CACHE_LOCK = threading.Lock()


def context(part: PartModel, settings: JobSettings) -> Ctx:
    key = (id(part), settings.model_dump_json())
    with _CACHE_LOCK:
        ctx = _CACHE.get(key)
        if ctx is None or ctx.part is not part:
            ctx = _CACHE[key] = Ctx(part, settings)
        _CACHE.move_to_end(key)
        while len(_CACHE) > 4:
            _CACHE.popitem(last=False)
    return ctx


class Loop:
    """A closed polyline addressed by arc length. An open path is used out-and-back."""

    def __init__(self, points):
        kept: list[tuple[float, float]] = []
        for x, y in points:
            if not kept or math.dist(kept[-1], (x, y)) > 2e-5:
                kept.append((float(x), float(y)))
        while len(kept) > 1 and math.dist(kept[0], kept[-1]) <= 2e-5:
            kept.pop()
        self.points = kept
        closed = kept + kept[:1]
        self.cum = [0.0]
        for a, b in zip(closed, closed[1:]):
            self.cum.append(self.cum[-1] + math.dist(a, b))
        self.length = self.cum[-1]

    @classmethod
    def out_and_back(cls, points) -> "Loop":
        points = list(points)
        return cls(points + points[-2:0:-1])

    def at(self, s: float) -> tuple[float, float]:
        if self.length <= 0:
            return self.points[0]
        s %= self.length
        i = min(max(int(np.searchsorted(self.cum, s, side="right")) - 1, 0), len(self.points) - 1)
        a, b = self.points[i], self.points[(i + 1) % len(self.points)]
        span = self.cum[i + 1] - self.cum[i]
        t = (s - self.cum[i]) / span if span > 0 else 0.0
        return (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))

    def walk(self, s0: float, s1: float):
        """(x, y, s) for every vertex after s0 up to and including s1; wraps around."""
        if self.length <= 0:
            return
        lap = math.floor(s0 / self.length)
        while lap * self.length < s1:
            for i in range(len(self.points)):
                s = lap * self.length + self.cum[i]
                if s0 + 2e-5 < s < s1 - 2e-5:
                    yield (*self.points[i], s)
            lap += 1
        yield (*self.at(s1), s1)

    def nearest(self, point) -> tuple[float, float]:
        """(arc length, distance) of the closest point to `point`."""
        a = np.array(self.points)
        d = np.roll(a, -1, axis=0) - a
        size = (d * d).sum(axis=1)
        size[size == 0] = 1.0
        t = np.clip(((np.array(point) - a) * d).sum(axis=1) / size, 0, 1)
        gap = np.hypot(*(a + d * t[:, None] - np.array(point)).T)
        i = int(gap.argmin())
        return (self.cum[i] + t[i] * (self.cum[i + 1] - self.cum[i]), float(gap[i]))

    def line(self) -> LineString:
        return LineString(self.points + self.points[:1])


class DropCutter:
    """Exact drop cutter for a ball end mill against the mesh triangles."""

    def __init__(self, tri: np.ndarray, r: float):
        self.tri = tri
        self.r = r
        self.cell = max(r, 0.05)
        low = np.floor((tri[:, :, :2].min(axis=1) - r) / self.cell).astype(np.intp)
        high = np.floor((tri[:, :, :2].max(axis=1) + r) / self.cell).astype(np.intp)
        bins: dict[tuple[int, int], list[int]] = {}
        for i, (a, b) in enumerate(zip(low.tolist(), high.tolist())):
            for cx in range(a[0], b[0] + 1):
                for cy in range(a[1], b[1] + 1):
                    bins.setdefault((cx, cy), []).append(i)
        self.bins = {k: np.array(v, dtype=np.intp) for k, v in bins.items()}
        self.known: dict[tuple[float, float], float] = {}

    def tip(self, xy: np.ndarray) -> np.ndarray:
        """Lowest gouge-free tip height at each (x, y); -inf where nothing is below."""
        xy = np.asarray(xy, dtype=float).reshape(-1, 2)
        keys = list(map(tuple, xy.tolist()))
        fresh = [i for i, key in enumerate(keys) if key not in self.known]
        if fresh:
            self.known.update(zip((keys[i] for i in fresh), self._drop(xy[fresh]).tolist()))
        return np.array([self.known[key] for key in keys])

    def _drop(self, xy: np.ndarray) -> np.ndarray:
        out = np.full(len(xy), -np.inf)
        cells = np.floor(xy / self.cell).astype(np.intp)
        order: dict[tuple[int, int], list[int]] = {}
        for i, key in enumerate(map(tuple, cells.tolist())):
            order.setdefault(key, []).append(i)
        for key, members in order.items():
            tris = self.bins.get(key)
            if tris is None:
                continue
            chunk = max(1, 200_000 // len(tris))
            for start in range(0, len(members), chunk):
                index = members[start:start + chunk]
                out[index] = self._contact(xy[index], self.tri[tris]) - self.r
        return out

    def _contact(self, p: np.ndarray, tri: np.ndarray) -> np.ndarray:
        r2 = self.r * self.r
        px, py = p[:, 0][:, None, None], p[:, 1][:, None, None]
        vx, vy, vz = tri[None, :, :, 0], tri[None, :, :, 1], tri[None, :, :, 2]
        d2 = (vx - px) ** 2 + (vy - py) ** 2
        with np.errstate(invalid="ignore", divide="ignore"):
            best = np.where(d2 <= r2, vz + np.sqrt(np.maximum(r2 - d2, 0)), -np.inf).max(axis=(1, 2))
            edge = np.roll(tri, -1, axis=1) - tri
            size = np.linalg.norm(edge, axis=2)
            u = edge / np.where(size > 0, size, 1)[:, :, None]
            wx, wy, wz = px - vx, py - vy, -vz + 0 * px
            a = wx * u[None, :, :, 0] + wy * u[None, :, :, 1] + wz * u[None, :, :, 2]
            qa = 1 - u[None, :, :, 2] ** 2
            qb = wz - a * u[None, :, :, 2]
            qc = wx * wx + wy * wy + wz * wz - a * a - r2
            disc = qb * qb - qa * qc
            zc = (-qb + np.sqrt(np.maximum(disc, 0))) / np.where(qa > 1e-10, qa, 1)
            foot = a + zc * u[None, :, :, 2]
            ok = (disc >= 0) & (qa > 1e-10) & (foot >= -1e-9) & (foot <= size[None] + 1e-9) & (size[None] > 0)
            best = np.maximum(best, np.where(ok, zc, -np.inf).max(axis=(1, 2)))

            p0, p1, p2 = tri[:, 0], tri[:, 1], tri[:, 2]
            n = np.cross(p1 - p0, p2 - p0)
            norm = np.linalg.norm(n, axis=1)
            n = n / np.where(norm > 0, norm, 1)[:, None]
            n[n[:, 2] < 0] *= -1
            area = (p1[:, 0] - p0[:, 0]) * (p2[:, 1] - p0[:, 1]) - (p1[:, 1] - p0[:, 1]) * (p2[:, 0] - p0[:, 0])
            usable = (n[:, 2] > 1e-6) & (np.abs(area) > 1e-12)
            if usable.any():
                p0, p1, p2, n, area = p0[usable], p1[usable], p2[usable], n[usable], area[usable]
                qx = p[:, 0][:, None] - self.r * n[None, :, 0] - p0[None, :, 0]
                qy = p[:, 1][:, None] - self.r * n[None, :, 1] - p0[None, :, 1]
                s = (qx * (p2[:, 1] - p0[:, 1]) - qy * (p2[:, 0] - p0[:, 0])) / area
                t = ((p1[:, 0] - p0[:, 0]) * qy - (p1[:, 1] - p0[:, 1]) * qx) / area
                inside = (s >= -1e-9) & (t >= -1e-9) & (s + t <= 1 + 1e-9)
                plane = p0[None, :, 2] + (self.r - n[None, :, 0] * (p[:, 0][:, None] - p0[None, :, 0])
                                          - n[None, :, 1] * (p[:, 1][:, None] - p0[None, :, 1])) / n[None, :, 2]
                best = np.maximum(best, np.where(inside, plane, -np.inf).max(axis=1))
        return best
