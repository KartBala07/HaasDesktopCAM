"""Sample parts, exported as STEP into samples/. Regenerate with `python -m haascam.samples`.

Each part is built with Z up and its bounding box starting at the origin. Inch parts are
written with INCH declared in the STEP file, mm_plate with MM. CadQuery is imported lazily
so that reading SAMPLES stays cheap.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"

SAMPLES: list[dict[str, str]] = [
    {
        "name": "mounting_plate",
        "title": "Mounting plate",
        "description": "4 x 3 x 0.5 in plate with through and blind holes, a pocket with a round "
        "boss, a step and a top-edge chamfer.",
    },
    {
        "name": "sensor_housing",
        "title": "Sensor housing",
        "description": "Rounded 2.25 x 1.75 x 0.625 in body with a deep pocket, tight corners that "
        "need a rest pass, and counterbored holes.",
    },
    {
        "name": "domed_knob",
        "title": "Domed knob",
        "description": "1.5 in round knob with a domed top that needs ball-mill surfacing.",
    },
    {
        "name": "undercut_bracket",
        "title": "Undercut bracket (should be flagged)",
        "description": "Bracket with a T-slot undercut and a side hole that a 3-axis mill cannot "
        "reach from +Z.",
    },
    {
        "name": "oversize_rail",
        "title": "Oversize rail (should fail)",
        "description": "11 in rail that exceeds the 6 x 10 in table travel.",
    },
    {
        "name": "mm_plate",
        "title": "Metric plate",
        "description": "80 x 50 x 8 mm plate with metric holes and a shallow pocket, declared in mm.",
    },
]

_MM_SAMPLES = {"mm_plate"}
_DRILL_POINT_DEG = 118.0


def sample_path(name: str) -> Path:
    """Path of a sample's STEP file. Raises KeyError for an unknown name."""
    if name not in {s["name"] for s in SAMPLES}:
        raise KeyError(name)
    return SAMPLES_DIR / f"{name}.step"


# Primitives, in the part's own units ------------------------------------------------


def _box(x0, y0, z0, x1, y1, z1):
    import cadquery as cq

    return cq.Solid.makeBox(x1 - x0, y1 - y0, z1 - z0, cq.Vector(x0, y0, z0))


def _rounded_box(x0, y0, z0, x1, y1, z1, radius):
    """Box with its four vertical edges filleted."""
    import cadquery as cq

    return cq.Workplane(obj=_box(x0, y0, z0, x1, y1, z1)).edges("|Z").fillet(radius).val()


def _cylinder(x, y, z0, z1, diameter):
    import cadquery as cq

    return cq.Solid.makeCylinder(diameter / 2, z1 - z0, cq.Vector(x, y, z0), cq.Vector(0, 0, 1))


def _drilled_hole(x, y, top, depth, diameter):
    """Blind hole tool: cylinder of `depth` below `top`, plus a 118 degree drill point."""
    import cadquery as cq

    radius = diameter / 2
    point = radius / math.tan(math.radians(_DRILL_POINT_DEG / 2))
    bottom = top - depth
    body = _cylinder(x, y, bottom, top + depth, diameter)
    tip = cq.Solid.makeCone(0, radius, point, cq.Vector(x, y, bottom - point), cq.Vector(0, 0, 1))
    return body.fuse(tip).clean()


# Parts ------------------------------------------------------------------------------


def _mounting_plate():
    import cadquery as cq

    blank = _box(0, 0, 0, 4, 3, 0.5).cut(_box(-1, 2.6, 0.3, 5, 4, 1))  # step along the back
    part = cq.Workplane(obj=blank).faces(">Z").edges().chamfer(0.03).val()

    pocket = _rounded_box(1.0, 0.6, 0.25, 3.0, 2.0, 1.0, 0.1875)
    pocket = pocket.cut(_cylinder(2.0, 1.3, 0, 1.5, 0.5))  # leaves the boss island
    cuts = [pocket]
    cuts += [_cylinder(x, y, -0.5, 1.0, 0.25) for x in (0.35, 3.65) for y in (0.35, 2.25)]
    cuts += [_drilled_hole(x, 1.3, 0.5, 0.3, 0.201) for x in (0.65, 3.35)]
    return part.cut(*cuts)


def _sensor_housing():
    height = 0.625
    part = _rounded_box(0, 0, 0, 2.25, 1.75, height, 0.3)
    cuts = [_rounded_box(0.475, 0.3, height - 0.45, 1.775, 1.45, height + 0.5, 0.07)]
    for x in (0.24, 2.01):
        hole = _cylinder(x, 0.875, -0.5, height + 0.5, 0.136)
        counterbore = _cylinder(x, 0.875, height - 0.15, height + 0.5, 0.25)
        cuts.append(hole.fuse(counterbore).clean())
    return part.cut(*cuts)


def _domed_knob():
    import cadquery as cq

    radius, rim, top = 0.75, 0.35, 0.65
    sagitta = top - rim
    sphere_r = (radius**2 + sagitta**2) / (2 * sagitta)
    centre_z = top - sphere_r
    mid_x = radius / 2
    mid_z = centre_z + math.sqrt(sphere_r**2 - mid_x**2)
    # XZ workplane: local (x, y) is global (X, Z), so revolving about local y is about Z.
    knob = (
        cq.Workplane("XZ")
        .moveTo(0, 0)
        .lineTo(radius, 0)
        .lineTo(radius, rim)
        .threePointArc((mid_x, mid_z), (0, top))
        .close()
        .revolve(360, (0, 0, 0), (0, 1, 0))
        .val()
    )
    return knob.translate(cq.Vector(radius, radius, 0))


def _undercut_bracket():
    import cadquery as cq

    part = _box(0, 0, 0, 2.5, 1.5, 0.7)
    neck = _box(-0.5, 0.625, 0.5, 3.0, 0.875, 1.0)
    wide = _box(-0.5, 0.5, 0.35, 3.0, 1.0, 0.5)
    slot = neck.fuse(wide).clean()
    side_hole = cq.Solid.makeCylinder(0.125, 0.9, cq.Vector(1.25, -0.5, 0.2), cq.Vector(0, 1, 0))
    holes = [_cylinder(x, 1.25, -0.5, 1.2, 0.201) for x in (0.35, 2.15)]
    return part.cut(slot, side_hole, *holes)


def _oversize_rail():
    part = _box(0, 0, 0, 11, 1, 0.5)
    return part.cut(*[_cylinder(x, 0.5, -0.5, 1.0, 0.25) for x in (0.5, 5.5, 10.5)])


def _mm_plate():
    part = _box(0, 0, 0, 80, 50, 8)
    cuts = [_rounded_box(25, 15, 5, 55, 35, 12, 3)]
    cuts += [_cylinder(x, y, -5, 15, 3.2) for x in (6, 74) for y in (6, 44)]
    cuts += [_cylinder(x, 25, 4, 12, 5.0) for x in (14, 66)]  # flat-bottom, 4 mm deep
    return part.cut(*cuts)


_BUILDERS = {
    "mounting_plate": _mounting_plate,
    "sensor_housing": _sensor_housing,
    "domed_knob": _domed_knob,
    "undercut_bracket": _undercut_bracket,
    "oversize_rail": _oversize_rail,
    "mm_plate": _mm_plate,
}


def build_shape(name: str):
    """The sample as a CadQuery shape in millimetres (OCC's working unit)."""
    shape = _BUILDERS[name]().clean()
    return shape if name in _MM_SAMPLES else shape.scale(25.4)


def write_step(name: str, path: Path) -> None:
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Interface import Interface_Static
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    shape = build_shape(name)
    writer = STEPControl_Writer()  # registers the write.step.* parameters
    previous_unit = Interface_Static.CVal_s("write.step.unit")
    previous_name = Interface_Static.CVal_s("write.step.product.name")
    try:
        Interface_Static.SetCVal_s("write.step.unit", "MM" if name in _MM_SAMPLES else "INCH")
        Interface_Static.SetCVal_s("write.step.product.name", name)
        if writer.Transfer(shape.wrapped, STEPControl_AsIs) != IFSelect_RetDone:
            raise RuntimeError(f"STEP transfer failed for {name}")
        if writer.Write(str(path)) != IFSelect_RetDone:
            raise RuntimeError(f"STEP write failed for {name}")
    finally:
        Interface_Static.SetCVal_s("write.step.unit", previous_unit)
        Interface_Static.SetCVal_s("write.step.product.name", previous_name)

    # A fixed header timestamp keeps the committed files stable between runs.
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d'", "'2026-01-01T00:00:00'", text, count=1)
    path.write_text(text, encoding="utf-8")


def generate_all(out_dir: Path = SAMPLES_DIR) -> list[Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for sample in SAMPLES:
        path = out_dir / f"{sample['name']}.step"
        write_step(sample["name"], path)
        paths.append(path)
    return paths


if __name__ == "__main__":
    for written in generate_all():
        print(written)
