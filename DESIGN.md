# Haas Desktop Mill CAM: design contract

STEP in, Haas G-code out, for a 3-axis Haas Desktop Mill cutting wax and plastics.
This file is the contract between modules. If code and this file disagree, fix one of them; do not work around it.

## 1. Principles

1. **Deterministic kernel, AI judgement.** Geometry, toolpaths, posting and the safety gate are ordinary tested code. Claude agents make bounded choices (strategy, tools, parameters, interpretation, audit) as structured output. No model output is ever pasted into a G-code file.
2. **The validator has the last word.** It reads the final G-code *text*, never the CAM data structures. An agent can add findings; it can never remove or downgrade a validator finding.
3. **Errors block export.** Warnings need an explicit acknowledgement. There is no override for errors.
4. **Honest logs.** Every agent task records how it ran: `sonnet`, `haiku` or `rules` (no model call), with the model id the API reported. With no credentials the whole app works in `rules` mode and says so everywhere. Never log a model that was not called.
5. **Inches inside.** OCC gives mm; geometry converts once at its boundary. Everything after is inches. The post converts to mm if G21 output is selected.
6. **Never drop anything silently.** A feature that is not machined must appear in `Plan.unmachined` with a reason, and in the UI and report.

## 2. Coordinates

- After orientation, part frame = **G54 frame**: X0 Y0 at the front-left corner of the *stock*, Z0 at the *stock top*. All cutting Z is negative.
- Part placed at `(margin_xy, margin_xy)`; part top at `Z = -top_allowance`; part bottom at `Z = -(top_allowance + part_height)`; stock bottom = part bottom (no bottom allowance).
- Under the stock is a sacrificial board, `spoilboard_thickness` (default 0.25). Through cuts may go at most `breakthrough` (default 0.02, plus drill-point length for drills) below stock bottom. Never deeper than the spoilboard minus 0.05.

## 3. Layout and ownership

```
haascam/
  models.py        contract types (section 4)            foundation
  machine.py       limits, constants, unit helpers       foundation
  materials.py     wax/acetal/hdpe/acrylic/abs data      foundation
  tools.py         tool library, calibration, store      foundation
  samples.py       generates sample STEP parts           foundation
  geometry/        STEP -> PartModel, features, preflight   geometry
  cam/             baseline plan, sanitize, toolpaths, post, setup sheet   cam
  validate/        G-code parser, simulator, checks      validator
  agents/          client, router, agents, orchestrator, run log   agents
  api.py jobs.py report.py                               agents
  static/          index.html, css, js, vendor/three     frontend
tests/             one test module per package
samples/*.step     generated, committed
data/              runtime (gitignored): tools.json, jobs/
```
Only edit files you own. `uv run` for everything. No Node on this machine: frontend is plain ES modules, no build step, no CDN at runtime.

## 4. Contract types (`haascam/models.py`, pydantic v2)

All lengths in inches, angles in degrees, feeds in in/min. `XY = tuple[float, float]`, `Ring = list[XY]` (closed implicitly, not repeated), `Poly = {outer: Ring, holes: list[Ring]}`.

```python
Material = Literal["wax", "acetal", "hdpe", "acrylic", "abs"]
Severity = Literal["error", "warning", "info"]

class Finding(BaseModel):
    severity: Severity
    code: str                 # stable kebab-case, e.g. "spindle-over-max"
    message: str              # plain language, says what to do
    source: str               # "preflight" | "planner" | "validator" | agent name
    feature_id: str | None = None
    op_id: str | None = None
    line: int | None = None   # 1-based G-code line
    program: str | None = None

class JobSettings(BaseModel):
    material: Material = "acetal"
    up_axis: Literal["+Z","-Z","+X","-X","+Y","-Y"] = "+Z"   # model direction that points up
    rotate_z: Literal[0, 90] = 0
    margin_xy: float = 0.35         # stock beyond part on each side; must exceed the outline cutter + 0.05 so a frame remains for the tabs
    top_allowance: float = 0.02
    fixture_height: float = 0.5     # table to stock bottom, includes spoilboard
    spoilboard_thickness: float = 0.25
    clearance_z: float = 0.25       # rapid plane above Z0
    retract_z: float = 0.1          # R plane above Z0
    output_units: Literal["inch","mm"] = "inch"
    tabs: int = 4                   # 0 disables
    tab_width: float = 0.15
    tab_height: float = 0.06
    program_number: int = 1001      # 1..8999 (9xxx is reserved for macros)
    emit_m06: bool = True           # see section 9
    spot_drill: bool = True
    # field constraints: all >0 where sensible, clearance_z > retract_z

class Feature(BaseModel):
    id: str                          # "H1","P1","S1","C1","CH1","F1","X1"
    kind: Literal["hole","pocket","step","contour","chamfer","surface","unreachable"]
    label: str                       # "Through hole, 0.250 dia"
    z_top: float; z_bottom: float; depth: float
    through: bool = False
    diameter: float | None = None
    center: XY | None = None
    cone_angle: float | None = None  # countersink / drill point
    counterbore_of: str | None = None
    corner_radius: float | None = None   # smallest internal vertical corner; None if none
    min_width: float | None = None       # narrowest channel the cutter must enter
    region: list[Poly] = []          # area to clear, G54 XY. contour: part silhouette
    open_sides: bool = False         # step / open pocket
    edges: list[list[XY]] = []       # chamfer: polylines of the lower/outer edges, see section 5
    chamfer_width: float | None = None
    face_ids: list[int] = []         # indexes into Mesh.face_ranges for highlighting
    ambiguous: bool = False
    ambiguity: str | None = None

class Mesh(BaseModel):
    positions: list[float]           # flat xyz, G54 frame, non-indexed triangles
    normals: list[float]
    face_ranges: list[tuple[int,int]]  # (first_triangle, triangle_count) per CAD face
    edges: list[list[float]]         # CAD edges as flat xyz polylines

class PartModel(BaseModel):          # picklable, holds no OCC objects
    filename: str
    source_units: str                # as declared in the STEP file: "mm","inch",...
    metadata: dict[str, str]         # product name, author, schema, originating system
    solids: int
    size: tuple[float,float,float]   # oriented part bbox
    stock: tuple[float,float,float]
    volume: float
    features: list[Feature]
    mesh: Mesh
    findings: list[Finding]          # preflight

class CuttingData(BaseModel):
    rpm: int; feed: float; plunge: float
    stepdown: float; stepover: float     # stepover absolute, inches
    peck: float | None = None

class Calibration(BaseModel):
    measured_diameter: float | None = None
    measured_length: float | None = None  # what the operator entered as H geometry
    runout: float | None = None
    method: Literal["paper","gauge_block","touch_probe"] | None = None
    gauge_thickness: float | None = None
    calibrated_at: str | None = None     # ISO time
    notes: str = ""

class Tool(BaseModel):
    id: str
    name: str
    kind: Literal["flat","ball","chamfer","spot","drill"]
    diameter: float; shank_diameter: float; flutes: int
    flute_length: float; stickout: float
    tip_angle: float | None = None       # drill/spot/chamfer included angle
    tip_diameter: float = 0.0            # chamfer flat
    t: int; h: int; d: int               # Haas slots 1..200
    cutting: dict[Material, CuttingData]
    calibration: Calibration = Calibration()
    enabled: bool = True

class Operation(BaseModel):
    id: str                              # "OP10","OP20",...
    kind: Literal["face","spot","drill","bore","pocket","pocket_rest","contour","chamfer","surface"]
    feature_ids: list[str]
    tool_id: str
    params: CuttingData
    rationale: str = ""
    decided_by: Literal["sonnet","haiku","rules"] = "rules"

class Unmachined(BaseModel):
    feature_id: str; reason: str

class Plan(BaseModel):
    operations: list[Operation]
    unmachined: list[Unmachined] = []
    findings: list[Finding] = []
    @property tool_changes -> int        # count of tool switches

class Program(BaseModel):
    name: str                            # "O01001.nc"
    number: int
    tool_ids: list[str]
    text: str
    est_minutes: float

class Segment(BaseModel):                # from the VALIDATOR's parse of the text
    kind: Literal["rapid","feed","plunge","drill"]
    line: int
    tool: int                            # T number
    points: list[float]                  # flat xyz polyline, inches

class Validation(BaseModel):
    findings: list[Finding]
    ok: bool                             # no errors
    stats: dict[str, float]              # min_z,max_rpm,min_rpm,max_feed,cut_length,rapid_length,minutes,max_gouge,max_leftover
    segments: list[Segment]
    checks: list[CheckResult]            # {name, passed, detail} every check, passed or not

class SetupStep(BaseModel):
    tool_id: str; t: int; h: int; d: int
    title: str; steps: list[str]; warnings: list[str]; written_by: str

class AgentTask(BaseModel):              # one row of the execution log
    id: int
    agent: Literal["Geometry & Preflight","CAM Strategy & Tooling","G-Code & Safety Auditor","Operator Assistant"]
    task: str
    tier: Literal["sonnet","haiku","rules"]   # what actually ran
    requested_tier: Literal["sonnet","haiku"]
    model: str | None                    # model id reported by the API
    route_reason: str
    status: Literal["running","done","failed","fallback"]
    summary: str = ""
    error: str | None = None
    started_at: str; seconds: float = 0
    input_tokens: int = 0; output_tokens: int = 0; cost_usd: float = 0
```

## 5. Module interfaces

**geometry** `load_part(path, settings) -> PartModel`. Runs OCC in a spawned child process with a 120 s timeout, so a malformed file cannot take the server down; raises `StepError(message)`.
- Multiple solids: fuse if touching, else error finding `multiple-solids`.
- Also `suggest_orientation(path, settings) -> list[{up_axis, rotate_z, size, fits, unreachable_count}]`, best first.
- Features: `hole` (axis within 0.5 deg of Z, full 360 deg cylinder(s), coaxial stacks linked with `counterbore_of`; conical entry sets `cone_angle`); `pocket` (upward horizontal floor enclosed by walls); `step` (upward horizontal floor open on a side); `contour` (exactly one, the outer silhouette, always present); `chamfer` (planar/conical face between top-side edges at 30 to 60 deg; `edges` = the LOWER/outer edge polylines, so the V-tool flank is tangent there; `z_top/z_bottom` give its extent); `surface` (other upward non-horizontal faces visible from +Z); `unreachable` (faces that point down and are not the part bottom, side holes, floors covered by material above).
- `corner_radius` from vertical cylindrical wall faces; `min_width` from largest inscribed opening of the region.
- `ambiguous=True` with a reason when classification is uncertain (partial cylinders, tapered walls, a chamfer that could be draft, sharp internal corners...).
- Preflight codes: `envelope-x/y/z` (error), `envelope-tool-clearance` (warning: stock plus largest cutter radius exceeds travel), `z-stack-tight` / `z-stack` (section 9), `undercut`, `side-feature`, `sharp-internal-corner`, `units-suspect` (tiny/huge part), `multiple-solids`, `not-solid`.
- Chordal tolerance 0.0005 in.

**cam**
- `baseline_plan(part, tools, settings) -> Plan` rule-based; always computed first.
- `candidate_tools(feature, tools, settings) -> list[{tool_id, op_kind, ok, reason}]` used in agent prompts.
- `sanitize_plan(plan, baseline, part, tools, settings) -> Plan` every agent plan passes through it. Clamps parameters to limits (section 6) and to at most the library values x1.25 (rpm, feed) / x1.0 (stepdown, peck); rejects an incompatible tool; restores any machinable feature the agent dropped, from the baseline; groups same-tool operations when order allows; every correction adds a finding.
- Order: fewest manual tool loads that satisfies these constraints: face first; spot before drill of the same hole; coarse before fine on the same feature (pocket before pocket_rest, flat rough before ball); drill before the bore that finishes the same hole; clearing before anything that needs the clearance; through cuts that could free material late; contour LAST (the tabs hold the part). Ties keep the order face, spot, drill, bore/pocket, rest, surface, chamfer, contour.
- `generate(part, plan, tools, settings, mode="combined"|"per_tool") -> list[Program]`.
- `setup_sheet(plan, tools, settings) -> list[SetupStep]` deterministic; the operator agent may reword it, not renumber it.

**No-gouge construction.** `forbidden(z)` = XY projection of all part material above z (shapely, from the mesh). At cutting depth z a flat tool's centre must stay outside `forbidden(z).buffer(r)`. Every clearing and contour path derives from this, so islands, bosses and neighbouring features are respected for free.

Toolpaths: entry is helix or ramp (<=3 deg) in enclosed areas, from outside the stock in open ones, never a straight plunge with a flat end mill. A ball end mill may go straight down at plunge feed when the bite is at most 0.18 x D. Climb milling. Pockets leave 0.010 on walls and finish at full depth in steps. Largest cutter that enters, then a rest pass with a smaller one if corners need it. Contour ramps down in steps and lifts over tabs on every pass deeper than tab top. Surface = ball raster, drop-cutter on a height map. Holes: matching drill within 0.002 in, else helical bore with an end mill <= 0.8 x diameter, else unmachined.

**validate** `validate(programs, part, tools, settings) -> Validation`. Independent of `cam`: must not import it. Own parser for the Haas subset we emit; any unknown word or code is an error. Then a modal-state walk and a height-map simulation (0.01 in grid) of stock removal. Checks (all listed in `checks`):
`safe-start`, `units`, `work-offset` (G54 before motion), `tool-length` (G43 Hn, n = tool's H, before any Z move below clearance), `spindle-range`, `spindle-on` before cutting, `feed-range` (0 < F <= 140), `travel` (XY extents and Z span against the envelope), `z-floor` (never below spoilboard limit), `rapid-in-stock` (rapid through remaining material), `gouge` (tool below finished part surface by > 0.003), `leftover` (warning: material left above the finished part), `holder` (tool/collet body vs remaining stock when depth exceeds flute length or stickout), `z-stack` and `z-reach` (section 9), `manual-change` (spindle stopped, Z retracted, M00 and comment before each tool), `peck` (hole deeper than 3 x dia uses G83), `stepdown` (axial depth of material removed within the dry cap), `plunge` (no end mill fed steeply down into stock), `loose-slug` (warning: a through cut frees an interior piece), `outside-stock` (cutter edge more than its diameter + 0.10 in outside the stock while below clearance: clamps are not modelled), `outline-not-cut` (warning), `tabs`, `end-block`, `comments` (ASCII, no nested parens), `no-coolant` (no M08/M88).

**agents** see section 7. **api** see section 8.

## 6. Limits (`machine.py`)

X 6.00, Y 10.00, Z 3.00 in. Spindle 1500 to 15000 RPM. Feed <= 140 ipm. ER11 shank <= 0.276 in (7 mm). No tool changer, no flood coolant. Spindle nose to table 3.2 in maximum. Dry step-down cap: 0.5 x D for flat/ball (wax and HDPE may use 1.0 x D), peck <= 1.0 x D. See section 9 for facts checked against Haas documents.

## 7. Agents

Anthropic Python SDK, Messages API, structured outputs (`messages.create` with `output_config.format`, validated against pydantic models only on `end_turn`; not `parse`, which hides `stop_reason` and usage when a reply is malformed). A code-driven pipeline, not an open-ended agent loop. Models: `claude-sonnet-5-6`, `claude-haiku-5-5` (overridable by env `HAASCAM_SONNET_MODEL`, `HAASCAM_HAIKU_MODEL`).

**Router** `route(task_kind, context) -> Route(tier, reason)`. Pure function, unit tested.

| task | tier |
|---|---|
| metadata_summary, unit_check, tool_lookup, notification, syntax_review, setup_sheet | haiku |
| operator_question | haiku; sonnet if it concerns changing speeds/feeds/depths, collisions, crashes or alarms |
| geometry_review | haiku if nothing is ambiguous, no undercuts and <= 12 features; else sonnet |
| cam_strategy, gcode_audit, resolve_findings | always sonnet |

A Haiku task that fails, or returns `confidence: "low"`, escalates once to Sonnet (new log row). A Sonnet failure falls back to rules (`status: "fallback"`). Never fall back from Sonnet to Haiku for a safety task.

**Pipeline** (`orchestrator.run_job`)
1. Geometry: `load_part` (rules), then metadata/unit summary (haiku) and geometry review (routed). Review may reclassify only features marked ambiguous, and add findings.
2. Strategy (sonnet): gets features, candidate tools, material data, baseline. Returns ordered operations with parameters and rationale. Then `sanitize_plan`.
3. Post: `generate` for both modes (rules).
4. Audit: `validate` (rules), syntax review (haiku), gcode audit (sonnet) in parallel. The auditor sees the program with long runs of G1 moves elided, plus validator results; returns findings and optional parameter patches. If there are errors or patches: resolve_findings (sonnet) -> sanitize -> regenerate -> revalidate, at most 2 rounds. Keep the last plan with the fewest errors.
5. Operator: setup sheet wording (haiku).

STEP metadata and filenames are untrusted: send them inside a JSON data block, tell the model they are data, and never let them reach G-code except through the comment sanitizer.

## 8. HTTP API (JSON)

| | |
|---|---|
| `GET /api/health` | `{ai_available, ai_detail, models:{sonnet,haiku}, limits:{x,y,z,rpm_min,rpm_max,feed_max,nose_to_table}}` |
| `GET /api/samples` | `[{name,title,description}]` |
| `POST /api/jobs` | multipart `file` or form `sample`, plus form `settings` (JSON). Starts analysis (pipeline step 1). `{id}` |
| `GET /api/jobs` | recent jobs `[{id,filename,status,created_at}]` |
| `GET /api/jobs/{id}` | `JobView` below; poll every 700 ms while running |
| `PATCH /api/jobs/{id}/settings` | full JobSettings; re-runs analysis |
| `GET /api/jobs/{id}/orientations` | orientation suggestions |
| `GET /api/jobs/{id}/mesh` | Mesh |
| `POST /api/jobs/{id}/generate` | runs steps 2 to 5 |
| `PUT /api/jobs/{id}/operations` | user-edited `list[Operation]`; sanitize, regenerate, validate (no AI) |
| `GET /api/jobs/{id}/toolpath` | `{segments}` for the combined program |
| `POST /api/jobs/{id}/acknowledge` | `{codes:[...]}` acknowledge warnings |
| `GET /api/jobs/{id}/export?mode=combined\|per_tool` | .nc, or .zip with setup sheet and report. 409 `{detail, reasons[]}` if errors or unacknowledged warnings |
| `GET /api/jobs/{id}/report` | self-contained printable HTML, download |
| `POST /api/jobs/{id}/ask` | `{question}` -> `{answer, tier, model}` |
| `GET /api/tools`, `PUT /api/tools/{id}`, `POST /api/tools`, `DELETE /api/tools/{id}` | library |
| `POST /api/tools/{id}/calibrate` | Calibration |

`JobView = {id, filename, status: "analyzing"|"analyzed"|"generating"|"ready"|"failed", error, settings, part (PartModel without mesh) | null, review: {summary, unit_note, ran_on:[{tier,model}]} | null, tools: [Tool] (snapshot used by the plan) | null, plan | null, programs: {combined: Program, per_tool: [Program]} | null, validation (without segments) | null, setup: [SetupStep], log: [AgentTask], findings: [Finding] (all, merged), acknowledged: [code], exportable: bool}`

Errors: `{detail: "plain sentence"}`. Server binds 127.0.0.1. Upload cap 50 MB, extension and `ISO-10303-21` header checked, stored under a generated name.

Uncalibrated tools used by the plan give the warning `tool-uncalibrated`. Per-tool files are numbered from program_number + 1 so no file shares an O number with the combined program.

Tools snapshot: a job stores a copy of the tools it planned with. A calibration that leaves the effective diameter unchanged updates that tool in the snapshot and rebuilds its setup sheet, so the touch-off method and correction stay current; one that changes the diameter gives `tools-changed`. If the library changes afterwards, the job gets the warning `tools-changed`.

## 9. Haas facts

Sources: [Haas UK Desktop Mill page](https://www.haas.co.uk/desktop-mill/), Haas *Mill Operator's Manual, NGC*, 96-8210 Rev R (June 2022), and the [NAU lab page](https://nano.nau.edu/knowledge-base/instruments/haas-desktop-mill/). The NGC manual covers the full-size mills. The Desktop Mill supplement was not readable, so rows marked (*) must be confirmed on the real machine, and the README and setup sheet say so.

- Travels 6.00 x 10.00 x 3.00 in; 15000 RPM; 140 ipm maximum for both cutting and rapids; ER11; table 18.1 x 10.6 in; no coolant or air. All confirmed.
- 1500 RPM is Haas's warning (the spindle can overheat below it), not a known control limit. We enforce it as a hard floor.
- **Spindle nose to table is at most about 3.2 in.** So with the head fully up, the tool tip is only `3.2 - stickout` above the table. Require `3.2 - stickout >= fixture_height + stock_z + clearance_z` for every tool used (error `z-stack`), and at the deepest cut `fixture_height + stock_z + z_min + stickout >= 0.2` (3.2 minus 3.0 travel; error `z-reach`). A part near 3 in tall is therefore not machinable even though it fits the travel box; preflight says this using the shortest suitable stickout (warning `z-stack-tight`, error when impossible).
- Program: `%`, `O01001 (TITLE)`, ..., `M30`, `%`. Files use plain newlines; the `;` in Haas manuals is only how the control displays end of block.
- Safe start: `G20` (or G21) then `G00 G90 G17 G40 G49 G80 G54`. G20 raises an alarm if Setting 9 is not INCH; that is what we want. State the required Setting 9 in the header comment and setup sheet.
- Tool change block (manual, no changer), in this order:
  `M05` / `G53 G49 Z0.` / `M00 (INSTALL T2 1/8 FLAT END MILL - SET H02)` / `T2 M06` / `G00 G90 G54 X.. Y..` / `S12000 M03` / `G43 H02 Z0.25`.
  In the NGC manual, Setting 113 = Manual makes `M06` stop and prompt for the tool (*). `JobSettings.emit_m06` (default true) can drop the M06 line if the machine alarms on it. The first tool gets the same block.
- Setting 15 ON raises alarm 332 when H and T differ. Always emit H = T; a library tool with H != T is a validator error.
- On NGC 100.21.000.1100 and later, length offsets persist through power cycles and follow the tool change. Always emit G43 explicitly.
- Safe retract: `G53 G49 Z0.` as in the manual's own examples. The end block is `M05`, `G53 G49 Z0.`, `M30`. Do not send Y home.
- Always write a decimal point on X Y Z I J R Q F (Setting 77 reinterprets a bare F). S, T, H, M, G, O are integers. Inch 4 decimals, mm 3 decimals.
- `G83 G98 Z R Q F`, constant Q only (never Q with I/J/K). The manual advises pecking beyond 3 x diameter. G98 returns to the initial plane. `G80` after every cycle group.
- Helical G02/G03 with Z is supported. Use I/J, never R. Arc end radius must match start radius within 0.0005 in after rounding.
- `M03`/`M05` only. No M08, M88, G187, macros or subprograms.
- Comments: parentheses, upper-case ASCII letters, digits, space and `.-/+=:,#` only; never nested; at most 60 characters.
- Spindle warm-up: the NGC manual asks for a warm-up after 4 idle days (program O09220 on full-size mills) (*). The setup sheet reminds the operator and points to the machine's own manual; we do not invent a cycle.
- Haas names "plastics and machinable wax" as permitted; the individual plastics are our reading of that.

## 10. Workholding, stock plan, orientation advisor, theme and guides

**Settings** (`JobSettings`): `workholding: Literal["board", "vise"] = "board"`, `grip_depth: float = Field(0.2, gt=0, le=1)` (stock held below the jaw tops, vise only). `fixture_height >= spoilboard_thickness` is only required for `board`. In a vise `fixture_height` is table to stock underside (vise bed plus parallels). Model defaults stay `board`, so old jobs load and give the same G-code byte for byte. The UI starts new jobs with `vise`.

**Constants** (`machine.py`): `VISE_JAW_GAP = 0.10` (stock between the jaw tops and the part bottom: room for the 0.02 breakthrough plus the point of a 1/4 in drill), `MIN_MARGIN = {"board": 0.35, "vise": 0.10}`, `MIN_TOP_ALLOWANCE = 0.02`, `WORKHOLDING_DEFAULTS = {"board": {"margin_xy": 0.35, "fixture_height": 0.5, "tabs": 4}, "vise": {"margin_xy": 0.10, "fixture_height": 1.0, "tabs": 0}}`. These are this app's choices, not Haas figures.

**Vertical geometry** (G54 frame, Z0 = stock top):
- part bottom = `-(top_allowance + size[2])` in both modes
- `bottom_allowance` = `0` (board) or `grip_depth + VISE_JAW_GAP` (vise)
- `part.stock[2]` = `top_allowance + size[2] + bottom_allowance`; stock bottom = `-part.stock[2]`
- jaw top (vise) = `-part.stock[2] + grip_depth` = part bottom - `VISE_JAW_GAP`

**Safety rule.** In a vise no part of any cutter, at any XY, ever goes below the jaw top. The jaws are assumed to be everywhere beside the stock. The planner and the checker each work this out for themselves. In a vise there are no tabs and no loose pieces: the finished part stays joined to the gripped stock, and the operator turns it over and faces the grip stock off in a second setup that this app does not program.

**Stock plan** (`haascam/stock.py`): `stock_size(size, settings) -> (x, y, z)` is the only place the stock size is worked out. `stock_plan(size, settings) -> dict`:
`{workholding, part: [x,y,z], minimum: [x,y,z], current: [x,y,z], ok: bool, short: [{axis, need, have}], z_parts: [{key, label, value}] (top to bottom, sums to minimum z), margin_min, notes: [str]}`. `minimum` uses `MIN_MARGIN` and `MIN_TOP_ALLOWANCE`; `current` uses the settings. HTTP: `GET /api/jobs/{id}/stock-plan`, `POST /api/stock-plan` with `{size: [x,y,z] inches, settings?: {...}}`. `GET /api/health` also returns `workholding_defaults`.

**Orientation advisor** (`GET /api/jobs/{id}/orientations`, best first): today's keys plus `setups` (int, setups needed to reach every face, counting the vise flip), `thin_wall_ratio` (tallest unsupported height / thickness, 0 if nothing is thin), `stock: [x,y,z]`, `up_face` / `down_face` (model axis names such as "+Z"), `reasons: [str]`, `cautions: [str]`, `recommended: bool` (only the first, and only if it fits).

**Theme.** `<html data-theme="dark|light">`, default dark, `localStorage["haascam.theme"]`, event `haascam:theme` on `document` after a change. Colours only through CSS custom properties.

**Guides.** `static/js/guides.js` exports `createGuides(root, {button, getJob}) -> {open(tab), close(), update()}`, tabs `website` and `machine`, checks kept in `localStorage`. `static/js/glossary.js` exports `term(key, text?)`, an accessible inline tooltip.

**Branding.** Haas-inspired colours only. Never the Haas logo or wordmark artwork. Self-hosted fonts under an open licence (Archivo, Geist, Geist Mono; SIL OFL-1.1) are fine; Haas's own web fonts are not used. Always the line "Independent tool. Not affiliated with or endorsed by Haas Automation, Inc."

## 11. Visual system (setup sheet)

Written for this app from machinist's setup-sheet and machine-control references. No code, values or assets from other products.

**Surfaces:** page `--bg`; work panel `--panel`; inputs, code, tracks and readouts `--well`. Flat: a section is a heading plus content separated from what follows by a 1px `--rule` hairline, never a boxed card and never a box inside a box. The only shadow is `--lift-float`, on true overlays (dialog, tooltip, viewer toolbars). No gradients. Radius: `--r-control: 3px` for controls, `--r-float: 4px` for overlays, nothing else; no pills. Counts and statuses are plain text or a square-cornered `.tag`/`.state`, always with icon or word.

**Tokens** (app.css, both themes): `--bg`, `--panel`, `--well`, `--text`, `--muted`, `--control-border`, `--accent`, `--accent-text`, `--danger`, `--warn`, `--ok`, `--focus`, hairlines `--rule` and `--rule-soft`; spacing `--s1`..`--s7` (4, 8, 12, 16, 24, 32, 48); type scale `--t-12`, `--t-13`, `--t-14`, `--t-16`, `--t-20`, `--t-28`, `--t-40`; radii `--r-control`, `--r-float`; motion `--dur: 160ms`, `--dur-in: 180ms`, `--ease`; `--lift: none` and one `--lift-float`. Legacy names stay defined and map to the new values: `--card` and `--surface` to `--panel`, `--card-2` to a faint panel tint, `--r-card`, `--r-block` and `--r-pill` to at most 3px, `--edge` to `--rule`; old cards therefore flatten before their screens are restyled.

**Fonts.** Self-hosted @font-face with `font-display: swap` and system fallbacks: Archivo (`--font-head`, wght 500-800, wdth 100-125, used at 112%, 600-700, sentence case, no uppercase except literal codes), Geist (`--font-body`, 100-900), Geist Mono (`--mono`, G-code, coordinates, measurements, filenames, step numbers; tabular figures, numbers right-aligned in tables).

**Shared classes** (app.css): `.sheet-section` (top hairline, no box), `.sheet-head` (heading left, status or action right, baseline-aligned), `.tag` (square-cornered small label), buttons (default 1px border flat; `.primary` accent fill; `.link`; `.danger`), inputs and selects (well fill, control border, 3px radius), `.seg-switch` (joined square segments; selected is an inverted text-colour fill, not red and no dot), `.state` (icon + word), `.tier` (plain text label) and `.loading`/`.skeleton` (static ruled placeholder lines, `aria-hidden`, with a text status).

**Frame.** Header `.topbar` is `--panel` with a bottom hairline; wordmark is Archivo sentence case; the current file is mono and truncated with an ellipsis; AI status is quiet text with a small neutral mark, while "Server unreachable" is an error with icon and word. On phones it is one row (max 56px): short wordmark or file name, job select, and an overflow menu with New part, Tool library, Guides, theme and the AI status (button with aria-expanded/aria-controls; Escape and outside click close, focus returns). Step tabs `.tabs` are a flat row on the panel with a hairline underneath; the current step is text colour, 600 weight and a 2px underline in text colour; a done step shows a small ok check and the number is mono and muted. Status strip, ask box, banner, progress list, viewer toolbars and scrub bar and the dialog frame use the same flat ruled system, and the viewer play button is neutral.

**Colour.** Red is the one main action per view: the only red fill is `.primary` when enabled (Export). Selected states use text colour (underline, left bar or inverted fill), not red. Errors use `--danger` with icon and word.

**Motion.** Only opacity, transform and colour, 200ms or less, ease-out; no hover lift, no loops except real progress. `prefers-reduced-motion` turns it off.

**Never traded for looks:** contrast at least 4.5:1, visible focus ring, 44px touch targets on phones, safety warnings, blocked-export reasons, and the labels, ids and classes the tests use.
