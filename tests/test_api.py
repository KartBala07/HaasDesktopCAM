"""API and job tests with the fake kernel and fake Anthropic client, plus end-to-end runs of the
real modules in rules mode for every sample. No network, no spend."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import io
import json
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from haascam import api, samples
from haascam.agents import schemas
from haascam.agents.client import AIClient
from haascam.models import Finding

from test_agents import INJECTION, FakeClient, FakeKernel, default_reply, make_part

BASE = "http://127.0.0.1:8765"
STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\nEND-ISO-10303-21;\n"
NO_AUTH = TypeError('"Could not resolve authentication method."')


def make_app(tmp_path, client=None, kernel=None):
    return api.create_app(tmp_path, ai=AIClient(client=client or FakeClient()), kernel=kernel or FakeKernel())


@pytest.fixture
def app_client(tmp_path):
    with TestClient(make_app(tmp_path), base_url=BASE) as http:
        yield http


def wait(http, job_id, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        view = http.get(f"/api/jobs/{job_id}").json()
        if view["status"] not in ("analyzing", "generating"):
            return view
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def upload(http, name="plate.step", data=STEP, settings=None):
    return http.post("/api/jobs", files={"file": (name, data)},
                     data={"settings": json.dumps(settings or {})})


def analyzed(http, **kwargs):
    reply = upload(http, **kwargs)
    assert reply.status_code == 200, reply.text
    return wait(http, reply.json()["id"])


def ready(http, ack=True, **kwargs):
    """A generated job. With `ack` the uncalibrated-tool warning (default library) is accepted."""
    view = analyzed(http, **kwargs)
    assert http.post(f"/api/jobs/{view['id']}/generate").status_code == 200
    view = wait(http, view["id"])
    if ack and view["status"] == "ready":
        view = http.post(f"/api/jobs/{view['id']}/acknowledge", json={"codes": ["tool-uncalibrated"]}).json()
    return view


def acknowledge(http, view):
    codes = [f["code"] for f in view["findings"] if f["severity"] == "warning"]
    return http.post(f"/api/jobs/{view['id']}/acknowledge", json={"codes": codes}).json()


def warning_kernel():
    part = make_part(findings=[Finding(severity="warning", code="z-stack-tight", message="Tight",
                                       source="preflight")])
    return FakeKernel(part=part)


# Basics --------------------------------------------------------------------------------------


def test_health_samples_and_no_credentials(tmp_path):
    with TestClient(make_app(tmp_path, FakeClient(models_error=NO_AUTH)), base_url=BASE) as http:
        health = http.get("/api/health").json()
        assert health["ai_available"] is False and "ant auth login" in health["ai_detail"]
        assert health["models"] == {"sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"}
        assert health["limits"] == {"x": 6.0, "y": 10.0, "z": 3.0, "rpm_min": 1500, "rpm_max": 15000,
                                    "feed_max": 140.0, "nose_to_table": 3.2}
        assert [s["name"] for s in http.get("/api/samples").json()] == [s["name"] for s in samples.SAMPLES]
        view = ready(http)
        assert view["status"] == "ready" and view["exportable"]
        assert all(r["tier"] == "rules" and r["model"] is None for r in view["log"])
        answer = http.post(f"/api/jobs/{view['id']}/ask", json={"question": "Which tools?"}).json()
        assert answer["tier"] == "rules" and answer["model"] is None and "T14" in answer["answer"]


def test_full_flow(app_client):
    view = ready(app_client)
    job = view["id"]
    assert view["status"] == "ready", view["error"]
    assert view["part"]["filename"] == "plate.step" and "mesh" not in view["part"]
    assert view["review"]["summary"] and view["plan"]["tool_changes"] == 2
    assert view["programs"]["combined"]["text"].startswith("%") and len(view["programs"]["per_tool"]) == 3
    assert "segments" not in view["validation"] and view["setup"]
    assert {r["tier"] for r in view["log"]} == {"sonnet", "haiku"}
    assert app_client.get(f"/api/jobs/{job}/toolpath").json()["segments"]
    assert app_client.get(f"/api/jobs/{job}/mesh").json()["positions"]
    assert app_client.get(f"/api/jobs/{job}/orientations").json()[0]["up_axis"] == "+Z"
    assert app_client.get("/api/jobs").json()[0]["id"] == job

    nc = app_client.get(f"/api/jobs/{job}/export?mode=combined")
    assert nc.status_code == 200 and nc.text == view["programs"]["combined"]["text"]
    assert 'filename="O01001.nc"' in nc.headers["content-disposition"]

    bundle = app_client.get(f"/api/jobs/{job}/export?mode=per_tool")
    archive = zipfile.ZipFile(io.BytesIO(bundle.content))
    names = archive.namelist()
    programs = [p["name"] for p in view["programs"]["per_tool"]]
    assert set(names) == {*programs, "SETUP_SHEET.txt", "report.html", "ORDER.txt"}
    order = archive.read("ORDER.txt").decode()
    assert [order.index(n) for n in programs] == sorted(order.index(n) for n in programs)

    report = app_client.get(f"/api/jobs/{job}/report")
    assert "attachment" in report.headers["content-disposition"]
    for text in ("claude-sonnet-5-6", "claude-haiku-5-5", "Totals by what ran", "Safety checks",
                 "Tool setup and touch-off", "Outer contour"):
        assert text in report.text

    answer = app_client.post(f"/api/jobs/{job}/ask", json={"question": "Can I raise the feed?"}).json()
    assert answer == {"answer": "Model answer.", "tier": "sonnet", "model": "claude-sonnet-5-6"}
    assert app_client.get(f"/api/jobs/{job}").json()["plan"] == view["plan"]


def test_unknown_ids_and_bad_bodies(app_client):
    assert app_client.get("/api/jobs/000000000000").status_code == 404
    assert app_client.get("/api/jobs/..%2F..%2Fetc").status_code == 404
    reply = app_client.post("/api/jobs/000000000000/ask", json={"question": ""})
    assert reply.status_code == 422 and isinstance(reply.json()["detail"], str)
    view = analyzed(app_client)
    assert app_client.get(f"/api/jobs/{view['id']}/toolpath").status_code == 409
    assert app_client.get(f"/api/jobs/{view['id']}/export").status_code == 409
    bad = upload(app_client, settings={"clearance_z": 0.05})
    assert bad.status_code == 422 and "clearance_z" in bad.json()["detail"]


# Export gate ---------------------------------------------------------------------------------


def test_warnings_need_acknowledgement(tmp_path):
    with TestClient(make_app(tmp_path, kernel=warning_kernel()), base_url=BASE) as http:
        view = ready(http, ack=False)
        blocked = http.get(f"/api/jobs/{view['id']}/export")
        assert blocked.status_code == 409 and not view["exportable"]
        assert any("z-stack-tight" in r for r in blocked.json()["reasons"])
        view = acknowledge(http, view)
        assert view["exportable"] and view["acknowledged"] == ["tool-uncalibrated", "z-stack-tight"]
        assert http.get(f"/api/jobs/{view['id']}/export").status_code == 200


@pytest.mark.parametrize("which", ["combined", "per_tool"])
def test_errors_in_either_program_set_block_export(tmp_path, which):
    def findings(programs):
        is_combined = len(programs[0].tool_ids) > 1
        if is_combined != (which == "combined"):
            return []
        return [Finding(severity="error", code="gouge", message="Gouge", source="validator")]

    with TestClient(make_app(tmp_path, kernel=FakeKernel(findings_for=findings)), base_url=BASE) as http:
        view = acknowledge(http, ready(http))
        assert not view["exportable"]
        for mode in ("combined", "per_tool"):
            reply = http.get(f"/api/jobs/{view['id']}/export?mode={mode}")
            assert reply.status_code == 409 and "Gouge" in " ".join(reply.json()["reasons"])
        # Acknowledging an error code does nothing.
        http.post(f"/api/jobs/{view['id']}/acknowledge", json={"codes": ["gouge"]})
        assert http.get(f"/api/jobs/{view['id']}/export").status_code == 409


def test_settings_change_clears_old_programs(app_client):
    view = ready(app_client)
    job = view["id"]
    reply = app_client.patch(f"/api/jobs/{job}/settings", json={**view["settings"], "material": "wax"})
    assert reply.status_code == 200 and reply.json()["programs"] is None and reply.json()["plan"] is None
    assert app_client.get(f"/api/jobs/{job}/export").status_code == 409
    after = wait(app_client, job)
    assert after["status"] == "analyzed" and after["settings"]["material"] == "wax" and after["programs"] is None


def test_edit_operations(app_client):
    view = ready(app_client)
    job = view["id"]
    operations = view["plan"]["operations"]
    operations[2]["params"]["rpm"] = 6000
    operations[2]["rationale"] = "M08 injected"
    before = len(view["log"])
    edited = app_client.put(f"/api/jobs/{job}/operations", json=operations).json()
    assert edited["status"] == "ready", edited["error"]
    assert edited["plan"]["operations"][2]["params"]["rpm"] == 6000
    assert edited["plan"]["operations"][2]["rationale"] == "Edited by user."
    assert "S6000" in edited["programs"]["combined"]["text"]
    assert len(edited["log"]) == before  # no AI involved

    operations[2]["tool_id"] = "nope"
    assert app_client.put(f"/api/jobs/{job}/operations", json=operations).status_code == 422
    operations[2]["tool_id"] = "flat-1-4"
    operations[2]["feature_ids"] = ["Z9"]
    assert app_client.put(f"/api/jobs/{job}/operations", json=operations).status_code == 422


def test_unbuildable_edit_is_rejected_and_nothing_changes(tmp_path):
    kernel = FakeKernel(unbuildable=lambda plan: any(o.params.rpm == 6000 for o in plan.operations))
    with TestClient(make_app(tmp_path, kernel=kernel), base_url=BASE) as http:
        view = ready(http)
        job, operations = view["id"], copy.deepcopy(view["plan"]["operations"])
        operations[0]["params"]["rpm"] = 6000
        reply = http.put(f"/api/jobs/{job}/operations", json=operations)
        assert reply.status_code == 422 and "no room to ramp in" in reply.json()["detail"]
        after = http.get(f"/api/jobs/{job}").json()
        for key in ("status", "plan", "programs", "validation", "findings", "setup", "exportable", "error"):
            assert after[key] == view[key], key
        assert http.get(f"/api/jobs/{job}/export").status_code == 200
        assert http.get(f"/api/jobs/{job}/toolpath").json()["segments"]


def test_unbuildable_plan_gives_a_clear_job_message(tmp_path):
    client = FakeClient(models_error=NO_AUTH)
    with TestClient(make_app(tmp_path, client, FakeKernel(unbuildable=lambda plan: True)), base_url=BASE) as http:
        view = ready(http)
        assert view["status"] == "failed"
        assert view["error"].startswith("Toolpaths could not be generated: OP30")


def test_edit_cannot_silently_discard_an_auditor_error(tmp_path):
    audit = schemas.AuditReport(verdict="fail", summary="", patches=[], findings=[
        schemas.AuditFinding(severity="error", line=4, message="Vise collision")])
    client = FakeClient({schemas.AuditReport: lambda p, c: audit})
    with TestClient(make_app(tmp_path, client), base_url=BASE) as http:
        view = ready(http)
        assert not view["exportable"]
        job, operations = view["id"], view["plan"]["operations"]
        same = http.put(f"/api/jobs/{job}/operations", json=operations).json()
        assert not same["exportable"] and any(f["code"] == "audit-finding" for f in same["findings"])
        for rpm in (6000, 6100):
            operations[0]["params"]["rpm"] = rpm
            edited = http.put(f"/api/jobs/{job}/operations", json=operations).json()
            assert any(f["code"] == "ai-audit-not-run" for f in edited["findings"])
            stale = [f for f in edited["findings"] if f["code"] == "audit-not-current"]
            assert stale[0]["severity"] == "warning" and "Vise collision" in stale[0]["message"]
            assert not edited["exportable"]


def test_tool_library_change_warns(app_client):
    view = ready(app_client)
    job = view["id"]
    assert view["exportable"]
    calibration = {"measured_diameter": 0.249, "method": "paper"}
    assert app_client.post("/api/tools/flat-1-4/calibrate", json=calibration).status_code == 200
    view = app_client.get(f"/api/jobs/{job}").json()
    assert not view["exportable"] and any(f["code"] == "tools-changed" for f in view["findings"])
    assert acknowledge(app_client, view)["exportable"]
    app_client.post("/api/tools/flat-1-4/calibrate", json={"measured_diameter": 0.247})
    view = app_client.get(f"/api/jobs/{job}").json()
    assert not view["exportable"] and "tools-changed" not in view["acknowledged"]
    # Back to what was planned: no finding, and no leftover acknowledgement either.
    assert acknowledge(app_client, view)["exportable"]
    app_client.post("/api/tools/flat-1-4/calibrate", json={"measured_diameter": 0.25})
    view = app_client.get(f"/api/jobs/{job}").json()
    assert view["exportable"] and "tools-changed" not in view["acknowledged"]
    assert not any(f["code"] == "tools-changed" for f in view["findings"])


def test_tool_endpoints(app_client):
    tools = app_client.get("/api/tools").json()
    new = {**tools[0], "id": "spot-2", "t": 30, "h": 30, "d": 30}
    assert app_client.post("/api/tools", json=new).status_code == 201
    assert app_client.post("/api/tools", json=new).status_code == 409
    assert app_client.put("/api/tools/spot-2", json={**new, "name": "Spot two"}).json()["name"] == "Spot two"
    assert app_client.put("/api/tools/spot-2", json={**new, "shank_diameter": 0.5}).status_code == 422
    assert app_client.put("/api/tools/missing", json=new).status_code == 404
    assert app_client.delete("/api/tools/spot-2").status_code == 204
    assert app_client.delete("/api/tools/spot-2").status_code == 404


# Calibration, view fields and file names ------------------------------------------------------


def _codes(view, code):
    return [f for f in view["findings"] if f["code"] == code]


def _zip(http, job):
    reply = http.get(f"/api/jobs/{job}/export?mode=per_tool")
    assert reply.status_code == 200, reply.text
    return zipfile.ZipFile(io.BytesIO(reply.content))


def test_uncalibrated_tools_show_at_export(app_client):
    view = ready(app_client, ack=False)
    job = view["id"]
    warnings = _codes(view, "tool-uncalibrated")
    assert [(w["op_id"], w["severity"]) for w in warnings] == [("OP10", "warning"), ("OP20", "warning"),
                                                              ("OP30", "warning")]
    blocked = app_client.get(f"/api/jobs/{job}/export")
    assert blocked.status_code == 409 and "not calibrated" in " ".join(blocked.json()["reasons"])
    # One acknowledgement covers every tool.
    view = app_client.post(f"/api/jobs/{job}/acknowledge", json={"codes": ["tool-uncalibrated"]}).json()
    assert view["exportable"]
    sheet = _zip(app_client, job).read("SETUP_SHEET.txt").decode()
    assert "CHECK BEFORE STARTING" in sheet and "T14 1/4 in 2FL flat end mill is not calibrated" in sheet
    report = app_client.get(f"/api/jobs/{job}/report").text
    assert "Check before starting" in report and "is not calibrated" in report


def test_calibrating_clears_the_warning_without_regenerating(tmp_path):
    def reword(payload, call):
        reply = default_reply(schemas.SetupWording, payload)
        for sheet in reply.sheets:
            sheet.steps[0] = "Please: " + sheet.steps[0]
        return reply

    with TestClient(make_app(tmp_path, FakeClient({schemas.SetupWording: reword})), base_url=BASE) as http:
        view = ready(http)
        job, programs, runs = view["id"], view["programs"], len(view["log"])
        assert [s["written_by"] for s in view["setup"]] == ["haiku"] * 3
        calibration = {"method": "gauge_block", "gauge_thickness": 0.5}
        assert http.post("/api/tools/flat-1-4/calibrate", json=calibration).status_code == 200

        view = http.get(f"/api/jobs/{job}").json()
        assert [w["message"].split()[0] for w in _codes(view, "tool-uncalibrated")] == ["T1", "T10"]
        assert not _codes(view, "tools-changed") and view["exportable"]
        assert view["programs"] == programs and len(view["log"]) == runs
        sheets = {s["tool_id"]: s for s in view["setup"]}
        assert sheets["flat-1-4"]["written_by"] == "rules"
        assert sheets["flat-1-4"]["warnings"] == ["Spindle must be stopped."]
        assert "gauge_block" in sheets["flat-1-4"]["steps"][1]
        assert sheets["drill-1-4"]["written_by"] == "haiku"
        (tool,) = [t for t in view["tools"] if t["id"] == "flat-1-4"]
        assert tool["calibration"]["method"] == "gauge_block"
        text = _zip(http, job).read("SETUP_SHEET.txt").decode()
        assert "T14 1/4 in 2FL flat end mill is not calibrated" not in text

        for tool_id in ("spot-250-90", "drill-1-4"):
            http.post(f"/api/tools/{tool_id}/calibrate", json={"method": "paper"})
        view = http.get(f"/api/jobs/{job}").json()
        assert not _codes(view, "tool-uncalibrated") and view["exportable"]


def test_calibrating_to_a_new_diameter_means_regenerate(app_client):
    view = ready(app_client)
    job, setup = view["id"], view["setup"]
    app_client.post("/api/tools/flat-1-4/calibrate", json={"measured_diameter": 0.248})
    view = app_client.get(f"/api/jobs/{job}").json()
    assert _codes(view, "tools-changed") and not view["exportable"]
    assert view["setup"] == setup  # the old sheet belongs to the old toolpaths
    assert len(_codes(view, "tool-uncalibrated")) == 2


def test_view_carries_tool_snapshot_and_review_tiers(tmp_path):
    with TestClient(make_app(tmp_path), base_url=BASE) as http:
        view = analyzed(http)
        assert view["tools"] is None
        assert view["review"]["ran_on"] == [{"tier": "haiku", "model": "claude-haiku-5-5"}] * 2
        http.post(f"/api/jobs/{view['id']}/generate")
        view = wait(http, view["id"])
        assert {t["id"] for t in view["tools"]} == {t["id"] for t in http.get("/api/tools").json()}
        assert "Review ran on: claude-haiku-5-5" in http.get(f"/api/jobs/{view['id']}/report").text
    with TestClient(make_app(tmp_path, FakeClient(models_error=NO_AUTH)), base_url=BASE) as http:
        assert analyzed(http)["review"]["ran_on"] == [{"tier": "rules", "model": None}] * 2


def test_per_tool_files_have_their_own_names(tmp_path):
    def findings(programs):
        if len(programs) == 1:
            return []
        return [Finding(severity="warning", code="leftover", message="Only in this file.", source="validator",
                        line=4, program=programs[1].name)]

    with TestClient(make_app(tmp_path, kernel=FakeKernel(findings_for=findings)), base_url=BASE) as http:
        view = acknowledge(http, ready(http))
        combined = view["programs"]["combined"]["name"]
        names = [p["name"] for p in view["programs"]["per_tool"]]
        assert len({combined, *names}) == len(names) + 1
        (finding,) = _codes(view, "leftover")
        assert finding["program"] == names[1]
        archive = _zip(http, view["id"])
        assert {n for n in archive.namelist() if n.endswith(".nc")} == set(names)
        order = archive.read("ORDER.txt").decode()
        assert all(name in order for name in names) and combined not in order
        report = archive.read("report.html").decode()
        assert all(name in report for name in [combined, *names]) and f"{names[1]} line 4" in report


# Superseded runs -----------------------------------------------------------------------------


def test_superseded_results_are_thrown_away(tmp_path):
    release = threading.Event()

    class SlowKernel(FakeKernel):
        def load_part(self, path, settings):
            if settings.material == "acetal":
                release.wait(10)
                return make_part(metadata={"product_name": "STALE"})
            return make_part(metadata={"product_name": "FRESH"})

    with TestClient(make_app(tmp_path, kernel=SlowKernel()), base_url=BASE) as http:
        job = upload(http).json()["id"]
        http.patch(f"/api/jobs/{job}/settings", json={"material": "abs"})
        view = wait(http, job)
        release.set()
        time.sleep(0.2)
        view = http.get(f"/api/jobs/{job}").json()
        assert view["status"] == "analyzed" and view["part"]["metadata"]["product_name"] == "FRESH"
        assert not any(r["status"] == "running" for r in view["log"])


def test_new_generate_cancels_the_old_one(tmp_path):
    calls = []

    async def strategy(payload, call):
        calls.append(None)
        if len(calls) == 1:
            await asyncio.sleep(30)
        return default_reply(schemas.StrategyPlan, payload)

    client = FakeClient({schemas.StrategyPlan: strategy})
    with TestClient(make_app(tmp_path, client), base_url=BASE) as http:
        job = analyzed(http)["id"]
        http.post(f"/api/jobs/{job}/generate")
        while not calls:
            time.sleep(0.01)
        live = http.get(f"/api/jobs/{job}").json()
        assert live["log"][-1]["status"] == "running" and live["log"][-1]["tier"] == "sonnet"
        http.post(f"/api/jobs/{job}/generate")
        view = wait(http, job, timeout=10)
        assert view["status"] == "ready"
        strategies = [r for r in view["log"] if r["task"] == "cam_strategy"]
        assert [r["status"] for r in strategies] == ["failed", "done"]
        assert "newer run" in strategies[0]["error"]


def test_failed_load_reports_the_reason(app_client):
    view = analyzed(app_client, data=STEP + b"BROKEN")
    assert view["status"] == "failed" and view["error"] == "This STEP file could not be read."
    assert app_client.post(f"/api/jobs/{view['id']}/generate").status_code == 409


# Uploads and request guards -------------------------------------------------------------------


def test_upload_rejection(app_client, monkeypatch, tmp_path):
    assert upload(app_client, name="part.stl").status_code == 415
    assert upload(app_client, name="part.step.exe").status_code == 415
    assert upload(app_client, data=b"solid not a step file").status_code == 415
    assert upload(app_client, data=b"").status_code == 415
    assert app_client.post("/api/jobs", data={"settings": "{}"}).status_code == 422
    assert app_client.post("/api/jobs", data={"sample": "../../etc/passwd"}).status_code == 404
    monkeypatch.setattr(api, "MAX_UPLOAD", 10)
    assert upload(app_client).status_code == 413
    monkeypatch.undo()
    assert app_client.get("/api/jobs").json() == []


def test_path_traversal_names_are_only_labels(app_client, tmp_path):
    view = analyzed(app_client, name="../../../escape.step")
    assert view["filename"] == "escape.step"
    assert not list(tmp_path.parent.glob("**/escape.step"))
    assert (tmp_path / "jobs" / view["id"] / "part.step").read_bytes() == STEP


def test_host_and_origin_checks(app_client):
    assert app_client.get("/api/health", headers={"host": "evil.example"}).status_code == 400
    assert app_client.get("/api/health", headers={"host": "127.0.0.1.evil.example:8765"}).status_code == 400
    assert app_client.get("/api/health", headers={"host": "localhost:8765"}).status_code == 200
    foreign = {"origin": "http://evil.example"}
    assert app_client.post("/api/jobs", data={"sample": "mm_plate"}, headers=foreign).status_code == 403
    assert app_client.delete("/api/tools/flat-1-4", headers={"origin": "null"}).status_code == 403
    cross = {"sec-fetch-site": "cross-site"}
    assert app_client.delete("/api/tools/flat-1-4", headers=cross).status_code == 403
    assert app_client.delete("/api/tools/flat-1-32", headers={"origin": BASE}).status_code == 204


# Persistence and report ------------------------------------------------------------------------


def test_jobs_survive_a_restart(tmp_path):
    with TestClient(make_app(tmp_path), base_url=BASE) as http:
        first = ready(http)
        second = ready(http)

    # Simulate a server that died mid-run.
    path = tmp_path / "jobs" / second["id"] / "job.json"
    state = json.loads(path.read_text())
    state["status"] = "generating"
    state["log"][-1]["status"] = "running"
    path.write_text(json.dumps(state))

    with TestClient(make_app(tmp_path), base_url=BASE) as http:
        restored = http.get(f"/api/jobs/{first['id']}").json()
        assert restored["status"] == "ready" and restored["exportable"]
        assert restored["programs"] == first["programs"] and restored["log"] == first["log"]
        assert http.get(f"/api/jobs/{first['id']}/toolpath").json()["segments"]
        assert http.get(f"/api/jobs/{first['id']}/export").status_code == 200
        broken = http.get(f"/api/jobs/{second['id']}").json()
        assert broken["status"] == "failed" and "server stopped" in broken["error"]
        assert broken["programs"] is None and not any(r["status"] == "running" for r in broken["log"])
        assert http.get(f"/api/jobs/{second['id']}/export").status_code == 409


def test_report_escapes_everything(tmp_path):
    evil = "<script>alert(1)</script>"
    part = make_part(metadata={evil: evil, "author": INJECTION},
                     findings=[Finding(severity="info", code="note", message=evil, source=evil)])

    def strategy(payload, call):
        plan = default_reply(schemas.StrategyPlan, payload)
        for op in plan.operations:
            op.rationale = evil
        plan.notes = evil
        return plan

    client = FakeClient({schemas.StrategyPlan: strategy})
    with TestClient(make_app(tmp_path, client, FakeKernel(part=part)), base_url=BASE) as http:
        view = ready(http, name="a<img src=x>.step")
        report = http.get(f"/api/jobs/{view['id']}/report").text
    assert "<script>" not in report and "<img" not in report
    assert "&lt;script&gt;" in report


# Real modules, rules mode ----------------------------------------------------------------------


def _real_modules_present() -> bool:
    try:
        from haascam.cam import baseline_plan, candidate_tools, generate, sanitize_plan, setup_sheet  # noqa: F401
        from haascam.geometry import load_part, suggest_orientation  # noqa: F401
        from haascam.validate import validate  # noqa: F401
    except ImportError:
        return False
    return all(importlib.util.find_spec(f"haascam.{m}") for m in ("geometry", "cam", "validate"))


@pytest.mark.skipif(not _real_modules_present(), reason="geometry, cam or validate has not landed yet")
@pytest.mark.parametrize("name", [s["name"] for s in samples.SAMPLES])
def test_end_to_end_sample_in_rules_mode(tmp_path, name):
    app = api.create_app(tmp_path, ai=AIClient(client=FakeClient(models_error=NO_AUTH)))
    with TestClient(app, base_url=BASE) as http:
        job = http.post("/api/jobs", data={"sample": name, "settings": "{}"}).json()["id"]
        view = wait(http, job, timeout=300)
        assert view["status"] == "analyzed", view["error"]
        assert http.get(f"/api/jobs/{job}/mesh").json()["positions"]
        assert http.get(f"/api/jobs/{job}/orientations").status_code == 200
        http.post(f"/api/jobs/{job}/generate")
        view = wait(http, job, timeout=300)
        assert view["status"] == "ready", view["error"]
        assert all(r["tier"] == "rules" and r["model"] is None for r in view["log"])

        feature_ids = {f["id"] for f in view["part"]["features"]}
        covered = {i for o in view["plan"]["operations"] for i in o["feature_ids"]}
        covered |= {u["feature_id"] for u in view["plan"]["unmachined"]}
        assert feature_ids <= covered
        programs = [view["programs"]["combined"], *view["programs"]["per_tool"]]
        assert len({p["name"] for p in programs}) == len(programs)
        assert http.get(f"/api/jobs/{job}/toolpath").json()["segments"]
        assert http.get(f"/api/jobs/{job}/report").status_code == 200

        view = acknowledge(http, view)
        errors = [f for f in view["findings"] if f["severity"] == "error"]
        print(f"\n{name}: {len(view['plan']['operations'])} ops, exportable={view['exportable']}, "
              f"errors={sorted({f['code'] for f in errors})}, "
              f"warnings={sorted({f['code'] for f in view['findings'] if f['severity'] == 'warning'})}, "
              f"unmachined={[u['feature_id'] for u in view['plan']['unmachined']]}")
        for mode in ("combined", "per_tool"):
            expected = 200 if view["exportable"] else 409
            assert http.get(f"/api/jobs/{job}/export?mode={mode}").status_code == expected
        assert view["exportable"] == (not errors)
        if name == "oversize_rail":
            assert any(f["code"].startswith("envelope-") for f in errors)
