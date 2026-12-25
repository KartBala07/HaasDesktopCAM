"""Everything that touches OpenCASCADE. Returns shapes and plain numpy data."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from OCP.Bnd import Bnd_Box
from OCP.BRep import BRep_Builder, BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepGProp import BRepGProp, BRepGProp_Face
from OCP.BRepMesh import BRepMesh_IncrementalMesh
from OCP.BRepTools import BRepTools
from OCP.GCPnts import GCPnts_TangentialDeflection
from OCP.GeomAbs import GeomAbs_Cone, GeomAbs_Cylinder, GeomAbs_Plane, GeomAbs_Sphere, GeomAbs_Torus
from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Trsf, gp_Vec
from OCP.GProp import GProp_GProps
from OCP.IFSelect import IFSelect_RetDone
from OCP.Interface import Interface_Static
from OCP.Message import Message, Message_Gravity
from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain
from OCP.STEPControl import STEPControl_Reader
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_SOLID, TopAbs_WIRE
from OCP.TopExp import TopExp, TopExp_Explorer
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS, TopoDS_Compound
from OCP.TopTools import TopTools_IndexedMapOfShape, TopTools_ListOfShape

from ..machine import MM_PER_INCH
from .errors import StepError

_UP_ROTATIONS = {  # up_axis -> (rotation axis, angle) taking that model direction to +Z
    "+Z": None,
    "-Z": ((1, 0, 0), math.pi),
    "+X": ((0, 1, 0), -math.pi / 2),
    "-X": ((0, 1, 0), math.pi / 2),
    "+Y": ((1, 0, 0), math.pi / 2),
    "-Y": ((1, 0, 0), -math.pi / 2),
}
_SURFACE_TYPES = {
    GeomAbs_Plane: "plane",
    GeomAbs_Cylinder: "cylinder",
    GeomAbs_Cone: "cone",
    GeomAbs_Sphere: "sphere",
    GeomAbs_Torus: "torus",
}


@dataclass
class Body:
    shape: object  # TopoDS_Shape in millimetres, as read
    solids: int
    closed: bool  # every solid is watertight


@dataclass
class Face:
    index: int
    kind: str  # plane, cylinder, cone, sphere, torus, other
    start: int = 0  # first triangle
    count: int = 0
    axis_point: np.ndarray | None = None  # cylinder / cone / torus
    axis_dir: np.ndarray | None = None
    radius: float | None = None  # cylinder
    inner_edges: set[int] = field(default_factory=set)  # edges of inner wires


@dataclass
class Edge:
    faces: tuple[int, ...]
    points: np.ndarray  # (k, 3)


@dataclass
class Tessellation:
    triangles: np.ndarray  # (M, 3, 3)
    vertex_normals: np.ndarray  # (M, 3, 3), outward
    face_of: np.ndarray  # (M,)
    faces: list[Face]
    edges: list[Edge]


def _quiet() -> None:
    """Stop OCC printing its own messages to the console."""
    printers = Message.DefaultMessenger_s().Printers()
    for i in range(1, printers.Length() + 1):
        printers.Value(i).SetTraceLevel(Message_Gravity.Message_Fail)


def _explore(shape, kind) -> list:
    explorer = TopExp_Explorer(shape, kind)
    found = []
    while explorer.More():
        found.append(explorer.Current())
        explorer.Next()
    return found


def volume(shape) -> float:
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props)
    return props.Mass()


def _topology(shape):
    """(faces, edges, uses): indexed maps, and for each edge the face index of every use.

    Built from the faces rather than TopExp.MapShapesAndAncestors, whose result lists are
    extremely slow to read from Python. A seam edge is used twice by the same face.
    """
    faces, edges = TopTools_IndexedMapOfShape(), TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, TopAbs_FACE, faces)
    TopExp.MapShapes_s(shape, TopAbs_EDGE, edges)
    uses: list[list[int]] = [[] for _ in range(edges.Extent())]
    for i in range(faces.Extent()):
        for edge in _explore(faces.FindKey(i + 1), TopAbs_EDGE):
            uses[edges.FindIndex(edge) - 1].append(i)
    return faces, edges, uses


def _is_closed(shape) -> bool:
    """No free edges: every real edge is used twice (by two faces, or by a seam)."""
    _, edges, uses = _topology(shape)
    return all(
        len(faces) >= 2 or BRep_Tool.Degenerated_s(TopoDS.Edge_s(edges.FindKey(i + 1)))
        for i, faces in enumerate(uses)
    )


def _compound(shapes):
    compound = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(compound)
    for shape in shapes:
        builder.Add(compound, shape)
    return compound


def _fuse(solids):
    """The solids united into one, or None if they do not form a single solid."""
    arguments, tools = TopTools_ListOfShape(), TopTools_ListOfShape()
    arguments.Append(solids[0])
    for solid in solids[1:]:
        tools.Append(solid)
    operation = BRepAlgoAPI_Fuse()
    operation.SetArguments(arguments)
    operation.SetTools(tools)
    operation.Build()
    if not operation.IsDone():
        return None
    fused = _explore(operation.Shape(), TopAbs_SOLID)
    return fused[0] if len(fused) == 1 else None


def _unify(shape):
    """Merge faces that lie on the same surface; keep the original if that damages the shape."""
    try:
        upgrade = ShapeUpgrade_UnifySameDomain(shape, True, True, False)
        upgrade.Build()
        result = upgrade.Shape()
        before = volume(shape)
        if BRepCheck_Analyzer(result).IsValid() and abs(volume(result) - before) <= 1e-6 * max(abs(before), 1):
            return result
    except Exception:  # noqa: BLE001 - OCC raises many types; the original shape is still good
        pass
    return shape


def read_body(path: Path) -> Body:
    _quiet()
    reader = STEPControl_Reader()  # registers the parameters
    Interface_Static.SetCVal_s("xstep.cascade.unit", "MM")
    if reader.ReadFile(str(path)) != IFSelect_RetDone:
        raise StepError("This is not a readable STEP file. Export it again from your CAD program.")
    if reader.TransferRoots() == 0 or reader.NbShapes() == 0:
        raise StepError("The STEP file contains no 3D geometry. Export the solid body of the part.")
    shape = reader.OneShape()
    if shape.IsNull() or not _explore(shape, TopAbs_FACE):
        raise StepError("The STEP file contains no surfaces. Export the solid body of the part.")

    solids = _explore(shape, TopAbs_SOLID)
    if not solids:
        return Body(shape, 0, False)
    if len(solids) > 1:
        fused = _fuse(solids)
        solids = [fused] if fused is not None else solids
    solids = [_unify(s) for s in solids]
    shape = solids[0] if len(solids) == 1 else _compound(solids)
    return Body(shape, len(solids), all(_is_closed(s) for s in solids))


def bounds(shape) -> tuple[np.ndarray, np.ndarray]:
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, False)
    if box.IsVoid():
        raise StepError("The part has no measurable size.")
    box.SetGap(0.0)
    values = box.Get()
    low, high = np.array(values[:3]), np.array(values[3:])
    if not np.all(np.isfinite(values)) or np.any(np.abs(values) > 1e8):
        raise StepError("The model contains unbounded geometry. Export a closed solid.")
    return low, high


def to_inches(shape, up_axis: str = "+Z", rotate_z: int = 0):
    """Rotate so that `up_axis` points to +Z, turn about Z, and convert millimetres to inches."""
    origin = gp_Pnt(0, 0, 0)
    transform = gp_Trsf()
    if rotation := _UP_ROTATIONS[up_axis]:
        transform.SetRotation(gp_Ax1(origin, gp_Dir(*rotation[0])), rotation[1])
    if rotate_z:
        turn = gp_Trsf()
        turn.SetRotation(gp_Ax1(origin, gp_Dir(0, 0, 1)), math.radians(rotate_z))
        transform = turn.Multiplied(transform)
    scale = gp_Trsf()
    scale.SetScale(origin, 1.0 / MM_PER_INCH)
    return BRepBuilderAPI_Transform(shape, scale.Multiplied(transform), True).Shape()


def translate(shape, offset):
    move = gp_Trsf()
    move.SetTranslation(gp_Vec(*(float(v) for v in offset)))
    return BRepBuilderAPI_Transform(shape, move, True).Shape()


def rotation_matrix(up_axis: str) -> np.ndarray:
    """The same rotation as `to_inches`, as an exact 3x3 matrix for numpy data."""
    rotation = _UP_ROTATIONS[up_axis]
    if rotation is None:
        return np.eye(3)
    (x, y, z), angle = rotation
    c, s = round(math.cos(angle)), round(math.sin(angle))
    cross = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]], dtype=float)
    axis = np.array([x, y, z], dtype=float)
    return c * np.eye(3) + s * cross + (1 - c) * np.outer(axis, axis)


def _xyz(point) -> tuple[float, float, float]:
    return point.X(), point.Y(), point.Z()


def _face_triangles(face, surface_kind: str):
    """(triangles, vertex normals), each (n, 3, 3), wound to face outward."""
    location = TopLoc_Location()
    mesh = BRep_Tool.Triangulation_s(face, location)
    if mesh is None:
        return np.empty((0, 3, 3)), np.empty((0, 3, 3))
    transform = location.Transformation()
    nodes = np.array([_xyz(mesh.Node(i).Transformed(transform)) for i in range(1, mesh.NbNodes() + 1)])
    indices = np.array([mesh.Triangle(i).Get() for i in range(1, mesh.NbTriangles() + 1)], dtype=np.intp) - 1
    if face.Orientation() == TopAbs_REVERSED:
        indices = indices[:, [0, 2, 1]]
    triangles = nodes[indices]

    facet = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    length = np.linalg.norm(facet, axis=1)
    keep = length > 1e-14
    triangles, indices, facet = triangles[keep], indices[keep], facet[keep] / length[keep, None]
    normals = np.repeat(facet[:, None, :], 3, axis=1)
    if surface_kind != "plane" and len(triangles) and mesh.HasUVNodes():
        evaluator = BRepGProp_Face(face)
        smooth = np.zeros_like(nodes)
        point, vector = gp_Pnt(), gp_Vec()
        for i in range(1, mesh.NbNodes() + 1):
            uv = mesh.UVNode(i)
            evaluator.Normal(uv.X(), uv.Y(), point, vector)
            smooth[i - 1] = _xyz(vector)
        size = np.linalg.norm(smooth, axis=1)
        smooth[size > 1e-12] /= size[size > 1e-12, None]
        candidate = smooth[indices]
        # Poles and apexes have no surface normal; fall back to the facet normal there.
        good = np.einsum("nij,nj->ni", candidate, facet) > 0.5
        normals = np.where(good[:, :, None], candidate, normals)
    return triangles, normals


def tessellate(shape, deflection: float, angle: float) -> Tessellation:
    BRepTools.Clean_s(shape)
    BRepMesh_IncrementalMesh(shape, deflection, False, angle, True)

    face_map, edge_map, uses = _topology(shape)

    faces: list[Face] = []
    all_triangles, all_normals, owners = [], [], []
    total = 0
    for i in range(face_map.Extent()):
        occ_face = TopoDS.Face_s(face_map.FindKey(i + 1))
        adaptor = BRepAdaptor_Surface(occ_face)
        face = Face(index=i, kind=_SURFACE_TYPES.get(adaptor.GetType(), "other"), start=total)
        if face.kind == "cylinder":
            cylinder = adaptor.Cylinder()
            face.radius = cylinder.Radius()
            axis = cylinder.Axis()
        elif face.kind == "cone":
            axis = adaptor.Cone().Axis()
        elif face.kind == "torus":
            axis = adaptor.Torus().Axis()
        else:
            axis = None
        if axis is not None:
            face.axis_point = np.array(_xyz(axis.Location()))
            face.axis_dir = np.array(_xyz(axis.Direction()))

        triangles, normals = _face_triangles(occ_face, face.kind)
        face.count = len(triangles)
        total += face.count
        all_triangles.append(triangles)
        all_normals.append(normals)
        owners.append(np.full(face.count, i))

        outer = BRepTools.OuterWire_s(occ_face)
        for wire in _explore(occ_face, TopAbs_WIRE):
            if not wire.IsSame(outer):
                for edge in _explore(wire, TopAbs_EDGE):
                    face.inner_edges.add(edge_map.FindIndex(edge) - 1)
        faces.append(face)

    edges: list[Edge] = []
    for i, users in enumerate(uses):
        edge = TopoDS.Edge_s(edge_map.FindKey(i + 1))
        owners_of_edge = tuple(sorted(set(users)))
        points = np.empty((0, 3))
        if not BRep_Tool.Degenerated_s(edge):
            curve = BRepAdaptor_Curve(edge)
            sampler = GCPnts_TangentialDeflection(curve, angle, deflection)
            points = np.array([_xyz(sampler.Value(k)) for k in range(1, sampler.NbPoints() + 1)])
        edges.append(Edge(owners_of_edge, points.reshape(-1, 3)))

    if total == 0:
        raise StepError("The surfaces in this file could not be meshed. Export it again as a solid.")
    return Tessellation(
        np.concatenate(all_triangles),
        np.concatenate(all_normals),
        np.concatenate(owners).astype(np.intp),
        faces,
        edges,
    )
