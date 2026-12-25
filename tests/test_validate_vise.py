"""Vise workholding in the safety gate: jaw-top checks, taller stock, no tabs.

Vise fixture, G54 frame: stock 3.0 x 2.5 x 0.82 (top allowance 0.02 + part height 0.5 +
grip depth 0.2 + jaw gap 0.10), so the stock bottom is Z-0.82 and the vise jaw top is Z-0.62.
Part x 0.5..2.5, y 0.5..2.0, top Z-0.02, bottom Z-0.52, pocket floor Z-0.27, 1/8 hole at
(0.7, 0.75).
"""

from __future__ import annotations

import pytest

from haascam.models import Feature, JobSettings, Mesh, PartModel, Poly, Program
from haascam.tools import default_tools
from haascam.validate import validate
from haascam.validate.findings import CHECK_NAMES

TOP = 0.02
HEIGHT = 0.5
GRIP = 0.2
GAP = 0.10
STOCK_Z = TOP + HEIGHT + GRIP + GAP  # 0.82
PART_BOTTOM = -(TOP + HEIGHT)  # -0.52
JAW_TOP = -STOCK_Z + GRIP  # -0.62


def make_part(stock=(3.0, 2.5, STOCK_Z), features=None) -> PartModel:
    import cadquery as cq

    V = cq.Vector
    solid = cq.Solid.makeBox(2.0, 1.5, 0.5, V(0.5, 0.5, PART_BOTTOM))
    pocket = cq.Workplane(obj=cq.Solid.makeBox(1.0, 0.7, 0.25, V(0.9, 0.9, -0.27)))
    solid = solid.cut(pocket.edges("|Z").fillet(0.1875).val())
    solid = solid.cut(cq.Solid.makeCylinder(0.0625, 0.5, V(0.7, 0.75, PART_BOTTOM)))
    vertices, triangles = solid.tessellate(0.0005, 0.1)
    positions = [value for tri in triangles for index in tri for value in vertices[index].toTuple()]
    if features is None:
        outline = [(0.5, 0.5), (2.5, 0.5), (2.5, 2.0), (0.5, 2.0)]
        features = [Feature(id="C1", kind="contour", label="Outline", z_top=-TOP,
                            z_bottom=PART_BOTTOM, depth=HEIGHT, through=True,
                            region=[Poly(outer=outline)])]
    return PartModel(
        filename="block.step", source_units="inch", metadata={}, solids=1,
        size=(2.0, 1.5, HEIGHT), stock=stock, volume=1.0, features=features,
        mesh=Mesh(positions=positions, normals=[], face_ranges=[], edges=[]), findings=[],
    )


HEADER = ["%", "O01001 (TEST BLOCK)", "(SET SETTING 9 TO INCH)", "G20",
          "G00 G90 G17 G40 G49 G80 G54"]
FOOTER = ["M05", "G53 G49 Z0.", "M30", "%"]


def change(t: int, name: str, x: float, y: float, rpm: int) -> list[str]:
    return [
        "M05",
        "G53 G49 Z0.",
        f"M00 (INSTALL T{t} {name} - SET H{t:02d})",
        f"T{t} M06",
        f"G00 G90 G54 X{x:.4f} Y{y:.4f}",
        f"S{rpm} M03",
        f"G43 H{t:02d} Z0.25",
    ]


def face_ops() -> list[str]:
    lines = change(14, "1/4 FLAT END MILL", -0.15, 0.5, 10000)
    lines += ["(FACE)", "G00 Z0.1", "G01 Z-0.02 F10."]
    x = 2.7
    for y in (0.5, 0.7, 0.9, 1.1, 1.3, 1.5, 1.7, 1.9, 2.0):
        lines += [f"G01 Y{y:.4f} F40.", f"X{x:.4f}"]
        x = 0.3 if x > 1 else 2.7
    lines += ["G00 Z0.25"]
    return lines


def drill_ops() -> list[str]:
    lines = change(4, "1/8 DRILL", 0.7, 0.75, 8000)
    lines += ["G83 G98 Z-0.5775 R0.1 Q0.1 F4.", "G80", "G00 Z0.25"]
    return lines


def pocket_ops(floor: float = -0.27) -> list[str]:
    lines = change(14, "1/4 FLAT END MILL", 1.0875, 1.15, 12000)
    lines += ["(POCKET)", "G00 Z0.1", "G01 Z-0.02 F10."]
    top = -0.02
    for z in ((floor - 0.02) / 2, floor):
        for leg in range(1, 5):
            x = 1.7125 if leg % 2 else 1.0875
            lines.append(f"G01 X{x:.4f} Y1.1500 Z{top + (z - top) * leg / 4:.4f} F10.")
        top = z
        lines.append("X1.7125 F30.")
        lines.append("X1.0875")
        for y in (1.15, 1.275, 1.4):
            lines += [f"G01 X1.0875 Y{y:.4f}", "X1.7125"]
            lines += ["X1.0875"]
        lines += [
            "G01 X1.0875 Y1.0250",
            "X1.7125",
            "G03 X1.7750 Y1.0875 I0. J0.0625",
            "G01 Y1.4125",
            "G03 X1.7125 Y1.4750 I-0.0625 J0.",
            "G01 X1.0875",
            "G03 X1.0250 Y1.4125 I0. J-0.0625",
            "G01 Y1.0875",
            "G03 X1.0875 Y1.0250 I0.0625 J0.",
            "G01 X1.0875 Y1.1500",
        ]
    lines += ["G00 Z0.25"]
    return lines


def contour_ops(levels=(-0.125, -0.25, -0.375, -0.5, PART_BOTTOM)) -> list[str]:
    """Outline cut down to the part bottom, with no tabs: the gripped stock holds the part."""
    lines = ["(OUTLINE)", "G00 X-0.2 Y0.375", "G00 Z0.1"]
    for z in levels:
        lines += [f"G01 Z{z:.4f} F10.", "G01 X0.5 F30."]
        lines += ["G01 X2.5", "G03 X2.625 Y0.5 I0. J0.125"]
        lines += ["G01 Y2.0", "G03 X2.5 Y2.125 I-0.125 J0."]
        lines += ["G01 X0.5", "G03 X0.375 Y2.0 I0. J-0.125"]
        lines += ["G01 Y0.5", "G03 X0.5 Y0.375 I0.125 J0.", "G01 X-0.2"]
    lines += ["G00 Z0.25"]
    return lines


def clean_lines(levels=(-0.125, -0.25, -0.375, -0.5, PART_BOTTOM), pocket: float = -0.27) -> list[str]:
    return HEADER + face_ops() + drill_ops() + pocket_ops(pocket) + contour_ops(levels) + FOOTER


def program(lines: list[str], name: str = "O01001.nc", number: int = 1001) -> Program:
    return Program(name=name, number=number, tool_ids=[], text="\n".join(lines) + "\n", est_minutes=0)


@pytest.fixture(scope="module")
def part() -> PartModel:
    return make_part()


@pytest.fixture(scope="module")
def tools():
    return default_tools()


@pytest.fixture(scope="module")
def run(part, tools):
    def _run(lines, part_=None, tools_=None, **settings):
        programs = [program(lines)] if lines and isinstance(lines[0], str) else lines
        return validate(programs, part_ or part, tools_ or tools, JobSettings(**settings))

    return _run


@pytest.fixture(scope="module")
def run_vise(part, tools):
    def _run(lines, part_=None, tools_=None, **settings):
        settings.setdefault("workholding", "vise")
        programs = [program(lines)] if lines and isinstance(lines[0], str) else lines
        return validate(programs, part_ or part, tools_ or tools, JobSettings(**settings))

    return _run


def at(lines: list[str], text: str, occurrence: int = 0) -> int:
    found = [i for i, line in enumerate(lines) if text in line]
    return found[occurrence]


def edited(lines, index, *new) -> list[str]:
    out = list(lines)
    out[index : index + 1] = new
    return out


def caught(result, code: str, line: int | None = None, severity: str = "error"):
    matches = [f for f in result.findings if f.code == code and f.severity == severity]
    assert matches, f"no {severity} '{code}'; got {[(f.code, f.line, f.message) for f in result.findings]}"
    if line is not None:
        assert line in [f.line for f in matches], f"'{code}' at {[f.line for f in matches]}, expected {line}"
    check = next(c for c in result.checks if c.name == code)
    assert not check.passed
    if severity == "error":
        assert not result.ok
    return matches


# ----- clean vise program ---------------------------------------------------


def test_clean_vise_program_passes(run_vise):
    result = run_vise(clean_lines())
    assert result.findings == [], [(f.code, f.line, f.message) for f in result.findings]
    assert result.ok
    names = [c.name for c in result.checks]
    assert names == list(CHECK_NAMES) + ["vise-jaws"]
    assert all(c.passed and c.detail for c in result.checks)
    z_floor = next(c for c in result.checks if c.name == "z-floor")
    assert "jaw top" in z_floor.detail and "spoilboard" not in z_floor.detail
    assert not any(f.code in ("tabs", "outline-not-cut", "loose-slug") for f in result.findings)
    assert result.stats["max_gouge"] == 0
    assert result.stats["max_leftover"] <= 0.005


def test_outline_cut_to_part_bottom_passes_without_tabs(run_vise):
    result = run_vise(clean_lines(), tabs=0)
    assert result.findings == [], [(f.code, f.line, f.message) for f in result.findings]
    tabs = next(c for c in result.checks if c.name == "tabs")
    assert tabs.passed and "part bottom" in tabs.detail


# ----- jaw top --------------------------------------------------------------


def test_move_0001_below_jaw_top_outside_stock_fails(run_vise):
    lines = clean_lines()
    index = at(lines, "G01 Z-0.1250 F10.")  # starts at X-0.2 Y0.375, outside the stock
    lines = edited(lines, index, "G01 Z-0.6210 F10.")
    result = run_vise(lines)
    findings = caught(result, "vise-jaws", index + 1)
    message = findings[0].message
    assert "-0.6210" in message and "-0.6200" in message and "jaw top" in message
    floors = caught(result, "z-floor", index + 1)
    assert "spoilboard" not in floors[0].message and "jaw top" in floors[0].message


def test_move_0001_below_jaw_top_inside_stock_fails(run_vise):
    lines = clean_lines()
    index = len(lines) - len(FOOTER)
    lines[index:index] = ["G00 X0.2 Y2.4", "G00 Z0.1", "G01 Z-0.621 F10.", "G00 Z0.25"]
    result = run_vise(lines)
    findings = caught(result, "vise-jaws", index + 3)
    assert "-0.621" in findings[0].message and "jaw top" in findings[0].message


def test_drill_point_below_jaw_top_fails(run_vise):
    lines = clean_lines()
    index = at(lines, "G83")
    lines = edited(lines, index, lines[index].replace("Z-0.5775", "Z-0.621"))
    result = run_vise(lines)
    findings = caught(result, "vise-jaws", index + 1)
    assert "-0.6210" in findings[0].message


def test_collet_nut_below_jaw_top_fails(run_vise, tools):
    stub = [t.model_copy(update={"stickout": 0.1, "flute_length": 0.1}) if t.t == 14 else t
            for t in tools]
    lines = clean_lines()
    index = len(lines) - len(FOOTER)
    lines[index:index] = ["G00 X0.2 Y2.4", "G00 Z0.1", "G01 Z-0.75 F10.", "G00 Z0.25"]
    result = run_vise(lines, tools_=stub)
    findings = caught(result, "vise-jaws")
    assert any("collet nut" in f.message for f in findings)


# ----- outline, tabs, leftover ---------------------------------------------


def test_outline_stopping_005_high_warns(run_vise):
    lines = clean_lines(levels=(-0.125, -0.25, -0.375, -0.47))  # stops 0.05 above part bottom
    result = run_vise(lines)
    findings = caught(result, "outline-not-cut", severity="warning")
    assert "part bottom" in findings[0].message
    assert not any(f.code == "tabs" for f in result.findings)
    assert next(c for c in result.checks if c.name == "tabs").passed
    assert result.ok


def test_vise_leftover_above_part_is_still_reported(run_vise):
    result = run_vise(clean_lines(pocket=-0.22))
    findings = caught(result, "leftover", severity="warning")
    assert "0.050" in findings[0].message
    assert result.ok
    assert result.stats["max_leftover"] == pytest.approx(0.05, abs=1e-3)


def test_gouge_into_part_still_fails(run_vise):
    result = run_vise(clean_lines(pocket=-0.28))
    line = at(clean_lines(pocket=-0.28), "Z-0.2800")
    caught(result, "gouge", line + 1)
    assert not result.ok


# ----- settings consistency -------------------------------------------------


def test_wrong_stock_height_fails(run_vise, part):
    wrong = part.model_copy(update={"stock": (3.0, 2.5, 0.52)})
    result = run_vise(clean_lines(), part_=wrong)
    findings = caught(result, "vise-jaws")
    assert any("other settings" in f.message for f in findings)
    assert not result.ok


def test_no_loose_slug_finding_in_a_vise(run_vise):
    lines = HEADER + change(12, "1/16 FLAT END MILL", 0.1, 0.1, 12000)
    lines += ["(CHANNEL)", "G00 Z0.1", "G01 Z-0.54 F10.", "G01 X0.4 F20.", "Y0.4", "X0.1", "Y0.1",
              "G00 Z0.25"] + FOOTER
    result = run_vise(lines)
    assert not [f for f in result.findings if f.code == "loose-slug"]
    # the same cut on the board still reports the loose piece
    import test_validate

    board_part = test_validate.make_part()
    board = validate([program(lines)], board_part, default_tools(), JobSettings())
    assert [f for f in board.findings if f.code == "loose-slug"]


# ----- board behaviour is unchanged ----------------------------------------


def test_same_program_under_board_settings_behaves_as_before(run, part):
    board_part = part.model_copy(update={"stock": (3.0, 2.5, 0.52)})
    result = run(clean_lines(), part_=board_part)
    assert "vise-jaws" not in [c.name for c in result.checks]
    assert not any(f.code == "vise-jaws" for f in result.findings)
    # a 3.0 x 2.5 x 0.52 block cut free without tabs still fails the tab check
    caught(result, "tabs")


def test_board_clean_program_is_unaffected(run):
    import test_validate

    board_part = test_validate.make_part()
    result = run(test_validate.clean_lines(), part_=board_part)
    assert result.findings == []
    assert [c.name for c in result.checks] == list(CHECK_NAMES)
    assert next(c for c in result.checks if c.name == "z-floor").detail.endswith("spoilboard limit.")
