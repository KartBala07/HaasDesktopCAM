"""Orientation advisor (DESIGN.md section 10): keys, ranking, setups, thin walls."""

from __future__ import annotations

import cadquery as cq
import numpy as np
import pytest
from OCP.Interface import Interface_Static
from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

from haascam import samples
from haascam.geometry import advisor, load_part_inprocess, suggest_orientation_inprocess
from haascam.models import JobSettings
from haascam.stock import stock_size


def box(x0, y0, z0, x1, y1, z1):
    return cq.Solid.makeBox(x1 - x0, y1 - y0, z1 - z0, cq.Vector(x0, y0, z0))


def write_step(path, shape, unit="INCH"):
    writer = STEPControl_Writer()
    previous = Interface_Static.CVal_s("write.step.unit")
    try:
        Interface_Static.SetCVal_s("write.step.unit", unit)
        writer.Transfer(shape.scale(25.4).wrapped, STEPControl_AsIs)
        writer.Write(str(path))
    finally:
        Interface_Static.SetCVal_s("write.step.unit", previous)
    return path


@pytest.fixture(scope="module")
def flat_plate(tmp_path_factory):
    return write_step(tmp_path_factory.mktemp("advisor") / "plate.step", box(0, 0, 0, 3, 2, 0.5))


@pytest.fixture(scope="module")
def thin_fin(tmp_path_factory):
    base = box(0, 0, 0, 1.0, 0.2, 0.1)
    fin = box(0, 0.06, 0.05, 1.0, 0.14, 1.6)
    return write_step(tmp_path_factory.mktemp("advisor") / "fin.step", base.fuse(fin))


def test_flat_plate_recommends_lying_flat(flat_plate):
    settings = JobSettings()
    rows = suggest_orientation_inprocess(flat_plate, settings)
    assert len(rows) == 12
    first = rows[0]
    assert first["up_axis"] == "+Z" and first["rotate_z"] == 0
    assert first["size"] == pytest.approx((3.0, 2.0, 0.5))
    assert first["fits"] is True and first["recommended"] is True
    assert first["up_face"] == "+Z" and first["down_face"] == "-Z"
    assert first["stock"] == stock_size(first["size"], settings)
    assert first["setups"] == 1 and first["unreachable_count"] == 0
    assert 2 <= len(first["reasons"]) <= 4
    assert all(isinstance(r, str) and r for r in first["reasons"])
    assert isinstance(first["cautions"], list)
    assert sum(r["recommended"] for r in rows) == 1
    assert all(not r["recommended"] for r in rows[1:])


def test_undercut_needs_extra_setups_with_reason():
    rows = suggest_orientation_inprocess(samples.sample_path("undercut_bracket"), JobSettings())
    first = rows[0]
    assert first["setups"] > 1
    assert any("setup" in r.lower() for r in first["reasons"])
    for row in rows:
        assert 2 <= len(row["reasons"]) <= 4
        assert row["setups"] >= 1
        assert row["thin_wall_ratio"] >= 0
        assert row["up_face"] == row["up_axis"]
        assert row["down_face"] == advisor.OPPOSITE[row["up_axis"]]


def test_thin_fin_upright_ratio_is_high_and_lying_is_low(thin_fin):
    rows = suggest_orientation_inprocess(thin_fin, JobSettings())
    upright = next(r for r in rows if r["up_axis"] == "+Z" and r["rotate_z"] == 0)
    lying = next(r for r in rows if r["up_axis"] in ("+Y", "-Y") and r["rotate_z"] == 0)
    assert upright["thin_wall_ratio"] > 4
    assert lying["thin_wall_ratio"] < upright["thin_wall_ratio"]
    assert lying["thin_wall_ratio"] <= 4
    assert any("Tall thin wall" in c for c in upright["cautions"])
    assert not any("Tall thin wall" in c for c in lying["cautions"])


def test_only_the_first_fitting_row_is_recommended(flat_plate, thin_fin):
    for path in (flat_plate, thin_fin, samples.sample_path("oversize_rail"),
                 samples.sample_path("mounting_plate")):
        rows = suggest_orientation_inprocess(path, JobSettings())
        assert sum(r["recommended"] for r in rows) <= 1
        assert rows[0]["recommended"] == rows[0]["fits"]
        assert all(not r["recommended"] for r in rows[1:])


def test_orientation_ranking_is_deterministic(flat_plate, thin_fin):
    for path in (flat_plate, thin_fin, samples.sample_path("undercut_bracket")):
        assert suggest_orientation_inprocess(path, JobSettings()) == \
            suggest_orientation_inprocess(path, JobSettings())


def test_vise_adds_the_flip_setup_once():
    rows = suggest_orientation_inprocess(samples.sample_path("mounting_plate"),
                                         JobSettings(workholding="vise"))
    first = rows[0]
    assert first["up_axis"] == "+Z"
    assert first["setups"] == 2
    assert first["stock"] == stock_size(first["size"], JobSettings(workholding="vise"))
    assert any("grip stock" in r for r in first["reasons"])


def test_setup_cover_and_unreachable_faces():
    hidden = {a: set() for a in advisor.AXES}
    hidden["+Z"] = {1}
    for a in advisor.AXES:
        if a != "+X":
            hidden[a] = {1}
    setups, used, unreachable = advisor.setup_cover("+Z", hidden, "board")
    assert setups == 2 and used == ["+X"] and unreachable == set()
    # In a vise the opposite side is added for the grip stock flip, once.
    setups, used, _ = advisor.setup_cover("+Z", hidden, "vise")
    assert setups == 3 and "-Z" in used

    hidden = {a: {7} for a in advisor.AXES}
    setups, used, unreachable = advisor.setup_cover("+Z", hidden, "board")
    assert unreachable == {7} and setups == 1 and used == []

    hidden = {a: set() for a in advisor.AXES}
    hidden["+Z"] = {1}
    hidden["-Z"] = {2}
    setups, used, unreachable = advisor.setup_cover("+Z", hidden, "vise")
    assert setups == 2 and "-Z" in used  # the cover already uses the flip: no double count


def test_reasons_wording_and_ranking_order():
    not_lowest = advisor.reasons(
        setups=1, unreachable_count=0, height=1.5, lowest=False, fits=True,
        workholding="board",
    )
    assert "Stands 1.500 in tall, so it needs longer tools and leaves less room under " \
        "the spindle." in not_lowest
    assert "shorter tools" not in " ".join(not_lowest)

    one_area = advisor.reasons(
        setups=2, unreachable_count=1, height=1.0, lowest=True, fits=True,
        workholding="board",
    )
    assert "1 area is hidden from above and needs another setup." in one_area
    two_areas = advisor.reasons(
        setups=3, unreachable_count=2, height=1.0, lowest=True, fits=True,
        workholding="board",
    )
    assert "2 areas are hidden from above and need another setup." in two_areas
    assert all("(s)" not in reason for reason in one_area + two_areas)

    # Fully populated: the does-not-fit reason still leads and is never truncated.
    bad = advisor.reasons(
        setups=3, unreachable_count=1, height=2.0, lowest=False, fits=False,
        workholding="vise",
    )
    assert len(bad) == 4
    assert bad[0] == (
        "It does not fit: too big for the travel, or too tall under the spindle "
        "with this workholding."
    )


def test_reasons_vise_two_setups_stays():
    reasons = advisor.reasons(
        setups=2, unreachable_count=0, height=1.0, lowest=True, fits=True,
        workholding="vise",
    )
    assert "Needs 2 setups: this one, then turn over to face off the grip stock." in reasons


def test_cautions_unreachable_faces_have_no_indices():
    one = advisor.cautions(0.0, {7})
    assert one == [
        "1 face cannot be reached from any side with straight tools. "
        "Change the design or finish it by hand. "
        "It is not included in the setup count."
    ]
    three = advisor.cautions(0.0, {2, 5, 7})
    assert three == [
        "3 faces cannot be reached from any side with straight tools. "
        "Change the design or finish it by hand. "
        "They are not included in the setup count."
    ]
    assert all("7" not in text for text in one + three)
    assert advisor.cautions(0.0, set()) == []


def test_load_in_vise_uses_real_stock_and_vise_wording(tmp_path):
    path = write_step(tmp_path / "block.step", box(0, 0, 0, 1, 1, 1))
    board = load_part_inprocess(path, JobSettings())
    settings = JobSettings(workholding="vise", margin_xy=0.10, fixture_height=1.0, grip_depth=0.2)
    vise = load_part_inprocess(path, settings)
    assert board.stock == (1.7, 1.7, 1.02)
    assert vise.stock == (1.2, 1.2, 1.32) and vise.stock == stock_size(vise.size, settings)
    # The part still sits with its top at -top_allowance in both modes.
    for part in (board, vise):
        z = np.array(part.mesh.positions[2::3])
        assert z.max() == pytest.approx(-settings.top_allowance, abs=1e-6)
        assert z.min() == pytest.approx(-(settings.top_allowance + 1.0), abs=1e-6)
    board_codes = [f.code for f in board.findings if f.source == "preflight"]
    assert "vise-height" not in board_codes
    vise_findings = [f for f in vise.findings if f.source == "preflight"]
    assert "vise-height" in [f.code for f in vise_findings]
    warning = next(f for f in vise_findings if f.code == "vise-height")
    assert warning.message == (
        "This job assumes the stock underside sits 1.000 in above the table (vise bed plus "
        "parallels). Measure yours and change \"Table to stock underside\" on the Part tab if it "
        "differs: it decides whether every tool can clear the part."
    )
    for finding in vise_findings:
        if finding.code != "vise-height":
            assert "fixture" not in finding.message and "board" not in finding.message.lower()
