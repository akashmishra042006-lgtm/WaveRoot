"""Dev 2 Phase 2: simulator log parsing, hierarchy normalization, AST lookup, anchoring.

Logs, VCDs, and RTL under ``tests/fixtures/log_anchor`` are real Verilator 5.032
and Icarus Verilog 12.0 output captured by ``capture.sh`` (see the README
there); every test that uses them runs the real parser, the real pyslang
elaboration, and Track A's real VCD provider. Tests that write a log, a trace,
or RTL inline say so: those inputs are synthetic.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from src.causal.anchor_lookup import (
    AnchorLookupError,
    AssertionIndex,
    ClockEvent,
    EdgeKind,
    SiteKind,
)
from src.contracts import (
    OutOfRangeError,
    AnchorResolver,
    AnchorSource,
    BitRange,
    ComparisonMode,
    ContractError,
    FailureKind,
    LogicValue,
    MockSignal,
    MockTrace,
    MockWaveformProvider,
    Observation,
    RawFailureEvent,
    SamplingPhase,
    SignalDecl,
    SignalSample,
    TimeInterval,
    TraceCoverage,
    UnsupportedPrecisionError,
)
from src.hooks.log_parser import (
    AnchorResolutionError,
    BuildFailedError,
    HierarchyError,
    LogAnchorResolver,
    LogConfigError,
    LogContext,
    LogParseError,
    LogParserConfig,
    LogRule,
    ResolverConfig,
    UnclassifiedLinesError,
    canonical_trace_path,
    load_config_from,
    log_time_to_ps,
    parse_config,
    parse_log,
    path_candidates,
    scan_log,
    scope_matches,
)
from src.waveform import VcdWaveformProvider, parse_vcd
from src.waveform.timeline import TimelineError

FIXTURES = Path(__file__).parent / "fixtures"
REAL = FIXTURES / "log_anchor" / "real"
RTL = FIXTURES / "log_anchor" / "rtl"


def read_log(name: str) -> str:
    return (REAL / name).read_text(encoding="utf-8")


def context(simulator: str, *, waveform: str = "dump.vcd", unit: str | None = "1ps") -> LogContext:
    return LogContext(test_name="t", simulator=simulator, waveform_path=waveform, time_unit=unit)


# --------------------------------------------------------------------------
# Log parsing: run-time failures from real logs
# --------------------------------------------------------------------------

VERILATOR_RUNTIME = [
    ("verilator_case_sva_label.log", "fifo_chk.sv", 20, "tb.dut.fifo_full_matches_count", "full must be high"),
    ("verilator_case_sva_plain.log", "fifo_chk.sv", 23, "tb.dut", "'assert' failed."),
    ("verilator_case_sva_simple.log", "fifo_chk.sv", 59, "tb.dut", "'assert' failed."),
    ("verilator_case_immediate.log", "fifo_chk.sv", 28, "tb.dut.a_full", "'assert' failed."),
    ("verilator_case_immediate_plain.log", "fifo_chk.sv", 50, "tb.dut", "'assert' failed."),
    ("verilator_case_immediate_else.log", "fifo_chk.sv", 55, "tb.dut", "imm: full low"),
    ("verilator_case_error_task.log", "fifo_chk.sv", 34, "tb.dut", "full low at count=4"),
    ("verilator_case_fatal.log", "fifo_chk.sv", 39, "tb.dut", "fatal: full low"),
    ("verilator_case_macro.log", "fifo_chk.sv", 43, "tb.dut.m_full", "m_full failed"),
    ("verilator_case_include.log", "fifo_asserts.svh", 2, "tb.dut.inc_full", "'assert' failed."),
]


@pytest.mark.parametrize(("log", "file", "line", "scope", "message"), VERILATOR_RUNTIME)
def test_verilator_runtime_failure_is_one_event_and_lint_warnings_are_excluded(
    log: str, file: str, line: int, scope: str, message: str
) -> None:
    text = read_log(log)
    scan = scan_log(text, context("verilator"))
    assert not scan.build_failed
    [match] = scan.matches
    event = match.event
    assert event.source is AnchorSource.SIM_LOG_SVA
    assert (event.rtl_file, event.rtl_line, event.sim_time_ps) == (file, line, 65000)
    assert (match.scope, match.rule, event.timescale_unit) == (scope, "verilator_assertion", "1ps")
    # Spec 17.1: the printed scope is carried verbatim; Verilator does not print a separate label.
    assert (event.scope, event.label) == (scope, None)
    assert event.raw_message.endswith(message)
    assert (event.simulator, event.waveform_path, event.test_name) == ("verilator", "dump.vcd", "t")
    # The -Wall build printed lint warnings with source excerpts: all classified, none an event.
    assert scan.compile_diagnostics
    assert all(d.text.startswith("%Warning-") and not d.error for d in scan.compile_diagnostics)
    # "Verilog $stop", "Aborting..." and the build report are notes, not errors.
    assert scan.unclassified == ()
    assert parse_log(text, context("verilator")) == [event]


def test_icarus_error_task_reports_every_failure_with_its_scope() -> None:
    scan = scan_log(read_log("icarus_case_error_task.log"), context("icarus"))
    assert [m.event.sim_time_ps for m in scan.matches] == [65000, 75000, 85000, 95000, 105000, 115000]
    assert {
        (m.event.rtl_file, m.event.rtl_line, m.scope, m.event.source, m.rule) for m in scan.matches
    } == {("fifo_chk.sv", 34, "tb.dut", AnchorSource.SIM_LOG_ERROR, "icarus_severity")}
    assert scan.matches[0].event.raw_message == (
        "ERROR: fifo_chk.sv:34: full low at count=4\n       Time: 65000  Scope: tb.dut"
    )
    # "System task ($error) cannot be synthesized" is a compile warning, not a failure.
    assert [(d.kind, d.error) for d in scan.compile_diagnostics] == [("icarus_warning", False)]
    assert not scan.build_failed and scan.unclassified == ()


def test_icarus_fatal_and_failed_immediate_assertion() -> None:
    fatal = parse_log(read_log("icarus_case_fatal.log"), context("icarus"))
    assert [(e.rtl_line, e.sim_time_ps, e.raw_message.split("\n")[0]) for e in fatal] == [
        (39, 65000, "FATAL: fifo_chk.sv:39: fatal: full low")
    ]
    # Icarus prints a failed immediate assertion as an ERROR with an empty message.
    plain = scan_log(read_log("icarus_case_immediate_plain.log"), context("icarus"))
    assert len(plain.matches) == 6
    assert plain.matches[0].event.raw_message.startswith("ERROR: fifo_chk.sv:50: \n")


def test_verilator_run_past_its_error_limit_reports_every_failure() -> None:
    scan = scan_log(read_log("verilator_case_sva_label_continue.log"), context("verilator"))
    assert [m.event.sim_time_ps for m in scan.matches] == [65000, 75000, 85000, 95000, 105000, 115000]
    assert {(m.event.rtl_line, m.scope) for m in scan.matches} == {(20, "tb.dut.fifo_full_matches_count")}
    # "-Info: ... Verilog $stop, ignored due to +verilator+error+limit" is a note.
    assert scan.unclassified == () and scan.compile_diagnostics == ()


def test_verilator_convergence_error_is_an_event_without_a_time() -> None:
    [event] = parse_log(read_log("verilator_didnotconverge.log"), context("verilator"))
    assert event.source is AnchorSource.SIM_LOG_ERROR
    assert (event.rtl_file, event.rtl_line, event.sim_time_ps) == ("converge.sv", 2, None)
    assert "NBA region did not converge" in event.raw_message


def test_dev1_mixed_fixture_keeps_only_the_runtime_assertion() -> None:
    """Dev 1's synthetic fixture (PR #47): two lint warnings, one assertion, then $stop."""
    text = (FIXTURES / "mock_verilator_sva_log.txt").read_text(encoding="utf-8")
    scan = scan_log(text, context("verilator"))
    [match] = scan.matches
    assert (match.event.rtl_file, match.event.rtl_line, match.event.sim_time_ps) == ("rtl/fifo.sv", 42, 55000)
    assert match.scope == "TOP.tb.dut"
    assert [d.kind for d in scan.compile_diagnostics] == ["verilator_tagged", "verilator_tagged"]
    assert not scan.build_failed and scan.unclassified == ()


# --------------------------------------------------------------------------
# Log parsing: compile-time and elaboration output never becomes an event
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("log", "simulator", "kinds"),
    [
        ("verilator_case_compile_error.log", "verilator", {"verilator_located", "verilator_exit"}),
        ("icarus_case_compile_error.log", "icarus", {"icarus_error", "icarus_summary"}),
        ("icarus_case_immediate.log", "icarus", {"icarus_syntax", "icarus_error"}),
        ("icarus_case_sva_label.log", "icarus", {"icarus_syntax", "icarus_error"}),
        ("icarus_case_sva_simple.log", "icarus", {"icarus_error"}),
    ],
)
def test_failed_build_yields_no_events(log: str, simulator: str, kinds: set[str]) -> None:
    text = read_log(log)
    scan = scan_log(text, context(simulator))
    assert scan.build_failed and scan.matches == ()
    assert kinds <= {d.kind for d in scan.compile_diagnostics if d.error}
    assert scan.unclassified == ()
    with pytest.raises(BuildFailedError) as raised:
        parse_log(text, context(simulator))
    assert raised.value.diagnostics and all(d.error for d in raised.value.diagnostics)


def test_runtime_output_after_a_failed_build_is_never_returned() -> None:
    """Synthetic concatenation: a failed rebuild, then output of the previous binary."""
    text = read_log("verilator_case_compile_error.log") + read_log("verilator_case_sva_label.log")
    scan = scan_log(text, context("verilator"))
    assert scan.build_failed and len(scan.matches) == 1  # visible for diagnosis only
    with pytest.raises(BuildFailedError, match="earlier run"):
        parse_log(text, context("verilator"))


def test_toolchain_errors_fail_the_build_and_warnings_do_not() -> None:
    """Synthetic C++ build output of a Verilated model."""
    warnings_only = "\n".join(
        [
            "Vtb.cpp:12:5: warning: unused variable 'x' [-Wunused-variable]",
            "%Warning-WIDTHEXPAND: rtl/fifo.sv:18:21: Operator ADD expects 32 bits",
            "                                       : ... note: In instance 'tb.dut'",
            "   18 |   assign y = a + b;",
            "      |                ^",
            "[65000] %Error: fifo.sv:42: Assertion failed in tb.dut: boom",
        ]
    )
    scan = scan_log(warnings_only, context("verilator"))
    assert not scan.build_failed and len(scan.matches) == 1 and scan.unclassified == ()
    failed = "\n".join(
        [
            "Vtb__ALL.cpp:3:10: fatal error: Vtb.h: No such file or directory",
            "make: *** [Vtb__ALL.o] Error 1",
            "collect2: error: ld returned 1 exit status",
        ]
    )
    kinds = [d.kind for d in scan_log(failed, context("verilator")).compile_diagnostics]
    assert kinds == ["toolchain_error", "make_error", "linker_error"]
    with pytest.raises(BuildFailedError):
        parse_log(failed, context("verilator"))


def test_runtime_warnings_are_not_failures_and_unknown_errors_are_reported() -> None:
    """Synthetic run-time output that no built-in rule turns into an event."""
    text = "\n".join(
        [
            "[10] %Warning: a.sv:3: Assertion failed in tb.dut: only a $warning",
            "WARNING: a.sv:4: careful",
            "       Time: 10  Scope: tb",
            "%Error: a.sv:9: something the built-in rules do not know",
            "- a.sv:20: Verilog $finish",
            "a.sv:20: $finish called at 100 (1ps)",
        ]
    )
    scan = scan_log(text, context("verilator"))
    assert scan.matches == () and not scan.build_failed
    assert [entry.line for entry in scan.unclassified] == [4]


# --------------------------------------------------------------------------
# Log parsing: time is exact or unknown, never rounded
# --------------------------------------------------------------------------


def test_bare_ticks_without_a_unit_leave_the_time_unknown() -> None:
    scan = scan_log(read_log("verilator_case_sva_label.log"), context("verilator", unit=None))
    event = scan.matches[0].event
    assert (event.sim_time_ps, event.timescale_unit) == (None, None)
    assert any("log_parser.time_unit" in note for note in scan.notes)


@pytest.mark.parametrize(
    ("printed", "unit", "expected"),
    [
        ("65000", "1ps", 65000),
        ("65", "1ns", 65000),
        ("6500", "10ps", 65000),
        ("650", "100 ps", 65000),
        ("65000000", "1fs", 65000),
        ("65.000ns", None, 65000),
        ("0.065 us", None, 65000),
        ("65000000fs", None, 65000),
        ("12", None, None),
    ],
)
def test_log_time_conversion_is_exact(printed: str, unit: str | None, expected: int | None) -> None:
    assert log_time_to_ps(printed, unit) == expected


def test_sub_picosecond_times_are_refused() -> None:
    with pytest.raises(UnsupportedPrecisionError):
        log_time_to_ps("1500", "1fs")
    with pytest.raises(UnsupportedPrecisionError):
        log_time_to_ps("1.5ps", None)
    with pytest.raises(LogParseError, match="whole number of picoseconds"):
        scan_log("[1.5ps] %Error: a.sv:3: Assertion failed in tb: x", context("verilator"))


def test_timeformat_style_time_carries_its_own_unit() -> None:
    """Synthetic: Verilator output under $timeformat(-9, 3, "ns", 10)."""
    text = "[  65.000ns] %Error: fifo_chk.sv:20: Assertion failed in tb.dut.x: msg"
    [event] = parse_log(text, context("verilator", unit=None))
    # No tick count was converted, so there is no tick unit to check against a trace.
    assert (event.sim_time_ps, event.timescale_unit) == (65000, None)


# --------------------------------------------------------------------------
# Custom rules from .waveroot.yml
# --------------------------------------------------------------------------

UVM_CONFIG = r"""
version: 1
log_parser:
  time_unit: 1ns
  rules:
    - name: uvm_error
      source: sim_log_error
      pattern: '^UVM_ERROR (?P<file>[^(]+)\((?P<line>\d+)\) @ (?P<time>\d+): (?P<scope>\S+) (?P<message>\[[^\]]+\] .*)$'
"""


def test_custom_rule_parses_a_format_the_builtins_do_not_know() -> None:
    """Synthetic UVM report lines."""
    config = parse_config(UVM_CONFIG).log_parser
    text = (
        "UVM_INFO tb.sv(10) @ 0: reporter [START] hello\n"
        "UVM_ERROR tb.sv(42) @ 65: uvm_test_top.env [CHK] full low\n"
    )
    [match] = scan_log(text, context("verilator", unit=None), config).matches
    # A UVM report ID such as [CHK] is not an assertion label, so the rule keeps it in the message.
    assert (match.rule, match.scope, match.label) == ("uvm_error", "uvm_test_top.env", None)
    event = match.event
    assert (event.scope, event.label) == ("uvm_test_top.env", None)
    assert (event.source, event.rtl_file, event.rtl_line) == (AnchorSource.SIM_LOG_ERROR, "tb.sv", 42)
    assert (event.sim_time_ps, event.timescale_unit) == (65000, "1ns")
    # A unit given for this run overrides the file's.
    [override] = parse_log(text, context("verilator", unit="1ps"), config)
    assert override.sim_time_ps == 65


FIRST_MATCH_CONFIG = r"""
version: 1
log_parser:
  rules:
    - name: full_checks
      source: sim_log_error
      simulators: [verilator]
      pattern: '^\[(?P<time>\d+)\] %Error: (?P<file>[^:]+):(?P<line>\d+): Assertion failed in (?P<scope>[^:\s]+): full'
    - name: any_verilator_error
      source: manual_cli
      simulators: [verilator]
      pattern: '^\[(?P<time>\d+)\] %Error: '
"""


def test_first_matching_custom_rule_wins_and_builtins_are_the_fallback() -> None:
    config = parse_config(FIRST_MATCH_CONFIG).log_parser
    text = read_log("verilator_case_sva_label.log") + read_log("verilator_case_sva_plain.log")
    matches = scan_log(text, context("verilator"), config).matches
    assert [(m.rule, m.event.source) for m in matches] == [
        ("full_checks", AnchorSource.SIM_LOG_ERROR),
        ("any_verilator_error", AnchorSource.MANUAL_CLI),
    ]
    # Rules restricted to Verilator do not apply to an Icarus log: the built-in rule matches.
    icarus = scan_log(read_log("icarus_case_fatal.log"), context("icarus"), config).matches
    assert [m.rule for m in icarus] == ["icarus_severity"]


def test_custom_rules_cannot_turn_compile_diagnostics_into_events() -> None:
    greedy = LogRule(name="greedy", source=AnchorSource.SIM_LOG_ERROR, pattern=r"%(?:Error|Warning)")
    config = LogParserConfig(rules=(greedy,))
    scan = scan_log(read_log("verilator_case_compile_error.log"), context("verilator"), config)
    assert scan.matches == () and scan.build_failed
    lint = scan_log(read_log("verilator_case_sva_label.log"), context("verilator"), config)
    # The -Wall lint warnings stay compile diagnostics. The greedy rule does take the
    # run-time "Verilog $stop" line, which a custom rule is allowed to claim.
    assert [(m.rule, m.event.raw_message) for m in lint.matches] == [
        ("verilator_assertion", lint.matches[0].event.raw_message),
        ("greedy", "%Error: fifo_chk.sv:20: Verilog $stop"),
    ]
    assert all(d.text.startswith("%Warning-") for d in lint.compile_diagnostics)


def test_multi_line_custom_rule() -> None:
    """Synthetic two-line report from a user checker."""
    rule = LogRule(
        name="checker",
        source=AnchorSource.SIM_LOG_ERROR,
        lines=2,
        pattern=r"CHECK FAILED (?P<message>.*)\n\s+at (?P<file>\S+):(?P<line>\d+) t=(?P<time>\d+ps)$",
    )
    text = "CHECK FAILED fifo overflow\n   at rtl/fifo.sv:12 t=7000ps\nCHECK FAILED truncated\n"
    [event] = parse_log(text, context("custom", unit=None), LogParserConfig(rules=(rule,)))
    assert (event.rtl_file, event.rtl_line, event.sim_time_ps) == ("rtl/fifo.sv", 12, 7000)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("log_parser: {}\n", "version"),
        ("version: 2\n", "version"),
        ("version: 1\nlog_parsr: {}\n", "log_parsr"),
        ("- a list\n", "mapping"),
        ("version: [1\n", "YAML"),
        ("version: 1\nlog_parser: {time_unit: 3ns}\n", "time unit"),
        ("version: 1\nlog_parser: {rules: [{name: a, source: sim_log_sva, pattern: '('}]}\n", "does not compile"),
        (
            "version: 1\nlog_parser: {rules: [{name: a, source: sim_log_sva, pattern: '(?P<when>x)'}]}\n",
            "unknown named group",
        ),
        ("version: 1\nlog_parser: {rules: [{name: a, source: sva, pattern: x}]}\n", "source"),
        ("version: 1\nlog_parser: {rules: [{name: a, source: sim_log_sva, pattern: x, lines: 9}]}\n", "lines"),
        ("version: 1\nlog_parser: {rules: [{name: a, source: sim_log_sva, pattern: x, colour: red}]}\n", "colour"),
        (
            "version: 1\nlog_parser: {rules: [{name: a, source: sim_log_sva, pattern: x}, "
            "{name: a, source: sim_log_sva, pattern: y}]}\n",
            "duplicate",
        ),
    ],
)
def test_invalid_config_is_rejected_with_a_reason(text: str, reason: str) -> None:
    with pytest.raises(LogConfigError, match=reason):
        parse_config(text)


def test_config_file_is_optional(tmp_path: Path) -> None:
    assert load_config_from(tmp_path) is None
    (tmp_path / ".waveroot.yml").write_text(UVM_CONFIG, encoding="utf-8")
    loaded = load_config_from(tmp_path)
    assert loaded is not None and [rule.name for rule in loaded.log_parser.rules] == ["uvm_error"]


# --------------------------------------------------------------------------
# Hierarchy normalization (synthetic traces)
# --------------------------------------------------------------------------


def mock_wave(
    signals: dict[str, tuple[int, list[tuple[int, str]]]],
    *,
    end: int = 200_000,
    gaps: tuple[TimeInterval, ...] = (),
) -> MockWaveformProvider:
    """A synthetic trace: path -> (width, [(time, bits), ...])."""
    return MockWaveformProvider(
        MockTrace(
            coverage=TraceCoverage(start_ps=0, end_ps=end),
            unavailable=gaps,
            signals=tuple(
                MockSignal(
                    decl=SignalDecl(
                        path=path,
                        width=width,
                        bit_range=None if width == 1 else BitRange(left=width - 1, right=0),
                    ),
                    samples=tuple(
                        SignalSample(time_ps=time, value=LogicValue(width=width, bits=bits))
                        for time, bits in changes
                    ),
                )
                for path, (width, changes) in signals.items()
            ),
        )
    )


@pytest.mark.parametrize("reported", ["tb.dut.full", "TOP.tb.dut.full", "$root.tb.dut.full", "dut.full", "full"])
def test_reported_names_normalize_to_the_one_trace_signal(reported: str) -> None:
    wave = mock_wave({"tb.dut.full": (1, [(0, "0")]), "tb.full": (1, [(0, "0")])})
    roots = ("TOP", "$root")  # spec 17.2: mapped only because the caller configured them
    assert canonical_trace_path(reported, wave, trace_scope="tb.dut", simulator_roots=roots) == "tb.dut.full"


def test_simulator_roots_are_not_mapped_by_default() -> None:
    """Spec 17.2: an unnamed or simulator root needs an explicit mapping."""
    wave = mock_wave({"tb.dut.full": (1, [(0, "0")])})
    with pytest.raises(HierarchyError, match="names no signal"):
        canonical_trace_path("TOP.tb.dut.full", wave, trace_scope="tb.dut")
    assert not scope_matches("TOP.tb.dut", "tb.dut", label=None, trace_scope="tb")


def test_verilator4_top_rooted_trace() -> None:
    """Verilator 4 traces start at TOP; Verilator 5 scopes in the log do not."""
    wave = mock_wave({"TOP.tb.dut.full": (1, [(0, "0")])})
    for reported in ("tb.dut.full", "dut.full", "TOP.tb.dut.full"):
        assert canonical_trace_path(reported, wave, trace_scope="TOP.tb.dut", simulator_roots=("TOP",)) == (
            "TOP.tb.dut.full"
        )


def test_ambiguous_unknown_and_unrepresentable_names_are_refused() -> None:
    wave = mock_wave({"tb.dut.full": (1, [(0, "0")]), "tb.dut.dut.full": (1, [(0, "0")])})
    with pytest.raises(HierarchyError, match="ambiguous: the trace declares tb.dut.full, tb.dut.dut.full"):
        canonical_trace_path("dut.full", wave, trace_scope="tb.dut")
    with pytest.raises(HierarchyError, match="names no signal"):
        canonical_trace_path("empty", wave, trace_scope="tb.dut")
    with pytest.raises(HierarchyError, match="escaped identifier"):
        canonical_trace_path(r"\bus[0] ", wave, trace_scope="tb.dut")
    with pytest.raises(HierarchyError, match="not a simple identifier"):
        path_candidates("tb..full", trace_scope="tb")


def test_path_candidates_are_deterministic_readings() -> None:
    assert path_candidates("dut.full", trace_scope="tb.dut") == ("dut.full", "tb.dut.full", "tb.dut.dut.full")
    assert path_candidates("TOP.tb.dut", trace_scope="tb") == ("TOP.tb.dut", "tb.TOP.tb.dut")
    assert path_candidates("TOP.tb.dut", trace_scope="tb", simulator_roots=("TOP",)) == (
        "TOP.tb.dut",
        "tb.TOP.tb.dut",
        "tb.dut",
        "tb.tb.dut",
    )


def test_scope_matching_accepts_a_trailing_assertion_label() -> None:
    assert scope_matches("tb.dut.fifo_full_matches_count", "tb.dut", label="fifo_full_matches_count", trace_scope="tb")
    assert scope_matches("TOP.tb.dut", "tb.dut", label=None, trace_scope="tb", simulator_roots=("TOP",))
    assert scope_matches("tb.dut", "tb.dut", label="a", trace_scope="tb.dut")  # Icarus, unlabeled form
    assert not scope_matches("tb.dut.other_label", "tb.dut", label="a", trace_scope="tb")
    assert not scope_matches("tb.u0", "tb.u1", label=None, trace_scope="tb")


# --------------------------------------------------------------------------
# AST lookup (pyslang elaboration of the real fixture RTL)
# --------------------------------------------------------------------------


def fifo_index(define: str, *, top: str = "tb") -> AssertionIndex:
    return AssertionIndex.build([RTL / "fifo_chk.sv"], root=RTL, top=top, include_dirs=[RTL], defines=[define])


@pytest.mark.parametrize(
    ("define", "file", "line", "kind", "label", "check", "macro"),
    [
        ("CASE_SVA_LABEL", "fifo_chk.sv", 20, SiteKind.CONCURRENT, "fifo_full_matches_count", ("dut.full", "1"), None),
        ("CASE_SVA_LABEL", "fifo_chk.sv", 18, SiteKind.CONCURRENT, "fifo_full_matches_count", ("dut.full", "1"), None),
        ("CASE_MACRO", "fifo_chk.sv", 43, SiteKind.CONCURRENT, "m_full", ("dut.full", "1"), "CHK_IMPLIES"),
        ("CASE_INCLUDE", "fifo_asserts.svh", 2, SiteKind.CONCURRENT, "inc_full", ("dut.full", "1"), None),
        ("CASE_INCLUDE", "fifo_asserts.svh", 3, SiteKind.CONCURRENT, "inc_full", ("dut.full", "1"), None),
        ("CASE_IMMEDIATE", "fifo_chk.sv", 28, SiteKind.IMMEDIATE, "a_full", None, None),
        ("CASE_ERROR_TASK", "fifo_chk.sv", 34, SiteKind.SEVERITY_TASK, None, None, None),
    ],
)
def test_lookup_finds_the_site_the_simulator_reported(
    define: str,
    file: str,
    line: int,
    kind: SiteKind,
    label: str | None,
    check: tuple[str, str] | None,
    macro: str | None,
) -> None:
    [site] = fifo_index(define).find(file, line)
    assert (site.kind, site.label, site.instance, site.file, site.macro) == (kind, label, "dut", file, macro)
    found = (site.check.signal.path, site.check.expected) if site.check is not None else None
    assert found == check
    assert site.clock == ClockEvent("dut.clk", EdgeKind.POSEDGE)


def test_lookup_extracts_the_asserted_expression_and_only_its_signals() -> None:
    [site] = fifo_index("CASE_SVA_LABEL").find("fifo_chk.sv", 20)
    assert site.expression == "@(posedge clk) disable iff (!rst_n) (count == 3'(DEPTH)) |-> full"
    assert (site.disable_iff, site.implication, site.antecedent) == ("!rst_n", "|->", "(count == 3'(DEPTH))")
    assert [(s.path, s.width) for s in site.signals] == [
        ("dut.clk", 1),
        ("dut.rst_n", 1),
        ("dut.count", 3),
        ("dut.full", 1),
    ]
    [task] = fifo_index("CASE_ERROR_TASK").find("fifo_chk.sv", 34)
    # The guard of the $error call; the message argument "count" is not part of it.
    assert (task.task, task.expression) == ("$error", "rst_n && count == 3'(DEPTH) && !full")
    assert [s.path for s in task.signals] == ["dut.rst_n", "dut.count", "dut.full"]


def test_lookup_explains_why_an_expression_has_no_single_signal_check() -> None:
    [plain] = fifo_index("CASE_SVA_PLAIN").find("fifo_chk.sv", 23)
    assert plain.check is None and plain.check_note is not None
    assert "not a single-signal check" in plain.check_note


def test_lookup_matches_file_names_by_trailing_components() -> None:
    index = fifo_index("CASE_SVA_LABEL")
    expected = index.find("fifo_chk.sv", 20)
    assert index.find("rtl/fifo_chk.sv", 20) == expected
    assert index.find(str(RTL / "fifo_chk.sv"), 20) == expected
    assert index.find("fifo_chk.sv", 5) == ()
    with pytest.raises(AnchorLookupError, match="matches no source"):
        index.find("other.sv", 20)
    with pytest.raises(AnchorLookupError, match="matches no source"):
        index.find("elsewhere/rtl/fifo_chk.sv", 20)


def test_one_source_line_in_two_instances_is_two_sites() -> None:
    index = AssertionIndex.build([RTL / "pair_chk.sv"], root=RTL)
    assert index.top_instance == "pair_tb"
    sites = index.find("pair_chk.sv", 9)
    assert [(s.instance, s.check.signal.path if s.check else None) for s in sites] == [
        ("u0", "u0.ack"),
        ("u1", "u1.ack"),
    ]


def test_dut_is_analyzed_without_its_testbench() -> None:
    index = fifo_index("CASE_SVA_LABEL", top="fifo_chk")
    [site] = index.find("fifo_chk.sv", 20)
    assert index.top_instance == "fifo_chk"
    assert (site.instance, site.check.signal.path if site.check else None) == ("", "full")


def test_macro_definition_line_is_only_a_fallback(tmp_path: Path) -> None:
    """Synthetic RTL: one macro used twice in a module."""
    source = tmp_path / "m.sv"
    source.write_text(
        "`define NEVER_HIGH(sig) assert property (@(posedge clk) !(sig))\n"
        "module m(input logic clk, input logic a, input logic b);\n"
        "  `NEVER_HIGH(a);\n"
        "  `NEVER_HIGH(b);\n"
        "endmodule\n",
        encoding="utf-8",
    )
    index = AssertionIndex.build([source], root=tmp_path)
    [first] = index.find("m.sv", 3)
    [second] = index.find("m.sv", 4)
    assert [(s.check.signal.path, s.check.expected) for s in (first, second) if s.check] == [
        ("a", "0"),
        ("b", "0"),
    ]
    assert first.macro == "NEVER_HIGH"
    # The definition line denotes both uses; the caller must narrow them.
    assert len(index.find("m.sv", 1)) == 2


def test_elaboration_errors_are_reported(tmp_path: Path) -> None:
    bad = tmp_path / "bad.sv"
    bad.write_text("module bad;\n  logic x;\n  assign x = y;\nendmodule\n", encoding="utf-8")
    with pytest.raises(AnchorLookupError, match="elaboration failed"):
        AssertionIndex.build([bad], root=tmp_path)
    with pytest.raises(AnchorLookupError, match="not found"):
        AssertionIndex.build([tmp_path / "missing.sv"], root=tmp_path)


# --------------------------------------------------------------------------
# Anchor resolution: real log + real RTL + real VCD
# --------------------------------------------------------------------------

FIFO_CONFIG = ResolverConfig(
    clock_path="tb.clk",
    reset_path="tb.rst_n",
    reset_active="0",
    phase=SamplingPhase.BEFORE,
    trace_scope="tb",
    trace_timescale="1ps",  # the captures' $timescale
)


def fifo_resolver(define: str, config: ResolverConfig = FIFO_CONFIG, *, top: str = "tb") -> LogAnchorResolver:
    return LogAnchorResolver(fifo_index(define, top=top), config)


def real_wave(name: str) -> VcdWaveformProvider:
    return VcdWaveformProvider(parse_vcd((REAL / name).read_text(encoding="utf-8")))


def real_event(log: str, simulator: str = "verilator") -> RawFailureEvent:
    """The first failure event of a real log, paired with the same run's trace."""
    events = parse_log(read_log(log), context(simulator, waveform=log.replace(".log", ".vcd")))
    return events[0]


def test_default_verilator_abort_leaves_the_failing_edge_outside_the_trace() -> None:
    """Verilator aborts on the failed assertion before the 65 ns edge reaches the VCD."""
    wave = real_wave("verilator_case_sva_label.vcd")
    assert wave.get_coverage().end_ps == 59_999
    # Track A's OutOfRangeError propagates unchanged (spec 17.5 item 8).
    with pytest.raises(OutOfRangeError, match="outside trace coverage"):
        fifo_resolver("CASE_SVA_LABEL").resolve(real_event("verilator_case_sva_label.log"), wave)


@pytest.mark.parametrize("case", ["sva_label", "macro", "include"])
def test_real_assertion_resolves_to_its_failing_edge(case: str) -> None:
    """Runs with +verilator+error+limit+100, so the trace covers the failure."""
    resolver = fifo_resolver(f"CASE_{case.upper()}")
    assert isinstance(resolver, AnchorResolver)
    wave = real_wave(f"verilator_case_{case}_continue.vcd")
    anchor = resolver.resolve(real_event(f"verilator_case_{case}_continue.log"), wave)
    assert (anchor.kind, anchor.mode, anchor.transaction_index) == (FailureKind.VALUE_MISMATCH, ComparisonMode.CYCLE, None)
    assert (anchor.signal_path, anchor.clock_path) == ("tb.dut.full", "tb.clk")
    # Reset (active low) is released at 20 ns; rising edges at 25, 35, 45, 55, 65 ns.
    assert anchor.observation == Observation(epoch=0, cycle=4, phase=SamplingPhase.BEFORE, time_ps=65000)
    assert (anchor.expected, anchor.actual) == (LogicValue(width=1, bits="1"), LogicValue(width=1, bits="0"))
    # Spec 5.1: the anchor reproduces from the trace.
    observed = wave.get_value_at(anchor.signal_path, anchor.observation.time_ps, phase=anchor.observation.phase)
    assert observed == anchor.actual
    assert "antecedent \"(count == 3'(DEPTH))\" not re-evaluated" in anchor.detail
    assert "tb.dut.clk rises at 65000 ps" in anchor.detail


def test_dut_only_analysis_maps_through_trace_scope() -> None:
    config = dataclasses.replace(FIFO_CONFIG, trace_scope="tb.dut")
    resolver = fifo_resolver("CASE_SVA_LABEL", config, top="fifo_chk")
    anchor = resolver.resolve(
        real_event("verilator_case_sva_label_continue.log"), real_wave("verilator_case_sva_label_continue.vcd")
    )
    assert (anchor.signal_path, anchor.observation.cycle) == ("tb.dut.full", 4)


def test_reported_scope_selects_one_of_two_instances() -> None:
    index = AssertionIndex.build([RTL / "pair_chk.sv"], root=RTL)
    config = ResolverConfig(
        clock_path="pair_tb.clk",
        reset_path="pair_tb.rst_n",
        reset_active="0",
        phase=SamplingPhase.BEFORE,
        trace_scope="pair_tb",
        trace_timescale="1ps",
    )
    resolver = LogAnchorResolver(index, config)
    event = real_event("verilator_pair_continue.log")
    assert resolver.locate(event).instance == "u1"
    anchor = resolver.resolve(event, real_wave("verilator_pair_continue.vcd"))
    assert anchor.signal_path == "pair_tb.u1.ack"
    assert anchor.observation == Observation(epoch=0, cycle=2, phase=SamplingPhase.BEFORE, time_ps=45000)
    # Synthetic: the same event with the scope removed from its record is ambiguous.
    unscoped = event.model_copy(update={"raw_message": "assertion failed at pair_chk.sv:9", "scope": None})
    with pytest.raises(AnchorResolutionError, match="holds 2 sites"):
        resolver.locate(unscoped)
    # A scope that names neither instance means trace_scope is misconfigured.
    wrong = LogAnchorResolver(index, dataclasses.replace(config, trace_scope="top"))
    with pytest.raises(AnchorResolutionError, match="check trace_scope"):
        wrong.locate(event)


def test_structured_scope_and_label_are_checked_not_trusted() -> None:
    """Spec 17.1. Synthetic variants of the real pair event; the raw message is a neutral stand-in."""
    index = AssertionIndex.build([RTL / "pair_chk.sv"], root=RTL)
    resolver = LogAnchorResolver(
        index,
        ResolverConfig(
            clock_path="pair_tb.clk",
            reset_path="pair_tb.rst_n",
            reset_active="0",
            phase=SamplingPhase.BEFORE,
            trace_scope="pair_tb",
            trace_timescale="1ps",
        ),
    )
    event = real_event("verilator_pair_continue.log")
    assert (event.scope, event.label) == ("pair_tb.u1.req_gets_ack", None)
    neutral = "assertion failed at pair_chk.sv:9"
    # The structured scope alone selects the instance.
    assert resolver.locate(event.model_copy(update={"raw_message": neutral})).instance == "u1"
    # Structured and parsed evidence that disagree are rejected, not overwritten.
    with pytest.raises(AnchorResolutionError, match="conflicts with"):
        resolver.locate(event.model_copy(update={"scope": "pair_tb.u0.req_gets_ack"}))
    # A label must match the site's label, and never falls back to another one.
    labeled = event.model_copy(
        update={"raw_message": neutral, "scope": "pair_tb.u1.req_gets_ack", "label": "req_gets_ack"}
    )
    assert resolver.locate(labeled).instance == "u1"
    with pytest.raises(AnchorResolutionError, match="labeled req_gets_ack"):
        resolver.locate(labeled.model_copy(update={"label": "other_label"}))
    # Verilator 5 always appends the label, so a Verilator scope without it contradicts the site.
    unlabeled_scope = event.model_copy(update={"raw_message": neutral, "scope": "pair_tb.u1"})
    with pytest.raises(AnchorResolutionError, match="check trace_scope"):
        resolver.locate(unlabeled_scope)
    assert resolver.locate(unlabeled_scope.model_copy(update={"simulator": "icarus"})).instance == "u1"
    # An escaped scope is refused as such, not as a trace_scope mismatch.
    with pytest.raises(HierarchyError, match="escaped identifier"):
        resolver.locate(event.model_copy(update={"raw_message": neutral, "scope": "\\u1.x "}))


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("sva_plain", "not a single-signal check"),
        ("immediate", "not a single-signal check"),
        ("error_task", "reports a condition"),
    ],
)
def test_sites_without_a_single_signal_check_are_located_but_not_anchored(case: str, reason: str) -> None:
    resolver = fifo_resolver(f"CASE_{case.upper()}")
    event = real_event(f"verilator_case_{case}_continue.log")
    site = resolver.locate(event)
    assert "dut.full" in [signal.path for signal in site.signals]
    with pytest.raises(AnchorResolutionError, match=reason):
        resolver.resolve(event, real_wave(f"verilator_case_{case}_continue.vcd"))


def test_icarus_scope_locates_the_reporting_site() -> None:
    events = parse_log(read_log("icarus_case_error_task.log"), context("icarus", waveform="icarus.vcd"))
    site = fifo_resolver("CASE_ERROR_TASK").locate(events[0])
    assert (site.kind, site.task, site.instance) == (SiteKind.SEVERITY_TASK, "$error", "dut")


def test_failure_time_is_never_snapped() -> None:
    resolver = fifo_resolver("CASE_SVA_LABEL")
    wave = real_wave("verilator_case_sva_label_continue.vcd")
    event = real_event("verilator_case_sva_label_continue.log")
    for moved in (65001, 64999, 60000):  # near the edge, and a falling edge
        with pytest.raises(TimelineError, match="never snapped") as raised:
            resolver.resolve(event.model_copy(update={"sim_time_ps": moved}), wave)
        assert raised.value.diagnostic.code == "NOT_CLOCK_EDGE"
    with pytest.raises(AnchorResolutionError, match="has no time"):
        resolver.resolve(event.model_copy(update={"sim_time_ps": None}), wave)


def test_log_time_unit_is_checked_against_the_trace_timescale() -> None:
    """Review finding 5: a wrong log_parser.time_unit must not resolve to a wrong cycle."""
    wave = real_wave("verilator_case_sva_label_continue.vcd")
    # Synthetic misconfiguration: the log's ps ticks read as ns.
    scaled = parse_log(
        read_log("verilator_case_sva_label_continue.log"), context("verilator", waveform="w.vcd", unit="1ns")
    )[0]
    assert (scaled.sim_time_ps, scaled.timescale_unit) == (65_000_000, "1ns")
    with pytest.raises(AnchorResolutionError, match="log_parser.time_unit is wrong"):
        fifo_resolver("CASE_SVA_LABEL").resolve(scaled, wave)
    unknown = dataclasses.replace(FIFO_CONFIG, trace_timescale=None)
    with pytest.raises(AnchorResolutionError, match="supply trace_timescale"):
        fifo_resolver("CASE_SVA_LABEL", unknown).resolve(real_event("verilator_case_sva_label_continue.log"), wave)


def test_event_evidence_must_agree_with_the_anchor() -> None:
    """Review finding 6 (spec 17.1): hints and expected/actual values are checked, not dropped."""
    resolver = fifo_resolver("CASE_SVA_LABEL")
    wave = real_wave("verilator_case_sva_label_continue.vcd")
    event = real_event("verilator_case_sva_label_continue.log")
    agreeing = event.model_copy(update={"dut_signal_hints": ["dut.full"], "expected_val": "1", "actual_val": "0"})
    anchor = resolver.resolve(agreeing, wave)
    assert "signal hint 'dut.full' names tb.dut.full" in anchor.detail
    for update, reason in (
        ({"dut_signal_hints": ["dut.count"]}, "names tb.dut.count"),
        ({"expected_val": "0"}, "contradicts"),
        ({"actual_val": "1"}, "contradicts"),
        ({"expected_val": "4"}, "not a 1-bit binary value"),
    ):
        with pytest.raises(AnchorResolutionError, match=reason):
            resolver.resolve(event.model_copy(update=update), wave)


def test_simulator_root_in_a_scope_is_mapped_only_when_configured() -> None:
    """Review finding 7 (spec 17.2). Synthetic: the real event's scope with a TOP. prefix."""
    wave = real_wave("verilator_case_sva_label_continue.vcd")
    event = real_event("verilator_case_sva_label_continue.log")
    rooted = event.model_copy(
        update={"scope": "TOP.tb.dut.fifo_full_matches_count", "raw_message": "assertion at fifo_chk.sv:20"}
    )
    with pytest.raises(AnchorResolutionError, match="simulator_roots"):
        fifo_resolver("CASE_SVA_LABEL").resolve(rooted, wave)
    mapped = fifo_resolver("CASE_SVA_LABEL", dataclasses.replace(FIFO_CONFIG, simulator_roots=("TOP",)))
    anchor = mapped.resolve(rooted, wave)
    assert anchor.signal_path == "tb.dut.full"
    assert "simulator root 'TOP' in the reported scope" in anchor.detail


def test_configured_context_is_checked_not_trusted() -> None:
    event = real_event("verilator_case_sva_label_continue.log")
    wave = real_wave("verilator_case_sva_label_continue.vcd")
    settled = fifo_resolver("CASE_SVA_LABEL", dataclasses.replace(FIFO_CONFIG, phase=SamplingPhase.SETTLED))
    with pytest.raises(AnchorResolutionError, match="preponed"):
        settled.resolve(event, wave)
    with pytest.raises(AnchorResolutionError, match="names no waveform"):
        fifo_resolver("CASE_SVA_LABEL").resolve(event.model_copy(update={"waveform_path": ""}), wave)
    with pytest.raises(AnchorResolutionError, match="reset_active"):
        dataclasses.replace(FIFO_CONFIG, reset_active="low")
    no_location = event.model_copy(update={"rtl_file": None, "rtl_line": None})
    with pytest.raises(AnchorResolutionError, match="no RTL file and line"):
        fifo_resolver("CASE_SVA_LABEL").resolve(no_location, wave)


# --------------------------------------------------------------------------
# Anchor resolution: epoch and cycle rules on synthetic traces
# --------------------------------------------------------------------------

OK_SV = (
    "module m(input logic clk, input logic rst_n, input logic ok);\n"
    "  a_ok: assert property (@(posedge clk) disable iff (!rst_n) ok);\n"
    "endmodule\n"
)
OK_CONFIG = ResolverConfig(
    clock_path="tb.dut.clk",
    reset_path="tb.dut.rst_n",
    reset_active="0",
    phase=SamplingPhase.BEFORE,
    trace_scope="tb.dut",
)


def ok_resolver(tmp_path: Path) -> LogAnchorResolver:
    (tmp_path / "m.sv").write_text(OK_SV, encoding="utf-8")
    return LogAnchorResolver(AssertionIndex.build([tmp_path / "m.sv"], root=tmp_path, top="m"), OK_CONFIG)


def ok_event(time: int) -> RawFailureEvent:
    return RawFailureEvent(
        source=AnchorSource.SIM_LOG_SVA,
        test_name="t",
        simulator="verilator",
        waveform_path="synthetic.vcd",
        sim_time_ps=time,
        rtl_file="m.sv",
        rtl_line=2,
        raw_message=f"[{time}] %Error: m.sv:2: Assertion failed in tb.dut.a_ok: 'assert' failed.",
    )


def clock(end: int = 200_000, *, skip: tuple[int, ...] = ()) -> list[tuple[int, str]]:
    """A 10 ns clock starting low: rising edges at 5, 15, 25, ... ns."""
    return [(t, "1" if (t // 5000) % 2 else "0") for t in range(0, end + 1, 5000) if t not in skip]


def ok_trace(
    reset: list[tuple[int, str]],
    ok: list[tuple[int, str]],
    *,
    clk: list[tuple[int, str]] | None = None,
    gaps: tuple[TimeInterval, ...] = (),
) -> MockWaveformProvider:
    signals = {
        "tb.dut.clk": (1, clk if clk is not None else clock()),
        "tb.dut.rst_n": (1, reset),
        "tb.dut.ok": (1, ok),
    }
    return mock_wave(signals, gaps=gaps)


def test_cycles_restart_in_a_second_epoch(tmp_path: Path) -> None:
    """Synthetic: reset 0-20 ns, released, asserted again 40-60 ns, released."""
    wave = ok_trace([(0, "0"), (20_000, "1"), (40_000, "0"), (60_000, "1")], [(0, "1"), (70_000, "0")])
    anchor = ok_resolver(tmp_path).resolve(ok_event(75_000), wave)
    # Edges 65 and 75 ns are cycles 0 and 1 of epoch 1.
    assert anchor.observation == Observation(epoch=1, cycle=1, phase=SamplingPhase.BEFORE, time_ps=75_000)
    assert anchor.signal_path == "tb.dut.ok"


def test_unknown_actual_value_is_an_unknown_value_anchor(tmp_path: Path) -> None:
    wave = ok_trace([(0, "0"), (20_000, "1")], [(0, "1"), (60_000, "x")])
    anchor = ok_resolver(tmp_path).resolve(ok_event(65_000), wave)
    assert (anchor.kind, anchor.actual) == (FailureKind.UNKNOWN_VALUE, LogicValue(width=1, bits="x"))


UNKNOWN_CLOCK = sorted(clock(skip=(30_000,)) + [(32_000, "x"), (33_000, "0")])


@pytest.mark.parametrize(
    ("reset", "ok", "time", "clk", "reason"),
    [
        # The trace shows ok = 1 at the failing edge.
        ([(0, "0"), (20_000, "1")], [(0, "1")], 65_000, None, "does not reproduce"),
        # Reset rises exactly at the 25 ns edge.
        ([(0, "0"), (25_000, "1")], [(0, "1"), (60_000, "0")], 65_000, None, "RESET_AT_EDGE"),
        # Reset is never active.
        ([(0, "1")], [(0, "1"), (60_000, "0")], 65_000, None, "NO_RESET_OBSERVED"),
        # Reset is active at the failing edge.
        ([(0, "0")], [(0, "0")], 15_000, None, "RESET_ACTIVE"),
        # Reset goes x after it was observed.
        ([(0, "0"), (20_000, "1"), (40_000, "x")], [(0, "1"), (60_000, "0")], 65_000, None, "RESET_UNKNOWN"),
        # The clock goes x between 30 and 35 ns, after reset was observed.
        ([(0, "0"), (20_000, "1")], [(0, "1"), (60_000, "0")], 65_000, UNKNOWN_CLOCK, "CLOCK_UNKNOWN_TRANSITION"),
    ],
)
def test_epoch_rules_refuse_inconclusive_traces(
    tmp_path: Path,
    reset: list[tuple[int, str]],
    ok: list[tuple[int, str]],
    time: int,
    clk: list[tuple[int, str]] | None,
    reason: str,
) -> None:
    """Synthetic traces for spec 6.1 and 7. Epoch rules come from Track A's shared
    timeline, whose TimelineError codes propagate unchanged."""
    wave = ok_trace(reset, ok, clk=clk)
    with pytest.raises(ContractError) as raised:
        ok_resolver(tmp_path).resolve(ok_event(time), wave)
    assert reason in refusal(raised.value)


def refusal(error: BaseException) -> str:
    """A TimelineError's diagnostic code, or any other error's message."""
    return error.diagnostic.code if isinstance(error, TimelineError) else str(error)


def test_dump_gap_before_the_failure_is_refused(tmp_path: Path) -> None:
    """Synthetic trace with a dump gap [31, 32) ns; every signal restates at 32 ns."""
    wave = ok_trace(
        [(0, "0"), (20_000, "1"), (32_000, "1")],
        [(0, "1"), (32_000, "1"), (60_000, "0")],
        clk=sorted(clock() + [(32_000, "0")]),
        gaps=(TimeInterval(start_ps=31_000, end_ps=32_000),),
    )
    with pytest.raises(TimelineError) as raised:
        ok_resolver(tmp_path).resolve(ok_event(65_000), wave)
    assert raised.value.diagnostic.code == "TRACE_GAP"


# --------------------------------------------------------------------------
# #51 review findings (Dev 1, December 6)
# --------------------------------------------------------------------------


def test_verilator_5054_tagged_convergence_error_is_a_runtime_event() -> None:
    """Finding 2. The line is Verilator 5.054 output as quoted in the #51 review (no 5.054 here)."""
    text = "%Error-DIDNOTCONVERGE: NBA region did not converge after '--converge-limit' of 10000 tries\n"
    scan = scan_log(text, context("verilator"))
    assert not scan.build_failed and scan.compile_diagnostics == ()
    [event] = parse_log(text, context("verilator"))
    assert (event.source, event.rtl_file, event.rtl_line, event.sim_time_ps) == (
        AnchorSource.SIM_LOG_ERROR,
        None,
        None,
        None,
    )
    # Other tagged %Error lines are still compile errors.
    assert scan_log("%Error-PINNOTFOUND: a.sv:3:5: Pin not found: 'x'", context("verilator")).build_failed


def test_unterminated_bracket_line_is_linear_time() -> None:
    """Finding 3: a '[' with thousands of spaces and no ']' must not backtrack."""
    import time as clock_time

    line = "[" + " " * 20_000 + "%Error: x"
    started = clock_time.perf_counter()
    scan = scan_log(line, context("verilator"))
    assert clock_time.perf_counter() - started < 0.5
    assert scan.matches == () and [entry.line for entry in scan.unclassified] == [1]


@pytest.mark.parametrize(
    ("line", "file"),
    [
        ("\x1b[31m[65000] %Error: fifo_chk.sv:20: Assertion failed in tb.dut: boom\x1b[0m", "fifo_chk.sv"),
        ("   [65000] %Error: fifo_chk.sv:20: Assertion failed in tb.dut: boom", "fifo_chk.sv"),
        ("\ufeff[65000] %Error: fifo_chk.sv:20: Assertion failed in tb.dut: boom", "fifo_chk.sv"),
        (r"[65000] %Error: C:\proj\fifo_chk.sv:20: Assertion failed in tb.dut: boom", r"C:\proj\fifo_chk.sv"),
    ],
    ids=["ansi-colour", "indent", "bom", "windows-path"],
)
def test_decorated_runtime_lines_still_parse(line: str, file: str) -> None:
    """Finding 4. Synthetic lines; the raw message keeps the line as written."""
    [event] = parse_log(line, context("verilator"))
    assert (event.rtl_file, event.rtl_line, event.sim_time_ps) == (file, 20, 65000)
    assert event.raw_message == line


def test_unrecognized_error_lines_are_never_dropped_silently() -> None:
    """Finding 4: parse_log raises; scan_log and allow_unclassified keep them visible."""
    text = "[0] [65000] %Error: fifo_chk.sv:20: Assertion failed in tb.dut: boom"
    with pytest.raises(UnclassifiedLinesError, match="no rule recognizes") as raised:
        parse_log(text, context("verilator"))
    assert [entry.line for entry in raised.value.lines] == [1]
    assert parse_log(text, context("verilator"), allow_unclassified=True) == []


# cocotb's and GPI's own records, which the cocotb hook captures. The first
# four are quoted from real PicoRV32 cocotb 1.9.2 + Verilator 5.020 run logs
# (benchmarks/picorv32/run.py, bugs 3 and 2); the last two are constructed in
# the same format (a pre-simulation GPI error and a CRITICAL record).
COCOTB_LINES = (
    (
        "     -.--ns INFO     gpi                                ../gpi/GpiCommon.cpp:101  in gpi_print_registered_impl"
        "       VPI registered"
    ),
    "     0.00ns INFO     cocotb.regression                  running test_compare (1/2)",
    (
        "  5375.00ns ERROR    cocotb.picorv32_axi                wrong store at the clock edge at 5370000 ps: "
        "store #24: expected 0x00000000 to 0x2060, got 0x00000001 to 0x2060"
    ),
    (
        "   415.00ns ERROR    cocotb.picorv32_axi                AXI protocol error at the clock edge at 410000 ps: "
        "second W beat (data 0x00000000) for one write address"
    ),
    "     -.--ns ERROR    gpi                                ..s/fli/FliImpl.cpp:1234 in fli_startup",
    "  5375.00ns CRITICAL cocotb.regression                  test_compare failed",
)


def test_cocotb_logger_lines_are_not_unclassified_errors() -> None:
    """A cocotb run log parses: its logger records are testbench output, not
    simulator failures (finding 4's check stays strict for everything else)."""
    assert parse_log("\n".join(COCOTB_LINES), context("verilator")) == []


def test_simulator_assertion_is_still_found_in_a_cocotb_log() -> None:
    real = "[65000] %Error: fifo_chk.sv:34: Assertion failed in tb.dut: full low at count=4"
    events = parse_log("\n".join((*COCOTB_LINES[:3], real, *COCOTB_LINES[3:])), context("verilator"))
    assert [(e.source, e.sim_time_ps, e.raw_message) for e in events] == [
        (AnchorSource.SIM_LOG_SVA, 65_000, real)
    ]


@pytest.mark.parametrize(
    "line",
    [
        "  5375.00ns ERROR    myenv.scoreboard                   mismatch",  # not cocotb's or GPI's logger
        "  5375.00ns ERROR    cocotbext.axi                      bad",  # a different package
        "ERROR    cocotb.dut  no timestamp",
    ],
)
def test_only_cocotb_and_gpi_records_are_recognized(line: str) -> None:
    with pytest.raises(UnclassifiedLinesError):
        parse_log(line, context("verilator"))


def test_invalid_source_line_is_an_error_not_a_missing_line() -> None:
    """Nit: a custom rule that captures line 0 is refused, not silently dropped."""
    rule = LogRule(name="zero", source=AnchorSource.SIM_LOG_ERROR, pattern=r"FAIL (?P<file>\S+):(?P<line>\d+)")
    with pytest.raises(LogParseError, match="not a positive integer"):
        parse_log("FAIL a.sv:0", context("custom"), LogParserConfig(rules=(rule,)))


IMMEDIATE_SV = (
    "module m(input logic clk, input logic rst_n, input logic ok);\n"
    "  always_ff @(posedge clk) if (rst_n) a_ok: assert (ok);\n"
    "  always_comb c_ok: assert (ok);\n"
    "endmodule\n"
)


def immediate_event(line: int, scope: str) -> RawFailureEvent:
    return RawFailureEvent(
        source=AnchorSource.SIM_LOG_SVA,
        test_name="t",
        simulator="verilator",
        waveform_path="synthetic.vcd",
        sim_time_ps=65_000,
        rtl_file="m.sv",
        rtl_line=line,
        raw_message=f"[65000] %Error: m.sv:{line}: Assertion failed in {scope}: 'assert' failed.",
    )


def test_immediate_assertion_phase_is_checked(tmp_path: Path) -> None:
    """Finding 1. Synthetic RTL and trace: ok is 1 before the 65 ns edge and 0 after it."""
    (tmp_path / "m.sv").write_text(IMMEDIATE_SV, encoding="utf-8")
    index = AssertionIndex.build([tmp_path / "m.sv"], root=tmp_path, top="m")
    wave = ok_trace([(0, "0"), (20_000, "1")], [(0, "1"), (60_000, "0")])
    event = immediate_event(2, "tb.dut.a_ok")
    anchor = LogAnchorResolver(index, OK_CONFIG).resolve(event, wave)
    assert anchor.observation == Observation(epoch=0, cycle=4, phase=SamplingPhase.BEFORE, time_ps=65_000)
    settled = LogAnchorResolver(index, dataclasses.replace(OK_CONFIG, phase=SamplingPhase.SETTLED))
    with pytest.raises(AnchorResolutionError, match="immediate assertion in a block triggered by posedge"):
        settled.resolve(event, wave)
    # always_comb: no edge establishes what it sampled.
    with pytest.raises(AnchorResolutionError, match="outside a block triggered by a clock edge"):
        LogAnchorResolver(index, OK_CONFIG).resolve(immediate_event(3, "tb.dut.c_ok"), wave)


GENERATE_SV = (
    "module dut(input logic clk, input logic rst_n, input logic [1:0] ok);\n"
    "  for (genvar i = 0; i < 2; i++) begin : g\n"
    "    logic okb;\n"
    "    assign okb = ok[i];\n"
    "    a_ok: assert property (@(posedge clk) disable iff (!rst_n) okb);\n"
    "  end\n"
    "  if (0) begin : never\n"
    "    n_ok: assert property (@(posedge clk) ok[0]);\n"
    "  end\n"
    "endmodule\n"
)


def test_generate_loop_assertions_get_their_generate_scope(tmp_path: Path) -> None:
    """Finding 8. Synthetic RTL modeled on the review's gen.sv (Verilator 5.054 scope form)."""
    (tmp_path / "gen.sv").write_text(GENERATE_SV, encoding="utf-8")
    index = AssertionIndex.build([tmp_path / "gen.sv"], root=tmp_path, top="dut")
    sites = index.find("gen.sv", 5)
    assert [(s.instance, s.check.signal.path if s.check else None) for s in sites] == [
        ("g[0]", "g[0].okb"),
        ("g[1]", "g[1].okb"),
    ]
    assert index.find("gen.sv", 8) == ()  # an uninstantiated branch never runs
    resolver = LogAnchorResolver(index, dataclasses.replace(OK_CONFIG, trace_scope="tb.dut"))
    event = RawFailureEvent(
        source=AnchorSource.SIM_LOG_SVA,
        test_name="t",
        simulator="verilator",
        waveform_path="synthetic.vcd",
        sim_time_ps=75_000,
        rtl_file="gen.sv",
        rtl_line=5,
        raw_message="[75000] %Error: gen.sv:5: Assertion failed in tb.dut.g[1].a_ok: 'assert' failed.",
    )
    assert resolver.locate(event).instance == "g[1]"
