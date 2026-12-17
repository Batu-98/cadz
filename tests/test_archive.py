"""Multi-drawing archives: pack_archive / list_archive / unpack_archive."""

import os

import ezdxf
import pytest

import cad_compress as cz


def tree(root):
    return sorted(
        os.path.relpath(os.path.join(folder, name), root).replace("\\", "/")
        for folder, _, names in os.walk(root)
        for name in names
    )


@pytest.fixture
def drawings(make_drawing):
    return [
        make_drawing("in/Çizim şablonu 1.dxf", 4),
        make_drawing("in/d1/part.dxf", 2),
        make_drawing("in/d2/part.dxf", 5),
    ]


@pytest.fixture
def archive(tmp_path, drawings):
    path = tmp_path / "all.cadz"
    cz.pack_archive([str(d) for d in drawings], str(path), quiet=True)
    return path


def test_entry_names_keep_folders_and_duplicates_are_stored_once(tmp_path, drawings):
    path = tmp_path / "all.cadz"
    inputs = [str(d) for d in drawings] + [str(drawings[1])]  # listed twice
    total_in, out_size = cz.pack_archive(inputs, str(path), quiet=True)

    assert cz.is_archive(str(path))
    entries = cz.list_archive(str(path))
    assert [e[0] for e in entries] == ["Çizim şablonu 1.dxf", "d1/part.dxf", "d2/part.dxf"]
    assert [e[1] for e in entries] == [d.stat().st_size for d in drawings]
    assert total_in == sum(d.stat().st_size for d in drawings)
    assert out_size == path.stat().st_size
    assert not [name for name in os.listdir(tmp_path) if name.endswith(".tmp")]


def test_archived_drawing_is_byte_identical_to_packing_it_alone(tmp_path, drawings, archive):
    for (name, size, version, payload), source in zip(cz._read_archive(str(archive)), drawings):
        single = tmp_path / "single.cadz"
        cz.pack_cad(str(source), str(single), quiet=True)
        assert cz._read_container(str(single)) == (version, payload)


def test_unpack_keeps_folder_structure(tmp_path, archive):
    out = tmp_path / "out"
    assert cz.unpack_archive(str(archive), str(out), quiet=True) == 3
    assert tree(out) == ["d1/part.dxf", "d2/part.dxf", "Çizim şablonu 1.dxf"]
    assert len(ezdxf.readfile(out / "d1" / "part.dxf").modelspace()) == 2
    assert len(ezdxf.readfile(out / "d2" / "part.dxf").modelspace()) == 5
    assert len(ezdxf.readfile(out / "Çizim şablonu 1.dxf").modelspace()) == 4


def test_unpack_flat_puts_everything_in_one_folder(tmp_path, archive):
    out = tmp_path / "flat"
    cz.unpack_archive(str(archive), str(out), quiet=True, flat=True)
    assert tree(out) == ["d1_part.dxf", "d2_part.dxf", "Çizim şablonu 1.dxf"]
    assert len(ezdxf.readfile(out / "d1_part.dxf").modelspace()) == 2
    assert len(ezdxf.readfile(out / "d2_part.dxf").modelspace()) == 5


def test_unpack_only_selected_entries(tmp_path, archive):
    out = tmp_path / "one"
    assert cz.unpack_archive(str(archive), str(out), only=["D2/*"], quiet=True) == 1
    assert tree(out) == ["d2/part.dxf"]

    by_name = tmp_path / "by_name"  # a pattern without "/" matches in any folder
    assert cz.unpack_archive(str(archive), str(by_name), only=["part.dxf"], quiet=True) == 2
    assert tree(by_name) == ["d1/part.dxf", "d2/part.dxf"]

    with pytest.raises(ValueError, match="No entry"):
        cz.unpack_archive(str(archive), str(tmp_path / "none"), only=["nope*"], quiet=True)


def test_explicit_entry_names(tmp_path, drawings):
    path = tmp_path / "named.cadz"
    cz.pack_archive(
        [(str(drawings[1]), "rev_a/one.dxf"), (str(drawings[2]), "rev_b\\two.dxf")],
        str(path),
        quiet=True,
    )
    assert [e[0] for e in cz.list_archive(str(path))] == ["rev_a/one.dxf", "rev_b/two.dxf"]
    with pytest.raises(ValueError, match="Duplicate"):
        cz.pack_archive(
            [(str(drawings[1]), "x.dxf"), (str(drawings[2]), "X.dxf")], str(path), quiet=True
        )


def test_skipped_entities_are_summed(tmp_path, make_drawing):
    paths = []
    for i in range(2):
        path = tmp_path / f"s{i}.dxf"
        doc = ezdxf.new("R2018")
        doc.modelspace().add_ellipse((0, 0), major_axis=(5, 0), ratio=0.5)
        doc.modelspace().add_line((0, 0), (1, 1))
        doc.saveas(path)
        paths.append(str(path))
    skipped = {}
    cz.pack_archive(paths, str(tmp_path / "s.cadz"), quiet=True, skipped=skipped)
    assert skipped == {"ELLIPSE": 2}


def test_failing_input_writes_no_archive(tmp_path, drawings):
    broken = tmp_path / "in" / "broken.dxf"
    broken.write_text("this is not a dxf")
    target = tmp_path / "bad.cadz"
    with pytest.raises(RuntimeError, match="broken.dxf"):
        cz.pack_archive([str(drawings[1]), str(broken), str(drawings[2])], str(target), quiet=True)
    assert not target.exists()
    assert not [name for name in os.listdir(tmp_path) if name.endswith(".tmp")]
    with pytest.raises(ValueError):
        cz.pack_archive([], str(target), quiet=True)


def craft(tmp_path, archive, name, length=None):
    """Hand-build an archive with an arbitrary entry name."""
    payload = cz._read_archive(str(archive))[1][3]
    head = cz._Writer()
    head.i(1)
    head.s(name)
    head.i(10)
    head.b(cz.VERSION)
    head.i(len(payload) if length is None else length)
    path = tmp_path / "crafted.cadz"
    cz._write_container(str(path), cz.ARCHIVE_VERSION, bytes(head.buf) + payload)
    return path


@pytest.mark.parametrize(
    "name",
    ["../escape.dxf", "/abs.dxf", "C:/abs.dxf", "a/../../b.dxf", "..\\w.dxf", "a//b.dxf", "./a.dxf", ""],
)
def test_entry_names_cannot_leave_the_output_folder(tmp_path, archive, name):
    out = tmp_path / "evil_out"
    with pytest.raises(ValueError, match="Unsafe entry name"):
        cz.unpack_archive(str(craft(tmp_path, archive, name)), str(out), quiet=True)
    assert not out.exists()
    assert not (tmp_path / "escape.dxf").exists()


def test_truncated_archive_is_rejected(tmp_path, archive):
    with pytest.raises(ValueError, match="Corrupted"):
        cz.unpack_archive(str(craft(tmp_path, archive, "a.dxf", length=10**9)), str(tmp_path / "o"), quiet=True)


def test_single_file_functions_and_archives_do_not_mix(tmp_path, archive, drawings):
    with pytest.raises(ValueError, match="archive"):
        cz.unpack_cad(str(archive), str(tmp_path / "x.dxf"), quiet=True)
    single = tmp_path / "single.cadz"
    cz.pack_cad(str(drawings[1]), str(single), quiet=True)
    assert not cz.is_archive(str(single))
    with pytest.raises(ValueError, match="single drawing"):
        cz.unpack_archive(str(single), str(tmp_path / "y"), quiet=True)
