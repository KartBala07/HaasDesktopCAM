"""Orientation advisor helpers (DESIGN.md section 10).

Setups from face visibility, thin-wall ratio from the height field, and the ranking keys.
Pure numpy; no OCC here.
"""

from __future__ import annotations

from typing import Any, Iterable

import numpy as np

from .raster import HeightField

AXES = ("+Z", "-Z", "+X", "-X", "+Y", "-Y")
OPPOSITE = {"+Z": "-Z", "-Z": "+Z", "+X": "-X", "-X": "+X", "+Y": "-Y", "-Y": "+Y"}
THIN_CAUTION = 4.0
_MIN_CELLS = 10
_LEVELS = 8


def hidden_faces(visibility: Any) -> set[int]:
    """Faces that have hidden surface from this direction."""
    return {face for group in visibility.groups for face in group}


def setup_cover(
    up_axis: str, hidden_by_axis: dict[str, set[int]], workholding: str
) -> tuple[int, list[str], set[int]]:
    """Setups to reach every face from `up_axis`, plus faces no axis can reach.

    Starts with this setup, then greedily covers the faces hidden from it with visible faces
    from the other axes. In a vise the grip stock must also be faced off from the opposite
    side; that flip is added once and not counted twice.
    """
    unreachable: set[int] = set.intersection(*(set(hidden_by_axis.get(a, set())) for a in AXES))
    remaining = set(hidden_by_axis.get(up_axis, set())) - unreachable
    used: list[str] = []
    while remaining:
        best_axis, best_gain = None, set()
        for axis in AXES:
            if axis == up_axis or axis in used:
                continue
            gain = remaining - hidden_by_axis.get(axis, set())
            if len(gain) > len(best_gain):
                best_axis, best_gain = axis, gain
        if best_axis is None or not best_gain:
            break
        used.append(best_axis)
        remaining -= best_gain
    if workholding == "vise":
        flip = OPPOSITE[up_axis]
        if flip not in used:
            used.append(flip)
    return 1 + len(used), used, unreachable


def _run_lengths(mask: np.ndarray) -> np.ndarray:
    """Length of the horizontal True run through each cell, in cells (0 off the mask)."""
    start = mask & ~np.pad(mask[:, :-1], ((0, 0), (1, 0)), constant_values=False)
    labels = np.cumsum(start.ravel()).reshape(mask.shape)
    out = np.zeros(mask.shape, dtype=np.float64)
    if mask.any():
        counts = np.bincount(labels[mask])
        out[mask] = counts[labels[mask]]
    return out


def _best_region(ratio: np.ndarray, mask: np.ndarray, min_cells: int = _MIN_CELLS) -> float:
    """Highest ratio in a connected mask region of at least `min_cells` cells."""
    flat_ratio = ratio.ravel()
    flat_mask = mask.ravel()
    if not flat_mask.any():
        return 0.0
    ny, nx = mask.shape
    order = np.argsort(flat_ratio)[::-1]
    visited = np.zeros(flat_ratio.size, dtype=bool)
    best = 0.0
    for start in order:
        value = float(flat_ratio[start])
        if value <= best:
            break
        if visited[start] or not flat_mask[start]:
            continue
        stack = [int(start)]
        visited[start] = True
        count, peak = 0, 0.0
        while stack:
            i = stack.pop()
            count += 1
            if flat_ratio[i] > peak:
                peak = float(flat_ratio[i])
            x = i % nx
            y = i // nx
            if x > 0:
                j = i - 1
                if flat_mask[j] and not visited[j]:
                    visited[j] = True
                    stack.append(j)
            if x + 1 < nx:
                j = i + 1
                if flat_mask[j] and not visited[j]:
                    visited[j] = True
                    stack.append(j)
            if y > 0:
                j = i - nx
                if flat_mask[j] and not visited[j]:
                    visited[j] = True
                    stack.append(j)
            if y + 1 < ny:
                j = i + nx
                if flat_mask[j] and not visited[j]:
                    visited[j] = True
                    stack.append(j)
        if count >= min_cells and peak > best:
            best = peak
    return best


def thin_wall_ratio(field: HeightField, size: Iterable[float]) -> float:
    """Tallest unsupported height divided by local thickness, and the whole-part ratio.

    Samples about eight levels of the height field, measures the shorter of the X and Y run
    lengths through each cell as its local thickness, and takes the largest ratio over regions
    of at least ten cells. The whole part's height / smaller footprint side is compared too.
    Returns 0 when the result is below 1.
    """
    x, y, z = (float(v) for v in size)
    whole = z / min(x, y) if min(x, y) > 0 else 0.0
    best = 0.0
    n = int(field.n)
    dx, dy = float(field.size[0]), float(field.size[1])
    if n >= 2 and dx > 0 and dy > 0 and field.cells:
        xs = field.low[0] + (np.arange(n, dtype=float) + 0.5) * dx
        ys = field.low[1] + (np.arange(n, dtype=float) + 0.5) * dy
        gx, gy = np.meshgrid(xs, ys)
        heights = field.extreme(np.column_stack([gx.ravel(), gy.ravel()])).reshape(n, n)
        valid = np.isfinite(heights)
        if int(valid.sum()) >= _MIN_CELLS:
            top = float(heights[valid].max())
            low_top = float(heights[valid].min())
            if top > low_top + 1e-9:
                for level in np.linspace(low_top, top, _LEVELS + 2)[1:-1]:
                    unsupported = top - float(level)
                    if unsupported <= 0:
                        continue
                    mask = valid & (heights >= level)
                    if int(mask.sum()) < _MIN_CELLS:
                        continue
                    run_x = _run_lengths(mask)
                    run_y = _run_lengths(mask.T).T
                    thickness = np.minimum(run_x * dx, run_y * dy)
                    ratio = np.where(
                        mask & (thickness > 0),
                        unsupported / np.maximum(thickness, 1e-12),
                        0.0,
                    )
                    best = max(best, _best_region(ratio, mask))
    result = max(best, whole)
    if result < 1.0:
        return 0.0
    return round(float(result), 2)


def cautions(ratio: float, unreachable: set[int]) -> list[str]:
    out: list[str] = []
    if ratio > THIN_CAUTION:
        out.append(
            f"Tall thin wall: about {ratio:.1f} times as high as it is thick. "
            "It can flex and chatter: take light finishing passes."
        )
    if unreachable:
        count = len(unreachable)
        if count == 1:
            out.append(
                "1 face cannot be reached from any side with straight tools. "
                "Change the design or finish it by hand. "
                "It is not included in the setup count."
            )
        else:
            out.append(
                f"{count} faces cannot be reached from any side with straight tools. "
                "Change the design or finish it by hand. "
                "They are not included in the setup count."
            )
    return out


def reasons(
    *,
    setups: int,
    unreachable_count: int,
    height: float,
    lowest: bool,
    fits: bool,
    workholding: str,
) -> list[str]:
    """Two to four short sentences with numbers explaining the rank."""
    out: list[str] = []
    if not fits:
        out.append(
            "It does not fit: too big for the travel, or too tall under the spindle "
            "with this workholding."
        )
    if unreachable_count == 0:
        out.append("Every feature can be reached from above.")
    elif unreachable_count == 1:
        out.append("1 area is hidden from above and needs another setup.")
    else:
        out.append(
            f"{unreachable_count} areas are hidden from above and need another setup."
        )
    if workholding == "vise":
        if setups <= 2:
            out.append("Needs 2 setups: this one, then turn over to face off the grip stock.")
        else:
            out.append(
                f"Needs {setups} setups, including turning it over to face off the grip stock."
            )
    elif setups > 1:
        out.append(
            f"Needs {setups} setups: this face first, then {setups - 1} more for the hidden faces."
        )
    if lowest:
        out.append(f"Lowest position: {height:.3f} in tall, so tools can be short and stiff.")
    else:
        out.append(
            f"Stands {height:.3f} in tall, so it needs longer tools "
            "and leaves less room under the spindle."
        )
    return out[:4]
