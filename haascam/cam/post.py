"""Haas G-code output (DESIGN.md section 9)."""

from __future__ import annotations

import math
from pathlib import Path as FilePath

from .. import machine
from ..models import JobSettings, PartModel, Plan, Program, Tool
from .common import CamError, Refusal, clamp_params, comment_text
from .geom import context
from .order import constraints
from .planner import Entry, walk
from .toolpath import build
from .moves import Cycle, Move

MODES = ("combined", "per_tool")


class Writer:
    """Turns moves into modal G-code blocks and keeps a time estimate."""

    def __init__(self, settings: JobSettings):
        self.mm = settings.output_units == "mm"
        self.scale = machine.MM_PER_INCH if self.mm else 1.0
        self.places = 3 if self.mm else 4
        self.lines: list[str] = []
        self.minutes = 0.0
        self.reset()

    def reset(self) -> None:
        self.words: dict[str, str] = {}
        self.motion: str | None = None
        self.pos: list[float] | None = None  # inches

    def value(self, inches: float) -> float:
        return round(inches * self.scale, self.places)

    def number(self, value: float) -> str:
        text = f"{value:.{self.places}f}".rstrip("0")
        return "0." if text in ("-0.", "0.") else text

    def num(self, inches: float) -> str:
        return self.number(self.value(inches))

    def feed_value(self, inches_per_min: float) -> str:
        # round down so that rounding never exceeds the machine limit
        value = math.floor(min(inches_per_min, machine.FEED_MAX) * self.scale * 10 + 1e-6) / 10
        return self.number(max(value, 0.1))

    def add(self, line: str) -> None:
        self.lines.append(line)

    def comment(self, text: str) -> None:
        self.lines.append(f"({comment_text(text)})")

    def word(self, letter: str, text: str, force: bool = False) -> list[str]:
        if not force and self.words.get(letter) == text:
            return []
        self.words[letter] = text
        return [letter + text]

    def travel(self, x: float, y: float, z: float, feed: float | None) -> None:
        if self.pos is not None:
            length = math.dist(self.pos, (x, y, z))
            self.minutes += length / min(feed or machine.FEED_MAX, machine.FEED_MAX)
        self.pos = [x, y, z]

    def move(self, move: Move) -> None:
        if move.kind == "arc":
            self.arc(move)
            return
        code = "G00" if move.kind == "rapid" else "G01"
        axes = []
        for letter, inches in (("X", move.x), ("Y", move.y), ("Z", move.z)):
            axes += self.word(letter, self.num(inches))
        self.travel(move.x, move.y, move.z, None if code == "G00" else move.f)
        if not axes:
            return
        words = ([code] if self.motion != code else []) + axes
        self.motion = code
        if code == "G01":
            words += self.word("F", self.feed_value(move.f))
        self.add(" ".join(words))

    def arc(self, move: Move) -> None:
        """A full turn (helical when Z changes) starting and ending at the same XY."""
        code = "G02" if move.cw else "G03"
        start = (self.value(move.x), self.value(move.y))
        i = self.number(round(self.value(move.cx) - start[0], self.places))
        j = self.number(round(self.value(move.cy) - start[1], self.places))
        words = [code, "X" + self.number(start[0]), "Y" + self.number(start[1])]
        self.words["X"], self.words["Y"] = self.number(start[0]), self.number(start[1])
        words += self.word("Z", self.num(move.z))
        words += [f"I{i}", f"J{j}"]
        words += self.word("F", self.feed_value(move.f))
        self.motion = code
        length = math.hypot(2 * math.pi * math.hypot(move.x - move.cx, move.y - move.cy),
                            move.z - (self.pos[2] if self.pos else move.z))
        self.minutes += length / move.f
        self.pos = [move.x, move.y, move.z]
        self.add(" ".join(words))

    def cycles(self, cycles: list[Cycle], clearance: float) -> None:
        """Holes sharing one G81/G83 setup. The tool starts at the clearance plane."""
        first = cycles[0]
        rapid = machine.FEED_MAX
        self.move(Move("rapid", first.x, first.y, clearance))
        words = [f"G{first.code}", "G98", "Z" + self.num(first.z), "R" + self.num(first.r)]
        if first.q is not None:
            peck = math.floor(first.q * self.scale * 10**self.places + 1e-6) / 10**self.places
            words.append("Q" + self.number(peck))
        words.append("F" + self.feed_value(first.f))
        self.add(" ".join(words))
        for number, hole in enumerate(cycles):
            if number:
                self.add(f"X{self.num(hole.x)} Y{self.num(hole.y)}")
                self.travel(hole.x, hole.y, clearance, None)
            depth = hole.r - hole.z
            pecks = math.ceil(depth / hole.q - 1e-9) if hole.q else 1
            self.minutes += depth / hole.f + (clearance - hole.r + clearance - hole.z) / rapid
            if hole.q:
                self.minutes += sum(2 * hole.q * k for k in range(1, pecks)) / rapid
        self.add("G80")
        self.motion = None
        self.pos = [cycles[-1].x, cycles[-1].y, clearance]
        self.words.update({"X": self.num(cycles[-1].x), "Y": self.num(cycles[-1].y),
                           "Z": self.num(clearance)})
        self.words.pop("F", None)


def _groups(ctx, plan: Plan, tools: list[Tool]):
    """[(tool, [(operation, items)])], one group per tool load in program order."""
    by_id = {t.id: t for t in reversed(tools)}
    features = {f.id: f for f in ctx.part.features}
    entries: list[Entry] = []
    owners = []
    for op in plan.operations:
        tool = by_id.get(op.tool_id)
        if tool is None:
            raise CamError(f"{op.id} uses tool {op.tool_id!r}, which is not in the library.")
        params = clamp_params(op.params, tool, ctx.settings)[0]
        ids = op.feature_ids or ([f.id for f in ctx.part.features if f.kind == "contour"][:1]
                                 if op.kind == "face" else [])
        if not ids:
            raise CamError(f"{op.id} has no features to machine.")
        for fid in ids:
            if fid not in features:
                raise CamError(f"{op.id} names feature {fid!r}, which does not exist.")
            entries.append(Entry(op.kind, fid, tool, params))
            owners.append(op)

    broken = sorted((j, i) for i, j in constraints(ctx, entries) if i > j)
    if broken:
        later, earlier = broken[0]
        raise CamError(f"{owners[earlier].id} ({entries[earlier].kind}) must come before "
                       f"{owners[later].id} ({entries[later].kind}).")

    groups: list = []
    for (entry, state), op in zip(walk(ctx, entries), owners):
        try:
            items, _ = build(ctx, entry.kind, features[entry.feature_id], entry.tool, entry.params,
                             **state)
        except Refusal as exc:
            raise CamError(f"{op.id} ({entry.kind} of {entry.feature_id}) cannot be generated: {exc}.") from exc
        if not items:
            continue  # nothing to cut: no tool load for it
        if not groups or groups[-1][0].id != entry.tool.id:
            groups.append((entry.tool, []))
        ops = groups[-1][1]
        if ops and ops[-1][0] is op:
            ops[-1][1].extend(items)
            ops[-1][3].append(entry.feature_id)
        else:
            ops.append([op, list(items), entry.params, [entry.feature_id]])
    return groups


def _header(writer: Writer, ctx, part: PartModel, tools: list[Tool], number: int, extra: list[str]) -> None:
    s = ctx.settings
    title = comment_text(FilePath(part.filename).stem, 40) or "PART"
    writer.add("%")
    writer.add(f"O{number:05d} ({title})")
    writer.comment(f"PART: {FilePath(part.filename).stem}")
    for line in extra:
        writer.comment(line)
    unit = "MM" if writer.mm else "INCH"
    writer.comment(f"UNITS {unit} - SET SETTING 9 TO {unit}")
    writer.comment("SETTING 113 = MANUAL FOR THE M06 TOOL PROMPT" if s.emit_m06
                   else "MANUAL TOOL CHANGE AT EACH M00")
    writer.comment("G54 X0 Y0 = FRONT LEFT CORNER OF STOCK, Z0 = STOCK TOP")
    writer.comment("STOCK " + " ".join(f"{a}{writer.num(v)}" for a, v in zip("XYZ", ctx.stock)))
    if s.workholding == "vise":
        jaw_top = -ctx.stock[2] + s.grip_depth
        writer.comment(f"VISE GRIP {writer.num(s.grip_depth)} JAW TOP Z{writer.num(jaw_top)}")
    for tool in tools:
        writer.comment(f"T{tool.t} H{tool.h:02d} {tool.name}")
    writer.comment("VERIFY WITH DRY RUN BEFORE CUTTING")
    writer.add("G21" if writer.mm else "G20")
    writer.add("G00 G90 G17 G40 G49 G80 G54")


def _tool_change(writer: Writer, ctx, tool: Tool, rpm: int, first: tuple[float, float]) -> None:
    s = ctx.settings
    writer.add("M05")
    writer.add("G53 G49 Z0.")
    tail = f" - SET H{tool.h:02d}"
    name = comment_text(f"INSTALL T{tool.t} {tool.name}", 60 - len(tail))
    writer.add(f"M00 ({name}{tail})")
    if s.emit_m06:
        writer.add(f"T{tool.t} M06")
    writer.reset()
    x, y = first
    writer.add(f"G00 G90 G54 X{writer.num(x)} Y{writer.num(y)}")
    writer.add(f"S{rpm} M03")
    writer.add(f"G43 H{tool.h:02d} Z{writer.num(s.clearance_z)}")
    writer.motion = "G00"
    writer.words.update({"X": writer.num(x), "Y": writer.num(y), "Z": writer.num(s.clearance_z)})
    writer.pos = [x, y, s.clearance_z]


def _setup_of(cycle: Cycle) -> tuple:
    return (cycle.code, round(cycle.z, 4), cycle.r, cycle.q and round(cycle.q, 4), cycle.f)


def _operation_title(op_id: str, kind: str, feature_ids: list[str]) -> str:
    """`OP30 POCKET P1`: op id first, then whole feature ids as far as 60 characters allow."""
    title = comment_text(f"{op_id} {kind.replace('_', ' ')}", 60)
    for fid in feature_ids:
        longer = f"{title} {comment_text(fid)}"
        if len(longer) > 60:
            break
        title = longer
    return title


def _body(writer: Writer, ctx, group) -> None:
    tool, ops = group
    s = ctx.settings
    rpm = ops[0][2].rpm
    first = ops[0][1][0]
    for index, (op, items, params, feature_ids) in enumerate(ops):
        writer.add(f"({_operation_title(op.id, op.kind, feature_ids)})")
        if index == 0:
            _tool_change(writer, ctx, tool, rpm, (first.x, first.y))
        elif params.rpm != rpm:
            rpm = params.rpm
            writer.add(f"S{rpm} M03")
        pending: list[Cycle] = []
        for item in [*items, None]:
            same = isinstance(item, Cycle) and pending and _setup_of(item) == _setup_of(pending[0])
            if pending and not same:
                writer.cycles(pending, s.clearance_z)
                pending = []
            if isinstance(item, Cycle):
                pending.append(item)
            elif item is not None:
                writer.move(item)


def _end(writer: Writer) -> None:
    for line in ("M05", "G53 G49 Z0.", "M30", "%"):
        writer.add(line)


def _program(writer: Writer, number: int, tools: list[Tool], extra_minutes: float = 0.0) -> Program:
    return Program(name=f"O{number:05d}.nc", number=number, tool_ids=[t.id for t in tools],
                   text="\n".join(writer.lines) + "\n",
                   est_minutes=round(writer.minutes + extra_minutes, 2))


def generate(part: PartModel, plan: Plan, tools: list[Tool], settings: JobSettings,
             mode: str = "combined") -> list[Program]:
    """Post a plan. Raises CamError if an operation cannot be generated safely."""
    if mode not in MODES:
        raise CamError(f"Unknown export mode {mode!r}.")
    ctx = context(part, settings)
    groups = _groups(ctx, plan, tools)
    if not groups:
        return []

    if mode == "combined":
        writer = Writer(settings)
        used = list({tool.id: tool for tool, _ in groups}.values())
        _header(writer, ctx, part, used, settings.program_number, [])
        for group in groups:
            _body(writer, ctx, group)
        _end(writer)
        return [_program(writer, settings.program_number, used, len(groups) - 1)]

    # per-tool files are numbered after the combined program, so none can replace another
    count = len(groups)
    start = settings.program_number + 1
    if start + count - 1 > 8999:
        raise CamError(f"The {count} separate files would be numbered past O08999. "
                       f"Choose a program number of {8999 - count} or less.")
    programs = []
    for index, group in enumerate(groups):
        tool = group[0]
        writer = Writer(settings)
        following = (f"NEXT FILE: O{start + index + 1:05d}.NC" if index + 1 < count
                     else "THIS IS THE LAST FILE")
        _header(writer, ctx, part, [tool], start + index,
                [f"FILE {index + 1} OF {count}. RUN IN ORDER", following])
        _body(writer, ctx, group)
        _end(writer)
        programs.append(_program(writer, start + index, [tool]))
    return programs
