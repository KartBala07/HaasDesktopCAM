"""Mock backend for developing the web UI, serving data shaped by haascam.models.

    uv run python tests/fixtures/ui/mock_server.py            # http://127.0.0.1:8791
    MOCK_AI=0 uv run python tests/fixtures/ui/mock_server.py  # "rules only" mode

Fixed jobs: demo-ready (warnings only), demo-errors, demo-analyzed, demo-running,
demo-failed, demo-big (about 50k lines). Nothing here is real CAM output.
"""

from __future__ import annotations

import io
import json
import math
import os
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import cadquery as cq  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from haascam import machine  # noqa: E402
from haascam.geometry import advisor  # noqa: E402
from haascam.geometry.preflight import SHORT_STICKOUT, stack_height  # noqa: E402
from haascam.models import (  # noqa: E402
    AgentTask, Calibration, CheckResult, Feature, Finding, JobSettings, Mesh, Operation,
    PartModel, Plan, Program, Segment, SetupStep, Tool, Unmachined, Validation,
)
from haascam.samples import SAMPLES  # noqa: E402
from haascam.stock import stock_plan, stock_size  # noqa: E402
from haascam.tools import default_tools  # noqa: E402

STATIC = ROOT / "haascam" / "static"
AI = os.environ.get("MOCK_AI", "1") != "0"

TOOLS: dict[str, Tool] = {t.id: t for t in default_tools()}
for _tid in ("spot-250-90", "drill-1-4", "flat-1-4"):
    TOOLS[_tid].calibration = Calibration(
        method="gauge_block", gauge_thickness=0.1, measured_length=2.3456,
        measured_diameter=TOOLS[_tid].diameter, runout=0.0004, calibrated_at="2026-12-20T15:04:00+00:00",
    )

# ---------------------------------------------------------------- geometry

LX, LY, H = 3.0, 2.0, 0.5
MARGIN, ALLOW = 0.25, 0.02
TOP = -ALLOW
HOLES = [(0.45, 0.45), (0.45, 1.55)]
BLIND = (2.65, 1.6)


def build_solid() -> cq.Shape:
    body = cq.Workplane("XY").box(LX, LY, H, centered=False)
    body = body.faces(">Z").edges().chamfer(0.04)
    pocket = (cq.Workplane("XY").workplane(offset=H - 0.25).center(1.55, 1.0)
              .rect(1.3, 1.1).extrude(0.3).edges("|Z").fillet(0.18))
    body = body.cut(pocket)
    step = cq.Workplane("XY").workplane(offset=H - 0.15).center(2.7, 0.35).rect(0.62, 0.72).extrude(0.2)
    body = body.cut(step)
    for x, y in HOLES:
        body = body.cut(cq.Workplane("XY").center(x, y).circle(0.125).extrude(H))
    body = body.cut(cq.Workplane("XY").workplane(offset=H - 0.3).center(*BLIND).circle(0.0625).extrude(0.35))
    return body.val()


def tessellate(shape: cq.Shape):
    shift = cq.Vector(MARGIN, MARGIN, TOP - H)
    shape = shape.translate(shift)
    positions: list[float] = []
    normals: list[float] = []
    ranges: list[tuple[int, int]] = []
    info = []
    first = 0
    for face in shape.Faces():
        verts, tris = face.tessellate(0.001, 0.15)
        for a, b, c in tris:
            pa, pb, pc = verts[a], verts[b], verts[c]
            n = (pb - pa).cross(pc - pa)
            n = n.normalized() if n.Length else cq.Vector(0, 0, 1)
            if face.wrapped.Orientation().name == "TopAbs_REVERSED":
                pb, pc, n = pc, pb, n * -1
            for p in (pa, pb, pc):
                positions.extend((round(p.x, 5), round(p.y, 5), round(p.z, 5)))
                normals.extend((n.x, n.y, n.z))
        ranges.append((first, len(tris)))
        first += len(tris)
        bb = face.BoundingBox()
        info.append((face.geomType(), bb))
    edges = []
    for edge in shape.Edges():
        steps = 1 if edge.geomType() == "LINE" else 36
        pts: list[float] = []
        for i in range(steps + 1):
            p = edge.positionAt(i / steps)
            pts.extend((round(p.x, 5), round(p.y, 5), round(p.z, 5)))
        edges.append(pts)
    return Mesh(positions=positions, normals=normals, face_ranges=ranges, edges=edges), info, shape.Volume()


MESH, FACES, VOLUME = tessellate(build_solid())


def faces_in(x0, x1, y0, y1, z0, z1) -> list[int]:
    """Face ids whose bounding box lies inside the given box (part coordinates)."""
    e = 1e-3
    out = []
    for i, (_, bb) in enumerate(FACES):
        if (bb.xmin >= x0 + MARGIN - e and bb.xmax <= x1 + MARGIN + e and bb.ymin >= y0 + MARGIN - e
                and bb.ymax <= y1 + MARGIN + e and bb.zmin >= z0 + TOP - H - e and bb.zmax <= z1 + TOP - H + e):
            out.append(i)
    return out


def features() -> list[Feature]:
    bottom = TOP - H
    out = []
    for n, (x, y) in enumerate(HOLES, 1):
        out.append(Feature(
            id=f"H{n}", kind="hole", label="Through hole, 0.250 dia", z_top=TOP, z_bottom=bottom, depth=H,
            through=True, diameter=0.25, center=(x + MARGIN, y + MARGIN),
            face_ids=faces_in(x - 0.126, x + 0.126, y - 0.126, y + 0.126, 0, H)))
    out.append(Feature(
        id="H3", kind="hole", label="Blind hole, 0.125 dia", z_top=TOP, z_bottom=TOP - 0.3, depth=0.3,
        diameter=0.125, center=(BLIND[0] + MARGIN, BLIND[1] + MARGIN),
        face_ids=faces_in(BLIND[0] - 0.07, BLIND[0] + 0.07, BLIND[1] - 0.07, BLIND[1] + 0.07, 0.15, H)))
    out.append(Feature(
        id="P1", kind="pocket", label="Pocket, 1.300 x 1.100", z_top=TOP, z_bottom=TOP - 0.25, depth=0.25,
        corner_radius=0.18, min_width=1.1, face_ids=faces_in(0.89, 2.21, 0.44, 1.56, 0.24, H)))
    out.append(Feature(
        id="S1", kind="step", label="Corner step, 0.610 x 0.710", z_top=TOP, z_bottom=TOP - 0.15, depth=0.15,
        open_sides=True, min_width=0.61, ambiguous=True,
        ambiguity="Sharp internal corner: an end mill will leave a radius there.",
        face_ids=faces_in(2.38, LX, 0, 0.72, H - 0.151, H - 0.039)))
    out.append(Feature(
        id="CH1", kind="chamfer", label="Top edge chamfer, 0.040", z_top=TOP, z_bottom=TOP - 0.04, depth=0.04,
        chamfer_width=0.04, face_ids=faces_in(-0.01, LX + 0.01, -0.01, LY + 0.01, H - 0.041, H)))
    out.append(Feature(
        id="C1", kind="contour", label="Outer contour", z_top=TOP, z_bottom=bottom, depth=H, through=True,
        face_ids=[i for i, (_, bb) in enumerate(FACES)
                  if abs(bb.zmin - bottom) < 1e-3 and bb.zlen > 0.2
                  and (bb.xlen < 1e-3 and (abs(bb.xmin - MARGIN) < 1e-3 or abs(bb.xmin - MARGIN - LX) < 1e-3)
                       or bb.ylen < 1e-3 and (abs(bb.ymin - MARGIN) < 1e-3 or abs(bb.ymin - MARGIN - LY) < 1e-3))]))
    return out


FEATURES = features()

# ---------------------------------------------------------------- g-code


class Post:
    """Just enough of a post to give line numbers and segments that agree with each other."""

    def __init__(self, number: int, title: str):
        self.lines = ["%", f"O{number:05d} ({title})", "(MOCK DATA - DO NOT CUT)", "(SETTING 9 MUST BE INCH)",
                      "G20", "G00 G90 G17 G40 G49 G80 G54"]
        self.segments: list[Segment] = []
        self.pos = (0.0, 0.0, 1.0)
        self.tool = 0

    def raw(self, text: str) -> int:
        self.lines.append(text)
        return len(self.lines)

    def change(self, tool: Tool, rpm: int):
        self.tool = tool.t
        self.raw("M05")
        self.raw("G53 G49 Z0.")
        self.raw(f"M00 (INSTALL T{tool.t} {tool.name.upper()[:30]} - SET H{tool.h:02d})")
        self.raw(f"T{tool.t} M06")
        self.pos = (self.pos[0], self.pos[1], 1.0)
        self.rpm = rpm
        self.fresh = True
        self.h = tool.h

    def start(self, x, y):
        self.move("rapid", x, y, self.pos[2], "G00 G90 G54 ")
        if self.fresh:
            self.raw(f"S{self.rpm} M03")
            self.move("rapid", x, y, 0.25, f"G43 H{self.h:02d} ")
            self.fresh = False

    def move(self, kind: str, x, y, z, prefix=None, feed=None):
        word = prefix if prefix is not None else ("G00 " if kind == "rapid" else "G01 ")
        tail = f" F{feed:.1f}" if feed else ""
        line = self.raw(f"{word}X{x:.4f} Y{y:.4f} Z{z:.4f}{tail}")
        self.segments.append(Segment(kind=kind, line=line, tool=self.tool, points=[*self.pos, x, y, z]))
        self.pos = (x, y, z)

    def arc(self, cx, cy, r, z_from, z_to, feed, turns=1):
        """Helical counter-clockwise arcs from angle 0."""
        for turn in range(turns):
            z1 = z_from + (z_to - z_from) * (turn + 1) / turns
            z0 = z_from + (z_to - z_from) * turn / turns
            line = self.raw(f"G03 X{cx + r:.4f} Y{cy:.4f} Z{z1:.4f} I{-r:.4f} J0.0000 F{feed:.1f}")
            pts: list[float] = []
            for i in range(37):
                a = 2 * math.pi * i / 36
                pts.extend((round(cx + r * math.cos(a), 4), round(cy + r * math.sin(a), 4),
                            round(z0 + (z1 - z0) * i / 36, 4)))
            self.segments.append(Segment(kind="feed", line=line, tool=self.tool, points=pts))
            self.pos = (cx + r, cy, z1)

    def drill(self, holes, z, r, q, feed):
        first = True
        for x, y in holes:
            if first:
                self.move("rapid", x, y, r)
                line = self.raw(f"G83 G98 Z{z:.4f} R{r:.4f} Q{q:.4f} F{feed:.1f}")
                first = False
            else:
                line_x = f"X{x:.4f} Y{y:.4f}"
                self.segments.append(Segment(kind="rapid", line=len(self.lines) + 1, tool=self.tool,
                                             points=[*self.pos, x, y, r]))
                self.pos = (x, y, r)
                line = self.raw(line_x)
            depth = r
            pts = [x, y, r]
            while depth > z + 1e-6:
                depth = max(z, depth - q)
                pts.extend((x, y, depth, x, y, r))
                if depth > z + 1e-6:
                    pts.extend((x, y, depth + 0.02))
            self.segments.append(Segment(kind="drill", line=line, tool=self.tool, points=pts))
        self.raw("G80")

    def end(self) -> str:
        for line in ("M05", "G53 G49 Z0.", "M30", "%"):
            self.raw(line)
        return "\n".join(self.lines) + "\n"


def op_block(post: Post, op: Operation):
    tool = TOOLS[op.tool_id]
    p = op.params
    post.raw(f"({op.id} {op.kind.upper().replace('_', ' ')})")
    cx, cy = 1.55 + MARGIN, 1.0 + MARGIN
    if op.kind in ("spot", "drill"):
        holes = [f.center for f in FEATURES if f.id in op.feature_ids and f.center]
        post.start(*holes[0])
        deep = TOP - (0.06 if op.kind == "spot" else (H + 0.09 if "H1" in op.feature_ids else 0.34))
        post.drill(holes, deep, 0.1, p.peck or 1.0, p.plunge)
    elif op.kind in ("pocket", "pocket_rest"):
        r = tool.diameter / 2
        post.start(cx + 0.15, cy)
        post.move("rapid", cx + 0.15, cy, 0.1)
        z = TOP
        post.move("plunge", cx + 0.15, cy, z, feed=p.plunge)
        while z > TOP - 0.25 + 1e-6:
            next_z = max(TOP - 0.25, z - p.stepdown)
            post.arc(cx, cy, 0.15, z, next_z, p.plunge, turns=2)
            hw, hh = 0.65 - r - 0.01, 0.55 - r - 0.01
            k = 1
            while k * p.stepover < hh + p.stepover:
                w = min(hw, 0.15 + k * p.stepover)
                v = min(hh, k * p.stepover)
                for x, y in ((cx + w, cy - v), (cx + w, cy + v), (cx - w, cy + v), (cx - w, cy - v), (cx + w, cy - v)):
                    post.move("feed", x, y, next_z, feed=p.feed)
                k += 1
            z = next_z
            post.move("feed", cx + 0.15, cy, z, feed=p.feed)
        post.move("rapid", post.pos[0], post.pos[1], 0.25)
    elif op.kind == "face":
        r = tool.diameter / 2
        x, z = MARGIN + 2.39 + r, TOP
        post.start(MARGIN + LX + 0.3, MARGIN - 0.2)
        post.move("rapid", MARGIN + LX + 0.3, MARGIN - 0.2, 0.1)
        while z > TOP - 0.15 + 1e-6:
            z = max(TOP - 0.15, z - p.stepdown)
            post.move("plunge", MARGIN + LX + 0.3, MARGIN - 0.2, z, feed=p.plunge)
            x = MARGIN + LX + 0.05
            y = MARGIN - 0.2
            while x > MARGIN + 2.39 + r:
                x = max(MARGIN + 2.39 + r, x - p.stepover)
                post.move("feed", x, y, z, feed=p.feed)
                y = MARGIN + 0.71 - r if y < MARGIN else MARGIN - 0.2
                post.move("feed", x, y, z, feed=p.feed)
            post.move("rapid", x, y, 0.1)
            post.move("rapid", MARGIN + LX + 0.3, MARGIN - 0.2, 0.1)
        post.move("rapid", post.pos[0], post.pos[1], 0.25)
    elif op.kind in ("contour", "chamfer"):
        r = tool.diameter / 2 if op.kind == "contour" else 0.03
        x0, y0, x1, y1 = MARGIN - r, MARGIN - r, MARGIN + LX + r, MARGIN + LY + r
        final = TOP - H - 0.02 if op.kind == "contour" else TOP - 0.07
        post.start(x0 - 0.1, y0 - 0.1)
        post.move("rapid", x0 - 0.1, y0 - 0.1, 0.1)
        z = TOP
        post.move("plunge", x0 - 0.1, y0 - 0.1, z, feed=p.plunge)
        tab_top = TOP - H + 0.06
        while z > final + 1e-6:
            z = max(final, z - (p.stepdown if op.kind == "contour" else 1))
            post.move("feed", x0, y0, z, feed=p.plunge)
            corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
            for (ax, ay), (bx, by) in zip(corners, corners[1:]):
                if op.kind == "contour" and z < tab_top:
                    length = math.hypot(bx - ax, by - ay)
                    ux, uy = (bx - ax) / length, (by - ay) / length
                    s, e = length / 2 - 0.15, length / 2 + 0.15
                    for d, h in ((s, z), (s, tab_top), (e, tab_top), (e, z)):
                        post.move("feed", ax + ux * d, ay + uy * d, h, feed=p.feed)
                post.move("feed", bx, by, z, feed=p.feed)
        post.move("rapid", post.pos[0], post.pos[1], 0.25)
    elif op.kind == "surface":
        rows, cols = 250, 200
        post.start(MARGIN, MARGIN)
        post.move("rapid", MARGIN, MARGIN, 0.1)
        for j in range(rows):
            y = MARGIN + LY * j / (rows - 1)
            for i in range(cols):
                t = i / (cols - 1)
                x = MARGIN + LX * (t if j % 2 == 0 else 1 - t)
                z = TOP - 0.02 - 0.05 * (1 + math.sin(x * 4) * math.cos(y * 5))
                post.move("feed", x, y, z, feed=p.feed)
        post.move("rapid", post.pos[0], post.pos[1], 0.25)


def operation(op_id, kind, feats, tool_id, material="acetal", why="", by="rules") -> Operation:
    params = TOOLS[tool_id].cutting[material].model_copy()
    if kind in ("drill", "spot") and not params.peck:
        params.peck = round(TOOLS[tool_id].diameter * 0.75, 4)
    return Operation(id=op_id, kind=kind, feature_ids=feats, tool_id=tool_id, params=params,
                     rationale=why, decided_by=by)


def default_operations(material: str) -> list[Operation]:
    by = "sonnet" if AI else "rules"
    return [
        operation("OP10", "spot", ["H1", "H2", "H3"], "spot-250-90", material, "Spot all three holes so the drills do not walk.", "rules"),
        operation("OP20", "drill", ["H1", "H2"], "drill-1-4", material, "Exact 1/4 in drill for both through holes.", by),
        operation("OP30", "drill", ["H3"], "drill-1-8", material, "Exact 1/8 in drill for the blind hole.", "rules"),
        operation("OP40", "pocket", ["P1"], "flat-1-4", material, "Largest end mill that enters and matches the 0.18 in corner radius.", by),
        operation("OP50", "face", ["S1"], "flat-1-4", material, "Same tool clears the corner step, so no extra tool change.", by),
        operation("OP60", "chamfer", ["CH1"], "chamfer-1-4-90", material, "90 degree mill for the 0.040 top chamfer.", "rules"),
        operation("OP70", "contour", ["C1"], "flat-1-4", material, "Profile last so the tabs hold the part for all other work.", "rules"),
    ]


def make_programs(ops: list[Operation], settings: JobSettings):
    def one(number: int, chosen: list[Operation], title: str):
        post = Post(number, title)
        last = None
        for op in chosen:
            if op.tool_id != last:
                post.change(TOOLS[op.tool_id], op.params.rpm)
                last = op.tool_id
            op_block(post, op)
        text = post.end()
        ids = list(dict.fromkeys(o.tool_id for o in chosen))
        minutes = sum(math.dist(s.points[i:i + 3], s.points[i + 3:i + 6]) / (140 if s.kind == "rapid" else 30)
                      for s in post.segments for i in range(0, len(s.points) - 3, 3))
        return Program(name=f"O{number:05d}.nc", number=number, tool_ids=ids, text=text,
                       est_minutes=round(minutes, 2)), post.segments

    combined, segments = one(settings.program_number, ops, "MOCK PLATE")
    per_tool = []
    for i, tid in enumerate(dict.fromkeys(o.tool_id for o in ops), 1):
        program, _ = one(settings.program_number + i, [o for o in ops if o.tool_id == tid], f"MOCK PLATE T{TOOLS[tid].t}")
        per_tool.append(program)
    return {"combined": combined, "per_tool": per_tool}, segments


def setup_sheet(ops: list[Operation]) -> list[SetupStep]:
    out = []
    used = list(dict.fromkeys(o.tool_id for o in ops))
    for number, tid in enumerate(used, 1):
        t = TOOLS[tid]
        warnings = []
        if not t.calibration.calibrated_at:
            warnings.append(f"T{t.t} is not calibrated. Measure its length before running.")
        if t.kind == "drill":
            warnings.append("Set spindle below the material limit; acetal chips can wrap on the drill.")
        out.append(SetupStep(
            tool_id=tid, t=t.t, h=t.h, d=t.d, title=f"Tool {number} of {len(used)}: T{t.t} {t.name}",
            steps=[
                "Raise the spindle fully and stop it (M05).",
                f"Seat the {t.shank_diameter} in ER11 collet in the nut, then insert the tool.",
                f"Set stickout to {t.stickout} in and tighten the nut with both wrenches.",
                "Place the 0.100 in gauge block on the stock top.",
                "Jog Z down until the block just slides under the tip.",
                f"Press TOOL OFFSET MEASURE for H{t.h:02d}, then subtract the gauge thickness.",
                f"Confirm H{t.h:02d} on the offsets page before pressing Cycle Start.",
            ],
            warnings=warnings, written_by="haiku" if AI else "rules"))
    return out


# ---------------------------------------------------------------- jobs

JOBS: dict[str, dict] = {}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def task(n, agent, name, tier, requested, reason, summary, status="done", seconds=0.4, tokens=(0, 0), error=None):
    if not AI:
        tier, tokens = "rules", (0, 0)
    model = {"sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"}.get(tier)
    rate = {"sonnet": (3, 15), "haiku": (0.8, 4)}.get(tier, (0, 0))
    return AgentTask(id=n, agent=agent, task=name, tier=tier, requested_tier=requested, model=model,
                     route_reason=reason, status=status, summary=summary, error=error, started_at=now(),
                     seconds=seconds, input_tokens=tokens[0], output_tokens=tokens[1],
                     cost_usd=round((tokens[0] * rate[0] + tokens[1] * rate[1]) / 1e6, 5))


def analysis_log():
    g = "Geometry & Preflight"
    return [
        task(1, g, "metadata_summary", "haiku", "haiku", "Short summary of file metadata.", "Inch-unit plate, one solid.", tokens=(812, 143), seconds=0.9),
        task(2, g, "unit_check", "rules", "haiku", "No credentials needed: the size is plausible for the declared unit.", "Declared INCH; size plausible.", seconds=0.01),
        task(3, g, "geometry_review", "sonnet", "sonnet", "1 feature is marked ambiguous.", "S1 is a corner step; left as classified.", tokens=(3921, 512), seconds=6.2),
    ]


def generate_log():
    c, a, o = "CAM Strategy & Tooling", "G-Code & Safety Auditor", "Operator Assistant"
    return analysis_log() + [
        task(4, c, "cam_strategy", "sonnet", "sonnet", "Strategy always runs on Sonnet.", "7 operations, 4 tools.", tokens=(9102, 1840), seconds=18.4),
        task(5, a, "syntax_review", "haiku", "haiku", "Mechanical syntax check.", "No syntax problems.", tokens=(2210, 96), seconds=1.1),
        task(6, a, "gcode_audit", "rules", "sonnet", "Audit always asks for Sonnet.", "Validator results only; no model audit.",
             status="fallback", seconds=30.0, error="Sonnet request timed out after 30 s."),
        task(7, o, "setup_sheet", "haiku", "haiku", "Rewording a deterministic sheet.", "Sheet reworded; numbering unchanged.", tokens=(1500, 640), seconds=2.0),
    ]


def new_job(job_id: str, filename: str, scenario: str, material: str = "acetal") -> dict:
    job = {
        "id": job_id, "filename": filename, "scenario": scenario, "created_at": now(),
        "settings": JobSettings(material=material), "phase": "analyzed", "until": 0.0,
        "ops": None, "acknowledged": [],
    }
    JOBS[job_id] = job
    return job


def start_ready(job: dict, ops: list[Operation] | None = None):
    job["ops"] = ops or default_operations(job["settings"].material)
    job["phase"] = "ready"
    job["programs"], job["segments"] = make_programs(job["ops"], job["settings"])
    job["tools"] = [TOOLS[tid].model_copy(deep=True) for tid in dict.fromkeys(o.tool_id for o in job["ops"])]


new_job("demo-analyzed", "mounting_plate.step", "warnings")
start_ready(new_job("demo-ready", "mounting_plate.step", "warnings"))
start_ready(new_job("demo-errors", "bad <b>name</b> plate.step", "errors"))
new_job("demo-failed", "broken.stp", "failed")["phase"] = "failed"
new_job("demo-running", "mounting_plate.step", "running")["phase"] = "generating"
_big = new_job("demo-big", "domed_knob.step", "big")
start_ready(_big, [operation("OP10", "surface", ["C1"], "ball-1-8", why="Raster the whole top with a ball mill.")])


def status_of(job: dict) -> str:
    if job["phase"] == "generating" and job["scenario"] == "running":
        return "generating"
    if job["until"] and time.monotonic() < job["until"]:
        return job["phase"]
    if job["phase"] == "analyzing":
        job["phase"], job["until"] = "analyzed", 0
    elif job["phase"] == "generating":
        job["until"] = 0
        start_ready(job)
    return job["phase"]


def part_for(job: dict) -> PartModel:
    scenario = job["scenario"]
    stock = (LX + 2 * job["settings"].margin_xy, LY + 2 * job["settings"].margin_xy, H + job["settings"].top_allowance)
    size = (LX, LY, H)
    metadata = {"product_name": "MOUNTING PLATE", "author": "shop", "schema": "AUTOMOTIVE_DESIGN", "originating_system": "CadQuery"}
    findings = [Finding(severity="warning", code="sharp-internal-corner", source="preflight", feature_id="S1",
                        message="The corner step has a sharp internal corner. The cutter will leave a 0.125 in radius; accept it or relieve the corner in CAD.")]
    if scenario == "errors":
        metadata["product_name"] = "<img src=x onerror=\"document.title='XSS'\">"
        metadata["author"] = "<script>document.title='XSS'</script>"
        size = (LX, LY, 2.4)
        stock = (LX + 0.5, LY + 0.5, 2.42)
        findings.append(Finding(severity="error", code="z-stack", source="preflight",
                                message="Fixture, stock, clearance and stickout come to 4.695 in but the spindle nose is at most 3.2 in above the table. Use a shorter part or a lower fixture."))
    return PartModel(filename=job["filename"], source_units="inch", metadata=metadata, solids=1, size=size,
                     stock=stock, volume=round(VOLUME, 4), features=FEATURES, mesh=MESH, findings=findings)


CHECK_NAMES = (
    "safe-start", "units", "work-offset", "tool-length", "spindle-range", "spindle-on", "feed-range",
    "travel", "outside-stock", "z-floor", "rapid-in-stock", "gouge", "leftover", "stepdown", "plunge",
    "loose-slug", "holder", "z-stack", "z-reach", "manual-change", "peck", "tabs", "outline-not-cut",
    "end-block", "comments", "no-coolant", "syntax", "arc", "drill-sidecut", "program-content",
)


def view(job_id: str) -> dict:
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "That job no longer exists.")
    status = status_of(job)
    out = {
        "id": job_id, "filename": job["filename"], "status": status, "error": None,
        "settings": job["settings"].model_dump(), "part": None, "review": None, "plan": None, "programs": None,
        "tools": None, "validation": None, "setup": [], "log": [], "findings": [], "acknowledged": job["acknowledged"], "exportable": False,
    }
    if status == "failed":
        out["error"] = "The STEP file could not be read: no solid bodies were found. Export the part as a solid and try again."
        out["log"] = []
        return out
    if status == "analyzing":
        out["log"] = [t.model_dump() for t in analysis_log()[:1]]
        out["log"][0]["status"] = "running"
        return out
    part = part_for(job)
    out["part"] = part.model_dump(exclude={"mesh"})
    out["review"] = {"summary": "A 3 x 2 x 0.5 in plate with two through holes, one blind hole, a rounded pocket, a corner step and a top chamfer. All reachable from above.",
                     "unit_note": "Sizes are consistent with the declared inch units.",
                     "ran_on": [{"tier": "haiku", "model": "claude-haiku-5-5"},
                                {"tier": "sonnet", "model": "claude-sonnet-5-6"}] if AI else []}
    findings = list(part.findings)
    if status in ("analyzed", "generating"):
        out["log"] = [t.model_dump() for t in (analysis_log() if status == "analyzed" else generate_log()[:5])]
        if status == "generating":
            out["log"][-1]["status"] = "running"
        out["findings"] = [f.model_dump() for f in findings]
        return out

    programs, segments = job["programs"], job["segments"]
    text = programs["combined"].text.split("\n")

    def line_of(prefix, start=0):
        return next((i + 1 for i in range(start, len(text)) if text[i].startswith(prefix)), 1)

    uncalibrated = [
        Finding(severity="warning", code="tool-uncalibrated", source="planner",
                message=f"T{t.t} {t.name} is not calibrated. Measure it and touch it off before cutting.")
        for t in job["tools"] if not t.calibration.calibrated_at
    ]
    if any(t != TOOLS.get(t.id) for t in job["tools"]):
        uncalibrated.append(Finding(severity="warning", code="tools-changed", source="planner",
                                    message="The tool library has changed since this plan was made. Generate again."))
    validator = [
        Finding(severity="info", code="tabs", source="validator", message="4 holding tabs stay on the outer profile. Trim them after machining."),
    ]
    if job["scenario"] == "errors":
        bad = line_of("G00 X", line_of("(OP40"))
        validator += [
            Finding(severity="error", code="rapid-in-stock", source="validator", op_id="OP40", line=bad,
                    program=programs["combined"].name, message=f"Line {bad}: a rapid move passes through remaining stock. Raise the clearance plane."),
            Finding(severity="error", code="gouge", source="validator", op_id="OP70", feature_id="C1",
                    line=line_of("G01", line_of("(OP70")), program=programs["combined"].name,
                    message="The tool cuts 0.012 in below the finished part surface."),
            Finding(severity="error", code="outside-stock", source="validator", line=6,
                    program=programs["per_tool"][1].name,
                    message="The cutter reaches 0.310 in beyond the stock. Clamps and vises are there."),
            Finding(severity="warning", code="outline-not-cut", source="validator",
                    message="The outline is not cut free of the stock. Cut it out by hand or add a contour."),
            Finding(severity="warning", code="leftover", source="validator", feature_id="S1", message="Up to 0.040 in of material is left in the corner step."),
        ]
    findings += validator + uncalibrated
    plan = Plan(operations=job["ops"], unmachined=[] if job["scenario"] != "errors" else [
        Unmachined(feature_id="S1", reason="No enabled tool can reach into the sharp corner.")])
    failed = {f.code for f in validator if f.severity != "info"}
    stats = {"min_z": -0.54, "max_rpm": max(o.params.rpm for o in job["ops"]), "min_rpm": min(o.params.rpm for o in job["ops"]),
             "max_feed": max(o.params.feed for o in job["ops"]), "cut_length": 214.7, "rapid_length": 41.2,
             "minutes": programs["combined"].est_minutes, "max_gouge": 0.0, "max_leftover": 0.004}
    validation = Validation(findings=validator, ok=not any(f.severity == "error" for f in validator), stats=stats,
                            segments=segments,
                            checks=[CheckResult(name=n, passed=n not in failed,
                                                detail="Passed." if n not in failed else "See the finding with this code.") for n in CHECK_NAMES])
    out["plan"] = plan.model_dump()
    out["tools"] = [t.model_dump() for t in job["tools"]]
    out["programs"] = {"combined": programs["combined"].model_dump(), "per_tool": [p.model_dump() for p in programs["per_tool"]]}
    out["validation"] = validation.model_dump(exclude={"segments"})
    out["setup"] = [s.model_dump() for s in setup_sheet(job["ops"])]
    out["log"] = [t.model_dump() for t in generate_log()]
    out["findings"] = [f.model_dump() for f in findings]
    out["exportable"] = (not any(f.severity == "error" for f in findings)
                         and all(f.code in job["acknowledged"] for f in findings if f.severity == "warning"))
    return out


# ---------------------------------------------------------------- http

app = FastAPI()
app.mount("/static", StaticFiles(directory=STATIC), name="static")


class StockPlanRequest(BaseModel):
    size: list[float] = Field(min_length=3, max_length=3)
    settings: JobSettings | None = None


def _validation_sentence(errors) -> str:
    parts = []
    for item in errors[:5]:
        where = ".".join(str(p) for p in item.get("loc", ()) if p not in ("body", "query", "path"))
        parts.append(f"{where}: {item.get('msg')}" if where else str(item.get("msg")))
    return "Invalid request. " + "; ".join(parts) + "."


@app.exception_handler(RequestValidationError)
async def bad_request(request: Request, exc: RequestValidationError):
    return JSONResponse({"detail": _validation_sentence(exc.errors())}, status_code=422)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"ai_available": AI, "ai_detail": "Using ANTHROPIC_API_KEY." if AI else "No API key found.",
            "models": {"sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"},
            "limits": {"x": 6, "y": 10, "z": 3, "rpm_min": 1500, "rpm_max": 15000, "feed_max": 140, "nose_to_table": 3.25},
            "workholding_defaults": machine.WORKHOLDING_DEFAULTS}


@app.post("/api/stock-plan")
def make_stock_plan(body: StockPlanRequest):
    settings = body.settings if body.settings is not None else JobSettings.model_validate({})
    try:
        return stock_plan(tuple(body.size), settings)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/samples")
def samples():
    return SAMPLES


@app.post("/api/jobs")
async def create(file: UploadFile | None = None, sample: str | None = Form(None), settings: str = Form("{}")):
    if file is not None:
        head = await file.read(64)
        if not head.startswith(b"ISO-10303-21"):
            raise HTTPException(400, "That is not a STEP file: the ISO-10303-21 header is missing.")
        name = file.filename
    else:
        name = f"{sample}.step"
    job_id = f"job{len(JOBS) + 1}"
    job = new_job(job_id, name, "warnings")
    job["settings"] = JobSettings(**json.loads(settings))
    job["phase"], job["until"] = "analyzing", time.monotonic() + 1.5
    return {"id": job_id}


@app.get("/api/jobs")
def jobs():
    return [{"id": j["id"], "filename": j["filename"], "status": status_of(j), "created_at": j["created_at"]} for j in JOBS.values()]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    return view(job_id)


@app.patch("/api/jobs/{job_id}/settings")
def patch(job_id: str, settings: JobSettings):
    view(job_id)
    job = JOBS[job_id]
    job.update(settings=settings, phase="analyzing", until=time.monotonic() + 1.5, ops=None, acknowledged=[])
    return view(job_id)


@app.get("/api/jobs/{job_id}/stock-plan")
def job_stock_plan(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "That job no longer exists.")
    if status_of(job) in ("failed", "analyzing"):
        raise HTTPException(409, "The part has not been analyzed yet.")
    return stock_plan(part_for(job).size, job["settings"])


UP_AXES = ("+Z", "-Z", "+X", "-X", "+Y", "-Y")
ORIENT_EXTENT = {"+Z": (0, 1, 2), "-Z": (0, 1, 2), "+X": (2, 1, 0), "-X": (2, 1, 0), "+Y": (0, 2, 1), "-Y": (0, 2, 1)}
ORIENT_HIDDEN = {"+Z": set(), "-Z": {1}, "+X": {2, 3}, "-X": {2, 3}, "+Y": {4}, "-Y": {4, 5}}
ORIENT_UNREACHABLE = {"+Z": 0, "-Z": 1, "+X": 2, "-X": 2, "+Y": 2, "-Y": 2}
ORIENT_RATIO = {"+Z": 0.0, "-Z": 0.0, "+X": 6.0, "-X": 6.0, "+Y": 4.0, "-Y": 4.0}


def fits_machine(size, block, settings: JobSettings) -> bool:
    return bool(
        all(s <= t + 1e-6 for s, t in zip(size, machine.TRAVEL))
        and block[0] <= machine.TRAVEL[0] + 1e-6
        and block[1] <= machine.TRAVEL[1] + 1e-6
        and stack_height(block[2], settings, SHORT_STICKOUT) <= machine.SPINDLE_NOSE_MAX + 1e-6
    )


def orientation_rows(size, settings: JobSettings) -> list[dict]:
    extents = {axis: tuple(round(size[i], 6) for i in ORIENT_EXTENT[axis]) for axis in UP_AXES}
    min_height = min(extent[2] for extent in extents.values())
    rows = []
    for axis in UP_AXES:
        extent = extents[axis]
        setups, _, _ = advisor.setup_cover(axis, ORIENT_HIDDEN, settings.workholding)
        ratio = ORIENT_RATIO[axis]
        for rotate_z in (0, 90):
            turned = (extent[1], extent[0], extent[2]) if rotate_z else extent
            block = stock_size(turned, settings)
            fits = fits_machine(turned, block, settings)
            lowest = abs(turned[2] - round(min_height, 6)) <= 2e-6
            rows.append({
                "up_axis": axis,
                "rotate_z": rotate_z,
                "size": turned,
                "fits": fits,
                "unreachable_count": ORIENT_UNREACHABLE[axis],
                "setups": setups,
                "thin_wall_ratio": ratio,
                "stock": block,
                "up_face": axis,
                "down_face": advisor.OPPOSITE[axis],
                "reasons": advisor.reasons(
                    setups=setups,
                    unreachable_count=ORIENT_UNREACHABLE[axis],
                    height=turned[2],
                    lowest=lowest,
                    fits=fits,
                    workholding=settings.workholding,
                ),
                "cautions": advisor.cautions(ratio, set()),
                "recommended": False,
            })

    def band(value: float) -> int:
        return 0 if value <= 4 else 1 if value <= 8 else 2

    rows.sort(key=lambda r: (
        not r["fits"],
        r["setups"],
        r["unreachable_count"],
        band(r["thin_wall_ratio"]),
        round(r["size"][2], 4),
        -round(r["size"][0] * r["size"][1], 4),
        r["up_axis"] != "+Z",
        UP_AXES.index(r["up_axis"]),
        r["rotate_z"],
    ))
    for i, row in enumerate(rows):
        row["recommended"] = bool(i == 0 and row["fits"])
    return rows


@app.get("/api/jobs/{job_id}/orientations")
def orientations(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "That job no longer exists.")
    return orientation_rows(part_for(job).size, job["settings"])


@app.get("/api/jobs/{job_id}/mesh")
def mesh(job_id: str):
    view(job_id)
    return MESH


@app.post("/api/jobs/{job_id}/generate")
def generate(job_id: str):
    view(job_id)
    JOBS[job_id].update(phase="generating", until=time.monotonic() + 2.0, acknowledged=[])
    return view(job_id)


@app.put("/api/jobs/{job_id}/operations")
def operations(job_id: str, ops: list[Operation]):
    view(job_id)
    for op in ops:
        if op.params.rpm > 15000:
            op.params.rpm = 15000
    start_ready(JOBS[job_id], ops)
    return view(job_id)


@app.get("/api/jobs/{job_id}/toolpath")
def toolpath(job_id: str):
    view(job_id)
    return {"segments": JOBS[job_id].get("segments", [])}


@app.post("/api/jobs/{job_id}/acknowledge")
async def acknowledge(job_id: str, request: Request):
    view(job_id)
    JOBS[job_id]["acknowledged"] = (await request.json())["codes"]
    return view(job_id)


@app.get("/api/jobs/{job_id}/export")
def export(job_id: str, mode: str = "combined"):
    data = view(job_id)
    if not data["exportable"]:
        raise HTTPException(409, "Export is blocked: fix the errors and acknowledge the warnings first.")
    programs = JOBS[job_id]["programs"]
    if mode == "combined":
        program = programs["combined"]
        return Response(program.text, media_type="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="{program.name}"'})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for program in programs["per_tool"]:
            archive.writestr(program.name, program.text)
    return Response(buffer.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="programs.zip"'})


@app.get("/api/jobs/{job_id}/report")
def report(job_id: str):
    return HTMLResponse("<!doctype html><title>Report</title><p>Mock report.</p>",
                        headers={"Content-Disposition": 'attachment; filename="report.html"'})


@app.post("/api/jobs/{job_id}/ask")
async def ask(job_id: str, request: Request):
    question = (await request.json())["question"]
    if "fail" in question.lower():
        raise HTTPException(502, "The assistant could not answer right now. Try again.")
    tier = "rules" if not AI else ("sonnet" if any(w in question.lower() for w in ("speed", "feed", "alarm", "crash", "depth")) else "haiku")
    return {"answer": "Touch off each tool on the gauge block placed on the stock top, then subtract the block thickness from the H offset.",
            "tier": tier, "model": {"sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"}.get(tier)}


@app.get("/api/tools")
def tools():
    return list(TOOLS.values())


@app.post("/api/tools")
def add_tool(tool: Tool):
    TOOLS[tool.id] = tool
    return tool


@app.put("/api/tools/{tool_id}")
def save_tool(tool_id: str, tool: Tool):
    TOOLS[tool_id] = tool
    return tool


@app.delete("/api/tools/{tool_id}")
def delete_tool(tool_id: str):
    TOOLS.pop(tool_id, None)
    return {"ok": True}


@app.post("/api/tools/{tool_id}/calibrate")
def calibrate(tool_id: str, calibration: Calibration):
    TOOLS[tool_id].calibration = calibration
    return TOOLS[tool_id]


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("MOCK_PORT", "8791")), log_level="warning")
