"""The job pipeline (DESIGN.md section 7): analyse, plan, post, audit with repair, setup sheet.

Model output is only ever turned into checked ids and numbers. Nothing a model wrote is passed
to the post processor, CPU work runs in threads, and nothing here writes to a job: each run
returns its results so that a superseded run can simply be thrown away.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

import pydantic
from pydantic import BaseModel

from .. import machine
from ..models import (
    CuttingData,
    Feature,
    Finding,
    JobSettings,
    Operation,
    PartModel,
    Plan,
    Program,
    SetupStep,
    Tool,
    Unmachined,
    Validation,
)
from . import fallbacks, prompts, schemas
from .client import Session, TaskResult

GEOMETRY_AGENT = "Geometry & Preflight"
CAM_AGENT = "CAM Strategy & Tooling"
AUDIT_AGENT = "G-Code & Safety Auditor"
OPERATOR_AGENT = "Operator Assistant"
MAX_REPAIR_ROUNDS = 2
NOT_AUDITED = "The AI audit did not run. The built-in safety checks did."
_MAX_TEXT = 500


class Kernel:
    """The deterministic modules, imported when first used. Tests pass a fake."""

    @property
    def cam_error(self) -> type[Exception]:
        """What `generate` raises for a plan it cannot build."""
        from ..cam import CamError

        return CamError

    def load_part(self, path: str, settings: JobSettings) -> PartModel:
        from ..geometry import load_part

        return load_part(path, settings)

    def suggest_orientation(self, path: str, settings: JobSettings) -> list[dict[str, Any]]:
        from ..geometry import suggest_orientation

        return suggest_orientation(path, settings)

    def baseline_plan(self, part: PartModel, tools: list[Tool], settings: JobSettings) -> Plan:
        from ..cam import baseline_plan

        return baseline_plan(part, tools, settings)

    def candidate_tools(self, feature: Feature, tools: list[Tool], settings: JobSettings) -> list[dict]:
        from ..cam import candidate_tools

        return candidate_tools(feature, tools, settings)

    def sanitize_plan(
        self, plan: Plan, baseline: Plan, part: PartModel, tools: list[Tool], settings: JobSettings
    ) -> Plan:
        from ..cam import sanitize_plan

        return sanitize_plan(plan, baseline, part, tools, settings)

    def generate(
        self, part: PartModel, plan: Plan, tools: list[Tool], settings: JobSettings, mode: str
    ) -> list[Program]:
        from ..cam import generate

        return generate(part, plan, tools, settings, mode=mode)

    def setup_sheet(self, plan: Plan, tools: list[Tool], settings: JobSettings) -> list[SetupStep]:
        from ..cam import setup_sheet

        return setup_sheet(plan, tools, settings)

    def validate(
        self, programs: list[Program], part: PartModel, tools: list[Tool], settings: JobSettings
    ) -> Validation:
        from ..validate import validate

        return validate(programs, part, tools, settings)


class Programs(BaseModel):
    combined: Program
    per_tool: list[Program]

    def all(self) -> list[Program]:
        return [self.combined, *self.per_tool]


@dataclass
class Analysis:
    part: PartModel
    review: dict[str, Any]  # summary, unit_note, ran_on: [{tier, model}]
    findings: list[Finding]


@dataclass
class Generation:
    plan: Plan
    programs: Programs
    validation: Validation
    audit_findings: list[Finding]
    setup: list[SetupStep]


def _clean(text: str, limit: int = _MAX_TEXT) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(text)).strip()[:limit]


def _note(severity: str, code: str, message: str, source: str, **where: Any) -> Finding:
    return Finding(severity=severity, code=code, message=_clean(message), source=source, **where)


def _dedupe(findings: list[Finding]) -> list[Finding]:
    seen: dict[str, Finding] = {}
    for finding in findings:
        seen.setdefault(finding.model_dump_json(), finding)
    return list(seen.values())


async def run_job(session: Session, kernel: Kernel, stage: str, **kwargs: Any) -> Analysis | Generation:
    """Pipeline entry: stage "analyze" (step 1) or "generate" (steps 2 to 5)."""
    if stage == "analyze":
        return await run_analysis(session, kernel, **kwargs)
    if stage == "generate":
        return await run_generation(session, kernel, **kwargs)
    raise ValueError(f"Unknown stage {stage!r}")


# Step 1: geometry ---------------------------------------------------------------------------


async def run_analysis(
    session: Session, kernel: Kernel, *, path: str, filename: str, settings: JobSettings
) -> Analysis:
    part = await asyncio.to_thread(kernel.load_part, path, settings)
    part = part.model_copy(update={"filename": filename})

    undercuts = sum(1 for f in part.findings if f.code == "undercut")
    context = {
        "ambiguous": sum(1 for f in part.features if f.ambiguous),
        "undercuts": undercuts,
        "features": len(part.features),
    }
    data = {
        "part": prompts.part_data(part),
        "features": [prompts.feature_data(f) for f in part.features],
        "preflight_findings": [{"severity": f.severity, "code": f.code, "message": f.message} for f in part.findings],
        "settings": settings.model_dump(),
    }
    metadata, review = await asyncio.gather(
        session.run_task(
            GEOMETRY_AGENT, "metadata_summary", {}, schemas.MetadataSummary, prompts.METADATA,
            {"part": data["part"], "features": data["features"][:60]},
            lambda: fallbacks.metadata_summary(part, settings),
        ),
        session.run_task(
            GEOMETRY_AGENT, "geometry_review", context, schemas.GeometryReview, prompts.GEOMETRY,
            data, lambda: fallbacks.geometry_review(part),
        ),
    )
    part, findings = apply_review(part, review.value)
    summary = f"{_clean(metadata.value.summary, 900)} {_clean(review.value.summary, 900)}".strip()
    return Analysis(part, {
        "summary": summary,
        "unit_note": _clean(metadata.value.unit_note),
        "ran_on": [{"tier": result.tier, "model": result.model} for result in (metadata, review)],
    }, findings)


_RECLASSIFIABLE = {"pocket", "step", "chamfer", "surface"}


def apply_review(part: PartModel, review: schemas.GeometryReview) -> tuple[PartModel, list[Finding]]:
    """Reclassify ambiguous features only, and only into kinds their geometry supports."""
    features = {f.id: f for f in part.features}
    findings: list[Finding] = []
    for change in review.reclassifications:
        feature = features.get(change.feature_id)
        if feature is None:
            findings.append(_note("info", "agent-invalid-id",
                                  "The geometry review named a feature that does not exist; ignored.",
                                  GEOMETRY_AGENT))
            continue
        if change.new_kind == feature.kind:
            continue
        supported = {
            "pocket": bool(feature.region),
            "step": bool(feature.region),
            "chamfer": bool(feature.edges and feature.chamfer_width),
            "surface": bool(feature.face_ids),
            "unreachable": True,
        }[change.new_kind]
        if not (feature.ambiguous and feature.kind in _RECLASSIFIABLE and supported):
            findings.append(_note("info", "reclassify-rejected",
                                  f"The geometry review suggested treating {feature.id} as "
                                  f"{change.new_kind}; this was not applied. Reason given: {change.reason}",
                                  GEOMETRY_AGENT, feature_id=feature.id))
            continue
        features[feature.id] = feature.model_copy(update={
            "kind": change.new_kind,
            "label": f"{change.new_kind.capitalize()} (reclassified from {feature.kind})",
            "open_sides": change.new_kind == "step",
        })
        findings.append(_note("warning", "feature-reclassified",
                              f"{feature.id} was ambiguous and is now treated as {change.new_kind} "
                              f"instead of {feature.kind}. Check it in the preview. {change.reason}",
                              GEOMETRY_AGENT, feature_id=feature.id))
    for note in review.notes:
        findings.append(_note(note.severity, "geometry-review", note.message, GEOMETRY_AGENT,
                              feature_id=note.feature_id if note.feature_id in features else None))
    return part.model_copy(update={"features": [features[f.id] for f in part.features]}), findings


# Plans --------------------------------------------------------------------------------------


def plan_from_strategy(
    strategy: schemas.StrategyPlan,
    part: PartModel,
    tools: list[Tool],
    settings: JobSettings,
    decided_by: str,
) -> tuple[Plan, list[Finding]]:
    """Turn the model's answer into a Plan, dropping anything that names ids that do not exist."""
    features = {f.id for f in part.features}
    by_id = {t.id: t for t in tools if t.enabled}
    operations: list[Operation] = []
    notes: list[Finding] = []

    def invalid(message: str) -> None:
        notes.append(_note("info", "agent-invalid-id", message, CAM_AGENT))

    for proposed in strategy.operations:
        tool = by_id.get(proposed.tool_id)
        if tool is None:
            invalid(f"A {proposed.kind} operation named a tool that does not exist; it was dropped.")
            continue
        ids = [i for i in dict.fromkeys(proposed.feature_ids) if i in features]
        if len(ids) != len(set(proposed.feature_ids)):
            invalid(f"A {proposed.kind} operation named features that do not exist; they were removed.")
        if not ids and (proposed.feature_ids or proposed.kind != "face"):
            continue
        try:
            params = CuttingData(
                rpm=proposed.rpm, feed=proposed.feed, plunge=proposed.plunge, stepdown=proposed.stepdown,
                stepover=proposed.stepover, peck=proposed.peck if proposed.peck and proposed.peck > 0 else None,
            )
        except pydantic.ValidationError:
            library = tool.cutting.get(settings.material)
            if library is None:
                continue
            params = library.model_copy()
            notes.append(_note("info", "agent-invalid-value",
                               f"Impossible cutting values for {proposed.kind} with {tool.name}; "
                               "used the tool library values instead.", CAM_AGENT))
        operations.append(Operation(
            id=f"OP{(len(operations) + 1) * 10}", kind=proposed.kind, feature_ids=ids, tool_id=tool.id,
            params=params, rationale=_clean(proposed.rationale, 300), decided_by=decided_by,
        ))
    return Plan(operations=operations), notes


def enforce_coverage(plan: Plan, part: PartModel) -> Plan:
    """Never drop a feature silently: everything is in an operation or listed as unmachined."""
    covered = {i for op in plan.operations for i in op.feature_ids}
    covered |= {u.feature_id for u in plan.unmachined}
    missing = [f for f in part.features if f.id not in covered]
    if not missing:
        return plan
    return plan.model_copy(update={
        "unmachined": plan.unmachined + [
            Unmachined(feature_id=f.id, reason="No operation covers this feature.") for f in missing
        ],
        "findings": plan.findings + [
            _note("warning", "feature-not-machined", f"{f.id} ({f.label}) will not be machined.",
                  "planner", feature_id=f.id)
            for f in missing
        ],
    })


def clamp_limits(plan: Plan) -> Plan:
    """A second guard on the machine limits, independent of the sanitizer and the validator."""
    operations, notes = [], []
    for op in plan.operations:
        p = op.params
        limited = p.model_copy(update={
            "rpm": machine.clamp_rpm(p.rpm),
            "feed": machine.clamp_feed(p.feed),
            "plunge": machine.clamp_feed(p.plunge),
        })
        if limited != p:
            notes.append(_note("info", "limit-clamped",
                               f"{op.id} values were limited to the machine's spindle and feed range.",
                               "planner", op_id=op.id))
        operations.append(op.model_copy(update={"params": limited}))
    return plan.model_copy(update={"operations": operations, "findings": plan.findings + notes})


def sanitize(
    kernel: Kernel, plan: Plan, baseline: Plan, part: PartModel, tools: list[Tool], settings: JobSettings
) -> Plan:
    cleaned = kernel.sanitize_plan(plan, baseline, part, tools, settings)
    cleaned = enforce_coverage(clamp_limits(cleaned), part)
    return cleaned.model_copy(update={"findings": _dedupe(cleaned.findings)})


def plan_for_post(plan: Plan) -> Plan:
    """What the post processor sees: no free text, so nothing a model wrote can reach G-code."""
    return plan.model_copy(update={
        "operations": [op.model_copy(update={"rationale": ""}) for op in plan.operations],
        "unmachined": [Unmachined(feature_id=u.feature_id, reason="See the job report.") for u in plan.unmachined],
        "findings": [],
    })


# Post and check -----------------------------------------------------------------------------


def post(kernel: Kernel, part: PartModel, plan: Plan, tools: list[Tool], settings: JobSettings) -> Programs:
    safe = plan_for_post(plan)
    combined = kernel.generate(part, safe, tools, settings, mode="combined")
    per_tool = kernel.generate(part, safe, tools, settings, mode="per_tool")
    if len(combined) != 1:
        raise RuntimeError("No G-code was produced: there is nothing to machine on this part.")
    return Programs(combined=combined[0], per_tool=per_tool)


_LINE_REFERENCE = re.compile(r"\blines? \d+(?:\s*(?:-|to|and)\s*\d+)?", re.I)
_TOOL_WORD = re.compile(r"\b[TH](\d+)")


def _tools_by_line(program: Program) -> list[int | None]:
    """The tool number in effect at each line (index 0 is line 1), from T and H words."""
    current, result = None, []
    for text in program.text.splitlines():
        words = _TOOL_WORD.findall(re.sub(r"\([^)]*\)", "", text))
        if words:
            current = int(words[-1])
        result.append(current)
    return result


def _problem_keys(findings: list[Finding], programs: list[Program]) -> list[tuple]:
    """What makes two findings the same problem: everything but line numbers and program name.

    Each set is keyed against its own program texts, because the first per-tool file usually has
    the same name as the combined program.
    """
    tool_lines = {p.name: _tools_by_line(p) for p in programs}
    keys = []
    for finding in findings:
        lines = tool_lines.get(finding.program or "", [])
        tool = lines[finding.line - 1] if finding.line and 0 < finding.line <= len(lines) else None
        keys.append((finding.severity, finding.code, finding.op_id, tool,
                     _LINE_REFERENCE.sub("line", finding.message)))
    return keys


def _merge_findings(programs: Programs, combined: list[Finding], per_tool: list[Finding]) -> list[Finding]:
    """One entry for a problem reported by both sets, keeping the combined program's line and name.

    A per-tool finding is only dropped when the combined set has one of equal severity, so
    nothing that blocks export is lost.
    """
    seen = set(_problem_keys(combined, [programs.combined]))
    extra = [f for f, k in zip(per_tool, _problem_keys(per_tool, programs.per_tool)) if k not in seen]
    return _dedupe(combined + extra)


def check(
    kernel: Kernel, programs: Programs, part: PartModel, tools: list[Tool], settings: JobSettings
) -> Validation:
    """Validate the combined program and the per-tool set, and merge the two results."""
    combined = kernel.validate([programs.combined], part, tools, settings)
    per_tool = kernel.validate(programs.per_tool, part, tools, settings)

    def named(findings: list[Finding], default: str | None) -> list[Finding]:
        return [f if f.program or not default else f.model_copy(update={"program": default}) for f in findings]

    findings = _merge_findings(
        programs,
        named(combined.findings, programs.combined.name),
        named(per_tool.findings, programs.per_tool[0].name if len(programs.per_tool) == 1 else "per-tool set"),
    )
    checks = {c.name: c for c in combined.checks}
    for other in per_tool.checks:
        mine = checks.get(other.name)
        if mine is None:
            checks[other.name] = other
        elif not other.passed:
            checks[other.name] = mine.model_copy(update={
                "passed": False,
                "detail": f"{mine.detail} | Per-tool programs: {other.detail}",
            })
    stats = dict(combined.stats)
    for key, value in per_tool.stats.items():
        if key.startswith("max_"):
            stats[key] = max(stats.get(key, value), value)
        elif key.startswith("min_"):
            stats[key] = min(stats.get(key, value), value)
    ok = combined.ok and per_tool.ok and not any(f.severity == "error" for f in findings)
    return Validation(
        findings=findings, ok=ok, stats=stats, segments=combined.segments, checks=list(checks.values())
    )


# Steps 2 to 5 -------------------------------------------------------------------------------


@dataclass
class _Candidate:
    plan: Plan
    programs: Programs
    validation: Validation
    audit_findings: list[Finding]
    patches: list[schemas.Patch]
    audited_by_model: bool

    @property
    def errors(self) -> list[Finding]:
        return [
            f for f in self.plan.findings + self.validation.findings + self.audit_findings
            if f.severity == "error"
        ]


def _operations_data(plan: Plan, candidates: dict[str, list[dict]]) -> dict[str, Any]:
    used = {i for op in plan.operations for i in op.feature_ids}
    return {**prompts.plan_data(plan), "candidate_tools": {k: v for k, v in candidates.items() if k in used}}


async def _evaluate(
    session: Session, kernel: Kernel, part: PartModel, plan: Plan, tools: list[Tool], settings: JobSettings
) -> _Candidate:
    programs = await asyncio.to_thread(post, kernel, part, plan, tools, settings)
    validation = await asyncio.to_thread(check, kernel, programs, part, tools, settings)
    program = programs.combined
    listing = await asyncio.to_thread(prompts.condense_gcode, program.text)
    syntax, audit = await asyncio.gather(
        session.run_task(
            AUDIT_AGENT, "syntax_review", {}, schemas.SyntaxReview, prompts.SYNTAX,
            {"program": program.name, "output_units": settings.output_units, "gcode": listing},
            lambda: fallbacks.syntax_review(validation),
        ),
        session.run_task(
            AUDIT_AGENT, "gcode_audit", {}, schemas.AuditReport, prompts.AUDIT,
            {
                "program": program.name,
                "gcode": listing,
                "checks": [c.model_dump() for c in validation.checks],
                "checker_findings": [f.model_dump(exclude_none=True) for f in validation.findings[:80]],
                "stats": validation.stats,
                "operations": prompts.plan_data(plan),
                "settings": settings.model_dump(),
                "material": prompts.material_data(settings),
                "limits": prompts.limits_data(),
            },
            lambda: fallbacks.audit(validation),
        ),
    )
    line_count = len(program.text.splitlines())

    def line(number: int | None) -> int | None:
        return number if number is not None and 1 <= number <= line_count else None

    findings = [
        _note(issue.severity, "syntax-review", issue.message, AUDIT_AGENT,
              line=line(issue.line), program=program.name)
        for issue in syntax.value.issues[:30]
    ]
    findings += [
        _note(f.severity, "audit-finding", f.message, AUDIT_AGENT, line=line(f.line), program=program.name)
        for f in audit.value.findings[:50]
    ]
    if audit.value.verdict == "fail" and not any(f.severity == "error" for f in findings) and validation.ok:
        findings.append(_note("warning", "audit-verdict-fail",
                              f"The auditor failed this program: {audit.value.summary}", AUDIT_AGENT,
                              program=program.name))
    if audit.tier == "rules":
        findings.append(not_audited(program.name))
    return _Candidate(plan, programs, validation, findings, list(audit.value.patches), audit.tier != "rules")


def not_audited(program: str) -> Finding:
    return _note("info", "ai-audit-not-run", NOT_AUDITED, AUDIT_AGENT, program=program)


def apply_resolution(
    plan: Plan, resolution: schemas.Resolution, tools: list[Tool], decided_by: str
) -> Plan:
    by_tool = {t.id for t in tools if t.enabled}
    operations = {op.id: op for op in plan.operations}
    for patch in resolution.patches:
        op = operations.get(patch.op_id)
        if op is None:
            continue
        values = op.params.model_dump()
        for name in ("rpm", "feed", "plunge", "stepdown", "stepover", "peck"):
            if getattr(patch, name) is not None:
                values[name] = getattr(patch, name)
        try:
            params = CuttingData.model_validate(values)
        except pydantic.ValidationError:
            params = op.params
        tool_id = patch.tool_id if patch.tool_id in by_tool else op.tool_id
        if params != op.params or tool_id != op.tool_id:
            operations[op.id] = op.model_copy(update={
                "params": params, "tool_id": tool_id, "decided_by": decided_by,
                "rationale": _clean(patch.reason, 300),
            })
    order = resolution.operation_order
    if sorted(order) != sorted(operations):
        order = [op.id for op in plan.operations]
    return plan.model_copy(update={"operations": [operations[i] for i in order]})


def _signature(plan: Plan) -> list[tuple]:
    return [(op.kind, tuple(op.feature_ids), op.tool_id, op.params.model_dump_json()) for op in plan.operations]


async def run_generation(
    session: Session, kernel: Kernel, *, part: PartModel, settings: JobSettings, tools: list[Tool]
) -> Generation:
    baseline = await asyncio.to_thread(kernel.baseline_plan, part, tools, settings)
    candidates = await asyncio.to_thread(
        lambda: {f.id: kernel.candidate_tools(f, tools, settings) for f in part.features}
    )
    usable = {c["tool_id"] for options in candidates.values() for c in options if c.get("ok")}
    strategy: TaskResult[schemas.StrategyPlan] = await session.run_task(
        CAM_AGENT, "cam_strategy", {}, schemas.StrategyPlan, prompts.STRATEGY,
        {
            "part": prompts.part_data(part),
            "features": [prompts.feature_data(f) for f in part.features],
            "candidate_tools": candidates,
            "tools": [prompts.tool_data(t, settings) for t in tools if t.id in usable],
            "material": prompts.material_data(settings),
            "limits": prompts.limits_data(),
            "settings": settings.model_dump(),
            "baseline_plan": prompts.plan_data(baseline),
        },
        fallbacks.strategy,
        describe=lambda s: s.notes or f"{len(s.operations)} operations proposed.",
    )

    if strategy.tier == "rules":
        proposed, notes = baseline, []
    else:
        proposed, notes = plan_from_strategy(strategy.value, part, tools, settings, strategy.tier)
    plan = await asyncio.to_thread(sanitize, kernel, proposed, baseline, part, tools, settings)
    plan = _add_cannot_machine(plan, strategy.value, part, notes)

    try:
        current = best = await _evaluate(session, kernel, part, plan, tools, settings)
    except kernel.cam_error as exc:
        if strategy.tier == "rules":
            raise
        plan = await asyncio.to_thread(sanitize, kernel, baseline, baseline, part, tools, settings)
        plan = plan.model_copy(update={"findings": plan.findings + [_note(
            "warning", "agent-plan-unbuildable",
            f"Toolpaths could not be built for the AI plan ({exc}), so the rule-based plan is used.",
            "planner")]})
        current = best = await _evaluate(session, kernel, part, plan, tools, settings)
    for _ in range(MAX_REPAIR_ROUNDS):
        errors = current.errors
        if not errors and not current.patches:
            break
        resolution = await session.run_task(
            AUDIT_AGENT, "resolve_findings", {}, schemas.Resolution, prompts.RESOLVE,
            {
                "errors": [f.model_dump(exclude_none=True) for f in errors[:50]],
                # So that a finding's line number can be traced to an operation.
                "program": current.programs.combined.name,
                "gcode": prompts.condense_gcode(current.programs.combined.text),
                "suggested_patches": [p.model_dump() for p in current.patches[:30]],
                "operations": _operations_data(current.plan, candidates),
                "material": prompts.material_data(settings),
                "limits": prompts.limits_data(),
            },
            lambda: fallbacks.resolve(current.plan, current.patches),
        )
        patched = apply_resolution(current.plan, resolution.value, tools, resolution.tier)
        repaired = await asyncio.to_thread(sanitize, kernel, patched, baseline, part, tools, settings)
        repaired = repaired.model_copy(update={"findings": _dedupe(current.plan.findings + repaired.findings)})
        if _signature(repaired) == _signature(current.plan):
            break
        try:
            candidate = await _evaluate(session, kernel, part, repaired, tools, settings)
        except kernel.cam_error as exc:
            note = _note("warning", "repair-unbuildable",
                         f"Toolpaths could not be built for the AI repair ({exc}), so it was not applied.",
                         "planner")
            best.plan = best.plan.model_copy(update={"findings": best.plan.findings + [note]})
            break
        if not candidate.audited_by_model:
            # An auditor error stays until a model has looked at the new program.
            candidate.audit_findings += [
                f.model_copy(update={"line": None, "program": candidate.programs.combined.name,
                                     "message": _clean(f"Not re-checked after repair: {f.message}")})
                for f in current.audit_findings
                if f.severity == "error"
            ]
        if len(candidate.errors) <= len(best.errors):
            best = candidate
        current = candidate

    setup = await _write_setup(session, kernel, best.plan, tools, settings)
    return Generation(best.plan, best.programs, best.validation, best.audit_findings, setup)


def _add_cannot_machine(
    plan: Plan, strategy: schemas.StrategyPlan, part: PartModel, notes: list[Finding]
) -> Plan:
    features = {f.id for f in part.features}
    machined = {i for op in plan.operations for i in op.feature_ids}
    findings = plan.findings + notes
    unmachined = list(plan.unmachined)
    for item in strategy.cannot_machine:
        if item.feature_id not in features:
            findings.append(_note("info", "agent-invalid-id",
                                  "The strategist named a feature that does not exist.", CAM_AGENT))
        elif item.feature_id in machined:
            findings.append(_note("warning", "agent-cannot-machine",
                                  f"The strategist doubts {item.feature_id} can be machined: {item.reason} "
                                  "The rule planner machines it, so check it before cutting.",
                                  CAM_AGENT, feature_id=item.feature_id))
        elif all(u.feature_id != item.feature_id for u in unmachined):
            unmachined.append(Unmachined(feature_id=item.feature_id, reason=_clean(item.reason, 300)))
    return plan.model_copy(update={"findings": _dedupe(findings), "unmachined": unmachined})


# Setup sheet wording -------------------------------------------------------------------------

_FACTS = re.compile(r"\b[THDGMOS]\s?\d+(?:\.\d+)?|\d+(?:/\d+)?(?:\.\d+)?|\.\d+|\bNOT\b|\bNEVER\b|\bDON'T\b|\bNO\b")


def _facts(text: str) -> list[str]:
    return sorted(token.replace(" ", "") for token in _FACTS.findall(text.upper()))


def apply_wording(sheets: list[SetupStep], wording: schemas.SetupWording, tier: str) -> list[SetupStep]:
    """Take reworded titles and steps only where numbers, codes and negations are unchanged."""
    rewrites = {s.tool_id: s for s in wording.sheets}
    result = []
    for index, sheet in enumerate(sheets):
        new = rewrites.get(sheet.tool_id)
        # The same tool can appear twice, so match by position first.
        if index < len(wording.sheets) and wording.sheets[index].tool_id == sheet.tool_id:
            new = wording.sheets[index]
        if (
            new is None
            or len(new.steps) != len(sheet.steps)
            or _facts(new.title) != _facts(sheet.title)
            or any(_facts(a) != _facts(b) or not b.strip() or len(b) > 2 * len(a) + 80
                   for a, b in zip(sheet.steps, new.steps))
        ):
            result.append(sheet)
            continue
        title, steps = _clean(new.title, 200), [_clean(s, 600) for s in new.steps]
        written_by = tier if (title, steps) != (sheet.title, sheet.steps) else sheet.written_by
        result.append(sheet.model_copy(update={"title": title, "steps": steps, "written_by": written_by}))
    return result


async def _write_setup(
    session: Session, kernel: Kernel, plan: Plan, tools: list[Tool], settings: JobSettings
) -> list[SetupStep]:
    sheets = await asyncio.to_thread(kernel.setup_sheet, plan_for_post(plan), tools, settings)
    if not sheets:
        return []
    wording = await session.run_task(
        OPERATOR_AGENT, "setup_sheet", {}, schemas.SetupWording, prompts.SETUP,
        {"sheets": [{"tool_id": s.tool_id, "title": s.title, "steps": s.steps, "warnings": s.warnings}
                    for s in sheets]},
        lambda: fallbacks.setup_wording(sheets),
        describe=lambda w: f"Setup sheet for {len(w.sheets)} tool load(s).",
    )
    if wording.tier == "rules":
        return sheets
    return apply_wording(sheets, wording.value, wording.tier)


# Operator questions --------------------------------------------------------------------------


async def answer_question(session: Session, question: str, job: fallbacks.QAContext) -> tuple[str, str, str | None]:
    """(answer, tier, model). Read only: the answer cannot change the job."""
    context = {"question": question}
    if fallbacks.is_bypass_request(question):
        session.log.add(
            agent=OPERATOR_AGENT, task="operator_question", tier="rules", requested_tier="sonnet", model=None,
            route_reason="Requests to bypass safety devices get a fixed answer.", status="done",
            summary=fallbacks.INTERLOCK_REFUSAL,
        )
        return fallbacks.INTERLOCK_REFUSAL, "rules", None

    tools = {t.id: t for t in job.tools}
    used = list(dict.fromkeys(op.tool_id for op in job.plan.operations)) if job.plan else []
    payload = {
        "question": question,
        "job_status": job.status,
        "settings": job.settings.model_dump(),
        "part": prompts.part_data(job.part) if job.part else None,
        "features": [prompts.feature_data(f) for f in job.part.features][:60] if job.part else [],
        "plan": prompts.plan_data(job.plan) if job.plan else None,
        "tools": [prompts.tool_data(tools[i], job.settings) for i in used if i in tools],
        "setup_sheet": [s.model_dump() for s in job.setup],
        "program_minutes": {p.name: round(p.est_minutes, 1) for p in job.programs},
        "findings": [f.model_dump(exclude_none=True) for f in job.findings[:60]],
    }
    result = await session.run_task(
        OPERATOR_AGENT, "operator_question", context, schemas.OperatorAnswer, prompts.OPERATOR, payload,
        lambda: fallbacks.answer(question, job),
        describe=lambda a: a.answer,
    )
    text = result.value.answer.strip()[:4000]
    if fallbacks.is_urgent(question) and fallbacks.STOP_ADVICE not in text:
        text = f"{fallbacks.STOP_ADVICE}\n\n{text}"
    return text, result.tier, result.model
