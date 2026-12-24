"""The double-precision adder benchmark (benchmarks/fpu_adder, Phase 4 item 1).

- Provenance: the RTL and its licence are the pinned upstream bytes.
- Operands and reference model, without a simulator: the declared operand
  distribution, and directed cases that are what their names say.
- Runner, without a simulator: patches go to a copy, and every non-test failure
  exits 2 (exit 1 must mean only "a test failed", which #88 reads as detected).
- Integration (Verilator through cocotb 1.9.2): the clean adder passes, and a
  wrong output fails both tests at its clock edge.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.fpu_adder.tb import operands as ops

REPO = Path(__file__).resolve().parents[2]
BENCH = REPO / "benchmarks" / "fpu_adder"
RTL = BENCH / "rtl" / "double_adder.v"
LICENCE = BENCH / "COPYING.txt"
UPSTREAM_COMMIT = "c45d5e0a9f1b7e945e2be6770dbc1203825a05c4"
UPSTREAM_SHA256 = "fab4f4ccd43c8d45077c51e75687fcc4438903d08cb01d6360f33374978864cc"
LICENCE_SHA256 = "0f111bf03b5cc1d1478c17bc9e85bae461d4c92eba297210365f2f0f58091972"


def test_vendored_adder_is_the_pinned_upstream_file() -> None:
    upstream = (BENCH / "UPSTREAM.md").read_text()
    assert hashlib.sha256(RTL.read_bytes()).hexdigest() == UPSTREAM_SHA256
    assert UPSTREAM_SHA256 in upstream
    assert UPSTREAM_COMMIT in upstream
    assert RTL.read_text().startswith("//IEEE Floating Point Adder (Double Precision)\n"
                                      "//Copyright (C) Jonathan P Dawson 2013\n")


def test_the_mit_licence_is_kept_unchanged() -> None:
    assert hashlib.sha256(LICENCE.read_bytes()).hexdigest() == LICENCE_SHA256
    assert LICENCE_SHA256 in (BENCH / "UPSTREAM.md").read_text()
    assert "The above copyright notice and this permission notice shall be included" in LICENCE.read_text()


# --- Operands and reference model (no simulator) ---------------------------


def test_random_operands_follow_the_declared_distribution() -> None:
    first = ops.random_ops()
    assert first == ops.random_ops(), "the seeded operands must be reproducible"
    assert len(first) == ops.RANDOM_OPS == 400 and ops.RANDOM_SEED == 20261210
    for i, op in enumerate(first):
        ea, eb = ops.exponent(op.a), ops.exponent(op.b)
        assert 1 <= ea <= 2046 and 1 <= eb <= 2046, op  # normal numbers only
        if i % ops.NEAR_CANCEL_EVERY == ops.NEAR_CANCEL_EVERY - 1:
            assert op.name.endswith("_near_cancel") and abs(ea - eb) <= 1, op
            assert (op.a >> 63) != (op.b >> 63), op
            assert (op.a ^ op.b) & ops.FRAC_MASK < 1 << 12, op
        else:
            assert abs(ea - eb) <= ops.MAX_RANDOM_GAP == 64, op
    gaps = {abs(ops.exponent(o.a) - ops.exponent(o.b)) for o in first if not o.name.endswith("_near_cancel")}
    assert {0, 64} <= gaps, "the gap range is actually exercised at both ends"


def test_directed_cases_are_what_their_names_say() -> None:
    by_name = {op.name: op for op in ops.DIRECTED}
    assert len(by_name) == len(ops.DIRECTED) == 33
    expect = {
        "neg_zero_plus_neg_zero": ops.NEG_ZERO,
        "pos_zero_plus_neg_zero": ops.POS_ZERO,
        "one_minus_one": ops.POS_ZERO,
        "tie_rounds_down_to_even": ops.ONE,
        "tie_rounds_up_to_even": ops.to_bits(1.0 + 2.0 ** -51),
        "sticky_breaks_tie_up": ops.to_bits(1.0 + 2.0 ** -52),
        "round_carries_into_exponent": ops.to_bits(2.0),
        "max_plus_max_overflows": ops.POS_INF,
        "max_plus_half_ulp_ties_to_inf": ops.POS_INF,
        "min_normal_minus_min_sub_becomes_sub": ops.MAX_SUB,
        "max_sub_plus_min_sub_becomes_normal": ops.MIN_NORMAL,
    }
    for name, bits in expect.items():
        assert by_name[name].expected == bits, name
    assert ops.is_nan(by_name["inf_minus_inf"].expected)
    assert ops.exponent(by_name["gap_2045_max_plus_min_sub"].a) == 2046


def test_any_nan_matches_an_expected_nan_but_signed_zeros_are_exact() -> None:
    other_nan = ops.make(1, ops.EXP_MASK, 1)
    assert ops.matches(ops.QNAN, other_nan)
    assert not ops.matches(ops.QNAN, ops.POS_INF)
    assert not ops.matches(ops.POS_ZERO, ops.NEG_ZERO)
    assert not ops.matches(ops.ONE, other_nan)


# --- Runner (no simulator) --------------------------------------------------


def _invert_output_patch(tmp: Path) -> Path:
    """Inverts the output register. A unary operator, which the #88 picker's
    ops-v1 operators never produce, so this reveals nothing about held-out sites."""
    src = RTL.read_text().splitlines(keepends=True)
    dst = [line.replace("s_output_z <= z;", "s_output_z <= ~z;") for line in src]
    assert dst != src
    patch = tmp / "invert_output.patch"
    patch.write_text("".join(difflib.unified_diff(src, dst, "a/rtl/double_adder.v", "b/rtl/double_adder.v")))
    return patch


def test_prepare_applies_a_patch_to_a_copy_only(tmp_path: Path) -> None:
    from benchmarks.fpu_adder.run import prepare

    rtl = prepare(tmp_path / "src", _invert_output_patch(tmp_path))
    assert "s_output_z <= ~z;" in rtl.read_text()
    assert hashlib.sha256(RTL.read_bytes()).hexdigest() == UPSTREAM_SHA256


def test_runner_exits_2_for_a_missing_or_unappliable_patch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from benchmarks.fpu_adder.run import main

    assert main(["--patch", str(tmp_path / "absent.patch"), "--out", str(tmp_path / "o")]) == 2
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["status"] == "error"
    bad = tmp_path / "bad.patch"
    bad.write_text("--- a/rtl/double_adder.v\n+++ b/rtl/double_adder.v\n@@ -1,1 +1,1 @@\n-no such line\n+x\n")
    assert main(["--patch", str(bad), "--out", str(tmp_path / "o")]) == 2
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert out["status"] == "error" and "cannot prepare" in out["message"]


def test_runner_exits_2_when_cocotb_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    from benchmarks.fpu_adder.run import main

    monkeypatch.setitem(sys.modules, "cocotb", None)
    monkeypatch.setitem(sys.modules, "cocotb.runner", None)
    assert main(["--out", str(tmp_path / "o")]) == 2
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert out["status"] == "error" and "ModuleNotFoundError" in out["message"] and "cocotb" in out["message"]


# --- Real simulator runs ----------------------------------------------------


def _run(out: Path, patch: Path | None = None) -> tuple[int, dict[str, object]]:
    if shutil.which("verilator") is None or shutil.which("uv") is None:
        pytest.fail("verilator and uv are required (hard gate, not a skip)")
    cmd = ["uv", "run", "--no-project", "--with", "cocotb==1.9.2", "python", str(BENCH / "run.py"), "--out", str(out)]
    if patch is not None:
        cmd += ["--patch", str(patch)]
    # cocotb's runner refuses to start when it sees pytest's per-test variable.
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=900, env=env)
    summary = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
    assert summary, proc.stdout[-2000:] + proc.stderr[-2000:]
    return proc.returncode, json.loads(summary[-1])


@pytest.mark.integration
def test_clean_adder_passes_every_operation(tmp_path: Path) -> None:
    code, summary = _run(tmp_path)
    assert code == 0 and summary["status"] == "pass", summary
    assert summary["rtl_sha256"] == UPSTREAM_SHA256
    assert summary["operands"] == {"random_seed": 20261210, "random_ops": 400, "max_random_gap": 64,
                                   "directed_ops": 33}
    assert summary["waves"], "no FST trace was written"


@pytest.mark.integration
def test_a_wrong_output_fails_both_tests_at_its_clock_edge(tmp_path: Path) -> None:
    code, summary = _run(tmp_path / "o", _invert_output_patch(tmp_path))
    assert code == 1 and summary["status"] == "fail", summary
    tests = summary["tests"]
    assert isinstance(tests, dict) and set(tests) == {"test_directed", "test_random"}
    for name, entry in tests.items():
        assert entry["status"] == "fail", (name, entry)
        assert isinstance(entry["failure_edge_ps"], int)
        assert entry["failure_edge_ps"] <= entry["sim_time_ps"]
        assert f"wrong result at the clock edge at {entry['failure_edge_ps']} ps:" in entry["message"]
