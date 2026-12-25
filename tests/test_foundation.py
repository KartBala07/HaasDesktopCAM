"""Foundation: contract models, machine limits, materials, tool store, sample parts."""

import json

import pytest
from pydantic import ValidationError

from haascam import machine, materials, samples, tools
from haascam.models import Calibration, CuttingData, JobSettings, Operation, Plan, Tool

MATERIALS = tools.ALL_MATERIALS


def assert_cutting_within_limits(kind, diameter, material, data):
    assert machine.RPM_MIN <= data.rpm <= machine.RPM_MAX
    assert 0 < data.feed <= machine.FEED_MAX
    assert 0 < data.plunge <= machine.FEED_MAX
    assert data.stepdown > 0
    if kind in ("flat", "ball", "chamfer"):
        assert data.plunge <= 0.4 * data.feed + 1e-9
        assert data.stepdown <= materials.max_stepdown(material, diameter) + 1e-9
        assert 0 < data.stepover <= diameter
    if kind == "drill":
        assert 0 < data.peck <= diameter + 1e-9
        assert data.plunge == data.feed
        assert 0.0019 <= data.feed / data.rpm <= 0.0060 + 1e-9
    if kind in ("drill", "spot"):
        assert data.stepover == 0


# Contract and machine ---------------------------------------------------------------


def test_job_settings_constraints():
    defaults = JobSettings()
    assert defaults.emit_m06 is True
    assert defaults.program_number == 1001
    for bad in (
        {"program_number": 0},
        {"program_number": 9000},
        {"clearance_z": 0.1, "retract_z": 0.1},
        {"fixture_height": 0.1},
        {"tab_width": 0},
        {"margin_xy": float("nan")},
        {"rotate_z": 45},
    ):
        with pytest.raises(ValidationError):
            JobSettings(**bad)


def test_plan_tool_changes_is_serialized():
    params = CuttingData(rpm=5000, feed=10, plunge=3, stepdown=0.05, stepover=0.05)
    ops = [
        Operation(id=f"OP{i}0", kind="pocket", feature_ids=["P1"], tool_id=t, params=params)
        for i, t in enumerate(["a", "a", "b", "a"], start=1)
    ]
    plan = Plan(operations=ops)
    assert plan.tool_changes == 2
    assert plan.model_dump()["tool_changes"] == 2
    assert Plan.model_validate_json(plan.model_dump_json()) == plan
    assert Plan(operations=[]).tool_changes == 0


def test_machine_helpers():
    assert machine.in_to_mm(1) == 25.4
    assert machine.mm_to_in(50.8) == pytest.approx(2)
    assert machine.clamp_rpm(100) == 1500
    assert machine.clamp_rpm(99999) == 15000
    assert machine.clamp_feed(500) == 140
    with pytest.raises(ValueError):
        machine.clamp_feed(0)
    assert machine.check_envelope((6, 10, 3)) == []
    assert [f.code for f in machine.check_envelope((6.1, 10.1, 3.1))] == [
        "envelope-x",
        "envelope-y",
        "envelope-z",
    ]


# Materials and default tools --------------------------------------------------------


def test_materials_complete():
    assert set(materials.MATERIALS) == set(MATERIALS)
    for key, info in materials.MATERIALS.items():
        assert info.name and info.notes
        assert info.max_stepdown_factor == (1.0 if key in ("wax", "hdpe") else 0.5)
        assert info.default_stepdown_factor <= info.max_stepdown_factor
        assert info.peck_factor <= machine.MAX_PECK_FACTOR


@pytest.mark.parametrize("material", MATERIALS)
@pytest.mark.parametrize("kind", ["flat", "ball", "chamfer", "spot", "drill"])
def test_starting_data_limits_over_a_range_of_cutters(material, kind):
    for diameter in (0.01, 0.03125, 0.0625, 0.089, 0.125, 0.2, 0.25, 0.276, 0.5, 1.0):
        for flutes in (1, 2, 4, 8):
            data = materials.starting_cutting_data(kind, diameter, flutes, material)
            assert_cutting_within_limits(kind, diameter, material, data)


def test_default_library():
    library = tools.default_tools()
    assert len({t.id for t in library}) == len(library)
    assert len({t.t for t in library}) == len(library)
    for tool in library:
        tools.validate_tool(tool, library)
        assert tool.t == tool.h == tool.d
        assert tool.shank_diameter <= machine.ER11_MAX_SHANK
        assert tool.stickout >= tool.flute_length
        assert set(tool.cutting) == set(MATERIALS)
        for material, data in tool.cutting.items():
            assert_cutting_within_limits(tool.kind, tool.diameter, material, data)

    def sizes(kind):
        return sorted(t.diameter for t in library if t.kind == kind)

    assert sizes("drill") == [0.089, 0.1094, 0.125, 0.136, 0.1562, 0.159, 0.1875, 0.201, 0.25]
    assert sizes("flat") == [0.03125, 0.0625, 0.125, 0.25, 0.25]
    by_id = {t.id: t for t in library}
    short, long = by_id["flat-1-4"], by_id["flat-1-4-long"]
    assert (long.t, long.flute_length, long.stickout) == (19, 1.0, 1.25)
    for material in MATERIALS:
        assert long.cutting[material].feed == pytest.approx(0.7 * short.cutting[material].feed, abs=0.1)
        assert long.cutting[material].stepdown == pytest.approx(0.7 * short.cutting[material].stepdown, abs=1e-3)
    assert sizes("ball") == [0.0625, 0.125, 0.25]
    assert sizes("spot") == sizes("chamfer") == [0.25]


# Tool store -------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    return tools.ToolStore(tmp_path / "data" / "tools.json")


def variant(store, base="flat-1-8", **changes):
    fields = store.get(base).model_dump()
    fields.update({"id": "new-tool", "t": 50, "h": 50, "d": 50})
    fields.update(changes)
    return Tool.model_validate(fields)


def test_store_seeds_and_round_trips(store):
    assert store.path.exists()
    assert len(store.list()) == len(tools.default_tools())
    saved = store.upsert(variant(store, name="Mine"))
    reopened = tools.ToolStore(store.path)
    assert reopened.get("new-tool") == saved
    reopened.upsert(saved.model_copy(update={"name": "Renamed"}))
    assert store.get("new-tool").name == "Renamed"
    store.delete("new-tool")
    with pytest.raises(KeyError):
        reopened.get("new-tool")
    with pytest.raises(KeyError):
        store.delete("new-tool")
    assert [p.name for p in store.path.parent.iterdir()] == ["tools.json"]


def test_store_returns_copies(store):
    store.get("flat-1-8").name = "changed"
    assert store.get("flat-1-8").name != "changed"


def test_store_fills_missing_cutting_data(store):
    saved = store.upsert(variant(store, cutting={}))
    assert set(saved.cutting) == set(MATERIALS)


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"shank_diameter": 0.375}, "ER11"),
        ({"stickout": 0.2}, "stickout"),
        ({"t": 13}, "T13 is already used"),
        ({"h": 13}, "H13 is already used"),
        ({"d": 13}, "D13 is already used"),
        ({"tip_diameter": 0.5}, "tip diameter"),
        ({"calibration": {"measured_diameter": 3.175}}, "too far from nominal"),
    ],
)
def test_store_rejects(store, changes, message):
    before = store.path.read_text()
    with pytest.raises(ValueError, match=message):
        store.upsert(variant(store, **changes))
    assert store.path.read_text() == before


@pytest.mark.parametrize(
    "field, value",
    [("rpm", 1000), ("rpm", 20000), ("feed", 141), ("plunge", 141), ("stepdown", 0.1), ("peck", 0.2)],
)
def test_store_rejects_cutting_data_over_limits(store, field, value):
    tool = variant(store)
    tool.cutting["acetal"] = tool.cutting["acetal"].model_copy(update={field: value})
    with pytest.raises(ValueError):
        store.upsert(tool)


def test_tip_angle_required(store):
    with pytest.raises(ValueError, match="tip angle"):
        store.upsert(variant(store, base="drill-1-8", tip_angle=None))


def test_calibration_and_warnings(store):
    tool = store.get("flat-1-4")
    assert tools.effective_diameter(tool) == 0.25
    assert [w.code for w in tools.tool_warnings(tool)] == ["tool-uncalibrated"]

    store.calibrate("flat-1-4", Calibration(measured_diameter=0.2485, method="gauge_block"))
    calibrated = tools.ToolStore(store.path).get("flat-1-4")
    assert tools.effective_diameter(calibrated) == 0.2485
    assert calibrated.calibration.calibrated_at
    assert tools.tool_warnings(calibrated) == []

    mismatched = store.upsert(calibrated.model_copy(update={"h": 60, "d": 61}))
    assert {w.code for w in tools.tool_warnings(mismatched)} == {"tool-h-mismatch", "tool-d-mismatch"}
    with pytest.raises(KeyError):
        store.calibrate("nope", Calibration())


def test_corrupt_library_is_reported_not_overwritten(store):
    store.path.write_text("{not json")
    with pytest.raises(ValueError, match="unreadable"):
        store.list()
    assert store.path.read_text() == "{not json"


def test_library_file_is_plain_json(store):
    assert json.loads(store.path.read_text())["tools"][0]["t"] == 1


# Samples ----------------------------------------------------------------------------

SIZES = {  # inches
    "mounting_plate": (4.0, 3.0, 0.5),
    "sensor_housing": (2.25, 1.75, 0.625),
    "domed_knob": (1.5, 1.5, 0.65),
    "undercut_bracket": (2.5, 1.5, 0.7),
    "oversize_rail": (11.0, 1.0, 0.5),
    "mm_plate": (80 / 25.4, 50 / 25.4, 8 / 25.4),
}


def read_step(path):
    import cadquery as cq

    result = cq.importers.importStep(str(path))
    shape = result.val()
    box = shape.BoundingBox()
    size = tuple(machine.mm_to_in(v) for v in (box.xlen, box.ylen, box.zlen))
    origin = (box.xmin, box.ymin, box.zmin)
    return result.solids().size(), shape, size, origin


def check_sample(name, path):
    solids, shape, size, origin = read_step(path)
    assert solids == 1
    assert shape.isValid()
    assert size == pytest.approx(SIZES[name], abs=1e-4)
    assert origin == pytest.approx((0, 0, 0), abs=1e-4)
    text = path.read_text()
    assert text.startswith("ISO-10303-21")
    assert ("CONVERSION_BASED_UNIT('INCH'" in text) == (name != "mm_plate")


def test_sample_list_matches_sizes_and_builders():
    assert [s["name"] for s in samples.SAMPLES] == list(SIZES)
    assert all(s["title"] and s["description"] for s in samples.SAMPLES)
    with pytest.raises(KeyError):
        samples.sample_path("../etc/passwd")


@pytest.mark.parametrize("name", SIZES)
def test_committed_sample(name):
    check_sample(name, samples.sample_path(name))


def test_samples_regenerate(tmp_path):
    paths = samples.generate_all(tmp_path)
    for name, path in zip(SIZES, paths):
        check_sample(name, path)


def test_only_oversize_rail_fails_envelope():
    failing = [name for name, size in SIZES.items() if machine.check_envelope(size)]
    assert failing == ["oversize_rail"]
