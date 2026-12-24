"""Build and run the double-precision adder cocotb benchmark, clean or patched.

    uv run --no-project --with cocotb==1.9.2 python benchmarks/fpu_adder/run.py [--patch FILE] [--out DIR]

The vendored adder is copied, the patch (if any) is applied to the copy, and
Verilator builds it with the same flags as PicoRV32's runner: assertions on,
FST tracing, unknowns initialised to random rather than zero. The upstream
file's 8 lint warnings are waived by name (UPSTREAM.md, "Lint"); ``-Wno-fatal``
keeps any other warning from a patched copy visible in the build log without
failing the build, as PicoRV32's runner does. The testbench is the same for
every variant.

Prints one JSON summary line and exits 0 when every test passed, 1 when a test
failed, and 2 on anything else (a patch that does not apply, a build or tool
error, cocotb missing, tests that did not run). Exit 1 means only "a test
failed": the #88 picker reads it as "detected".

``--patch`` is for sealed held-out bugs (#88), which never live in this
repository: ``select_sites.py --detect "... run.py --patch {patch} --out {work}"``.
The patch's paths are relative to the copy's root, e.g. ``rtl/double_adder.v``.

There is no ``--waveroot`` mode here yet: the held-out bugs are sealed, so
nothing runs WaveRoot on this design before the ranking change is frozen.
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
RTL = HERE / "rtl" / "double_adder.v"
TOP = "double_adder"
TEST_MODULE = "test_double_adder"
EXPECTED_TESTS = {"test_directed", "test_random"}
UPSTREAM_WARNINGS = ["-Wno-WIDTHEXPAND", "-Wno-WIDTHTRUNC", "-Wno-CASEINCOMPLETE"]
BUILD_ARGS = ["--assert", "--trace-fst", "--trace-structs", "--x-assign", "unique", "--x-initial", "unique",
              *UPSTREAM_WARNINGS, "-Wno-fatal"]


def prepare(work: Path, patch_file: Path | None = None) -> Path:
    """A copy of the adder with ``patch_file`` applied, if given; returns the RTL path."""
    if work.exists():
        shutil.rmtree(work)
    (work / "rtl").mkdir(parents=True)
    shutil.copy2(RTL, work / "rtl" / "double_adder.v")
    if patch_file is not None:
        if not patch_file.is_file():
            raise SystemExit(f"patch file {patch_file} does not exist")
        # core.autocrlf=false: outside a repository git apply would follow Git for
        # Windows' system-wide autocrlf=true and write CRLF (see #106).
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn",
                        str(patch_file.resolve())], cwd=work, check=True)
    return work / "rtl" / "double_adder.v"


def main(argv: list[str] | None = None) -> int:
    """Exit 0 pass, 1 a test failed, 2 anything else. An unexpected exception,
    e.g. cocotb not installed, is reported as an error with exit 2 instead of
    Python's own exit 1 for an uncaught traceback."""
    try:
        return _main(argv)
    except Exception as exc:  # noqa: BLE001 - every unexpected failure is a tool error
        print(json.dumps({"status": "error", "message": f"{type(exc).__name__}: {exc}"[:500]}))
        return 2


def _main(argv: list[str] | None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--patch", type=Path, default=None, metavar="FILE",
                    help="apply an external patch, e.g. a sealed held-out bug (#88); default: the clean adder")
    ap.add_argument("--out", type=Path, default=HERE / "build", help="build and results directory")
    args = ap.parse_args(argv)
    if args.patch is not None and not args.patch.is_file():
        print(json.dumps({"variant": "patch", "status": "error", "message": f"patch file {args.patch} does not exist"}))
        return 2

    # PicoRV32's runner already parses cocotb's results and clears old evidence.
    sys.path.insert(0, str(REPO))
    from benchmarks.picorv32.run import clear_run_evidence, lz4_build_args, results
    from benchmarks.fpu_adder.tb import operands

    variant = "clean" if args.patch is None else "patch-" + hashlib.sha256(args.patch.read_bytes()).hexdigest()[:12]
    work = (args.out / variant).resolve()
    clear_run_evidence(work)
    try:
        rtl = prepare(work / "src", args.patch)
    except (SystemExit, subprocess.CalledProcessError) as exc:
        # Exit 2, never an uncaught traceback's exit 1: 1 means "a test failed".
        print(json.dumps({"variant": variant, "status": "error", "message": f"cannot prepare the adder: {exc}"[:500]}))
        return 2

    from cocotb.runner import get_runner  # imported here so --help and prepare work without cocotb

    # The runner passes its own sys.path to the simulator's Python.
    sys.path.insert(0, str(HERE / "tb"))
    runner = get_runner("verilator")
    summary: dict[str, object] = {
        "variant": variant,
        "rtl_sha256": hashlib.sha256(rtl.read_bytes()).hexdigest(),
        "top": TOP,
        "operands": {"random_seed": operands.RANDOM_SEED, "random_ops": operands.RANDOM_OPS,
                     "max_random_gap": operands.MAX_RANDOM_GAP, "directed_ops": len(operands.DIRECTED)},
    }
    try:
        runner.build(verilog_sources=[rtl], hdl_toplevel=TOP, build_args=BUILD_ARGS + lz4_build_args(),
                     build_dir=work / "sim_build", always=True, waves=True)
        # The simulator runs in the variant's own directory, so its dump.fst lands
        # there (never in the source tree, never shared between variants).
        xml_path = runner.test(hdl_toplevel=TOP, test_module=TEST_MODULE, test_dir=work,
                               build_dir=work / "sim_build", waves=True, results_xml=str(work / "results.xml"))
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
    summary.update(tests=tests, waves=sorted(str(p) for p in work.glob("*.fst")))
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
