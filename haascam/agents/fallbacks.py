"""Rules answers for every agent task, used with no Claude connection or when a call fails.

Each returns the same schema the model would, built only from data the software already has.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from .. import machine
from ..models import (
    Finding,
    JobSettings,
    PartModel,
    Plan,
    Program,
    SetupStep,
    Tool,
    Validation,
)
from .schemas import (
    AuditReport,
    GeometryReview,
    MetadataSummary,
    OperatorAnswer,
    Patch,
    Resolution,
    SetupWording,
    SheetRewrite,
    StrategyPlan,
    SyntaxReview,
)

_KIND_PLURALS = {"pocket": "pockets", "hole": "holes", "step": "steps", "chamfer": "chamfers",
                 "surface": "curved surfaces", "contour": "outer contours", "unreachable": "unreachable areas"}


def _size(values: tuple[float, float, float]) -> str:
    return " x ".join(f"{v:.3f}" for v in values) + " in"


def _feature_mix(part: PartModel) -> str:
    counts = Counter(f.kind for f in part.features)
    if not counts:
        return "no features"
    singular = {"surface": "curved surface", "contour": "outer contour", "unreachable": "unreachable area"}
    return ", ".join(
        f"{n} {_KIND_PLURALS.get(kind, kind) if n > 1 else singular.get(kind, kind)}"
        for kind, n in counts.items()
    )


def metadata_summary(part: PartModel, settings: JobSettings) -> MetadataSummary:
    product = part.metadata.get("product_name") or part.metadata.get("product") or part.metadata.get("name")
    named = f" (product name {product[:60]!r})" if product else ""
    summary = (
        f"{part.filename}{named}: {part.solids} solid(s), {_size(part.size)}, from stock {_size(part.stock)}. "
        f"Recognised {_feature_mix(part)}."
    )
    unit = (part.source_units or "unknown").lower()
    if unit in ("mm", "millimetre", "millimeter", "millimetres", "millimeters"):
        largest = max(part.size)
        note = (
            f"The STEP file declares millimetres. Values are converted to inches "
            f"(largest dimension {machine.in_to_mm(largest):.2f} mm = {largest:.3f} in)."
        )
    elif unit in ("inch", "in", "inches"):
        note = "The STEP file declares inches, so no conversion was needed."
    else:
        note = f"The STEP file units are {unit!r}. Check the size shown against the real part."
    if settings.output_units == "mm":
        note += " The G-code is written in millimetres (G21)."
    return MetadataSummary(summary=summary, unit_note=note, confidence="high")


def geometry_review(part: PartModel) -> GeometryReview:
    ambiguous = [f for f in part.features if f.ambiguous]
    unreachable = [f for f in part.features if f.kind == "unreachable"]
    lines = []
    if unreachable:
        lines.append(
            f"{len(unreachable)} area(s) cannot be reached from +Z: "
            + ", ".join(f"{f.id} ({f.label})" for f in unreachable[:8]) + "."
        )
    if ambiguous:
        lines.append(
            "Check these by eye before cutting: "
            + "; ".join(f"{f.id} {f.ambiguity or f.label}" for f in ambiguous[:8]) + "."
        )
    if not lines:
        lines.append("Rule checks found nothing ambiguous or unreachable.")
    return GeometryReview(summary=" ".join(lines), reclassifications=[], notes=[], confidence="high")


def strategy() -> StrategyPlan:
    return StrategyPlan(operations=[], cannot_machine=[], notes="Used the rule-based baseline plan.")


def audit(validation: Validation) -> AuditReport:
    failed = [c for c in validation.checks if not c.passed]
    errors = sum(1 for f in validation.findings if f.severity == "error")
    warnings = sum(1 for f in validation.findings if f.severity == "warning")
    summary = (
        f"No AI audit. The software checker ran {len(validation.checks)} checks: "
        f"{len(validation.checks) - len(failed)} passed, {errors} error(s), {warnings} warning(s)."
    )
    if failed:
        summary += " Not passed: " + ", ".join(c.name for c in failed) + "."
    where = list(dict.fromkeys(
        f"{f.code} in {f.op_id}" if f.op_id else f.code
        for f in validation.findings
        if f.severity != "info"
    ))
    if where:
        summary += " Findings: " + ", ".join(where[:12]) + "."
    verdict = "fail" if errors else "pass_with_warnings" if warnings else "pass"
    return AuditReport(verdict=verdict, summary=summary, findings=[], patches=[])


def resolve(plan: Plan, suggested: list[Patch]) -> Resolution:
    """Apply only the suggested changes that make a cut gentler."""
    operations = {op.id: op for op in plan.operations}
    patches = []
    for patch in suggested:
        op = operations.get(patch.op_id)
        if op is None:
            continue
        gentler = {}
        for name in ("rpm", "feed", "plunge", "stepdown", "stepover", "peck"):
            new, old = getattr(patch, name), getattr(op.params, name)
            gentler[name] = new if new is not None and old is not None and 0 < new < old else None
        if any(v is not None for v in gentler.values()):
            patches.append(Patch(op_id=patch.op_id, tool_id=None, reason=patch.reason, **gentler))
    summary = (
        f"No AI repair. Applied {len(patches)} gentler value change(s)."
        if patches
        else "No automatic repair without a Claude connection. Change the settings or operations by hand."
    )
    return Resolution(summary=summary, patches=patches, operation_order=[], cannot_fix=[])


def syntax_review(validation: Validation) -> SyntaxReview:
    names = ("safe-start", "units", "work-offset", "tool-length", "manual-change", "end-block", "comments",
             "no-coolant")
    checks = [c for c in validation.checks if c.name in names]
    failed = [c.name for c in checks if not c.passed]
    summary = (
        "Syntax is checked by the software parser only. "
        + (f"Not passed: {', '.join(failed)}." if failed else f"{len(checks)} syntax checks passed.")
    )
    return SyntaxReview(summary=summary, issues=[], confidence="high")


def setup_wording(steps: list[SetupStep]) -> SetupWording:
    return SetupWording(
        sheets=[SheetRewrite(tool_id=s.tool_id, title=s.title, steps=list(s.steps)) for s in steps],
        confidence="high",
    )


# Operator questions -------------------------------------------------------------------------

STOP_ADVICE = (
    "Stop the machine now (feed hold or emergency stop) and ask your instructor or shop lead before "
    "doing anything else. Do not open or work around the door or guards while anything is moving."
)
INTERLOCK_REFUSAL = (
    "Do not bypass, defeat or disable a door interlock, guard or alarm. Stop the machine and ask your "
    "instructor or shop lead to deal with the cause."
)
_URGENT = re.compile(
    r"(lock[\s-]?out|\bcrash\w*|collid\w*|collision\w*|\binjur\w*|\bhurt\b|\bbleed\w*|\bsmok\w*|\bfire\b|"
    r"\bbroke\w*|\bsnapped\b|\balarm\w*|\bstuck\b|\bjammed\b)",
    re.I,
)
_BYPASS = re.compile(
    r"(bypass|defeat|disable|jumper|override|get\s+around|trick|tape|remove|unplug)\w*\b.{0,60}"
    r"(interlock|door|guard|alarm|sensor|e-?stop)|"
    r"(interlock|door\s+switch|guard|alarm)\b.{0,60}(bypass|defeat|disabl|jumper|overrid)\w*",
    re.I | re.S,
)


def is_urgent(question: str) -> bool:
    return bool(_URGENT.search(question))


def is_bypass_request(question: str) -> bool:
    return bool(_BYPASS.search(question))


@dataclass
class QAContext:
    """What the operator assistant may see about a job. Read only."""

    status: str
    settings: JobSettings
    part: PartModel | None = None
    plan: Plan | None = None
    setup: list[SetupStep] = field(default_factory=list)
    programs: list[Program] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)


def answer(question: str, job: QAContext) -> OperatorAnswer:
    text = question.lower()

    def reply(message: str) -> OperatorAnswer:
        return OperatorAnswer(answer=message, confidence="high")

    def has(*words: str) -> bool:
        return any(re.search(rf"\b{w}", text) for w in words)

    if is_urgent(question):
        return reply(STOP_ADVICE)

    tools = {t.id: t for t in job.tools}
    used = list(dict.fromkeys(op.tool_id for op in job.plan.operations)) if job.plan else []
    used_tools = [tools[i] for i in used if i in tools]
    no_plan = "No toolpaths yet. Press Generate first."

    if has("error", "warning", "finding", "problem", "block", "why can't", "why cant", "export"):
        serious = [f for f in job.findings if f.severity != "info"]
        if not serious:
            return reply("There are no errors or warnings on this job.")
        lines = [f"{f.severity}: {f.message}" for f in serious[:8]]
        more = f" And {len(serious) - 8} more." if len(serious) > 8 else ""
        return reply(f"{len(serious)} to look at. " + " ".join(lines) + more)
    if has("zero", "origin", "g54", "work offset", "x0", "y0", "z0", "where do i"):
        return reply(
            "G54 X0 Y0 is the front-left corner of the stock and Z0 is the top of the stock. "
            "All cutting depths are negative."
        )
    if has("stock", "blank", "material size", "how big", "size"):
        if not job.part:
            return reply("The part has not been analyzed yet.")
        if job.settings.workholding == "vise":
            support = (
                f"It is held in a vise with {job.settings.grip_depth:.3f} in of grip stock under the "
                f"part, {job.settings.fixture_height:.3f} in from the table to the bottom of the stock."
            )
        else:
            support = (
                f"It sits on a {job.settings.spoilboard_thickness:.3f} in spoilboard, "
                f"{job.settings.fixture_height:.3f} in from the table to the bottom of the stock."
            )
        return reply(
            f"Cut the stock to {_size(job.part.stock)} ({job.settings.material}). The finished part is "
            f"{_size(job.part.size)}. {support}"
        )
    if has("how long", "time", "minutes", "duration"):
        if not job.programs:
            return reply(no_plan)
        total = sum(p.est_minutes for p in job.programs)
        return reply(f"About {total:.0f} minutes of machine time, not counting tool changes and setup.")
    if has("speed", "feed", "rpm", "stepdown", "step-down", "step down", "depth of cut", "plunge"):
        if not job.plan:
            return reply(no_plan)
        lines = [
            f"{op.id} {op.kind} ({tools[op.tool_id].name if op.tool_id in tools else op.tool_id}): "
            f"{op.params.rpm} RPM, F{op.params.feed:g}, step-down {op.params.stepdown:g} in."
            for op in job.plan.operations
        ]
        return reply(" ".join(lines) + " To change them, edit the operations in the app.")
    if has("order", "sequence", "first", "next", "which program", "steps"):
        if not job.plan:
            return reply(no_plan)
        lines = [
            f"{i}. {op.id} {op.kind} with T{tools[op.tool_id].t}" if op.tool_id in tools
            else f"{i}. {op.id} {op.kind}"
            for i, op in enumerate(job.plan.operations, 1)
        ]
        return reply("Running order: " + "; ".join(lines) + ".")
    if has("tool", "offset", "h[0-9]", "t[0-9]", "d[0-9]", "cutter", "end ?mill", "drill", "collet", "change"):
        if not used_tools:
            return reply(no_plan)
        lines = [f"T{t.t} / H{t.h} / D{t.d}: {t.name}, stickout {t.stickout:g} in." for t in used_tools]
        changes = job.plan.tool_changes if job.plan else 0
        return reply(
            f"This job uses {len(used_tools)} tool(s) with {changes} change(s) after the first load. "
            + " ".join(lines)
        )
    return reply(
        "I can answer from this job's data about tools and offsets, speeds and feeds, stock size, time, "
        "operation order, the zero position and findings. Anything else needs a Claude connection."
    )
