"""Modal-state walk of one program: G-code text to elementary moves, plus all state checks.

Positions are the tool TIP in G54, in inches. Arcs become chords, canned cycles become
rapid and drill moves. Haas executes M codes after the motion on the same block.
"""

from __future__ import annotations

import math
import re
from typing import NamedTuple

from .. import machine
from ..models import JobSettings, Program, Tool
from ..tools import effective_diameter
from .findings import Findings
from .parser import Block, parse_line

EPS = 1e-6
ARC_TOLERANCE = 0.0005  # in, start radius against end radius
ARC_CHORD_ERROR = 0.0003  # in, maximum sagitta of the chords that replace an arc
PECK_REENTRY = 0.02  # in, G83 rapids back to this height above the last depth
MAX_PECKS = 2000
_INSTALL = re.compile(r"\bINSTALL T0*([0-9]+)\b")


class Move(NamedTuple):
    prog: int
    line: int
    tool: int  # T number
    kind: str  # "rapid" | "feed" | "plunge" | "drill"
    x0: float
    y0: float
    z0: float
    x1: float
    y1: float
    z1: float
    feed: float | None
    hole_bottom: float | None = None  # set on the move that starts a drilled hole
    cycle: int | None = None  # 81 / 83 when the hole comes from a canned cycle


class Extents:
    def __init__(self) -> None:
        self.x = [math.inf, -math.inf, None, None]  # min, max, (program, line) of each
        self.y = [math.inf, -math.inf, None, None]
        self.z = [math.inf, -math.inf, None, None]

    @staticmethod
    def note(axis: list, value: float, where: tuple[str, int]) -> None:
        if value < axis[0]:
            axis[0], axis[2] = value, where
        if value > axis[1]:
            axis[1], axis[3] = value, where


class Results:
    """What all programs together produced."""

    def __init__(self) -> None:
        self.moves: list[Move] = []
        self.extents = Extents()
        self.rpms: list[float] = []
        self.feeds: list[float] = []


def home_z(tool: Tool, settings: JobSettings, stock_z: float) -> float:
    """G54 height of the tool tip with the head fully up."""
    return machine.SPINDLE_NOSE_MAX - tool.stickout - settings.fixture_height - stock_z


class Interpreter:
    def __init__(
        self,
        program: Program,
        index: int,
        tools: dict[int, Tool],
        settings: JobSettings,
        stock_z: float,
        findings: Findings,
        results: Results,
    ) -> None:
        self.name = program.name
        self.text = program.text
        self.index = index
        self.tools = tools
        self.settings = settings
        self.stock_z = stock_z
        self.findings = findings
        self.results = results

        self.line = 0
        self.seen: set[int] = set()
        self.units: str | None = None
        self.scale = 1.0 if settings.output_units == "inch" else 1.0 / machine.MM_PER_INCH
        self.mode: int | None = None
        self.wcs = False
        self.comp_h: int | None = None
        self.tool_number: int | None = None
        self.tool: Tool | None = None
        self.pending_t: int | None = None
        self.pause: int | None = None  # tool named by the last M00, not yet loaded
        self.spindle = False
        self.s: float | None = None
        self.f: float | None = None
        self.x: float | None = None
        self.y: float | None = None
        self.z: float | None = None
        self.at_home = False
        self.cycle: dict[str, float] = {}
        self.ended = False
        self.started = False  # safe start has been judged
        self.opened = False
        self.closed = False
        self.number_seen = False
        self.cut_moves = 0

    def error(self, code: str, message: str, line: int | None = None, severity: str = "error") -> None:
        self.findings.add(code, message, self.line if line is None else line, self.name,
                          severity=severity, key=message)

    # ----- program level -------------------------------------------------

    def run(self) -> None:
        lines = self.text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        any_block = False
        for number, raw in enumerate(lines, start=1):
            self.line = number
            if raw.endswith("\r"):
                raw = raw[:-1]
            block = parse_line(raw, number, self.findings, self.name)
            if self.ended:
                if block.percent and not self.closed:
                    self.closed = True
                elif raw.strip():
                    self.error("end-block", "Text after M30. Only the closing % may follow it.")
                continue
            if block.empty:
                if not self.opened and block.comments:
                    self.error("safe-start", "The program must start with a % line.")
                    self.opened = True
                continue
            if not self.opened:
                self.opened = True
                if block.percent:
                    continue
                self.error("safe-start", "The program must start with a % line.")
            if block.percent:
                self.error("end-block", "'%' in the middle of the program, before M30. The control stops here.")
                continue
            any_block = True
            self.block(block)
        self.finish(len(lines), any_block)

    def finish(self, last_line: int, any_block: bool) -> None:
        line = max(last_line, 1)
        if not any_block:
            self.error("program-content", "The program is empty. Generate it again.", line)
        elif not self.cut_moves:
            self.error("program-content", "The program has no cutting moves. Generate it again.", line)
        if not self.ended:
            self.error("end-block", "No M30: the file is incomplete or truncated. "
                       "End with M05, G53 G49 Z0., M30 and %.", line)
        elif not self.closed:
            self.error("end-block", "No closing % after M30. The file may be truncated.", line)

    # ----- one block -----------------------------------------------------

    def block(self, block: Block) -> None:
        words, gcodes = block.words, block.gcodes

        if "O" in words:
            self.program_number(int(words["O"]))
        if gcodes:
            self.seen.update(gcodes)
            self.modal(gcodes)
        if not self.started and (
            block.mcodes or any(k in words for k in "XYZTSH") or 53 in gcodes or 43 in gcodes
        ):
            self.safe_start()

        self.length_offset(words, gcodes)

        for code in (0, 1, 2, 3, 81, 83):
            if code in gcodes:
                if code in (81, 83):
                    self.cycle = {}
                self.mode = code

        if "S" in words:
            self.s = words["S"]
            self.results.rpms.append(self.s)
            if not machine.RPM_MIN <= self.s <= machine.RPM_MAX:
                self.error("spindle-range", f"S{self.s:.0f} is outside {machine.RPM_MIN} to "
                           f"{machine.RPM_MAX} RPM. Change the spindle speed.")
        if "F" in words:
            self.f = words["F"] * self.scale
            self.results.feeds.append(self.f)
            if not 0 < self.f <= machine.FEED_MAX + 1e-4:
                self.error("feed-range", f"Feed {self.f:.2f} in/min is outside 0 to "
                           f"{machine.FEED_MAX:.0f} in/min. Lower or set the feed.")
        if "T" in words:
            self.pending_t = int(words["T"])

        self.motion(block)

        for code in block.mcodes:
            self.mcode(code, block)

    def program_number(self, number: int) -> None:
        if self.number_seen or self.started:
            self.error("safe-start", "Extra O word. A program has one number, on its second line.")
            return
        self.number_seen = True
        if not 1 <= number <= 8999:
            self.error("safe-start", f"Program number O{number:05d} is outside 1 to 8999 "
                       "(9000 and up is reserved for Haas macros).")

    def modal(self, gcodes: list[int]) -> None:
        for code, unit in ((20, "inch"), (21, "mm")):
            if code not in gcodes:
                continue
            if self.units is not None and self.units != unit:
                self.error("units", "The program switches between G20 and G21. Use one unit system.")
            if unit != self.settings.output_units:
                self.error("units", f"G{code} selects {unit} but the job is set to "
                           f"{self.settings.output_units}. Regenerate with matching units.")
            self.units = unit
            self.scale = 1.0 if unit == "inch" else 1.0 / machine.MM_PER_INCH
        if 80 in gcodes and self.mode in (81, 83):
            self.mode = None
            self.cycle = {}
        if 54 in gcodes:
            self.wcs = True

    def safe_start(self) -> None:
        self.started = True
        if not self.number_seen:
            self.error("safe-start", "No program number. Add an O line after the opening %.")
        if self.units is None:
            self.error("units", "No G20 or G21 before the program acts. Put the unit code in the safe start.")
        missing = [f"G{code:02d}" for code in (90, 17, 40, 49, 80, 54) if code not in self.seen]
        if self.units is None:
            missing.insert(0, "G20/G21")
        if missing:
            self.error("safe-start", f"The safe start is missing {', '.join(missing)}. "
                       "Start with G20 (or G21) then G00 G90 G17 G40 G49 G80 G54.")

    def length_offset(self, words: dict, gcodes: list[int]) -> None:
        if 49 in gcodes:
            self.comp_h = None
        if 43 in gcodes:
            if "H" not in words:
                self.error("tool-length", "G43 without an H word. Write G43 H<tool number>.")
                self.comp_h = None
                return
            self.comp_h = int(words["H"])
            self.check_h(self.comp_h)
        elif "H" in words:
            self.error("tool-length", "H word without G43. Write G43 H<tool number>.")

    def check_h(self, h: int) -> None:
        number, tool = self.tool_number, self.tool
        if number is None:
            self.error("tool-length", f"G43 H{h:02d} before any tool change block.")
        elif h != number:
            self.error("tool-length", f"G43 H{h:02d} does not match the tool in the spindle, T{number}. "
                       f"Use H{number:02d}.")
        elif tool is not None and tool.h != h:
            self.error("tool-length", f"T{number} is stored with length offset H{tool.h} in the tool library, "
                       f"but H must equal T. Set the library entry to H{number}.")

    def offset_ok(self) -> bool:
        number, tool = self.tool_number, self.tool
        return (
            number is not None
            and self.comp_h == number
            and (tool is None or tool.h == number)
        )

    def check_move_preconditions(self, has_z: bool) -> None:
        if self.units is None:
            self.error("units", "Motion before G20 or G21. Put the unit code in the safe start.")
        if not self.wcs:
            self.error("work-offset", "Motion without G54 active. Add G54 to the safe start and tool change.")
        if self.pause is not None and self.settings.emit_m06:
            self.error("manual-change", f"The M00 for T{self.pause} is not followed by T{self.pause} M06 "
                       "before the machine moves. Add the tool change line.")
            self.load(self.pause)
        if self.tool_number is None:
            self.error("manual-change", "The machine moves before any tool change block "
                       "(M05, G53 G49 Z0., M00 comment, tool change).")
        if has_z and not self.offset_ok():
            have = "no G43" if self.comp_h is None else f"G43 H{self.comp_h:02d}"
            want = "the tool's H" if self.tool_number is None else f"G43 H{self.tool_number:02d}"
            self.error("tool-length", f"Z move with {have} active. The control would use the wrong tool "
                       f"length; put {want} on the first Z move after the tool change.")

    # ----- motion --------------------------------------------------------

    def motion(self, block: Block) -> None:
        words, gcodes = block.words, block.gcodes
        has_x, has_y, has_z = "X" in words, "Y" in words, "Z" in words
        in_cycle = self.mode == 81 or self.mode == 83
        arc_line = self.mode == 2 or self.mode == 3
        for letter in "IJ":
            if letter in words and not arc_line:
                self.error("syntax", f"{letter} is only meaningful with G02 or G03. Remove it.")
        if not in_cycle:
            if "Q" in words:
                self.error("syntax", "Q is only meaningful in a G83 cycle. Remove it.")
            if "R" in words:
                self.error("arc" if arc_line else "syntax",
                           "R is not allowed here. Define arcs with I and J." if arc_line
                           else "R is only meaningful in a canned cycle. Remove it.")

        if 53 in gcodes:
            self.machine_home(block)
            return
        if in_cycle:
            if has_x or has_y or has_z or "R" in words or 81 in gcodes or 83 in gcodes:
                self.canned(block)
            return
        arc_words = arc_line and ("I" in words or "J" in words)
        if not (has_x or has_y or has_z or arc_words):
            return
        if self.mode is None:
            self.error("syntax", "Coordinates with no motion code active. Write G00, G01, G02 or G03.")
            return
        self.check_move_preconditions(has_z)

        scale = self.scale
        x = words["X"] * scale if has_x else self.x
        y = words["Y"] * scale if has_y else self.y
        z = words["Z"] * scale if has_z else self.z
        x0, y0, z0 = self.x, self.y, self.z
        known = x0 is not None and y0 is not None and z0 is not None
        if not known and not (self.at_home and self.mode == 0 and not has_z):
            self.error("safe-start", "Move before the X, Y and Z position is known. Retract with "
                       "G53 G49 Z0., then position X and Y, then apply G43 with Z.")
        self.note_position(x if has_x else None, y if has_y else None, z if has_z else None)
        self.x, self.y, self.z = x, y, z
        if has_z:
            self.at_home = False
        if arc_line:
            if x0 is None or y0 is None:
                self.error("arc", "Arc from an unknown position. Move to the start point first.")
            else:
                self.arc(words, x0, y0, z0 if z0 is not None else z, x, y, z)
            return
        if not known or x is None or y is None or z is None:
            return
        if self.mode == 0:
            self.emit("rapid", x0, y0, z0, x, y, z)
        else:
            vertical = abs(x - x0) < EPS and abs(y - y0) < EPS
            kind = "plunge" if vertical and z < z0 - EPS else "feed"
            hole = None
            if kind == "plunge" and self.tool is not None and self.tool.kind == "drill":
                hole = z
            self.emit(kind, x0, y0, z0, x, y, z, hole_bottom=hole)

    def machine_home(self, block: Block) -> None:
        words, gcodes = block.words, block.gcodes
        if (
            "Z" not in words
            or abs(words["Z"]) > EPS
            or "X" in words
            or "Y" in words
            or 49 not in gcodes
            or 43 in gcodes
            or any(g in gcodes for g in (1, 2, 3, 81, 83))
        ):
            self.error("syntax", "G53 is only supported as 'G53 G49 Z0.'. Rewrite the retract.")
            return
        if self.mode in (81, 83):
            self.error("syntax", "G53 while a canned cycle is active. Write G80 first.")
            self.mode, self.cycle = None, {}
        top = None if self.tool is None else home_z(self.tool, self.settings, self.stock_z)
        x, y, z = self.x, self.y, self.z
        if x is not None and y is not None and z is not None and top is not None and abs(top - z) > EPS:
            self.emit("rapid", x, y, z, x, y, top, retract=True)
        self.z = top
        self.at_home = True
        self.comp_h = None

    def note_position(self, x: float | None, y: float | None, z: float | None) -> None:
        extents, where = self.results.extents, (self.name, self.line)
        if x is not None:
            extents.note(extents.x, x, where)
        if y is not None:
            extents.note(extents.y, y, where)
        if z is not None:
            extents.note(extents.z, z, where)

    def arc(self, words, x0, y0, z0, x1, y1, z1) -> None:
        if "I" not in words and "J" not in words:
            self.error("arc", "Arc without I or J. Give the centre offsets from the start point.")
            return
        if x1 is None or y1 is None or z1 is None or z0 is None:
            self.error("arc", "Arc with an unknown start or end position.")
            return
        cx = x0 + words.get("I", 0.0) * self.scale
        cy = y0 + words.get("J", 0.0) * self.scale
        r0 = math.hypot(x0 - cx, y0 - cy)
        r1 = math.hypot(x1 - cx, y1 - cy)
        if r0 < 1e-4:
            self.error("arc", "Arc radius is zero. Fix I and J.")
            return
        if abs(r0 - r1) > ARC_TOLERANCE + EPS:
            self.error("arc", f"Arc centre is wrong: radius is {r0:.4f} in at the start and {r1:.4f} in "
                       f"at the end (limit {ARC_TOLERANCE} in). Recompute I and J.")
        if max(r0, r1) > 500:
            self.error("arc", "Arc radius is far beyond the machine travel. Fix I and J.")
            return
        a0 = math.atan2(y0 - cy, x0 - cx)
        a1 = math.atan2(y1 - cy, x1 - cx)
        direction = 1.0 if self.mode == 3 else -1.0
        sweep = (direction * (a1 - a0)) % (2 * math.pi)
        if sweep < 1e-9 or (abs(x1 - x0) < EPS and abs(y1 - y0) < EPS):
            sweep = 2 * math.pi
        radius = max(r0, r1)
        step = 2 * math.acos(max(-1.0, 1 - ARC_CHORD_ERROR / radius))
        count = max(1, math.ceil(sweep / step))
        fractions = {k / count for k in range(1, count + 1)}
        # quadrant points, so that the extents are exact
        for quarter in range(4):
            turn = (direction * (quarter * math.pi / 2 - a0)) % (2 * math.pi)
            if 1e-6 < turn < sweep - 1e-6:
                fractions.add(turn / sweep)
        px, py, pz = x0, y0, z0
        for fraction in sorted(fractions):
            if fraction >= 1 - 1e-12:
                qx, qy, qz = x1, y1, z1
            else:
                angle = a0 + direction * sweep * fraction
                r = r0 + (r1 - r0) * fraction
                qx = cx + r * math.cos(angle)
                qy = cy + r * math.sin(angle)
                qz = z0 + (z1 - z0) * fraction
            self.note_position(qx, qy, qz)
            self.emit("feed", px, py, pz, qx, qy, qz)
            px, py, pz = qx, qy, qz

    def canned(self, block: Block) -> None:
        words, code, scale = block.words, self.mode, self.scale
        defining = code in block.gcodes
        if not defining and not self.cycle:
            self.error("syntax", "Canned cycle continues without a valid definition.")
            return
        self.check_move_preconditions(True)
        cycle = self.cycle
        if defining:
            if self.z is None:
                self.error("safe-start", "Canned cycle before the Z position is known. "
                           "Apply G43 with a Z move first.")
                return
            cycle["initial"] = self.z
        for letter in "ZRQ":
            if letter in words:
                cycle[letter] = words[letter] * scale
        if "Z" not in cycle or "R" not in cycle or (code == 83 and "Q" not in cycle):
            self.error("syntax", f"G{code} needs Z, R{' and Q' if code == 83 else ''} on its first line.")
            self.cycle = {}
            return
        if code == 81 and "Q" in words:
            self.error("syntax", "Q has no effect in G81. Use G83 to peck.")
        x = words["X"] * scale if "X" in words else self.x
        y = words["Y"] * scale if "Y" in words else self.y
        if x is None or y is None:
            self.error("safe-start", "Canned cycle before X and Y are known. Position the tool first.")
            return
        initial, r, bottom = cycle["initial"], cycle["R"], cycle["Z"]
        if r > initial + EPS:
            self.error("syntax", f"Cycle R plane {r:.4f} is above the initial height {initial:.4f}.")
        if bottom >= r - EPS:
            self.error("syntax", f"Cycle depth Z{bottom:.4f} is not below the R plane {r:.4f}.")
            return
        q = cycle.get("Q", 0.0)
        if code == 83:
            if q <= 0:
                self.error("peck", "G83 needs a positive Q peck depth.")
                return
            if self.tool is not None:
                diameter = effective_diameter(self.tool)
                if q > machine.MAX_PECK_FACTOR * diameter + 1e-4:
                    self.error("peck", f"Peck Q{q:.4f} in is more than {machine.MAX_PECK_FACTOR:g} x the "
                               f"{diameter:.4f} in drill diameter. Use a smaller Q.")
            if (r - bottom) / q > MAX_PECKS:
                self.error("peck", f"Peck depth Q{q:.5f} in would need thousands of pecks. Use a larger Q.")
                q = (r - bottom) / MAX_PECKS

        self.note_position(x, y, bottom)
        self.note_position(None, None, r)
        x0 = x if self.x is None else self.x
        y0 = y if self.y is None else self.y
        self.x, self.y, self.z = x, y, initial
        self.at_home = False
        self.emit("rapid", x0, y0, initial, x, y, initial)
        self.emit("rapid", x, y, initial, x, y, r)
        if code == 81:
            self.emit("drill", x, y, r, x, y, bottom, hole_bottom=bottom, cycle=81)
            self.emit("rapid", x, y, bottom, x, y, initial)
            return
        depth, first = r, True
        while depth > bottom + 1e-7:
            start = r
            if not first:
                start = min(r, depth + PECK_REENTRY)
                self.emit("rapid", x, y, r, x, y, start)
            target = max(bottom, depth - q)
            self.emit("drill", x, y, start, x, y, target, hole_bottom=bottom if first else None, cycle=83)
            self.emit("rapid", x, y, target, x, y, r)
            depth, first = target, False
        self.emit("rapid", x, y, r, x, y, initial)

    def emit(self, kind, x0, y0, z0, x1, y1, z1, hole_bottom=None, cycle=None, retract=False) -> None:
        if abs(x1 - x0) < EPS and abs(y1 - y0) < EPS and abs(z1 - z0) < EPS:
            return
        feed = None
        if kind == "rapid":
            upward = abs(x1 - x0) < EPS and abs(y1 - y0) < EPS and z1 > z0
            if (not retract and not self.spindle and not upward
                    and min(z0, z1) < self.settings.clearance_z - 1e-4):
                self.error("spindle-on", f"Tool moves to Z{min(z0, z1):.4f}, below the clearance plane "
                           f"{self.settings.clearance_z:.3f}, with the spindle stopped. Add S... M03 first.")
        else:
            self.cut_moves += 1
            feed = self.f
            if not self.spindle:
                self.error("spindle-on", "Cutting move with the spindle stopped. Add S... M03 before it.")
            if feed is None or feed <= 0:
                self.error("feed-range", "Cutting move with no feed rate set. Put F on the first cutting "
                           "move after the tool change.")
        number = self.tool_number
        if number is None:
            return
        self.results.moves.append(
            Move(self.index, self.line, number, kind, x0, y0, z0, x1, y1, z1, feed, hole_bottom, cycle)
        )

    # ----- M codes -------------------------------------------------------

    def load(self, number: int) -> None:
        tool = self.tools.get(number)
        if tool is None:
            self.error("tool-length", f"T{number} is not in the tool library. Add the tool or regenerate.")
        elif tool.h != tool.t:
            self.error("tool-length", f"T{number} is stored with length offset H{tool.h} in the tool library, "
                       f"but H must equal T. Set the library entry to H{number}.")
        self.tool_number, self.tool = number, tool
        self.pause = None
        self.comp_h = None
        self.spindle = False
        self.s = self.f = None
        self.at_home = True
        self.z = None if tool is None else home_z(tool, self.settings, self.stock_z)

    def mcode(self, code: int, block: Block) -> None:
        if code == 3:
            if self.s is None:
                self.error("spindle-range", "M03 with no spindle speed. Write S<rpm> M03.")
            self.spindle = True
        elif code == 5:
            if self.spindle and not self.at_home and self.z is not None and self.z < -5e-4:
                self.error("spindle-on", f"Spindle stops (M05) with the tool at Z{self.z:.4f}, inside the "
                           "stock. Retract before stopping it.")
            self.spindle = False
        elif code == 0:
            self.program_pause(block)
        elif code == 6:
            self.tool_change(block)
        elif code == 30:
            self.end()

    def check_parked(self, what: str) -> None:
        if self.spindle:
            self.error("manual-change", f"{what} with the spindle running. Put M05 before it.")
        if not self.at_home:
            self.error("manual-change", f"{what} without Z at machine home. Put G53 G49 Z0. before it.")
        if self.mode in (81, 83):
            self.error("manual-change", f"{what} while a canned cycle is active. Put G80 before it.")

    def program_pause(self, block: Block) -> None:
        if any(k in block.words for k in "XYZ"):
            self.error("manual-change", "M00 on a line with motion. Put it on its own line.")
        if not block.comments:
            self.error("manual-change", "M00 without a comment on the same line. Say what the operator "
                       "must do, for example (INSTALL T2 ... - SET H02).")
        self.check_parked("M00")
        match = next((m for m in map(_INSTALL.search, block.comments) if m), None)
        if match is None:
            return
        number = int(match.group(1))
        if self.settings.emit_m06:
            self.pause = number
        else:
            self.load(number)

    def tool_change(self, block: Block) -> None:
        number = self.pending_t
        if any(k in block.words for k in "XYZ"):
            self.error("manual-change", "M06 on a line with motion. Put it on its own line.")
        if not self.settings.emit_m06:
            self.error("manual-change", "M06 is present although the job is set to emit_m06 off. "
                       "Remove the T and M06 line.")
        if number is None:
            self.error("manual-change", "M06 without a T number.")
            return
        if self.settings.emit_m06:
            if self.pause is None:
                self.error("manual-change", f"T{number} M06 without an M00 (INSTALL T{number} ...) pause before "
                           "it. The operator would not be told to fit the tool.")
            elif self.pause != number:
                self.error("manual-change", f"The M00 comment says install T{self.pause} but the change is "
                           f"T{number}. Make them match.")
        self.check_parked("Tool change")
        self.load(number)

    def end(self) -> None:
        self.ended = True
        if self.spindle:
            self.error("end-block", "M30 with the spindle still commanded on. Put M05 before it.")
        if not self.at_home:
            self.error("end-block", "M30 without Z at machine home. Put G53 G49 Z0. before it.")
        if self.mode in (81, 83):
            self.error("end-block", "A canned cycle is still active at M30. Add G80.")
