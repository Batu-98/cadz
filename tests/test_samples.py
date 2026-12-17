"""Opt-in check against real drawings.

Set the environment variable CADZ_SAMPLES to a folder with .dwg/.dxf files:

    CADZ_SAMPLES=./test pytest tests/test_samples.py

DWG files additionally need AutoCAD Core Console or the ODA File Converter.
Without the variable these tests are skipped.
"""

import collections
import glob
import os
import shutil

import ezdxf
import pytest

import cad_compress as cz
from conftest import flatten, sample_points, unmatched

SAMPLE_DIR = os.environ.get("CADZ_SAMPLES", "")
SAMPLES = sorted(
    path
    for pattern in ("*.dwg", "*.dxf")
    for path in glob.glob(os.path.join(SAMPLE_DIR, pattern))
) if SAMPLE_DIR else []

needs_samples = pytest.mark.skipif(not SAMPLES, reason="set CADZ_SAMPLES to a folder with drawings")


def displayed(dim):
    block = dim.get_geometry_block()
    return sorted(
        e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text
        for e in (block or [])
        if e.dxftype() in ("MTEXT", "TEXT")
    )


@needs_samples
@pytest.mark.parametrize("sample", SAMPLES, ids=[os.path.basename(p) for p in SAMPLES])
def test_real_drawing_round_trip(sample, tmp_path):
    reference_path = tmp_path / "reference.dxf"
    if sample.lower().endswith(".dwg"):
        try:
            converted = cz.dwg_to_temp_dxf(sample, str(tmp_path))
        except RuntimeError as exc:
            pytest.skip(str(exc))
        shutil.move(converted, reference_path)
    else:
        shutil.copy(sample, reference_path)

    skipped = {}
    cz.pack_cad(str(reference_path), str(tmp_path / "s.cadz"), quiet=True, skipped=skipped)
    cz.unpack_cad(str(tmp_path / "s.cadz"), str(tmp_path / "back.dxf"), quiet=True)
    reference = ezdxf.readfile(reference_path).modelspace()
    restored = ezdxf.readfile(tmp_path / "back.dxf").modelspace()

    # geometry and text positions within the quantization error
    missing, extra = unmatched(sample_points(reference), sample_points(restored), 0.01)
    assert (missing, extra) == (0, 0)

    # raw colours, layers and text content
    stored = [e for e in flatten(reference) if e.dxftype() in cz.SUPPORTED_TYPES]
    not_stored = sum(1 for e in flatten(reference) if e.dxftype() not in cz.SUPPORTED_TYPES)
    assert len(list(restored)) == len(stored)
    assert collections.Counter(e.dxf.layer for e in stored) == collections.Counter(
        e.dxf.layer for e in restored
    )
    text_of = lambda e: e.dxf.text if e.dxftype() == "TEXT" else e.text
    assert collections.Counter(
        text_of(e) for e in stored if e.dxftype() in ("TEXT", "MTEXT")
    ) == collections.Counter(text_of(e) for e in restored if e.dxftype() in ("TEXT", "MTEXT"))

    # every dimension shows the same value as in the original
    assert sorted(map(displayed, reference.query("DIMENSION"))) == sorted(
        map(displayed, restored.query("DIMENSION"))
    )

    # whatever was left out is accounted for
    assert sum(v for k, v in skipped.items() if k.isupper()) == not_stored


BUNDLED = os.path.join(os.path.dirname(__file__), "sample01.cadz")


@pytest.mark.skipif(not os.path.exists(BUNDLED), reason="tests/sample01.cadz is not present")
def test_bundled_sample_archive_is_readable(tmp_path):
    """A real archive of many drawings: list it and extract the smallest one."""
    assert cz.is_archive(BUNDLED)
    entries = cz.list_archive(BUNDLED)
    names = [e[0] for e in entries]
    assert len(names) > 1 and len({n.lower() for n in names}) == len(names)

    smallest = min(entries, key=lambda e: e[1])[0]
    assert cz.unpack_archive(BUNDLED, str(tmp_path), only=[smallest], quiet=True) == 1
    restored = tmp_path / (os.path.splitext(smallest)[0] + ".dxf")
    assert len(ezdxf.readfile(restored).modelspace()) > 0
