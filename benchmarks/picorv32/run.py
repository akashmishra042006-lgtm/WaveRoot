"""Build and run the PicoRV32 cocotb benchmark, clean or with one injected bug.

    uv run --no-project --with cocotb==1.9.2 python benchmarks/picorv32/run.py [--bug NAME] [--out DIR]

The vendored core is copied, the bug's patch (if any) is applied to the copy,
and Verilator builds it with the flags the Phase 2 plan names (assertions on,
FST tracing with structs, unknowns initialised to random rather than zero).
The testbench is the same for every variant. Prints one JSON summary line and
exits 0 when every test passed, 1 when a test failed, 2 on a build or tool error.

cocotb 1.9 is used because cocotb 2.x requires Verilator 5.036 or newer and CI
has 5.020 (see docs/plan_p2_part3.md).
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
RTL = HERE / "rtl" / "picorv32.v"
TOP = "picorv32_axi"
EXPECTED_TESTS = {"test_compare", "test_memory"}
BUILD_ARGS = ["--assert", "--trace-fst", "--trace-structs", "--x-assign", "unique", "--x-initial", "unique",
              "-Wno-fatal", "-Wno-lint", "-Wno-style"]


def bugs() -> list[str]:
    return sorted(p.stem for p in (HERE / "patches").glob("*.patch"))


def prepare(bug: str | None, work: Path) -> Path:
    """A copy of the core with ``bug``'s patch applied; returns the RTL path."""
    if work.exists():
        shutil.rmtree(work)
    (work / "rtl").mkdir(parents=True)
    shutil.copy2(RTL, work / "rtl" / "picorv32.v")
    if bug is not None:
        patch = HERE / "patches" / f"{bug}.patch"
        if not patch.is_file():
            raise SystemExit(f"unknown bug {bug!r}; known: {', '.join(bugs())}")
        subprocess.run(["git", "apply", "--whitespace=nowarn", str(patch)], cwd=work, check=True)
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--bug", choices=bugs(), default=None, help="inject one bug (default: the clean core)")
    ap.add_argument("--out", type=Path, default=HERE / "build", help="build and results directory")
    args = ap.parse_args(argv)

    from cocotb.runner import get_runner  # imported here so --help works without cocotb

    # The runner passes its own sys.path to the simulator's Python.
    sys.path.insert(0, str(HERE / "tb"))

    variant = args.bug or "clean"
    work = (args.out / variant).resolve()
    clear_run_evidence(work)
    rtl = prepare(args.bug, work / "src")
    runner = get_runner("verilator")
    summary: dict[str, object] = {
        "variant": variant,
        "rtl_sha256": hashlib.sha256(rtl.read_bytes()).hexdigest(),
        "top": TOP,
    }
    try:
        runner.build(verilog_sources=[rtl], hdl_toplevel=TOP, build_args=BUILD_ARGS + lz4_build_args(),
                     build_dir=work / "sim_build", always=True, waves=True)
        # The simulator runs in the variant's own directory, so its dump.fst lands
        # there (never in the source tree, never shared between variants).
        xml_path = runner.test(hdl_toplevel=TOP, test_module="test_picorv32", test_dir=work,
                               build_dir=work / "sim_build", waves=True,
                               results_xml=str(work / "results.xml"))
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
