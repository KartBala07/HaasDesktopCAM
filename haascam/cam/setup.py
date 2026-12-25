"""The deterministic Tool Setup & Touch-Off Sheet."""

from __future__ import annotations

from .. import machine
from ..models import JobSettings, Plan, SetupStep, Tool
from ..tools import effective_diameter, tool_warnings

PAPER = 0.003


def _vise_steps(settings: JobSettings) -> list[str]:
    """Fixing the stock in a vise, without a spoilboard."""
    grip = settings.grip_depth
    gap = machine.VISE_JAW_GAP
    return [
        "Clean the vise jaws, bed and parallels. Set the stock on the parallels, top face up.",
        f"Grip exactly {grip:.3f} in of the stock, no more: the jaw tops must be no higher than "
        f"{grip:.3f} in above the stock underside. Higher jaws can be hit by the cutter. This "
        f"leaves {gap:.3f} in of free stock between the jaws and the finished part.",
        "Tighten the vise, tap the stock down onto both parallels, and check that neither parallel "
        "moves.",
        f"Measure from the table to the stock underside. This job assumes {settings.fixture_height:.3f} "
        "in. If yours differs, change \"Table to stock underside\" on the Part tab and generate the "
        "G-code again before cutting.",
    ]


def _second_setup(settings: JobSettings) -> str:
    grip = settings.grip_depth + machine.VISE_JAW_GAP
    return (f"After this program the part is still joined to {grip:.3f} in of stock underneath. "
            "Turn it over, hold it by the finished sides and face that grip stock off as a second "
            "setup. This program does not do it.")


def _touch_off(tool: Tool, settings: JobSettings, faced: bool) -> list[str]:
    """Touch-off instructions ending in the exact correction to type into the H offset."""
    calibration = tool.calibration
    method = calibration.method or "paper"
    surface = -settings.top_allowance if faced else 0.0
    where = (f"the faced top (it is now at Z{surface:.4f})" if faced else "the raw stock top (Z0)")
    steps = []
    if faced:
        steps.append("Facing has removed the original stock top, so do NOT expect Z0 there. Touch off "
                     f"on a flat part of {where} that no earlier tool has cut, usually a corner of the "
                     "stock outside the part.")
    else:
        steps.append(f"Touch off on a flat part of {where} that no earlier tool has cut.")
    gap = 0.0
    if method == "paper":
        gap = PAPER
        steps.append(f"Lay a strip of paper (about {PAPER:.3f} in) on that spot. With the spindle "
                     "stopped, jog Z down slowly in .001 steps until the paper just drags.")
    elif method == "gauge_block":
        gap = calibration.gauge_thickness or 0.0
        size = f"{gap:.4f} in gauge block" if gap else "gauge block (measure its thickness, T)"
        steps.append(f"Jog the tool to just above the {size} position, then lower in .001 steps and "
                     "slide the block under the tip after each step. Stop when it just slides with a "
                     "light drag. Never jog down onto the block.")
    else:
        steps.append("Probe the tool tip on that surface with your touch probe or tool setter, "
                     "following the machine's own probing procedure.")
    steps.append(f"Highlight the H{tool.h:02d} length offset and press TOOL OFFSET MEASURE (*).")
    if method == "gauge_block" and not gap:
        steps.append(f"Correct H{tool.h:02d}: add {surface:+.4f} minus T (your block thickness). Type "
                     "that value and press ENTER, which adds to the stored number (*).")
        return steps
    # MEASURE takes the touched position as Z0. It was at `surface`, plus whatever was in between.
    correction = -surface - gap
    if abs(correction) > 5e-5:
        parts = []
        if faced:
            parts.append(f"+{-surface:.4f} for the faced surface")
        if gap:
            parts.append(f"-{gap:.4f} for the {'paper' if method == 'paper' else 'gauge block'}")
        steps.append(f"Correct H{tool.h:02d}: type {correction:+.4f} and press ENTER, which adds to the "
                     f"stored number (*). That is {' and '.join(parts)}. Check the new value on screen.")
    else:
        steps.append(f"No correction to H{tool.h:02d} is needed.")
    return steps


def setup_sheet(plan: Plan, tools: list[Tool], settings: JobSettings) -> list[SetupStep]:
    """One entry per tool load, in program order."""
    by_id = {t.id: t for t in reversed(tools)}
    loads: list[tuple[Tool, list]] = []
    for op in plan.operations:
        tool = by_id.get(op.tool_id)
        if tool is None:
            continue
        if not loads or loads[-1][0].id != tool.id:
            loads.append((tool, []))
        loads[-1][1].append(op)

    unit = "MM" if settings.output_units == "mm" else "INCH"
    sheet = []
    faced = False
    for number, (tool, ops) in enumerate(loads, start=1):
        steps: list[str] = []
        warnings: list[str] = [f.message for f in tool_warnings(tool)]
        if number == 1:
            if settings.workholding == "vise":
                fix = _vise_steps(settings)
            else:
                fix = [
                    "Fix the stock on the sacrificial board so nothing is within the tool path: "
                    f"at least {settings.spoilboard_thickness:.3f} in of board under the whole part, stock "
                    f"underside {settings.fixture_height:.3f} in above the table.",
                ]
            steps += [
                f"Before anything else: set Setting 9 to {unit} and Setting 113 (tool change method) to "
                "Manual (*).",
                *fix,
                "Set G54: X0 Y0 at the front-left corner of the stock. Set the G54 Z value to 0 (Z is "
                "carried by each tool's H offset).",
                "Warm up the spindle before cutting if the machine has been idle for 4 days or more; "
                "follow the warm-up procedure in the machine's own manual (*).",
                "Each tool is touched off after it is clamped. If your control will not let you jog and "
                "measure offsets while stopped at M00, export one file per tool and touch off before "
                "starting each file (*).",
            ]
            warnings.append("Items marked (*) come from the NGC manual for full-size mills: confirm them "
                            "on your Desktop Mill.")
        runout = tool.calibration.runout
        if runout is not None and runout > 0.002:
            warnings.append(f"Runout {runout:.4f} in is high: clean the collet, nut and shank and reseat "
                            "the tool before cutting.")
        steps += [
            "Wait for the spindle to stop and the program to hold at M00. Remove the previous tool.",
            "Clean the spindle taper, ER11 collet, nut and shank. Snap the collet into the nut first, "
            f"then insert T{tool.t} {tool.name} (shank {tool.shank_diameter:.4f} in).",
            f"Set the stickout to {tool.stickout:.3f} in from the nut face to the tip, then tighten "
            "firmly with both wrenches.",
            *_touch_off(tool, settings, faced),
            f"Check: in MDI run G53 G49 Z0. then G00 G90 G54 to a clear spot over the stock, then "
            f"G43 H{tool.h:02d} and jog down until the work position reads Z{'25.' if unit == 'MM' else '1.'} "
            f"The tip must then be {'25 mm' if unit == 'MM' else '1.000 in'} above the stock top (Z0); "
            "confirm with a 1 in block or rule. If the head tops out before that, check at a lower "
            "height. If the gap is wrong, stop and touch off again.",
            f"Confirm cutting diameter {effective_diameter(tool):.4f} in matches the tool in your hand, "
            "close the door, and press CYCLE START to continue.",
        ]
        if faced is False and any(op.kind == "face" for op in ops):
            faced = True
        sheet.append(SetupStep(
            tool_id=tool.id, t=tool.t, h=tool.h, d=tool.d,
            title=f"Tool {number} of {len(loads)}: T{tool.t} {tool.name} "
                  f"({', '.join(op.id + ' ' + op.kind.replace('_', ' ') for op in ops)})",
            steps=steps, warnings=warnings, written_by="rules"))
    if settings.workholding == "vise" and sheet:
        sheet[-1].steps.append(_second_setup(settings))
    return sheet
