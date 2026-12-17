"""The external DWG converter is watched: memory limit, time limit, clean-up."""

import os
import subprocess
import sys
import time

import pytest

import cad_compress as cz

HOG = "import time; x = bytearray(300 * 1024 * 1024); open(r'{flag}', 'w').close(); time.sleep(120)"
SLEEP = "import time; time.sleep(120)"
# In a virtual environment on Windows sys.executable is a launcher that starts
# the real interpreter as a child; measure and stop the real one.
PYTHON = getattr(sys, "_base_executable", None) or sys.executable


@pytest.fixture
def spawned(monkeypatch):
    """Record the processes started by _run_converter."""
    started = []
    real = subprocess.Popen

    def popen(*args, **kwargs):
        proc = real(*args, **kwargs)
        started.append(proc)
        return proc

    monkeypatch.setattr(cz.subprocess, "Popen", popen)
    monkeypatch.delenv("CADZ_MAX_MEMORY_MB", raising=False)
    monkeypatch.delenv("CADZ_TIMEOUT", raising=False)
    return started


def test_successful_run_and_failure_exit_code(spawned):
    cz._run_converter([PYTHON, "-c", "pass"], "testing")
    with pytest.raises(cz.ConverterError, match="exit code 3"):
        cz._run_converter([PYTHON, "-c", "import sys; sys.exit(3)"], "testing")


def test_runaway_memory_is_stopped(spawned, tmp_path, monkeypatch):
    monkeypatch.setattr(cz, "CONVERTER_MEMORY_LIMIT_MB", 150)
    monkeypatch.setattr(cz, "CONVERTER_TIMEOUT_S", 60)
    flag = tmp_path / "allocated"
    probe = subprocess.Popen([PYTHON, "-c", SLEEP])
    try:
        if not cz._process_memory(probe):
            pytest.skip("process memory cannot be measured on this platform")
    finally:
        probe.kill()
        probe.wait()

    start = time.monotonic()
    with pytest.raises(cz.ConverterError, match="more than 150 MB of memory"):
        cz._run_converter([PYTHON, "-c", HOG.format(flag=flag)], "testing")
    assert time.monotonic() - start < 30
    assert spawned[-1].poll() is not None  # the process is gone


def test_timeout_is_enforced(spawned, monkeypatch):
    monkeypatch.setattr(cz, "CONVERTER_TIMEOUT_S", 1)
    start = time.monotonic()
    with pytest.raises(cz.ConverterError, match="did not finish within 1 s"):
        cz._run_converter([PYTHON, "-c", SLEEP], "testing")
    assert time.monotonic() - start < 20
    assert spawned[-1].poll() is not None


def test_limits_from_environment_and_disabling(spawned, monkeypatch):
    monkeypatch.setenv("CADZ_TIMEOUT", "1")
    with pytest.raises(cz.ConverterError, match="within 1 s"):
        cz._run_converter([PYTHON, "-c", SLEEP], "testing")
    monkeypatch.setenv("CADZ_TIMEOUT", "0")  # 0 = no limit
    monkeypatch.setenv("CADZ_MAX_MEMORY_MB", "0")
    cz._run_converter([PYTHON, "-c", "import time; time.sleep(1.5)"], "testing")


def test_interrupt_does_not_leave_the_converter_running(spawned, monkeypatch):
    def interrupted(proc):
        raise KeyboardInterrupt

    monkeypatch.setattr(cz, "_process_memory", interrupted)
    with pytest.raises(KeyboardInterrupt):
        cz._run_converter([PYTHON, "-c", SLEEP], "testing")
    assert spawned[-1].poll() is not None


def test_cli_options_set_the_limits(tmp_path, make_drawing, monkeypatch):
    monkeypatch.setattr(cz, "CONVERTER_MEMORY_LIMIT_MB", cz.CONVERTER_MEMORY_LIMIT_MB)
    monkeypatch.setattr(cz, "CONVERTER_TIMEOUT_S", cz.CONVERTER_TIMEOUT_S)
    source = make_drawing("a.dxf", 1)
    args = ["pack", str(source), str(tmp_path / "a.cadz"), "--max-memory", "512", "--timeout", "30"]
    assert cz.main(args) == 0
    assert (cz.CONVERTER_MEMORY_LIMIT_MB, cz.CONVERTER_TIMEOUT_S) == (512, 30)
    with pytest.raises(SystemExit):
        cz.main(["pack", str(source), str(tmp_path / "b.cadz"), "--timeout", "-1"])


def test_stopped_converter_fails_the_drawing_but_not_the_batch(tmp_path, make_drawing, monkeypatch, capsys):
    """A DWG whose conversion is stopped is reported; the other inputs are still packed."""
    make_drawing("in/good.dxf", 2)
    (tmp_path / "in" / "bad.dwg").write_bytes(b"AC1032" + bytes(100))

    def runaway(dwg_path, tmp_dir):
        raise cz.ConverterError("DWG converter stopped while reading bad.dwg: it used more than 1 MB of memory.")

    monkeypatch.setattr(cz, "dwg_to_temp_dxf", runaway)
    assert cz.main(["pack", str(tmp_path / "in"), str(tmp_path / "out")]) == 1
    captured = capsys.readouterr()
    assert "1/2 succeeded" in captured.out
    assert "bad.dwg" in captured.err and "memory" in captured.err
    assert os.listdir(tmp_path / "out") == ["good.cadz"]


def test_single_file_reports_a_stopped_converter_without_a_traceback(tmp_path, monkeypatch, capsys):
    source = tmp_path / "bad.dwg"
    source.write_bytes(b"AC1032" + bytes(100))

    def runaway(dwg_path, tmp_dir):
        raise cz.ConverterError("DWG converter stopped while reading bad.dwg: it used more than 1 MB of memory.")

    monkeypatch.setattr(cz, "dwg_to_temp_dxf", runaway)
    assert cz.main(["pack", str(source), str(tmp_path / "bad.cadz")]) == 1
    assert "[ERR] DWG converter stopped" in capsys.readouterr().err
    assert not (tmp_path / "bad.cadz").exists()
