"""Container integrity and backward compatibility with format version 2."""

import lzma
import struct
import zlib

import ezdxf
import pytest
from ezdxf.math import Vec3

import cad_compress as cz


def test_varint_round_trip():
    for value in (0, 1, -1, 63, 64, -64, -65, 127, 128, 10**6, -(10**9), 2**40, -(2**40)):
        encoded = cz.encode_varint(value)
        assert cz.decode_varint(encoded, 0) == (value, len(encoded))


def test_bad_header_and_corruption_are_detected(tmp_path, make_drawing):
    good = tmp_path / "good.cadz"
    cz.pack_cad(str(make_drawing("a.dxf", 3)), str(good), quiet=True)
    data = bytearray(good.read_bytes())

    not_cadz = tmp_path / "not.cadz"
    not_cadz.write_bytes(b"NOPE" + bytes(data[4:]))
    with pytest.raises(ValueError, match="header"):
        cz.unpack_cad(str(not_cadz), str(tmp_path / "o.dxf"), quiet=True)

    flipped = tmp_path / "flipped.cadz"
    data[-1] ^= 0xFF
    flipped.write_bytes(bytes(data))
    with pytest.raises(ValueError, match="CRC32"):
        cz.unpack_cad(str(flipped), str(tmp_path / "o.dxf"), quiet=True)

    future = tmp_path / "future.cadz"
    future.write_bytes(b"CADZ" + bytes([99]) + bytes(data[5:]))
    with pytest.raises(ValueError, match="Unsupported CADZ version: 99"):
        cz.unpack_cad(str(future), str(tmp_path / "o.dxf"), quiet=True)


def build_v2_file(path):
    """A version 2 file exactly as releases up to 0.2.0 wrote it."""
    v = cz.encode_varint

    def text(s):
        raw = s.encode("utf-8")
        return v(len(raw)) + raw

    body = bytearray()
    body += v(2)  # layers: name, colour, linetype
    body += text("0") + v(7) + text("Continuous")
    body += text("PARTS") + v(3) + text("DASHED")
    body += v(1)  # one shape: closed triangle, bulge on the first segment
    body += bytes([1]) + v(3)
    for dx, dy, bulge in ((0, 0, 500_000), (10_000, 0, 0), (0, 5_000, 0)):
        body += v(dx) + v(dy) + v(bulge)
    body += v(2)  # two instances: as stored, and mirrored in X
    body += v(1) + v(0) + bytes([0]) + v(1_000) + v(2_000)
    body += v(1) + v(0) + bytes([1]) + v(50_000) + v(2_000)
    body += v(1)  # one line
    body += v(1) + v(0) + v(0) + v(4_000) + v(3_000)
    body += v(1)  # one circle
    body += v(0) + v(7_000) + v(8_000) + v(1_500)
    body += v(1)  # one arc
    body += v(0) + v(1_000) + v(1_000) + v(2_000) + v(150_000) + v(900_000)
    body += v(2)  # texts: TEXT and MTEXT
    body += bytes([0]) + v(1) + v(1_000) + v(2_000) + v(2_500) + v(450_000) + text("hello")
    body += bytes([1]) + v(0) + v(3_000) + v(4_000) + v(1_000) + v(0) + text("multi")

    compressed = lzma.compress(bytes(body), preset=9 | lzma.PRESET_EXTREME)
    header = b"CADZ" + struct.pack("<BI", 2, zlib.crc32(compressed) & 0xFFFFFFFF)
    path.write_bytes(header + compressed)


def test_version_2_files_are_still_readable(tmp_path):
    source = tmp_path / "legacy.cadz"
    build_v2_file(source)
    assert not cz.is_archive(str(source))
    count = cz.unpack_cad(str(source), str(tmp_path / "legacy.dxf"), quiet=True)
    doc = ezdxf.readfile(tmp_path / "legacy.dxf")
    msp = doc.modelspace()

    assert count == 7
    assert doc.layers.get("PARTS").dxf.color == 3
    polys = sorted(
        ([tuple(round(float(c), 3) for c in p) for p in pl.get_points("xyb")] for pl in msp.query("LWPOLYLINE")),
        key=lambda pts: pts[0][0],
    )
    assert polys[0] == [(1.0, 2.0, 0.5), (11.0, 2.0, 0.0), (11.0, 7.0, 0.0)]
    assert polys[1] == [(60.0, 2.0, -0.5), (50.0, 2.0, 0.0), (50.0, 7.0, 0.0)]  # mirrored in X
    assert all(pl.closed and pl.dxf.layer == "PARTS" for pl in msp.query("LWPOLYLINE"))
    line = msp.query("LINE")[0]
    assert Vec3(line.dxf.end).isclose((4, 3, 0)) and line.dxf.layer == "PARTS"
    assert msp.query("CIRCLE")[0].dxf.radius == pytest.approx(1.5)
    arc = msp.query("ARC")[0]
    assert (arc.dxf.start_angle, arc.dxf.end_angle) == (pytest.approx(15), pytest.approx(90))
    text = msp.query("TEXT")[0]
    assert text.dxf.text == "hello" and text.dxf.rotation == pytest.approx(45)
    assert text.dxf.height == pytest.approx(2.5)
    assert msp.query("MTEXT")[0].text == "multi"
