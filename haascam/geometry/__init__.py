"""STEP file -> PartModel (DESIGN.md sections 1, 2, 5 and 9).

`load_part` and `suggest_orientation` run OpenCASCADE in a spawned child process, so a
malformed file can crash or hang without taking the caller down. The `_inprocess` variants
do the same work in the calling process. Importing this package does not import OCC.
"""

from __future__ import annotations

from pathlib import Path

from ..models import JobSettings, PartModel
from .errors import StepError
from .isolate import TIMEOUT_SECONDS, run_isolated

__all__ = [
    "StepError",
    "load_part",
    "load_part_inprocess",
    "suggest_orientation",
    "suggest_orientation_inprocess",
]


def load_part(path: str | Path, settings: JobSettings) -> PartModel:
    """Read a STEP file, orient it into the G54 frame, recognise features and run preflight."""
    return run_isolated(load_part_inprocess, (str(path), settings), TIMEOUT_SECONDS)


def suggest_orientation(path: str | Path, settings: JobSettings) -> list[dict]:
    """[{up_axis, rotate_z, size, fits, unreachable_count}], best first."""
    return run_isolated(suggest_orientation_inprocess, (str(path), settings), TIMEOUT_SECONDS)


def load_part_inprocess(path: str | Path, settings: JobSettings) -> PartModel:
    from .loader import load

    return load(Path(path), settings)


def suggest_orientation_inprocess(path: str | Path, settings: JobSettings) -> list[dict]:
    from .loader import orientations

    return orientations(Path(path), settings)
