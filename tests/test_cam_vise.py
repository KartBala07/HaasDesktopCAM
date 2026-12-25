"""Vise workholding tests: jaw-top safety, no tabs, second setup, board unchanged."""

from __future__ import annotations

import re

import pytest

from haascam import machine
from haascam.cam import baseline_plan, generate, sanitize_plan, setup_sheet
from haascam.cam.common import Refusal
from haascam.cam.geom import context
from haascam.cam.holes import check_depth
from haascam.geometry import load_part_inprocess
from haascam.models import JobSettings
from haascam.samples import SAMPLES, sample_path
from haascam.tools import default_tools

TA, MARGIN = 0.02, 0.35
BOARD = JobSettings(margin_xy=MARGIN, top_allowance=TA)
VISE = JobSettings(workholding="vise", margin_xy=0.10, top_allowance=TA, fixture_height=0.5,
                   grip_depth=0.2, tabs=4)
TAB_CODES = {"tabs-reduced", "tabs-frame-in-pieces", "tabs-no-frame", "no-tabs", "contour-breaks-out"}


def vise_part(name: str, settings: JobSettings = VISE):
    """Load a sample and give it a vise stock (grip depth plus jaw gap under the part)."""
    part = load_part_inprocess(sample_path(name), settings)
    sx = round(part.size[0] + 2 * settings.margin_xy, 6)
    sy = round(part.size[1] + 2 * settings.margin_xy, 6)
    sz = round(settings.top_allowance + part.size[2] + settings.grip_depth + machine.VISE_JAW_GAP, 6)
    return part.model_copy(update={"stock": (sx, sy, sz)})


def jaw_top(part, settings: JobSettings) -> float:
    return -part.stock[2] + settings.grip_depth


def part_bottom(part, settings: JobSettings) -> float:
    return -(settings.top_allowance + part.size[2])


def z_words(text: str) -> list[float]:
    """Every Z coordinate in the program, ignoring comments."""
    found = []
    for raw in text.splitlines():
        line = re.sub(r"\(.*?\)", "", raw)
        found += [float(v) for v in re.findall(r"Z(-?\d*\.?\d+)", line)]
    return found


def test_defaults_stay_board_and_vise_geometry():
    s = JobSettings()
    assert s.workholding == "board" and s.grip_depth == 0.2
    assert machine.VISE_JAW_GAP == 0.10
    assert machine.MIN_MARGIN == {"board": 0.35, "vise": 0.10}
    assert machine.MIN_TOP_ALLOWANCE == 0.02
    assert machine.WORKHOLDING_DEFAULTS["board"]["tabs"] == 4
    assert machine.WORKHOLDING_DEFAULTS["vise"]["tabs"] == 0
    # fixture_height >= spoilboard_thickness only applies to the board
    with pytest.raises(ValueError, match="spoilboard"):
        JobSettings(workholding="board", fixture_height=0.1, spoilboard_thickness=0.25)
    ok = JobSettings(workholding="vise", fixture_height=0.1, spoilboard_thickness=0.25)
    assert ok.workholding == "vise"


@pytest.mark.parametrize("name", [s["name"] for s in SAMPLES])
def test_sample_in_vise_never_goes_below_jaw_top(name):
    settings = VISE
    part = vise_part(name, settings)
    tools = default_tools()
    plan = baseline_plan(part, tools, settings)
    if not plan.operations:
        assert plan.unmachined
        return
    limit = jaw_top(part, settings)
    # the stock really is part bottom - VISE_JAW_GAP at the jaw top
    assert limit == pytest.approx(part_bottom(part, settings) - machine.VISE_JAW_GAP, abs=2e-5)
    combined = generate(part, plan, tools, settings)
    split = generate(part, plan, tools, settings, "per_tool")
    assert combined
    for program in combined + split:
        low = min(z_words(program.text))
        assert low >= limit - 6e-4, f"{name} {program.name}: Z{low:.4f} below jaw top Z{limit:.4f}"
    codes = {f.code for f in plan.findings}
    assert not codes & TAB_CODES, codes & TAB_CODES


@pytest.mark.parametrize("name", ["mounting_plate", "sensor_housing"])
def test_vise_margin_010_works(name):
    settings = VISE
    part = vise_part(name, settings)
    assert part.stock[0] == pytest.approx(part.size[0] + 0.20, abs=1e-6)
    tools = default_tools()
    plan = baseline_plan(part, tools, settings)
    assert plan.unmachined == []
    contour = [o for o in plan.operations if o.kind == "contour"]
    assert len(contour) == 1
    codes = {f.code for f in plan.findings}
    assert not codes & TAB_CODES, codes & TAB_CODES
    programs = generate(part, plan, tools, settings)
    limit = jaw_top(part, settings)
    assert min(z_words(programs[0].text)) >= limit - 6e-4


def test_contour_in_vise_has_no_tabs_and_reaches_part_bottom_minus_breakthrough():
    settings = VISE
    part = vise_part("mounting_plate", settings)
    tools = default_tools()
    plan = baseline_plan(part, tools, settings)
    op = next(o for o in plan.operations if o.kind == "contour")
    only = plan.model_copy(update={"operations": [op]})
    tabs_on = generate(part, only, tools, settings)[0].text
    no_tabs_settings = settings.model_copy(update={"tabs": 0})
    no_tabs_plan = baseline_plan(part, tools, no_tabs_settings)
    op0 = next(o for o in no_tabs_plan.operations if o.kind == "contour")
    tabs_off = generate(part, no_tabs_plan.model_copy(update={"operations": [op0]}), tools,
                        no_tabs_settings)[0].text
    assert tabs_on == tabs_off  # settings.tabs is ignored in a vise: no tab lifts
    final = part_bottom(part, settings) - machine.DEFAULT_BREAKTHROUGH
    assert min(z_words(tabs_on)) == pytest.approx(final, abs=6e-4)
    assert final > jaw_top(part, settings)
    # no tab or break-out findings, whatever settings.tabs says
    for this in (plan, no_tabs_plan):
        assert not {f.code for f in this.findings} & TAB_CODES


def test_second_setup_finding_once():
    settings = VISE
    part = vise_part("mounting_plate", settings)
    tools = default_tools()
    plan = baseline_plan(part, tools, settings)
    found = [f for f in plan.findings if f.code == "second-setup"]
    assert len(found) == 1
    assert found[0].severity == "warning" and found[0].source == "planner"
    assert found[0].message == (
        "The part stays joined to 0.300 in of grip stock underneath. Turn it over, hold it by the "
        "finished sides and face that off as a second setup. This program does not do it.")
    clean = sanitize_plan(plan, plan, part, tools, settings)
    assert [f.code for f in clean.findings].count("second-setup") == 1
    board_plan = baseline_plan(vise_part("mounting_plate", BOARD), tools, BOARD)
    assert not any(f.code == "second-setup" for f in board_plan.findings)


def test_vise_header_and_setup_sheet():
    settings = VISE
    part = vise_part("mounting_plate", settings)
    tools = default_tools()
    plan = baseline_plan(part, tools, settings)
    programs = generate(part, plan, tools, settings)
    header = [line for line in programs[0].text.splitlines() if line.startswith("(")]
    assert any(line.startswith("(VISE GRIP") and "JAW TOP Z-" in line for line in header)
    assert "(VISE GRIP 0.2 JAW TOP Z-0.62)" in programs[0].text
    mm = generate(part, plan, tools, settings.model_copy(update={"output_units": "mm"}))[0].text
    assert "VISE GRIP 5.08 JAW TOP Z-15.748" in mm
    board = generate(vise_part("mounting_plate", BOARD), baseline_plan(
        vise_part("mounting_plate", BOARD), tools, BOARD), tools, BOARD)[0].text
    assert "VISE" not in board

    sheet = setup_sheet(plan, tools, settings)
    text = " ".join(step for s in sheet for step in s.steps)
    words = set(re.findall(r"[a-z]+", text.lower()))
    assert "board" not in words and "spoilboard" not in words
    assert "tabs" not in words
    # "tab" appears only as the Part tab name ("Table to stock underside" field), never as holding tabs
    assert "tab" in words and "Part tab" in text
    assert "parallels" in text and "Clean the vise" in text
    assert "Grip exactly 0.200 in of the stock, no more" in text
    assert "no higher than 0.200 in above the stock underside" in text
    assert "Higher jaws can be hit by the cutter" in text
    assert "0.100 in of free stock between the jaws and the finished part" in text
    assert "0.500 in" in text  # fixture_height check
    assert "Shim or change parallels" not in text
    assert "Z-(stock height)" not in text
    assert "second setup" in sheet[-1].steps[-1]
    assert "0.300 in" in sheet[-1].steps[-1]


def test_vise_setup_sheet_grip_step_never_says_at_least():
    settings = VISE
    tools = default_tools()
    part = vise_part("mounting_plate", settings)
    plan = baseline_plan(part, tools, settings)
    sheet = setup_sheet(plan, tools, settings)
    grip = next(step for step in sheet[0].steps if "Grip exactly" in step)
    assert "at least" not in grip.lower()
    assert grip == (
        "Grip exactly 0.200 in of the stock, no more: the jaw tops must be no higher than 0.200 "
        "in above the stock underside. Higher jaws can be hit by the cutter. This leaves 0.100 in "
        "of free stock between the jaws and the finished part.")
    fixture = next(step for step in sheet[0].steps if "Measure from the table" in step)
    assert fixture == (
        "Measure from the table to the stock underside. This job assumes 0.500 in. If yours "
        "differs, change \"Table to stock underside\" on the Part tab and generate the G-code "
        "again before cutting.")


def test_vise_skip_reason_names_the_too_long_drill_and_mill():
    settings = VISE.model_copy(update={"fixture_height": 1.0})
    tools = default_tools()
    plate = vise_part("mounting_plate", settings)
    reasons = {u.feature_id: u.reason for u in baseline_plan(plate, tools, settings).unmachined}
    for fid in ("H1", "H2", "H5", "H6"):
        assert reasons[fid].startswith(
            "T10 1/4 twist drill is the right size but too long for this setup: it needs 1.525 in "
            "of stickout and only 1.130 in is left between the stock and the spindle")
        assert "No drill matches" not in reasons[fid]

    housing = vise_part("sensor_housing", settings)
    reasons = {u.feature_id: u.reason for u in baseline_plan(housing, tools, settings).unmachined}
    for fid in ("H3", "H4"):
        assert reasons[fid].startswith(
            "T5 #29 twist drill is the right size but too long for this setup: it needs 1.087 in "
            "of stickout and only 1.005 in is left between the stock and the spindle")
        assert "No drill matches" not in reasons[fid]
    assert reasons["C1"] == (
        "The outline cannot be cut: T14 1/4 in 2FL flat end mill is too long for this setup: it "
        "needs 1.100 in of stickout and only 1.005 in is left between the stock and the spindle")


def test_vise_headroom_finding_lists_board_machinable_features():
    settings = VISE.model_copy(update={"fixture_height": 1.0})
    tools = default_tools()
    part = vise_part("mounting_plate", settings)
    plan = baseline_plan(part, tools, settings)
    found = [f for f in plan.findings if f.code == "vise-headroom"]
    assert len(found) == 1
    assert found[0].severity == "warning" and found[0].source == "planner"
    assert found[0].message == (
        "The vise uses so much of the 3.2 in under the spindle that 4 features cannot be cut "
        "(H1, H2, H5, H6). Held on the sacrificial board with tabs they can. Switch the "
        "workholding, use a lower vise, or shorter tools.")
    clean = sanitize_plan(plan, plan, part, tools, settings)
    assert [f.code for f in clean.findings].count("vise-headroom") == 1
    # at the lower fixture height nothing is skipped, so there is nothing to switch for
    low = baseline_plan(vise_part("mounting_plate", VISE), tools, VISE)
    assert not any(f.code == "vise-headroom" for f in low.findings)
    board_part = load_part_inprocess(sample_path("mounting_plate"), BOARD)
    board = baseline_plan(board_part, tools, BOARD)
    assert not any(f.code == "vise-headroom" for f in board.findings)


def test_vise_refusal_names_the_jaw_top_not_the_spoilboard():
    settings = VISE
    part = vise_part("mounting_plate", settings)
    ctx = context(part, settings)
    tool = next(t for t in default_tools() if t.id == "drill-1-4")
    limit = jaw_top(part, settings)
    with pytest.raises(Refusal) as excinfo:
        check_depth(ctx, tool, limit - 0.01)
    message = str(excinfo.value)
    assert "jaw top" in message and "spoilboard" not in message
    board_ctx = context(vise_part("mounting_plate", BOARD), BOARD)
    with pytest.raises(Refusal) as board_exc:
        check_depth(board_ctx, tool, board_ctx.z_limit - 0.01)
    assert "spoilboard" in str(board_exc.value)
