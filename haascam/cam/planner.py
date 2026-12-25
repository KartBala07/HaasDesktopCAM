"""Rule-based planning, operation ordering and candidate tools."""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction

from .. import machine
from ..models import (CuttingData, Feature, Finding, JobSettings, Operation, PartModel, Plan, Tool,
                      Unmachined)
from ..stock import stock_size
from .common import (DRILL_MATCH, MIN_FRAME, WALL_ALLOWANCE, Refusal, TooShort, bottom_allowance,
                     clamp_params, finding, library_cutting, radius)
from .geom import Ctx, context
from .order import clearing_features, constraints, preferences, sequence
from .toolpath import FEATURE_KINDS, TOOL_KINDS, build, check_tool

MERGEABLE = ("spot", "drill", "bore", "chamfer")


@dataclass
class Entry:
    """One operation on one feature, before ordering and merging."""

    kind: str
    feature_id: str
    tool: Tool
    params: CuttingData
    rationale: str = ""
    decided_by: str = "rules"

    @property
    def role(self) -> str | None:
        return self.tool.kind if self.kind == "surface" else None

    @property
    def key(self) -> tuple:
        return (self.kind, self.feature_id, self.role)


def default_params(tool: Tool, settings: JobSettings) -> CuttingData:
    return clamp_params(library_cutting(tool, settings.material), tool, settings)[0]


def walk(ctx: Ctx, entries: list[Entry]):
    """(entry, state) in order, where state holds what build() needs to know about earlier cuts."""
    features = {f.id: f for f in ctx.part.features}
    pockets: dict[str, float] = {}
    roughs: dict[str, Entry] = {}
    done: set[str] = set()
    faced = False
    for entry in entries:
        state: dict = {}
        if entry.kind == "pocket_rest":
            state["prior_radius"] = pockets.get(entry.feature_id)
        elif entry.kind == "surface" and entry.tool.kind == "ball" and entry.feature_id in roughs:
            rough = roughs[entry.feature_id]
            state["rough"] = (rough.tool, rough.params)
        elif entry.kind == "spot" and entry.feature_id in features:
            clearing = clearing_features(ctx.part.features, features[entry.feature_id])
            state["spot"] = (ctx.part_top if faced else 0.0, bool(clearing & done))
        yield entry, state
        faced = faced or entry.kind == "face"
        done.add(entry.feature_id)
        if entry.kind in ("pocket", "pocket_rest"):
            pockets[entry.feature_id] = min(radius(entry.tool), pockets.get(entry.feature_id, 1e9))
        if entry.kind == "surface" and entry.tool.kind == "flat":
            roughs[entry.feature_id] = entry


def assemble(ctx: Ctx, entries: list[Entry]) -> tuple[list[Operation], list[Finding]]:
    """Number and merge ordered entries, and collect what generating them has to say."""
    features = {f.id: f for f in ctx.part.features}
    operations: list[Operation] = []
    notes: list[Finding] = []
    last: Entry | None = None
    for entry, state in walk(ctx, entries):
        merge = (last is not None and entry.kind in MERGEABLE and last.kind == entry.kind
                 and last.tool.id == entry.tool.id and last.params == entry.params
                 and last.decided_by == entry.decided_by)
        if merge:
            operations[-1].feature_ids.append(entry.feature_id)
        else:
            operations.append(Operation(
                id=f"OP{10 * (len(operations) + 1)}", kind=entry.kind, feature_ids=[entry.feature_id],
                tool_id=entry.tool.id, params=entry.params.model_copy(), rationale=entry.rationale,
                decided_by=entry.decided_by))
        last = entry
        try:
            _, found = build(ctx, entry.kind, features[entry.feature_id], entry.tool, entry.params,
                             **state)
        except Refusal:
            continue
        notes += [n.model_copy(update={"op_id": operations[-1].id}) for n in found]

    if ctx.ta > 1e-6 and not any(e.kind == "face" for e in entries):
        notes.append(finding("warning", "face-skipped",
                             "The stock top is not faced, so the part comes out taller by the "
                             f"{ctx.ta:.3f} in allowance."))
    for feature in ctx.part.features:
        radii = [radius(e.tool) for e in entries
                 if e.feature_id == feature.id and e.kind in ("pocket", "pocket_rest")]
        if radii and feature.corner_radius is not None and feature.corner_radius < min(radii) - 0.001:
            notes.append(finding(
                "warning" if min(radii) - feature.corner_radius > 0.01 else "info", "corner-radius-left",
                f"Inside corners of {feature.label} need radius {feature.corner_radius:.3f} in, but "
                f"the smallest usable cutter leaves radius {min(radii):.3f} in.", feature.id))
    unique: dict[tuple, Finding] = {}
    for note in notes:
        unique.setdefault((note.code, note.feature_id, note.message), note)
    return operations, list(unique.values())


def _size(diameter: float) -> str:
    fraction = Fraction(diameter).limit_denominator(32)
    if abs(float(fraction) - diameter) < 1e-4 and fraction.numerator < fraction.denominator:
        return f"{fraction.numerator}/{fraction.denominator} in"
    return f"{diameter:.4g} in"


def _sentence(text: str) -> str:
    """Capital first letter, leaving the rest alone (T11 stays T11)."""
    return text[:1].upper() + text[1:]


def _why(kind: str, refused: list[tuple[Tool, Refusal]], excluded: list[tuple[Tool, Refusal]]) -> str:
    """The most useful thing to say when no candidate works: what came closest and what would help."""
    short = [(t, e) for t, e in refused if isinstance(e, TooShort)]
    if not short:
        return str(refused[0][1])
    closest, error = max(short, key=lambda pair: (pair[0].flute_length, pair[0].diameter, -pair[0].t))
    need = math.ceil(error.need * 100 - 1e-6) / 100
    largest = max(t.diameter for t, _ in short)
    unusable = [(t, e) for t, e in excluded if t.kind == closest.kind and t.diameter <= largest + 0.002]
    for tool, other in refused + unusable:  # one that reaches but fails for another reason says more
        if not isinstance(other, TooShort) and tool.flute_length >= need - 1e-6:
            return f"T{tool.t} reaches but cannot be used: {other}"
    if kind == "drill":
        wanted, usable = f"a {_size(closest.diameter)} drill", "longest matching drill"
    else:
        noun = {"chamfer": "chamfer mill", "spot": "spot drill"}.get(kind, f"{closest.kind} end mill")
        wanted, usable = f"a {_size(largest)} or smaller {noun.replace('flat ', '')}", "longest usable one"
    return (f"needs {wanted} with at least {need:.2f} in of flute; the {usable} is "
            f"T{closest.t} with {closest.flute_length:g} in")


def stiffer(tool: Tool, tools: list[Tool]) -> list[Tool]:
    """Shorter tools of the same kind and size: they deflect less, so they are used first."""
    return sorted((t for t in tools if t.kind == tool.kind and abs(t.diameter - tool.diameter) < 0.002
                   and t.stickout < tool.stickout - 0.01), key=lambda t: (t.stickout, t.t))


class _Planner:
    def __init__(self, ctx: Ctx, tools: list[Tool]):
        self.ctx = ctx
        self.settings = ctx.settings
        self.entries: list[Entry] = []
        self.unmachined: list[Unmachined] = []
        self.findings: list[Finding] = []
        self.tools = []
        self.why_not = "no suitable tool is in the library"
        self.excluded: list[tuple[Tool, Refusal]] = []
        for tool in tools:
            try:
                check_tool(ctx, tool)
                self.tools.append(tool)
            except Refusal as exc:
                self.why_not = str(exc)
                self.excluded.append((tool, exc))

    def of(self, *kinds: str, key=None) -> list[Tool]:
        found = [t for t in self.tools if t.kind in kinds]
        # by nominal size, so that of two equal cutters the shorter, stiffer one comes first
        return sorted(found, key=key or (lambda t: (kinds.index(t.kind), -t.diameter, t.stickout, t.t)))

    def _fits_headroom(self, tool: Tool) -> bool:
        need = self.settings.fixture_height + self.ctx.stock[2] + self.settings.clearance_z
        return machine.SPINDLE_NOSE_MAX - tool.stickout >= need - 1e-9

    def _too_long(self, tool: Tool, right_size: bool = False) -> str:
        """The Z stack refusal for this tool, with the numbers."""
        need = self.settings.fixture_height + self.ctx.stock[2] + self.settings.clearance_z
        room = machine.SPINDLE_NOSE_MAX - need
        middle = ("is the right size but too long for this setup" if right_size
                  else "is too long for this setup")
        return (f"T{tool.t} {tool.name} {middle}: it needs {tool.stickout:.3f} in of stickout and "
                f"only {room:.3f} in is left between the stock and the spindle")

    def _headroom_refused(self, tool: Tool, exc: Refusal) -> bool:
        return "cannot clear the stock" in str(exc) and not self._fits_headroom(tool)

    def choose(self, kind: str, feature: Feature, candidates: list[Tool],
               **state) -> tuple[Entry | None, str]:
        refused: list[tuple[Tool, Refusal]] = []
        empty = False
        for tool in candidates:
            params = default_params(tool, self.settings)
            try:
                items, _ = build(self.ctx, kind, feature, tool, params, **state)
            except Refusal as exc:
                refused.append((tool, exc))
                continue
            if not items:
                empty = True
                continue
            rationale = f"Rule-based choice: T{tool.t} {tool.name} for {feature.label}."
            return Entry(kind, feature.id, tool, params, rationale), ""
        if refused:
            return None, _why(kind, refused, self.excluded)
        if empty:
            return None, "nothing is left for this cutter to remove"
        return None, "no suitable tool is in the library" if candidates else self.why_not

    def skip(self, feature: Feature, reason: str) -> None:
        self.unmachined.append(Unmachined(feature_id=feature.id, reason=reason))

    def mills(self, max_dia: float | None = None) -> list[Tool]:
        return [t for t in self.of("flat") if max_dia is None or 2 * radius(t) <= max_dia + 1e-6]

    # per feature -------------------------------------------------------------

    def hole(self, feature: Feature) -> None:
        try:
            hole = self.ctx.hole(feature)
        except Refusal as exc:
            self.skip(feature, str(exc))
            return
        dia = 2 * hole.r
        main, drill_reason = None, "a counterbore is bored"
        if not hole.counterbore:
            drills = sorted((t for t in self.of("drill") if abs(2 * radius(t) - dia) <= DRILL_MATCH + 1e-9),
                            key=lambda t: (abs(2 * radius(t) - dia), t.stickout, t.t))
            if drills:
                main, drill_reason = self.choose("drill", feature, drills)
            else:
                refused = [t for t, e in self.excluded
                           if t.kind == "drill"
                           and abs(2 * radius(t) - dia) <= DRILL_MATCH + 1e-9
                           and self._headroom_refused(t, e)]
                if refused:
                    best = min(refused, key=lambda t: (abs(2 * radius(t) - dia), t.stickout, t.t))
                    drill_reason = self._too_long(best, right_size=True)
                else:
                    drill_reason = f"no drill matches {dia:.4f} in within {DRILL_MATCH} in"
        bores = self.mills(0.8 * dia)
        if main is None:
            main, bore_reason = self.choose("bore", feature, bores)
            if main is None:
                if drill_reason.startswith("needs "):
                    drill_reason = f"drilling {drill_reason}"
                self.skip(feature, _sentence(f"{drill_reason}; boring is not possible: "
                                             f"{bore_reason if bores else 'no end mill is small enough'}"))
                return
            self.entries.append(main)
        else:
            self.entries.append(main)
            if self.settings.spot_drill:
                entry, reason = self.choose("spot", feature, self.of("spot", "chamfer"))
                if entry:
                    self.entries.append(entry)
                else:
                    self.findings.append(finding(
                        "info", "not-spotted", f"{feature.label} is drilled without a spot: {reason}.",
                        feature.id))
            if not hole.through and hole.tip is None:
                finisher, reason = self.choose("bore", feature, bores)
                if finisher:
                    self.entries.append(finisher)
                else:
                    self.findings.append(finding(
                        "warning", "flat-bottom-not-finished",
                        f"{feature.label}: no end mill can flatten the bottom, so it keeps the drill "
                        "point cone.", feature.id))
    def pocket(self, feature: Feature) -> None:
        limit = 0.8 * feature.min_width if feature.min_width else None
        candidates = self.mills(limit)
        main, reason = self.choose("pocket", feature, candidates)
        if main is None:
            self.skip(feature, _sentence(reason) if candidates else "No end mill is narrow enough for this area")
            return
        self.entries.append(main)
        rest = self.rest(feature, main.tool)
        if rest:
            self.entries.append(rest)

    def rest(self, feature: Feature, main: Tool) -> Entry | None:
        corner = feature.corner_radius
        if corner is None or corner >= radius(main) - 0.001:
            return None
        smaller = [t for t in self.mills() if radius(t) < radius(main) - 1e-6]
        fitting = [t for t in smaller if radius(t) <= corner + 0.0005]
        others = sorted((t for t in smaller if t not in fitting), key=radius)
        entry, _ = self.choose("pocket_rest", feature, fitting + others, prior_radius=radius(main))
        return entry

    def drop_blocked_spots(self) -> None:
        """A hole whose recess is cut before its spot can be reached may not be spottable."""
        features = {f.id: f for f in self.ctx.part.features}
        kept = []
        for entry, state in walk(self.ctx, self.entries):
            if entry.kind == "spot":
                try:
                    build(self.ctx, entry.kind, features[entry.feature_id], entry.tool, entry.params,
                          **state)
                except Refusal as exc:
                    self.findings.append(finding(
                        "info", "not-spotted",
                        f"{features[entry.feature_id].label} is drilled without a spot: {exc}.",
                        entry.feature_id))
                    continue
            kept.append(entry)
        self.entries = kept

    def surface(self, feature: Feature) -> None:
        rough, reason = self.choose("surface", feature, self.mills())
        if rough is None:
            self.skip(feature, f"The surface cannot be roughed: {reason}")
            return
        balls = self.of("ball", key=lambda t: (abs(2 * radius(t) - 0.125), t.stickout, t.t))
        finish, reason = self.choose("surface", feature, balls, rough=(rough.tool, rough.params))
        if finish is None:
            self.skip(feature, f"No ball end mill can finish this surface: {reason}")
            return
        self.entries += [rough, finish]

    def contour_entry(self, feature: Feature) -> tuple[Entry | None, str]:
        """The largest cutter that leaves a frame for the tabs; failing that, the largest."""
        if self.settings.workholding == "vise":  # no tabs or frame: the largest that reaches
            entry, reason = self.choose("contour", feature,
                                        sorted(self.mills(), key=lambda t: (-t.diameter, t.stickout, t.t)))
            if entry is None:
                depth = -(self.ctx.bottom - self.ctx.breakthrough)
                refused = [t for t, e in self.excluded
                           if t.kind == "flat" and self._headroom_refused(t, e)
                           and t.flute_length >= depth - 1e-6]
                if refused:
                    best = min(refused, key=lambda t: (-t.diameter, t.stickout, t.t))
                    reason = self._too_long(best)
            return entry, reason
        room = self.settings.margin_xy - MIN_FRAME - WALL_ALLOWANCE

        def preference(tool: Tool):
            return (2 * radius(tool) > room + 1e-6, -tool.diameter, tool.stickout, tool.t)

        return self.choose("contour", feature, sorted(self.mills(), key=preference))

    def contour(self, feature: Feature) -> None:
        entry, reason = self.contour_entry(feature)
        if entry:
            self.entries.append(entry)
        else:
            self.skip(feature, f"The outline cannot be cut: {reason}")

    def facing(self, feature: Feature) -> None:
        if self.ctx.ta <= 1e-6:
            return
        entry, reason = self.choose("face", feature, self.mills())
        if entry:
            entry.rationale = f"Face the stock top down {self.ctx.ta:.3f} in to the part top."
            self.entries.append(entry)
        else:
            self.findings.append(finding("warning", "face-not-possible", f"Facing is left out: {reason}."))


def plan_entries(ctx: Ctx, tools: list[Tool]) -> _Planner:
    planner = _Planner(ctx, tools)
    features = ctx.part.features
    contour = next((f for f in features if f.kind == "contour"), None)
    if contour:
        planner.facing(contour)
    else:
        planner.findings.append(finding("warning", "no-contour",
                                        "No outside contour was found, so the part is not cut free."))
    handlers = {"hole": planner.hole, "pocket": planner.pocket, "step": planner.pocket,
                "surface": planner.surface}
    for feature in features:
        if feature.kind in handlers:
            handlers[feature.kind](feature)
        elif feature.kind == "chamfer":
            entry, reason = planner.choose("chamfer", feature, planner.of("chamfer", "spot"))
            if entry:
                planner.entries.append(entry)
            else:
                planner.skip(feature, f"The chamfer is not cut: {reason}")
        elif feature.kind == "unreachable":
            planner.skip(feature, "A 3-axis mill cannot reach this from +Z")
        elif feature.kind == "contour" and feature is contour:
            planner.contour(feature)
        else:
            planner.skip(feature, "Only one outside contour can be machined")
    planner.entries = sequence(planner.entries, constraints(ctx, planner.entries),
                               preferences(ctx, planner.entries))
    planner.drop_blocked_spots()
    if ctx.settings.workholding == "vise":
        grip = ctx.settings.grip_depth + machine.VISE_JAW_GAP
        planner.findings.append(finding(
            "warning", "second-setup",
            f"The part stays joined to {grip:.3f} in of grip stock underneath. Turn it over, hold "
            "it by the finished sides and face that off as a second setup. This program does not "
            "do it."))
        if planner.unmachined:
            board_settings = ctx.settings.model_copy(
                update={**machine.WORKHOLDING_DEFAULTS["board"], "workholding": "board"})
            board_part = ctx.part.model_copy(
                update={"stock": stock_size(ctx.part.size, board_settings)})
            board_plan = baseline_plan(board_part, tools, board_settings)
            machined = {fid for op in board_plan.operations for fid in op.feature_ids}
            would = [u.feature_id for u in planner.unmachined if u.feature_id in machined]
            if would:
                count = len(would)
                noun = "feature" if count == 1 else "features"
                planner.findings.append(finding(
                    "warning", "vise-headroom",
                    f"The vise uses so much of the {machine.SPINDLE_NOSE_MAX:g} in under the spindle "
                    f"that {count} {noun} cannot be cut ({', '.join(would)}). Held on the "
                    "sacrificial board with tabs they can. Switch the workholding, use a lower "
                    "vise, or shorter tools."))
    return planner


def baseline_plan(part: PartModel, tools: list[Tool], settings: JobSettings) -> Plan:
    ctx = context(part, settings)
    planner = plan_entries(ctx, tools)
    operations, notes = assemble(ctx, planner.entries)
    return Plan(operations=operations, unmachined=planner.unmachined, findings=planner.findings + notes)


# candidate tools for the agent prompts --------------------------------------


def _static_reason(kind: str, feature: Feature, tool: Tool, settings: JobSettings) -> str | None:
    dia = 2 * radius(tool)
    depth = -feature.z_bottom
    through = feature.through or feature.kind == "contour"
    if not tool.enabled:
        return "disabled in the library"
    if tool.h != tool.t:
        return "H offset differs from T"
    need = settings.fixture_height + max(depth, 0) + bottom_allowance(settings) + settings.clearance_z
    if machine.SPINDLE_NOSE_MAX - tool.stickout < need - 1e-9:
        return "too long for the Z stack"
    if through:
        depth += machine.DEFAULT_BREAKTHROUGH
    if kind == "drill":
        if not feature.diameter or abs(dia - feature.diameter) > DRILL_MATCH + 1e-9:
            return "diameter does not match the hole"
        if depth > tool.flute_length + 1e-6:
            return "flutes too short for this depth"
    elif kind == "bore":
        if not feature.diameter or dia > 0.8 * feature.diameter + 1e-6:
            return "larger than 0.8 x hole diameter"
    elif kind == "chamfer":
        if feature.cone_angle and tool.tip_angle and abs(feature.cone_angle - tool.tip_angle) > 3:
            return "tool angle does not match the chamfer"
    elif kind in ("pocket", "pocket_rest"):
        if feature.min_width and dia > 0.8 * feature.min_width + 1e-6:
            return "too wide for this area"
    if kind in ("bore", "pocket", "pocket_rest", "contour", "surface") and depth > tool.flute_length + 1e-6:
        return "flutes too short for this depth"
    return None


def candidate_tools(feature: Feature, tools: list[Tool], settings: JobSettings) -> list[dict]:
    """Every tool/operation pairing that makes sense for a feature, with a short verdict.

    The verdict only uses the feature's own numbers; sanitize_plan checks against the part.
    """
    result = []
    for kind, feature_kinds in FEATURE_KINDS.items():
        if feature.kind not in feature_kinds or kind == "face":
            continue
        for tool in tools:
            if tool.kind not in TOOL_KINDS[kind]:
                continue
            reason = _static_reason(kind, feature, tool, settings)
            if reason is None:
                for other in stiffer(tool, tools):
                    if _static_reason(kind, feature, other, settings) is None:
                        reason = f"T{other.t} reaches and is stiffer; use it instead"
                        break
            result.append({"tool_id": tool.id, "op_kind": kind, "ok": reason is None,
                           "reason": reason or "fits this feature"})
    return result
