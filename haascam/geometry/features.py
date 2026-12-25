"""Feature recognition on a Z-up mesh in the G54 frame (DESIGN.md section 5)."""

from __future__ import annotations

import math
from functools import cache

import numpy as np
import shapely
from shapely.geometry import Point, Polygon

from ..models import Feature, Poly
from .kernel import Tessellation
from .raster import HeightField, polygons_of, projection, union
from .visibility import BOTTOM_TOL, analyse, connected, neighbours, sample_faces
from .width import narrowest, ring_turns

Z_TOL = 0.001
_VERTICAL_NZ = 0.0087  # within 0.5 deg of vertical
_FLAT_NZ = 0.99996  # within 0.5 deg of horizontal
_ON_WALL = 0.003  # XY distance at which a surface lies on a region boundary
_AXIS_Z = math.cos(math.radians(0.5))
_SHARP_TURN = math.radians(30)
CHAMFER_MAX_WIDTH = 0.5
CHAMFER_SURE_WIDTH = 0.15


def _num(value: float) -> float:
    return round(float(value), 6) + 0.0


def _ring(coords) -> list[tuple[float, float]]:
    return [(_num(x), _num(y)) for x, y in list(coords)[:-1]]


def _polys(geometry) -> list[Poly]:
    return [
        Poly(outer=_ring(p.exterior.coords), holes=[_ring(i.coords) for i in p.interiors])
        for p in polygons_of(geometry.simplify(2e-5))
    ]


def _coverage(triangles: np.ndarray, center: np.ndarray) -> float:
    """Total angle (radians) around `center` covered by the triangles of a surface."""
    angles = np.arctan2(triangles[:, :, 1] - center[1], triangles[:, :, 0] - center[0])
    relative = (angles - angles[:, :1] + math.pi) % (2 * math.pi) - math.pi
    start = (angles[:, 0] + relative.min(axis=1)) % (2 * math.pi)
    stop = start + (relative.max(axis=1) - relative.min(axis=1))
    spans = sorted(
        [(a, min(b, 2 * math.pi)) for a, b in zip(start, stop)]
        + [(0.0, b - 2 * math.pi) for b in stop if b > 2 * math.pi]
    )
    total, reached = 0.0, 0.0
    for a, b in spans:
        total += max(0.0, b - max(a, reached))
        reached = max(reached, b)
    return total


def _chain(segments: list[np.ndarray]) -> list[np.ndarray]:
    """Join polylines that share end points."""
    pieces = [s for s in segments if len(s) > 1]
    chains = []
    while pieces:
        line = pieces.pop(0)
        grown = True
        while grown:
            grown = False
            for i, piece in enumerate(pieces):
                for candidate in (piece, piece[::-1]):
                    if np.linalg.norm(line[-1] - candidate[0]) < 1e-4:
                        line = np.vstack([line, candidate[1:]])
                    elif np.linalg.norm(line[0] - candidate[-1]) < 1e-4:
                        line = np.vstack([candidate[:-1], line])
                    else:
                        continue
                    pieces.pop(i)
                    grown = True
                    break
                if grown:
                    break
        chains.append(line)
    return chains


class Recognizer:
    def __init__(self, mesh: Tessellation, closed: bool):
        self.mesh = mesh
        self.faces = mesh.faces
        self.closed = closed
        z = mesh.triangles[:, :, 2]
        self.top, self.bottom = float(z.max()), float(z.min())
        self.field = HeightField(mesh.triangles)
        self.samples = sample_faces(mesh)
        self.vis = analyse(mesh, self.samples, self.field)
        self.adjacent = neighbours(mesh)
        self.face_edges = [[] for _ in self.faces]
        for edge in mesh.edges:
            for i in edge.faces:
                self.face_edges[i].append(edge)
        self.hidden = {f for group in self.vis.groups for f in group}

        count = len(self.faces)
        self.zmin, self.zmax = np.full(count, np.inf), np.full(count, -np.inf)
        self.nzmin, self.nzmax = np.full(count, np.inf), np.full(count, -np.inf)
        owner = self.samples.face_of
        surface_nz = mesh.vertex_normals[:, :, 2]  # exact surface normals, not chord facets
        np.minimum.at(self.nzmin, mesh.face_of, surface_nz.min(axis=1))
        np.maximum.at(self.nzmax, mesh.face_of, surface_nz.max(axis=1))
        np.minimum.at(self.zmin, mesh.face_of, z.min(axis=1))
        np.maximum.at(self.zmax, mesh.face_of, z.max(axis=1))
        self.live = [f.index for f in self.faces if f.count]
        self.face_points = {i: self.samples.points[owner == i] for i in self.live}
        self.face_normals = {i: self.samples.normals[owner == i] for i in self.live}
        normal_z = np.cross(
            mesh.triangles[:, 1] - mesh.triangles[:, 0], mesh.triangles[:, 2] - mesh.triangles[:, 0]
        )[:, 2]
        self.up = normal_z > 1e-12 if closed else np.ones(len(normal_z), dtype=bool)
        self.forbidden = cache(self._forbidden)
        self.face_projection = cache(self._face_projection)

    # Face helpers ---------------------------------------------------------------------

    def triangles(self, i: int) -> np.ndarray:
        face = self.faces[i]
        return self.mesh.triangles[face.start : face.start + face.count]

    def vertical(self, i: int) -> bool:
        return max(abs(self.nzmin[i]), abs(self.nzmax[i])) < _VERTICAL_NZ

    def flat_up(self, i: int) -> bool:
        return self.faces[i].kind in ("plane", "other") and self.nzmin[i] > _FLAT_NZ

    def z_axis(self, i: int) -> bool:
        face = self.faces[i]
        return face.axis_dir is not None and abs(face.axis_dir[2]) > _AXIS_Z

    def concave(self, i: int) -> bool:
        """For surfaces of revolution: the outward normal points towards the axis."""
        face = self.faces[i]
        offset = self.face_points[i] - face.axis_point
        radial = offset - np.outer(offset @ face.axis_dir, face.axis_dir)
        return float(np.einsum("ij,ij->i", radial, self.face_normals[i]).mean()) < 0

    def radii(self, i: int, center: np.ndarray) -> tuple[float, float]:
        """(radius at the bottom, radius at the top) of a surface around a vertical axis."""
        points = self.triangles(i).reshape(-1, 3)
        distance = np.hypot(points[:, 0] - center[0], points[:, 1] - center[1])
        low = points[:, 2] < self.zmin[i] + 1e-4
        high = points[:, 2] > self.zmax[i] - 1e-4
        return float(distance[low].mean()), float(distance[high].mean())

    def _face_projection(self, i: int):
        return projection(self.triangles(i)[self.up[self.faces[i].start :][: self.faces[i].count]])

    def _forbidden(self, level: float):
        """XY projection of all material above z = level."""
        shapes = []
        for i in self.live:
            if self.zmax[i] <= level + 1e-6:
                continue
            if self.zmin[i] >= level:
                shapes.append(self.face_projection(i))
            else:
                face = self.faces[i]
                up = self.up[face.start : face.start + face.count]
                shapes.append(projection(self.triangles(i)[up], level))
        result = union(shapes)
        shapely.prepare(result)
        return result

    def height(self, xy: np.ndarray) -> np.ndarray:
        return self.field.extreme(xy)

    def near(self, i: int, boundary, above: float = -math.inf) -> float:
        """Share of a face's sample points higher than `above` whose XY lies on `boundary`."""
        points = self.face_points[i]
        x0, y0, x1, y1 = boundary.bounds
        inside = (
            (points[:, 0] >= x0 - _ON_WALL) & (points[:, 0] <= x1 + _ON_WALL)
            & (points[:, 1] >= y0 - _ON_WALL) & (points[:, 1] <= y1 + _ON_WALL)
            & (points[:, 2] > above)
        )
        if not inside.any():
            return 0.0
        distance = shapely.distance(boundary, shapely.points(points[inside, :2]))
        return float((distance < _ON_WALL).sum(dtype=np.int64)) / len(points)

    # Holes ----------------------------------------------------------------------------

    def find_holes(self) -> tuple[list[dict], set[int]]:
        axes: list[tuple[np.ndarray, float, list[int]]] = []
        for i in self.live:
            face = self.faces[i]
            if face.kind != "cylinder" or not self.z_axis(i) or i in self.hidden or not self.concave(i):
                continue
            center = face.axis_point[:2]
            for other_center, radius, members in axes:
                if np.linalg.norm(center - other_center) < 0.001 and abs(face.radius - radius) < 0.0005:
                    members.append(i)
                    break
            else:
                axes.append((center, face.radius, [i]))

        holes, used = [], set()
        for center, radius, members in axes:
            clusters: list[list[int]] = []
            for i in sorted(members, key=lambda f: self.zmin[f]):
                if clusters and self.zmin[i] <= max(self.zmax[f] for f in clusters[-1]) + 0.002:
                    clusters[-1].append(i)
                else:
                    clusters.append([i])
            full = [
                i
                for cluster in clusters
                if _coverage(np.concatenate([self.triangles(f) for f in cluster]), center) > 2 * math.pi - 0.02
                for i in cluster
            ]
            if not full:
                continue
            z0 = float(min(self.zmin[f] for f in full))
            z1 = float(max(self.zmax[f] for f in full))
            disc = Point(center).buffer(max(radius - 0.002, radius / 2), quad_segs=32)
            if self.forbidden(round(z0 + 0.002, 5)).intersection(disc).area > 2e-5:
                continue  # something stands inside: a pocket with an island, not a hole
            hole = self._hole(center, radius, full, z0, z1)
            used.update(hole["faces"])
            holes.append(hole)
        holes.sort(key=lambda h: (-round(h["z_top"], 3), round(h["center"][0], 3), round(h["center"][1], 3), h["radius"]))
        return holes, used

    def _hole(self, center, radius, walls, z0, z1) -> dict:
        def coaxial(i: int) -> bool:
            face = self.faces[i]
            return (
                face.kind == "cone" and self.z_axis(i) and i not in self.hidden
                and np.linalg.norm(face.axis_point[:2] - center) < 0.001 and self.concave(i)
            )

        floors = [
            i for i in self.live
            if self.flat_up(i) and abs(self.zmin[i] - z0) < 0.002
            and np.all(np.hypot(*(self.triangles(i).reshape(-1, 3)[:, :2] - center).T) <= radius + 0.002)
        ]
        countersink, tip, seated = None, None, False
        for i in self.live:
            if not coaxial(i):
                continue
            low, high = self.radii(i, center)
            if abs(self.zmin[i] - z1) < 0.002 and abs(low - radius) < 0.002 and high > low + 0.001:
                angle = math.degrees(2 * math.atan2(high - low, self.zmax[i] - self.zmin[i]))
                if 59 <= angle <= 121:
                    countersink = {"face": i, "angle": angle, "top_radius": high,
                                   "z_bottom": z1, "z_top": float(self.zmax[i])}
            if abs(self.zmax[i] - z0) < 0.002 and abs(high - radius) < 0.002:
                seated = True
                if low < 0.002:
                    tip = (i, math.degrees(2 * math.atan2(high, self.zmax[i] - self.zmin[i])))

        lowest = self.field.extreme(center[None, :], lowest=True)[0]
        through = not floors and not seated and lowest > z0 + 0.002
        z_top = countersink["z_top"] if countersink else z1
        problems = []
        if not through and not floors and not seated:
            problems.append("the bottom is irregular, it may break into another cavity")
        around = np.array([[math.cos(a), math.sin(a)] for a in np.linspace(0, 2 * math.pi, 16, endpoint=False)])
        mouth = countersink["top_radius"] if countersink else radius
        heights = self.height(center + (mouth + 0.003) * around)
        heights = heights[heights > z_top - 0.05]
        if len(heights) and np.ptp(heights) > 0.008:
            problems.append("the hole opening is not flat")
        faces = list(walls) + floors + ([tip[0]] if tip else [])
        return {
            "center": center, "radius": radius, "z_top": z_top,
            "z_bottom": self.bottom if through else z0,
            "cylinder_top": z1, "through": through, "countersink": countersink,
            "cone_angle": countersink["angle"] if countersink else (tip[1] if tip else None),
            "faces": faces + ([countersink["face"]] if countersink else []),
            "problems": problems,
        }

    def hole_features(self, holes: list[dict]) -> list[Feature]:
        for number, hole in enumerate(holes, start=1):
            hole["id"] = f"H{number}"
            hole["counterbore_of"] = None
        for upper in holes:
            below = [
                h for h in holes
                if h is not upper and np.linalg.norm(h["center"] - upper["center"]) < 0.001
                and h["radius"] < upper["radius"] - 0.0005
                and h["cylinder_top"] < upper["cylinder_top"] - Z_TOL
                and h["z_top"] <= upper["z_bottom"] + 0.01
            ]
            if below:
                upper["counterbore_of"] = max(below, key=lambda h: h["z_top"])["id"]

        features = []
        for hole in holes:
            diameter = 2 * hole["radius"]
            depth = hole["z_top"] - hole["z_bottom"]
            if hole["counterbore_of"]:
                label = f"Counterbore, {diameter:.3f} dia x {depth:.3f} deep"
            elif hole["through"]:
                label = f"Through hole, {diameter:.3f} dia"
            else:
                label = f"Blind hole, {diameter:.3f} dia x {depth:.3f} deep"
            features.append(Feature(
                id=hole["id"], kind="hole", label=label,
                z_top=_num(hole["z_top"]), z_bottom=_num(hole["z_bottom"]), depth=_num(depth),
                through=hole["through"], diameter=_num(diameter),
                center=(_num(hole["center"][0]), _num(hole["center"][1])),
                cone_angle=None if hole["cone_angle"] is None else round(hole["cone_angle"], 3),
                counterbore_of=hole["counterbore_of"], face_ids=sorted(hole["faces"]),
                ambiguous=bool(hole["problems"]),
                ambiguity="; ".join(hole["problems"]).capitalize() or None,
            ))
        return features

    # Chamfers -------------------------------------------------------------------------

    def _lower_edges(self, i: int) -> list:
        return [
            e for e in self.face_edges[i]
            if len(e.points) > 1 and np.all(e.points[:, 2] < self.zmin[i] + Z_TOL)
        ]

    def find_chamfers(self, holes: list[dict], used: set[int]) -> list[Feature]:
        slopes: dict[int, float] = {}
        for i in self.live:
            face = self.faces[i]
            if i in self.hidden or i in used or self.zmax[i] - self.zmin[i] < 0.002:
                continue
            if not (face.kind == "plane" or (face.kind == "cone" and self.z_axis(i))):
                continue
            if self.nzmin[i] < 0.499 or self.nzmax[i] > 0.867 or self.nzmax[i] - self.nzmin[i] > 0.02:
                continue
            slopes[i] = math.degrees(math.acos((self.nzmin[i] + self.nzmax[i]) / 2))

        def top_side(i: int) -> bool:
            edges = self._lower_edges(i)
            return bool(edges) and all(
                self.vertical(other) for e in edges for other in e.faces if other != i
            )

        primary = {i for i in slopes if top_side(i)}
        loose = {i for i in slopes if not self._lower_edges(i) and self.adjacent[i] & primary}

        def alike(a: int, b: int) -> bool:
            return (
                abs(slopes[a] - slopes[b]) < 1
                and abs(self.zmax[a] - self.zmax[b]) < Z_TOL
                and (abs(self.zmin[a] - self.zmin[b]) < Z_TOL or a in loose or b in loose)
            )

        chamfers = []
        for group in connected(primary | loose, self.adjacent, alike):
            core = [f for f in group if f in primary]
            if not core:
                continue
            flat = [f for f in core if self.faces[f].kind == "plane"]
            slope = float(np.mean([slopes[f] for f in (flat or core)]))
            z_low = float(min(self.zmin[f] for f in core))
            z_high = float(max(self.zmax[f] for f in core))
            width = (z_high - z_low) / math.tan(math.radians(slope))
            if width > CHAMFER_MAX_WIDTH:
                continue  # a large slope is a surface, not an edge break
            lines = _chain([e.points for f in core for e in self._lower_edges(f)])
            wide = width > CHAMFER_SURE_WIDTH
            chamfers.append(Feature(
                id="", kind="chamfer", label=f"Chamfer, {width:.3f} wide",
                z_top=_num(z_high), z_bottom=_num(z_low), depth=_num(z_high - z_low),
                cone_angle=round(2 * (90 - slope), 2), chamfer_width=_num(width),
                edges=[[(_num(p[0]), _num(p[1])) for p in line] for line in lines],
                face_ids=group, ambiguous=wide,
                ambiguity="Wide slope: it may be a draft angle or a sloped surface, not a chamfer" if wide else None,
            ))
            used.update(group)

        for hole in holes:
            sink = hole["countersink"]
            if not sink:
                continue
            i, center = sink["face"], hole["center"]
            width = sink["top_radius"] - hole["radius"]
            lines = _chain([e.points for e in self._lower_edges(i)])
            chamfers.append(Feature(
                id="", kind="chamfer",
                label=f"Countersink {sink['angle']:.0f} deg, {2 * sink['top_radius']:.3f} dia",
                z_top=_num(sink["z_top"]), z_bottom=_num(sink["z_bottom"]),
                depth=_num(sink["z_top"] - sink["z_bottom"]),
                diameter=_num(2 * sink["top_radius"]), center=(_num(center[0]), _num(center[1])),
                cone_angle=round(sink["angle"], 3), chamfer_width=_num(width),
                edges=[[(_num(p[0]), _num(p[1])) for p in line] for line in lines],
                face_ids=[i],
            ))
        chamfers.sort(key=lambda f: (-f.z_top, f.edges[0][0] if f.edges else (0, 0)))
        for number, chamfer in enumerate(chamfers, start=1):
            chamfer.id = f"CH{number}"
        return chamfers

    # Regions (pockets, steps, through pockets) ----------------------------------------

    def _wall_tests(self, region: Polygon, solid):
        """(open share of the outline, has a sharp internal corner)."""
        total = open_length = 0.0
        sharp = False

        def walled(points: np.ndarray, normals: np.ndarray) -> np.ndarray:
            hit = np.zeros(len(points), dtype=bool)
            for offset in (0.002, 0.03):  # the second catches walls that start with a floor fillet
                probe = points + offset * normals
                hit |= shapely.contains_xy(solid, probe[:, 0], probe[:, 1])
            return hit

        for ring in (region.exterior, *region.interiors):
            coords = np.asarray(ring.coords)
            start, delta = coords[:-1], np.diff(coords, axis=0)
            length = np.hypot(delta[:, 0], delta[:, 1])
            pieces = np.maximum(1, np.ceil(length / 0.02).astype(np.intp))
            owner = np.repeat(np.arange(len(start), dtype=np.intp), pieces)
            step = (np.arange(len(owner), dtype=np.intp)
                    - np.repeat(np.cumsum(pieces, dtype=np.intp) - pieces, pieces))
            points = start[owner] + ((step + 0.5) / pieces[owner])[:, None] * delta[owner]
            direction = delta[owner] / np.maximum(length[owner], 1e-12)[:, None]
            normals = np.stack([direction[:, 1], -direction[:, 0]], axis=1)
            weight = (length / pieces)[owner]
            total += weight.sum()
            open_length += weight[~walled(points, normals)].sum()

            corners = np.asarray(ring.simplify(2e-4).coords)[:-1]
            if len(corners) < 3:
                continue
            for k in np.flatnonzero(ring_turns(corners) > _SHARP_TURN):
                probes, outward = [], []
                for neighbour, sign in ((corners[k - 1], -1), (corners[(k + 1) % len(corners)], 1)):
                    edge = neighbour - corners[k]
                    size = float(np.linalg.norm(edge))
                    if size < 1e-6:
                        break
                    unit = edge / size
                    probes.append(corners[k] + min(0.04, size / 2) * unit)
                    travel = sign * unit
                    outward.append([travel[1], -travel[0]])
                if len(probes) == 2 and walled(np.array(probes), np.array(outward)).all():
                    sharp = True
        return (open_length / total if total else 0.0), sharp

    def _corner_radius(self, region: Polygon, z_low: float, z_high: float, walls=frozenset()):
        """(smallest concave radius of the outline or wall faces, faces that look like reliefs)."""
        radius, wide = None, []
        for i in self.live:
            face = self.faces[i]
            if face.kind != "cylinder" or not self.z_axis(i) or i in self.hidden:
                continue
            if self.zmax[i] <= z_low + Z_TOL or self.zmin[i] >= z_high - Z_TOL or not self.concave(i):
                continue
            if i in walls or self.near(i, region.boundary) > 0.5:
                radius = face.radius if radius is None else min(radius, face.radius)
                if math.radians(200) < _coverage(self.triangles(i), face.axis_point[:2]) < math.radians(350):
                    wide.append(i)
        return radius, wide

    def _walls_above(self, floors: list[int], z: float) -> set[int]:
        """Faces that rise from the floor faces, then whatever is stacked on top of those."""
        walls, queue = set(), list(floors)
        for current in queue:
            base = z if current in floors else float(self.zmax[current])
            for other in self.adjacent[current]:
                if (
                    other not in walls and other not in self.hidden and other not in floors
                    and not self.flat_up(other) and self.zmin[other] >= base - 0.002
                    and self.zmax[other] > z + Z_TOL
                ):
                    walls.add(other)
                    queue.append(other)
        return walls

    def _raise_to_chamfer(self, z_top: float, region: Polygon, chamfers: list[Feature]) -> float:
        for chamfer in chamfers:
            if abs(chamfer.z_bottom - z_top) < 0.008 and any(
                region.boundary.distance(Point(p)) < 0.006 for line in chamfer.edges for p in line[:: max(1, len(line) // 20)]
            ):
                z_top = chamfer.z_top
        return z_top

    def _outside_heights(self, region: Polygon, above: float) -> float | None:
        best = None
        for ring in (region.exterior, *region.interiors):
            coords = np.asarray(ring.coords)
            delta = np.diff(coords, axis=0)
            length = np.hypot(delta[:, 0], delta[:, 1])
            keep = length > 1e-4
            middle = coords[:-1][keep] + delta[keep] / 2
            normal = np.stack([delta[keep, 1], -delta[keep, 0]], axis=1) / length[keep, None]
            heights = self.height(middle + 0.002 * normal)
            heights = heights[heights > above + Z_TOL]
            if len(heights):
                best = float(heights.max()) if best is None else max(best, float(heights.max()))
        return best

    def find_floors(self, used: set[int], chamfers: list[Feature]) -> list[Feature]:
        candidates = sorted(
            (i for i in self.live if self.flat_up(i) and i not in used and self.zmax[i] < self.top - Z_TOL),
            key=lambda i: -self.zmin[i],
        )
        levels: list[list[int]] = []
        for i in candidates:
            if levels and abs(self.zmin[levels[-1][0]] - self.zmin[i]) < Z_TOL:
                levels[-1].append(i)
            else:
                levels.append([i])

        features, below = [], []  # below: regions already found on lower floors
        for level in reversed(levels):  # lowest first
            z = float(np.mean([self.zmin[i] for i in level]))
            solid = self.forbidden(round(z + Z_TOL, 5))
            visible = {}
            for i in level:
                filled = union([Polygon(p.exterior) for p in polygons_of(self.face_projection(i))])
                visible[i] = filled.difference(solid)
            own = union(visible.values())
            # Stock above a lower neighbouring floor has to go at this level too, or nothing
            # would clear it (a staircase, or a pocket with two depths).
            reach = own.buffer(0.002)
            lower = [r for r in below if reach.intersection(r).area > 2e-5]
            merged = union([own, *lower]).difference(solid) if lower else own
            below = [r for r in below if r not in lower]
            regions = polygons_of(merged, min_area=3e-4)
            regions.sort(key=lambda p: (round(p.bounds[0], 3), round(p.bounds[1], 3)))
            for region in regions:
                region = polygons_of(region.simplify(2e-5))[0]
                if region.buffer(-0.002).is_empty:
                    continue  # a sliver left by tessellation
                floors = [i for i in level if visible[i].intersection(region).area > 1e-5]
                if not floors:
                    continue
                below.append(region)
                features.append(self._floor(region, z, solid, floors, chamfers))
        features.sort(key=lambda f: (-f.z_bottom, f.region[0].outer[0]))
        pockets = steps = 0
        for feature in features:
            if feature.kind == "pocket":
                pockets += 1
                feature.id = f"P{pockets}"
            else:
                steps += 1
                feature.id = f"S{steps}"
        return features

    def _floor(self, region, z, solid, floors, chamfers) -> Feature:
        open_share, sharp = self._wall_tests(region, solid)
        is_open = open_share > 0.01
        walls = self._walls_above(floors, z)
        tops = [float(self.zmax[i]) for i in walls]
        outside = self._outside_heights(region, z)
        if outside is not None:
            tops.append(self._raise_to_chamfer(outside, region, chamfers))
        z_top = max(tops, default=self.top)
        walls |= {
            i for i in self.live
            if i not in self.hidden and i not in floors and not self.flat_up(i)
            and self.zmax[i] > z + Z_TOL and self.zmin[i] < z_top - Z_TOL
            and self.near(i, region.boundary, z + Z_TOL) > 0.05
        }
        radius, wide = self._corner_radius(region, z, z_top, walls)
        walls = {i for i in walls if self.vertical(i)}  # slopes are chamfer or surface features
        problems = []
        if sharp:
            radius = 0.0
            problems.append("square internal corners that a round cutter cannot reach")
        if wide:
            problems.append("a wall curves more than half a circle (relief or interrupted hole)")

        width = None
        if is_open:
            x0, y0, x1, y1 = region.bounds
            free = region.buffer(max(x1 - x0, y1 - y0) + 1.0).difference(solid)
        else:
            free = region
        width = narrowest(free, region)

        x0, y0, x1, y1 = region.bounds
        depth = z_top - z
        if not is_open:
            label = f"Pocket, {x1 - x0:.3f} x {y1 - y0:.3f} x {depth:.3f} deep"
        elif open_share < 0.35:
            label = f"Open pocket, {x1 - x0:.3f} x {y1 - y0:.3f} x {depth:.3f} deep"
        else:
            label = f"Step, {x1 - x0:.3f} x {y1 - y0:.3f} x {depth:.3f} deep"
        return Feature(
            id="", kind="step" if is_open else "pocket", label=label,
            z_top=_num(z_top), z_bottom=_num(z), depth=_num(depth), open_sides=is_open,
            corner_radius=None if radius is None else _num(radius),
            min_width=None if width is None else _num(width),
            region=_polys(region), face_ids=sorted(set(floors) | walls),
            ambiguous=bool(problems), ambiguity="; ".join(problems).capitalize() or None,
        )

    def find_through_pockets(self, silhouette, holes: list[dict], chamfers: list[Feature]) -> list[Feature]:
        discs = [
            Point(h["center"]).buffer(h["radius"] + 0.004, quad_segs=64) for h in holes if h["through"]
        ]
        features = []
        openings = [Polygon(ring) for p in polygons_of(silhouette) for ring in p.interiors]
        openings.sort(key=lambda p: (round(p.bounds[0], 3), round(p.bounds[1], 3)))
        for opening in openings:
            if opening.area < 2e-4 or any(d.contains(opening) for d in discs):
                continue
            region = polygons_of(opening.simplify(2e-5))[0]
            if region.buffer(-0.002).is_empty:
                continue
            walls = {
                i for i in self.live
                if i not in self.hidden and self.vertical(i) and self.near(i, region.boundary) > 0.05
            }
            if not walls and any(
                region.boundary.distance(Point(p[:2])) < _ON_WALL
                for i in self.hidden for e in self.face_edges[i] for p in e.points
            ):
                continue  # seen through a tilted opening, which is reported as unreachable
            outside = self._outside_heights(region, self.bottom)
            z_top = self.top if outside is None else self._raise_to_chamfer(outside, region, chamfers)
            solid = self.forbidden(round(self.bottom + Z_TOL, 5))
            _, sharp = self._wall_tests(region, solid)
            radius, _ = self._corner_radius(region, self.bottom, z_top)
            problems = []
            if sharp:
                radius = 0.0
                problems.append("square internal corners that a round cutter cannot reach")
            if not walls:
                problems.append("the walls are not vertical")
            width = narrowest(region, region)
            x0, y0, x1, y1 = region.bounds
            depth = z_top - self.bottom
            features.append(Feature(
                id=f"P{len(features) + 1}", kind="pocket",
                label=f"Through pocket, {x1 - x0:.3f} x {y1 - y0:.3f} x {depth:.3f} deep",
                z_top=_num(z_top), z_bottom=_num(self.bottom), depth=_num(depth), through=True,
                corner_radius=None if radius is None else _num(radius),
                min_width=None if width is None else _num(width),
                region=_polys(region), face_ids=sorted(walls),
                ambiguous=bool(problems), ambiguity="; ".join(problems).capitalize() or None,
            ))
        return features

    # Contour --------------------------------------------------------------------------

    def find_contour(self, silhouette) -> Feature:
        outers = [Polygon(p.exterior) for p in polygons_of(silhouette)]
        outline = union(outers)
        boundary = outline.boundary
        faces = [i for i in self.live if i not in self.hidden and self.vertical(i) and self.near(i, boundary) > 0.5]
        radius, _ = self._corner_radius(outline, self.bottom, self.top) if len(outers) == 1 else (None, [])
        sharp = False
        for outer in polygons_of(outline):
            corners = np.asarray(outer.exterior.simplify(2e-4).coords)[:-1]
            sharp |= bool(np.any(ring_turns(corners) < -_SHARP_TURN))
        if sharp:
            radius = 0.0
        notches = union([p.convex_hull.difference(p) for p in polygons_of(outline)])
        width = None
        if polygons_of(notches, 3e-4):
            x0, y0, x1, y1 = outline.bounds
            free = outline.buffer(max(x1 - x0, y1 - y0) + 1.0).difference(outline)
            width = narrowest(free, union(polygons_of(notches, 3e-4)))
        x0, y0, x1, y1 = outline.bounds
        return Feature(
            id="C1", kind="contour", label=f"Outer contour, {x1 - x0:.3f} x {y1 - y0:.3f}",
            z_top=_num(self.top), z_bottom=_num(self.bottom), depth=_num(self.top - self.bottom),
            through=True, corner_radius=None if radius is None else _num(radius),
            min_width=None if width is None else _num(width),
            region=_polys(outline), face_ids=faces, ambiguous=sharp,
            ambiguity="Square internal corners in the outline that a round cutter cannot reach" if sharp else None,
        )

    # Surfaces and unreachable areas ---------------------------------------------------

    def find_surfaces(self, used: set[int]) -> list[Feature]:
        members = {
            i for i in self.live
            if i not in used and i not in self.hidden and not self.vis.bottom[i]
            and not self.flat_up(i) and self.nzmax[i] >= _VERTICAL_NZ
        }
        features = []
        for group in connected(members, self.adjacent):
            features.append(self._surface(group, len(features) + 1))
            used.update(group)
        return features

    def _surface(self, group: list[int], number: int, problem: str | None = None) -> Feature:
        z_low = float(min(self.zmin[i] for i in group))
        z_high = float(max(self.zmax[i] for i in group))
        planes = [i for i in group if self.faces[i].kind == "plane"]
        if problem is None and planes:
            steep = any(self.nzmax[i] < 0.5 for i in planes)
            problem = (
                "Tapered wall: it may be a draft angle that could be cut vertical instead"
                if steep else "Flat sloped face: it may be a draft angle or an intended ramp"
            )
        outline = union([self.face_projection(i) for i in group])
        return Feature(
            id=f"F{number}", kind="surface",
            label=f"Surface (ball mill), {z_high - z_low:.3f} tall",
            z_top=_num(z_high), z_bottom=_num(z_low), depth=_num(z_high - z_low),
            region=_polys(outline), face_ids=sorted(group),
            ambiguous=problem is not None, ambiguity=problem,
        )

    def find_unreachable(self) -> list[tuple[Feature, str, str]]:
        """(feature, finding code, advice)."""
        groups = sorted(self.vis.groups, key=lambda g: (-max(self.zmax[i] for i in g), g[0]))
        return [self._unreachable(group, number) for number, group in enumerate(groups, start=1)]

    def _unreachable(self, group: list[int], number: int) -> tuple[Feature, str, str]:
        members = set(group)
        z_low = float(min(self.zmin[i] for i in group))
        z_high = float(max(self.zmax[i] for i in group))
        span = f"between Z{z_high:.3f} and Z{z_low:.3f}"

        side_holes = []
        bores = [
            i for i in group
            if self.faces[i].kind == "cylinder" and abs(self.faces[i].axis_dir[2]) < 0.0087 and self.concave(i)
        ]
        for i in bores:
            face = self.faces[i]
            same = [
                self.triangles(k) for k in bores
                if abs(self.faces[k].radius - face.radius) < 0.0005
                and np.linalg.norm(np.cross(self.faces[k].axis_point - face.axis_point, face.axis_dir)) < 0.001
            ]
            # Angle around the horizontal axis: turn the axis to +Z and reuse the Z test.
            axis = face.axis_dir
            side = np.cross(axis, [0.0, 0.0, 1.0])
            frame = np.stack([side, np.cross(axis, side), axis])
            local = (np.concatenate(same) - face.axis_point) @ frame.T
            if _coverage(local, np.zeros(2)) > 2 * math.pi - 0.02:
                side_holes.append(2 * face.radius)

        mine = np.isin(self.samples.face_of, group)
        probes = self.samples.points[mine] + 0.001 * self.samples.normals[mine]
        lowest = self.field.extreme(probes[:, :2], lowest=True)
        from_below = float(np.mean(lowest >= probes[:, 2] - 0.0005))
        touches_bottom = any(self.vis.bottom[o] for i in group for o in self.adjacent[i])
        through_wall = any(
            face.kind == "plane" and self.vertical(face.index) and face.index not in members
            and any(set(self.mesh.edges[e].faces) & members for e in face.inner_edges)
            for face in self.faces if face.count
        )

        code = "undercut"
        if side_holes:
            code = "side-feature"
            label = f"Side hole, {min(side_holes):.3f} dia"
            advice = "Drill it in a second setup with that side up, or choose another up direction."
        elif from_below > 0.95 and touches_bottom:
            if all(self.nzmax[i] < -0.2 and self.zmin[i] < self.bottom + BOTTOM_TOL for i in group):
                label = "Bottom-edge chamfer or fillet"
            else:
                label = "Underside feature"
            advice = "Flip the part and machine it in a second setup, or choose another up direction."
        elif through_wall:
            code = "side-feature"
            label = "Side pocket or opening"
            advice = "Machine it in a second setup with that side up, or choose another up direction."
        else:
            label = "Undercut"
            advice = "Change the up direction, or remove the overhang from the design."
        message = (
            f"{label}: surfaces {span} cannot be reached from above and will be left uncut. {advice}"
        )
        feature = Feature(
            id=f"X{number}", kind="unreachable", label=label,
            z_top=_num(z_high), z_bottom=_num(z_low), depth=_num(z_high - z_low),
            diameter=_num(min(side_holes)) if side_holes else None,
            face_ids=sorted(group),
        )
        return feature, code, message

    # Everything -----------------------------------------------------------------------

    def run(self) -> tuple[list[Feature], list[tuple[Feature, str, str]]]:
        holes, used = self.find_holes()
        hole_features = self.hole_features(holes)
        chamfers = self.find_chamfers(holes, used)
        floors = self.find_floors(used, chamfers)
        for feature in floors:
            used.update(feature.face_ids)
        silhouette = projection(self.mesh.triangles[self.up])
        through = self.find_through_pockets(silhouette, holes, chamfers)
        number = sum(1 for f in floors if f.kind == "pocket")
        for k, feature in enumerate(through, start=number + 1):
            feature.id = f"P{k}"
        floors += through
        for feature in through:
            used.update(feature.face_ids)
        contour = self.find_contour(silhouette)
        used.update(contour.face_ids)
        surfaces = self.find_surfaces(used)
        unreachable = self.find_unreachable()
        for feature, _, _ in unreachable:
            used.update(feature.face_ids)
        features = hole_features + floors + chamfers + surfaces + [u[0] for u in unreachable] + [contour]
        self._place_leftovers(features, used, contour)
        return features, unreachable

    def _place_leftovers(self, features: list[Feature], used: set[int], contour: Feature) -> None:
        """Never drop a face: walls join the nearest region, anything else is reported."""
        regions = [
            (f, union([Polygon(p.outer, p.holes) for p in f.region]).boundary)
            for f in features if f.kind in ("pocket", "step")
        ]
        unknown = set()
        for i in self.live:
            top = self.flat_up(i) and self.zmax[i] > self.top - Z_TOL
            if i in used or top or self.vis.bottom[i]:
                continue
            if self.vertical(i):
                shares = [(self.near(i, boundary), k) for k, (_, boundary) in enumerate(regions)]
                share, k = max(shares, default=(0.0, -1))
                target = regions[k][0] if share > 0 else contour
                target.face_ids = sorted({*target.face_ids, i})
            else:
                unknown.add(i)
        number = sum(1 for f in features if f.kind == "surface")
        for group in connected(unknown, self.adjacent):
            number += 1
            features.insert(-1, self._surface(group, number, "This surface could not be classified"))
