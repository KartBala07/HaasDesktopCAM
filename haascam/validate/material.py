"""End-of-run checks on what is left of the stock: leftover material and holding tabs."""

from __future__ import annotations

import numpy as np
import shapely

from .. import machine
from ..models import JobSettings, PartModel
from .findings import Findings
from .surface import Grid, Outlines, mesh_triangles

LEFTOVER_THRESHOLD = 0.005
TAB_MIN_THICKNESS = 0.015  # a thinner skin does not hold a part
SLUG_MIN_AREA = 0.001  # sq in; smaller crumbs are ignored
_RAY_LENGTH = 1.0
# more than this share of the features' volume left uncut: the program does not make the part
NOT_MADE_SHARE = 0.5
# one piece of stock counts as "the frame" for a tab if it also holds another tab, or runs
# along this share of the stock edge
_FRAME_EDGE_SHARE = 0.25


def mask_of(geometry: shapely.Geometry, grid: Grid) -> np.ndarray:
    xs, ys = np.meshgrid(grid.xs, grid.ys)
    if geometry.is_empty:
        return np.zeros(xs.shape, dtype=bool)
    shapely.prepare(geometry)
    return shapely.contains_xy(geometry, xs.ravel(), ys.ravel()).reshape(xs.shape)


def _dilate(values: np.ndarray) -> np.ndarray:
    """3x3 maximum."""
    out = values.copy()
    out[1:] = np.maximum(out[1:], values[:-1])
    out[:-1] = np.maximum(out[:-1], values[1:])
    both = out.copy()
    out[:, 1:] = np.maximum(out[:, 1:], both[:, :-1])
    out[:, :-1] = np.maximum(out[:, :-1], both[:, 1:])
    return out


def _unreachable(part: PartModel, grid: Grid) -> np.ndarray:
    shapes = []
    tris = mesh_triangles(part)
    for feature in part.features:
        if feature.kind != "unreachable":
            continue
        for poly in feature.region:
            if len(poly.outer) >= 3:
                shapes.append(shapely.Polygon(poly.outer, poly.holes))
        for face in feature.face_ids:
            if 0 <= face < len(part.mesh.face_ranges):
                first, count = part.mesh.face_ranges[face]
                for tri in tris[first : first + count]:
                    polygon = shapely.Polygon(tri[:, :2])
                    if polygon.area > 1e-9:
                        shapes.append(polygon)
    if not shapes:
        return np.zeros((grid.ny, grid.nx), dtype=bool)
    return mask_of(shapely.union_all(shapes).buffer(grid.cell), grid)


def _cut_floor(part: PartModel, settings: JobSettings) -> float:
    """Z the outline has to reach to count as cut: stock bottom, or the part bottom in a vise."""
    if settings.workholding == "vise":
        return -(settings.top_allowance + part.size[2])
    return -part.stock[2]


def leftover(
    heights: np.ndarray,
    surface: np.ndarray,
    silhouette: np.ndarray,
    part: PartModel,
    grid: Grid,
    settings: JobSettings,
    findings: Findings,
) -> float:
    target = np.maximum(_dilate(surface), _cut_floor(part, settings))
    machinable = silhouette & ~_unreachable(part, grid)
    excess = np.where(machinable, heights - target, 0.0)
    worst = float(max(excess.max(), 0.0))
    _part_not_made(heights, surface, target, machinable, part, grid, findings)
    remaining = excess.copy()
    reach = int(0.3 / grid.cell) + 1
    for _ in range(5):
        j, i = divmod(int(remaining.argmax()), grid.nx)
        value = float(remaining[j, i])
        if value <= LEFTOVER_THRESHOLD:
            break
        findings.add(
            "leftover",
            f"Up to {value:.3f} in of material is left above the finished part near "
            f"X{grid.xs[i]:.3f} Y{grid.ys[j]:.3f}. Machine it with a pass or smaller tool, "
            "or finish it by hand.",
            severity="warning",
        )
        remaining[max(0, j - reach) : j + reach, max(0, i - reach) : i + reach] = 0.0
    return worst


def _part_not_made(heights, surface, target, machinable, part, grid, findings) -> None:
    """Error if most of the material below the part's top face is still there."""
    if machine.check_envelope(part.size):
        return  # parts beyond the travel cannot be cut completely; preflight blocks them
    inside = surface[machinable & np.isfinite(surface)]
    if inside.size == 0:
        return
    top = float(inside.max())  # the facing skin above the part is not a feature
    required = np.where(machinable, np.clip(top - target, 0.0, None), 0.0)
    remaining = np.where(machinable, np.clip(np.minimum(heights, top) - target, 0.0, None), 0.0)
    volume = float(required.sum()) * grid.cell**2
    if volume < 0.002:
        return
    share = float(remaining.sum()) / float(required.sum())
    if share > NOT_MADE_SHARE:
        findings.add(
            "leftover",
            f"{share:.0%} of the material that the part's features require removing ({volume:.3f} cubic in) "
            "is still there, so this program does not make the part. Check the work offset, the direction "
            "of X and Y, and that every operation is included.",
            key="not-made",
        )


def _region_labels(mask: np.ndarray) -> np.ndarray:
    """Grid of region ids for the True cells, -1 elsewhere."""
    out = np.full(mask.shape, -1, dtype=np.intp)
    row, start, end, labels = components(mask)
    for j, a, b, label in zip(row.tolist(), start.tolist(), end.tolist(), labels.tolist()):
        out[j, a:b] = label
    return out


def _runs(flags: np.ndarray) -> list[np.ndarray]:
    """Index groups of consecutive True samples on a closed loop."""
    if flags.all():
        return [np.arange(len(flags))]
    shift = int(np.argmin(flags))
    rolled = np.roll(flags, -shift)
    change = np.diff(np.concatenate([[False], rolled, [False]]).astype(np.int8))
    return [(np.arange(a, b) + shift) % len(flags)
            for a, b in zip(np.nonzero(change == 1)[0], np.nonzero(change == -1)[0])]


def tabs(
    heights: np.ndarray,
    silhouette: np.ndarray,
    outlines: Outlines,
    part: PartModel,
    grid: Grid,
    settings: JobSettings,
    findings: Findings,
) -> str:
    """Is the part still held after the outline has been cut through?"""
    stock_x, stock_y, stock_z = part.stock
    vise = settings.workholding == "vise"
    cut = heights <= _cut_floor(part, settings) + TAB_MIN_THICKNESS
    severity = "error" if settings.tabs > 0 else "warning"
    cell = grid.cell
    detail = ("The outline is cut down to the part bottom, or the job has no outline." if vise
              else "The outline is cut free of the stock, or the job has no outline.")
    has_outline = any(feature.kind == "contour" for feature in part.features)
    # the pieces of stock outside the part: what a tab can hold on to
    regions = _region_labels(~cut & ~silhouette)
    edge = np.concatenate([regions[0], regions[-1], regions[:, 0], regions[:, -1]])
    edge_share = {int(k): n / len(edge) for k, n in zip(*np.unique(edge[edge >= 0], return_counts=True))}

    for polygon in outlines.silhouette_parts():
        ring = shapely.geometry.polygon.orient(polygon.buffer(cell), 1.0).exterior
        distances = np.arange(0.0, ring.length, cell)
        if len(distances) < 8:
            continue
        here = shapely.get_coordinates(shapely.line_interpolate_point(ring, distances))
        ahead = shapely.get_coordinates(shapely.line_interpolate_point(ring, (distances + cell) % ring.length))
        back = shapely.get_coordinates(shapely.line_interpolate_point(ring, (distances - cell) % ring.length))
        tangent = ahead - back
        tangent /= np.maximum(np.linalg.norm(tangent, axis=1), 1e-12)[:, None]
        normal = np.column_stack([tangent[:, 1], -tangent[:, 0]])
        steps = np.arange(int(_RAY_LENGTH / cell), dtype=float) * cell
        px = here[:, 0, None] + normal[:, 0, None] * steps
        py = here[:, 1, None] + normal[:, 1, None] * steps
        outside = (px < 0) | (py < 0) | (px >= stock_x) | (py >= stock_y)
        i = np.clip(np.floor(px / cell), 0, grid.nx - 1).astype(np.intp)
        j = np.clip(np.floor(py / cell), 0, grid.ny - 1).astype(np.intp)
        through = cut[j, i] & ~outside
        inside = silhouette[j, i] & ~outside
        inside[:, :2] = False

        def first(flags):
            return np.where(flags.any(1), flags.argmax(1), len(steps))

        at_cut, at_out, at_part = first(through), first(outside), first(inside)
        stop = np.minimum(at_out, at_part)
        is_cut = at_cut < stop
        # samples with no stock beside them, or facing another wall of the part, say nothing
        counted = np.nonzero(is_cut | ((at_part >= at_out) & (at_out >= 2)))[0]
        flags = ~is_cut[counted]
        if len(flags) == 0:
            continue  # the part reaches the edge of the stock: there is no outline to cut
        if flags.mean() > 0.5:
            if has_outline:
                if vise:
                    findings.add(
                        "outline-not-cut",
                        f"The program cuts down to the part bottom around only {1 - flags.mean():.0%} of "
                        "the part outline, so the part is not cut down to its bottom all the way around. "
                        "Cut the outline down to the part bottom.",
                        severity="warning",
                        key=float(polygon.area),
                    )
                else:
                    findings.add(
                        "outline-not-cut",
                        f"The program cuts through around only {1 - flags.mean():.0%} of the part outline, so the "
                        "part stays attached to the stock and has to be cut out separately.",
                        severity="warning",
                        key=float(polygon.area),
                    )
            continue
        if vise:
            detail = "The outline is cut down to the part bottom, so the part stays joined to the vise stock."
            continue
        # which piece of stock each uncut sample runs into
        near = np.where(outside, -1, regions[j, i])
        region_of = near[np.arange(len(near)), (near >= 0).argmax(1)]
        bridges = []
        for run in _runs(flags):
            if len(run) < 2:
                continue
            found = region_of[counted[run]]
            found = found[found >= 0]
            bridges.append(int(np.bincount(found).argmax()) if len(found) else -1)
        holding = [
            label for label in bridges
            if label >= 0 and (bridges.count(label) >= 2 or edge_share.get(label, 0.0) >= _FRAME_EDGE_SHARE)
        ]
        if len(bridges) < 2:
            findings.add(
                "tabs",
                f"The outline is cut through and only {len(bridges)} holding tab(s) remain, so the part can "
                "break loose. Keep at least 2 tabs (lift over them on every pass below tab height).",
                severity=severity,
            )
        elif len(holding) < 2:
            findings.add(
                "tabs",
                f"The outline cut removes the stock margin beside the tabs: {len(bridges)} tabs are left, but "
                f"only {len(holding)} still join surrounding stock. Use a larger margin or a smaller cutter "
                "for the outline.",
                severity=severity,
            )
        else:
            detail = f"The outline is cut through and {len(holding)} holding tabs remain."
    return detail


def components(solid: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """4-connected regions as horizontal runs: (row, first column, end column, region id)."""
    padded = np.zeros((solid.shape[0], solid.shape[1] + 2), dtype=np.int8)
    padded[:, 1:-1] = solid
    change = np.diff(padded, axis=1)
    row, start = np.nonzero(change == 1)
    end = np.nonzero(change == -1)[1]
    parent = list(range(len(row)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    offsets = np.searchsorted(row, np.arange(solid.shape[0] + 1, dtype=np.intp))
    starts, ends = start.tolist(), end.tolist()
    for j in range(1, solid.shape[0]):
        a, a_end = int(offsets[j - 1]), int(offsets[j])
        b, b_end = a_end, int(offsets[j + 1])
        while a < a_end and b < b_end:
            if starts[a] < ends[b] and starts[b] < ends[a]:
                parent[root(a)] = root(b)
            if ends[a] < ends[b]:
                a += 1
            else:
                b += 1
    labels = np.array([root(i) for i in range(len(row))], dtype=np.intp)
    return row, start, end, labels


def loose_slugs(
    heights: np.ndarray, floor: np.ndarray, part: PartModel, grid: Grid,
    settings: JobSettings, findings: Findings,
) -> None:
    """Pieces of stock cut free that are neither the part nor joined to the surrounding frame."""
    if settings.workholding == "vise":
        return  # everything stays joined to the gripped stock below the part
    solid = heights > _cut_floor(part, settings) + TAB_MIN_THICKNESS
    if solid.all():
        return
    row, start, end, labels = components(solid)
    if len(row) == 0:
        return
    # cells that are finished part material, kept clear of walls by the lateral tolerance
    material = np.isfinite(floor)
    before = np.zeros((grid.ny, grid.nx + 1), dtype=np.int64)
    np.cumsum(material, axis=1, dtype=np.int64, out=before[:, 1:])
    is_part = before[row, end] > before[row, start]
    on_edge = (row == 0) | (row == grid.ny - 1) | (start == 0) | (end == grid.nx)
    held = set(labels[is_part | on_edge].tolist())
    slugs = []
    for label in set(labels.tolist()) - held:
        runs = labels == label
        area = float((end[runs] - start[runs]).sum(dtype=np.int64)) * grid.cell**2
        if area < SLUG_MIN_AREA:
            continue
        x_low, x_high = float(start[runs].min()) * grid.cell, float(end[runs].max()) * grid.cell
        y_low, y_high = float(row[runs].min()) * grid.cell, float(row[runs].max() + 1) * grid.cell
        slugs.append((area, (x_low + x_high) / 2, (y_low + y_high) / 2, x_high - x_low, y_high - y_low))
    for area, x, y, width, depth in sorted(slugs, reverse=True):
        findings.add(
            "loose-slug",
            f"A loose piece of stock about {width:.3f} x {depth:.3f} in is cut free near X{x:.3f} "
            f"Y{y:.3f}. Stop and remove it before the cutter catches it, or hold it down.",
            severity="warning",
        )
