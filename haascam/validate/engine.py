"""validate(): the safety gate over the final G-code text (DESIGN.md section 5)."""

from __future__ import annotations

import math

import numpy as np
import shapely

from .. import machine
from ..models import JobSettings, PartModel, Program, Segment, Tool, Validation
from ..tools import effective_diameter
from . import material
from .findings import Findings
from .interpreter import Interpreter, Move, Results, home_z
from .labels import label_findings
from .simulate import (LATERAL_TOLERANCE, Cutter, Simulator, cell_size, side_engagement,
                       wall_check)
from .surface import Grid, Outlines, mesh_triangles, rasterise

SPINDLE_TO_TABLE_MIN = machine.SPINDLE_NOSE_MIN
# beyond the stock, the cutter edge may go one diameter plus this far (lead-ins); vises,
# clamps and screws live further out and are not modelled
OUTSIDE_STOCK_SLACK = 0.10
MAX_SEGMENT_POINTS = 2000


def validate(
    programs: list[Program], part: PartModel, tools: list[Tool], settings: JobSettings
) -> Validation:
    """Check one combined program, or the per-tool set in running order."""
    findings = Findings()
    library: dict[int, Tool] = {}
    for tool in tools:
        if tool.t in library:
            findings.add("tool-length", f"Two library tools use T{tool.t}. Give each tool its own number.")
        library[tool.t] = tool

    stock_x, stock_y, stock_z = part.stock
    results = Results()
    if not programs:
        findings.add("program-content", "There is no G-code program to check. Generate one.")
    for index, program in enumerate(programs):
        Interpreter(program, index, library, settings, stock_z, findings, results).run()
    names = [p.name for p in programs]
    moves = results.moves

    used = sorted({m.tool for m in moves if m.tool in library})
    cutters = {number: Cutter(library[number], settings.material) for number in used}

    _travel(results, findings)
    _z_checks(results, names, library, used, part, settings, findings)
    _vise_jaws(results, names, library, used, part, settings, findings)
    _outside_stock(moves, names, library, part, settings, findings)

    stats = _stats(results, settings)
    details = _details(results, stats, settings, part)

    tris = mesh_triangles(part)
    if not all(v > 0 and math.isfinite(v) for v in part.stock) or len(tris) == 0:
        findings.add("gouge", "The part model has no usable mesh or stock size, so nothing can be "
                     "verified against it. Reload the STEP file.")
    else:
        _simulate(moves, names, cutters, tris, part, settings, findings, stats, details)

    result = findings.result()
    label_findings(result, programs)  # after every check: labels never influence a result
    extra = ("vise-jaws",) if settings.workholding == "vise" else ()
    return Validation(
        findings=result,
        ok=not any(f.severity == "error" for f in result),
        stats=stats,
        segments=_segments(moves),
        checks=findings.checks(details, extra),
    )


def _simulate(moves, names, cutters, tris, part, settings, findings, stats, details) -> None:
    stock_x, stock_y, stock_z = part.stock
    cell, coarse = cell_size(cutters, stock_x, stock_y)
    if coarse:
        findings.add("gouge", f"Simulation cell enlarged to {cell:.4f} in to fit memory; fine detail is "
                     "checked less precisely.", severity="warning")
    grid = Grid(stock_x, stock_y, cell)
    surface = rasterise(tris, grid)
    # lowest finished surface within the lateral tolerance: keeps walls free of false gouges
    floor = surface.copy()
    t = LATERAL_TOLERANCE
    for dx, dy in ((t, 0.0), (-t, 0.0), (0.0, t), (0.0, -t)):
        np.minimum(floor, rasterise(tris, grid, dx, dy), out=floor)

    simulator = Simulator(grid, stock_x, stock_y, floor)
    simulator.run(moves, cutters)
    events = simulator.events
    side_engagement(moves, cutters, simulator)
    outlines = Outlines(tris)
    wall_check(moves, cutters, outlines, events)

    for (prog, line), (value, x, y) in sorted(events.rapid.items()):
        findings.add("rapid-in-stock", f"Rapid (G00) move runs into remaining stock near X{x:.3f} Y{y:.3f} "
                     f"({value:.3f} in deep). Retract above the stock first, or cut it with G01.",
                     line, names[prog])
    for (prog, line), (value, x, y) in sorted(events.gouge.items()):
        findings.add("gouge", f"Tool cuts {value:.4f} in below the finished part surface near "
                     f"X{x:.3f} Y{y:.3f}. Fix the depth or path.", line, names[prog])
    for (prog, line), (value, x, y) in sorted(events.lateral.items()):
        findings.add("gouge", f"Tool cuts {value:.4f} in sideways into a part wall near X{x:.3f} "
                     f"Y{y:.3f}. Check the tool diameter and the path offset.", line, names[prog])
    for (prog, line), (value, what) in sorted(events.holder.items()):
        findings.add("holder", f"Stock would be hit by {what}, {value:.3f} in too deep. Use a longer tool "
                     "or cut in shallower steps with more clearance.", line, names[prog])
    for prog, line in sorted(events.sidecut):
        findings.add("drill-sidecut", "A drill moves sideways while cutting material and will break. "
                     "Drills may only move straight down and up.", line, names[prog])
    for key, (_, x, y) in sorted(events.stepdown.items(), key=lambda item: -item[1][0]):
        depth, cap = events.caps[key]
        findings.add("stepdown", f"Cuts {depth:.3f} in deep in one pass near X{x:.3f} Y{y:.3f}; the dry limit "
                     f"for this cutter in {settings.material} is {cap:.3f} in. Use smaller step-downs.",
                     key[1], names[key[0]])
    for key, (angle, x, y) in sorted(events.plunge.items()):
        findings.add("plunge", f"End mill plunges {events.plunge_bite[key]:.3f} in into stock at {angle:.0f} "
                     f"degrees near X{x:.3f} Y{y:.3f}. Enter with a helix or ramp (3 degrees or less), or "
                     "from outside the stock.", key[1], names[key[0]])
    for key, (feed, library) in sorted(events.plunge_feed.items()):
        findings.add("plunge", f"Downward feed {feed:.1f} in/min into stock is well above this tool's plunge "
                     f"feed of {library:.1f} in/min. Slow down the descent.", key[1], names[key[0]],
                     severity="warning")
    for move, depth, cutter in events.holes:
        diameter = 2 * cutter.radius
        if cutter.kind != "drill":
            continue
        if depth > 3 * diameter + 0.001 and move.cycle != 83:
            findings.add("peck", f"Hole is {depth:.3f} in deep, more than 3 x the {diameter:.4f} in drill. "
                         "Drill it with G83 pecking.", move.line, names[move.prog])
        if depth > cutter.tool.flute_length + 0.001:
            findings.add("holder", f"Hole is {depth:.3f} in deep but the drill flutes are only "
                         f"{cutter.tool.flute_length:.3f} in long, so chips cannot clear. Use a longer drill.",
                         move.line, names[move.prog])

    stats["max_gouge"] = max(
        [v[0] for v in events.gouge.values()] + [v[0] for v in events.lateral.values()], default=0.0
    )
    silhouette = material.mask_of(shapely.union_all(outlines.silhouette_parts()), grid)
    stats["max_leftover"] = material.leftover(simulator.heights, surface, silhouette, part, grid,
                                              settings, findings)
    details["tabs"] = material.tabs(simulator.heights, silhouette, outlines, part, grid, settings, findings)
    material.loose_slugs(simulator.heights, floor, part, grid, settings, findings)
    details["gouge"] = (f"No cut deeper than 0.003 in below, or 0.002 in sideways into, the finished part "
                        f"(simulation cell {cell:.4f} in).")
    details["leftover"] = f"Nothing more than {material.LEFTOVER_THRESHOLD} in left above the finished part."


def _travel(results: Results, findings: Findings) -> None:
    extents = results.extents
    for label, axis, limit in (("X", extents.x, machine.TRAVEL_X), ("Y", extents.y, machine.TRAVEL_Y)):
        low, high, where_low, where_high = axis
        if low > high:
            continue
        program, line = where_high
        if high - low > limit + 1e-4:
            findings.add("travel", f"{label} moves span {high - low:.3f} in (from {low:.3f} to {high:.3f}), "
                         f"more than the {limit:.2f} in travel. Re-orient, shrink or split the job.",
                         line, program)
        elif max(high, 0.0) - min(low, 0.0) > limit + 1e-4:
            findings.add("travel", f"The {label} toolpath fits the travel, but not together with {label}0 "
                         "(the stock corner you touch off). Set G54 by offset from another point.",
                         line, program, severity="warning")


def _outside_stock(moves: list[Move], names, library, part, settings, findings) -> None:
    """Nothing may go low beside the stock, where the work holding is."""
    stock_x, stock_y, _ = part.stock
    low_plane = settings.clearance_z - 1e-4
    worst: dict[tuple[int, int], tuple[float, float, float, float, float]] = {}
    for move in moves:
        tool = library.get(move.tool)
        if tool is None or min(move.z0, move.z1) >= low_plane:
            continue
        diameter = effective_diameter(tool)
        radius = diameter / 2
        start, end = 0.0, 1.0
        # the part of a feed move below the clearance plane; a rapid may dog-leg, so all of it
        if move.kind != "rapid" and max(move.z0, move.z1) > low_plane:
            crossing = (low_plane - move.z0) / (move.z1 - move.z0)
            start, end = (crossing, 1.0) if move.z1 < move.z0 else (0.0, crossing)
        for t in (start, end):
            x = move.x0 + (move.x1 - move.x0) * t
            y = move.y0 + (move.y1 - move.y0) * t
            beyond = max(radius - x, x + radius - stock_x, radius - y, y + radius - stock_y)
            excess = beyond - (diameter + OUTSIDE_STOCK_SLACK)
            key = (move.prog, move.line)
            if excess > 1e-4 and (key not in worst or beyond > worst[key][0]):
                worst[key] = (beyond, x, y, min(move.z0, move.z1), diameter + OUTSIDE_STOCK_SLACK)
    for (prog, line), (beyond, x, y, z, limit) in sorted(worst.items()):
        findings.add("outside-stock", f"The cutter reaches {beyond:.3f} in beyond the stock at X{x:.3f} "
                     f"Y{y:.3f} Z{z:.3f} (limit {limit:.3f} in below the clearance plane). Clamps and vises "
                     "are there. Check the work offset and path, or lift above clearance first.",
                     line, names[prog])


def _jaw_top(part: PartModel, settings: JobSettings) -> float:
    """G54 height of the vise jaw tops (DESIGN.md section 10)."""
    return -part.stock[2] + settings.grip_depth


def _z_checks(results: Results, names, library, used, part, settings, findings) -> None:
    moves = results.moves
    stock_z = part.stock[2]
    vise = settings.workholding == "vise"
    jaw_top = _jaw_top(part, settings)
    bottoms: dict[int, tuple[float, int, int]] = {}
    floors: dict[int, float] = {}
    for number in used:
        if vise:
            floors[number] = jaw_top
            continue
        tool = library[number]
        point = 0.0
        if tool.kind == "drill":
            point = effective_diameter(tool) / 2 / math.tan(math.radians(tool.tip_angle or 118.0) / 2)
        below = min(machine.DEFAULT_BREAKTHROUGH + point,
                    settings.spoilboard_thickness - machine.SPOILBOARD_RESERVE)
        floors[number] = -(stock_z + max(below, 0.0))

    for move in moves:
        number = move.tool
        if number not in floors:
            continue
        low = min(move.z0, move.z1)
        best = bottoms.get(number)
        if best is None or low < best[0]:
            bottoms[number] = (low, move.prog, move.line)
        if low < floors[number] - 2e-4:
            if vise:
                findings.add("z-floor", f"Z{low:.4f} is below the vise jaw top {floors[number]:.4f} "
                             "for this tool. The stock is gripped in the jaws there; keep every cut at "
                             "or above the jaw top.", move.line, names[move.prog])
            else:
                findings.add("z-floor", f"Z{low:.4f} is below the lowest allowed depth {floors[number]:.4f} "
                             "for this tool (stock bottom plus breakthrough, inside the spoilboard). "
                             "Reduce the depth.", move.line, names[move.prog])
        top = home_z(library[number], settings, stock_z)
        if move.z1 > top + 1e-3:
            findings.add("travel", f"Z{move.z1:.3f} is higher than the machine can go with T{number} "
                         f"(Z{top:.3f}). Lower the fixture or use a shorter stickout.",
                         move.line, names[move.prog])

    z_low, z_high = results.extents.z[0], results.extents.z[1]  # programmed Z, home excluded
    if z_high - z_low > machine.TRAVEL_Z + 1e-4:
        findings.add("travel", f"Z moves span {z_high - z_low:.3f} in, more than the "
                     f"{machine.TRAVEL_Z:.2f} in travel.")

    for number in used:
        tool = library[number]
        available = machine.SPINDLE_NOSE_MAX - tool.stickout
        needed = settings.fixture_height + stock_z + settings.clearance_z
        if available < needed - 1e-6:
            findings.add("z-stack", f"T{number} with {tool.stickout:.3f} in stickout reaches only "
                         f"{available:.3f} in above the table with the head up, but fixture, stock and "
                         f"clearance need {needed:.3f} in. Lower the fixture or use a shorter tool.",
                         key=number)
        low, prog, line = bottoms[number]
        nose = settings.fixture_height + stock_z + low + tool.stickout
        if nose < SPINDLE_TO_TABLE_MIN - 1e-6:
            findings.add("z-reach", f"T{number} cannot reach Z{low:.4f}: the spindle nose would have to be "
                         f"{nose:.3f} in above the table, below its {SPINDLE_TO_TABLE_MIN:.2f} in limit. "
                         "Raise the fixture or use a longer stickout.", line, names[prog])


def _vise_jaws(results: Results, names, library, used, part, settings, findings) -> None:
    """Vise jaws sit beside the stock at the jaw top height; nothing may go below them."""
    if settings.workholding != "vise":
        return
    stock_z = part.stock[2]
    expected = settings.top_allowance + part.size[2] + settings.grip_depth + machine.VISE_JAW_GAP
    if abs(stock_z - expected) > 1e-4:
        findings.add(
            "vise-jaws",
            f"The stock height {stock_z:.4f} in does not match the vise setup: top allowance "
            f"{settings.top_allowance:.4f} + part height {part.size[2]:.4f} + grip depth "
            f"{settings.grip_depth:.4f} + jaw gap {machine.VISE_JAW_GAP:.2f} = {expected:.4f} in. "
            "The program was made for other settings. Rebuild the job with the matching stock height.",
            key="vise-stock",
        )
    jaw_top = _jaw_top(part, settings)
    tolerance = 1e-4
    lowest: dict[int, tuple[float, int, int]] = {}
    for move in results.moves:
        if move.tool not in library:
            continue
        low = min(move.z0, move.z1)
        best = lowest.get(move.tool)
        if best is None or low < best[0]:
            lowest[move.tool] = (low, move.prog, move.line)
        if low < jaw_top - tolerance:
            findings.add(
                "vise-jaws",
                f"Z{low:.4f} at X{move.x1:.3f} Y{move.y1:.3f} is below the vise jaw top "
                f"Z{jaw_top:.4f}. The jaws are in the way beside the stock; keep every cut at or "
                f"above Z{jaw_top:.4f} and cut the part down to the part bottom only.",
                move.line, names[move.prog],
            )
    for number in used:
        tool = library[number]
        if number not in lowest:
            continue
        low, prog, line = lowest[number]
        nose = low + tool.stickout
        if nose < jaw_top - tolerance:
            findings.add(
                "vise-jaws",
                f"With T{number} at its lowest Z{low:.4f}, the collet nut at Z{nose:.4f} comes below "
                f"the vise jaw top Z{jaw_top:.4f}. Use a shorter stickout or keep the tool higher.",
                line, names[prog], key="nose",
            )


def _stats(results: Results, settings: JobSettings) -> dict[str, float]:
    cut = rapid = minutes = 0.0
    min_z = 0.0
    for move in results.moves:
        length = math.dist((move.x0, move.y0, move.z0), (move.x1, move.y1, move.z1))
        min_z = min(min_z, move.z1)
        if move.kind == "rapid":
            rapid += length
            minutes += length / machine.FEED_MAX
        else:
            cut += length
            if move.feed and move.feed > 0:
                minutes += length / move.feed
    return {
        "min_z": min_z,
        "max_rpm": max(results.rpms, default=0.0),
        "min_rpm": min(results.rpms, default=0.0),
        "max_feed": max(results.feeds, default=0.0),
        "cut_length": cut,
        "rapid_length": rapid,
        "minutes": minutes,
        "max_gouge": 0.0,
        "max_leftover": 0.0,
    }


def _details(results: Results, stats: dict[str, float], settings: JobSettings,
             part: PartModel | None = None) -> dict[str, str]:
    extents = results.extents

    def span(axis) -> float:
        return axis[1] - axis[0] if axis[0] <= axis[1] else 0.0

    if settings.workholding == "vise" and part is not None:
        jaw_top = _jaw_top(part, settings)
        z_floor_detail = f"Lowest Z {stats['min_z']:.4f} in stays above the vise jaw top {jaw_top:.4f}."
        vise_detail = ("No cutter or collet nut goes below the vise jaw top, and the stock height "
                       "matches the vise setup.")
    else:
        z_floor_detail = f"Lowest Z {stats['min_z']:.4f} in stays within the spoilboard limit."
        vise_detail = "Vise jaws are only checked for vise jobs."
    return {
        "safe-start": "Every program sets units, G90, G17, G40, G49, G80 and G54 before acting.",
        "units": f"Units are {settings.output_units} as requested.",
        "work-offset": "G54 is active for every move.",
        "tool-length": "Every Z move uses G43 with H equal to the tool number.",
        "spindle-range": f"Spindle speeds {stats['min_rpm']:.0f} to {stats['max_rpm']:.0f} RPM.",
        "spindle-on": "The spindle runs for every cut and whenever the tool is below clearance.",
        "feed-range": f"Highest feed {stats['max_feed']:.1f} in/min (limit {machine.FEED_MAX:.0f}).",
        "outside-stock": "Nothing goes low further beyond the stock than a normal lead-in.",
        "travel": (f"X span {span(extents.x):.3f} in, Y span {span(extents.y):.3f} in, "
                   f"Z span {span(extents.z):.3f} in."),
        "z-floor": z_floor_detail,
        "vise-jaws": vise_detail,
        "rapid-in-stock": "No rapid move touches remaining stock.",
        "holder": "Flutes, shank and collet nut stay clear of the stock.",
        "z-stack": "Every tool fits above the fixture and stock with the head up.",
        "z-reach": "Every tool reaches its deepest cut.",
        "manual-change": "Each tool change stops the spindle, homes Z and pauses with M00 and a comment.",
        "peck": "Deep holes are pecked with G83.",
        "outline-not-cut": "The outline is cut free of the stock, or the job has no outline.",
        "end-block": "Each program ends with spindle off, Z home, M30 and %.",
        "comments": "Comments use the allowed characters only.",
        "no-coolant": "No coolant codes.",
        "syntax": "Every word belongs to the supported Haas subset.",
        "arc": "All arcs have consistent centres.",
        "drill-sidecut": "Drills only move straight up and down in material.",
        "stepdown": f"No end mill cuts deeper in one pass than the dry limit for {settings.material}.",
        "plunge": "End mills enter stock by ramp, helix or from the side, never straight down.",
        "loose-slug": "No piece of stock is cut completely free.",
        "program-content": "The programs contain cutting moves.",
    }


def _segments(moves: list[Move]) -> list[Segment]:
    """Join consecutive moves of one kind and tool; break at each change of Z level."""
    segments: list[Segment] = []
    points: list[float] = []
    state = None
    end = None
    head: Move | None = None

    def flush() -> None:
        if head is not None:
            segments.append(Segment(kind=head.kind, line=head.line, tool=head.tool, points=points))

    for move in moves:
        level = round(move.z0, 4) if abs(move.z1 - move.z0) < 1e-6 else None
        key = (move.prog, move.kind, move.tool, level)
        start = (move.x0, move.y0, move.z0)
        if (key != state or end is None or len(points) >= 3 * MAX_SEGMENT_POINTS
                or math.dist(start, end) > 1e-5):
            flush()
            head, state = move, key
            points = list(start)
        end = (move.x1, move.y1, move.z1)
        points.extend(end)
    flush()
    return segments
