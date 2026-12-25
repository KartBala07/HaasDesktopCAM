"""Contract types shared by every module (DESIGN.md section 4).

All lengths are inches, angles are degrees, feeds are in/min.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

XY = tuple[float, float]
Ring = list[XY]  # closed implicitly, the first point is not repeated

Material = Literal["wax", "acetal", "hdpe", "acrylic", "abs"]
Severity = Literal["error", "warning", "info"]


class Poly(BaseModel):
    outer: Ring
    holes: list[Ring] = []


class Finding(BaseModel):
    severity: Severity
    code: str  # stable kebab-case, e.g. "spindle-over-max"
    message: str  # plain language, says what to do
    source: str  # "preflight" | "planner" | "validator" | agent name
    feature_id: str | None = None
    op_id: str | None = None
    line: int | None = None  # 1-based G-code line
    program: str | None = None


class CheckResult(BaseModel):
    name: str
    passed: bool
    detail: str


class JobSettings(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    material: Material = "acetal"
    workholding: Literal["board", "vise"] = "board"
    grip_depth: float = Field(0.2, gt=0, le=1)  # stock held below the jaw tops, vise only
    up_axis: Literal["+Z", "-Z", "+X", "-X", "+Y", "-Y"] = "+Z"  # model direction that points up
    rotate_z: Literal[0, 90] = 0
    margin_xy: float = Field(0.35, ge=0, le=3)  # stock beyond part on each side
    top_allowance: float = Field(0.02, ge=0, le=1)
    fixture_height: float = Field(0.5, gt=0, le=3)  # table to stock bottom, includes spoilboard
    spoilboard_thickness: float = Field(0.25, gt=0, le=2)
    clearance_z: float = Field(0.25, gt=0, le=2)  # rapid plane above Z0
    retract_z: float = Field(0.1, gt=0, le=1)  # R plane above Z0
    output_units: Literal["inch", "mm"] = "inch"
    tabs: int = Field(4, ge=0, le=12)  # 0 disables
    tab_width: float = Field(0.15, gt=0, le=1)
    tab_height: float = Field(0.06, gt=0, le=0.5)
    program_number: int = Field(1001, ge=1, le=8999)  # 9xxx is reserved for macros
    emit_m06: bool = True  # False drops T/M06 after the pause, if the control alarms on M06
    spot_drill: bool = True

    @model_validator(mode="after")
    def _planes(self) -> JobSettings:
        if self.clearance_z <= self.retract_z:
            raise ValueError("clearance_z must be greater than retract_z")
        if self.workholding == "board" and self.fixture_height < self.spoilboard_thickness:
            raise ValueError("fixture_height includes the spoilboard, so it cannot be less than spoilboard_thickness")
        return self


class Feature(BaseModel):
    id: str  # "H1","P1","S1","C1","CH1","F1","X1"
    kind: Literal["hole", "pocket", "step", "contour", "chamfer", "surface", "unreachable"]
    label: str  # "Through hole, 0.250 dia"
    z_top: float
    z_bottom: float
    depth: float
    through: bool = False
    diameter: float | None = None
    center: XY | None = None
    cone_angle: float | None = None  # countersink / drill point
    counterbore_of: str | None = None
    corner_radius: float | None = None  # smallest internal vertical corner; None if none
    min_width: float | None = None  # narrowest channel the cutter must enter
    region: list[Poly] = []  # area to clear, G54 XY. contour: part silhouette
    open_sides: bool = False  # step / open pocket
    edges: list[list[XY]] = []  # chamfer: polylines of the lower/outer edges (section 5)
    chamfer_width: float | None = None
    face_ids: list[int] = []  # indexes into Mesh.face_ranges for highlighting
    ambiguous: bool = False
    ambiguity: str | None = None


class Mesh(BaseModel):
    positions: list[float]  # flat xyz, G54 frame, non-indexed triangles
    normals: list[float]
    face_ranges: list[tuple[int, int]]  # (first_triangle, triangle_count) per CAD face
    edges: list[list[float]]  # CAD edges as flat xyz polylines


class PartModel(BaseModel):  # picklable, holds no OCC objects
    filename: str
    source_units: str  # as declared in the STEP file: "mm","inch",...
    metadata: dict[str, str]  # product name, author, schema, originating system
    solids: int
    size: tuple[float, float, float]  # oriented part bbox
    stock: tuple[float, float, float]
    volume: float
    features: list[Feature]
    mesh: Mesh
    findings: list[Finding]  # preflight


class CuttingData(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    rpm: int = Field(gt=0)
    feed: float = Field(gt=0)
    plunge: float = Field(gt=0)
    stepdown: float = Field(gt=0)
    stepover: float = Field(ge=0)  # absolute, inches; 0 for drills
    peck: float | None = Field(None, gt=0)


class Calibration(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    measured_diameter: float | None = Field(None, gt=0)
    measured_length: float | None = None  # what the operator entered as H geometry
    runout: float | None = Field(None, ge=0)
    method: Literal["paper", "gauge_block", "touch_probe"] | None = None
    gauge_thickness: float | None = Field(None, ge=0)
    calibrated_at: str | None = None  # ISO time
    notes: str = ""


class Tool(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    id: str = Field(min_length=1)
    name: str
    kind: Literal["flat", "ball", "chamfer", "spot", "drill"]
    diameter: float = Field(gt=0)
    shank_diameter: float = Field(gt=0)
    flutes: int = Field(ge=1, le=12)
    flute_length: float = Field(gt=0)
    stickout: float = Field(gt=0)
    tip_angle: float | None = Field(None, gt=0, lt=180)  # drill/spot/chamfer included angle
    tip_diameter: float = Field(0.0, ge=0)  # chamfer flat
    t: int = Field(ge=1, le=200)  # Haas slots
    h: int = Field(ge=1, le=200)
    d: int = Field(ge=1, le=200)
    cutting: dict[Material, CuttingData]
    calibration: Calibration = Calibration()
    enabled: bool = True


class Operation(BaseModel):
    id: str  # "OP10","OP20",...
    kind: Literal[
        "face", "spot", "drill", "bore", "pocket", "pocket_rest", "contour", "chamfer", "surface"
    ]
    feature_ids: list[str]
    tool_id: str
    params: CuttingData
    rationale: str = ""
    decided_by: Literal["sonnet", "haiku", "rules"] = "rules"


class Unmachined(BaseModel):
    feature_id: str
    reason: str


class Plan(BaseModel):
    operations: list[Operation]
    unmachined: list[Unmachined] = []
    findings: list[Finding] = []

    @computed_field
    @property
    def tool_changes(self) -> int:
        """Number of tool switches between consecutive operations (the first load is not counted)."""
        ops = self.operations
        return sum(1 for a, b in zip(ops, ops[1:]) if a.tool_id != b.tool_id)


class Program(BaseModel):
    name: str  # "O01001.nc"
    number: int
    tool_ids: list[str]
    text: str
    est_minutes: float


class Segment(BaseModel):  # from the VALIDATOR's parse of the text
    kind: Literal["rapid", "feed", "plunge", "drill"]
    line: int
    tool: int  # T number
    points: list[float]  # flat xyz polyline, inches


class Validation(BaseModel):
    findings: list[Finding]
    ok: bool  # no errors
    # min_z,max_rpm,min_rpm,max_feed,cut_length,rapid_length,minutes,max_gouge,max_leftover
    stats: dict[str, float]
    segments: list[Segment]
    checks: list[CheckResult]  # every check, passed or not


class SetupStep(BaseModel):
    tool_id: str
    t: int
    h: int
    d: int
    title: str
    steps: list[str]
    warnings: list[str]
    written_by: str


class AgentTask(BaseModel):  # one row of the execution log
    id: int
    agent: Literal[
        "Geometry & Preflight",
        "CAM Strategy & Tooling",
        "G-Code & Safety Auditor",
        "Operator Assistant",
    ]
    task: str
    tier: Literal["sonnet", "haiku", "rules"]  # what actually ran
    requested_tier: Literal["sonnet", "haiku"]
    model: str | None  # model id reported by the API
    route_reason: str
    status: Literal["running", "done", "failed", "fallback"]
    summary: str = ""
    error: str | None = None
    started_at: str
    seconds: float = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0
