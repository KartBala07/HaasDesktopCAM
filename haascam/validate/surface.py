"""The finished part, seen from +Z: height raster and exact "material above z" outlines."""

from __future__ import annotations

import numpy as np
import shapely

from ..models import PartModel

_EPS = 1e-9
_CHUNK_CELLS = 2_000_000


class Grid:
    """Cell centres over the stock, x in [0, stock_x], y in [0, stock_y]."""

    def __init__(self, stock_x: float, stock_y: float, cell: float) -> None:
        self.cell = cell
        self.nx = max(1, int(np.ceil(stock_x / cell - 1e-9)))
        self.ny = max(1, int(np.ceil(stock_y / cell - 1e-9)))
        self.xs = (np.arange(self.nx) + 0.5) * cell
        self.ys = (np.arange(self.ny) + 0.5) * cell

    def window(self, x_low: float, x_high: float, y_low: float, y_high: float):
        """Index ranges of the cell centres inside the box, or None."""
        c = self.cell
        i0 = max(0, int(x_low / c - 0.5) if x_low > 0 else 0)
        j0 = max(0, int(y_low / c - 0.5) if y_low > 0 else 0)
        i1 = min(self.nx, int(x_high / c + 0.5) + 1)
        j1 = min(self.ny, int(y_high / c + 0.5) + 1)
        if i1 <= i0 or j1 <= j0:
            return None
        return i0, i1, j0, j1


def _ranges(start: np.ndarray, count: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """For each k: (k, start[k] + 0 .. count[k]-1), flattened."""
    start = np.asarray(start, dtype=np.intp)
    count = np.asarray(count, dtype=np.intp)
    owner = np.repeat(np.arange(len(count), dtype=np.intp), count)
    offset = (np.arange(int(count.sum(dtype=np.int64)), dtype=np.intp)
              - np.repeat(np.cumsum(count, dtype=np.intp) - count, count))
    return owner, start[owner] + offset


def rasterise(tris: np.ndarray, grid: Grid, dx: float = 0.0, dy: float = 0.0) -> np.ndarray:
    """Highest part surface at (cell centre + (dx, dy)), -inf where there is none."""
    out = np.full(grid.nx * grid.ny, -np.inf)
    if len(tris) == 0:
        return out.reshape(grid.ny, grid.nx)
    tris = tris - np.array([dx, dy, 0.0])
    normal = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    length = np.linalg.norm(normal, axis=1)
    # vertical faces cover no area in XY: the faces above and below define the heights
    keep = np.abs(normal[:, 2]) > 1e-4 * np.maximum(length, 1e-30)
    tris, normal = tris[keep], normal[keep]
    if len(tris) == 0:
        return out.reshape(grid.ny, grid.nx)
    c = grid.cell
    x, y, z = tris[:, :, 0], tris[:, :, 1], tris[:, :, 2]
    j0 = np.clip(np.ceil((y.min(1) - _EPS) / c - 0.5), 0, grid.ny).astype(np.intp)
    j1 = np.clip(np.floor((y.max(1) + _EPS) / c - 0.5), -1, grid.ny - 1).astype(np.intp)
    owner, row = _ranges(j0, np.maximum(j1 - j0 + 1, 0))
    if len(owner) == 0:
        return out.reshape(grid.ny, grid.nx)
    yr = grid.ys[row]

    x_low = np.full(len(owner), np.inf)
    x_high = np.full(len(owner), -np.inf)
    for a, b in ((0, 1), (1, 2), (2, 0)):
        xa, ya, xb, yb = x[owner, a], y[owner, a], x[owner, b], y[owner, b]
        rise = yb - ya
        valid = (np.abs(rise) > 1e-12) & (yr >= np.minimum(ya, yb) - _EPS) & (yr <= np.maximum(ya, yb) + _EPS)
        t = np.clip((yr - ya) / np.where(valid, rise, 1.0), 0.0, 1.0)
        cross = xa + t * (xb - xa)
        x_low = np.where(valid, np.minimum(x_low, cross), x_low)
        x_high = np.where(valid, np.maximum(x_high, cross), x_high)
    found = x_high >= x_low
    owner, row, x_low, x_high = owner[found], row[found], x_low[found], x_high[found]
    i0 = np.clip(np.ceil((x_low - _EPS) / c - 0.5), 0, grid.nx).astype(np.intp)
    i1 = np.clip(np.floor((x_high + _EPS) / c - 0.5), -1, grid.nx - 1).astype(np.intp)
    count = np.maximum(i1 - i0 + 1, 0)

    gx = -normal[:, 0] / normal[:, 2]
    gy = -normal[:, 1] / normal[:, 2]
    z_low, z_high = z.min(1), z.max(1)
    total = np.cumsum(count, dtype=np.int64)
    start = 0
    while start < len(count):
        base = total[start] - count[start]
        stop = max(start + 1, int(np.searchsorted(total, base + _CHUNK_CELLS, side="right")))
        span, i = _ranges(i0[start:stop], count[start:stop])
        span += start
        tri = owner[span]
        height = z[tri, 0] + gx[tri] * (grid.xs[i] - x[tri, 0]) + gy[tri] * (grid.ys[row[span]] - y[tri, 0])
        height = np.clip(height, z_low[tri], z_high[tri])
        np.maximum.at(out, row[span] * grid.nx + i, height)
        start = stop
    return out.reshape(grid.ny, grid.nx)


def _union(pieces: list) -> shapely.Geometry:
    try:
        return shapely.union_all(pieces)  # much faster than a snapped union
    except shapely.errors.GEOSException:
        return shapely.union_all(pieces, grid_size=1e-6)


class Outlines:
    """XY projection of all part material above a height (exact, from the mesh triangles)."""

    def __init__(self, tris: np.ndarray) -> None:
        a, b, c = tris[:, 0], tris[:, 1], tris[:, 2]
        area = (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])
        keep = np.abs(area) > 1e-10
        self.tris = tris[keep]
        self.z_min = self.tris[:, :, 2].min(1)
        self.z_max = self.tris[:, :, 2].max(1)
        self.top = float(self.z_max.max()) if len(self.tris) else -np.inf
        self.polygons = shapely.polygons(self.tris[:, :, :2]) if len(self.tris) else np.array([], dtype=object)
        self._cache: dict[bytes, shapely.Geometry] = {}
        self._last: tuple[float, np.ndarray, shapely.Geometry] | None = None

    def above(self, level: float) -> shapely.Geometry:
        full = self.z_min >= level
        partial = np.nonzero((self.z_max > level) & ~full)[0]
        key = np.packbits(full).tobytes() if len(partial) == 0 else None
        if key is not None and key in self._cache:
            return self._cache[key]
        # Levels are asked for from high to low, so the previous outline is part of this one:
        # only the triangles that are new need to be added to it.
        if self._last is not None and self._last[0] >= level:
            _, done, previous = self._last
            pieces = [previous, *self.polygons[full & ~done]]
        else:
            pieces = list(self.polygons[full])
        for index in partial:
            clipped = []
            corners = self.tris[index]
            for k in range(3):
                p, q = corners[k], corners[(k + 1) % 3]
                if p[2] >= level:
                    clipped.append(p[:2])
                if (p[2] >= level) != (q[2] >= level):
                    t = (level - p[2]) / (q[2] - p[2])
                    clipped.append(p[:2] + t * (q[:2] - p[:2]))
            if len(clipped) >= 3:
                polygon = shapely.polygons(np.array(clipped))
                if polygon.area > 1e-10:
                    pieces.append(polygon)
        union = _union(pieces) if pieces else shapely.Polygon()
        if key is not None:
            self._cache[key] = union
        self._last = (level, full, union)
        return union

    def silhouette_parts(self) -> list[shapely.Polygon]:
        """Outer outlines of the part, holes filled."""
        union = self.above(-np.inf)
        parts = [p for p in shapely.get_parts(union) if p.geom_type == "Polygon" and p.area > 1e-6]
        filled = shapely.union_all([shapely.Polygon(p.exterior) for p in parts])
        return [p for p in shapely.get_parts(filled) if p.geom_type == "Polygon" and not p.is_empty]


def mesh_triangles(part: PartModel) -> np.ndarray:
    positions = np.asarray(part.mesh.positions, dtype=float)
    if positions.size == 0 or positions.size % 9 or not np.isfinite(positions).all():
        return np.empty((0, 3, 3))
    return positions.reshape(-1, 3, 3)
