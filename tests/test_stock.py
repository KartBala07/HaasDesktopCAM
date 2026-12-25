"""Stock size and stock plan (DESIGN.md section 10): both modes, shortfalls, bad input, HTTP."""

from __future__ import annotations

import math

import pytest
from fastapi.testclient import TestClient

from haascam import machine, stock
from haascam.models import JobSettings

from test_api import BASE, STEP, analyzed, make_app

SIZE = (2.0, 1.0, 0.5)
BOARD = JobSettings()
VISE = JobSettings(workholding="vise", margin_xy=0.10, fixture_height=1.0, grip_depth=0.2,
                   top_allowance=0.02, tabs=0)


def test_board_stock_size_and_plan():
    assert stock.stock_size(SIZE, BOARD) == (2.7, 1.7, 0.52)
    plan = stock.stock_plan(SIZE, BOARD)
    assert plan["workholding"] == "board"
    assert plan["part"] == [2.0, 1.0, 0.5]
    assert plan["minimum"] == pytest.approx([2.7, 1.7, 0.52])
    assert plan["current"] == [2.7, 1.7, 0.52]
    assert plan["ok"] is True and plan["short"] == []
    assert plan["margin_min"] == pytest.approx(machine.MIN_MARGIN["board"])
    assert [(p["key"], p["label"]) for p in plan["z_parts"]] == [
        ("top", "Facing allowance"), ("part", "Finished part height"),
    ]
    assert sum(p["value"] for p in plan["z_parts"]) == pytest.approx(plan["minimum"][2])
    assert any("assumes exactly this block" in n for n in plan["notes"])
    assert not any("vise" in n or "grip" in n for n in plan["notes"])


def test_vise_stock_size_and_plan():
    assert stock.stock_size(SIZE, VISE) == (2.2, 1.2, 0.82)
    plan = stock.stock_plan(SIZE, VISE)
    assert plan["workholding"] == "vise"
    assert plan["minimum"] == pytest.approx([2.2, 1.2, 0.82])
    assert plan["current"] == [2.2, 1.2, 0.82]
    assert plan["ok"] is True and plan["short"] == []
    assert plan["margin_min"] == pytest.approx(machine.MIN_MARGIN["vise"])
    assert [(p["key"], p["label"]) for p in plan["z_parts"]] == [
        ("top", "Facing allowance"),
        ("part", "Finished part height"),
        ("gap", "Clear stock above the jaws"),
        ("grip", "Held in the vise"),
    ]
    assert [p["value"] for p in plan["z_parts"]] == pytest.approx(
        [0.02, 0.5, machine.VISE_JAW_GAP, 0.2]
    )
    assert sum(p["value"] for p in plan["z_parts"]) == pytest.approx(plan["minimum"][2])
    assert "The vise must open at least 1.200 in, measured front to back, if the jaws hold the " \
           "front and back faces." in plan["notes"]
    assert "The grip stock stays under the part. Turn it over and face it off afterwards." \
        in plan["notes"]


def test_short_settings_are_listed():
    tight = JobSettings(margin_xy=0.10, top_allowance=0.0)
    plan = stock.stock_plan(SIZE, tight)
    assert plan["ok"] is False
    assert [s["axis"] for s in plan["short"]] == ["x", "y", "z"]
    for entry in plan["short"]:
        assert entry["need"] > entry["have"]
    assert any("less than the minimum" in n for n in plan["notes"])

    # Only the top allowance is short.
    low_top = JobSettings(top_allowance=0.01)
    plan = stock.stock_plan(SIZE, low_top)
    assert plan["ok"] is False and [s["axis"] for s in plan["short"]] == ["z"]
    assert plan["short"][0]["need"] == pytest.approx(0.52)
    assert plan["short"][0]["have"] == pytest.approx(0.51)


@pytest.mark.parametrize("bad", [
    (math.nan, 1.0, 1.0),
    (math.inf, 1.0, 1.0),
    (1.0, -1.0, 1.0),
    (0.0, 1.0, 1.0),
    (1.0, 1.0, 101.0),
    (1.0, 2.0),
    (1.0, 2.0, 3.0, 4.0),
    ("a", 1.0, 1.0),
])
def test_bad_sizes_are_rejected(bad):
    with pytest.raises(ValueError):
        stock.stock_size(bad, BOARD)
    with pytest.raises(ValueError):
        stock.stock_plan(bad, BOARD)


def test_stock_plan_endpoints(tmp_path):
    with TestClient(make_app(tmp_path), base_url=BASE) as http:
        health = http.get("/api/health").json()
        assert health["workholding_defaults"] == machine.WORKHOLDING_DEFAULTS

        board = http.post("/api/stock-plan", json={"size": [2, 1, 0.5]})
        assert board.status_code == 200
        assert board.json() == stock.stock_plan(SIZE, BOARD)

        vise = http.post("/api/stock-plan", json={
            "size": [2, 1, 0.5],
            "settings": {"workholding": "vise", "margin_xy": 0.10, "fixture_height": 1.0,
                         "grip_depth": 0.2, "tabs": 0},
        })
        assert vise.status_code == 200
        data = vise.json()
        assert data["workholding"] == "vise" and data["current"] == [2.2, 1.2, 0.82]
        assert [p["key"] for p in data["z_parts"]] == ["top", "part", "gap", "grip"]

        assert http.post("/api/stock-plan", json={"size": [0, 1, 1]}).status_code == 422
        assert http.post("/api/stock-plan", json={"size": [101, 1, 1]}).status_code == 422
        assert http.post("/api/stock-plan", json={"size": [1, 2]}).status_code == 422
        assert http.post("/api/stock-plan", json={"size": [1, 1, 1], "settings": {
            "workholding": "board", "fixture_height": 0.1, "spoilboard_thickness": 0.25,
        }}).status_code == 422

        assert http.get("/api/jobs/000000000000/stock-plan").status_code == 404

        view = analyzed(http)
        reply = http.get(f"/api/jobs/{view['id']}/stock-plan")
        assert reply.status_code == 200
        assert reply.json() == stock.stock_plan(view["part"]["size"], BOARD)

        failed = analyzed(http, data=STEP + b"BROKEN")
        assert failed["status"] == "failed"
        assert http.get(f"/api/jobs/{failed['id']}/stock-plan").status_code == 409
