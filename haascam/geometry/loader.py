"""STEP file -> PartModel, and orientation ranking. Runs in the worker process."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from ..machine import SPINDLE_NOSE_MAX, TRAVEL
from ..models import JobSettings, Mesh, PartModel
from . import kernel
from .errors import StepError
from .features import Recognizer
from .preflight import SHORT_STICKOUT, preflight, stack_height
from .raster import HeightField
from .step_text import parse_step_text, sanitize
from .visibility import analyse, sample_faces

DEFLECTION = 0.0005  # in
ANGLE = 0.2  # rad
_RANK_DEFLECTION = 0.004
_RANK_ANGLE = 0.35
_MAX_DIMENSION = 100.0  # in; far beyond the machine, and tessellation would not finish
_UP_AXES = ("+Z", "-Z", "+X", "-X", "+Y", "-Y")


def _read(path: Path) -> tuple[str, dict[str, str], kernel.Body]:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise StepError(f"The file cannot be opened ({exc.strerror}).") from exc
    if b"ISO-10303-21" not in data[:4096]:
        raise StepError("This is not a STEP file: the ISO-10303-21 header is missing.")
    if b"END-ISO-10303-21" not in data[-4096:]:
        raise StepError("The STEP file is incomplete (cut off before the end). Export or upload it again.")
    units, metadata = parse_step_text(data.decode("utf-8", errors="replace"))
    del data
    return units, metadata, kernel.read_body(path)


def _size_check(extent: np.ndarray) -> None:
    if extent.max() > _MAX_DIMENSION:
        raise StepError(
            f"The part measures {extent[0]:.1f} x {extent[1]:.1f} x {extent[2]:.1f} in, far larger than "
            "the machine. Check the units the model was exported in."
        )
    if extent.min() < 1e-4:
        raise StepError("The model has no thickness in one direction. Export a solid part.")


def _mesh(tess: kernel.Tessellation) -> Mesh:
    return Mesh(
        positions=(np.round(tess.triangles, 6) + 0.0).ravel().tolist(),
        normals=(np.round(tess.vertex_normals, 5) + 0.0).ravel().tolist(),
        face_ranges=[(f.start, f.count) for f in tess.faces],
        edges=[
            (np.round(e.points, 6) + 0.0).ravel().tolist()
            for e in tess.edges
            if len(e.points) > 1 and len(e.faces) > 1  # skips seams and degenerate edges
        ],
    )


def load(path: Path, settings: JobSettings) -> PartModel:
    units, metadata, body = _read(path)

    shape = kernel.to_inches(body.shape, settings.up_axis, settings.rotate_z)
    low, high = kernel.bounds(shape)
    _size_check(high - low)
    margin = settings.margin_xy
    offset = np.array([margin - low[0], margin - low[1], -settings.top_allowance - high[2]])
    shape = kernel.translate(shape, offset)

    tess = kernel.tessellate(shape, DEFLECTION, ANGLE)
    closed = body.closed and body.solids > 0
    recognizer = Recognizer(tess, closed)
    features, unreachable = recognizer.run()

    size = tuple(round(float(v), 6) for v in high - low)
    stock = (
        round(size[0] + 2 * margin, 6),
        round(size[1] + 2 * margin, 6),
        round(size[2] + settings.top_allowance, 6),
    )
    return PartModel(
        filename=sanitize(path.name),
        source_units=units,
        metadata=metadata,
        solids=body.solids,
        size=size,
        stock=stock,
        volume=round(abs(kernel.volume(shape)), 6),
        features=features,
        mesh=_mesh(tess),
        findings=preflight(size, stock, settings, features, unreachable, units, body.solids, closed),
    )


def orientations(path: Path, settings: JobSettings) -> list[dict]:
    """Every up axis and quarter turn, best first: fits, then fewest unreachable, then lowest."""
    _, _, body = _read(path)
    shape = kernel.to_inches(body.shape)
    low, high = kernel.bounds(shape)
    _size_check(high - low)
    tess = kernel.tessellate(shape, _RANK_DEFLECTION, _RANK_ANGLE)
    triangles, normals = tess.triangles, tess.vertex_normals

    results = []
    for up_axis in _UP_AXES:
        matrix = kernel.rotation_matrix(up_axis)
        # The shape work is done once; only the numbers turn.
        tess.triangles, tess.vertex_normals = triangles @ matrix.T, normals @ matrix.T
        samples = sample_faces(tess, per_face=250, min_spacing=0.05)
        unreachable = len(analyse(tess, samples, HeightField(tess.triangles)).groups)
        extent = np.abs(matrix) @ (high - low)
        for rotate_z in (0, 90):
            size = extent[[1, 0, 2]] if rotate_z else extent
            fits = bool(
                np.all(size <= np.array(TRAVEL) + 1e-6)
                and stack_height(size[2], settings, SHORT_STICKOUT) <= SPINDLE_NOSE_MAX + 1e-6
            )
            results.append({
                "up_axis": up_axis,
                "rotate_z": rotate_z,
                "size": tuple(round(float(v), 6) for v in size),
                "fits": fits,
                "unreachable_count": unreachable,
            })
    results.sort(key=lambda r: (not r["fits"], r["unreachable_count"], round(r["size"][2], 4)))
    return results
