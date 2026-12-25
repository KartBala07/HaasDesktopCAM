"""Vertical ray casting and XY projections of a triangle mesh (numpy and shapely only)."""

from __future__ import annotations

import numpy as np
import shapely
from shapely.geometry import Polygon
from shapely.geometry.polygon import orient

_PAIR_LIMIT = 1_000_000  # points x triangles evaluated at once


class HeightField:
    """Answers "what is the highest (or lowest) surface above this XY?" from a binned mesh."""

    def __init__(self, triangles: np.ndarray):
        xy = triangles[:, :, :2]
        d1, d2 = xy[:, 1] - xy[:, 0], xy[:, 2] - xy[:, 0]
        det = d1[:, 0] * d2[:, 1] - d1[:, 1] * d2[:, 0]
        keep = np.abs(det) > 1e-12  # vertical triangles cannot block a vertical ray
        self.triangles = triangles[keep]
        self.d1, self.d2, self.det = d1[keep], d2[keep], det[keep]
        if not len(self.triangles):
            self.cells: dict[int, np.ndarray] = {}
            self.low, self.size, self.n = np.zeros(2), np.ones(2), 1
            return
        xy = self.triangles[:, :, :2]
        self.low = xy.min(axis=(0, 1)) - 1e-6
        extent = xy.max(axis=(0, 1)) + 1e-6 - self.low
        self.n = int(np.clip(np.sqrt(len(self.triangles)) / 1.5, 8, 96))
        self.size = extent / self.n
        first = self._cell(xy.min(axis=1) - 1e-7)
        last = self._cell(xy.max(axis=1) + 1e-7)
        cells: dict[int, list[int]] = {}
        for i, ((x0, y0), (x1, y1)) in enumerate(zip(first.tolist(), last.tolist())):
            for cx in range(x0, x1 + 1):
                for cy in range(y0, y1 + 1):
                    cells.setdefault(cx * self.n + cy, []).append(i)
        self.cells = {key: np.array(value, dtype=np.intp) for key, value in cells.items()}

    def _cell(self, xy: np.ndarray) -> np.ndarray:
        return np.clip(((xy - self.low) / self.size).astype(np.intp), 0, self.n - 1)

    def _hits(self, points: np.ndarray, candidates: np.ndarray):
        """(z, hit) arrays of shape (points, candidates)."""
        origin = self.triangles[candidates, 0]
        d1, d2, det = self.d1[candidates], self.d2[candidates], self.det[candidates]
        qx = points[:, 0, None] - origin[:, 0]
        qy = points[:, 1, None] - origin[:, 1]
        u = (qx * d2[:, 1] - qy * d2[:, 0]) / det
        v = (d1[:, 0] * qy - d1[:, 1] * qx) / det
        hit = (u >= -1e-7) & (v >= -1e-7) & (u + v <= 1 + 1e-7)
        rise1 = self.triangles[candidates, 1, 2] - origin[:, 2]
        rise2 = self.triangles[candidates, 2, 2] - origin[:, 2]
        return origin[:, 2] + u * rise1 + v * rise2, hit

    def extreme(self, points: np.ndarray, lowest: bool = False) -> np.ndarray:
        """Highest z (or lowest) at each XY point; -inf (+inf) where there is no surface."""
        points = np.asarray(points, dtype=float).reshape(-1, 2)
        empty = np.inf if lowest else -np.inf
        result = np.full(len(points), empty)
        if not self.cells or not len(points):
            return result
        outside = np.any((points < self.low) | (points > self.low + self.size * self.n), axis=1)
        cell = self._cell(points)
        keys = np.where(outside, -1, cell[:, 0] * self.n + cell[:, 1])
        order = np.argsort(keys, kind="stable")
        unique, starts = np.unique(keys[order], return_index=True)
        for key, start, stop in zip(unique.tolist(), starts, [*starts[1:], len(order)]):
            candidates = self.cells.get(key)
            if candidates is None:
                continue
            members = order[start:stop]
            step = max(1, _PAIR_LIMIT // len(candidates))
            for k in range(0, len(members), step):
                chunk = members[k : k + step]
                z, hit = self._hits(points[chunk], candidates)
                z = np.where(hit, z, empty)
                result[chunk] = z.min(axis=1) if lowest else z.max(axis=1)
        return result


def _clip_above(triangle: np.ndarray, level: float) -> list[tuple[float, float]]:
    """XY polygon of the part of a triangle above z = level."""
    points = []
    for i in range(3):
        a, b = triangle[i], triangle[(i + 1) % 3]
        if a[2] > level:
            points.append((a[0], a[1]))
        if (a[2] > level) != (b[2] > level):
            t = (level - a[2]) / (b[2] - a[2])
            points.append((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
    return points


def polygons_of(geometry, min_area: float = 1e-5) -> list[Polygon]:
    """The polygons in any shapely geometry, exterior counter-clockwise, holes clockwise."""
    if geometry is None or geometry.is_empty:
        return []
    parts = shapely.get_parts(geometry)
    found = []
    for part in parts:
        if part.geom_type == "Polygon":
            if part.area > min_area:
                found.append(orient(part, sign=1.0))
        elif part.geom_type in ("MultiPolygon", "GeometryCollection"):
            found += polygons_of(part, min_area)
    return found


def union(geometries):
    """Union that closes the hairline gaps left by floating point between neighbouring faces."""
    geometries = list(geometries)
    if not geometries:
        return Polygon()
    merged = shapely.union_all(geometries, grid_size=1e-7)
    return merged.buffer(1e-5, join_style="mitre").buffer(-1e-5, join_style="mitre")


def projection(triangles: np.ndarray, level: float = -np.inf):
    """XY outline of whatever part of the triangles lies above z = level."""
    if not len(triangles):
        return Polygon()
    xy = triangles[:, :, :2]
    d1, d2 = xy[:, 1] - xy[:, 0], xy[:, 2] - xy[:, 0]
    flat = np.abs(d1[:, 0] * d2[:, 1] - d1[:, 1] * d2[:, 0]) > 1e-10
    z = triangles[:, :, 2]
    above = flat & (z.max(axis=1) > level)
    whole = above & (z.min(axis=1) >= level)
    shapes = list(shapely.polygons(xy[whole])) if whole.any() else []
    for triangle in triangles[above & ~whole]:
        ring = _clip_above(triangle, level)
        if len(ring) >= 3:
            shapes.append(Polygon(ring))
    return union(shapes)
