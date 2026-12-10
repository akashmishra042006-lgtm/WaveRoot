"""Build and run the PicoRV32 cocotb benchmark, clean or with one injected bug.

    uv run --no-project --with cocotb==1.9.2 python benchmarks/picorv32/run.py [--bug NAME | --patch FILE] [--out DIR]

The vendored core is copied, the bug's patch (if any) is applied to the copy,
and Verilator builds it with the flags the Phase 2 plan names (assertions on,
FST tracing with structs, unknowns initialised to random rather than zero).
The testbench is the same for every variant. Prints one JSON summary line and
exits 0 when every test passed, 1 when a test failed, 2 on a build or tool error.

cocotb 1.9 is used because cocotb 2.x requires Verilator 5.036 or newer and CI
has 5.020 (see docs/plan_p2_part3.md).

``--waveroot`` (run inside the project: ``uv run --with cocotb==1.9.2 python
benchmarks/picorv32/run.py --waveroot``) also captures WaveRoot evidence:
1. Failures are captured with ``watch_runner``, and the testbench's monitor
   evidence is enabled (``WAVEROOT_MONITOR=1``; see tb/test_picorv32.py).
2. After the simulator exits, the trace layout is detected, refusing an
   ambiguous one exactly as localize.py does.
3. Each monitor envelope gets its ``monitor_context`` sidecar (spec §17.5) with
   declared hints and paths, plus the layout's unnamed-root mapping when it has
   one, so ``explain --anchor`` replays it with no flag.

The summary lists the captures, which ``waveroot explain --anchor`` explains.
Without the flag nothing about the run changes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
# The cocotb handle paths the monitor samples (declared, never read from evidence).
SIGNAL_HINT, CLOCK_HINT = "picorv32_axi.mem_axi_wdata", "picorv32_axi.clk"
RTL = HERE / "rtl" / "picorv32.v"
TOP = "picorv32_axi"
EXPECTED_TESTS = {"test_compare", "test_memory"}
BUILD_ARGS = ["--assert", "--trace-fst", "--trace-structs", "--x-assign", "unique", "--x-initial", "unique",
              "-Wno-fatal", "-Wno-lint", "-Wno-style"]


def bugs() -> list[str]:
    return sorted(p.stem for p in (HERE / "patches").glob("*.patch"))


def prepare(bug: str | None, work: Path, patch_file: Path | None = None) -> Path:
    """A copy of the core with ``bug``'s patch, or an external ``patch_file``,
    applied; returns the RTL path. ``patch_file`` is for sealed held-out bugs
    (#88), which never live in ``patches/``."""
    if bug is not None and patch_file is not None:
        raise SystemExit("give a named bug or a patch file, not both")
    if work.exists():
        shutil.rmtree(work)
    (work / "rtl").mkdir(parents=True)
    shutil.copy2(RTL, work / "rtl" / "picorv32.v")
    if bug is not None:
        patch = HERE / "patches" / f"{bug}.patch"
        if not patch.is_file():
            raise SystemExit(f"unknown bug {bug!r}; known: {', '.join(bugs())}")
        # Outside a repository, git apply ignores .gitattributes (eol=lf) and
        # follows core.autocrlf, which Git for Windows sets to true system-wide.
        # That would write CRLF and change the source hashes the reports carry.
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", str(patch)],
                       cwd=work, check=True)
    if patch_file is not None:
        if not patch_file.is_file():
            raise SystemExit(f"patch file {patch_file} does not exist")
        # core.autocrlf=false for the same reason as above (see #106).
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn",
                        str(patch_file.resolve())], cwd=work, check=True)
    return work / "rtl" / "picorv32.v"


def results(xml_path: Path, details: Path) -> dict[str, dict[str, object]]:
    """Status per test from cocotb's results.xml, with the assertion text and
    simulation time (ps) from the testbench's own per-test record when present."""
    out: dict[str, dict[str, object]] = {}
    for case in ET.parse(xml_path).getroot().iter("testcase"):
        name = case.get("name", "?")
        failure = case.find("failure")
        if failure is None:
            failure = case.find("error")
        status = "fail" if failure is not None else "skipped" if case.find("skipped") is not None else "pass"
        entry: dict[str, object] = {"status": status, "message": None}
        detail = details / f"{name.removeprefix('test_')}.json"
        if detail.is_file():
            data = json.loads(detail.read_text())
            entry.update(message=data["message"], sim_time_ps=data["sim_time_ps"])
            entry["failure_edge_ps"] = data.get("failure_edge_ps")
        elif failure is not None:
            entry["message"] = (failure.get("message") or failure.text or "").strip()[:500]
        out[name] = entry
    return out


def clear_run_evidence(work: Path) -> None:
    """Remove only generated evidence before a new invocation can produce it."""
    for name in ("results.xml", "dump.fst", "dump.vcd", "named.vcd", "failures"):
        path = work / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


def lz4_build_args() -> list[str]:
    """macOS only: point Verilator's FST writer at Homebrew's lz4.

    Verilator 5.054's FST writer includes ``<lz4.h>``, which Apple's toolchain
    does not search for under Homebrew. Linux (including CI) finds lz4 in system
    paths, so no flags are added there and the build is unchanged.
    """
    if sys.platform != "darwin":
        return []
    prefixes: list[Path] = []
    try:
        found = subprocess.run(["brew", "--prefix", "lz4"], capture_output=True, text=True, check=False, timeout=30)
        if found.returncode == 0 and found.stdout.strip():
            prefixes.append(Path(found.stdout.strip()))
    except (OSError, subprocess.SubprocessError):
        pass
    prefixes += [Path("/opt/homebrew/opt/lz4"), Path("/usr/local/opt/lz4")]
    for prefix in prefixes:
        if (prefix / "include" / "lz4.h").is_file():
            return ["-CFLAGS", f"-I{prefix / 'include'}", "-LDFLAGS", f"-L{prefix / 'lib'} -llz4"]
    return []  # Leave the build to report the missing header itself.


def write_monitor_contexts(anchors: Path, trace: Path) -> dict[str, object]:
    """Give each monitor envelope its context sidecar; report what was written."""
    sys.path.insert(0, str(REPO))
    from src.contracts import MonitorFailureEvidence, SamplingPhase
    from src.hooks.cocotb_plugin.capture import read_evidence
    from src.hooks.monitor_resolver import MonitorContext
    from src.hooks.monitor_transport import write_monitor_context
    from src.waveform.fst import load_trace

    sys.path.insert(0, str(HERE))
    from localize import UNNAMED_ROOT, trace_scope

    captures = sorted(anchors.glob("*.json"))
    report: dict[str, object] = {"anchors": [str(p) for p in captures], "monitor_contexts": []}
    monitors = [p for p in captures if isinstance(read_evidence(p), MonitorFailureEvidence)]
    if not monitors:
        return report
    scope = trace_scope(load_trace(trace, unnamed_root=UNNAMED_ROOT))
    root = UNNAMED_ROOT if scope.startswith(f"{UNNAMED_ROOT}.") else None
    report.update(trace_scope=scope, unnamed_root=root)
    for path in monitors:
        evidence = read_evidence(path)
        assert isinstance(evidence, MonitorFailureEvidence)
        context = MonitorContext(
            test_name=evidence.failure.test_name, signal_hint=SIGNAL_HINT, signal_path=f"{scope}.mem_axi_wdata",
            clock_hint=CLOCK_HINT, clock_path=f"{scope}.clk", reset_path=f"{scope}.resetn", reset_active="0",
            sample_phase=SamplingPhase.SETTLED, edge_phase=SamplingPhase.BEFORE,
            unnamed_root=root,  # recorded, so replay needs no --unnamed-root (spec §17.5 item 9)
        )
        write_monitor_context(path, context)
        report["monitor_contexts"].append(str(path))  # type: ignore[union-attr]
    return report


def main(argv: list[str] | None = None) -> int:
    """Exit 0 pass, 1 a test failed, 2 anything else. Exit 1 must only ever mean
    a test failed (the #88 picker reads it as "detected"), so an unexpected
    exception, e.g. cocotb not installed, is reported as an error with exit 2
    instead of Python's own exit 1 for an uncaught traceback."""
    try:
        return _main(argv)
    except Exception as exc:  # noqa: BLE001 - every unexpected failure is a tool error
        print(json.dumps({"status": "error", "message": f"{type(exc).__name__}: {exc}"[:500]}))
        return 2


def _main(argv: list[str] | None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    which = ap.add_mutually_exclusive_group()
    which.add_argument("--bug", choices=bugs(), default=None, help="inject one bug (default: the clean core)")
    which.add_argument("--patch", type=Path, default=None, metavar="FILE",
                       help="inject an external patch instead, e.g. a sealed held-out bug (#88)")
    ap.add_argument("--out", type=Path, default=HERE / "build", help="build and results directory")
    ap.add_argument("--waveroot", action="store_true",
                    help="capture WaveRoot failure evidence (run inside the project; see the module docstring)")
    args = ap.parse_args(argv)
    if args.patch is not None and not args.patch.is_file():
        print(json.dumps({"variant": "patch", "status": "error", "message": f"patch file {args.patch} does not exist"}))
        return 2

    variant = (args.bug or "clean") if args.patch is None else \
        "patch-" + hashlib.sha256(args.patch.read_bytes()).hexdigest()[:12]
    work = (args.out / variant).resolve()
    clear_run_evidence(work)
    try:
        rtl = prepare(args.bug, work / "src", args.patch)
    except (SystemExit, subprocess.CalledProcessError) as exc:
        # Exit 2, never an uncaught traceback's exit 1: 1 means "a test failed".
        print(json.dumps({"variant": variant, "status": "error", "message": f"cannot prepare the core: {exc}"[:500]}))
        return 2

    from cocotb.runner import get_runner  # imported here so --help and prepare work without cocotb

    # The runner passes its own sys.path to the simulator's Python.
    sys.path.insert(0, str(HERE / "tb"))
    runner = get_runner("verilator")
    summary: dict[str, object] = {
        "variant": variant,
        "rtl_sha256": hashlib.sha256(rtl.read_bytes()).hexdigest(),
        "top": TOP,
    }
    test = runner.test
    runs: list = []
    extra_env: dict[str, str] = {}
    if args.waveroot:
        sys.path.insert(0, str(REPO))
        from src.hooks.cocotb_plugin.lifecycle import watch_runner

        test = watch_runner(runner.test, root=work / ".waveroot", runs=runs)
        extra_env = {"WAVEROOT_MONITOR": "1", "WAVEROOT_WAVEFORM": str(work / "dump.fst")}
    try:
        runner.build(verilog_sources=[rtl], hdl_toplevel=TOP, build_args=BUILD_ARGS + lz4_build_args(),
                     build_dir=work / "sim_build", always=True, waves=True)
        # The simulator runs in the variant's own directory, so its dump.fst lands
        # there (never in the source tree, never shared between variants).
        xml_path = test(hdl_toplevel=TOP, test_module="test_picorv32", test_dir=work,
                        build_dir=work / "sim_build", waves=True,
                        results_xml=str(work / "results.xml"), **({"extra_env": extra_env} if extra_env else {}))
    except (SystemExit, subprocess.CalledProcessError, RuntimeError) as exc:
        summary.update(status="error", message=str(exc)[:500])
        print(json.dumps(summary))
        return 2
    try:
        tests = results(Path(xml_path), work / "failures")
    except (OSError, ValueError, KeyError, ET.ParseError) as exc:
        summary.update(status="error", message=f"cannot read current-run results: {exc}")
        print(json.dumps(summary))
        return 2
    waves = sorted(str(p) for p in work.glob("*.fst"))
    summary.update(tests=tests, waves=waves)
    if args.waveroot:
        if len(runs) != 1 or not runs[0].completed:
            summary.update(status="error", message="WaveRoot capture did not complete")
            print(json.dumps(summary))
            return 2
        summary["waveroot"] = write_monitor_contexts(runs[0].anchors, work / "dump.fst")
    if set(tests) != EXPECTED_TESTS or any(t["status"] == "skipped" for t in tests.values()):
        # A run where the tests did not execute (import error, crash) is never a pass or a fail.
        summary.update(status="error", message=f"expected executed tests {sorted(EXPECTED_TESTS)}, results have {tests}")
        print(json.dumps(summary))
        return 2
    summary["status"] = "pass" if all(t["status"] == "pass" for t in tests.values()) else "fail"
    print(json.dumps(summary))
    return 0 if summary["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
