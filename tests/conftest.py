"""Shared helpers: every test builds its drawings with ezdxf, no CAD system needed."""

import collections
import math

import ezdxf
import pytest
from ezdxf.math import Vec3

import cad_compress as cz


def arc_points(arc):
    """World-space start, end and exact mid point of an ARC."""
    s0, e0 = arc.dxf.start_angle, arc.dxf.end_angle
    mid = math.radians(s0 + ((e0 - s0) % 360.0) / 2.0)
    centre = Vec3(arc.dxf.center)
    on_arc = centre + Vec3(math.cos(mid), math.sin(mid)) * arc.dxf.radius
    return [arc.start_point, arc.end_point, arc.ocs().to_wcs(on_arc)]


def flatten(entities, depth=0):
    """Expand INSERTs with ezdxf itself (independent of cad_compress)."""
    for entity in entities:
        if entity.dxftype() == "INSERT":
            if depth < 16:
                yield from flatten(entity.virtual_entities(), depth + 1)
        else:
            yield entity


def fingerprint(msp):
    """Sorted world-space sample points of all curve geometry in a layout."""
    points = []
    for entity in flatten(msp):
        kind = entity.dxftype()
        if kind == "ARC":
            points += arc_points(entity)
        elif kind == "CIRCLE":
            centre = entity.ocs().to_wcs(entity.dxf.center)
            points += [centre, centre + Vec3(entity.dxf.radius, 0, 0)]
        elif kind == "LINE":
            points += [entity.dxf.start, entity.dxf.end]
        elif kind in ("LWPOLYLINE", "POLYLINE"):
            if kind == "POLYLINE" and not (entity.is_2d_polyline or entity.is_3d_polyline):
                continue
            for sub in entity.virtual_entities():
                if sub.dxftype() == "ARC":
                    points += arc_points(sub)
                else:
                    points += [sub.dxf.start, sub.dxf.end]
    return sorted((round(Vec3(p).x, 2), round(Vec3(p).y, 2)) for p in points)


def census(msp):
    return dict(collections.Counter(e.dxftype() for e in msp))


class Trip:
    """Result of packing a document and unpacking it again."""

    def __init__(self, source_path, cadz_path, doc, skipped):
        self.source_path = source_path
        self.cadz_path = cadz_path
        self.doc = doc
        self.msp = doc.modelspace()
        self.skipped = skipped


@pytest.fixture
def new_doc():
    def make(setup=False):
        return ezdxf.new("R2018", setup=setup)

    return make


@pytest.fixture
def roundtrip(tmp_path):
    counter = iter(range(1000))

    def run(doc, **pack_args):
        n = next(counter)
        source = tmp_path / f"src{n}.dxf"
        cadz = tmp_path / f"out{n}.cadz"
        restored = tmp_path / f"back{n}.dxf"
        doc.saveas(source)
        skipped = {}
        cz.pack_cad(str(source), str(cadz), quiet=True, skipped=skipped, **pack_args)
        cz.unpack_cad(str(cadz), str(restored), quiet=True)
        return Trip(source, cadz, ezdxf.readfile(restored), skipped)

    return run


@pytest.fixture
def make_drawing(tmp_path):
    """Write a small DXF with ``n`` lines and return its path."""

    def make(relative_path, n=1):
        path = tmp_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = ezdxf.new("R2018")
        for i in range(n):
            doc.modelspace().add_line((0, i), (10, i), dxfattribs={"color": i + 1})
        doc.saveas(path)
        return path

    return make


def sample_points(msp):
    """Unrounded (kind, x, y) sample points, for tolerant matching."""
    points = []
    for entity in flatten(msp):
        kind = entity.dxftype()
        if kind == "ARC":
            points += [("A", p) for p in arc_points(entity)]
        elif kind == "CIRCLE":
            centre = entity.ocs().to_wcs(entity.dxf.center)
            points += [("C", centre), ("C", centre + Vec3(entity.dxf.radius, 0, 0))]
        elif kind == "LINE":
            points += [("L", entity.dxf.start), ("L", entity.dxf.end)]
        elif kind in ("LWPOLYLINE", "POLYLINE"):
            if kind == "POLYLINE" and not (entity.is_2d_polyline or entity.is_3d_polyline):
                continue
            for sub in entity.virtual_entities():
                if sub.dxftype() == "ARC":
                    points += [("P", p) for p in arc_points(sub)]
                else:
                    points += [("P", sub.dxf.start), ("P", sub.dxf.end)]
        elif kind in ("TEXT", "MTEXT"):
            points.append(("T", entity.dxf.insert))
    return [(k, Vec3(p).x, Vec3(p).y) for k, p in points]


def unmatched(reference, candidate, tolerance):
    """Greedy nearest-neighbour matching; returns (missing, extra) counts."""
    grid = collections.defaultdict(list)
    for i, (kind, x, y) in enumerate(candidate):
        grid[(kind, math.floor(x), math.floor(y))].append(i)
    used = [False] * len(candidate)
    missing = 0
    for kind, x, y in reference:
        best, best_i = None, -1
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for i in grid.get((kind, math.floor(x) + dx, math.floor(y) + dy), ()):
                    if not used[i]:
                        dist = math.hypot(candidate[i][1] - x, candidate[i][2] - y)
                        if best is None or dist < best:
                            best, best_i = dist, i
        if best is not None and best <= tolerance:
            used[best_i] = True
        else:
            missing += 1
    return missing, used.count(False)
