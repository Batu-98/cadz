"""Geometry round trips: precision, mirrored (OCS) entities, blocks, skip reports."""

import math

import ezdxf
import pytest
from ezdxf.math import Vec3

import cad_compress as cz
from conftest import census, fingerprint

NEG = {"extrusion": (0, 0, -1)}


def test_basic_entities_within_one_micron(new_doc, roundtrip):
    doc = new_doc()
    msp = doc.modelspace()
    msp.add_line((0.12345678, 1.00049), (5.5, -7.25))
    msp.add_circle((12.3456, 7.8912), 3.14159)
    msp.add_arc((1, 2), 4.5, 12.34567, 200.5)
    msp.add_lwpolyline([(0, 0, 0.5), (10, 0, 0), (10, 5, -0.25), (0, 7, 0)], format="xyb", close=True)
    trip = roundtrip(doc)

    assert census(trip.msp) == {"LINE": 1, "CIRCLE": 1, "ARC": 1, "LWPOLYLINE": 1}
    assert trip.skipped == {}
    line = trip.msp.query("LINE")[0]
    assert Vec3(line.dxf.start).isclose((0.123, 1.0, 0), abs_tol=6e-4)
    assert Vec3(line.dxf.end).isclose((5.5, -7.25, 0), abs_tol=6e-4)
    circle = trip.msp.query("CIRCLE")[0]
    assert circle.dxf.radius == pytest.approx(3.14159, abs=6e-4)
    arc = trip.msp.query("ARC")[0]
    assert arc.dxf.start_angle == pytest.approx(12.34567, abs=6e-5)
    assert arc.dxf.end_angle == pytest.approx(200.5, abs=6e-5)
    poly = trip.msp.query("LWPOLYLINE")[0]
    assert poly.closed
    assert [tuple(round(float(v), 6) for v in p) for p in poly.get_points("xyb")] == [
        (0, 0, 0.5), (10, 0, 0), (10, 5, -0.25), (0, 7, 0)
    ]


def test_mirrored_polylines_are_restored_in_place(new_doc, roundtrip):
    """Mirror-aware deduplication must not move or flip anything."""
    doc = new_doc()
    msp = doc.modelspace()
    pts = [(0, 0, 0.5), (10, 0, 0), (10, 5, 0), (0, 7, 0)]
    msp.add_lwpolyline(pts, format="xyb", close=True)
    msp.add_lwpolyline([(100 - x, y, -b) for x, y, b in pts], format="xyb", close=True)
    msp.add_lwpolyline([(x, 50 - y, -b) for x, y, b in pts], format="xyb", close=True)
    msp.add_lwpolyline([(200 - x, 90 - y, b) for x, y, b in pts], format="xyb", close=True)
    reference = fingerprint(msp)
    trip = roundtrip(doc)
    assert fingerprint(trip.msp) == reference


def test_negative_extrusion_is_converted_to_world_coordinates(new_doc, roundtrip):
    """Entities with a -Z extrusion (MIRROR, mirrored blocks) keep their place."""
    doc = new_doc()
    msp = doc.modelspace()
    msp.add_arc((30, 40), 5, 10, 100, dxfattribs=NEG)
    msp.add_arc((30, 40), 5, 300, 20, dxfattribs=NEG)  # sweep passes 0 degrees
    msp.add_circle((12, 7), 3, dxfattribs=NEG)
    msp.add_lwpolyline(
        [(0, 0, 0.5), (10, 0, 0), (10, 5, -0.3), (0, 7, 0)], format="xyb", close=True, dxfattribs=NEG
    )
    msp.add_polyline2d([(0, 0, 0.5), (10, 0, 0), (10, 5, 0)], format="xyb", dxfattribs=NEG)
    msp.add_arc((1, 2), 4, 0, 90)  # ordinary entity stays untouched
    reference = fingerprint(msp)
    trip = roundtrip(doc)

    assert fingerprint(trip.msp) == reference
    assert all(
        not e.dxf.hasattr("extrusion") or e.dxf.extrusion.z > 0 for e in trip.msp
    )


def test_mirrored_and_rotated_block_reference(new_doc, roundtrip):
    doc = new_doc()
    msp = doc.modelspace()
    block = doc.blocks.new("B")
    block.add_arc((3, 1), 2, 20, 110)
    block.add_circle((6, 2), 1)
    block.add_lwpolyline([(0, 0, 0.4), (4, 0, 0), (4, 3, 0)], format="xyb")
    block.add_line((0, 0), (1, 5))
    msp.add_blockref("B", (200, 50), dxfattribs={"xscale": -1, "yscale": 1, "rotation": 30})
    msp.add_blockref("B", (-20, 10), dxfattribs={"xscale": 2, "yscale": 2, "rotation": 90})
    reference = fingerprint(msp)  # ezdxf explodes the INSERTs for the reference
    trip = roundtrip(doc)

    assert "INSERT" not in census(trip.msp)
    assert fingerprint(trip.msp) == reference


def test_extrusion_with_float_noise_is_accepted(new_doc, roundtrip):
    doc = new_doc()
    doc.modelspace().add_circle((3, 3), 1, dxfattribs={"extrusion": (1e-9, 0, 1)})
    trip = roundtrip(doc)
    assert census(trip.msp) == {"CIRCLE": 1}
    assert trip.skipped == {}


def test_everything_that_is_not_stored_is_reported(new_doc, roundtrip):
    doc = new_doc()
    msp = doc.modelspace()
    msp.add_line((0, 0), (1, 1))
    msp.add_ellipse((0, 0), major_axis=(5, 0), ratio=0.5)
    msp.add_spline([(0, 0), (1, 2), (3, 1)])
    msp.add_spline([(0, 0), (1, 2), (3, 4)])
    msp.add_point((1, 1))
    msp.add_circle((5, 5), 2, dxfattribs={"extrusion": (0, 1, 1)})  # tilted
    msp.add_polyface().append_face([(0, 0, 0), (1, 0, 0), (1, 1, 0)])
    msp.add_lwpolyline([(0, 5, 0.1, 0.4, 0), (5, 5, 0, 0, 0)], format="xyseb")
    block = doc.blocks.new("N")
    block.add_circle((0, 0), 1)  # becomes an ellipse under non-uniform scaling
    block.add_attdef("TAG", (0, 5))  # a template only: not part of the picture
    ref = msp.add_blockref("N", (50, 50), dxfattribs={"xscale": 2, "yscale": 1})
    ref.add_auto_attribs({"TAG": "value"})
    trip = roundtrip(doc)

    assert trip.skipped == {
        "ELLIPSE": 2,
        "SPLINE": 2,
        "POINT": 1,
        "CIRCLE (tilted extrusion)": 1,
        "POLYLINE (mesh)": 1,
        "ATTRIB": 1,
        "LWPOLYLINE per-vertex width (shape kept, width dropped)": 1,
    }
    assert census(trip.msp) == {"LINE": 1, "LWPOLYLINE": 1}


def test_3d_polyline_is_kept_as_its_xy_projection(new_doc, roundtrip):
    doc = new_doc()
    doc.modelspace().add_polyline3d([(0, 0, 1), (5, 5, 2)])
    trip = roundtrip(doc)
    poly = trip.msp.query("LWPOLYLINE")[0]
    assert [tuple(round(float(v), 3) for v in p) for p in poly.get_points("xy")] == [(0, 0), (5, 5)]


def test_large_radius_arc_end_points_stay_within_documented_error(new_doc, roundtrip):
    """Angles are quantized to 0.0001 deg: end-point error grows with the radius."""
    doc = new_doc()
    source = doc.modelspace().add_arc((0, 0), 5000, 12.34567, 47.891234)
    start, end = source.start_point, source.end_point
    trip = roundtrip(doc)
    arc = trip.msp.query("ARC")[0]
    limit = 5000 * math.radians(0.00005) + 1e-6
    assert (arc.start_point - start).magnitude <= limit
    assert (arc.end_point - end).magnitude <= limit


def test_pack_from_function_reports_sizes(tmp_path, make_drawing):
    source = make_drawing("a.dxf", 3)
    in_size, out_size = cz.pack_cad(str(source), str(tmp_path / "a.cadz"), quiet=True)
    assert in_size == source.stat().st_size
    assert out_size == (tmp_path / "a.cadz").stat().st_size
    assert 0 < out_size < in_size
    assert len(ezdxf.readfile(source).modelspace()) == 3
