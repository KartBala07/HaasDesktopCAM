"""Tool library, calibration and JSON persistence.

All dimensions are inches. Every shank fits an ER11 collet.
"""

from __future__ import annotations

import builtins
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import get_args

from . import machine, materials
from .models import Calibration, Finding, Material, Tool

_EPS = 1e-6
ALL_MATERIALS: tuple[Material, ...] = get_args(Material)


def default_cutting(kind: str, diameter: float, flutes: int) -> dict:
    return {m: materials.starting_cutting_data(kind, diameter, flutes, m) for m in ALL_MATERIALS}


def _tool(
    tool_id: str,
    name: str,
    kind: str,
    diameter: float,
    shank: float,
    flutes: int,
    flute_length: float,
    stickout: float,
    number: int,
    tip_angle: float | None = None,
    tip_diameter: float = 0.0,
) -> Tool:
    return Tool(
        id=tool_id,
        name=name,
        kind=kind,
        diameter=diameter,
        shank_diameter=shank,
        flutes=flutes,
        flute_length=flute_length,
        stickout=stickout,
        tip_angle=tip_angle,
        tip_diameter=tip_diameter,
        t=number,
        h=number,
        d=number,
        cutting=default_cutting(kind, diameter, flutes),
    )


def default_tools() -> list[Tool]:
    tools = [_tool("spot-250-90", "1/4 in 90 deg spot drill", "spot", 0.25, 0.25, 2, 0.75, 1.0, 1, 90.0)]

    drills = [  # id, label, diameter, flute length (screw machine length)
        ("drill-n43", "#43", 0.089, 0.625),
        ("drill-7-64", "7/64", 0.1094, 0.8125),
        ("drill-1-8", "1/8", 0.125, 0.875),
        ("drill-n29", "#29", 0.136, 0.9375),
        ("drill-5-32", "5/32", 0.1562, 1.0),
        ("drill-n21", "#21", 0.159, 1.0625),
        ("drill-3-16", "3/16", 0.1875, 1.125),
        ("drill-n7", "#7", 0.201, 1.1875),
        ("drill-1-4", "1/4", 0.25, 1.375),
    ]
    for number, (tool_id, label, dia, flute) in enumerate(drills, start=2):
        tools.append(
            _tool(tool_id, f"{label} twist drill", "drill", dia, dia, 2, flute,
                  round(flute + 0.15, 4), number, 118.0)
        )

    # id, name, kind, diameter, shank, flute length, stickout, slot
    mills = [
        ("flat-1-32", "1/32 in 2FL flat end mill", "flat", 0.03125, 0.125, 0.094, 0.5, 11),
        ("flat-1-16", "1/16 in 2FL flat end mill", "flat", 0.0625, 0.125, 0.25, 0.6, 12),
        ("flat-1-8", "1/8 in 2FL flat end mill", "flat", 0.125, 0.125, 0.5, 0.8, 13),
        ("flat-1-4", "1/4 in 2FL flat end mill", "flat", 0.25, 0.25, 0.75, 1.1, 14),
        ("ball-1-16", "1/16 in 2FL ball end mill", "ball", 0.0625, 0.125, 0.25, 0.6, 15),
        ("ball-1-8", "1/8 in 2FL ball end mill", "ball", 0.125, 0.125, 0.5, 0.8, 16),
        ("ball-1-4", "1/4 in 2FL ball end mill", "ball", 0.25, 0.25, 0.75, 1.1, 17),
    ]
    for tool_id, name, kind, dia, shank, flute, stickout, number in mills:
        tools.append(_tool(tool_id, name, kind, dia, shank, 2, flute, stickout, number))

    # for parts too thick for the standard 1/4: it deflects more, so it is run gentler
    reach = _tool("flat-1-4-long", "1/4 in 2FL long-reach flat end mill", "flat", 0.25, 0.25, 2, 1.0,
                  1.25, 19)
    reach.cutting = {
        material: data.model_copy(update={
            "stepdown": round(0.7 * data.stepdown, 4),
            "feed": round(0.7 * data.feed, 1),
            "plunge": round(0.7 * data.plunge, 1),
        })
        for material, data in reach.cutting.items()
    }
    tools.append(reach)

    tools.append(
        _tool("chamfer-1-4-90", "1/4 in 90 deg chamfer mill", "chamfer", 0.25, 0.25, 2, 0.115, 0.9,
              18, 90.0, 0.02)
    )
    return tools


def effective_diameter(tool: Tool) -> float:
    """Measured diameter if calibrated, else nominal."""
    return tool.calibration.measured_diameter or tool.diameter


def is_calibrated(tool: Tool) -> bool:
    return tool.calibration.calibrated_at is not None


def tool_warnings(tool: Tool) -> list[Finding]:
    """Non-blocking problems with one tool."""
    warnings = []

    def warn(code: str, message: str) -> None:
        warnings.append(Finding(severity="warning", code=code, message=message, source="planner"))

    if tool.h != tool.t:
        warn("tool-h-mismatch",
             f"T{tool.t} {tool.name} uses length offset H{tool.h}. Set H to {tool.t}: "
             "a program with H different from T is rejected.")
    if tool.d != tool.t:
        warn("tool-d-mismatch",
             f"T{tool.t} {tool.name} uses diameter offset D{tool.d}. Check that D{tool.d} holds this tool's diameter.")
    if not is_calibrated(tool):
        warn("tool-uncalibrated",
             f"T{tool.t} {tool.name} is not calibrated. Measure it and touch it off before cutting.")
    return warnings


def validate_tool(tool: Tool, others: builtins.list[Tool] = ()) -> None:
    """Raise ValueError if the tool must not be stored."""
    label = f"T{tool.t} {tool.name}"
    if tool.shank_diameter > machine.ER11_MAX_SHANK + _EPS:
        raise ValueError(
            f"{label}: shank {tool.shank_diameter:.3f} in does not fit ER11 (max {machine.ER11_MAX_SHANK} in)."
        )
    if tool.stickout < tool.flute_length - _EPS:
        raise ValueError(
            f"{label}: stickout {tool.stickout:.3f} in is shorter than the flute length {tool.flute_length:.3f} in."
        )
    if tool.tip_diameter >= tool.diameter:
        raise ValueError(f"{label}: tip diameter must be smaller than the cutter diameter.")
    if tool.kind in ("drill", "spot", "chamfer") and tool.tip_angle is None:
        raise ValueError(f"{label}: a {tool.kind} tool needs a tip angle.")

    measured = tool.calibration.measured_diameter
    if measured is not None and abs(measured - tool.diameter) > max(0.01, 0.1 * tool.diameter):
        raise ValueError(
            f"{label}: measured diameter {measured} in is too far from nominal {tool.diameter} in. "
            "Check the units and the tool."
        )

    for material, data in tool.cutting.items():
        where = f"{label}, {material}"
        if not machine.RPM_MIN <= data.rpm <= machine.RPM_MAX:
            raise ValueError(f"{where}: {data.rpm} RPM is outside {machine.RPM_MIN}-{machine.RPM_MAX}.")
        if data.feed > machine.FEED_MAX or data.plunge > machine.FEED_MAX:
            raise ValueError(f"{where}: feed and plunge must not exceed {machine.FEED_MAX:.0f} in/min.")
        if tool.kind in ("flat", "ball"):
            cap = materials.max_stepdown(material, tool.diameter)
            if data.stepdown > cap + _EPS:
                raise ValueError(f"{where}: step-down {data.stepdown} in exceeds the dry limit {cap:.4f} in.")
        if data.peck is not None and data.peck > machine.MAX_PECK_FACTOR * tool.diameter + _EPS:
            raise ValueError(f"{where}: peck {data.peck} in exceeds {machine.MAX_PECK_FACTOR} x diameter.")

    for other in others:
        if other.id == tool.id:
            continue
        for letter, mine, theirs in (("T", tool.t, other.t), ("H", tool.h, other.h), ("D", tool.d, other.d)):
            if mine == theirs:
                raise ValueError(f"{label}: {letter}{mine} is already used by {other.name}.")


_LOCKS: dict[Path, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


class ToolStore:
    """JSON tool library. Seeded with the default tools when the file does not exist.

    get, delete and calibrate raise KeyError for an unknown id; rejected tools raise ValueError.
    Returned objects are copies, so changing them does not change the store.
    """

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(self.path.resolve(), threading.RLock())
        with self._lock:
            if not self.path.exists():
                self._write(default_tools())

    def _read(self) -> builtins.list[Tool]:
        if not self.path.exists():
            self._write(default_tools())
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return [Tool.model_validate(item) for item in raw["tools"]]
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"Tool library {self.path} is unreadable: {exc}") from exc

    def _write(self, tools: builtins.list[Tool]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"tools": [t.model_dump(mode="json") for t in sorted(tools, key=lambda t: t.t)]}
        handle, temp = tempfile.mkstemp(dir=self.path.parent, prefix=".tools-", suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                json.dump(payload, out, indent=2)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, self.path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def list(self) -> builtins.list[Tool]:
        with self._lock:
            return self._read()

    def get(self, tool_id: str) -> Tool:
        for tool in self.list():
            if tool.id == tool_id:
                return tool
        raise KeyError(tool_id)

    def upsert(self, tool: Tool) -> Tool:
        """Add or replace by id. Materials with no cutting data get starting values."""
        tool = Tool.model_validate(tool.model_dump())
        for material in ALL_MATERIALS:
            if material not in tool.cutting:
                tool.cutting[material] = materials.starting_cutting_data(
                    tool.kind, tool.diameter, tool.flutes, material
                )
        with self._lock:
            tools = self._read()
            validate_tool(tool, tools)
            self._write([t for t in tools if t.id != tool.id] + [tool])
        return tool

    def delete(self, tool_id: str) -> None:
        with self._lock:
            tools = self._read()
            remaining = [t for t in tools if t.id != tool_id]
            if len(remaining) == len(tools):
                raise KeyError(tool_id)
            self._write(remaining)

    def calibrate(self, tool_id: str, calibration: Calibration) -> Tool:
        """Store a calibration, stamping calibrated_at if the caller did not."""
        calibration = calibration.model_copy()
        if calibration.calibrated_at is None:
            calibration.calibrated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            tool = self.get(tool_id)
            tool.calibration = calibration
            return self.upsert(tool)
