"""Command line: single files, batch folders/globs/lists, archives."""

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
def src(tmp_path, make_drawing):
    make_drawing("in/top.dxf", 1)
    make_drawing("in/x/part.dxf", 2)
    make_drawing("in/y/part.dxf", 3)
    return tmp_path / "in"


def test_single_file_pack_and_unpack(tmp_path, src, capsys):
    assert cz.main(["pack", str(src / "top.dxf"), str(tmp_path / "top.cadz")]) == 0
    assert "Packed" in capsys.readouterr().out
    assert cz.main(["unpack", str(tmp_path / "top.cadz"), str(tmp_path / "top.dxf")]) == 0
    assert len(ezdxf.readfile(tmp_path / "top.dxf").modelspace()) == 1


def test_output_folder_for_a_single_file(tmp_path, src):
    out = tmp_path / "outdir"
    out.mkdir()
    assert cz.main(["pack", str(src / "top.dxf"), str(out)]) == 0
    assert tree(out) == ["top.cadz"]


def test_batch_folder_recursive_and_back(tmp_path, src, capsys):
    packed, restored = tmp_path / "packed", tmp_path / "restored"
    assert cz.main(["pack", str(src), str(packed), "-r"]) == 0
    assert tree(packed) == ["top.cadz", "x/part.cadz", "y/part.cadz"]
    assert "3/3 succeeded" in capsys.readouterr().out
    assert cz.main(["unpack", str(packed), str(restored), "-r"]) == 0
    assert tree(restored) == ["top.dxf", "x/part.dxf", "y/part.dxf"]
    assert len(ezdxf.readfile(restored / "y" / "part.dxf").modelspace()) == 3


def test_batch_folder_is_not_recursive_by_default(tmp_path, src):
    assert cz.main(["pack", str(src), str(tmp_path / "packed")]) == 0
    assert tree(tmp_path / "packed") == ["top.cadz"]


def test_recursive_glob_does_not_overwrite_same_named_files(tmp_path, src):
    packed = tmp_path / "packed"
    assert cz.main(["pack", str(src / "**" / "*.dxf"), str(packed), "-r"]) == 0
    assert tree(packed) == ["top.cadz", "x/part.cadz", "y/part.cadz"]


def test_same_stem_inputs_get_distinct_outputs():
    plan = cz._plan_outputs(
        [("/a/a.dwg", "a.dwg"), ("/a/a.dxf", "a.dxf"), ("/a/b.dxf", "b.dxf"), ("/a/A_dwg.dxf", "A_dwg.dxf")],
        ".cadz",
    )
    names = [out for _, _, out in plan]
    assert names[:3] == ["a_dwg.cadz", "a_dxf.cadz", "b.cadz"]
    assert len({n.lower() for n in names}) == 4


def test_several_inputs_without_archive_give_one_file_each(tmp_path, src):
    out = tmp_path / "many"
    args = ["pack", str(src / "x" / "part.dxf"), str(src / "y" / "part.dxf"), str(src / "top.dxf"), str(out)]
    assert cz.main(args) == 0
    assert tree(out) == ["top.cadz", "x/part.cadz", "y/part.cadz"]


def test_batch_reports_failures(tmp_path, src, capsys):
    (src / "broken.dxf").write_text("not a dxf")
    assert cz.main(["pack", str(src), str(tmp_path / "packed")]) == 1
    captured = capsys.readouterr()
    assert "1/2 succeeded" in captured.out and "broken.dxf" in captured.err
    assert cz.main(["pack", str(tmp_path / "empty*"), str(tmp_path / "p2")]) == 1


def test_skipped_entities_are_printed(tmp_path, capsys):
    doc = ezdxf.new("R2018")
    doc.modelspace().add_ellipse((0, 0), major_axis=(5, 0), ratio=0.5)
    doc.modelspace().add_linear_dim(base=(0, 3), p1=(0, 0), p2=(7, 0)).render()
    doc.saveas(tmp_path / "e.dxf")
    assert cz.main(["pack", str(tmp_path / "e.dxf"), str(tmp_path / "e.cadz"), "--no-dimensions"]) == 0
    out = capsys.readouterr().out
    assert "WARNING: 2 entities NOT stored" in out
    assert "ELLIPSE x1" in out and "DIMENSION (excluded by --no-dimensions) x1" in out


def test_archive_pack_list_unpack(tmp_path, src, capsys):
    arc = tmp_path / "all.cadz"
    assert cz.main(["pack", str(src), str(arc), "--archive", "-r"]) == 0
    assert cz.is_archive(str(arc))
    capsys.readouterr()

    assert cz.main(["list", str(arc)]) == 0
    listing = capsys.readouterr().out
    assert "archive with 3 drawings" in listing and "x/part.dxf" in listing

    assert cz.main(["unpack", str(arc), str(tmp_path / "nested")]) == 0
    assert tree(tmp_path / "nested") == ["top.dxf", "x/part.dxf", "y/part.dxf"]
    assert cz.main(["unpack", str(arc), str(tmp_path / "flat"), "--flat"]) == 0
    assert tree(tmp_path / "flat") == ["top.dxf", "x_part.dxf", "y_part.dxf"]
    assert cz.main(["unpack", str(arc), str(tmp_path / "one"), "--only", "y/*"]) == 0
    assert tree(tmp_path / "one") == ["y/part.dxf"]
    assert cz.main(["unpack", str(arc), str(tmp_path / "none"), "--only", "nope"]) == 1


def test_archive_from_list_file_written_by_powershell(tmp_path, src):
    """`>` in Windows PowerShell writes UTF-16 with a BOM."""
    listing = tmp_path / "liste.txt"
    text = f"# selected drawings\r\n{src / 'y' / 'part.dxf'}\r\n\r\n\"{src / 'top.dxf'}\"\r\n"
    listing.write_bytes(b"\xff\xfe" + text.encode("utf-16-le"))
    arc = tmp_path / "listed.cadz"
    args = ["pack", "--files-from", str(listing), str(src / "x" / "*.dxf"), str(arc), "--archive"]
    assert cz.main(args) == 0
    assert sorted(e[0] for e in cz.list_archive(str(arc))) == ["top.dxf", "x/part.dxf", "y/part.dxf"]


def test_archive_errors_leave_nothing_behind(tmp_path, src, capsys):
    arc = tmp_path / "bad.cadz"
    assert cz.main(["pack", str(src / "top.dxf"), str(src / "missing.dxf"), str(arc), "--archive"]) == 1
    assert not arc.exists()
    assert "No archive was written" in capsys.readouterr().err
    with pytest.raises(SystemExit):  # the output must be a file
        cz.main(["pack", str(src / "top.dxf"), str(src), "--archive"])
    with pytest.raises(SystemExit):
        cz.main(["unpack", str(src / "top.dxf"), str(arc), "--archive"])


def test_batch_unpack_expands_archives_into_sub_folders(tmp_path, src):
    packed = tmp_path / "packed"
    cz.main(["pack", str(src / "top.dxf"), str(packed / "top.cadz")])
    cz.main(["pack", str(src), str(packed / "all.cadz"), "--archive", "-r"])
    assert cz.main(["unpack", str(packed), str(tmp_path / "out")]) == 0
    assert tree(tmp_path / "out") == ["all/top.dxf", "all/x/part.dxf", "all/y/part.dxf", "top.dxf"]


def test_flat_and_only_need_an_archive(tmp_path, src):
    single = tmp_path / "top.cadz"
    cz.main(["pack", str(src / "top.dxf"), str(single)])
    with pytest.raises(SystemExit):
        cz.main(["unpack", str(single), str(tmp_path / "o.dxf"), "--flat"])
    assert cz.main(["list", str(single)]) == 0
