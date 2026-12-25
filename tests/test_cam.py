"""CAM tests. Cuts are checked by brute force against a height map sampled from the mesh,
using an independent parser of the posted G-code."""

from __future__ import annotations

import itertools
import math
import random
import re
import time
from functools import cache
from types import SimpleNamespace

import numpy as np
import pytest
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import linemerge, unary_union

from haascam.cam import (CamError, baseline_plan, candidate_tools, comment_text, generate,
                         sanitize_plan, setup_sheet)
from haascam.cam.order import sequence, tool_loads
from haascam.models import (Calibration, CuttingData, Feature, Finding, JobSettings, Mesh,
                            Operation, PartModel, Plan, Poly, Unmachined)
from haascam.samples import SAMPLES, sample_path
from haascam.tools import default_tools

TA, MARGIN = 0.02, 0.35
SETTINGS = JobSettings(margin_xy=MARGIN, top_allowance=TA)


# fixtures ----------------------------------------------------------------------


def mesh_of(shape) -> Mesh:
    positions, ranges = [], []
    for face in shape.Faces():
        vertices, triangles = face.tessellate(0.0005, 0.2)
        first = len(positions) // 9
        for triangle in triangles:
            for index in triangle:
                v = vertices[index]
                positions += [v.x, v.y, v.z]
        ranges.append((first, len(triangles)))
    return Mesh(positions=positions, normals=[0.0] * len(positions), face_ranges=ranges, edges=[])


def rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def part_of(shape, size, features, name, margin=MARGIN) -> PartModel:
    return PartModel(filename=name, source_units="inch", metadata={}, solids=1, size=size,
                     stock=(size[0] + 2 * margin, size[1] + 2 * margin, size[2] + TA), volume=1.0,
                     features=features, mesh=mesh_of(shape), findings=[])


def feature(fid, kind, z_top, z_bottom, **extra) -> Feature:
    return Feature(id=fid, kind=kind, label=f"{kind} {fid}", z_top=z_top, z_bottom=z_bottom,
                   depth=z_top - z_bottom, **extra)


@cache
def plate() -> PartModel:
    """3 x 2.4 x 0.5 plate: every hole type, a pocket with an island, a step and a chamfer."""
    import cadquery as cq

    m, top, bottom = MARGIN, -TA, -(TA + 0.5)

    def box(x0, y0, z0, x1, y1, z1):
        return cq.Solid.makeBox(x1 - x0, y1 - y0, z1 - z0, cq.Vector(m + x0, m + y0, z0))

    def cylinder(x, y, z0, z1, d):
        return cq.Solid.makeCylinder(d / 2, z1 - z0, cq.Vector(x, y, z0), cq.Vector(0, 0, 1))

    def cone(x, y, z0, r0, z1, r1):
        return cq.Solid.makeCone(r0, r1, z1 - z0, cq.Vector(x, y, z0), cq.Vector(0, 0, 1))

    blank = box(0, 0, bottom, 3, 2.4, top).cut(box(-1, 2.0, top - 0.2, 4, 3, 1))
    body = cq.Workplane(obj=blank).faces(">Z").edges().chamfer(0.03).val()
    pocket = cq.Workplane(obj=box(1.0, 0.5, top - 0.25, 2.2, 1.5, 1.0)).edges("|Z").fillet(0.07).val()
    pocket = pocket.cut(cylinder(m + 1.6, m + 1.0, -1, 2, 0.3))
    point = 0.1005 / math.tan(math.radians(59))
    holes = {"H1": (0.65, 0.65), "H2": (0.65, 1.55), "H3": (2.8, 0.65), "H4": (2.8, 1.55),
             "H6": (1.6, 2.1 - 0.02)}
    cuts = [
        pocket,
        cylinder(*holes["H1"], -1, 1, 0.25),
        cylinder(*holes["H2"], top - 0.3, 1, 0.201),
        cone(*holes["H2"], top - 0.3 - point, 0.0, top - 0.3, 0.1005),
        cylinder(*holes["H3"], top - 0.25, 1, 0.3),
        cylinder(*holes["H4"], -1, 1, 0.136),
        cylinder(*holes["H4"], top - 0.15, 1, 0.25),
        cylinder(*holes["H6"], -1, 1, 0.136),
        cone(*holes["H6"], top - 0.042, 0.068, top, 0.11),
    ]
    shape = body.cut(*cuts).clean()

    def hole(fid, at, z_top, z_bottom, d, through=False, **extra):
        return feature(fid, "hole", z_top, z_bottom, center=holes[at], diameter=d, through=through, **extra)

    outline = rect(m, m, m + 3, m + 2.4)
    low = top - 0.03
    edge = rect(m, m, m + 3, m + 2.0)
    features = [
        hole("H1", "H1", top, bottom, 0.25, True),
        hole("H2", "H2", top, top - 0.3, 0.201, cone_angle=118.0),
        hole("H3", "H3", top, top - 0.25, 0.3),
        hole("H4", "H4", top, top - 0.15, 0.25, counterbore_of="H5"),
        hole("H5", "H4", top - 0.15, bottom, 0.136, True),
        hole("H6", "H6", top - 0.042, bottom, 0.136, True),
        feature("P1", "pocket", top, top - 0.25, corner_radius=0.07, min_width=0.35,
                region=[Poly(outer=rect(m + 1.0, m + 0.5, m + 2.2, m + 1.5))]),
        feature("S1", "step", top, top - 0.2, open_sides=True,
                region=[Poly(outer=rect(m, m + 2.0, m + 3, m + 2.4))]),
        feature("CH1", "chamfer", top, low, edges=[edge + edge[:1]], chamfer_width=0.03, cone_angle=90.0),
        feature("CH2", "chamfer", top, top - 0.042, center=holes["H6"], diameter=0.22,
                cone_angle=90.0, chamfer_width=0.042),
        feature("C1", "contour", top, bottom, through=True, region=[Poly(outer=outline)]),
    ]
    return part_of(shape, (3.0, 2.4, 0.5), features, "plate.step")


@cache
def dome() -> PartModel:
    """Round boss with a spherical cap: surfacing and a contour on a curve."""
    import cadquery as cq

    radius, rim, height = 0.5, 0.25, 0.45
    cap = height - rim
    sphere = (radius**2 + cap**2) / (2 * cap)
    mid_x = radius / 2
    mid_z = height - sphere + math.sqrt(sphere**2 - mid_x**2)
    knob = (cq.Workplane("XZ").moveTo(0, 0).lineTo(radius, 0).lineTo(radius, rim)
            .threePointArc((mid_x, mid_z), (0, height)).close()
            .revolve(360, (0, 0, 0), (0, 1, 0)).val())
    centre = MARGIN + radius
    knob = knob.translate(cq.Vector(centre, centre, -(TA + height)))
    circle = [(centre + radius * math.cos(a), centre + radius * math.sin(a))
              for a in np.linspace(0, math.tau, 180, endpoint=False)]
    features = [
        feature("F1", "surface", -TA, -TA - cap, region=[Poly(outer=circle)]),
        feature("C1", "contour", -TA, -TA - height, through=True, region=[Poly(outer=circle)]),
    ]
    return part_of(knob, (1.0, 1.0, height), features, "dome.step")


@cache
def planned(name: str):
    part = {"plate": plate, "dome": dome}[name]()
    tools = default_tools()
    plan = baseline_plan(part, tools, SETTINGS)
    return part, tools, plan


@cache
def sample_plan(name: str):
    from haascam.geometry import load_part_inprocess

    part = load_part_inprocess(sample_path(name), SETTINGS)
    return part, default_tools(), baseline_plan(part, default_tools(), SETTINGS)


def validator():
    from haascam import validate

    return validate


# independent G-code reader ------------------------------------------------------

WORD = re.compile(r"([A-Z])(-?\d*\.?\d+\.?)")


def moves(text: str) -> list[dict]:
    """Cutting and rapid moves in inches: {tool, code, a, b, f, line, rpm}."""
    out, scale, motion, cycle, tool, rpm, feed = [], 1.0, None, None, None, 0, 0.0
    pos = [0.0, 0.0, 10.0]
    for number, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"\(.*?\)", "", raw).strip()
        if not line or line == "%" or line.startswith("O"):
            continue
        words = WORD.findall(line)
        g = [int(float(v)) for k, v in words if k == "G"]
        value = {k: float(v) for k, v in words if k not in "GM"}
        if 21 in g:
            scale = 1 / 25.4
        if 53 in g:
            pos[2] = 10.0
            continue
        if "S" in value:
            rpm = value["S"]
        if "H" in value:
            tool = int(value["H"])
        if "F" in value:
            feed = value["F"] * scale
        for code in g:
            if code in (0, 1, 2, 3):
                motion, cycle = code, None
            elif code in (81, 83):
                cycle = {"code": code, "z": value["Z"] * scale, "r": value["R"] * scale, "initial": pos[2]}
            elif code == 80:
                cycle, motion = None, None
        target = [value[k] * scale if k in value else pos[i] for i, k in enumerate("XYZ")]
        if cycle:
            if "X" in value or "Y" in value or "Z" in value:
                at = [target[0], target[1], cycle["initial"]]
                out.append(dict(tool=tool, code=0, a=list(pos), b=at, f=140, line=number, rpm=rpm))
                out.append(dict(tool=tool, code=cycle["code"], a=[at[0], at[1], cycle["r"]],
                                b=[at[0], at[1], cycle["z"]], f=feed, line=number, rpm=rpm))
                pos = at
            continue
        if motion is None or not any(k in value for k in "XYZIJ"):
            continue
        if motion in (2, 3):
            cx, cy = pos[0] + value.get("I", 0) * scale, pos[1] + value.get("J", 0) * scale
            rho = math.hypot(pos[0] - cx, pos[1] - cy)
            assert abs(rho - math.hypot(target[0] - cx, target[1] - cy)) <= 0.0006, raw
            start = math.atan2(pos[1] - cy, pos[0] - cx)
            end = math.atan2(target[1] - cy, target[0] - cx)
            sweep = (start - end if motion == 2 else end - start) % math.tau or math.tau
            previous = list(pos)
            for i in range(1, 73):
                angle = start + sweep * i / 72 * (-1 if motion == 2 else 1)
                point = [cx + rho * math.cos(angle), cy + rho * math.sin(angle),
                         pos[2] + (target[2] - pos[2]) * i / 72]
                out.append(dict(tool=tool, code=motion, a=previous, b=point, f=feed, line=number, rpm=rpm))
                previous = point
        else:
            out.append(dict(tool=tool, code=motion, a=list(pos), b=target,
                            f=140 if motion == 0 else feed, line=number, rpm=rpm))
        pos = target
    return out


class HeightMap:
    """Highest part surface on a grid, sampled straight from the mesh triangles."""

    def __init__(self, part: PartModel, cell: float = 0.005):
        self.cell = cell
        self.x0 = self.y0 = -0.5
        nx = int((part.stock[0] + 1) / cell) + 1
        ny = int((part.stock[1] + 1) / cell) + 1
        self.z = np.full((ny, nx), -np.inf)
        for tri in np.array(part.mesh.positions).reshape(-1, 3, 3):
            a, b, c = tri
            area = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            if abs(area) < 1e-10:
                continue
            i0, i1 = math.ceil((tri[:, 0].min() - self.x0) / cell), int((tri[:, 0].max() - self.x0) / cell)
            j0, j1 = math.ceil((tri[:, 1].min() - self.y0) / cell), int((tri[:, 1].max() - self.y0) / cell)
            if i1 < i0 or j1 < j0:
                continue
            x, y = np.meshgrid(self.x0 + cell * np.arange(i0, i1 + 1), self.y0 + cell * np.arange(j0, j1 + 1))
            u = ((x - a[0]) * (c[1] - a[1]) - (y - a[1]) * (c[0] - a[0])) / area
            v = ((b[0] - a[0]) * (y - a[1]) - (b[1] - a[1]) * (x - a[0])) / area
            inside = (u >= -1e-9) & (v >= -1e-9) & (u + v <= 1 + 1e-9)
            z = np.where(inside, a[2] + u * (b[2] - a[2]) + v * (c[2] - a[2]), -np.inf)
            window = self.z[j0:j1 + 1, i0:i1 + 1]
            np.maximum(window, z, out=window)

    def worst_gouge(self, points: np.ndarray, tool) -> float:
        """How far the tool at any of these tip positions dips below the part surface."""
        r = tool.diameter / 2
        k = int(r / self.cell) + 1
        dj, di = np.mgrid[-k:k + 1, -k:k + 1]
        di, dj = di.ravel(), dj.ravel()
        worst = -np.inf
        for start in range(0, len(points), 1000):
            p = points[start:start + 1000]
            i = np.rint((p[:, 0] - self.x0) / self.cell).astype(int)[:, None] + di
            j = np.rint((p[:, 1] - self.y0) / self.cell).astype(int)[:, None] + dj
            d = np.hypot(self.x0 + i * self.cell - p[:, 0, None], self.y0 + j * self.cell - p[:, 1, None])
            ok = (i >= 0) & (j >= 0) & (i < self.z.shape[1]) & (j < self.z.shape[0]) & (d < r - 0.0025)
            h = np.where(ok, self.z[j.clip(0, self.z.shape[0] - 1), i.clip(0, self.z.shape[1] - 1)], -np.inf)
            if tool.kind == "ball":
                profile = r - np.sqrt(np.maximum(r * r - d * d, 0))
            elif tool.kind == "flat":
                profile = 0.0
            else:
                half = math.radians(tool.tip_angle / 2)
                profile = np.maximum(d - tool.tip_diameter / 2, 0) / math.tan(half)
            worst = max(worst, float((h - profile - p[:, 2, None]).max()))
        return worst


def assert_no_gouge(part, tools, programs):
    height = HeightMap(part)
    by_t = {t.t: t for t in tools}
    for program in programs:
        samples: dict[int, list] = {}
        for move in moves(program.text):
            a, b = np.array(move["a"]), np.array(move["b"])
            if min(a[2], b[2]) > -TA - 1e-6:
                continue
            assert move["code"] != 0 or (np.allclose(a[:2], b[:2]) and b[2] > a[2]), move
            if move["code"] in (81, 83):
                points = b[None]
            else:
                n = max(2, int(np.linalg.norm(b - a) / 0.01) + 1)
                points = a + (b - a) * np.linspace(0, 1, n)[:, None]
            samples.setdefault(move["tool"], []).append(points[points[:, 2] < -TA])
        for t, chunks in samples.items():
            points = np.concatenate(chunks)
            points = points[np.unique(np.round(points / 0.002), axis=0, return_index=True)[1]]
            worst = height.worst_gouge(points, by_t[t])
            assert worst <= 0.003, f"{program.name}: T{t} gouges by {worst:.4f} in"


def engagement(part, tools, program, settings, cell: float = 0.01) -> list[str]:
    """Replay the program on a stock height map. Lists plunges by end mills into material and
    end mill moves that are buried deeper than the programmed step-down over part of the disk."""
    by_t = {t.t: t for t in tools}
    nx, ny = int(part.stock[0] / cell) + 1, int(part.stock[1] / cell) + 1
    stock = np.zeros((ny, nx))
    problems = []
    for move in moves(program.text):
        a, b = np.array(move["a"]), np.array(move["b"])
        if min(a[2], b[2]) > 0 or move["code"] == 0:
            continue
        tool = by_t[move["tool"]]
        r = tool.diameter / 2
        k = int(r / cell) + 1
        vertical = math.dist(a[:2], b[:2]) < 1e-6
        if vertical and b[2] >= a[2]:
            continue
        points = [b] if vertical else a + (b - a) * np.linspace(0, 1, int(math.dist(a[:2], b[:2]) / cell) + 2)[:, None]
        for x, y, z in points:
            i, j = int(round(x / cell)), int(round(y / cell))
            i0, i1 = max(i - k, 0), min(i + k + 1, nx)
            j0, j1 = max(j - k, 0), min(j + k + 1, ny)
            if i1 <= i0 or j1 <= j0:
                continue
            gx, gy = np.meshgrid(np.arange(i0, i1) * cell, np.arange(j0, j1) * cell)
            d = np.hypot(gx - x, gy - y)
            disk = d < r - cell
            window = stock[j0:j1, i0:i1]
            if tool.kind == "flat":
                area = math.pi * r * r / cell**2
                if vertical and ((window > z + 0.004) & disk).sum() > 0.04 * area:
                    problems.append(f"plunge at line {move['line']}")
                elif ((window > z + tool.cutting[settings.material].stepdown + 0.006) & disk).sum() > 0.06 * area:
                    problems.append(f"too deep at line {move['line']}")
                np.minimum(window, np.where(d < r, z, np.inf), out=window)
            elif tool.kind == "ball":
                np.minimum(window, np.where(d < r, z + r - np.sqrt(np.maximum(r * r - d * d, 0)), np.inf),
                           out=window)
            else:
                rise = np.maximum(d - tool.tip_diameter / 2, 0) / math.tan(math.radians(tool.tip_angle / 2))
                np.minimum(window, np.where(d < r, z + rise, np.inf), out=window)
    return sorted(set(problems))


def cuts(programs) -> list[tuple]:
    out = []
    for program in programs:
        for m in moves(program.text):
            if m["code"] != 0 and max(m["a"][2], m["b"][2]) < 0.11:
                out.append((m["tool"], m["code"], *np.round(m["a"], 3), *np.round(m["b"], 3)))
    return out


def ops_of(plan, kind):
    return [o for o in plan.operations if o.kind == kind]


def steps(tools, plan) -> list[tuple[str, str, str]]:
    """(kind, feature, tool kind) in the order they are cut."""
    kind_of = {t.id: t.kind for t in tools}
    return [(o.kind, fid, kind_of[o.tool_id]) for o in plan.operations for fid in o.feature_ids]


def assert_order(part, tools, plan) -> None:
    """The physical precedence rules, checked without the planner's own code."""
    done = steps(tools, plan)
    kinds = [k for k, _, _ in done]
    if "face" in kinds:
        assert kinds.index("face") == 0
    if "contour" in kinds:
        assert kinds.index("contour") == len(kinds) - 1
    at = {(k, f, t if k == "surface" else None): i for i, (k, f, t) in enumerate(done)}
    for (kind, fid, tool_kind), i in at.items():
        for first, then in (("spot", "drill"), ("spot", "bore"), ("drill", "bore"), ("pocket", "pocket_rest")):
            if kind == then and (first, fid, None) in at:
                assert at[(first, fid, None)] < i, f"{first} of {fid} comes after its {then}"
        if kind == "surface" and tool_kind == "ball":
            assert at[("surface", fid, "flat")] < i
    through = {f.id for f in part.features if f.through}
    late = [i for i, (k, f, _) in enumerate(done) if k in ("pocket", "pocket_rest") and f in through]
    if late:
        assert all(k in ("pocket", "pocket_rest", "chamfer", "contour") for k in kinds[min(late):])


def loads(plan) -> list[str]:
    ids = [o.tool_id for o in plan.operations]
    return [t for i, t in enumerate(ids) if not i or t != ids[i - 1]]


def test_plate_loads_a_tool_twice_only_when_it_has_to():
    part, tools, plan = planned("plate")
    sequence = loads(plan)
    assert sequence[0] == sequence[-1] == "flat-1-4"  # faces first and profiles last
    # the other repeat: the spot drill also countersinks, after the hole it spotted is drilled
    assert sorted(t for t in set(sequence) if sequence.count(t) > 1) == ["flat-1-4", "spot-250-90"]
    assert len(sequence) == len(set(sequence)) + 2
    assert plan.tool_changes == len(sequence) - 1


def test_sequencer_matches_exhaustive_search():
    rng = random.Random(3)
    for _ in range(300):
        count = rng.randint(2, 7)
        entries = [SimpleNamespace(kind=rng.choice(["drill", "bore", "pocket", "chamfer"]),
                                   tool=SimpleNamespace(id=rng.choice("abc"), kind="flat"), n=i)
                   for i in range(count)]
        hidden = rng.sample(range(count), count)  # edges follow this order, so there are no cycles
        edges = {(hidden[i], hidden[j]) for i in range(count) for j in range(i + 1, count)
                 if rng.random() < 0.25}
        best = min(tool_loads([entries[i] for i in order]) for order in itertools.permutations(range(count))
                   if all(order.index(i) < order.index(j) for i, j in edges))
        found = sequence(entries, edges)
        place = {e.n: k for k, e in enumerate(found)}
        assert sorted(place) == list(range(count))
        assert all(place[i] < place[j] for i, j in edges)
        assert tool_loads(found) == best
        assert [e.n for e in sequence(entries, edges)] == [e.n for e in found]


def test_sanitize_accepts_another_valid_order_and_repairs_an_invalid_one():
    part, tools, plan = planned("plate")
    ops = list(plan.operations)
    drills = [i for i, o in enumerate(ops) if o.kind == "drill"]
    assert len(drills) >= 2
    a, b = drills[0], drills[1]
    ops[a], ops[b] = ops[b], ops[a]  # costs nothing, breaks nothing
    other = sanitize_plan(plan.model_copy(update={"operations": ops}), plan, part, tools, SETTINGS)
    assert steps(tools, other) == steps(tools, plan.model_copy(update={"operations": ops}))
    assert not any(f.code == "operations-reordered" for f in other.findings)

    backwards = plan.model_copy(update={"operations": list(reversed(plan.operations))})
    fixed = sanitize_plan(backwards, plan, part, tools, SETTINGS)
    assert_order(part, tools, fixed)
    assert any(f.code == "operations-reordered" for f in fixed.findings)
    assert len(loads(fixed)) <= len(loads(plan))
    with pytest.raises(CamError, match="must come before"):
        generate(part, backwards, tools, SETTINGS)


def test_counterbored_through_hole_is_spotted_on_the_stock_face():
    part, tools, plan = sample_plan("sensor_housing")
    counterbored = {f.id: f for f in part.features if f.id in ("H3", "H4")}
    assert all(f.z_top < -0.1 for f in counterbored.values())  # the hole starts down a recess
    order = [(k, f) for k, f, _ in steps(tools, plan)]
    for fid in counterbored:
        recess = next(f.id for f in part.features if f.kind == "hole" and f.id != fid
                      and f.center == counterbored[fid].center)
        assert order.index(("spot", fid)) < order.index(("drill", fid)) < order.index(("bore", recess))
    spots = {(round(m["b"][0], 3), round(m["b"][1], 3)): m["b"][2]
             for m in moves(generate(part, plan, tools, SETTINGS)[0].text) if m["code"] == 81}
    for f in counterbored.values():
        depth = spots[(round(f.center[0], 3), round(f.center[1], 3))]
        assert -0.15 < depth < -TA - 0.02  # starts on the faced stock, well above the recess floor
    plain = baseline_plan(part, tools, SETTINGS.model_copy(update={"spot_drill": False}))
    assert not ops_of(plain, "spot") and not any(f.code == "not-spotted" for f in plain.findings)


def test_recess_cut_first_means_no_spot_and_says_why():
    part, tools, plan = sample_plan("sensor_housing")
    ops = sorted(plan.operations, key=lambda o: {"face": 0, "bore": 1, "spot": 2, "drill": 3}.get(o.kind, 4))
    narrow = [t for t in tools if t.kind != "spot"] + [
        t.model_copy(update={"diameter": 0.5, "shank_diameter": 0.25}) for t in tools if t.kind == "spot"]
    fixed = sanitize_plan(plan.model_copy(update={"operations": ops}), plan, part, narrow, SETTINGS)
    notes = {f.feature_id for f in fixed.findings if f.code == "not-spotted"}
    assert notes == {"H3", "H4"}
    assert_order(part, narrow, fixed)


def outline_distances(plan, part, tools, op, z):
    """Distances from the contour tool's centre to the part outline on moves at depth z."""
    text = generate(part, plan.model_copy(update={"operations": [op]}), tools, SETTINGS)[0].text
    outline = Polygon(next(f for f in part.features if f.id == op.feature_ids[0]).region[0].outer)
    return [outline.exterior.distance(Point(m["b"][:2])) for m in moves(text)
            if m["code"] == 1 and abs(m["a"][2] - z) < 1e-4 and abs(m["b"][2] - z) < 1e-4
            and math.dist(m["a"][:2], m["b"][:2]) > 0.05]


def test_outline_is_roughed_oversize_then_finished():
    part, tools, plan = planned("plate")
    op = ops_of(plan, "contour")[0]
    r = next(t for t in tools if t.id == op.tool_id).diameter / 2
    found = np.array(outline_distances(plan, part, tools, op, -0.54)) - r
    assert (np.abs(found - 0.0006) < 4e-4).any(), "no finishing pass at size"
    assert (np.abs(found - 0.0106) < 4e-4).any(), "no roughing pass 0.010 oversize"
    assert found.min() > 0.0001


def test_helical_bore_is_finished_after_leaving_stock():
    part, tools, plan = planned("plate")
    op = ops_of(plan, "bore")[0]
    tool = next(t for t in tools if t.id == op.tool_id)
    hole = next(f for f in part.features if f.id == op.feature_ids[0])
    text = generate(part, plan.model_copy(update={"operations": [op]}), tools, SETTINGS)[0].text
    radii = [math.hypot(float(i), float(j)) for i, j in re.findall(r"I(-?[\d.]+) J(-?[\d.]+)", text)]
    final = hole.diameter / 2 - tool.diameter / 2
    mine = sorted({round(x, 3) for x in radii if x <= final + 0.002})
    assert mine[-1] == pytest.approx(final, abs=1e-3)
    assert any(abs(final - x - 0.010) < 1.5e-3 for x in mine)


def concave(kind: str) -> PartModel:
    """A spherical dish, or a flat-bottomed dish with a tight fillet up to a flared wall."""
    import cadquery as cq

    slab = cq.Solid.makeBox(1.6, 1.4, 0.5, cq.Vector(MARGIN, MARGIN, -(TA + 0.5)))
    cx, cy, top = MARGIN + 0.8, MARGIN + 0.7, -TA
    circle = lambda r: [(cx + r * math.cos(a), cy + r * math.sin(a))  # noqa: E731
                        for a in np.linspace(0, math.tau, 180, endpoint=False)]
    features = [feature("C1", "contour", top, top - 0.5, through=True,
                        region=[Poly(outer=rect(MARGIN, MARGIN, MARGIN + 1.6, MARGIN + 1.4))])]
    if kind == "dish":
        radius, depth = 0.7, 0.3
        cutter = cq.Solid.makeSphere(radius, cq.Vector(cx, cy, top + radius - depth),
                                     angleDegrees1=-90, angleDegrees2=90, angleDegrees3=360)
        mouth = math.sqrt(radius**2 - (radius - depth) ** 2)
        features.insert(0, feature("F1", "surface", top, top - depth, region=[Poly(outer=circle(mouth))]))
    else:
        flat, fillet, depth = 0.4, 0.08, 0.25
        d = fillet * math.sin(math.pi / 4)
        profile = (cq.Workplane("XZ").moveTo(0, 0).lineTo(flat, 0)
                   .threePointArc((flat + d, fillet - d), (flat + fillet, fillet))
                   .lineTo(0.55, depth).lineTo(0.55, depth + 0.1).lineTo(0, depth + 0.1).close()
                   .revolve(360, (0, 0, 0), (0, 1, 0)).val())
        cutter = profile.translate(cq.Vector(cx, cy, top - depth))
        features.insert(0, feature("P1", "pocket", top, top - depth, min_width=2 * flat,
                                   region=[Poly(outer=circle(flat))]))
        features.insert(1, feature("F1", "surface", top, top - depth,
                                   region=[Poly(outer=circle(0.55), holes=[circle(flat)])]))
    return part_of(slab.cut(cutter), (1.6, 1.4, 0.5), features, f"{kind}.step")


def deepest_ball_cut(part, tools, program, cell=0.006) -> float:
    """Replay on a height map: the deepest any ball end mill is ever buried."""
    by_t = {t.t: t for t in tools}
    nx, ny = int(part.stock[0] / cell) + 1, int(part.stock[1] / cell) + 1
    stock = np.zeros((ny, nx))
    worst = 0.0
    for move in moves(program.text):
        a, b = np.array(move["a"]), np.array(move["b"])
        if min(a[2], b[2]) > 0 or move["code"] == 0 or (math.dist(a[:2], b[:2]) < 1e-6 and b[2] >= a[2]):
            continue
        tool = by_t[move["tool"]]
        r = tool.diameter / 2
        k = int(r / cell) + 2
        for x, y, z in a + (b - a) * np.linspace(0, 1, int(math.dist(a, b) / cell) + 2)[1:, None]:
            i, j = int(round(x / cell)), int(round(y / cell))
            i0, i1 = max(i - k, 0), min(i + k + 1, nx)
            j0, j1 = max(j - k, 0), min(j + k + 1, ny)
            if i1 <= i0 or j1 <= j0:
                continue
            gx, gy = np.meshgrid(np.arange(i0, i1) * cell - x, np.arange(j0, j1) * cell - y)
            d2 = gx * gx + gy * gy
            inside = d2 < r * r
            surface = z + (r - np.sqrt(np.maximum(r * r - d2, 0)) if tool.kind == "ball" else 0 * d2)
            window = stock[j0:j1, i0:i1]
            if tool.kind == "ball" and inside.any():
                worst = max(worst, float((window - surface)[inside].max()))
            np.copyto(window, np.minimum(window, surface), where=inside)
    return worst


@pytest.mark.parametrize("kind", ["dish", "fillet"])
def test_concave_surfaces_never_bury_the_ball(kind):
    part, tools = concave(kind), default_tools()
    plan = baseline_plan(part, tools, SETTINGS)
    assert plan.unmachined == []
    programs = generate(part, plan, tools, SETTINGS)
    ball = next(o for o in ops_of(plan, "surface") if o.tool_id.startswith("ball"))
    assert deepest_ball_cut(part, tools, programs[0]) <= ball.params.stepdown + 0.006
    assert_no_gouge(part, tools, programs)
    result = validator().validate(programs, part, tools, SETTINGS)
    assert [(f.code, f.message) for f in result.findings if f.severity == "error"] == []


def test_surface_that_cannot_be_finished_in_bounds_is_left_out(monkeypatch):
    from haascam.cam import forms

    monkeypatch.setattr(forms, "MAX_BALL_PASSES", 1)
    monkeypatch.setattr(forms, "BALL_ENGAGE", 0.02)  # a cap that would take dozens of passes
    monkeypatch.setattr(forms, "BALL_ENGAGE_DOWN", 0.02)
    part, tools = concave("fillet").model_copy(), default_tools()  # a copy is not cached
    plan = baseline_plan(part, tools, SETTINGS)
    assert not ops_of(plan, "surface")
    reason = next(u.reason for u in plan.unmachined if u.feature_id == "F1")
    assert "more stock than" in reason
    assert not ops_of(sanitize_plan(plan, plan, part, tools, SETTINGS), "surface")


# planning and geometry ----------------------------------------------------------


def test_plate_everything_is_machined():
    part, tools, plan = planned("plate")
    assert plan.unmachined == []
    done = {fid for o in plan.operations for fid in o.feature_ids}
    assert done == {f.id for f in part.features}
    kinds = [o.kind for o in plan.operations]
    assert_order(part, tools, plan)
    assert kinds[0] == "face" and kinds[-1] == "contour"
    bored = {fid for o in ops_of(plan, "bore") for fid in o.feature_ids}
    assert {"H3", "H4"} <= bored  # flat bottom finished, counterbore helically bored
    assert ops_of(plan, "pocket_rest"), "0.07 corners need the 1/8 cutter after the 1/4"


@pytest.mark.parametrize("name", ["plate", "dome"])
def test_no_gouge_brute_force(name):
    part, tools, plan = planned(name)
    assert_no_gouge(part, tools, generate(part, plan, tools, SETTINGS))


@pytest.mark.parametrize("name", ["plate", "dome"])
def test_end_mills_never_plunge_or_bury(name):
    part, tools, plan = planned(name)
    program = generate(part, plan, tools, SETTINGS)[0]
    assert engagement(part, tools, program, SETTINGS) == []


@pytest.mark.parametrize("width", [0.257, 0.272, 0.29, 0.33])
def test_very_tight_pocket_has_no_plunge(width):
    """A pocket barely wider than the cutter leaves little or nothing to rough."""
    import cadquery as cq

    top, floor = -TA, -TA - 0.2
    slab = cq.Solid.makeBox(1.5, 1.2, 0.4, cq.Vector(0.35, 0.35, -(TA + 0.4)))
    x0, y0 = 0.6, 0.6
    cutter = cq.Workplane(obj=cq.Solid.makeBox(width, width, 0.5, cq.Vector(x0, y0, floor))
                          ).edges("|Z").fillet(0.126).val()
    part = part_of(slab.cut(cutter), (1.5, 1.2, 0.4), [
        feature("P1", "pocket", top, floor, corner_radius=0.126, min_width=width,
                region=[Poly(outer=rect(x0, y0, x0 + width, y0 + width))])], "tight.step")
    tools = default_tools()
    quarter = next(t for t in tools if t.id == "flat-1-4")
    params = quarter.cutting["acetal"]
    plan = Plan(operations=[Operation(id="OP10", kind="pocket", feature_ids=["P1"], tool_id="flat-1-4",
                                      params=params)])
    try:
        programs = generate(part, plan, tools, SETTINGS)
    except CamError:
        return  # refusing is fine
    if programs:
        assert engagement(part, tools, programs[0], SETTINGS) == []
        assert_no_gouge(part, tools, programs)


def test_depths():
    part, tools, plan = planned("plate")
    text = generate(part, plan, tools, SETTINGS)[0].text
    all_moves = moves(text)
    bottom = -0.52
    assert min(min(m["a"][2], m["b"][2]) for m in all_moves) >= bottom - 0.2
    drills = {(round(m["b"][0], 3), round(m["b"][1], 3)): m["b"][2] for m in all_moves if m["code"] in (81, 83)
              and m["tool"] != 1}
    point = lambda d: d / 2 / math.tan(math.radians(59))  # noqa: E731
    assert drills[(0.65, 0.65)] == pytest.approx(bottom - 0.02 - point(0.25), abs=2e-4)
    assert drills[(0.65, 1.55)] == pytest.approx(-TA - 0.3 - point(0.201), abs=2e-3)  # full-diameter depth
    assert re.search(r"G83 G98 Z-0\.6\d* R0\.1 Q0\.25 F", text)
    tool = {t.id: t for t in tools}
    for op in ops_of(plan, "contour"):
        lowest = min(m["b"][2] for m in all_moves if m["tool"] == tool[op.tool_id].t)
        assert lowest == pytest.approx(bottom - 0.02, abs=1e-4)


def test_step_down_and_ramp_angles():
    part, tools, plan = planned("plate")
    by_t = {t.t: t for t in tools}
    for m in moves(generate(part, plan, tools, SETTINGS)[0].text):
        if m["code"] != 1 or by_t[m["tool"]].kind not in ("flat",):
            continue
        run = math.dist(m["a"][:2], m["b"][:2])
        drop = m["a"][2] - m["b"][2]
        if run > 0.02 and drop > 0:  # sideways and down is a ramp
            assert math.degrees(math.atan2(drop - 1e-4, run)) <= 3.0, m  # 1e-4: output rounding


def test_tabs_are_left_on_every_low_pass():
    part, tools, plan = planned("plate")
    op = ops_of(plan, "contour")[0]
    programs = generate(part, plan.model_copy(update={"operations": [op]}), tools, SETTINGS)
    tab_top = -0.52 + SETTINGS.tab_height
    side = [m for m in moves(programs[0].text) if m["code"] == 1 and math.dist(m["a"][:2], m["b"][:2]) > 1e-4]
    line = lambda m: LineString([m["a"][:2], m["b"][:2]])  # noqa: E731
    everything = unary_union([line(m) for m in side])
    deep = unary_union([line(m) for m in side if max(m["a"][2], m["b"][2]) < -0.54 + 1e-3])
    uncut = linemerge(everything.difference(deep.buffer(0.0125)))
    uncut = [g for g in getattr(uncut, "geoms", [uncut]) if g.length > SETTINGS.tab_width]
    groups = unary_union([g.buffer(0.013) for g in uncut])
    groups = list(getattr(groups, "geoms", [groups]))
    assert len(groups) == SETTINGS.tabs
    for group in groups:
        gap = max((g for g in uncut if g.intersects(group)), key=lambda g: g.length)
        core = gap.interpolate(0.5, normalized=True)
        over = [m for m in side if line(m).distance(core) < 0.003]
        assert over and min(min(m["a"][2], m["b"][2]) for m in over) >= tab_top - 1e-3
        assert gap.length >= SETTINGS.tab_width + 0.25 - 0.03  # tab plus the cutter diameter


def narrow_plate():
    """The plate fixture in stock with only a 0.25 in margin."""
    part = plate()
    return part.model_copy(update={"stock": (3.5, 2.9, 0.52), "mesh": shifted(part.mesh, -0.1, -0.1),
                                   "features": [shift_feature(f, -0.1) for f in part.features]})


def test_contour_without_frame_is_an_error():
    part, tools = narrow_plate(), default_tools()
    tight = SETTINGS.model_copy(update={"margin_xy": 0.25})
    plan = baseline_plan(part, tools, tight)
    assert ops_of(plan, "contour")[0].tool_id == "flat-1-4"
    note = next(f for f in plan.findings if f.code == "tabs-no-frame")
    assert note.severity == "error" and "0.310 in" in note.message
    again = sanitize_plan(plan, plan, part, tools, tight)
    assert [f.severity for f in again.findings if f.code == "tabs-no-frame"] == ["error"]
    no_tabs = baseline_plan(part, tools, tight.model_copy(update={"tabs": 0}))
    assert ops_of(no_tabs, "contour")
    assert not any(f.code == "tabs-no-frame" for f in no_tabs.findings)
    assert any(f.code == "no-tabs" and f.severity == "warning" for f in no_tabs.findings)


def test_contour_cutter_is_the_largest_that_leaves_a_frame():
    part, tools, plan = planned("plate")
    assert JobSettings().margin_xy == MARGIN
    assert ops_of(plan, "contour")[0].tool_id == "flat-1-4"
    assert not any(f.code == "tabs-no-frame" for f in plan.findings)
    # a thin part lets the 1/8 cutter reach the bottom, so a narrow margin picks it
    thin = thin_slab()
    tight = SETTINGS.model_copy(update={"margin_xy": 0.25})
    chosen = baseline_plan(thin, tools, tight)
    assert ops_of(chosen, "contour")[0].tool_id == "flat-1-8"
    assert not any(f.code == "tabs-no-frame" for f in chosen.findings)
    agent = chosen.model_copy(deep=True)
    ops_of(agent, "contour")[0].tool_id = "flat-1-4"
    fixed = sanitize_plan(agent, chosen, thin, tools, tight)
    assert ops_of(fixed, "contour")[0].tool_id == "flat-1-8"
    assert any(f.code == "contour-tool-changed" for f in fixed.findings)


@cache
def thin_slab() -> PartModel:
    import cadquery as cq

    slab = cq.Solid.makeBox(2.0, 1.5, 0.25, cq.Vector(0.25, 0.25, -(TA + 0.25)))
    outline = Poly(outer=rect(0.25, 0.25, 2.25, 1.75))
    return part_of(slab, (2.0, 1.5, 0.25),
                   [feature("C1", "contour", -TA, -TA - 0.25, through=True, region=[outline])],
                   "slab.step", 0.25)


def test_operation_comments():
    part, tools, plan = planned("plate")
    text = generate(part, plan, tools, SETTINGS)[0].text
    titles = [line for line in text.splitlines() if re.match(r"\(OP\d+ ", line)]
    assert len(titles) == len(plan.operations)
    for line, op in zip(titles, plan.operations):
        full = f"({op.id} {op.kind.replace('_', ' ').upper()} {' '.join(op.feature_ids)})"
        assert full.startswith(line[:-1]) and len(line) <= 62


def shifted(mesh: Mesh, dx: float, dy: float) -> Mesh:
    p = np.array(mesh.positions).reshape(-1, 3) + (dx, dy, 0)
    return mesh.model_copy(update={"positions": p.ravel().tolist()})


def shift_feature(f: Feature, d: float) -> Feature:
    move = lambda ring: [(x + d, y + d) for x, y in ring]  # noqa: E731
    return f.model_copy(update={
        "center": f.center and (f.center[0] + d, f.center[1] + d),
        "region": [Poly(outer=move(p.outer), holes=[move(h) for h in p.holes]) for p in f.region],
        "edges": [move(e) for e in f.edges]})


# post ---------------------------------------------------------------------------

GRAMMAR = re.compile(
    r"^(%|O\d{5} \([A-Z0-9 .\-/+=:,#]*\)|\([A-Z0-9 .\-/+=:,#]{0,60}\)|M00 \([A-Z0-9 .\-/+=:,#]{0,60}\)"
    r"|(([GXYZIJFRQSHTM]-?\d+(\.\d*)?)( |$))+)$")


def check_format(programs, settings):
    for program in programs:
        lines = program.text.split("\n")
        assert lines[-1] == "" and lines[0] == "%" and lines[-2] == "%"
        assert lines[-5:-2] == ["M05", "G53 G49 Z0.", "M30"]
        for line in lines[:-1]:
            assert GRAMMAR.match(line), repr(line)
            assert line.isascii()
            if not line.startswith(("(", "M00", "O", "%")):
                assert "M08" not in line and "M88" not in line
                for letter, value in WORD.findall(line):
                    if letter in "XYZIJRQF":
                        assert "." in value, line
                    if letter == "S":
                        assert 1500 <= int(value) <= 15000, line
                    if letter == "F":
                        assert 0 < float(value) <= (3556 if settings.output_units == "mm" else 140), line
        body = [x for x in lines if not x.startswith("(")]
        assert body[2:4] == ["G21" if settings.output_units == "mm" else "G20",
                             "G00 G90 G17 G40 G49 G80 G54"]
        for i, line in enumerate(lines):
            if line.startswith("M00"):
                assert lines[i - 2:i] == ["M05", "G53 G49 Z0."]
                t = int(re.search(r"T(\d+)", line)[1])
                assert f"SET H{t:02d}" in line
                assert lines[i + 1] == f"T{t} M06"
                assert lines[i + 2].startswith("G00 G90 G54 X")
                assert re.fullmatch(r"S\d+ M03", lines[i + 3])
                assert lines[i + 4].startswith(f"G43 H{t:02d} Z")
        xs = [m["b"][0] for m in moves(program.text) if m["b"][2] < 5]
        ys = [m["b"][1] for m in moves(program.text) if m["b"][2] < 5]
        assert max(xs) - min(xs) <= 6.0 and max(ys) - min(ys) <= 10.0


@pytest.mark.parametrize("units", ["inch", "mm"])
def test_program_format(units):
    part, tools, plan = planned("plate")
    settings = SETTINGS.model_copy(update={"output_units": units})
    for mode in ("combined", "per_tool"):
        check_format(generate(part, plan, tools, settings, mode), settings)


def test_hostile_part_name_cannot_inject_code():
    part, tools, plan = planned("dome")
    bad = part.model_copy(update={"filename": "a)\nG00 Z-9.\r(M08 %\u00fcn\u00efcode\u2028((x.step"})
    programs = generate(bad, plan, tools, SETTINGS)
    check_format(programs, SETTINGS)
    assert not any(line.startswith(("G00 Z-9", "M08")) for line in programs[0].text.splitlines())
    assert comment_text("é(a)\n%;b" + "x" * 100).startswith("E A B")
    assert len(comment_text("x" * 100)) == 60


def test_mm_output_is_the_same_geometry():
    part, tools, plan = planned("plate")
    inch = moves(generate(part, plan, tools, SETTINGS)[0].text)
    mm = moves(generate(part, plan, tools, SETTINGS.model_copy(update={"output_units": "mm"}))[0].text)

    def path(items):
        return np.array([m["b"] for m in items if m["b"][2] < 5])

    a, b = path(inch), path(mm)
    assert abs(len(a) - len(b)) <= 0.002 * len(a)
    if len(a) == len(b):
        assert np.abs(a - b).max() < 3e-4
    assert max(m["f"] for m in mm) == pytest.approx(140, abs=0.1) or max(m["f"] for m in mm) < 140


def test_per_tool_files_cover_the_combined_program():
    part, tools, plan = planned("plate")
    combined = generate(part, plan, tools, SETTINGS)
    split = generate(part, plan, tools, SETTINGS, "per_tool")
    assert len(split) == plan.tool_changes + 1
    count = len(split)
    assert combined[0].number == SETTINGS.program_number
    assert [p.number for p in split] == list(range(1002, 1002 + count))
    assert not {p.name for p in split} & {p.name for p in combined}
    assert all(f"(FILE {i + 1} OF {count}. RUN IN ORDER)" in p.text for i, p in enumerate(split))
    for this, following in zip(split, split[1:]):
        assert f"(NEXT FILE: {following.name.upper()})" in this.text
    assert "(THIS IS THE LAST FILE)" in split[-1].text
    assert cuts(split) == cuts(combined)
    assert combined[0].est_minutes > sum(p.est_minutes for p in split)
    high = SETTINGS.model_copy(update={"program_number": 8999 - count})
    assert max(p.number for p in generate(part, plan, tools, high, "per_tool")) == 8999
    over = SETTINGS.model_copy(update={"program_number": 8999 - count + 1})
    with pytest.raises(CamError, match=f"program number of {8999 - count} or less"):
        generate(part, plan, tools, over, "per_tool")
    assert generate(part, plan, tools, over)[0].number == 8999 - count + 1


def test_same_tool_twice_gives_two_files():
    part, tools, plan = planned("plate")
    ops = plan.operations
    pocket = next(o for o in ops if o.kind == "pocket")
    drill = next(o for o in ops if o.kind == "drill")
    mixed = Plan(operations=[pocket, drill, pocket.model_copy(update={"id": "OP99"})])
    split = generate(part, mixed, tools, SETTINGS, "per_tool")
    assert [p.tool_ids for p in split] == [[pocket.tool_id], [drill.tool_id], [pocket.tool_id]]


# sanitize -------------------------------------------------------------------------


def check_sane(part, tools, plan, settings=SETTINGS):
    Plan.model_validate(plan.model_dump())
    by_id = {t.id: t for t in tools}
    kinds = [o.kind for o in plan.operations]
    assert_order(part, tools, plan)
    assert [o.id for o in plan.operations] == [f"OP{10 * i}" for i in range(1, len(kinds) + 1)]
    for op in plan.operations:
        lib = by_id[op.tool_id].cutting[settings.material]
        assert 1500 <= op.params.rpm <= min(15000, lib.rpm * 1.25)
        assert op.params.feed <= min(140, lib.feed * 1.25) + 1e-9
        assert op.params.stepdown <= lib.stepdown + 1e-9
        assert op.params.peck is None or op.params.peck <= lib.stepdown + 1e-9
    machined = {fid for o in plan.operations for fid in o.feature_ids}
    assert machined | {u.feature_id for u in plan.unmachined} >= {f.id for f in part.features}
    keys = [(o.kind, fid, by_id[o.tool_id].kind) for o in plan.operations for fid in o.feature_ids]
    assert len(keys) == len(set(keys))


def test_sanitize_leaves_the_baseline_alone():
    part, tools, plan = planned("plate")
    again = sanitize_plan(plan, plan, part, tools, SETTINGS)
    assert again.operations == plan.operations
    assert again.findings == plan.findings


def test_sanitize_restores_and_reorders():
    part, tools, plan = planned("plate")
    only_contour_first = Plan(operations=[ops_of(plan, "contour")[0]])
    fixed = sanitize_plan(only_contour_first, plan, part, tools, SETTINGS)
    check_sane(part, tools, fixed)
    assert fixed.operations[-1].kind == "contour"
    assert {(o.kind, f) for o in fixed.operations for f in o.feature_ids} == {
        (o.kind, f) for o in plan.operations for f in o.feature_ids}
    assert any(f.code == "restored-from-baseline" for f in fixed.findings)


def test_sanitize_clamps_and_rejects():
    part, tools, plan = planned("plate")
    wild = CuttingData(rpm=99999, feed=9999, plunge=9999, stepdown=5, stepover=5, peck=5)
    ops = [o.model_copy(update={"params": wild, "decided_by": "sonnet"}) for o in plan.operations]
    ops.append(Operation(id="X", kind="pocket", feature_ids=["P1"], tool_id="ball-1-4", params=wild))
    ops.append(Operation(id="Y", kind="drill", feature_ids=["H1"], tool_id="drill-n43", params=wild))
    agent = Finding(severity="info", code="agent-note", message="hello", source="strategy")
    fixed = sanitize_plan(Plan(operations=ops, findings=[agent]), plan, part, tools, SETTINGS)
    check_sane(part, tools, fixed)
    codes = {f.code for f in fixed.findings}
    assert {"param-clamped", "agent-note"} <= codes
    assert codes & {"duplicate-operation", "agent-op-rejected"}
    assert_no_gouge(part, tools, generate(part, fixed, tools, SETTINGS))


def test_sanitize_adds_a_rest_pass():
    part, tools, plan = planned("plate")
    ops = [o for o in plan.operations if o.kind != "pocket_rest"]
    base = plan.model_copy(update={"operations": ops})
    fixed = sanitize_plan(base, base, part, tools, SETTINGS)
    assert ops_of(fixed, "pocket_rest")


def test_sanitize_fuzz():
    part, tools, plan = planned("plate")
    rng = random.Random(7)
    kinds = ["face", "spot", "drill", "bore", "pocket", "pocket_rest", "contour", "chamfer",
             "surface", "explode", "", None]
    tool_ids = [t.id for t in tools] + ["nope", "", None]
    fids = [f.id for f in part.features] + ["ZZ", "", None, 7]
    numbers = [-1, 0, 1e-12, 0.1, 30, 3000, 1e12, float("nan"), float("inf"), None, "fast"]

    def junk():
        return CuttingData.model_construct(**{k: rng.choice(numbers) for k in
                                              ("rpm", "feed", "plunge", "stepdown", "stepover", "peck")})

    for _ in range(25):
        ops = [Operation.model_construct(
            id=rng.choice(["OP10", "x", None]), kind=rng.choice(kinds),
            feature_ids=rng.choice([[rng.choice(fids)], [rng.choice(fids), rng.choice(fids)], [], None]),
            tool_id=rng.choice(tool_ids), params=rng.choice([junk(), None, plan.operations[0].params]),
            rationale=rng.choice(["", None, "x" * 5000]), decided_by=rng.choice(["rules", "gpt", None]))
            for _ in range(rng.randrange(0, 9))]
        garbage = Plan.model_construct(operations=ops, findings=rng.choice([[], None, ["x"]]),
                                       unmachined=[Unmachined(feature_id="H1", reason="no")])
        fixed = sanitize_plan(garbage, plan, part, tools, SETTINGS)
        check_sane(part, tools, fixed)
        assert generate(part, fixed, tools, SETTINGS)
    for garbage in (None, 5, "plan", Plan(operations=plan.operations * 200)):
        check_sane(part, tools, sanitize_plan(garbage, plan, part, tools, SETTINGS))


# refusals ---------------------------------------------------------------------------


def test_unusable_tools_are_refused():
    part = plate()
    tools = default_tools()
    for tool in tools:
        tool.h = tool.t + 100
    plan = baseline_plan(part, tools, SETTINGS)
    assert plan.operations == [] and {u.feature_id for u in plan.unmachined} == {f.id for f in part.features}
    long = [t.model_copy(update={"stickout": 2.5}) for t in default_tools()]
    assert baseline_plan(part, long, SETTINGS).operations == []
    assert generate(part, Plan(operations=[]), tools, SETTINGS) == []


def test_generate_refuses_a_bad_plan():
    part, tools, plan = planned("dome")
    finish = next(o for o in plan.operations if o.tool_id.startswith("ball"))
    with pytest.raises(CamError, match="roughed"):
        generate(part, Plan(operations=[finish]), tools, SETTINGS)
    with pytest.raises(CamError, match="library"):
        generate(part, Plan(operations=[finish.model_copy(update={"tool_id": "gone"})]), tools, SETTINGS)


def test_part_larger_than_travel_is_not_contoured():
    part = plate().model_copy(update={"size": (7.0, 2.4, 0.5), "stock": (7.7, 3.1, 0.52)})
    part.features[-1] = part.features[-1].model_copy(
        update={"region": [Poly(outer=rect(MARGIN, MARGIN, MARGIN + 7.0, MARGIN + 2.4))]})
    plan = baseline_plan(part, default_tools(), SETTINGS)
    assert not ops_of(plan, "contour") and not ops_of(plan, "face")
    assert any(u.feature_id == "C1" for u in plan.unmachined)
    plate.cache_clear()


@cache
def through_pocket() -> PartModel:
    """Rounded opening right through a slab: the wall finish must not leave slivers."""
    import cadquery as cq

    slab = cq.Solid.makeBox(2.0, 1.7, 0.4, cq.Vector(0.35, 0.35, -(TA + 0.4)))
    cutter = cq.Workplane(obj=cq.Solid.makeBox(1.0, 0.8, 1.0, cq.Vector(0.65, 0.65, -0.8))
                          ).edges("|Z").fillet(0.15).val()
    outline = Poly(outer=rect(0.35, 0.35, 2.35, 2.05))
    return part_of(slab.cut(cutter), (2.0, 1.7, 0.4), [
        feature("P1", "pocket", -TA, -TA - 0.4, through=True, corner_radius=0.15, min_width=0.8,
                region=[Poly(outer=rect(0.65, 0.65, 1.65, 1.45))]),
        feature("C1", "contour", -TA, -TA - 0.4, through=True, region=[outline])], "through.step")


@pytest.mark.parametrize("build", [plate, dome, through_pocket])
def test_fixtures_pass_the_validator(build):
    validate = validator().validate
    part, tools = build(), default_tools()
    programs = generate(part, baseline_plan(part, tools, SETTINGS), tools, SETTINGS)
    result = validate(programs, part, tools, SETTINGS)
    assert result.ok, [f.message for f in result.findings if f.severity == "error"]


# long reach and refusal reasons --------------------------------------------------------


def block(thickness: float) -> PartModel:
    """A plain block with one pocket nearly to the bottom."""
    import cadquery as cq

    slab = cq.Solid.makeBox(1.6, 1.4, thickness, cq.Vector(MARGIN, MARGIN, -(TA + thickness)))
    x0, y0, depth = MARGIN + 0.3, MARGIN + 0.3, thickness - 0.1
    cutter = cq.Workplane(obj=cq.Solid.makeBox(1.0, 0.8, depth + 0.1, cq.Vector(x0, y0, -TA - depth))
                          ).edges("|Z").fillet(0.15).val()
    return part_of(slab.cut(cutter), (1.6, 1.4, thickness), [
        feature("P1", "pocket", -TA, -TA - depth, corner_radius=0.15, min_width=0.8,
                region=[Poly(outer=rect(x0, y0, x0 + 1.0, y0 + 0.8))]),
        feature("C1", "contour", -TA, -TA - thickness, through=True,
                region=[Poly(outer=rect(MARGIN, MARGIN, MARGIN + 1.6, MARGIN + 1.4))])], "block.step")


def tools_of(plan, kind) -> set[str]:
    return {o.tool_id for o in ops_of(plan, kind)}


def test_long_cutter_is_used_only_where_the_short_one_cannot_reach():
    tools = default_tools()
    thin = baseline_plan(block(0.5), tools, SETTINGS)
    assert tools_of(thin, "contour") == tools_of(thin, "pocket") == {"flat-1-4"}
    assert "flat-1-4-long" not in {o.tool_id for o in thin.operations}

    part = block(0.9)
    thick = baseline_plan(part, tools, SETTINGS)
    assert thick.unmachined == []
    assert tools_of(thick, "contour") == tools_of(thick, "pocket") == {"flat-1-4-long"}
    assert tools_of(thick, "face") == {"flat-1-4"}
    programs = generate(part, thick, tools, SETTINGS)  # 0.9 in stock still fits under the spindle
    assert min(min(m["a"][2], m["b"][2]) for m in moves(programs[0].text)) == pytest.approx(-0.94, abs=1e-3)
    assert_no_gouge(part, tools, programs)
    result = validator().validate(programs, part, tools, SETTINGS)
    assert [f.message for f in result.findings if f.severity == "error"] == []


def test_agent_choice_of_the_long_cutter_is_replaced_when_the_short_one_reaches():
    part, tools = block(0.5), default_tools()
    plan = baseline_plan(part, tools, SETTINGS)
    swapped = plan.model_copy(update={"operations": [
        o.model_copy(update={"tool_id": "flat-1-4-long"}) if o.kind == "pocket" else o
        for o in plan.operations]})
    fixed = sanitize_plan(swapped, plan, part, tools, SETTINGS)
    assert tools_of(fixed, "pocket") == {"flat-1-4"}
    assert any(f.code == "stiffer-tool-used" for f in fixed.findings)
    pocket = next(f for f in part.features if f.id == "P1")
    verdicts = {c["tool_id"]: c for c in candidate_tools(pocket, tools, SETTINGS)}
    assert verdicts["flat-1-4"]["ok"] and not verdicts["flat-1-4-long"]["ok"]
    assert "T14" in verdicts["flat-1-4-long"]["reason"]


def test_depth_refusal_names_the_closest_tool_and_what_would_help():
    plan = baseline_plan(block(1.1), default_tools(), SETTINGS)
    reasons = {u.feature_id: u.reason for u in plan.unmachined}
    assert reasons["C1"] == ("The outline cannot be cut: needs a 1/4 in or smaller end mill with at least "
                             "1.14 in of flute; the longest usable one is T19 with 1 in")
    assert reasons["P1"] == ("Needs a 1/4 in or smaller end mill with at least 1.02 in of flute; "
                             "the longest usable one is T19 with 1 in")
    # at 1.3 in the long cutter no longer clears the stock, so it is not offered
    tall = baseline_plan(block(1.3), default_tools(), SETTINGS)
    assert all("T14 with 0.75 in" in u.reason for u in tall.unmachined)
    assert tall.unmachined and not any(re.search(r"\bt\d", u.reason) for u in tall.unmachined)


# setup sheet and candidates -------------------------------------------------------------


def test_setup_sheet_offsets():
    part, tools, plan = planned("plate")
    for tool in tools:
        tool_cal = Calibration(method="gauge_block", gauge_thickness=1.0, runout=0.003,
                               calibrated_at="2026-01-01")
        tool.calibration = tool_cal
    sheet = setup_sheet(plan, tools, SETTINGS)
    assert len(sheet) == plan.tool_changes + 1
    assert any("G54" in s for s in sheet[0].steps) and any("Warm up" in s for s in sheet[0].steps)
    assert any("type -1.0000" in s for s in sheet[0].steps)
    assert any("type -0.9800" in s for s in sheet[1].steps)  # faced top is 0.02 low
    assert all(any("Runout" in w for w in s.warnings) for s in sheet)
    plain = setup_sheet(plan, default_tools(), SETTINGS)
    assert all(any("not calibrated" in w for w in s.warnings) for s in plain)
    assert any("type +0.0170" in s for s in plain[1].steps)  # paper on the faced top
    assert [s.t for s in sheet] == [next(t.t for t in tools if t.id == s.tool_id) for s in sheet]


def test_candidate_tools():
    part, tools, _ = planned("plate")
    hole = next(f for f in part.features if f.id == "H1")
    found = candidate_tools(hole, tools, SETTINGS)
    ok = {(c["tool_id"], c["op_kind"]) for c in found if c["ok"]}
    assert ("drill-1-4", "drill") in ok and ("drill-n7", "drill") not in ok
    assert all(c["reason"] for c in found)
    flat_bottom = next(f for f in part.features if f.id == "H3")
    ok = {(c["tool_id"], c["op_kind"]) for c in candidate_tools(flat_bottom, tools, SETTINGS) if c["ok"]}
    assert ("flat-1-8", "bore") in ok and ("flat-1-4", "bore") not in ok


# real samples -----------------------------------------------------------------------------


@pytest.mark.parametrize("name", [s["name"] for s in SAMPLES])
def test_sample_end_to_end(name):
    from haascam.geometry import load_part_inprocess
    from haascam.validate import validate

    part = load_part_inprocess(sample_path(name), SETTINGS)
    tools = default_tools()
    start = time.process_time()  # CPU time, so a busy machine does not fail it
    plan = baseline_plan(part, tools, SETTINGS)
    combined = generate(part, plan, tools, SETTINGS)
    assert time.process_time() - start < 10
    split = generate(part, plan, tools, SETTINGS, "per_tool")
    check_sane(part, tools, sanitize_plan(plan, plan, part, tools, SETTINGS))
    check_format(combined + split, SETTINGS)
    assert cuts(split) == cuts(combined)
    if name == "oversize_rail":
        assert any(u.feature_id == "C1" for u in plan.unmachined)
        return
    expected = {"undercut_bracket": {"X1", "X2"}}.get(name, set())
    assert {u.feature_id for u in plan.unmachined} == expected
    assert_no_gouge(part, tools, combined)
    assert engagement(part, tools, combined[0], SETTINGS) == []
    for programs in (combined, split):
        result = validate(programs, part, tools, SETTINGS)
        assert result.ok, [f.message for f in result.findings if f.severity == "error"]
