"""The safety gate, proved by mutation: a clean program passes, every broken one is caught.

Block fixture, G54 frame: stock 3.0 x 2.5 x 0.52, part x 0.5..2.5, y 0.5..2.0, top Z-0.02,
bottom Z-0.52, a 1.0 x 0.7 x 0.25 deep pocket (corner radius 0.1875), a 1/8 through hole at
(0.7, 0.75) and a 1/4 through hole at (2.2, 1.25).
"""

from __future__ import annotations

import ast
import math
import re
import time
from pathlib import Path

import pytest

from haascam.models import Feature, JobSettings, Mesh, PartModel, Poly, Program
from haascam.tools import default_tools
from haascam.validate import validate
from haascam.validate.findings import CHECK_NAMES, MAX_PER_CODE

SPEC_CHECKS = [
    "safe-start", "units", "work-offset", "tool-length", "spindle-range", "spindle-on",
    "feed-range", "travel", "z-floor", "rapid-in-stock", "gouge", "leftover", "holder",
    "z-stack", "z-reach", "manual-change", "peck", "tabs", "end-block", "comments", "no-coolant",
]


def make_part(solid=None, stock=(3.0, 2.5, 0.52), features=None) -> PartModel:
    import cadquery as cq

    if solid is None:
        V = cq.Vector
        solid = cq.Solid.makeBox(2.0, 1.5, 0.5, V(0.5, 0.5, -0.52))
        pocket = cq.Workplane(obj=cq.Solid.makeBox(1.0, 0.7, 0.25, V(0.9, 0.9, -0.27)))
        solid = solid.cut(pocket.edges("|Z").fillet(0.1875).val())
        for x, y, diameter in ((0.7, 0.75, 0.125), (2.2, 1.25, 0.25)):
            solid = solid.cut(cq.Solid.makeCylinder(diameter / 2, 0.5, V(x, y, -0.52)))
    vertices, triangles = solid.tessellate(0.0005, 0.1)
    positions = [value for tri in triangles for index in tri for value in vertices[index].toTuple()]
    if features is None:
        outline = [(0.5, 0.5), (2.5, 0.5), (2.5, 2.0), (0.5, 2.0)]
        features = [Feature(id="C1", kind="contour", label="Outline", z_top=-0.02, z_bottom=-0.52,
                            depth=0.5, through=True, region=[Poly(outer=outline)])]
    return PartModel(
        filename="block.step", source_units="inch", metadata={}, solids=1,
        size=(2.0, 1.5, 0.5), stock=stock, volume=1.0, features=features,
        mesh=Mesh(positions=positions, normals=[], face_ranges=[], edges=[]), findings=[],
    )


# ----- the clean program, written out the way the post would ---------------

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
    lines = change(14, "1/4 FLAT END MILL", -0.15, 0.5, 10000)  # beside the stock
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
    lines += change(10, "1/4 DRILL", 2.2, 1.25, 5000)
    lines += ["G81 G98 Z-0.615 R0.1 F6.", "G80", "G00 Z0.25"]
    return lines


def pocket_ops(floor: float = -0.27) -> list[str]:
    lines = change(14, "1/4 FLAT END MILL", 1.0875, 1.15, 12000)
    lines += ["(POCKET)", "G00 Z0.1", "G01 Z-0.02 F10."]
    top = -0.02
    for z in ((floor - 0.02) / 2, floor):
        # ramp in: four legs back and forth, just under 3 degrees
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


def side(axis: str, start: float, end: float, z: float, tabbed: bool) -> list[str]:
    """One straight side of the outline, lifting over a tab at its middle."""
    if not tabbed or z >= -0.46:
        return [f"G01 {axis}{end:.4f}"]
    middle = (start + end) / 2
    sign = 1 if end > start else -1
    return [
        f"G01 {axis}{middle - 0.2 * sign:.4f}",
        "G01 Z-0.46",
        f"G01 {axis}{middle + 0.2 * sign:.4f}",
        f"G01 {axis}{middle + 0.7 * sign:.4f} Z{z:.4f} F10.",  # ramp off the tab
        f"G01 {axis}{end:.4f} F30.",
    ]


def contour_ops(tabbed: tuple[bool, ...] = (True, True, True, True)) -> list[str]:
    lines = ["(OUTLINE)", "G00 X-0.2 Y0.375", "G00 Z0.1"]
    for z in (-0.125, -0.25, -0.375, -0.5, -0.54):
        # down beside the stock, then into it from the side
        lines += [f"G01 Z{z:.4f} F10.", "G01 X0.5 F30."]
        lines += side("X", 0.5, 2.5, z, tabbed[0]) + ["G03 X2.625 Y0.5 I0. J0.125"]
        lines += side("Y", 0.5, 2.0, z, tabbed[1]) + ["G03 X2.5 Y2.125 I-0.125 J0."]
        lines += side("X", 2.5, 0.5, z, tabbed[2]) + ["G03 X0.375 Y2.0 I0. J-0.125"]
        lines += side("Y", 2.0, 0.5, z, tabbed[3]) + ["G03 X0.5 Y0.375 I0.125 J0.", "G01 X-0.2"]
    lines += ["G00 Z0.25"]
    return lines


def clean_lines(tabbed=(True, True, True, True), pocket: float = -0.27) -> list[str]:
    return HEADER + face_ops() + drill_ops() + pocket_ops(pocket) + contour_ops(tabbed) + FOOTER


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


# ----- mutation helpers ----------------------------------------------------


def at(lines: list[str], text: str, occurrence: int = 0) -> int:
    """Index of the n-th line containing text."""
    found = [i for i, line in enumerate(lines) if text in line]
    return found[occurrence]


def edited(lines, index, *new) -> list[str]:
    out = list(lines)
    out[index : index + 1] = new
    return out


def caught(result, code: str, line: int | None = None, severity: str = "error"):
    """Assert a finding with this code (and 1-based line) exists and its check failed."""
    matches = [f for f in result.findings if f.code == code and f.severity == severity]
    assert matches, f"no {severity} '{code}'; got {[(f.code, f.line, f.message) for f in result.findings]}"
    if line is not None:
        assert line in [f.line for f in matches], f"'{code}' at {[f.line for f in matches]}, expected {line}"
    check = next(c for c in result.checks if c.name == code)
    assert not check.passed
    if severity == "error":
        assert not result.ok
    return matches


# ----- the clean program ---------------------------------------------------


def test_clean_program_passes_every_check(run):
    result = run(clean_lines())
    assert result.findings == []
    assert result.ok
    assert [c.name for c in result.checks] == list(CHECK_NAMES)
    assert set(SPEC_CHECKS) <= {c.name for c in result.checks}
    assert all(c.passed and c.detail for c in result.checks)
    stats = result.stats
    assert stats["min_z"] == pytest.approx(-0.615)
    assert (stats["min_rpm"], stats["max_rpm"], stats["max_feed"]) == (5000, 12000, 40)
    assert stats["max_gouge"] == 0 and stats["max_leftover"] <= 0.005
    assert stats["cut_length"] > 50 and stats["rapid_length"] > 5 and stats["minutes"] > 1


def test_segments(run):
    lines = clean_lines()
    segments = run(lines).segments
    assert {s.kind for s in segments} == {"rapid", "feed", "plunge", "drill"}
    assert {s.tool for s in segments} == {4, 10, 14}
    drill = next(s for s in segments if s.kind == "drill")
    assert drill.line == at(lines, "G83") + 1 and drill.tool == 4
    for s in segments:
        assert len(s.points) % 3 == 0 and 6 <= len(s.points) <= 6003
        if s.kind == "feed":
            zs = s.points[2::3]
            # one Z level per segment, except for ramps
            assert max(zs) - min(zs) < 1e-6 or len(set(zs)) > 1


def test_crlf_and_emit_m06_off(run):
    lines = [line for line in clean_lines() if not re.match(r"T\d+ M06", line)]
    result = run(lines, emit_m06=False)
    assert result.ok and result.findings == []
    assert run([line + "\r" for line in clean_lines()]).ok


def test_metric_program_passes(run):
    def convert(line: str) -> str:
        if line.startswith(("(", "M00", "O")):
            return line
        line = re.sub(r"([XYZIJRQF])(-?\d*\.?\d+\.?)",
                      lambda m: f"{m[1]}{float(m[2]) * 25.4:.3f}", line)
        return line.replace("G20", "G21")

    lines = [convert(line) for line in clean_lines()]
    result = run(lines, output_units="mm")
    assert result.ok, [(f.code, f.line, f.message) for f in result.findings]
    assert result.stats["min_z"] == pytest.approx(-0.615, abs=1e-4)
    assert result.stats["max_feed"] == pytest.approx(40, abs=0.01)


def test_per_tool_files_share_the_stock(run):
    groups = [face_ops(), drill_ops()[:10], drill_ops()[10:], pocket_ops() + contour_ops()]
    programs = [program(HEADER + body + FOOTER, f"O0100{i}.nc", 1000 + i)
                for i, body in enumerate(groups, start=1)]
    result = run(programs)
    assert result.findings == []

    # a file that relies on the previous one (no safe start of its own) is rejected
    bare = ["%", "O01002"] + groups[1] + FOOTER
    result = run([programs[0], program(bare, "O01002.nc", 1002)])
    assert any(f.code == "safe-start" and f.program == "O01002.nc" for f in result.findings)
    assert not any(f.code == "work-offset" for f in result.findings)  # G54 is in the change block


def test_validator_does_not_import_cam():
    root = Path(__file__).resolve().parent.parent / "haascam" / "validate"
    for path in root.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [a.name for a in node.names]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            else:
                continue
            assert not any("cam" == n or n.startswith(("cam.", "haascam.cam")) for n in names), path


# ----- safe start, units, work offset --------------------------------------


@pytest.mark.parametrize("code", ["G17", "G40", "G49", "G80", "G90", "G54"])
def test_safe_start_word_missing(run, code):
    lines = clean_lines()
    start = at(lines, "G00 G90 G17")
    lines = edited(lines, start, lines[start].replace(f" {code}", ""))
    findings = caught(run(lines), "safe-start")
    assert code in findings[0].message
    assert findings[0].line == at(lines, "M05") + 1


def test_no_percent_no_program_number_bad_number(run):
    lines = clean_lines()
    caught(run(lines[1:]), "safe-start", 1)
    caught(run(edited(lines, 1)), "safe-start")
    caught(run(edited(lines, 1, "O09001")), "safe-start", 2)


def test_move_before_position_known(run):
    lines = clean_lines()
    lines.insert(at(lines, "G80 G54") + 1, "G00 X1. Y1.")
    caught(run(lines), "safe-start", at(lines, "G00 X1. Y1.") + 1)


def test_units_mismatch(run):
    lines = edited(clean_lines(), 3, "G21")
    caught(run(lines), "units", 4)
    caught(run(clean_lines(), output_units="mm"), "units", 4)


def test_units_missing_and_switched(run):
    caught(run(edited(clean_lines(), 3)), "units")
    lines = clean_lines()
    lines.insert(at(lines, "(POCKET)"), "G21")
    caught(run(lines), "units", at(lines, "G21") + 1)


def test_g54_removed(run):
    lines = [line.replace(" G54", "") for line in clean_lines()]
    result = run(lines)
    caught(result, "work-offset", at(lines, "X-0.1500 Y0.5000") + 1)
    caught(result, "safe-start")


# ----- tool length, tool change -------------------------------------------


def test_deleted_g43(run):
    lines = clean_lines()
    index = at(lines, "G43 H04")
    lines = edited(lines, index, "G00 Z0.25")
    caught(run(lines), "tool-length", index + 1)


def test_wrong_h(run):
    lines = clean_lines()
    index = at(lines, "G43 H04")
    result = run(edited(lines, index, "G43 H14 Z0.25"))
    findings = caught(result, "tool-length", index + 1)
    assert "H14" in findings[0].message and "T4" in findings[0].message


def test_g49_before_z_move_and_h_without_g43(run):
    lines = clean_lines()
    lines.insert(at(lines, "(POCKET)") + 1, "G49")
    caught(run(lines), "tool-length", at(lines, "(POCKET)") + 3)
    lines = clean_lines()
    index = at(lines, "G43 H04")
    caught(run(edited(lines, index, "H04 Z0.25")), "tool-length", index + 1)


def test_library_h_differs_from_t(run, tools):
    broken = [t.model_copy(update={"h": 44}) if t.t == 4 else t for t in tools]
    lines = clean_lines()
    findings = caught(run(lines, tools_=broken), "tool-length", at(lines, "T4 M06") + 1)
    assert "H44" in findings[0].message


def test_tool_not_in_library(run, tools):
    lines = clean_lines()
    caught(run(lines, tools_=[t for t in tools if t.t != 4]), "tool-length", at(lines, "T4 M06") + 1)


def test_no_m00(run):
    lines = clean_lines()
    index = at(lines, "M00 (INSTALL T4")
    lines = edited(lines, index)
    caught(run(lines), "manual-change", at(lines, "T4 M06") + 1)


@pytest.mark.parametrize("new", [
    "M00",                              # no comment
    "M00 (INSTALL T5 DRILL - SET H05)",  # wrong tool named
    "M00 (CHANGE THE TOOL)",             # does not say which
])
def test_bad_m00(run, new):
    lines = clean_lines()
    index = at(lines, "M00 (INSTALL T4")
    result = run(edited(lines, index, new))
    assert not result.ok
    matches = caught(result, "manual-change")
    assert {f.line for f in matches} & {index + 1, index + 2}


def test_tool_change_with_spindle_running_or_head_down(run):
    lines = clean_lines()
    first = at(lines, "M00 (INSTALL T4")  # preceded by M05, G53
    caught(run(edited(lines, first - 2)), "manual-change", first)
    caught(run(edited(lines, first - 1)), "manual-change", first)


def test_no_tool_change_block_at_all(run):
    lines = clean_lines()
    start = at(lines, "M00 (INSTALL T14")
    del lines[start : start + 2]
    caught(run(lines), "manual-change", at(lines, "X-0.1500 Y0.5000") + 1)


# ----- spindle and feed ----------------------------------------------------


@pytest.mark.parametrize("speed", ["S500", "S20000"])
def test_spindle_out_of_range(run, speed):
    lines = clean_lines()
    index = at(lines, "S8000 M03")
    findings = caught(run(edited(lines, index, f"{speed} M03")), "spindle-range", index + 1)
    assert speed in findings[0].message


def test_spindle_never_started(run):
    lines = clean_lines()
    index = at(lines, "S8000 M03")
    lines = edited(lines, index, "S8000")
    caught(run(lines), "spindle-on", at(lines, "G83") + 1)


def test_rapid_below_clearance_without_spindle(run):
    lines = clean_lines()
    index = at(lines, "S10000 M03")
    lines = edited(lines, index)
    caught(run(lines), "spindle-on", at(lines, "G00 Z0.1") + 1)


def test_spindle_stopped_in_the_cut(run):
    lines = clean_lines()
    index = at(lines, "G00 Z0.25")
    lines.insert(index, "M05")
    caught(run(lines), "spindle-on", index + 1)


def test_f200(run):
    lines = clean_lines()
    index = at(lines, "Y0.7000 F40.")
    caught(run(edited(lines, index, "G01 Y0.7000 F200.")), "feed-range", index + 1)
    caught(run(edited(lines, index, "G01 Y0.7000 F0.")), "feed-range", index + 1)


def test_f_missing(run):
    lines = clean_lines()
    index = at(lines, "G83")
    lines = edited(lines, index, lines[index].replace(" F4.", ""))
    caught(run(lines), "feed-range", index + 1)


# ----- travel and Z --------------------------------------------------------


def test_travel_x(run):
    lines = clean_lines()
    index = at(lines, "G00 Z0.25")
    lines.insert(index + 1, "G00 X7.")
    findings = caught(run(lines), "travel", index + 2)
    assert "6.00" in findings[0].message


def test_travel_z_too_high(run):
    lines = clean_lines()
    index = at(lines, "G00 Z0.25")
    caught(run(edited(lines, index, "G00 Z2.9")), "travel", index + 1)


def test_through_the_spoilboard(run):
    lines = clean_lines()
    index = at(lines, "G01 Z-0.5400")
    findings = caught(run(edited(lines, index, "G01 Z-0.8 F10.")), "z-floor", index + 1)
    assert "-0.8" in findings[0].message


def test_end_mill_may_not_use_drill_point_allowance(run):
    lines = clean_lines()
    index = at(lines, "G01 Z-0.5400")
    caught(run(edited(lines, index, "G01 Z-0.56 F10.")), "z-floor", index + 1)


def test_tall_fixture_z_stack(run):
    result = run(clean_lines(), fixture_height=2.2)
    findings = caught(result, "z-stack")
    assert any("T10" in f.message for f in findings)


def test_z_travel_span(run):
    lines = clean_lines()
    index = at(lines, "G00 Z0.25")
    lines.insert(index, "G00 Z2.6")
    findings = [f for f in run(lines).findings if f.code == "travel"]
    assert any("Z moves span" in f.message for f in findings)


def test_z_reach(run, tools):
    stub = [t.model_copy(update={"stickout": 0.1, "flute_length": 0.1}) if t.t == 14 else t for t in tools]
    lines = clean_lines()
    result = run(lines, tools_=stub, fixture_height=0.1, spoilboard_thickness=0.1)
    findings = caught(result, "z-reach")
    assert findings[0].line == at(lines, "G01 Z-0.5400") + 1


# ----- material: rapids, gouges, holder, leftover --------------------------


def test_rapid_through_stock(run):
    lines = clean_lines()
    index = at(lines, "(OUTLINE)")
    lines.insert(index + 1, "G00 X0.2 Y0.2")
    lines.insert(index + 2, "G00 Z-0.1")
    lines.insert(index + 3, "G00 X2.8")
    result = run(lines)
    caught(result, "rapid-in-stock", index + 3)
    caught(result, "rapid-in-stock", index + 4)


def test_rapid_diagonal_dogleg_is_judged_low(run):
    lines = clean_lines()
    index = at(lines, "(OUTLINE)")
    lines.insert(index + 1, "G00 X0.2 Y2.4 Z-0.05")
    caught(run(lines), "rapid-in-stock", index + 2)


def test_wall_gouge_0005(run):
    lines = clean_lines()
    index = at(lines, "G01 Y1.4125")  # right-hand pocket wall, first layer
    lines = list(lines)
    lines[index - 1] = "G03 X1.7800 Y1.0875 I0. J0.0675"
    lines[index] = "G01 Y1.4125"
    lines[index + 1] = "G03 X1.7125 Y1.4750 I-0.0675 J-0.0050"
    result = run(lines)
    findings = caught(result, "gouge", index + 1)
    assert result.stats["max_gouge"] == pytest.approx(0.005, abs=0.0006)
    assert any("sideways" in f.message and "0.005" in f.message for f in findings)


def test_outline_wall_gouge_0005(run):
    lines = clean_lines()
    lines = edited(lines, at(lines, "G00 X-0.2 Y0.375"), "G00 X-0.2 Y0.380")
    lines = [line.replace("X2.625 Y0.5 I0. J0.125", "X2.625 Y0.5 I0. J0.12") for line in lines]
    result = run(lines)
    caught(result, "gouge", at(lines, "G01 X2.5000") + 1)
    assert result.stats["max_gouge"] == pytest.approx(0.005, abs=0.0006)


def test_floor_001_too_deep(run):
    lines = clean_lines(pocket=-0.28)
    result = run(lines)
    findings = caught(result, "gouge", at(lines, "Z-0.2800") + 1)
    assert "0.0100" in findings[0].message
    assert result.stats["max_gouge"] == pytest.approx(0.01, abs=1e-4)


def test_holder_shank(run, tools):
    short = [t.model_copy(update={"flute_length": 0.08}) if t.t == 14 else t for t in tools]
    lines = clean_lines()
    findings = caught(run(lines, tools_=short), "holder")
    assert "shank" in findings[0].message


def test_repeated_positions_in_a_canned_cycle(run):
    lines = clean_lines()
    index = at(lines, "G83")
    lines.insert(index + 1, "X0.7 Y1.75")
    result = run(lines)
    drills = [s for s in result.segments if s.kind == "drill" and s.tool == 4]
    assert {(round(s.points[0], 3), round(s.points[1], 3)) for s in drills} == {(0.7, 0.75), (0.7, 1.75)}
    assert {s.line for s in drills} == {index + 1, index + 2}
    caught(result, "gouge", index + 2)  # there is no hole in the part at the second position


def test_collet_collision(run, tools):
    stub = [t.model_copy(update={"stickout": 0.2, "flute_length": 0.2}) if t.t == 14 else t for t in tools]
    body = change(14, "STUB", 0.2, 2.4, 9000) + ["G00 Z0.1", "G01 Z-0.45 F10.", "G00 Z0.25"]
    lines = HEADER + body + FOOTER
    findings = caught(run(lines, tools_=stub), "holder", at(lines, "Z-0.45") + 1)
    assert "shank" in findings[0].message or "collet nut" in findings[0].message

    # the shank fits the slot it cut (1/16 cutter, 1/8 shank): only the collet nut and shank care
    thin = [t.model_copy(update={"stickout": 0.3, "flute_length": 0.3}) if t.t == 12 else t for t in tools]
    body = change(12, "1/16", 0.2, 2.4, 9000) + ["G00 Z0.1"]
    body += [f"G01 Z{z} F10." for z in ("-0.1", "-0.2", "-0.29")] + ["G00 Z0.25"]
    assert not any(f.code == "holder" for f in run(HEADER + body + FOOTER, tools_=thin).findings)
    lines = HEADER + body[:-1] + ["G01 Z-0.35 F10.", "G00 Z0.25"] + FOOTER
    caught(run(lines, tools_=thin), "holder", at(lines, "Z-0.35") + 1)


def test_leftover(run):
    result = run(clean_lines(pocket=-0.22))
    findings = caught(result, "leftover", severity="warning")
    assert "0.050" in findings[0].message
    assert result.ok  # a warning, not an error
    assert result.stats["max_leftover"] == pytest.approx(0.05, abs=1e-3)


def test_unreachable_features_are_not_leftover(part, tools):
    hidden = Feature(id="X1", kind="unreachable", label="hidden", z_top=-0.2, z_bottom=-0.27,
                     depth=0.07, region=[Poly(outer=[(0.9, 0.9), (1.9, 0.9), (1.9, 1.6), (0.9, 1.6)])])
    lines = clean_lines(pocket=-0.22)
    plain = validate([program(lines)], part, tools, JobSettings())
    assert any(f.code == "leftover" for f in plain.findings)
    marked = part.model_copy(update={"features": part.features + [hidden]})
    result = validate([program(lines)], marked, tools, JobSettings())
    assert not any(f.code == "leftover" for f in result.findings)


# ----- pecking and drills --------------------------------------------------


def test_long_drill_without_pecking(run):
    lines = clean_lines()
    index = at(lines, "G83")
    findings = caught(run(edited(lines, index, "G81 G98 Z-0.5775 R0.1 F4.")), "peck", index + 1)
    assert "G83" in findings[0].message


def test_long_drill_as_g01_plunge(run):
    lines = clean_lines()
    index = at(lines, "G83")
    lines = edited(lines, index, "G01 Z-0.5775 F4.")
    caught(run(lines), "peck", index + 1)


def test_peck_too_large(run):
    lines = clean_lines()
    index = at(lines, "G83")
    caught(run(edited(lines, index, lines[index].replace("Q0.1", "Q0.3"))), "peck", index + 1)


def test_hole_deeper_than_the_flutes(run, tools):
    short = [t.model_copy(update={"flute_length": 0.4}) if t.t == 4 else t for t in tools]
    lines = clean_lines()
    caught(run(lines, tools_=short), "holder", at(lines, "G83") + 1)


def test_drill_moving_sideways(run):
    lines = clean_lines()
    index = at(lines, "G83")
    lines[index : index + 1] = ["G01 Z-0.1 F4.", "G01 X0.8 F4."]
    caught(run(lines), "drill-sidecut", index + 2)


# ----- tabs ----------------------------------------------------------------


def test_no_tabs(run):
    lines = clean_lines(tabbed=(False,) * 4)
    findings = caught(run(lines), "tabs")
    assert "0 holding tab" in findings[0].message
    result = run(lines, tabs=0)
    caught(result, "tabs", severity="warning")
    assert result.ok


def test_one_tab_is_not_enough_two_are(run):
    findings = caught(run(clean_lines(tabbed=(True, False, False, False))), "tabs")
    assert "1 holding tab" in findings[0].message
    assert run(clean_lines(tabbed=(True, False, True, False))).ok


def test_tabs_with_the_frame_milled_away(run):
    lines = clean_lines()
    ring = ["G00 X0.05 Y0.05", "G00 Z0.1", "G01 Z-0.54 F10.", "G01 X2.95 F30.", "Y2.45",
            "X0.05", "Y0.05", "G00 Z0.25"]
    index = at(lines, "(OUTLINE)")
    lines[index + 1 : index + 1] = ring
    caught(run(lines), "tabs")


def with_margin(part, margin: float):
    """The block with another stock margin: part, mesh and program moved together."""
    move = margin - 0.5
    positions = [v + move if i % 3 < 2 else v for i, v in enumerate(part.mesh.positions)]
    moved = part.model_copy(update={
        "stock": (2.0 + 2 * margin, 1.5 + 2 * margin, 0.52),
        "mesh": part.mesh.model_copy(update={"positions": positions}),
    })

    def shift(line: str) -> str:
        if line.startswith(("(", "M00", "O")):
            return line
        # moves beside the stock stay where they are relative to the stock edge
        return re.sub(r"([XY])(-?[0-9.]+)",
                      lambda m: m[0] if float(m[2]) < 0 else f"{m[1]}{float(m[2]) + move:.4f}", line)

    return moved, [shift(line) for line in clean_lines()]


def test_tabs_when_the_outline_cutter_uses_up_the_whole_margin(run, part):
    """Margin equal to the 1/4 in cutter: all four tabs are left, but they hold on to nothing."""
    tight, lines = with_margin(part, 0.25)
    result = run(lines, part_=tight)
    findings = caught(result, "tabs")
    assert "margin" in findings[0].message
    assert [f.code for f in result.findings] == ["tabs"]
    result = run(lines, part_=tight, tabs=0)
    caught(result, "tabs", severity="warning")
    assert result.ok


def rounded_outline(margin: float, corner: float = 0.6):
    """A 3.0 x 1.5 part with large round corners, one tab on each long side."""
    import cadquery as cq

    x1, y1 = margin + 3.0, margin + 1.5
    blank = cq.Solid.makeBox(3.0, 1.5, 0.5, cq.Vector(margin, margin, -0.52))
    solid = cq.Workplane(obj=blank).edges("|Z").fillet(corner).val()
    part = make_part(solid, stock=(x1 + margin, y1 + margin, 0.52), features=[])
    lo, radius = margin - 0.125, corner + 0.125
    left, bottom, right, top = margin + corner, margin + corner, x1 - corner, y1 - corner
    body = change(14, "1/4", -0.2, lo, 12000) + ["G00 Z0.1"]
    for z in (-0.125, -0.25, -0.375, -0.5, -0.54):
        body += [f"G01 Z{z:.4f} F10.", f"G01 X{left:.4f} F30."]
        body += side("X", left, right, z, True)
        body += [f"G03 X{x1 + 0.125:.4f} Y{bottom:.4f} I0. J{radius:.4f}"]
        body += side("Y", bottom, top, z, False)
        body += [f"G03 X{right:.4f} Y{y1 + 0.125:.4f} I-{radius:.4f} J0."]
        body += side("X", right, left, z, True)
        body += [f"G03 X{lo:.4f} Y{top:.4f} I0. J-{radius:.4f}"]
        body += side("Y", top, bottom, z, False)
        body += [f"G03 X{left:.4f} Y{lo:.4f} I{radius:.4f} J0.", "G01 X-0.2"]
    return part, HEADER + body + ["G00 Z0.25"] + FOOTER


def test_tabs_on_a_rounded_part_need_a_frame_beside_them(run):
    """Corner offcuts survive, but the frame is gone along every side that carries a tab."""
    part, lines = rounded_outline(0.25)
    findings = caught(run(lines, part_=part), "tabs")
    assert "margin" in findings[0].message
    part, lines = rounded_outline(0.35)
    result = run(lines, part_=part)
    assert not [f for f in result.findings if f.code == "tabs"], result.findings


def test_default_margin_leaves_a_frame_for_the_tabs(run, part):
    roomy, lines = with_margin(part, JobSettings().margin_xy)
    assert JobSettings().margin_xy == pytest.approx(0.35)
    result = run(lines, part_=roomy)
    assert result.findings == []


# ----- end block, comments, syntax -----------------------------------------


def test_missing_m30(run):
    lines = clean_lines()
    lines = edited(lines, at(lines, "M30"))
    caught(run(lines), "end-block")


def test_truncated_file(run):
    lines = clean_lines()
    cut = lines[: at(lines, "(OUTLINE)") + 8]
    cut[-1] = cut[-1][:3]
    result = run(cut)
    findings = caught(result, "end-block")
    assert findings[0].line == len(cut)


def test_end_block_variants(run):
    lines = clean_lines()
    end = at(lines, "M30")
    caught(run(lines[:-1]), "end-block", end + 1)  # no closing %
    caught(run(lines + ["G00 X1."]), "end-block", end + 3)  # text after M30
    caught(run(edited(lines, end - 1)), "end-block", end)  # no retract
    caught(run(edited(lines, end - 2)), "end-block")  # spindle left on
    lines.insert(at(lines, "(POCKET)"), "%")
    caught(run(lines), "end-block", at(lines, "(POCKET)"))


@pytest.mark.parametrize("comment", [
    "(OUTER (NESTED) TEXT)", "(lower case)", "(SEMI; COLON)", "(NOT CLOSED", "STRAY)",
    "(" + "A" * 61 + ")", "(DIAMÈTRE)",
])
def test_bad_comments(run, comment):
    lines = clean_lines()
    lines.insert(4, comment)
    caught(run(lines), "comments", 5)


@pytest.mark.parametrize("code", ["M08", "M88", "M07"])
def test_coolant(run, code):
    lines = clean_lines()
    lines.insert(at(lines, "(POCKET)"), code)
    caught(run(lines), "no-coolant", at(lines, code) + 1)


@pytest.mark.parametrize("bad", [
    "G41 D01", "G187 P1", "M98 P2000", "G91", "G28", "G55", "M01",
    "X1", "G01 X1. Y1. A90.", "G00 G01 X1.", "X1.2.3", "X 1.", "x1.", "G01 X1.; ",
    "/ M30", "#100=1", "G01 X[1.+2.]", "S9000.", "T-4", "M03 M05", "G53 G49 X0.",
    "G53 Z0.", "G01 X1. X2.", "G04 P1.", "G01 X999999999.",
])
def test_unsupported_or_malformed_is_an_error(run, bad):
    lines = clean_lines()
    index = at(lines, "(POCKET)")
    lines.insert(index, bad)
    result = run(lines)
    assert not result.ok
    assert any(f.line == index + 1 and f.severity == "error" for f in result.findings)


def test_x_without_decimal_point(run):
    lines = clean_lines()
    index = at(lines, "Y0.7000 F40.")
    findings = caught(run(edited(lines, index, "G01 Y1 F40.")), "syntax", index + 1)
    assert "decimal" in findings[0].message


def test_wrong_arc_centre(run):
    lines = clean_lines()
    index = at(lines, "G03 X1.7750 Y1.0875")
    findings = caught(run(edited(lines, index, "G03 X1.7750 Y1.0875 I0. J0.07")), "arc", index + 1)
    assert "0.0700" in findings[0].message


def test_arc_with_r_or_without_centre(run):
    lines = clean_lines()
    index = at(lines, "G03 X1.7750 Y1.0875")
    caught(run(edited(lines, index, "G03 X1.7750 Y1.0875 R0.0625")), "arc", index + 1)
    caught(run(edited(lines, index, "G03 X1.7750 Y1.0875")), "arc", index + 1)


def test_empty_and_nothing(run, part, tools):
    for lines in ([""], ["%", "%"]):
        result = run(lines)
        caught(result, "program-content")
        caught(result, "end-block")
    result = validate([], part, tools, JobSettings())
    assert not result.ok and result.findings[0].code == "program-content"


def test_part_without_mesh_fails_closed(run, part):
    hollow = part.model_copy(update={"mesh": Mesh(positions=[], normals=[], face_ranges=[], edges=[])})
    caught(run(clean_lines(), part_=hollow), "gouge")


def test_findings_are_capped(run):
    lines = clean_lines()
    lines[5:5] = ["M08"] * 40
    findings = [f for f in run(lines).findings if f.code == "no-coolant"]
    assert len(findings) == MAX_PER_CODE + 1
    assert findings[-1].line is None and "30 more" in findings[-1].message


# ----- operation labels ----------------------------------------------------


def labelled(lines: list[str]) -> list[str]:
    for marker, comment in (("(FACE)", "(OP10 FACE F1)"), ("(POCKET)", "(OP40 POCKET P1)"),
                            ("(OUTLINE)", "(OP50 CONTOUR C1, H2)")):
        lines = edited(lines, at(lines, marker), comment)
    return lines


def test_findings_carry_the_operation_label(run):
    lines = labelled(clean_lines(pocket=-0.28))
    lines.insert(at(lines, "(OP50") + 1, "M08")
    findings = run(lines).findings
    floor = [f for f in findings if f.code == "gouge"]
    assert floor and all((f.op_id, f.feature_id) == ("OP40", "P1") for f in floor if f.line)
    coolant = next(f for f in findings if f.code == "no-coolant")
    assert (coolant.op_id, coolant.feature_id) == ("OP50", None)  # two ids: no single feature


def test_label_ends_at_a_tool_change(run):
    lines = labelled(clean_lines())
    # the drills follow the facing tool change and have no label of their own
    index = at(lines, "G83")
    finding = next(f for f in run(edited(lines, index, "G81 G98 Z-0.5775 R0.1 F4.")).findings
                   if f.code == "peck")
    assert finding.op_id is None and finding.feature_id is None
    # before the first label there is none either
    finding = next(f for f in run(["%", "O01001", "M08"] + lines[2:]).findings if f.code == "no-coolant")
    assert finding.op_id is None


def test_label_that_heads_its_own_tool_change_block(run):
    lines = clean_lines(pocket=-0.28)
    start = at(lines, "M00 (INSTALL T14", 1) - 2  # the pocket's M05, G53, M00, M06
    lines.insert(start, "(OP40 POCKET P1)")
    findings = [f for f in run(lines).findings if f.code == "gouge" and f.line]
    assert findings and all((f.op_id, f.feature_id) == ("OP40", "P1") for f in findings)


@pytest.mark.parametrize("comment", ["(OP)", "(OPEN THE DOOR)", "(OP40)", "(OP40 POCKET)", "()", "(P1 OP40)"])
def test_odd_or_missing_labels_are_harmless(run, comment):
    lines = clean_lines()
    lines = edited(lines, at(lines, "(POCKET)"), comment)
    result = run(lines)
    assert result.ok and result.findings == []


def test_labels_never_change_a_verdict(run):
    broken = clean_lines(pocket=-0.28)
    named = edited(broken, at(broken, "(POCKET)"), "(OP40 POCKET P1)")
    plain, labelled = run(broken), run(named)
    strip = [(f.severity, f.code, f.line, f.message) for f in plain.findings]
    assert strip == [(f.severity, f.code, f.line, f.message) for f in labelled.findings]
    assert plain.checks == labelled.checks and plain.stats == labelled.stats


# ----- step-down, plunging, loose pieces -----------------------------------


def probe(run, body, t=14, x=0.2, y=0.2, **kwargs):
    """A short program in the stock margin (stock top Z0, nothing of the part there)."""
    lines = HEADER + change(t, "TOOL", x, y, 12000) + ["G00 Z0.1"] + body + ["G00 Z0.25"] + FOOTER
    return lines, run(lines, **kwargs)


def codes(result, severity: str = "error") -> set[str]:
    return {f.code for f in result.findings if f.severity == severity}


def ramp(z: float, x: float = 2.6) -> list[str]:
    """Down to the stock top in air, then along a ramp to depth z and level back."""
    return ["G01 Z0. F10.", f"G01 X{x} Z{z:.4f} F20.", "G01 X0.2"]


def test_stepdown(run):
    lines, result = probe(run, ramp(-0.127))  # cap 0.125 for a 1/4 flat in acetal, 0.003 slack
    assert "stepdown" not in codes(result)
    lines, result = probe(run, ramp(-0.131))
    findings = caught(result, "stepdown", at(lines, "Z-0.1310") + 1)
    assert "0.131" in findings[0].message and "0.125" in findings[0].message
    _, result = probe(run, ramp(-0.25), material="wax")  # wax may take 1.0 x D
    assert "stepdown" not in codes(result)


def test_stepdown_is_per_pass_and_worst_comes_first(run):
    deeper = ramp(-0.12) + ["G01 X2.6 Z-0.24", "G01 X0.2"]
    _, result = probe(run, deeper)  # two passes of 0.12: fine although 0.24 deep
    assert "stepdown" not in codes(result)
    worst = ramp(-0.2) + ["G00 Z0.25", "G00 X0.2 Y2.3", "G00 Z0.1"] + ramp(-0.3)
    lines, result = probe(run, worst)
    assert caught(result, "stepdown")[0].line == at(lines, "Z-0.3000") + 1


def test_stepdown_single_pass_pocket(run):
    lines = clean_lines()
    start = at(lines, "(POCKET)")
    stop = at(lines, "(OUTLINE)")
    single = [line for line in lines[start:stop] if not re.search(r"Z-0\.(0[3-9]|1)", line)]
    lines[start:stop] = [line.replace("Z-0.2075", "Z-0.2700") for line in single]
    result = run(lines)
    assert "stepdown" in codes(result) and "gouge" not in codes(result)


@pytest.mark.parametrize("move, bad", [
    ("G01 Z-0.05 F10.", True),             # straight down into stock
    ("G01 X0.4 Z-0.1 F10.", True),         # 27 degrees
    ("G01 X0.74 Z-0.1 F10.", True),        # 10.5 degrees
    ("G01 X0.80 Z-0.1 F10.", False),       # 9.5 degrees
    ("G01 X2.2 Z-0.1 F10.", False),        # 3 degrees
    ("G81 G98 Z-0.05 R0.1 F10.", True),    # a canned cycle with an end mill
])
def test_plunge_angle(run, move, bad):
    body = ["G01 Z0. F10.", move] if "G81" not in move else [move, "G80"]
    lines, result = probe(run, body)
    if bad:
        caught(result, "plunge", at(lines, move) + 1)
    else:
        assert "plunge" not in codes(result)


def test_plunge_through_air_or_cleared_stock_is_fine(run):
    _, result = probe(run, ["G01 Z-0.1 F10.", "G01 X0.3 F20."], x=-0.15)  # beside the stock
    assert "plunge" not in codes(result)
    body = ramp(-0.1, 1.5) + ["G00 Z0.25", "G00 X0.6", "G00 Z0.1", "G01 Z-0.1 F10."]
    _, result = probe(run, body)  # back down inside the slot just cut
    assert "plunge" not in codes(result)
    lines, result = probe(run, body[:-1] + ["G01 Z-0.12 F10."])
    caught(result, "plunge", at(lines, "Z-0.12") + 1)


def test_helix_entry_is_not_a_plunge(run):
    body = ["G01 Z0. F10."] + [f"G03 X0.2 Y0.2 Z{-0.02 * k:.4f} I0.07 J0. F20." for k in range(1, 6)]
    _, result = probe(run, body + ["G03 X0.2 Y0.2 I0.07 J0."])
    assert not codes(result) & {"plunge", "stepdown"}


def test_ball_may_descend_steeply_with_a_small_bite(run):
    _, result = probe(run, ["G01 Z-0.06 F8."], t=17)  # 0.25 x 1/4 = 0.0625
    assert "plunge" not in codes(result) and "plunge" not in codes(result, "warning")
    lines, result = probe(run, ["G01 Z-0.08 F8."], t=17)
    caught(result, "plunge", at(lines, "Z-0.08") + 1)


def test_fast_descent_is_a_warning(run, tools):
    plunge = next(t for t in tools if t.t == 17).cutting["acetal"].plunge
    lines, result = probe(run, [f"G01 Z-0.06 F{plunge * 1.2:.1f}"], t=17)
    assert "plunge" not in codes(result, "warning")
    lines, result = probe(run, [f"G01 Z-0.06 F{plunge * 1.5:.1f}"], t=17)
    findings = caught(result, "plunge", at(lines, "Z-0.06") + 1, severity="warning")
    assert "plunge" not in codes(result) and f"{plunge:.1f}" in findings[0].message


def channel(z: float, closed: bool = True) -> list[str]:
    """A square ring milled in the margin with a 1/16 cutter."""
    path = ["G01 X0.4 F20.", "Y0.4", "X0.1", "Y0.1" if closed else "Y0.3"]
    return [f"G01 Z{z} F10."] + path


def test_loose_slug(run):
    _, result = probe(run, channel(-0.54), t=12, x=0.1, y=0.1)
    findings = caught(result, "loose-slug", severity="warning")
    assert len(findings) == 1
    assert "X0.250 Y0.250" in findings[0].message and "0.240 x 0.240" in findings[0].message
    for body in (channel(-0.4), channel(-0.54, closed=False)):  # not through, or still joined
        _, result = probe(run, body, t=12, x=0.1, y=0.1)
        assert not [f for f in result.findings if f.code == "loose-slug"]


@pytest.mark.parametrize("hole, radius, slug", [(0.5, 0.1875, True), (0.24, 0.0575, False)])
def test_core_left_in_a_through_hole(run, hole, radius, slug):
    import cadquery as cq

    V = cq.Vector
    solid = cq.Solid.makeBox(2.0, 1.5, 0.5, V(0.5, 0.5, -0.52))
    part = make_part(solid.cut(cq.Solid.makeCylinder(hole / 2, 0.5, V(1.5, 1.25, -0.52))), features=[])
    start = 1.5 + radius
    body = ["G01 Z0. F10."]
    body += [f"G03 X{start:.4f} Y1.25 Z{max(-0.05 * k, -0.54):.4f} I-{radius} J0. F20." for k in range(1, 12)]
    body += [f"G03 X{start:.4f} Y1.25 I-{radius} J0."]
    _, result = probe(run, body, t=13, x=start, y=1.25, part_=part)
    assert bool([f for f in result.findings if f.code == "loose-slug"]) is slug
    assert not codes(result)


# ----- outside the stock ---------------------------------------------------


def test_mirrored_program(run):
    """Every X sign flipped: it works beside the stock and does not make the part."""
    lines = [line if line.startswith(("(", "M00")) else
             re.sub(r"X(-?)", lambda m: "X" if m[1] else "X-", line) for line in clean_lines()]
    result = run(lines)
    caught(result, "outside-stock")
    findings = caught(result, "leftover")
    assert any("does not make the part" in f.message for f in findings)


def test_program_shifted_an_inch(run):
    lines = [line if line.startswith(("(", "M00")) else
             re.sub(r"X(-?[0-9.]+)", lambda m: f"X{float(m[1]) + 1.0:.4f}", line) for line in clean_lines()]
    result = run(lines)
    findings = caught(result, "outside-stock")
    assert findings[0].line and "limit 0.350" in findings[0].message


def test_single_detour_beside_the_stock(run):
    lines = clean_lines()
    index = at(lines, "(OUTLINE)") + 1
    lines.insert(index + 1, "G00 Z0.25")
    lines[index + 2 : index + 2] = ["G00 X-0.625 Y1.25", "G00 Z0.1", "G01 Z-0.125 F10.", "G00 Z0.25",
                                    "G00 X-0.2 Y0.375"]
    result = run(lines)
    findings = caught(result, "outside-stock", lines.index("G01 Z-0.125 F10.", index) + 1)
    assert {f.code for f in result.findings} == {"outside-stock"}  # travel does not see it
    assert "0.750" in findings[0].message


@pytest.mark.parametrize("x, z, bad", [
    (-0.175, -0.05, False),  # radius 0.125 + 0.05: the normal lead-in
    (-0.22, -0.05, False),
    (-0.23, -0.05, True),    # edge 0.355 beyond, limit 0.35
    (-0.6, 0.2, True),       # in the air but below the clearance plane
    (-0.6, 0.25, False),     # at the clearance plane
])
def test_how_far_beside_the_stock(run, x, z, bad):
    lines = HEADER + change(14, "TOOL", x, 0.2, 9000) + [f"G00 Z{z}", "G00 Z0.25"] + FOOTER
    found = [f for f in run(lines).findings if f.code == "outside-stock"]
    assert bool(found) is bad, found


def test_only_the_low_part_of_a_ramp_counts(run):
    lines = HEADER + change(14, "TOOL", -0.6, 0.2, 9000)
    lines += ["G00 Z0.9", "G01 X0.2 Z0. F20.", "G00 Z0.4"] + FOOTER  # below clearance only near the stock
    assert not [f for f in run(lines).findings if f.code == "outside-stock"]


# ----- the part is actually made -------------------------------------------


def without_ops(*markers: str) -> list[str]:
    ops = {"face": face_ops(), "drill": drill_ops(), "pocket": pocket_ops(), "outline": contour_ops()}
    return HEADER + [line for name, block in ops.items() if name not in markers for line in block] + FOOTER


def test_missing_pocket_means_the_part_is_not_made(run):
    result = run(without_ops("pocket"))
    findings = caught(result, "leftover")
    assert any("does not make the part" in f.message for f in findings)


def test_missing_holes_are_only_a_warning(run):
    result = run(without_ops("drill"))  # a small share of the features
    assert result.ok
    caught(result, "leftover", severity="warning")


def test_parts_beyond_travel_are_not_held_to_it(run, part):
    wide = part.model_copy(update={"size": (11.2, 1.5, 0.5)})
    result = run(without_ops("pocket"), part_=wide)
    assert not any(f.code == "leftover" and f.severity == "error" for f in result.findings)


def test_outline_not_cut(run):
    result = run(without_ops("outline"))
    assert result.ok
    findings = caught(result, "outline-not-cut", severity="warning")
    assert "stays attached" in findings[0].message and "0%" in findings[0].message
    assert not any(f.code == "tabs" for f in result.findings)
    assert next(c for c in result.checks if c.name == "tabs").passed


def test_outline_with_a_skin_left_is_not_cut(run):
    lines = [line.replace("Z-0.5400", "Z-0.5000") for line in clean_lines()]  # 0.02 skin
    caught(run(lines), "outline-not-cut", severity="warning")


def test_part_that_fills_the_stock_needs_no_outline(run, part):
    flush, _ = with_margin(part, 0.0)
    lines = HEADER + change(14, "TOOL", 1.0, 0.75, 9000) + FOOTER
    assert not any(f.code == "outline-not-cut" for f in run(lines, part_=flush).findings)


# ----- descents split into small steps -------------------------------------


def steps(total: float, step: float) -> list[str]:
    count = round(total / step)
    return ["G01 Z0. F10."] + [f"G01 Z{-step * k:.4f}" for k in range(1, count + 1)]


@pytest.mark.parametrize("step", [0.003, 0.001, 0.0001])
def test_plunge_split_into_tiny_moves(run, step):
    _, result = probe(run, steps(0.3, step))
    assert {"plunge", "stepdown"} <= codes(result)


def test_split_plunge_with_retracts_and_jiggles(run):
    body = ["G01 Z0. F10."]
    for k in range(1, 101):
        body += ["G00 Z0.1", f"G00 Z{-0.003 * (k - 1) + 0.002:.4f}", f"G01 Z{-0.003 * k:.4f}"]
    _, result = probe(run, body)
    assert {"plunge", "stepdown"} <= codes(result)
    body = ["G01 Z0. F10."]
    for k in range(1, 101):
        body += [f"G01 Z{-0.003 * k:.4f}", f"X{0.2 + 0.002 * (k % 2):.4f}"]
    _, result = probe(run, body)
    assert {"plunge", "stepdown"} <= codes(result)


@pytest.mark.parametrize("orbit", [0.02, 0.07, 0.12])
def test_deep_helix_stays_clean(run, orbit):
    """Down to 0.5 at 3 degrees, including circles far shorter than the tool diameter."""
    drop = 2 * math.pi * orbit * math.tan(math.radians(3))
    body, z = ["G01 Z0. F10."], 0.0
    while z > -0.5:
        z = max(-0.5, z - drop)
        body.append(f"G03 X0.4 Y0.4 Z{z:.4f} I-{orbit} J0. F20.")
    body.append(f"G03 X0.4 Y0.4 I-{orbit} J0.")
    _, result = probe(run, body, x=0.4, y=0.4)
    assert not codes(result) & {"plunge", "stepdown"}, result.findings[:3]


def test_level_pass_followed_by_a_ramp_stays_clean(run):
    """The cells just cut at the full cap get a little deeper right away: not one deep pass."""
    body = ramp(-0.125, 1.6)[:-1] + ["G01 X0.2 Z-0.125", "G01 X2.6", "G01 X1.4 Z-0.187", "G01 X2.6 Z-0.25",
                                     "G01 X0.2"]
    _, result = probe(run, body)
    assert not codes(result) & {"plunge", "stepdown"}, result.findings[:3]


def test_zigzag_ramp_stays_clean(run):
    body = ["G01 Z0. F10."]
    for k in range(1, 41):
        body.append(f"G01 X{0.5 if k % 2 else 0.2} Z{-0.012 * k:.4f} F20.")
    body += ["G01 X0.5", "G01 X0.2"]
    _, result = probe(run, body)
    assert not codes(result) & {"plunge", "stepdown"}, result.findings[:3]


# ----- slivers against an older wall ---------------------------------------


def stepped_slot(y: float) -> list[str]:
    """A 0.4 deep slot along X at this Y, made with four legal 0.1 passes."""
    body = ["G01 Z0. F10."]
    for k in range(1, 5):
        body += [f"G01 X1.6 Y{y} Z{-0.1 * k:.4f} F20.", f"G01 X0.2 Y{y}"]  # ramp out, level back
    return body + ["G01 X1.6"]


def full_depth_beside(run, y: float, width: float):
    """One pass at full depth, offset from the finished slot so it shaves `width` off a wall."""
    body = stepped_slot(y) + [f"G01 Y{y + width:.4f}", "G01 X0.2"]
    return probe(run, body, y=y)[1]


@pytest.mark.parametrize("y", [0.2, 0.2013, 0.2031, 0.2047, 0.2062, 0.2085])  # any grid alignment
def test_full_depth_sliver_on_a_wall(run, y):
    for width in (0.005, 0.006):
        for sign in (1, -1):
            result = full_depth_beside(run, y, sign * width)
            findings = caught(result, "stepdown")
            assert "0.400" in findings[0].message
    for width in (0.001, -0.001, 0.0002):  # chord and rounding noise
        assert not codes(full_depth_beside(run, y, width)) & {"stepdown", "plunge"}


def test_sliver_along_y_and_on_a_slant(run):
    def turned(body: list[str], angle: float) -> list[str]:
        cos, sin = math.cos(angle), math.sin(angle)
        out, x, y = [], 0.0, 0.0
        for line in body:
            words = dict((k, float(v)) for k, v in re.findall(r"([XY])(-?[0-9.]+)", line))
            if words:
                x, y = words.get("X", x), words.get("Y", y)
                rest = re.sub(r" ?[XY]-?[0-9.]+", "", line)
                line = f"{rest} X{0.3 + x * cos - y * sin:.4f} Y{0.3 + x * sin + y * cos:.4f}"
                line = line if line.startswith("G") else "G01 " + line.strip()
            out.append(line)
        return out

    for degrees in (90, 37):
        for width, bad in ((0.006, True), (0.001, False)):
            body = ["G01 Z0. F10."]
            for k in range(1, 5):
                body += [f"G01 X1.2 Y0. Z{-0.1 * k:.4f} F20.", "G01 X0. Y0."]
            body += ["G01 X1.2 Y0.", f"G01 X1.2 Y{width:.4f}", f"G01 X0. Y{width:.4f}"]
            body = turned(body, math.radians(degrees))
            _, result = probe(run, body, x=0.3, y=0.3)
            assert ("stepdown" in codes(result)) is bad, (degrees, width, result.findings[:3])


def test_full_depth_slot_is_still_an_error(run):
    lines, result = probe(run, ["G01 Z0. F10.", "G01 X1.6 Z-0.4 F20.", "G01 X0.2"])
    findings = caught(result, "stepdown", at(lines, "Z-0.4") + 1)
    assert "0.400" in findings[0].message


def test_chord_noise_on_a_round_wall_is_not_a_step(run):
    """Levels drawn with slightly different radii (rounding) leave no measurable wall."""
    body = ["G00 X1.3 Y1.25", "G01 Z0. F10."]
    for k in range(1, 5):
        body.append(f"G03 X1.3 Y1.25 Z{-0.1 * k:.4f} I-0.3 J0. F20.")
    body.append("G03 X1.3 Y1.25 I-0.3 J0.")
    body += ["G01 X1.3004", "G03 X1.3004 Y1.25 I-0.3004 J0."]
    _, result = probe(run, body, x=1.3, y=1.25)
    assert "stepdown" not in codes(result)


# ----- speed ---------------------------------------------------------------


def test_100k_moves_under_20_seconds(part, tools):
    """Many short facing moves with a 1/32 cutter in the job too (finest grid)."""
    body = change(12, "1/16 FLAT END MILL", 0.2, 0.2, 12000) + ["G00 Z0.1", "G01 Z-0.02 F20."]
    passes, per_pass = 100, 1000
    for k in range(passes):
        y = 0.2 + k * 0.021
        body.append(f"G01 Y{y:.4f} F60.")
        xs = range(1, per_pass + 1) if k % 2 == 0 else range(per_pass - 1, -1, -1)
        body += [f"X{0.2 + i * 0.0026:.4f}" for i in xs]
    lines = HEADER + body + ["G00 Z0.25"] + FOOTER
    fine = [t.model_copy(update={"diameter": 0.03125}) if t.t == 12 else t for t in tools]
    start = time.perf_counter()
    result = validate([program(lines)], part, fine, JobSettings())
    seconds = time.perf_counter() - start
    print(f"\n{passes * per_pass} moves validated in {seconds:.1f} s")
    assert result.stats["cut_length"] > 250
    assert seconds < 20


# ----- no false alarms on curved and sloped geometry ------------------------


def test_helical_bore_and_round_boss_tangent_paths(run):
    """A helix tangent to a hole and arcs tangent to a boss and a ring wall are clean."""
    import cadquery as cq

    V = cq.Vector
    solid = cq.Solid.makeBox(2.0, 1.5, 0.5, V(0.5, 0.5, -0.52))
    ring = cq.Solid.makeCylinder(0.55, 0.2, V(1.5, 1.25, -0.22))
    ring = ring.cut(cq.Solid.makeCylinder(0.2, 0.2, V(1.5, 1.25, -0.22)))
    solid = solid.cut(ring).cut(cq.Solid.makeCylinder(0.12, 0.5, V(0.75, 0.75, -0.52)))
    part = make_part(solid, features=[])
    body = change(13, "1/8", 0.8075, 0.75, 12000) + ["G00 Z0.1", "G01 Z0. F10."]
    for k in range(1, 11):
        body.append(f"G03 X0.8075 Y0.75 Z{-0.05 * k:.4f} I-0.0575 J0. F20.")
    body += ["G03 X0.8075 Y0.75 I-0.0575 J0.", "G01 X0.75 Y0.75", "G00 Z0.25",
             "G00 X1.7625 Y1.25", "G00 Z0.1", "G01 Z0. F10."]
    for z in (-0.05, -0.1, -0.15, -0.2, -0.22):
        body.append(f"G03 X1.7625 Y1.25 Z{z} I-0.2625 J0. F20.")
        body.append("G03 X1.7625 Y1.25 I-0.2625 J0.")
        for radius in (0.33, 0.40, 0.4875):
            body += [f"G01 X{1.5 + radius:.4f}", f"G03 X{1.5 + radius:.4f} Y1.25 I-{radius:.4f} J0."]
        body.append("G01 X1.7625")
    lines = HEADER + body + ["G00 Z0.25"] + FOOTER
    result = run(lines, part_=part)
    assert not [f for f in result.findings if f.severity == "error"], result.findings

    bigger = [line.replace("I-0.4875", "I-0.4925").replace("X1.9875", "X1.9925") for line in lines]
    result = run(bigger, part_=part)
    caught(result, "gouge", at(bigger, "I-0.4925") + 1)


def test_chamfer_mill_tangent_to_a_chamfer(run):
    import cadquery as cq

    block = cq.Solid.makeBox(2.0, 1.5, 0.5, cq.Vector(0.5, 0.5, -0.52))
    part = make_part(cq.Workplane(obj=block).faces(">Z").edges().chamfer(0.05).val(), features=[])

    def lines(z: float) -> list[str]:
        off = 0.01 + (-0.07 - (-0.1))  # flank radius at the lower chamfer edge, for tip Z-0.1
        body = change(18, "CHAMFER", 0.5 - off, 0.5 - off, 12000)
        body += ["G00 Z0.1", f"G01 Z{z} F10.", f"G01 X{2.5 + off:.4f} F20.", f"Y{2.0 + off:.4f}",
                 f"X{0.5 - off:.4f}", f"Y{0.5 - off:.4f}"]
        return HEADER + body + ["G00 Z0.25"] + FOOTER

    result = run(lines(-0.1), part_=part)
    assert not [f for f in result.findings if f.severity == "error"], result.findings
    deeper = lines(-0.106)
    caught(run(deeper, part_=part), "gouge", at(deeper, "G01 X2.5") + 1)


@pytest.mark.parametrize("lowered", [0.0, 0.008])
def test_ball_surfacing_on_a_slope(run, lowered):
    """Ball raster following a 30 degree ramp face exactly, then the same path 0.008 too low."""
    import cadquery as cq

    rise = 0.3
    run_length = rise / math.tan(math.radians(30))
    V = cq.Vector
    points = [V(0.5, 0.5, -0.52), V(2.5, 0.5, -0.52), V(2.5, 0.5, -0.02),
              V(0.5 + run_length, 0.5, -0.02), V(0.5, 0.5, -0.02 - rise)]
    face = cq.Face.makeFromWires(cq.Wire.makePolygon(points, close=True))
    part = make_part(cq.Solid.extrudeLinear(face, V(0, 1.5, 0)), features=[])
    r = 0.125
    slope = math.tan(math.radians(30))
    normal = math.radians(30)

    def tip(x: float) -> float:
        """Tip height of a ball resting on the ramp (before it reaches the flat top)."""
        return -0.02 - rise + (x - 0.5) * slope + r / math.cos(normal) - r

    body = change(17, "BALL", 0.45, 0.6, 12000) + ["G00 Z0.1", f"G01 Z{tip(0.45) - lowered:.4f} F10."]
    end = 0.5 + run_length - 0.1
    for k, y in enumerate((0.6, 0.65, 0.7)):
        a, b = (0.45, end) if k % 2 == 0 else (end, 0.45)
        body += [f"G01 X{a:.4f} Y{y:.4f} F30.", f"X{b:.4f} Z{tip(b) - lowered + 0.0001:.4f}"]
        body[-2] += f" Z{tip(a) - lowered + 0.0001:.4f}"
    lines = HEADER + body + ["G00 Z0.25"] + FOOTER
    result = run(lines, part_=part)
    gouges = [f for f in result.findings if f.code == "gouge"]
    if lowered:
        assert gouges and result.stats["max_gouge"] >= 0.0045
    else:
        assert not gouges, gouges
