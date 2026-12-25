"""Portability of integer indices/counts between 64-bit desktops and 32-bit platforms."""

from __future__ import annotations

import numpy as np

from haascam.geometry.kernel import Face, Tessellation
from haascam.geometry.visibility import sample_faces
from haascam.validate.material import _region_labels
from haascam.validate.surface import _ranges


def test_ranges_accepts_int32_and_int64_counts() -> None:
    start = np.array([0, 4, 9], dtype=np.int64)
    count = np.array([2, 0, 3], dtype=np.int64)
    owner64, row64 = _ranges(start, count)
    owner32, row32 = _ranges(start.astype(np.int32), count.astype(np.int32))
    assert owner64.dtype == np.intp and row64.dtype == np.intp
    assert owner32.dtype == np.intp and row32.dtype == np.intp
    assert np.array_equal(owner64, owner32)
    assert np.array_equal(row64, row32)
    assert owner64.tolist() == [0, 0, 2, 2, 2]
    assert row64.tolist() == [0, 1, 9, 10, 11]


def test_region_labels_use_index_dtype() -> None:
    mask = np.array([[False, True, True, False], [False, True, False, False]])
    labels = _region_labels(mask)
    assert labels.dtype == np.intp
    assert labels[0, 0] == -1 and labels[1, 3] == -1
    assert labels[0, 1] == labels[0, 2] == labels[1, 1] >= 0
    # The labels are valid np.bincount inputs on a 32-bit platform too.
    assert int(np.bincount(labels[labels >= 0]).max()) == 3


def test_sample_faces_builds_index_count_arrays() -> None:
    triangles = np.array([[[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]])
    normals = np.tile([[0.0, 0.0, 1.0]], (1, 3, 1))
    mesh = Tessellation(
        triangles=triangles,
        vertex_normals=normals,
        face_of=np.array([0], dtype=np.intp),
        faces=[Face(index=0, kind="plane", start=0, count=1)],
        edges=[],
    )
    samples = sample_faces(mesh, per_face=800, min_spacing=0.03)
    assert len(samples.points) == 1 + int(np.floor(0.5 / 0.03**2))
    assert samples.face_of.dtype == np.intp
    assert np.setdiff1d(samples.face_of, [0]).size == 0
