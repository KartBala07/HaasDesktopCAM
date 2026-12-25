"""Force any proposed plan back into something safe to post (DESIGN.md section 5)."""

from __future__ import annotations

from ..models import Finding, JobSettings, PartModel, Plan, Tool, Unmachined
from .common import Refusal, clamp_params, finding, radius
from .geom import context
from .order import constraints, preferences, sequence, violates
from .planner import Entry, _Planner, assemble, stiffer, walk
from .toolpath import FEATURE_KINDS, build

MAX_OPERATIONS = 500


def sanitize_plan(plan: Plan, baseline: Plan, part: PartModel, tools: list[Tool],
                  settings: JobSettings) -> Plan:
    """Never raises: a proposal that cannot be processed is replaced by the baseline."""
    try:
        return _sanitize(plan, baseline, part, tools, settings)
    except Exception as exc:  # the contract: hostile input must not take the job down
        note = finding("warning", "agent-plan-rejected",
                       f"The proposed plan could not be processed ({type(exc).__name__}); "
                       "the rule-based plan is used.")
        return baseline.model_copy(deep=True, update={"findings": [*baseline.findings, note]})


def _baseline_entries(baseline: Plan, by_id: dict[str, Tool]) -> list[Entry]:
    return [Entry(op.kind, fid, by_id[op.tool_id], op.params, op.rationale, op.decided_by)
            for op in baseline.operations for fid in op.feature_ids if op.tool_id in by_id]


def _sanitize(plan, baseline, part, tools, settings) -> Plan:
    ctx = context(part, settings)
    by_id = {t.id: t for t in reversed(tools)}
    features = {f.id: f for f in part.features}
    contour_id = next((f.id for f in part.features if f.kind == "contour"), None)
    findings: list[Finding] = []
    accepted: dict[tuple, Entry] = {}
    proposed: list[tuple] = []

    def reject(code: str, message: str, feature_id=None, severity="info") -> None:
        if len(findings) < 200:
            findings.append(finding(severity, code, message[:400], feature_id))

    operations = list(getattr(plan, "operations", None) or [])
    if len(operations) > MAX_OPERATIONS:
        reject("agent-plan-truncated", "The proposed plan had too many operations; the extra ones were ignored.")
        operations = operations[:MAX_OPERATIONS]
    for op in operations:
        kind = getattr(op, "kind", None)
        if kind not in FEATURE_KINDS:
            reject("agent-op-rejected", f"Unknown operation kind {kind!r}."[:200])
            continue
        tool = by_id.get(getattr(op, "tool_id", None))
        if tool is None:
            reject("unknown-tool", f"Operation {kind} asks for a tool that is not in the library.")
            continue
        params, changes = clamp_params(getattr(op, "params", None), tool, settings)
        for change in changes:
            reject("param-clamped", f"{kind} with T{tool.t}: {change}.")
        ids = [contour_id] if kind == "face" else list(getattr(op, "feature_ids", None) or [])
        decided = getattr(op, "decided_by", "rules")
        decided = decided if decided in ("sonnet", "haiku", "rules") else "rules"
        for fid in ids[:MAX_OPERATIONS]:
            feature = features.get(fid) if isinstance(fid, str) else None
            if feature is None:
                reject("unknown-feature", f"Operation {kind} names a feature that does not exist.")
                continue
            entry = Entry(kind, fid, tool, params, str(getattr(op, "rationale", "") or "")[:500], decided)
            if entry.key in accepted:
                reject("duplicate-operation", f"A repeated {kind} of {feature.label} was removed.", fid)
                continue
            try:
                # a ball finish can only be tried once the order, and so its roughing, is known
                if not (kind == "surface" and tool.kind == "ball"):
                    for other in stiffer(tool, tools):  # a long tool only where a short one cannot
                        other_params, _ = clamp_params(getattr(op, "params", None), other, settings)
                        try:
                            items, _ = build(ctx, kind, feature, other, other_params)
                        except Refusal:
                            continue
                        if items:
                            reject("stiffer-tool-used",
                                   f"T{other.t} reaches {feature.label}, so it is used instead of the "
                                   f"longer T{tool.t}.", fid)
                            entry = Entry(kind, fid, other, other_params, entry.rationale, decided)
                            break
                    build(ctx, kind, feature, entry.tool, entry.params)
            except Refusal as exc:
                reject("agent-op-rejected", f"{kind} of {feature.label} with T{tool.t} rejected: {exc}.", fid)
                continue
            accepted[entry.key] = entry
            proposed.append(entry.key)

    base = _baseline_entries(baseline, by_id)

    # a tiny cutter on an area operation runs for hours and breaks
    for entry in base:
        chosen = accepted.get(entry.key)
        if (chosen is not None and entry.kind in ("face", "pocket", "surface")
                and radius(chosen.tool) < 0.5 * radius(entry.tool) - 1e-6):
            accepted[entry.key] = entry
            reject("tool-too-small",
                   f"T{chosen.tool.t} is much smaller than needed for this {entry.kind}; "
                   f"T{entry.tool.t} is used instead.", entry.feature_id)

    # put back whatever the proposal dropped
    bored = {fid for (kind, fid, _) in accepted if kind == "bore"}
    drilled = {fid for (kind, fid, _) in accepted if kind == "drill"}
    drilled |= {e.feature_id for e in base if e.kind == "drill" and e.feature_id not in bored}
    for entry in base:
        if entry.key in accepted:
            continue
        if entry.kind == "drill" and entry.feature_id in bored:
            continue
        if entry.kind == "spot" and entry.feature_id not in drilled:
            continue
        accepted[entry.key] = entry
        label = features[entry.feature_id].label if entry.feature_id in features else entry.feature_id
        reject("restored-from-baseline", f"The {entry.kind} of {label} was missing and was put back.",
               entry.feature_id)

    # a bigger pocket cutter than planned may need a rest pass
    helper = _Planner(ctx, tools)
    for entry in [e for e in accepted.values() if e.kind == "pocket"]:
        if ("pocket_rest", entry.feature_id, None) not in accepted:
            rest = helper.rest(features[entry.feature_id], entry.tool)
            if rest:
                accepted[rest.key] = rest
                reject("rest-pass-added", f"A rest pass was added for {features[entry.feature_id].label}.",
                       entry.feature_id)

    # with tabs on, the outline cutter is not the agent's choice: it has to leave a frame
    outline = accepted.get(("contour", contour_id, None))
    if outline is not None and settings.workholding != "vise" and settings.tabs > 0:
        best, _ = helper.contour_entry(features[contour_id])
        if best is not None and best.tool.id != outline.tool.id:
            accepted[best.key] = best
            reject("contour-tool-changed",
                   f"The outline cutter was changed from T{outline.tool.t} to T{best.tool.t}, the "
                   "largest that reaches the depth and leaves stock for the holding tabs where possible.",
                   contour_id)

    # keep the proposed order if it is physically sound; otherwise find one that is
    ordered = list(accepted.values())
    edges = constraints(ctx, ordered)
    if set(accepted) - set(proposed) or violates(ordered, edges):
        ordered = sequence(ordered, edges, preferences(ctx, ordered))
    kept: list[Entry] = []
    blocked: dict[str, str] = {}
    for entry, state in walk(ctx, ordered):
        feature = features[entry.feature_id]
        try:
            items, _ = build(ctx, entry.kind, feature, entry.tool, entry.params, **state)
        except Refusal as exc:
            if entry.kind == "spot":
                reject("not-spotted", f"{feature.label} is drilled without a spot: {exc}.", feature.id)
            else:
                reject("agent-op-rejected", f"{entry.kind} of {feature.label} rejected: {exc}.",
                       feature.id, "warning")
                if entry.kind == "surface":
                    blocked[feature.id] = str(exc)
            continue
        if items:
            kept.append(entry)
        else:
            reject("empty-operation", f"The {entry.kind} of {feature.label} had nothing to cut.", feature.id)
    # a surface that is only roughed is not machined: leave it out rather than half done
    finished = {e.feature_id for e in kept if e.kind == "surface" and e.tool.kind == "ball"}
    kept = [e for e in kept if e.kind != "surface" or e.feature_id in finished]
    order_now = [e.key for e in kept if e.key in set(proposed)]
    if order_now != [k for k in proposed if k in set(order_now)]:
        reject("operations-reordered", "Operations were reordered into a safe sequence with fewer tool changes.")

    machined = {e.feature_id for e in kept}
    reasons = {u.feature_id: u.reason for u in (getattr(plan, "unmachined", None) or [])
               if getattr(u, "feature_id", None) in features}
    reasons.update({u.feature_id: u.reason for u in baseline.unmachined})
    reasons.update(blocked)
    unmachined = []
    for feature in part.features:
        if feature.id not in machined:
            unmachined.append(Unmachined(feature_id=feature.id, reason=str(
                reasons.get(feature.id) or "No safe operation was found for this feature")[:400]))
    ops, notes = assemble(ctx, kept)
    standing = [f for f in baseline.findings
                if f.code in ("face-not-possible", "no-contour", "flat-bottom-not-finished",
                              "not-spotted", "second-setup", "vise-headroom")
                and not (f.code == "not-spotted"
                         and any(e.kind == "spot" and e.feature_id == f.feature_id for e in kept))
                and not (f.code == "flat-bottom-not-finished"
                         and any(e.kind == "bore" and e.feature_id == f.feature_id for e in kept))]
    outside = [f for f in (getattr(plan, "findings", None) or [])[:100]
               if isinstance(f, Finding) and f.source != "planner"]
    return Plan(operations=ops, unmachined=unmachined, findings=outside + standing + notes + findings)
