"""Capture unit tests and real simulator lifecycle tests; no causal E2E claim."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from src.contracts import AnchorSource, RawFailureEvent, UnsupportedPrecisionError
from src.hooks.cocotb_plugin import capture, lifecycle, waveroot_capture


class Handle:
    def __init__(self, path: str, value: str = "10XZ"):
        self._path = path
        self.value = value


@pytest.fixture
def fake_sim(monkeypatch, tmp_path):
    monkeypatch.setenv("WAVEROOT_ANCHOR_DIR", str(tmp_path / "anchors"))
    cocotb = ModuleType("cocotb")
    cocotb.is_simulation = True
    cocotb.SIM_NAME = "test-simulator"
    handle = ModuleType("cocotb.handle")
    handle.SimHandleBase = Handle
    simulator = ModuleType("cocotb.simulator")
    simulator.get_precision = lambda: -12
    simtime = ModuleType("cocotb.simtime")
    simtime.get_sim_time = lambda *, unit: 2**70 + 1
    for name, module in [
        ("cocotb", cocotb),
        ("cocotb.handle", handle),
        ("cocotb.simulator", simulator),
        ("cocotb.simtime", simtime),
    ]:
        monkeypatch.setitem(sys.modules, name, module)
    return cocotb, simulator, simtime


def test_exact_time_and_fractional_rejection(fake_sim):
    _, simulator, simtime = fake_sim
    assert capture.simulation_time_ps() == 2**70 + 1
    simulator.get_precision = lambda: -15
    with pytest.raises(UnsupportedPrecisionError):
        capture.simulation_time_ps()
    simtime.get_sim_time = lambda *, unit: 55000
    assert capture.simulation_time_ps() == 55
    simulator.get_precision = lambda: -9
    assert capture.simulation_time_ps() == 55000000


def test_19_time_fallback(fake_sim, monkeypatch):
    monkeypatch.setitem(sys.modules, "cocotb.simtime", None)
    utils = ModuleType("cocotb.utils")
    utils.get_sim_time = lambda *, units: 123
    monkeypatch.setitem(sys.modules, "cocotb.utils", utils)
    assert capture.simulation_time_ps() == 123


def test_parent_mock_top_is_not_simulator(fake_sim):
    cocotb, _, _ = fake_sim
    cocotb.is_simulation = False
    cocotb.top = Handle("dut")
    assert not capture.in_simulator()


def test_assertion_inspection_preserves_xz(fake_sim):
    signal = Handle("dut.gen[2].q")
    expected = 5
    try:
        assert signal.value == expected
    except AssertionError as exc:
        hints, expected_val, actual = capture.inspect_failure(exc.__traceback__)
    assert hints == ["dut.gen[2].q"]
    assert expected_val == "5"
    assert actual == "10XZ"


def test_capture_atomic_deterministic_and_safe_name(fake_sim, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    wave = tmp_path / "dump.fst"
    wave.write_bytes(b"not read by capture")
    monkeypatch.setenv("WAVEROOT_ANCHOR_DIR", str(tmp_path / "anchors"))
    error = AssertionError("broken")
    path = capture.capture_failure(error, "../../test[x]")
    first = path.read_bytes()
    assert capture.capture_failure(error, "../../test[x]").read_bytes() == first
    assert path.parent == tmp_path / "anchors"
    assert not list(path.parent.glob(".capture-*"))
    event = RawFailureEvent.model_validate_json(first)
    assert event.sim_time_ps == 2**70 + 1
    assert event.rtl_file is None and event.rtl_line is None
    assert event.waveform_path == str(wave)


def test_wave_selection_rejects_stale_and_ambiguous(tmp_path):
    first = tmp_path / "dump.fst"
    first.touch()
    os.utime(first, ns=(1, 1))
    assert capture.find_waveform(tmp_path, time.time_ns()) == ""
    first.touch()
    second = tmp_path / "dump.vcd"
    second.touch()
    assert capture.find_waveform(tmp_path) == ""
    assert capture.find_waveform(tmp_path, explicit="dump.fst") == str(first)


def test_decorator_never_swallows_failure(monkeypatch, caplog):
    def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr("src.hooks.cocotb_plugin.capture_failure", broken)
    original = AssertionError("keep me")

    @waveroot_capture
    async def fails():
        raise original

    with pytest.raises(AssertionError) as exc:
        asyncio.run(fails())
    assert "disk full" in caplog.text
    assert exc.value is original


def test_dispatch_requires_exit_and_parent(fake_sim, tmp_path):
    run = lifecycle.Run(tmp_path, 0)
    with pytest.raises(RuntimeError):
        lifecycle.dispatch(run)
    run.completed = True
    with pytest.raises(RuntimeError):
        lifecycle.dispatch(run)


def test_junit_never_uses_duration_as_failure_time(tmp_path):
    run = lifecycle.Run(tmp_path / "anchors", 0, completed=True)
    xml = tmp_path / "results.xml"
    xml.write_text(
        '<testsuite><testcase classname="tb" name="fails" time="0.5" sim_time_ns="500"><failure message="bad">trace</failure></testcase><testcase name="passes"/></testsuite>'
    )
    lifecycle.junit_fallback(xml, run, "", "icarus")
    paths = list(run.anchors.glob("*.json"))
    assert len(paths) == 1
    event = RawFailureEvent.model_validate_json(paths[0].read_text())
    assert event.sim_time_ps is None and event.dut_signal_hints == []
    lifecycle.junit_fallback(xml, run, "", "icarus")
    assert len(list(run.anchors.glob("*.json"))) == 1


def test_runner_isolates_runs_and_retains_original_error(tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, "in_simulator", lambda: False)
    runs = []
    original = RuntimeError("simulation failed")

    def test(*, test_module, extra_env=None):
        assert not runs[-1].completed
        assert extra_env["WAVEROOT_ENABLED"] == "1"
        assert test_module.startswith("src.hooks.cocotb_plugin.bootstrap,")
        raise original

    wrapped = lifecycle.watch_runner(test, root=tmp_path, runs=runs)
    for _ in range(2):
        with pytest.raises(RuntimeError) as exc:
            wrapped(test_module="test_tb")
        assert exc.value is original
        assert runs[-1].completed
    assert runs[0].anchors != runs[1].anchors


@pytest.mark.integration
@pytest.mark.parametrize("sim", ["icarus", "verilator"])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_real_classic_capture_after_exit(tmp_path, sim, native, legacy):
    interpreter = (
        os.environ.get("WAVEROOT_COCOTB19_PYTHON") if legacy else sys.executable
    )
    if legacy and (not interpreter or native):
        pytest.skip(
            "cocotb 1.9 needs WAVEROOT_COCOTB19_PYTHON and supports classic runners only"
        )
    pytest.importorskip("cocotb_tools.runner")
    if not shutil.which("iverilog" if sim == "icarus" else "verilator"):
        pytest.skip(f"{sim} unavailable")
    (tmp_path / "dut.sv").write_text(
        "`timescale 1ns/1ps\nmodule dut(output logic [3:0] q); initial q=3; endmodule\n"
    )
    (tmp_path / "tb.py").write_text(
        'import cocotb\nfrom cocotb.triggers import Timer\n@cocotb.test()\nasync def fails(dut):\n    await Timer(7, unit="ns")\n    assert dut.q.value == 4\n'
    )
    if legacy:
        tb = tmp_path / "tb.py"
        tb.write_text(tb.read_text().replace('unit="ns"', 'units="ns"'))
    tb = tmp_path / "tb.py"
    clock_import = (
        "from cocotb.utils import get_sim_time"
        if legacy
        else "from cocotb.simtime import get_sim_time"
    )
    clock_call = 'get_sim_time(units="step")' if legacy else 'get_sim_time(unit="step")'
    tb.write_text(
        "from pathlib import Path\n"
        + clock_import
        + "\n"
        + tb.read_text().replace(
            "    assert dut.q.value == 4",
            f'    Path(__file__).with_name("observed_time").write_text(str({clock_call}))\n    assert dut.q.value == 4',
        )
    )
    with tb.open("a") as stream:
        stream.write(
            "\n@cocotb.test(expect_fail=True)\nasync def expected_failure(dut):\n    assert dut.q.value == 4\n"
        )
    build_args = ["--trace-fst"] if sim == "verilator" else []
    if sim == "verilator" and Path("/opt/homebrew/opt/lz4").exists():
        build_args += [
            "-CFLAGS",
            "-I/opt/homebrew/opt/lz4/include",
            "-LDFLAGS",
            "-L/opt/homebrew/opt/lz4/lib -llz4",
        ]
    (tmp_path / "test_runner.py").write_text(f"""from pathlib import Path
from {"cocotb.runner" if legacy else "cocotb_tools.runner"} import get_runner
import pytest

{"@pytest.mark.cocotb_runner" if native else ""}
def test_run():
    runner = get_runner({sim!r})
    runner.build(sources=[Path(__file__).with_name("dut.sv")], hdl_toplevel="dut", build_dir="sim_build", waves=True, build_args={build_args!r})
    runner.test(hdl_toplevel="dut", test_module="tb", waves=True, test_args={["--trace-file", "dump.fst"] if sim == "verilator" else []!r})
""")
    # Substitute only the downstream CLI: real capture/runner/teardown execute.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    cli = bindir / "waveroot"
    cli.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
p=Path(sys.argv[sys.argv.index('--anchor')+1])
e=json.loads(p.read_text())
assert Path(e['waveform_path']).stat().st_size > 0
Path({str(tmp_path / "dispatched.json")!r}).write_text(json.dumps(e))
""")
    cli.chmod(0o755)
    env = dict(
        os.environ,
        PATH=str(bindir) + os.pathsep + os.environ["PATH"],
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    plugins = ["-p", "cocotb_tools._pytest.plugin"] if native else []
    result = subprocess.run(
        [
            interpreter,
            "-m",
            "pytest",
            "-p",
            "src.hooks.cocotb_plugin.plugin",
            *plugins,
            "--waveroot",
            "-s",
            "test_runner.py",
        ],
        cwd=tmp_path,
        check=False,
        env=env,
        text=True,
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    paths = list((tmp_path / ".waveroot").rglob("anchors/*.json"))
    assert len(paths) == 1, result.stdout + result.stderr
    event = RawFailureEvent.model_validate_json(paths[0].read_text())
    assert event.sim_time_ps == int((tmp_path / "observed_time").read_text()), (
        result.stdout + result.stderr
    )
    assert "dut.q" in event.dut_signal_hints
    assert event.expected_val == "4" and event.actual_val == "0011"
    assert (tmp_path / "dispatched.json").exists(), result.stdout + result.stderr
    # Decode actual FST blocks after the simulator has exited.
    pywellen = pytest.importorskip("pywellen")
    wave = pywellen.Waveform(event.waveform_path)
    changes = []
    wave.stream_changes(lambda *args: changes.append(args), list(wave.all_vars()))
    assert changes


@pytest.mark.parametrize("callback", ["_record_test_failed", "_log_test_failed"])
def test_bootstrap_version_callbacks(fake_sim, monkeypatch, callback):
    import importlib

    calls = []

    class Manager:
        _test = SimpleNamespace(fullname="tb.fails")

    def original(self, result, test=None):
        calls.append(result)

    setattr(Manager, callback, original)
    regression = ModuleType("cocotb.regression")
    regression.RegressionManager = Manager
    monkeypatch.setitem(sys.modules, "cocotb.regression", regression)
    monkeypatch.setenv("WAVEROOT_ENABLED", "1")
    bootstrap = importlib.import_module("src.hooks.cocotb_plugin.bootstrap")
    captured = []
    monkeypatch.setattr(
        bootstrap, "write_event", lambda event, path: captured.append(event.test_name)
    )
    bootstrap.install()
    # Installation is idempotent; two callbacks must not be stacked.
    bootstrap.install()
    error = AssertionError("failed")
    getattr(Manager(), callback)(
        result=error, test=SimpleNamespace(fullname="tb.fails")
    )
    assert calls == [error]
    assert captured == ["tb.fails"]


def test_dispatch_is_once_and_preserves_cli_failure(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(lifecycle, "in_simulator", lambda: False)
    waveform = tmp_path / "dump.fst"
    waveform.write_bytes(b"fixture")
    run = lifecycle.Run(tmp_path / "anchors", 0, completed=True)
    capture.write_event(
        RawFailureEvent(
            source=AnchorSource.COCOTB_HOOK,
            test_name="fails",
            simulator="fake",
            waveform_path=str(waveform),
            raw_message="failure",
        ),
        run.anchors,
    )
    calls = []

    def invoke(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 2, "", "explain unavailable")

    monkeypatch.setattr(lifecycle.subprocess, "run", invoke)
    lifecycle.dispatch(run, "rtl with spaces/")
    assert "explain unavailable" in caplog.text
    lifecycle.dispatch(run)
    assert len(calls) == 1
    assert calls[0][-2:] == ["--rtl", "rtl with spaces/"]


def test_junit_stale_file_not_analyzed(tmp_path):
    xml = tmp_path / "results.xml"
    xml.write_text(
        '<testsuite><testcase name="stale"><failure/></testcase></testsuite>'
    )
    os.utime(xml, ns=(1, 1))
    run = lifecycle.Run(tmp_path / "anchors", time.time_ns(), completed=True)
    lifecycle.junit_fallback(xml, run, "old.fst", "icarus")
    assert not run.anchors.exists()


def test_repeated_runner_keeps_each_waveform(tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, "in_simulator", lambda: False)
    runs = []

    class Runner:
        build_dir = tmp_path
        test_dir = tmp_path

        def test(self, *, test_module, extra_env=None, test_args=()):
            wave = tmp_path / "dump.fst"
            wave.write_text(str(len(runs)))
            capture.write_event(
                RawFailureEvent(
                    source=AnchorSource.COCOTB_HOOK,
                    test_name="tb.fails",
                    simulator="fake",
                    waveform_path=str(wave),
                    raw_message="failed",
                ),
                Path(extra_env["WAVEROOT_ANCHOR_DIR"]),
            )

    runner = Runner()
    wrapped = lifecycle.watch_runner(
        runner.test, root=tmp_path / ".waveroot", runs=runs
    )
    wrapped(test_module="tb")
    wrapped(test_module="tb")
    for index, run in enumerate(runs, 1):
        event = RawFailureEvent.model_validate_json(
            next(run.anchors.glob("*.json")).read_text()
        )
        assert Path(event.waveform_path).read_text() == str(index)
        assert Path(event.waveform_path).is_relative_to(run.anchors.parent)
    # The state folder keeps itself out of the user's git repository.
    from src.private_output import STATE_GITIGNORE

    assert (tmp_path / ".waveroot" / ".gitignore").read_text() == STATE_GITIGNORE


def test_run_start_uses_the_filesystem_clock(tmp_path, monkeypatch):
    # Linux may stamp a new file slightly before an earlier time.time_ns().
    # Exaggerate that lag: a dump written during the run is still current,
    # and one written before it is still stale.
    monkeypatch.setattr(lifecycle, "in_simulator", lambda: False)
    real = time.time_ns
    monkeypatch.setattr(time, "time_ns", lambda: real() + 10**9)
    stale = tmp_path / "stale.vcd"
    stale.touch()
    os.utime(stale, ns=(real() - 10**9,) * 2)
    runs = []

    class Runner:
        build_dir = tmp_path
        test_dir = tmp_path

        def test(self, *, test_module, extra_env=None, test_args=()):
            (tmp_path / "dump.fst").write_text("current")
            capture.write_event(
                RawFailureEvent(
                    source=AnchorSource.COCOTB_HOOK,
                    test_name="tb.fails",
                    simulator="fake",
                    waveform_path="",
                    raw_message="failed",
                ),
                Path(extra_env["WAVEROOT_ANCHOR_DIR"]),
            )

    lifecycle.watch_runner(Runner().test, root=tmp_path / ".waveroot", runs=runs)(
        test_module="tb"
    )
    event = RawFailureEvent.model_validate_json(
        next(runs[0].anchors.glob("*.json")).read_text()
    )
    assert Path(event.waveform_path).is_relative_to(runs[0].anchors.parent)
    assert Path(event.waveform_path).read_text() == "current"


def test_runner_propagates_custom_wave_path(tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, "in_simulator", lambda: False)
    runs = []

    class Runner:
        build_dir = tmp_path
        test_dir = tmp_path

        def test(self, *, test_module, extra_env=None, plusargs=()):
            assert extra_env["WAVEROOT_WAVEFORM"] == str(tmp_path / "custom.fst")

    wrapped = lifecycle.watch_runner(Runner().test, root=tmp_path, runs=runs)
    wrapped(test_module="tb", plusargs=["+dumpfile_path=custom.fst"])


def test_capture_unknown_time_is_not_rounded(fake_sim, tmp_path, monkeypatch):
    _, simulator, _ = fake_sim
    simulator.get_precision = lambda: -15
    monkeypatch.chdir(tmp_path)
    path = capture.capture_failure(AssertionError("fractional"), "tb.fractional")
    event = RawFailureEvent.model_validate_json(path.read_text())
    assert event.sim_time_ps is None
    assert "sub-picosecond" in event.raw_message


def test_plain_pytest_failures_are_not_simulator_events(tmp_path):
    (tmp_path / "test_plain.py").write_text("def test_plain():\n    assert False\n")
    env = dict(
        os.environ,
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "src.hooks.cocotb_plugin.plugin",
            "--waveroot",
            "test_plain.py",
        ],
        cwd=tmp_path,
        check=False,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert not (tmp_path / ".waveroot").exists()


def test_snapshot_failure_blocks_later_dispatch(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(lifecycle, "in_simulator", lambda: False)
    runs = []

    class Runner:
        build_dir = tmp_path
        test_dir = tmp_path

        def test(self, *, test_module, extra_env=None):
            wave = tmp_path / "dump.fst"
            wave.write_text("trace")
            capture.write_event(
                RawFailureEvent(
                    source=AnchorSource.COCOTB_HOOK,
                    test_name="tb.fails",
                    simulator="fake",
                    waveform_path=str(wave),
                    raw_message="failed",
                ),
                Path(extra_env["WAVEROOT_ANCHOR_DIR"]),
            )

    def cannot_copy(*args):
        raise OSError("disk full")

    monkeypatch.setattr(lifecycle.shutil, "copy2", cannot_copy)
    wrapped = lifecycle.watch_runner(
        Runner().test, root=tmp_path / ".waveroot", runs=runs
    )
    wrapped(test_module="tb")
    assert "disk full" in caplog.text
    assert runs[0].completed and not runs[0].ready
    with pytest.raises(RuntimeError):
        lifecycle.dispatch(runs[0])
