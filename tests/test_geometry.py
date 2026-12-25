"""Geometry package: STEP reading, orientation, mesh, feature recognition and preflight."""

from __future__ import annotations

import math
import os
import threading
import time
from collections import Counter

import cadquery as cq
import numpy as np
import pytest
from OCP.Interface import Interface_Static
from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

from haascam import samples
from haascam.geometry import (
    StepError,
    kernel,
    load_part,
    load_part_inprocess,
    suggest_orientation,
    suggest_orientation_inprocess,
)
from haascam.geometry.features import Recognizer
from haascam.geometry.isolate import run_isolated
from haascam.geometry.step_text import parse_step_text
from haascam.models import JobSettings

SETTINGS = JobSettings()
TOP = -SETTINGS.top_allowance
MARGIN = SETTINGS.margin_xy


# Shape builders, in inches ------------------------------------------------------------


def box(x0, y0, z0, x1, y1, z1):
    return cq.Solid.makeBox(x1 - x0, y1 - y0, z1 - z0, cq.Vector(x0, y0, z0))


def cyl(x, y, z0, z1, d, angle=360.0):
    return cq.Solid.makeCylinder(d / 2, z1 - z0, cq.Vector(x, y, z0), cq.Vector(0, 0, 1), angle)


def rbox(x0, y0, z0, x1, y1, z1, r):
    return cq.Workplane(obj=box(x0, y0, z0, x1, y1, z1)).edges("|Z").fillet(r).val()


def plate():
    return box(0, 0, 0, 3, 2, 0.5)


def write_step(path, shape, unit="INCH"):
    """`shape` is in inches; the file declares `unit`."""
    writer = STEPControl_Writer()
    previous = Interface_Static.CVal_s("write.step.unit")
    try:
        Interface_Static.SetCVal_s("write.step.unit", unit)
        writer.Transfer(shape.scale(25.4).wrapped, STEPControl_AsIs)
        writer.Write(str(path))
    finally:
        Interface_Static.SetCVal_s("write.step.unit", previous)
    return path


@pytest.fixture
def load(tmp_path):
    def _load(shape, settings=SETTINGS, unit="INCH"):
        return load_part_inprocess(write_step(tmp_path / "part.step", shape, unit), settings)

    return _load


def of_kind(part, kind):
    return [f for f in part.features if f.kind == kind]


def only(part, kind):
    found = of_kind(part, kind)
    assert len(found) == 1, [f.label for f in part.features]
    return found[0]


def codes(part):
    return sorted(f.code for f in part.findings)


def near(value, expected):
    assert value == pytest.approx(expected, abs=0.001)


def check_mesh_and_coverage(part):
    triangles = np.array(part.mesh.positions).reshape(-1, 3, 3)
    normals = np.array(part.mesh.normals).reshape(-1, 3, 3)
    assert len(normals) == len(triangles) == sum(n for _, n in part.mesh.face_ranges)
    assert part.mesh.edges and all(len(e) % 3 == 0 and len(e) >= 6 for e in part.mesh.edges)

    low, high = triangles.min(axis=(0, 1)), triangles.max(axis=(0, 1))
    np.testing.assert_allclose(low, [MARGIN, MARGIN, TOP - part.size[2]], atol=0.001)
    np.testing.assert_allclose(high - low, part.size, atol=0.001)

    facet = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    facet /= np.linalg.norm(facet, axis=1)[:, None]
    assert np.einsum("ni,nki->nk", facet, normals).min() > 0.5  # normals agree with winding
    signed = np.einsum("ni,ni->", triangles[:, 0], np.cross(triangles[:, 1], triangles[:, 2])) / 6
    assert signed == pytest.approx(part.volume, rel=0.005)  # positive, so outward

    assert len(of_kind(part, "contour")) == 1
    listed = {i for f in part.features for i in f.face_ids}
    assert listed <= set(range(len(part.mesh.face_ranges)))
    for index, (start, count) in enumerate(part.mesh.face_ranges):
        if index in listed or not count:
            continue
        z, nz = triangles[start : start + count, :, 2], facet[start : start + count, 2]
        is_top = np.all(nz > 0.999) and z.min() > TOP - 0.001
        is_bottom = np.all(nz < -0.999) and z.max() < low[2] + 0.001
        assert is_top or is_bottom, f"face {index} is in no feature"


# Samples ------------------------------------------------------------------------------

# name: (units, size, feature kinds, finding codes)
SAMPLE_EXPECTATIONS = {
    "mounting_plate": ("inch", (4, 3, 0.5), {"hole": 6, "pocket": 1, "step": 1, "chamfer": 1}, []),
    "sensor_housing": ("inch", (2.25, 1.75, 0.625), {"hole": 4, "pocket": 1}, []),
    "domed_knob": ("inch", (1.5, 1.5, 0.65), {"surface": 1}, []),
    "undercut_bracket": (
        "inch", (2.5, 1.5, 0.7), {"hole": 2, "step": 1, "unreachable": 2}, ["side-feature", "undercut"]
    ),
    "oversize_rail": ("inch", (11, 1, 0.5), {"hole": 3}, ["envelope-tool-clearance", "envelope-x"]),
    "mm_plate": ("mm", (80 / 25.4, 50 / 25.4, 8 / 25.4), {"hole": 6, "pocket": 1}, []),
}


@pytest.fixture(scope="module")
def sample_parts():
    return {name: load_part_inprocess(samples.sample_path(name), SETTINGS) for name in SAMPLE_EXPECTATIONS}


@pytest.mark.parametrize("name", SAMPLE_EXPECTATIONS)
def test_sample(sample_parts, name):
    units, size, kinds, expected_codes = SAMPLE_EXPECTATIONS[name]
    part = sample_parts[name]
    assert part.source_units == units
    assert part.solids == 1
    np.testing.assert_allclose(part.size, size, atol=0.001)
    np.testing.assert_allclose(
        part.stock, (size[0] + 2 * MARGIN, size[1] + 2 * MARGIN, size[2] - TOP), atol=0.001
    )
    assert Counter(f.kind for f in part.features) == Counter({**kinds, "contour": 1})
    assert codes(part) == expected_codes
    assert part.metadata["product"].startswith(name)
    assert not [f for f in part.features if f.ambiguous]
    check_mesh_and_coverage(part)


def test_mounting_plate_dimensions(sample_parts):
    part = sample_parts["mounting_plate"]
    holes = of_kind(part, "hole")
    through = [h for h in holes if h.through]
    blind = [h for h in holes if not h.through]
    assert len(through) == 4 and len(blind) == 2
    for hole in through:
        near(hole.diameter, 0.25)
        near(hole.z_bottom, TOP - 0.5)
    for hole in blind:
        near(hole.diameter, 0.201)
        near(hole.depth, 0.3)
        near(hole.cone_angle, 118)
    assert sorted((round(h.center[0] - MARGIN, 3), round(h.center[1] - MARGIN, 3)) for h in blind) == [
        (0.65, 1.3), (3.35, 1.3)
    ]
    pocket = only(part, "pocket")
    near(pocket.depth, 0.25)
    near(pocket.corner_radius, 0.1875)
    near(pocket.min_width, 0.45)  # between the 0.5 boss and the pocket wall
    assert len(pocket.region) == 1 and len(pocket.region[0].holes) == 1
    step = only(part, "step")
    near(step.depth, 0.2)
    near(step.z_top, TOP)
    assert step.open_sides and step.min_width is None
    chamfer = only(part, "chamfer")
    near(chamfer.chamfer_width, 0.03)
    near(chamfer.cone_angle, 90)
    near(chamfer.z_bottom, TOP - 0.03)


def test_sensor_housing_dimensions(sample_parts):
    part = sample_parts["sensor_housing"]
    holes = {h.id: h for h in of_kind(part, "hole")}
    bores = [h for h in holes.values() if h.counterbore_of]
    assert len(bores) == 2
    for bore in bores:
        near(bore.diameter, 0.25)
        near(bore.depth, 0.15)
        assert not bore.through
        small = holes[bore.counterbore_of]
        near(small.diameter, 0.136)
        near(small.z_top, TOP - 0.15)
        assert small.through and small.center == pytest.approx(bore.center, abs=0.001)
    pocket = only(part, "pocket")
    near(pocket.depth, 0.45)
    near(pocket.corner_radius, 0.07)
    near(pocket.min_width, 1.15)
    assert only(part, "contour").corner_radius is None


def test_mm_and_undercut_dimensions(sample_parts):
    metric = sample_parts["mm_plate"]
    near(only(metric, "pocket").depth, 3 / 25.4)
    near(only(metric, "pocket").corner_radius, 3 / 25.4)
    assert Counter(round(h.diameter * 25.4, 2) for h in of_kind(metric, "hole")) == {3.2: 4, 5.0: 2}

    bracket = sample_parts["undercut_bracket"]
    slot = only(bracket, "step")
    near(slot.min_width, 0.25)  # only the neck of the T-slot is visible from above
    near(slot.depth, 0.35)
    assert {f.label for f in of_kind(bracket, "unreachable")} == {"Undercut", "Side hole, 0.250 dia"}
    side = next(f for f in of_kind(bracket, "unreachable") if f.label.startswith("Side"))
    near(side.diameter, 0.25)
    assert [f.feature_id for f in bracket.findings if f.code == "side-feature"] == [side.id]


# Units and metadata -------------------------------------------------------------------


def test_inch_and_mm_files_give_the_same_part(load):
    shape = plate().cut(cyl(1, 1, -1, 2, 0.25))
    inch = load(shape, unit="INCH")
    metric = load(shape, unit="MM")
    assert (inch.source_units, metric.source_units) == ("inch", "mm")
    np.testing.assert_allclose(inch.size, (3, 2, 0.5), atol=1e-4)
    np.testing.assert_allclose(metric.size, inch.size, atol=1e-4)
    near(only(metric, "hole").diameter, 0.25)


def _step(data: str, header: str = "") -> str:
    return f"ISO-10303-21;\nHEADER;\n{header}\nENDSEC;\nDATA;\n{data}\nENDSEC;\nEND-ISO-10303-21;\n"


@pytest.mark.parametrize(
    "unit_entity, expected",
    [
        ("(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.))", "mm"),
        ("(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT($,.METRE.))", "m"),
        ("( NAMED_UNIT(*) SI_UNIT( .CENTI. , .METRE. ) LENGTH_UNIT() )", "cm"),
        ("(CONVERSION_BASED_UNIT('INCH',#9)LENGTH_UNIT()NAMED_UNIT(#8))", "inch"),
    ],
)
def test_declared_unit(unit_entity, expected):
    data = (
        f"#1={unit_entity};\n"
        "#2=(GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNIT_ASSIGNED_CONTEXT((#1,#3)) "
        "REPRESENTATION_CONTEXT('a;b','3D'));\n"
        "#9=LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#10);\n"
        "#10=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));"
    )
    assert parse_step_text(_step(data))[0] == expected
    assert parse_step_text(_step(""))[0] == "unknown"


def test_metadata_is_sanitised_and_capped():
    header = (
        "FILE_DESCRIPTION(('it''s a part; really'),'2;1');\n"
        "FILE_NAME('n.step','2026-01-01',('A\\X2\\00E9\\X0\\ B'),('Org'),'pre','CAD\x07\x1b[31m9','');\n"
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));"
    )
    data = "#7=PRODUCT('id-1','(IGNORE)\nG00 M08 " + "x" * 500 + "','',(#8));"
    _, metadata = parse_step_text(_step(data, header))
    assert metadata["description"] == "it's a part; really"
    assert metadata["author"] == "A\u00e9 B"
    assert metadata["schema"] == "AUTOMOTIVE_DESIGN"
    assert metadata["originating_system"] == "CAD [31m9"
    assert metadata["product"] == ("(IGNORE) G00 M08 " + "x" * 500)[:200]  # name, not id
    assert all(value.isprintable() and len(value) <= 200 for value in metadata.values())


# Holes, pockets, slopes ----------------------------------------------------------------


def _recognise(shape):
    """Recognise without STEP and without merging split faces."""
    inches = kernel.to_inches(shape.scale(25.4).wrapped)
    recognizer = Recognizer(kernel.tessellate(inches, 0.0005, 0.2), True)
    return recognizer.run()[0]


def test_split_cylinder_is_one_hole():
    halves = [cyl(1, 1, -1, 2, 0.4, 180)]
    halves.append(halves[0].rotate(cq.Vector(1, 1, 0), cq.Vector(1, 1, 1), 180))
    shape = plate().cut(halves[0]).cut(halves[1])
    assert sum(f.geomType() == "CYLINDER" for f in shape.Faces()) == 2
    holes = [f for f in _recognise(shape) if f.kind == "hole"]
    assert len(holes) == 1
    near(holes[0].diameter, 0.4)
    assert holes[0].through and len(holes[0].face_ids) == 2


def test_slot_ends_and_boss_are_not_holes(load):
    slot = box(1, 0.8, 0.25, 2, 1.2, 1).fuse(cyl(1, 1, 0.25, 1, 0.4), cyl(2, 1, 0.25, 1, 0.4)).clean()
    part = load(plate().cut(slot))
    assert not of_kind(part, "hole")
    pocket = only(part, "pocket")
    near(pocket.min_width, 0.4)
    near(pocket.corner_radius, 0.2)

    boss = load(box(0, 0, 0, 3, 2, 0.25).fuse(cyl(1.5, 1, 0.25, 0.5, 0.75)).clean())
    assert not of_kind(boss, "hole")
    step = only(boss, "step")
    near(step.depth, 0.25)
    assert step.open_sides and len(step.region[0].holes) == 1


def test_counterbore_stack(load):
    part = load(plate().cut(cyl(1, 1, -1, 2, 0.2), cyl(1, 1, 0.3, 2, 0.4)))
    big, small = sorted(of_kind(part, "hole"), key=lambda h: -h.diameter)
    assert big.counterbore_of == small.id and small.counterbore_of is None
    near(big.diameter, 0.4)
    near(big.depth, 0.2)
    near(small.z_top, TOP - 0.2)
    near(small.z_bottom, TOP - 0.5)
    assert small.through and not big.through
    assert not of_kind(part, "pocket") and not of_kind(part, "step")  # the bore floor is not a pocket


def test_large_round_pocket_is_a_hole_unless_it_has_an_island(load):
    hole = only(load(plate().cut(cyl(1.5, 1, 0.25, 1, 1.5))), "hole")
    near(hole.diameter, 1.5)
    near(hole.depth, 0.25)
    assert not hole.through

    ring = cyl(1.5, 1, 0.25, 1, 1.5).cut(cyl(1.5, 1, 0, 2, 0.5))
    part = load(plate().cut(ring))
    assert not of_kind(part, "hole")
    pocket = only(part, "pocket")
    near(pocket.min_width, 0.5)
    assert not pocket.ambiguous


def test_pocket_inside_a_pocket(load):
    part = load(plate().cut(rbox(0.25, 0.25, 0.3, 2.75, 1.75, 1, 0.2), rbox(0.8, 0.6, 0.1, 2.0, 1.4, 1, 0.1)))
    outer, inner = of_kind(part, "pocket")
    near(outer.depth, 0.2)
    assert not outer.region[0].holes  # the deeper recess is cleared along with the upper one
    near(inner.z_top, outer.z_bottom)
    near(inner.depth, 0.2)
    near(inner.corner_radius, 0.1)


def test_through_pocket_under_a_pocket(load):
    part = load(plate().cut(rbox(0.4, 0.4, 0.25, 2.6, 1.6, 1, 0.2), rbox(1.0, 0.7, -1, 2.0, 1.3, 1, 0.1)))
    upper, lower = of_kind(part, "pocket")
    assert not upper.through and lower.through
    near(lower.z_top, upper.z_bottom)
    near(lower.z_bottom, TOP - 0.5)
    near(lower.min_width, 0.6)
    near(lower.corner_radius, 0.1)
    check_mesh_and_coverage(part)


def test_staircase_upper_step_clears_the_stock_over_the_lower_one(load):
    stairs = box(0, 0, 0, 3, 2, 0.2).fuse(box(1, 0, 0, 3, 2, 0.4), box(2, 0, 0, 3, 2, 0.6)).clean()
    upper, lower = of_kind(load(stairs), "step")
    near(upper.z_bottom, TOP - 0.2)
    near(lower.z_bottom, TOP - 0.4)
    near(lower.z_top, upper.z_bottom)
    xs = [x for x, _ in upper.region[0].outer]
    near(max(xs) - min(xs), 2.0)  # includes the area above the lower step


def test_spline_wall_is_not_mistaken_for_an_overhang(load):
    pocket = (
        cq.Workplane("XY").box(3, 2, 0.5, centered=False).faces(">Z").workplane(centerOption="ProjectedOrigin")
        .spline([(0.5, 0.5), (1.5, 1.6), (2.5, 0.6), (1.5, 0.2)], includeCurrent=False).close()
        .cutBlind(-0.25).val()
    )
    part = load(pocket)
    assert not of_kind(part, "unreachable")
    near(only(part, "pocket").depth, 0.25)


def test_tilted_through_hole_is_unreachable_not_a_through_pocket(load):
    drill = cq.Solid.makeCylinder(0.15, 3, cq.Vector(0.6, 1, -1), cq.Vector(0.3, 0, 1).normalized())
    part = load(box(0, 0, 0, 2, 2, 0.5).cut(drill))
    assert not of_kind(part, "pocket") and not of_kind(part, "hole")
    assert only(part, "unreachable").label == "Undercut"


def test_square_corners_and_narrow_neck(load):
    sharp = load(plate().cut(box(0.5, 0.5, 0.25, 2.5, 1.5, 1)))
    pocket = only(sharp, "pocket")
    assert pocket.corner_radius == 0.0 and pocket.ambiguous
    near(pocket.min_width, 1.0)
    assert codes(sharp) == ["sharp-internal-corner"]

    rooms = box(0.3, 0.5, 0.25, 1.1, 1.5, 1).fuse(
        box(1.9, 0.5, 0.25, 2.7, 1.5, 1), box(1.0, 0.9, 0.25, 2.0, 1.1, 1)
    ).clean()
    near(only(load(plate().cut(rooms)), "pocket").min_width, 0.2)


def test_outline_with_inside_corner(load):
    part = load(plate().cut(box(1.5, 1, -1, 4, 3, 2)))
    contour = only(part, "contour")
    assert contour.corner_radius == 0.0
    assert codes(part) == ["sharp-internal-corner"]


def test_chamfer_edges_are_the_outer_lower_edges(load):
    part = load(cq.Workplane(obj=plate()).faces(">Z").edges().chamfer(0.04).val())
    chamfer = only(part, "chamfer")
    near(chamfer.chamfer_width, 0.04)
    near(chamfer.cone_angle, 90)
    near(chamfer.z_top, TOP)
    near(chamfer.z_bottom, TOP - 0.04)
    assert len(chamfer.face_ids) == 4 and len(chamfer.edges) == 1
    loop = np.array(chamfer.edges[0])
    np.testing.assert_allclose(loop.min(axis=0), (MARGIN, MARGIN), atol=0.001)
    np.testing.assert_allclose(loop.max(axis=0), (MARGIN + 3, MARGIN + 2), atol=0.001)


def test_countersink(load):
    sink = cq.Solid.makeCone(0.1, 0.2, 0.1, cq.Vector(1, 1, 0.4), cq.Vector(0, 0, 1))
    part = load(plate().cut(cyl(1, 1, -1, 2, 0.2), sink))
    hole = only(part, "hole")
    near(hole.cone_angle, 90)
    near(hole.diameter, 0.2)
    near(hole.z_top, TOP)
    assert hole.through
    chamfer = only(part, "chamfer")
    near(chamfer.diameter, 0.4)
    near(chamfer.chamfer_width, 0.1)
    assert chamfer.center == pytest.approx(hole.center, abs=0.001)


def test_dome_fillet_and_slope_are_surfaces(load):
    dome = load(plate().cut(cq.Solid.makeSphere(0.4, cq.Vector(1.5, 1, 0.6), angleDegrees1=-90,
                                                  angleDegrees2=90, angleDegrees3=360)))
    assert only(dome, "surface").z_bottom == pytest.approx(TOP - 0.3, abs=0.001)

    rounded = load(cq.Workplane(obj=plate()).faces(">Z").edges().fillet(0.1).val())
    surface = only(rounded, "surface")
    near(surface.depth, 0.1)
    assert not of_kind(rounded, "unreachable")

    wedge = cq.Workplane("XZ").moveTo(0, 0.5).lineTo(1.0, 0.5).lineTo(0, 0.2).close().extrude(-2).val()
    slope = only(load(plate().cut(wedge)), "surface")
    assert slope.ambiguous and "draft" in slope.ambiguity


def test_floor_fillet(load):
    pocket_shape = plate().cut(rbox(0.5, 0.5, 0.25, 2.5, 1.5, 1, 0.25))
    part = load(cq.Workplane(obj=pocket_shape).faces("<Z[1]").edges().fillet(0.1).val())
    pocket = only(part, "pocket")
    near(pocket.depth, 0.25)
    near(pocket.corner_radius, 0.25)
    near(only(part, "surface").depth, 0.1)


# Unreachable ----------------------------------------------------------------------------


def test_underside_features_suggest_flipping(load):
    chamfered = load(cq.Workplane(obj=plate()).faces("<Z").edges().chamfer(0.05).val())
    feature = only(chamfered, "unreachable")
    assert feature.label == "Bottom-edge chamfer or fillet"
    assert not of_kind(chamfered, "chamfer")
    [finding] = chamfered.findings
    assert finding.severity == "warning" and finding.code == "undercut" and "Flip" in finding.message

    bored = load(plate().cut(cyl(1, 1, -1, 2, 0.2), cyl(1, 1, -1, 0.2, 0.4)))
    assert only(bored, "unreachable").label == "Underside feature"
    hole = only(bored, "hole")
    assert hole.through and hole.z_bottom == pytest.approx(TOP - 0.5, abs=0.001)


def test_pocket_in_a_side_face(load):
    part = load(box(0, 0, 0, 2, 2, 1).cut(box(-1, 0.5, 0.3, 0.5, 1.5, 0.7)))
    assert only(part, "unreachable").label == "Side pocket or opening"
    assert codes(part) == ["side-feature"]


# Preflight ----------------------------------------------------------------------------


def test_oversize(load):
    part = load(box(0, 0, 0, 7, 11, 0.5))
    assert [c for c in codes(part) if c.startswith("envelope")] == [
        "envelope-tool-clearance", "envelope-x", "envelope-y"
    ]


def test_z_stack(load):
    tall = load(box(0, 0, 0, 1, 1, 2.9))
    assert codes(tall) == ["z-stack"]
    assert next(iter(tall.findings)).severity == "error"
    tight = load(box(0, 0, 0, 1, 1, 1.6))  # 0.5 + 1.62 + 0.25 + 1.0 > 3.2
    assert codes(tight) == ["z-stack-tight"]
    assert codes(load(box(0, 0, 0, 1, 1, 1.4))) == []


def test_multiple_solids_not_solid_and_tiny(load):
    two = load(plate().fuse(box(4, 0, 0, 5, 1, 0.5)))
    assert two.solids == 2 and codes(two) == ["multiple-solids"]
    assert len(only(two, "contour").region) == 2

    touching = load(cq.Compound.makeCompound([box(0, 0, 0, 1, 1, 0.5), box(1, 0, 0, 2, 1, 0.5)]))
    assert touching.solids == 1 and codes(touching) == []

    shell = load(cq.Compound.makeCompound(plate().Faces()[:5]))
    assert shell.solids == 0 and codes(shell) == ["not-solid"]

    assert codes(load(box(0, 0, 0, 0.1, 0.1, 0.05))) == ["units-suspect"]


# Orientation ----------------------------------------------------------------------------

# up_axis: (size of the oriented part, diameter of the hole drilled into that face)
ORIENTATIONS = {
    "+Z": ((1.0, 1.5, 2.0), 0.20),
    "-Z": ((1.0, 1.5, 2.0), 0.22),
    "+X": ((2.0, 1.5, 1.0), 0.24),
    "-X": ((2.0, 1.5, 1.0), 0.26),
    "+Y": ((1.0, 2.0, 1.5), 0.28),
    "-Y": ((1.0, 2.0, 1.5), 0.30),
}


@pytest.fixture(scope="module")
def six_holes(tmp_path_factory):
    """A 1 x 1.5 x 2 block with a different blind hole in each face."""
    size = (1.0, 1.5, 2.0)
    shape = box(0, 0, 0, *size)
    for up_axis, (_, diameter) in ORIENTATIONS.items():
        axis, sign = "XYZ".index(up_axis[1]), 1 if up_axis[0] == "+" else -1
        direction = [0, 0, 0]
        direction[axis] = -sign
        start = [s / 2 for s in size]
        start[axis] = size[axis] if sign > 0 else 0
        shape = shape.cut(
            cq.Solid.makeCylinder(diameter / 2, 0.2, cq.Vector(*start), cq.Vector(*direction))
        )
    return write_step(tmp_path_factory.mktemp("six") / "six.step", shape)


@pytest.mark.parametrize("up_axis", ORIENTATIONS)
def test_every_orientation(six_holes, up_axis):
    size, diameter = ORIENTATIONS[up_axis]
    part = load_part_inprocess(six_holes, JobSettings(up_axis=up_axis))
    np.testing.assert_allclose(part.size, size, atol=0.001)
    hole = only(part, "hole")  # the one in the face that points up
    near(hole.diameter, diameter)
    near(hole.depth, 0.2)
    near(hole.center[0], MARGIN + size[0] / 2)
    near(hole.center[1], MARGIN + size[1] / 2)
    check_mesh_and_coverage(part)

    turned = load_part_inprocess(six_holes, JobSettings(up_axis=up_axis, rotate_z=90))
    np.testing.assert_allclose(turned.size, (size[1], size[0], size[2]), atol=0.001)


def test_suggest_orientation(tmp_path):
    # The hole is only reachable with the model's -Y face up.
    shape = box(0, 0, 0, 2, 0.5, 8).cut(
        cq.Solid.makeCylinder(0.15, 0.3, cq.Vector(1, 0, 4), cq.Vector(0, 1, 0))
    )
    ranked = suggest_orientation_inprocess(write_step(tmp_path / "o.step", shape), SETTINGS)
    assert len(ranked) == 12
    assert set(ranked[0]) == {
        "up_axis", "rotate_z", "size", "fits", "unreachable_count", "setups",
        "thin_wall_ratio", "stock", "up_face", "down_face", "reasons", "cautions", "recommended",
    }
    assert ranked[0]["up_axis"] == "-Y" and ranked[0]["fits"] and ranked[0]["unreachable_count"] == 0
    np.testing.assert_allclose(ranked[0]["size"], (2, 8, 0.5), atol=0.001)
    assert [r["fits"] for r in ranked] == sorted((r["fits"] for r in ranked), reverse=True)
    assert not any(r["fits"] for r in ranked if r["up_axis"] in ("+Z", "-Z"))  # 8 in tall


# Child process --------------------------------------------------------------------------


def test_child_process_gives_the_same_result_and_works_from_a_thread():
    path = samples.sample_path("sensor_housing")
    results: list = []
    thread = threading.Thread(target=lambda: results.append(load_part(path, SETTINGS)))
    thread.start()
    thread.join(60)
    assert results[0] == load_part_inprocess(path, SETTINGS)
    assert suggest_orientation(path, SETTINGS)[0]["up_axis"] == "+Z"


@pytest.mark.parametrize(
    "content, message",
    [
        (b"this is not a step file" * 100, "header"),
        (b"ISO-10303-21;\n\x00\x01\x02 garbage (((( '\nEND-ISO-10303-21;\n", "not a readable|no "),
        (_step("#1=CARTESIAN_POINT('',(0.,0.,0.));").encode(), "no 3D geometry|not a readable"),
        ("truncated", "incomplete"),
    ],
)
def test_bad_files_raise_step_error(tmp_path, content, message):
    if content == "truncated":
        data = samples.sample_path("mounting_plate").read_bytes()
        content = data[: len(data) // 2]
    path = tmp_path / "bad.step"
    path.write_bytes(content)
    with pytest.raises(StepError, match=message):
        load_part(path, SETTINGS)


def test_crash_and_timeout_are_reported_without_killing_the_parent():
    with pytest.raises(StepError, match="crashed"):
        run_isolated(os.abort, (), timeout=30)
    started = time.monotonic()
    with pytest.raises(StepError, match="longer than"):
        run_isolated(time.sleep, (60,), timeout=1)
    assert time.monotonic() - started < 20
    assert run_isolated(math.sqrt, (9,), timeout=30) == 3
