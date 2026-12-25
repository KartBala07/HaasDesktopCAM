"""Operation order: physical precedence constraints and the fewest manual tool loads."""

from __future__ import annotations

import math

import shapely
from shapely.geometry import LineString, Point, Polygon

from ..models import Feature
from .geom import Ctx

# the order used to break ties
RANK = {"face": 0, "spot": 1, "drill": 2, "bore": 3, "pocket": 3, "pocket_rest": 4,
        "surface": 5, "chamfer": 6, "contour": 7}
_ADJACENT = 0.16  # a chamfer cutter this close to a wall needs that wall cut first
_EFFORT = 200_000


def clearing_features(features: list[Feature], hole: Feature) -> set[str]:
    """Features whose machining removes the stock above a hole that starts below the top."""
    if hole.center is None:
        return set()
    found = set()
    for other in features:
        if other.id == hole.id or other.z_bottom < hole.z_top - 0.003:
            continue
        if other.kind in ("pocket", "step"):
            if any(Polygon(p.outer).buffer(0.003).contains(Point(hole.center))
                   for p in other.region if len(p.outer) >= 3):
                found.add(other.id)
        elif (other.kind == "hole" and other.center and other.diameter and hole.diameter
              and math.dist(other.center, hole.center) < 0.003
              and other.diameter > hole.diameter + 0.003 and other.z_bottom > hole.z_bottom + 0.003):
            found.add(other.id)
    return found


def _outline(feature: Feature):
    lines = [LineString(e) for e in feature.edges if len(e) >= 2]
    lines += [LineString(p.outer + p.outer[:1]) for p in feature.region if len(p.outer) >= 3]
    if not lines and feature.center and feature.diameter:
        lines = [Point(feature.center).buffer(feature.diameter / 2).exterior]
    return shapely.multilinestrings(lines) if lines else None


def constraints(ctx: Ctx, entries: list) -> set[tuple[int, int]]:
    """(i, j): entry i must be cut before entry j."""
    features = {f.id: f for f in ctx.part.features}
    outlines: dict[str, object] = {}

    def outline(fid):
        if fid not in outlines:
            outlines[fid] = _outline(features[fid])
        return outlines[fid]

    def adjacent(a: str, b: str) -> bool:
        one, two = outline(a), outline(b)
        return one is not None and two is not None and one.distance(two) < _ADJACENT

    late = {i for i, e in enumerate(entries)  # through openings that could free material
            if e.kind in ("pocket", "pocket_rest") and features[e.feature_id].through}
    edges = set()
    for i, a in enumerate(entries):
        for j, b in enumerate(entries):
            if i == j:
                continue
            same = a.feature_id == b.feature_id
            before = (
                (a.kind == "face" and b.kind != "face")
                or (b.kind == "contour" and a.kind != "contour")
                or (same and a.kind == "spot" and b.kind in ("drill", "bore"))
                or (same and a.kind == "drill" and b.kind == "bore")
                or (same and a.kind == "pocket" and b.kind == "pocket_rest")
                or (same and a.kind == b.kind == "surface" and a.tool.kind == "flat" and b.tool.kind == "ball")
                or (b.kind == "chamfer" and a.kind in ("drill", "bore", "pocket", "pocket_rest", "surface")
                    and adjacent(a.feature_id, b.feature_id))
                or (j in late and i not in late and a.kind not in ("chamfer", "contour"))
            )
            if before:
                edges.add((i, j))
    return edges


def preferences(ctx: Ctx, entries: list) -> set[tuple[int, int]]:
    """Orderings that are worth keeping but not required: spot and drill a hole while the
    stock above it is still there to start on."""
    features = {f.id: f for f in ctx.part.features}
    edges = set()
    for spot in (e for e in entries if e.kind == "spot"):
        clearing = clearing_features(ctx.part.features, features[spot.feature_id])
        for i, a in enumerate(entries):
            if a.feature_id == spot.feature_id and a.kind in ("spot", "drill"):
                edges |= {(i, j) for j, b in enumerate(entries) if b.feature_id in clearing}
    return edges


def violates(entries: list, edges: set[tuple[int, int]]) -> bool:
    return any(i > j for i, j in edges)


def _predecessors(count: int, edges) -> list[int] | None:
    """Bit masks of what must come first, or None if the edges contain a cycle."""
    masks = [0] * count
    for i, j in edges:
        masks[j] |= 1 << i
    done, progress = 0, True
    while progress:
        progress = False
        for i in range(count):
            if not done >> i & 1 and not masks[i] & ~done:
                done |= 1 << i
                progress = True
    return masks if done == (1 << count) - 1 else None


def tool_loads(entries: list) -> int:
    return sum(1 for i, e in enumerate(entries) if not i or e.tool.id != entries[i - 1].tool.id)


def sequence(entries: list, edges: set, soft: set = frozenset()) -> list:
    """The order with the fewest tool loads that satisfies the constraints.

    The soft orderings are followed as well whenever that costs no extra load.
    """
    hard = _search(entries, edges)
    if hard is None:
        raise ValueError("the operation constraints contradict each other")
    if soft:
        both = _search(entries, edges | soft)
        if both is not None and tool_loads(both) <= tool_loads(hard):
            return both
    return hard


def _search(entries: list, edges: set) -> list | None:
    """None if the edges contradict each other.

    Branch and bound over which tool to load next. Once a tool is in, everything it is
    allowed to cut is cut (that never costs a load). Ties keep the RANK order, because the
    first solution found at the best length is kept. Deterministic, with capped effort.
    """
    count = len(entries)
    if count < 2:
        return list(entries)
    masks = _predecessors(count, edges)
    if masks is None:
        return None
    preferred = sorted(range(count), key=lambda i: (
        RANK[entries[i].kind], entries[i].kind == "surface" and entries[i].tool.kind == "ball", i))
    tool_of = [e.tool.id for e in entries]
    of_tool: dict[str, list[int]] = {}
    for i in preferred:
        of_tool.setdefault(tool_of[i], []).append(i)
    full = (1 << count) - 1
    best: list | None = None
    best_loads = count + 1
    budget = max(50, _EFFORT // count)
    seen: dict[int, int] = {}

    def load(done: int, tool: str) -> tuple[int, list[int]]:
        cut = []
        progress = True
        while progress:
            progress = False
            for i in of_tool[tool]:
                if not done >> i & 1 and not masks[i] & ~done:
                    done |= 1 << i
                    cut.append(i)
                    progress = True
                    break
        return done, cut

    def search(done: int, loads: int, order: list[int]) -> None:
        nonlocal best, best_loads, budget
        if done == full:
            if loads < best_loads:
                best, best_loads = order, loads
            return
        remaining = sum(1 for members in of_tool.values() if any(not done >> i & 1 for i in members))
        if loads + remaining >= best_loads or seen.get(done, count + 1) <= loads:
            return
        if budget <= 0 and best is not None:
            return
        budget -= 1
        seen[done] = loads
        options: list[str] = []
        for i in preferred:
            if not done >> i & 1 and not masks[i] & ~done and tool_of[i] not in options:
                options.append(tool_of[i])
        for tool in options:
            after, cut = load(done, tool)
            search(after, loads + 1, order + cut)

    search(0, 0, [])
    return [entries[i] for i in best]
