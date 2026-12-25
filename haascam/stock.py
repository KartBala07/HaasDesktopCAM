"""Stock size and stock plan (DESIGN.md section 10).

Every length is in inches. `stock_size` is the only place the stock dimensions are worked out;
the loader and the API both call it.
"""

from __future__ import annotations

import math

from . import machine
from .models import JobSettings

MAX_STOCK_DIMENSION = 100.0


def _checked(size) -> tuple[float, float, float]:
    try:
        values = tuple(float(v) for v in size)
    except (TypeError, ValueError) as exc:
        raise ValueError("The part size must be three numbers in inches.") from exc
    if len(values) != 3:
        raise ValueError("The part size must be three numbers in inches.")
    for axis, value in zip("XYZ", values):
        if not math.isfinite(value):
            raise ValueError(f"The {axis} size must be a finite number of inches.")
        if value <= 0:
            raise ValueError(f"The {axis} size must be greater than zero.")
        if value > MAX_STOCK_DIMENSION:
            raise ValueError(
                f"The {axis} size {value:.3f} in is more than {MAX_STOCK_DIMENSION:.0f} in; "
                "check the units the model was exported in."
            )
    return values


def bottom_allowance(settings: JobSettings) -> float:
    """Stock below the part bottom: none on the board, grip plus jaw gap in a vise."""
    if settings.workholding == "vise":
        return settings.grip_depth + machine.VISE_JAW_GAP
    return 0.0


def stock_size(size, settings: JobSettings) -> tuple[float, float, float]:
    """The block the program assumes, from the oriented part size and the settings."""
    x, y, z = _checked(size)
    return (
        round(x + 2 * settings.margin_xy, 6),
        round(y + 2 * settings.margin_xy, 6),
        round(settings.top_allowance + z + bottom_allowance(settings), 6),
    )


def stock_plan(size, settings: JobSettings) -> dict:
    """Minimum and current stock, shortfalls and short notes for the operator."""
    x, y, z = _checked(size)
    workholding = settings.workholding
    margin_min = float(machine.MIN_MARGIN[workholding])
    grip = float(settings.grip_depth) if workholding == "vise" else 0.0
    gap = float(machine.VISE_JAW_GAP) if workholding == "vise" else 0.0

    top = float(machine.MIN_TOP_ALLOWANCE)
    z_parts = [
        {"key": "top", "label": "Facing allowance", "value": top},
        {"key": "part", "label": "Finished part height", "value": z},
    ]
    if workholding == "vise":
        z_parts += [
            {"key": "gap", "label": "Clear stock above the jaws", "value": gap},
            {"key": "grip", "label": "Held in the vise", "value": grip},
        ]
    minimum = [x + 2 * margin_min, y + 2 * margin_min, sum(p["value"] for p in z_parts)]
    current = list(stock_size((x, y, z), settings))
    part = [x, y, z]

    short = []
    for axis, need, have in zip("xyz", minimum, current):
        if need > have + 1e-9:
            short.append({"axis": axis, "need": need, "have": have})

    notes = [
        "The program assumes exactly this block. If yours is bigger, change the margin and top "
        "allowance to match it, then re-analyze."
    ]
    if short:
        axes = ", ".join(s["axis"].upper() for s in short)
        notes.append(
            f"The current settings give less than the minimum stock on {axes}; increase the "
            "margin or top allowance before cutting."
        )
    if workholding == "vise":
        notes += [
            f"The vise must open at least {current[1]:.3f} in, measured front to back, if the "
            "jaws hold the front and back faces.",
            "The grip stock stays under the part. Turn it over and face it off afterwards.",
        ]
    return {
        "workholding": workholding,
        "part": part,
        "minimum": minimum,
        "current": current,
        "ok": not short,
        "short": short,
        "z_parts": z_parts,
        "margin_min": margin_min,
        "notes": notes,
    }
