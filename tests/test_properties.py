"""Properties, layers, linetypes, text and dimensions (format version 3)."""

import math

import ezdxf
import pytest
from ezdxf.enums import TextEntityAlignment as Align
from ezdxf.math import Vec3

import cad_compress as cz
from conftest import census

NEG = {"extrusion": (0, 0, -1)}


def line_at(msp, x, y):
    return min(msp.query("LINE"), key=lambda e: (Vec3(e.dxf.start) - Vec3(x, y)).magnitude)


def test_entity_colour_lineweight_linetype_and_scale(new_doc, roundtrip):
    doc = new_doc(setup=True)
    msp = doc.modelspace()
    msp.add_line((0, 0), (10, 0), dxfattribs={"color": 1})
    msp.add_line((0, 1), (10, 1), dxfattribs={"true_color": 0x123456, "lineweight": 50, "ltscale": 2.5})
    msp.add_line((0, 2), (10, 2), dxfattribs={"linetype": "DASHDOT"})
    msp.add_line((0, 3), (10, 3))
    msp.add_lwpolyline([(0, 4), (5, 4), (5, 6)], dxfattribs={"const_width": 0.7, "color": 5})
    trip = roundtrip(doc)

    assert line_at(trip.msp, 0, 0).dxf.color == 1
    second = line_at(trip.msp, 0, 1)
    assert second.dxf.true_color == 0x123456
    assert second.dxf.lineweight == 50
    assert second.dxf.ltscale == pytest.approx(2.5)
    assert line_at(trip.msp, 0, 2).dxf.linetype.upper() == "DASHDOT"
    plain = line_at(trip.msp, 0, 3)
    assert plain.dxf.color == 256 and plain.dxf.linetype.upper() == "BYLAYER"
    poly = trip.msp.query("LWPOLYLINE")[0]
    assert poly.dxf.const_width == pytest.approx(0.7) and poly.dxf.color == 5


def test_linetype_patterns_are_stored(new_doc, roundtrip):
    doc = new_doc(setup=True)
    doc.modelspace().add_line((0, 0), (1, 0), dxfattribs={"linetype": "DASHDOT"})

    def pattern(d):
        tags = d.linetypes.get("DASHDOT").pattern_tags.tags
        return [round(t.value, 5) for t in tags if t.code in (40, 49)]

    expected = pattern(doc)
    trip = roundtrip(doc)
    assert pattern(trip.doc) == expected


def test_complex_linetype_falls_back_and_is_reported(new_doc, roundtrip):
    doc = new_doc(setup=True)
    doc.linetypes.add(
        "GAS",
        pattern='A,.5,-.2,["GAS",STANDARD,S=.1,U=0.0,X=-0.1,Y=-.05],-.25',
        description="Gas ----GAS----",
    )
    doc.modelspace().add_line((0, 0), (10, 0), dxfattribs={"linetype": "GAS"})
    trip = roundtrip(doc)
    assert trip.skipped == {"LINETYPE (complex, replaced by dashes)": 1}
    assert trip.msp.query("LINE")[0].dxf.linetype.upper() == "GAS"
    assert "GAS" in trip.doc.linetypes


def test_layer_states(new_doc, roundtrip):
    doc = new_doc(setup=True)
    doc.layers.add("OFF", color=3).off()
    frozen = doc.layers.add("FROZEN", color=4)
    frozen.freeze()
    frozen.lock()
    hidden = doc.layers.add("HID", color=5, linetype="DASHED")
    hidden.dxf.lineweight = 35
    hidden.dxf.plot = 0
    doc.layers.get("0").dxf.color = 2
    msp = doc.modelspace()
    for i, name in enumerate(("OFF", "FROZEN", "HID", "0")):
        msp.add_line((0, i), (1, i), dxfattribs={"layer": name})
    trip = roundtrip(doc)

    layers = {l.dxf.name: l for l in trip.doc.layers}
    assert layers["OFF"].is_off() and layers["OFF"].dxf.color == -3
    assert layers["FROZEN"].is_frozen() and layers["FROZEN"].is_locked()
    assert not layers["HID"].is_off()
    assert layers["HID"].dxf.linetype.upper() == "DASHED"
    assert layers["HID"].dxf.lineweight == 35 and layers["HID"].dxf.plot == 0
    assert layers["0"].dxf.color == 2
    assert line_at(trip.msp, 0, 2).dxf.layer == "HID"


def test_byblock_and_layer_zero_resolve_through_the_insert(new_doc, roundtrip):
    doc = new_doc(setup=True)
    doc.layers.add("OFF", color=3)
    doc.layers.add("HID", color=5, linetype="DASHED")
    block = doc.blocks.new("DB")
    block.add_line((0, 0), (7, 0), dxfattribs={"color": 0, "layer": "0"})
    block.add_line((0, 1), (7, 1), dxfattribs={"color": 0, "layer": "HID", "linetype": "BYBLOCK"})
    msp = doc.modelspace()
    msp.add_blockref("DB", (100, 100), dxfattribs={"layer": "OFF"})
    msp.add_blockref("DB", (200, 100), dxfattribs={"layer": "HID", "color": 2, "linetype": "DASHDOT"})
    trip = roundtrip(doc)

    a0, a1 = line_at(trip.msp, 100, 100), line_at(trip.msp, 100, 101)
    b0, b1 = line_at(trip.msp, 200, 100), line_at(trip.msp, 200, 101)
    # layer "0" -> layer of the INSERT; ByBlock -> properties of the INSERT
    assert (a0.dxf.layer, a0.dxf.color) == ("OFF", 256)
    # ByBlock inherits "ByLayer" of an INSERT on another layer: resolved to its colour
    assert (a1.dxf.layer, a1.dxf.color, a1.dxf.linetype.upper()) == ("HID", 3, "CONTINUOUS")
    assert (b0.dxf.layer, b0.dxf.color) == ("HID", 2)
    assert (b1.dxf.layer, b1.dxf.color, b1.dxf.linetype.upper()) == ("HID", 2, "DASHDOT")


def test_header_variables(new_doc, roundtrip):
    doc = new_doc()
    doc.header["$INSUNITS"] = 4
    doc.header["$LTSCALE"] = 2.5
    doc.header["$DIMSCALE"] = 10.0
    doc.modelspace().add_line((0, 0), (1, 1))
    trip = roundtrip(doc)
    assert trip.doc.header["$INSUNITS"] == 4
    assert trip.doc.header["$LTSCALE"] == pytest.approx(2.5)
    assert trip.doc.header["$DIMSCALE"] == pytest.approx(10.0)


def test_text_alignment_style_and_shape(new_doc, roundtrip):
    doc = new_doc(setup=True)
    msp = doc.modelspace()
    msp.add_text("PLAIN", height=2.5, dxfattribs={"insert": (1, 2), "rotation": 15})
    aligned = msp.add_text(
        "MR", height=2, dxfattribs={"width": 0.8, "oblique": 15, "style": "OpenSans"}
    )
    aligned.set_placement((70, 60), align=Align.MIDDLE_RIGHT)
    fit = msp.add_text("FIT", height=2)
    fit.set_placement((10, 50), (30, 50), align=Align.FIT)
    source_font = doc.styles.get("OpenSans").dxf.font
    trip = roundtrip(doc)

    texts = {t.dxf.text: t for t in trip.msp.query("TEXT")}
    plain = texts["PLAIN"]
    assert (plain.dxf.halign, plain.dxf.valign) == (0, 0)
    assert Vec3(plain.dxf.insert).isclose((1, 2, 0)) and plain.dxf.rotation == pytest.approx(15)
    assert plain.dxf.height == pytest.approx(2.5)
    mr = texts["MR"]
    assert (mr.dxf.halign, mr.dxf.valign) == (2, 2)
    assert Vec3(mr.dxf.align_point).isclose((70, 60, 0))
    assert mr.dxf.width == pytest.approx(0.8) and mr.dxf.oblique == pytest.approx(15)
    assert mr.dxf.style == "OpenSans"
    assert trip.doc.styles.get("OpenSans").dxf.font == source_font
    fitted = texts["FIT"]
    assert fitted.dxf.halign == 5
    assert Vec3(fitted.dxf.insert).isclose((10, 50, 0))
    assert Vec3(fitted.dxf.align_point).isclose((30, 50, 0))


def test_mtext_attachment_width_and_rotation_from_block(new_doc, roundtrip):
    doc = new_doc()
    msp = doc.modelspace()
    msp.add_mtext(
        "line one\\Pline two",
        dxfattribs={"insert": (5, 5), "char_height": 1.5, "attachment_point": 5, "width": 40},
    )
    block = doc.blocks.new("T")
    block.add_text("BT", height=1, dxfattribs={"insert": (2, 0)})
    block.add_mtext("BM", dxfattribs={"insert": (0, 3), "char_height": 1})
    msp.add_blockref("T", (0, 100), dxfattribs={"rotation": 90})
    trip = roundtrip(doc)

    mtexts = {m.text: m for m in trip.msp.query("MTEXT")}
    top = mtexts["line one\\Pline two"]
    assert top.dxf.attachment_point == 5 and top.dxf.width == pytest.approx(40)
    assert top.dxf.char_height == pytest.approx(1.5)
    rotated = mtexts["BM"]
    assert Vec3(rotated.dxf.insert).isclose((-3, 100, 0), abs_tol=1e-3)
    assert rotated.get_rotation() % 360 == pytest.approx(90)
    block_text = trip.msp.query("TEXT")[0]
    assert Vec3(block_text.dxf.insert).isclose((0, 102, 0), abs_tol=1e-3)
    assert block_text.dxf.rotation == pytest.approx(90)


def test_mirrored_text_keeps_its_place_and_stays_readable(new_doc, roundtrip):
    doc = new_doc()
    msp = doc.modelspace()
    msp.add_text("LEFT", height=2, dxfattribs={"insert": (10, 20), "rotation": 30, **NEG})
    for i, align in enumerate((Align.MIDDLE_CENTER, Align.TOP_LEFT, Align.BOTTOM_RIGHT, Align.CENTER)):
        text = msp.add_text(f"M{i}", height=2, dxfattribs={"rotation": 20, **NEG})
        text.set_placement((10 + 20 * i, 30), align=align)
    fit = msp.add_text("FIT", height=2, dxfattribs=NEG)
    fit.set_placement((10, 50), (30, 50), align=Align.FIT)
    source = {t.dxf.text: t for t in msp.query("TEXT")}
    trip = roundtrip(doc)
    restored = {t.dxf.text: t for t in trip.msp.query("TEXT")}

    left = restored["LEFT"]  # baseline-left becomes baseline-right at the mirrored point
    assert left.dxf.halign == 2
    assert Vec3(left.dxf.align_point).isclose((-10, 20, 0))
    assert left.dxf.rotation == pytest.approx(330)

    def anchor(text):
        d = text.dxf
        point = d.align_point if (d.halign or d.valign) and d.hasattr("align_point") else d.insert
        angle = math.radians(d.rotation)
        ocs = text.ocs()
        direction = ocs.to_wcs(Vec3(math.cos(angle), math.sin(angle))) - ocs.to_wcs(Vec3(0, 0))
        return ocs.to_wcs(point), direction

    for key in ("M0", "M1", "M2", "M3"):
        src_point, src_dir = anchor(source[key])
        new_point, new_dir = anchor(restored[key])
        assert src_point.isclose(new_point, abs_tol=1e-3)
        assert src_dir.isclose(-new_dir, abs_tol=1e-3)  # reads the other way round
        expected_h = {0: 2, 2: 0}.get(source[key].dxf.halign, source[key].dxf.halign)
        assert (restored[key].dxf.halign, restored[key].dxf.valign) == (
            expected_h, source[key].dxf.valign
        )
        assert not restored[key].dxf.hasattr("extrusion") or restored[key].dxf.extrusion.z > 0

    fitted = restored["FIT"]
    assert fitted.dxf.halign == 5
    assert Vec3(fitted.dxf.insert).isclose((-30, 50, 0))
    assert Vec3(fitted.dxf.align_point).isclose((-10, 50, 0))


# --------------------------------------------------------------------------
# Dimensions
# --------------------------------------------------------------------------


def dimension_texts(dim):
    return [
        e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text
        for e in dim.get_geometry_block()
        if e.dxftype() in ("MTEXT", "TEXT")
    ]


def dims_doc(new_doc):
    doc = new_doc(setup=True)
    msp = doc.modelspace()
    linear = msp.add_linear_dim(
        base=(0, 83), p1=(0, 80), p2=(12.345, 80), dimstyle="EZDXF", override={"dimdec": 1}
    )
    linear.render()
    linear.dimension.dxf.actual_measurement = 12.345  # as a CAD system stores it
    msp.add_aligned_dim(p1=(0, 90), p2=(5, 95), distance=2, dimstyle="EZDXF").render()
    msp.add_radius_dim(center=(50, 90), radius=4, angle=30, dimstyle="EZDXF").render()
    return doc


def test_dimensions_keep_definition_and_original_graphics(new_doc, roundtrip):
    doc = dims_doc(new_doc)
    source = list(doc.modelspace().query("DIMENSION"))
    trip = roundtrip(doc)
    restored = list(trip.msp.query("DIMENSION"))

    assert trip.skipped == {}
    assert sorted(d.dimtype for d in restored) == sorted(d.dimtype for d in source)
    assert sorted(map(dimension_texts, restored)) == sorted(map(dimension_texts, source))
    assert all(d.dxf.dimstyle == "EZDXF" for d in restored)
    assert "EZDXF" in trip.doc.dimstyles
    linear = next(d for d in restored if abs(d.dxf.defpoint3.x - 12.345) < 1e-3)
    assert Vec3(linear.dxf.defpoint2).isclose((0, 80, 0), abs_tol=1e-5)
    assert Vec3(linear.dxf.defpoint3).isclose((12.345, 80, 0), abs_tol=1e-5)
    assert linear.dxf.actual_measurement == pytest.approx(12.345, abs=1e-5)
    assert linear.override().dimstyle_attribs.get("dimdec") == 1
    # graphics are stored verbatim: same number of primitives per dimension
    count = lambda dims: sorted(
        sum(1 for _ in cz._iter_entities(e, {}, lambda name: (7, "Continuous", -3)))
        for d in dims for e in d.get_geometry_block()
    )
    assert sum(count(restored)) == sum(count(source))
    assert not trip.doc.audit().errors


def test_dimension_style_values_survive(new_doc, roundtrip):
    doc = new_doc(setup=True)
    doc.dimstyles.new(
        "MECH", dxfattribs={"dimtxt": 3.5, "dimasz": 2.5, "dimdec": 3, "dimpost": "<> mm", "dimdsep": 44}
    )
    doc.modelspace().add_linear_dim(base=(0, 3), p1=(0, 0), p2=(7, 0), dimstyle="MECH").render()
    trip = roundtrip(doc)
    restored = trip.doc.dimstyles.get("MECH")
    assert restored.dxf.dimtxt == pytest.approx(3.5)
    assert restored.dxf.dimasz == pytest.approx(2.5)
    assert restored.dxf.dimdec == 3
    assert restored.dxf.dimdsep == 44
    assert restored.dxf.dimpost == "<> mm"  # ezdxf alone drops this on export


def test_missing_decimal_separator_defaults_to_a_point(new_doc, tmp_path):
    """AutoCAD omits default DIMSTYLE values; the gap must not become a comma."""
    doc = new_doc(setup=True)
    doc.dimstyles.new("BARE")
    doc.modelspace().add_linear_dim(base=(0, 3), p1=(0, 0), p2=(7, 0), dimstyle="BARE").render()
    source = tmp_path / "bare.dxf"
    doc.saveas(source)

    # Drop the DIMDSEP tag (group 278) of that style, as AutoCAD would.
    lines = source.read_text(encoding="utf-8").split("\n")
    start = next(
        i for i, line in enumerate(lines)
        if line.strip() == "BARE" and lines[i - 1].strip() == "2" and "AcDbDimStyleTableRecord" in lines[i - 2]
    )
    tag = next(i for i in range(start, len(lines), 1) if lines[i].strip() == "278")
    del lines[tag : tag + 2]
    source.write_text("\n".join(lines), encoding="utf-8")
    assert not ezdxf.readfile(source).dimstyles.get("BARE").dxf.hasattr("dimdsep")

    cz.pack_cad(str(source), str(tmp_path / "bare.cadz"), quiet=True)
    cz.unpack_cad(str(tmp_path / "bare.cadz"), str(tmp_path / "back.dxf"), quiet=True)
    restored = ezdxf.readfile(tmp_path / "back.dxf")
    assert restored.dimstyles.get("BARE").dxf.dimdsep == 46  # "."
    assert len(restored.modelspace().query("DIMENSION")) == 1


def test_dimension_inside_a_block_is_reported_not_misplaced(new_doc, roundtrip):
    doc = new_doc(setup=True)
    block = doc.blocks.new("DB")
    block.add_linear_dim(base=(0, 3), p1=(0, 0), p2=(7, 0), dimstyle="EZDXF").render()
    block.add_line((0, 0), (7, 0))
    doc.modelspace().add_blockref("DB", (100, 100), dxfattribs={"rotation": 30})
    trip = roundtrip(doc)
    assert trip.skipped == {"DIMENSION (inside block)": 1}
    assert census(trip.msp) == {"LINE": 1}


def test_dimensions_can_be_left_out(new_doc, roundtrip):
    doc = dims_doc(new_doc)
    doc.modelspace().add_line((0, 0), (1, 1))
    with_dims = roundtrip(doc)
    without = roundtrip(doc, dimensions=False)
    assert census(without.msp) == {"LINE": 1}
    assert without.skipped == {"DIMENSION (excluded by --no-dimensions)": 3}
    assert without.cadz_path.stat().st_size < with_dims.cadz_path.stat().st_size
