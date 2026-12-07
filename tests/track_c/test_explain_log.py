"""``waveroot explain --log``: a simulator log resolved against its trace and RTL,
then analyzed by Track B in a bounded child process (src/app/log_anchor.py).

The logs, traces and RTL are the real Verilator 5.032 and Icarus Verilog 12
captures in ``tests/fixtures/log_anchor`` (see its README). Every test here runs
the real log parser, pyslang elaboration, Track A's VCD provider and, where a
failure resolves, Track B. Only the no-failure and malformed-config inputs are
written by the tests.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests.track_c.test_explain_anchor import explain

FIXTURES = Path(__file__).parents[1] / "fixtures" / "log_anchor"
REAL = FIXTURES / "real"
RTL = FIXTURES / "rtl"

CONTINUE = "verilator_case_sva_label_continue"  # run with +verilator+error+limit+100
ABORT = "verilator_case_sva_label"  # default run: stops at the first failure


def declared(*, simulator: str = "verilator", define: str = "CASE_SVA_LABEL") -> list[str]:
    """What the log does not say, declared as a user would for these captures."""
    return [
        "--simulator", simulator, "--rtl", str(RTL / "fifo_chk.sv"), "--include-dir", str(RTL),
        "--define", define, "--top", "tb", "--trace-scope", "tb", "--clock", "tb.clk",
        "--reset", "tb.rst_n", "--reset-active", "0", "--time-unit", "1ps",
    ]


def run(name: str, *extra: str, simulator: str = "verilator", define: str = "CASE_SVA_LABEL") -> tuple[int, dict]:  # type: ignore[type-arg]
    code, out, err = explain("--log", str(REAL / f"{name}.log"), "--wave", str(REAL / f"{name}.vcd"),
                             *declared(simulator=simulator, define=define), *extra, "--json")
    assert out, err
    return code, json.loads(out)


def codes(data: dict) -> list[str]:  # type: ignore[type-arg]
    return [d["code"] for d in data["diagnostics"]]


def test_real_verilator_log_resolves_and_is_localized() -> None:
    code, data = run(CONTINUE)
    assert code == 1 and data["status"] == "fail"
    failure = data["failure"]
    assert failure["signal_path"] == "tb.dut.full" and failure["clock_path"] == "tb.clk"
    # Reset released at 20 ns; rising edges at 25, 35, 45, 55, 65 ns: the logged 65000 ps edge.
    assert failure["observation"] == {"epoch": 0, "cycle": 4, "phase": "before", "time_ps": "65000"}
    assert (failure["expected"]["bits"], failure["actual"]["bits"]) == ("1", "0")
    causal = data["causal"]
    assert causal is not None and causal["suspects"], data
    assert causal["failure"] == failure  # Track B's report is for this very failure
    assert "CAUSAL_TIMEOUT" not in codes(data)
    assert any(n.startswith("Resolution: concurrent_assertion fifo_full_matches_count") for n in data["notes"])
    assert "Failure event 1 of 6 in the log (log line 2, rule verilator_assertion)." in data["notes"]
    log = REAL / f"{CONTINUE}.log"
    evidence = data["evidence"]
    assert (evidence["kind"], evidence["resolver"], evidence["path"]) == ("sim_log", "log_anchor", str(log))
    assert evidence["sha256"] == hashlib.sha256(log.read_bytes()).hexdigest()
    assert evidence["waveform_path"] == str(REAL / f"{CONTINUE}.vcd")
    assert evidence["failure_time_ps"] == "65000" and evidence["test_name"] == CONTINUE


def test_event_selects_a_later_failure_in_the_log() -> None:
    code, data = run(CONTINUE, "--event", "2")
    assert code == 1 and data["failure"]["observation"]["time_ps"] == "75000"
    assert data["failure"]["observation"]["cycle"] == 5
    assert "Failure event 2 of 6 in the log (log line 4, rule verilator_assertion)." in data["notes"]


def test_event_past_the_last_failure_is_invalid_input() -> None:
    code, out, err = explain("--log", str(REAL / f"{CONTINUE}.log"), "--wave", str(REAL / f"{CONTINUE}.vcd"),
                             *declared(), "--event", "7")
    assert code == 2 and not out and "the log has 6 failure event(s)" in err


def test_default_verilator_abort_is_inconclusive_with_a_rerun_hint() -> None:
    """Verilator stops at the first failure, before the 65 ns edge reaches the trace (end 59999 ps)."""
    code, data = run(ABORT)
    assert code == 3 and data["status"] == "inconclusive"
    assert data["failure"] is None and data["causal"] is None
    assert codes(data) == ["OUT_OF_RANGE_ERROR"]  # Track A's refusal, unchanged
    assert any("+verilator+error+limit+N" in note for note in data["notes"])


def test_icarus_checks_outside_schema_1_are_refused_not_guessed() -> None:
    code, data = run("icarus_case_immediate_else", simulator="icarus", define="CASE_IMMEDIATE_ELSE")
    assert code == 3 and data["failure"] is None
    assert codes(data) == ["ANCHOR_RESOLUTION_ERROR"]
    assert "not a single-signal check" in data["diagnostics"][0]["message"]
    code, data = run("icarus_case_error_task", simulator="icarus", define="CASE_ERROR_TASK")
    assert code == 3 and "$error reports a condition" in data["diagnostics"][0]["message"]


def test_wrong_tick_unit_is_refused_against_the_trace_timescale() -> None:
    code, data = run(CONTINUE, "--time-unit", "1ns")  # the later flag wins
    assert code == 3 and data["failure"] is None
    assert "trace's timescale is 1ps" in data["diagnostics"][0]["message"]


def test_missing_tick_unit_leaves_the_event_without_a_time() -> None:
    code, out, _ = explain("--log", str(REAL / f"{CONTINUE}.log"), "--wave", str(REAL / f"{CONTINUE}.vcd"),
                           *[a for a in declared() if a not in ("--time-unit", "1ps")], "--json")
    data = json.loads(out)
    assert code == 3 and data["failure"] is None
    assert any("has no unit" in note for note in data["notes"])


def test_phase_is_checked_not_chosen() -> None:
    code, data = run(CONTINUE, "--phase", "settled")
    assert code == 3 and "configure phase 'before'" in data["diagnostics"][0]["message"]


def test_rtl_built_without_the_simulation_defines_is_refused() -> None:
    code, data = run(CONTINUE, define="CASE_NONE")
    assert code == 3 and "matches no source file with an assertion" in data["diagnostics"][0]["message"]


def test_time_limit_keeps_the_failure_unlocalized() -> None:
    code, data = run(CONTINUE, "--causal-timeout", "0.001")
    assert code == 1 and data["status"] == "fail"  # spec 8.4: the verdict is unaffected
    assert data["failure"]["signal_path"] == "tb.dut.full" and data["causal"] is None
    assert codes(data) == ["CAUSAL_TIMEOUT"]


@pytest.mark.parametrize("simulator", ["verilator", "icarus"])
def test_failed_build_is_invalid_input(simulator: str) -> None:
    code, out, err = explain("--log", str(REAL / f"{simulator}_case_compile_error.log"),
                             "--wave", str(REAL / f"{CONTINUE}.vcd"), *declared(simulator=simulator))
    assert code == 2 and not out and "failed build" in err


def test_log_without_a_failure_is_invalid_input(tmp_path: Path) -> None:
    log = tmp_path / "sim.log"
    log.write_text("done\n- fifo_chk.sv:84: Verilog $finish\n")
    code, out, err = explain("--log", str(log), "--wave", str(REAL / f"{CONTINUE}.vcd"), *declared())
    assert code == 2 and not out and "reports no run-time failure" in err


def test_unclassified_error_lines_are_reported_unless_allowed(tmp_path: Path) -> None:
    log = tmp_path / "sim.log"
    log.write_text((REAL / f"{CONTINUE}.log").read_text() + "%Error: something no rule knows\n")
    args = ["--log", str(log), "--wave", str(REAL / f"{CONTINUE}.vcd"), *declared()]
    code, out, err = explain(*args)
    assert code == 2 and not out and "no rule recognizes" in err
    code, out, _ = explain(*args, "--allow-unclassified", "--causal-timeout", "0.001", "--json")
    data = json.loads(out)
    assert code == 1 and data["failure"]["signal_path"] == "tb.dut.full"
    assert any("matched no rule and were not analyzed" in note for note in data["notes"])


def test_malformed_config_is_invalid_input(tmp_path: Path) -> None:
    config = tmp_path / ".waveroot.yml"
    config.write_text("version: 2\n")
    code, _, err = explain("--log", str(REAL / f"{CONTINUE}.log"), "--wave", str(REAL / f"{CONTINUE}.vcd"),
                           *declared(), "--config", str(config))
    assert code == 2 and "cannot use config" in err


def test_config_time_unit_is_used_and_recorded_as_evidence(tmp_path: Path) -> None:
    config = tmp_path / ".waveroot.yml"
    config.write_text("version: 1\nlog_parser:\n  time_unit: 1ps\n")
    code, out, _ = explain("--log", str(REAL / f"{CONTINUE}.log"), "--wave", str(REAL / f"{CONTINUE}.vcd"),
                           *[a for a in declared() if a not in ("--time-unit", "1ps")],
                           "--config", str(config), "--causal-timeout", "0.001", "--json")
    data = json.loads(out)
    assert code == 1 and data["failure"]["observation"]["time_ps"] == "65000"
    assert data["evidence"]["context_path"] == str(config)
    assert data["evidence"]["context_sha256"] == hashlib.sha256(config.read_bytes()).hexdigest()


@pytest.mark.parametrize("dropped", ["--wave", "--simulator", "--rtl", "--trace-scope", "--clock", "--reset",
                                     "--reset-active"])
def test_every_declaration_is_required(dropped: str) -> None:
    args = ["--wave", str(REAL / f"{CONTINUE}.vcd"), *declared()]
    i = args.index(dropped)
    del args[i:i + 2]
    code, out, err = explain("--log", str(REAL / f"{CONTINUE}.log"), *args)
    assert code == 2 and not out and dropped in err and "never guessed" in err


def test_log_flags_apply_only_with_log() -> None:
    code, _, err = explain("record.json", "--clock", "tb.clk", "--define", "X")
    assert code == 2 and "--clock, --define apply only with --log" in err


def test_one_input_at_a_time() -> None:
    code, _, err = explain("record.json", "--log", str(REAL / f"{CONTINUE}.log"),
                           "--wave", str(REAL / f"{CONTINUE}.vcd"), *declared())
    assert code == 2 and "exactly one of" in err


def test_text_output_labels_the_log_as_evidence() -> None:
    code, out, _ = explain("--log", str(REAL / f"{CONTINUE}.log"), "--wave", str(REAL / f"{CONTINUE}.vcd"),
                           *declared(), "--causal-timeout", "0.001", "--color", "never")
    assert code == 1
    assert f"  log       {REAL / f'{CONTINUE}.log'}" in out
    assert "sim_log, resolved by log_anchor" in out
