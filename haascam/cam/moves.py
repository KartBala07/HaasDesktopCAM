"""Toolpath representation. All heights are inches in the G54 frame."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .common import TAN_RAMP
from .geom import Loop


@dataclass(frozen=True, slots=True)
class Move:
    kind: str  # "rapid", "feed" or "arc" (arcs are full circles, possibly helical)
    x: float
    y: float
    z: float
    f: float = 0.0
    cw: bool = False
    cx: float = 0.0
    cy: float = 0.0
    level: float = 0.0  # depth the no-gouge self check uses for this move


@dataclass(frozen=True, slots=True)
class Cycle:
    code: int  # 81 or 83
    x: float
    y: float
    z: float
    r: float
    q: float | None
    f: float


class Path:
    """Builds moves so that rapids only happen at or above the retract plane."""

    def __init__(self, clearance: float, retract_z: float, feed: float, plunge: float):
        self.clearance = clearance
        self.retract_z = retract_z
        self.feed_rate = feed
        self.plunge = plunge
        self.items: list[Move | Cycle] = []
        self.x: float | None = None
        self.y: float | None = None
        self.z = clearance
        self.level: float | None = None
        self.rings: list = []  # (bounds, Loop) already used, so that depths share vertices

    def _add(self, kind: str, x: float, y: float, z: float, f: float = 0.0, **arc) -> None:
        level = min(z, self.z) if self.level is None else min(self.level, z)
        self.items.append(Move(kind, x, y, z, f, level=level, **arc))
        self.x, self.y, self.z = x, y, z

    def retract(self) -> None:
        if self.x is None:
            return
        if self.z < self.retract_z - 1e-9:
            self._add("feed", self.x, self.y, self.retract_z, self.feed_rate)
        if self.z < self.clearance - 1e-9:
            self._add("rapid", self.x, self.y, self.clearance)

    def goto(self, x: float, y: float) -> None:
        """Lift and rapid to (x, y) at the clearance plane."""
        self.retract()
        self.z = self.clearance
        self._add("rapid", x, y, self.clearance)

    def down(self, z: float, f: float | None = None) -> None:
        """Straight down at the current position. Callers only do this through air."""
        if self.z > self.retract_z + 1e-9 and z < self.retract_z:
            self._add("rapid", self.x, self.y, self.retract_z)
        if abs(z - self.z) > 1e-9:
            self._add("feed", self.x, self.y, z, f or self.plunge)

    def feed(self, x: float, y: float, z: float | None = None, f: float | None = None) -> None:
        self._add("feed", x, y, self.z if z is None else z, f or self.feed_rate)

    def circle(self, cx: float, cy: float, z: float, f: float, cw: bool = False) -> None:
        """One full turn starting and ending here, descending to z."""
        self._add("arc", self.x, self.y, z, f, cw=cw, cx=cx, cy=cy)

    def cycle(self, cycle: Cycle) -> None:
        self.items.append(cycle)
        self.x, self.y, self.z = cycle.x, cycle.y, self.clearance

    def ramp(self, loop: Loop, s: float, z_to: float, f: float) -> float:
        """Descend along the loop from here at the ramp angle. Returns the end position."""
        z_from = self.z
        if z_from - z_to <= 1e-9:
            return s
        length = (z_from - z_to) / TAN_RAMP
        points: list[tuple[float, float, float]] = []
        for point in loop.walk(s, s + length):
            # a step of a few tenths of a thou rounds to a steep little plunge: merge it
            if points and math.dist(points[-1][:2], point[:2]) < 0.001:
                points[-1] = point
            else:
                points.append(point)
        if len(points) > 1 and math.dist((self.x, self.y), points[0][:2]) < 0.001:
            points.pop(0)
        for x, y, at in points:
            self.feed(x, y, z_from - (z_from - z_to) * (at - s) / length, f)
        return s + length

    def follow(self, loop: Loop, s0: float, s1: float, f: float | None = None) -> None:
        for x, y, _ in loop.walk(s0, s1):
            self.feed(x, y, None, f)
