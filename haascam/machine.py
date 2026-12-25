"""Haas Desktop Mill limits (DESIGN.md section 6), unit helpers and clamps."""

from __future__ import annotations

from .models import Finding

# Travel, inches
TRAVEL_X = 6.00
TRAVEL_Y = 10.00
TRAVEL_Z = 3.00
TRAVEL = (TRAVEL_X, TRAVEL_Y, TRAVEL_Z)

# Spindle and feed
RPM_MIN = 1500
RPM_MAX = 15000
FEED_MAX = 140.0  # in/min, applies to cutting feeds and caps rapids

# Z stack: the spindle nose is at most this far above the table, so with the head fully up
# the tool tip is only SPINDLE_NOSE_MAX - stickout above it (DESIGN.md section 9).
SPINDLE_NOSE_MAX = 3.2
SPINDLE_NOSE_MIN = SPINDLE_NOSE_MAX - TRAVEL_Z  # lowest the nose gets above the table

# ER11 collet
ER11_MAX_SHANK = 0.276  # inches (7 mm)

# Z safety below the stock (section 2)
DEFAULT_BREAKTHROUGH = 0.02  # through cuts below stock bottom, plus drill point for drills
SPOILBOARD_RESERVE = 0.05  # never closer than this to the underside of the spoilboard

# Dry cutting
MAX_PECK_FACTOR = 1.0  # peck <= 1.0 x D

MM_PER_INCH = 25.4

_EPS = 1e-6


def mm_to_in(mm: float) -> float:
    return mm / MM_PER_INCH


def in_to_mm(inches: float) -> float:
    return inches * MM_PER_INCH


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def clamp_rpm(rpm: float) -> int:
    return int(round(clamp(rpm, RPM_MIN, RPM_MAX)))


def clamp_feed(feed: float) -> float:
    """Cap a feed at FEED_MAX. Zero or negative input is a caller error."""
    if feed <= 0:
        raise ValueError(f"Feed must be positive, got {feed}")
    return min(feed, FEED_MAX)


def check_envelope(size: tuple[float, float, float], source: str = "preflight") -> list[Finding]:
    """One error finding (envelope-x/y/z) per axis on which `size` (inches) exceeds travel."""
    findings = []
    for axis, value, limit in zip("xyz", size, TRAVEL):
        if value > limit + _EPS:
            findings.append(
                Finding(
                    severity="error",
                    code=f"envelope-{axis}",
                    message=(
                        f"{axis.upper()} size {value:.3f} in exceeds the {limit:.2f} in travel. "
                        "Re-orient, resize or split the part."
                    ),
                    source=source,
                )
            )
    return findings
