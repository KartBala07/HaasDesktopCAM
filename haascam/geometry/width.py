"""Narrowest channel a cutter has to enter to cover a region."""

from __future__ import annotations

import math

import numpy as np
import shapely
from shapely.geometry import Point, Polygon
from shapely.ops import nearest_points

from .raster import polygons_of

_CORNER_SLACK = 0.45  # x radius; a square corner leaves (sqrt 2 - 1) x radius uncut
_RESIDUAL_AREA = 2e-5


def ring_turns(coords: np.ndarray) -> np.ndarray:
    """Signed turn angle at each vertex of an open ring (positive = left)."""
    incoming = coords - np.roll(coords, 1, axis=0)
    outgoing = np.roll(coords, -1, axis=0) - coords
    cross = incoming[:, 0] * outgoing[:, 1] - incoming[:, 1] * outgoing[:, 0]
    return np.arctan2(cross, (incoming * outgoing).sum(axis=1))


def narrowest(free, region) -> float | None:
    """Largest cutter diameter that still reaches all of `region` while staying inside `free`.

    `free` is where the cutter may be (the region itself for a closed pocket). None means
    nothing limits the diameter. Square and filleted corners are not counted as channels.
    """
    target = region.buffer(0.002)
    spaces = [
        # Union leaves pin-prick holes behind; they are not islands.
        Polygon(p.exterior, [i for i in p.interiors if Polygon(i).area > 1e-6])
        for p in polygons_of(free)
        if p.intersects(region)
    ]
    region_count = len(polygons_of(region))
    gap = math.inf
    acute: list[tuple[float, float, float]] = []  # (x, y, reach along the wall per unit radius)
    for space in spaces:
        rings = [space.exterior, *space.interiors]
        for i, first in enumerate(rings):
            for second in rings[i + 1 :]:
                distance = first.distance(second)
                if distance < gap:
                    a, b = nearest_points(first, second)
                    if target.contains(Point((a.x + b.x) / 2, (a.y + b.y) / 2)):
                        gap = distance
        for ring in rings:
            coords = np.asarray(ring.coords)[:-1]
            turns = ring_turns(coords)
            for (x, y), turn in zip(coords[turns > math.pi / 2 + 0.02], turns[turns > math.pi / 2 + 0.02]):
                acute.append((x, y, math.tan(turn / 2)))

    def covers(width: float) -> bool:
        radius = width / 2
        eroded = polygons_of(shapely.union_all(spaces).buffer(-radius, quad_segs=16), 0.0)
        kept = [p for p in eroded if p.buffer(radius, quad_segs=16).intersection(region).area > 1e-6]
        if not kept or len(kept) > region_count:
            return False
        opened = shapely.union_all(kept).buffer(radius * (1 + _CORNER_SLACK) + 5e-4, quad_segs=16)
        residual = region.difference(opened)
        for x, y, reach in acute:
            residual = residual.difference(Point(x, y).buffer(radius * reach + 1e-3))
        return residual.area < _RESIDUAL_AREA

    if not spaces:
        return None
    x0, y0, x1, y1 = region.bounds
    limit = max(x1 - x0, y1 - y0) + 0.01
    passed, failed, width = 0.0, None, 0.01
    while width < limit:  # coverage is not monotonic, so look for the first failure
        if not covers(width):
            failed = width
            break
        passed, width = width, width * 1.25
    if failed is None:
        if covers(limit):
            return None if math.isinf(gap) else gap
        failed = limit
    for _ in range(14):
        middle = (passed + failed) / 2
        if covers(middle):
            passed = middle
        else:
            failed = middle
    return min(passed, gap)
