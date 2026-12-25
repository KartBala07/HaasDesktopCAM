"""Which surfaces can an end mill see from +Z? Shared by part loading and orientation ranking."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .kernel import Tessellation
from .raster import HeightField

DOWN_NZ = -0.01  # surface normals below this face downwards
BOTTOM_TOL = 0.002
_PROBE = 0.001  # samples are lifted off their surface by this much
_HIDDEN_FRACTION = 0.02


@dataclass
class Samples:
    points: np.ndarray  # (n, 3), spread over every face
    normals: np.ndarray  # (n, 3), outward surface normals
    face_of: np.ndarray  # (n,)


@dataclass
class Visibility:
    samples: Samples
    hidden: np.ndarray  # per sample: faces down or has material above
    fraction: np.ndarray  # per face: share of hidden samples
    bottom: np.ndarray  # per face: flat underside of the part (not a problem)
    groups: list[list[int]]  # connected sets of faces with hidden surface


def sample_faces(mesh: Tessellation, per_face: int = 800, min_spacing: float = 0.03) -> Samples:
    """Deterministic points spread over each face by area (at least one per triangle)."""
    triangles = mesh.triangles
    cross = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    area = np.linalg.norm(cross, axis=1) / 2
    face_area = np.bincount(mesh.face_of, weights=area, minlength=len(mesh.faces))
    spacing = np.maximum(min_spacing, np.sqrt(face_area / per_face))[mesh.face_of]
    count = 1 + np.floor(area / spacing**2).astype(np.intp)
    owner = np.repeat(np.arange(len(triangles), dtype=np.intp), count)
    step = (np.arange(len(owner), dtype=np.intp)
            - np.repeat(np.cumsum(count, dtype=np.intp) - count, count))
    u = np.where(step == 0, 1 / 3, (0.5 + 0.7548776662466927 * step) % 1.0)
    v = np.where(step == 0, 1 / 3, (0.5 + 0.5698402909980532 * step) % 1.0)
    fold = u + v > 1
    u, v = np.where(fold, 1 - u, u), np.where(fold, 1 - v, v)
    weights = np.stack([1 - u - v, u, v], axis=1)
    weights = weights * 0.998 + 0.002 / 3  # keep off the triangle edges
    points = np.einsum("ni,nij->nj", weights, triangles[owner])
    # Surface normals, not facet normals: chord slivers on a vertical spline wall can tilt.
    normals = np.einsum("ni,nij->nj", weights, mesh.vertex_normals[owner])
    normals /= np.maximum(np.linalg.norm(normals, axis=1), 1e-30)[:, None]
    return Samples(points, normals, mesh.face_of[owner])


def neighbours(mesh: Tessellation) -> list[set[int]]:
    adjacent: list[set[int]] = [set() for _ in mesh.faces]
    for edge in mesh.edges:
        for face in edge.faces:
            adjacent[face].update(f for f in edge.faces if f != face)
    return adjacent


def connected(members: set[int], adjacent: list[set[int]], alike=lambda a, b: True) -> list[list[int]]:
    """Connected components of `members` over face adjacency."""
    remaining, groups = set(members), []
    while remaining:
        group = [min(remaining)]
        remaining.remove(group[0])
        for face in group:  # grows while iterating
            for other in sorted(adjacent[face] & remaining):
                if alike(face, other):
                    remaining.remove(other)
                    group.append(other)
        groups.append(sorted(group))
    return groups


def analyse(mesh: Tessellation, samples: Samples, field: HeightField) -> Visibility:
    """`mesh` must be Z-up; `field` must be built from the same triangles."""
    faces = len(mesh.faces)
    z_min = mesh.triangles[:, :, 2].min()
    total = np.maximum(np.bincount(samples.face_of, minlength=faces), 1)

    underside = (samples.normals[:, 2] < -0.999) & (samples.points[:, 2] < z_min + BOTTOM_TOL)
    bottom = np.bincount(samples.face_of, weights=underside, minlength=faces) / total > 0.999

    down = samples.normals[:, 2] < DOWN_NZ
    hidden = down.copy()
    check = ~down & ~bottom[samples.face_of]
    probes = samples.points[check] + _PROBE * samples.normals[check]
    hidden[check] = field.extreme(probes[:, :2]) > probes[:, 2] + 0.0005
    hidden &= ~bottom[samples.face_of]

    fraction = np.bincount(samples.face_of, weights=hidden, minlength=faces) / total
    members = set(np.flatnonzero(fraction > _HIDDEN_FRACTION).tolist())
    return Visibility(samples, hidden, fraction, bottom, connected(members, neighbours(mesh)))
