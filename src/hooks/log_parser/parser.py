"""Turn a simulator log into ``RawFailureEvent`` records.

Only run-time failures become events. Each line is classified in this order:

1. Compile-time and elaboration diagnostics: Verilator ``%Error-TAG`` /
   ``%Warning-TAG`` lines and ``file:line:col:`` messages, Icarus
   ``file:line: error|warning|sorry:``, ``syntax error`` and elaboration
   summaries, and C++ toolchain errors from a Verilator build. They are kept in
   ``LogScan.compile_diagnostics`` and never become events, whatever the custom
   rules say. An error-level one marks the build as failed: a waveform next to
   that log belongs to an earlier run, so ``parse_log`` raises
   ``BuildFailedError`` rather than return events that would slice it.
2. Custom rules from ``.waveroot.yml`` in file order; the first match wins.
3. Built-in run-time rules, written against real Verilator 5.032 and Icarus
   Verilog 12.0 output (``tests/fixtures/log_anchor/real``):

   * Verilator ``[<time>] %Error|%Fatal: <file>:<line>: Assertion failed in
     <scope>[: <message>]`` (``sim_log_sva``). Verilator prints this for a
     failed assertion and for ``$error`` / ``$fatal`` alike, gives only the
     file's base name, and appends an assertion's label to the scope;
   * Verilator ``%Error: <file>:<line>: ... did not converge`` (DIDNOTCONVERGE,
     ``sim_log_error``), which carries no time;
   * Icarus ``ERROR|FATAL: <file>:<line>: <message>`` and the following
     ``Time: <time>  Scope: <scope>`` line (``sim_log_error``), printed for
     ``$error`` / ``$fatal`` and for a failed immediate assertion alike.

4. Known run-time notes (``Verilog $stop``, including Verilator's "ignored due
   to +verilator+error+limit", ``$finish``, ``Aborting...``, and ``$warning`` /
   ``$info`` output) are skipped.
5. Any other line that looks like an error is kept in ``LogScan.unclassified``,
   so it is reported rather than dropped.

An event's ``source`` names the log record format. Which construct fired (a
concurrent or immediate assertion, or a severity task) comes from the RTL, not
the log. Times are exact: a bare tick count is converted with the configured
time unit and is left unknown (None) without one; nothing is rounded.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from pydantic import ValidationError

from src.contracts import AnchorSource, ContractError, RawFailureEvent
from src.hooks.log_parser.config import LogParserConfig, LogRule, canonical_time_unit, log_time_to_ps


class LogParseError(Exception):
    """A log record cannot be turned into a valid event."""


class BuildFailedError(LogParseError):
    """The log shows a failed compile or elaboration; no run-time result is trusted."""

    def __init__(self, diagnostics: tuple[CompileDiagnostic, ...]) -> None:
        self.diagnostics = diagnostics
        shown = "\n".join(f"  line {d.line}: {d.text}" for d in diagnostics[:5])
        more = f"\n  ... and {len(diagnostics) - 5} more" if len(diagnostics) > 5 else ""
        super().__init__(
            "the log shows a failed build, so its waveform is from an earlier run "
            f"and is not analyzed:\n{shown}{more}"
        )


class UnclassifiedLinesError(LogParseError):
    """Lines that look like errors match no rule; they are reported, not dropped."""

    def __init__(self, lines: tuple[LogLine, ...]) -> None:
        self.lines = lines
        shown = "\n".join(f"  line {entry.line}: {entry.text}" for entry in lines[:5])
        more = f"\n  ... and {len(lines) - 5} more" if len(lines) > 5 else ""
        super().__init__(
            "the log has error-looking lines that no rule recognizes; add a .waveroot.yml rule "
            f"or pass allow_unclassified=True:\n{shown}{more}"
        )


@dataclass(frozen=True, slots=True)
class LogContext:
    """What the log itself does not say. ``waveform_path`` is ``""`` when unknown."""

    test_name: str
    simulator: str
    waveform_path: str = ""
    time_unit: str | None = None  # overrides log_parser.time_unit


@dataclass(frozen=True, slots=True)
class CompileDiagnostic:
    line: int
    text: str
    error: bool
    kind: str


@dataclass(frozen=True, slots=True)
class LogLine:
    line: int
    text: str


@dataclass(frozen=True, slots=True)
class LogMatch:
    """One event and where it came from. ``line`` is the record's first log line."""

    event: RawFailureEvent
    rule: str
    line: int
    scope: str | None
    label: str | None


@dataclass(frozen=True, slots=True)
class LogScan:
    matches: tuple[LogMatch, ...]
    compile_diagnostics: tuple[CompileDiagnostic, ...]
    unclassified: tuple[LogLine, ...]
    notes: tuple[str, ...]

    @property
    def build_failed(self) -> bool:
        return any(diagnostic.error for diagnostic in self.compile_diagnostics)

    @property
    def events(self) -> tuple[RawFailureEvent, ...]:
        return tuple(match.event for match in self.matches)


@dataclass(frozen=True, slots=True)
class _Detector:
    kind: str
    regex: re.Pattern[str]
    error: bool | None  # None: Error/Warning from the "severity" group


# A source path, optionally with a Windows drive letter (C:\proj\fifo.sv).
_PATH: Final = r"(?:[A-Za-z]:)?[^\s:]+"
_FILE_LINE: Final = rf"{_PATH}:\d+"
_CPP: Final = r"(?:[A-Za-z]:)?[^\s:]+\.(?:c|cc|cpp|cxx|h|hh|hpp):\d+(?::\d+)?"
# Terminal colour codes and a byte-order mark are removed before matching; an
# event's raw_message keeps the line as written.
_ANSI: Final = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

_COMPILE: Final[tuple[_Detector, ...]] = (
    _Detector("verilator_tagged", re.compile(r"%(?P<severity>Error|Warning)-(?!DIDNOTCONVERGE:)[A-Z][A-Z0-9_]*:"), None),
    _Detector("verilator_located", re.compile(rf"%(?P<severity>Error|Warning): {_FILE_LINE}:\d+: "), None),
    _Detector("verilator_exit", re.compile(r"%Error: Exiting due to \d+ error"), True),
    _Detector(
        "verilator_setup",
        re.compile(
            r"%Error: (?:Cannot find file containing module|Specified --top-module|"
            r"Command Failed|Internal Error)"
        ),
        True,
    ),
    _Detector("icarus_error", re.compile(rf"{_FILE_LINE}: (?:error|sorry): "), True),
    _Detector("icarus_syntax", re.compile(rf"{_FILE_LINE}: syntax error\s*$"), True),
    _Detector("icarus_warning", re.compile(rf"{_FILE_LINE}: warning: "), False),
    _Detector(
        "icarus_summary",
        re.compile(r"(?:\d+ error\(s\) during elaboration\.|Elaboration failed|I give up\.)"),
        True,
    ),
    _Detector("toolchain_error", re.compile(rf"{_CPP}: (?:fatal )?error: "), True),
    _Detector("toolchain_warning", re.compile(rf"{_CPP}: warning: "), False),
    _Detector("make_error", re.compile(r"make(?:\[\d+\])?: \*\*\* .*Error \d+"), True),
    _Detector("linker_error", re.compile(r"collect2: error: "), True),
)

# Source excerpts and notes that follow a compile diagnostic.
_CONTINUATION: Final = re.compile(rf"(?:\s+\d+ \||\s+\||\s+: \.\.\.|\s+\.\.\. |{_FILE_LINE}:\s+: )")

_NOTES: Final = re.compile(
    rf"(?:%Error: {_FILE_LINE}: Verilog \$stop"
    rf"|- {_FILE_LINE}: Verilog \$finish"
    r"|Aborting\.\.\."
    r"|\[[^\]]*\] (?:%Warning|-Info): "
    rf"|-Info: {_FILE_LINE}: Verilog \$stop, ignored"
    rf"|(?:WARNING|INFO): {_FILE_LINE}: "
    r"|\s+Time: \S+\s+Scope: "
    rf"|{_FILE_LINE}: \$(?:finish|stop)(?:\(\d+\))? called at "
    r"|VCD info: "
    r"|- (?:V e r i l a t i o n|S i m u l a t i o n|Verilator: )"
    # cocotb's and GPI's own logger records ("  5375.00ns ERROR    cocotb.dut  ...",
    # "     -.--ns ERROR    gpi  ..."): testbench output, which the cocotb hook
    # captures, not a simulator failure record.
    r"|(?:-\.--|\d+(?:\.\d+)?)(?:fs|ps|ns|us|ms|s) +(?:TRACE|DEBUG|INFO|WARNING|ERROR|CRITICAL) +(?:cocotb|gpi)\b)"
)

_ERRORISH: Final = re.compile(
    r"%Error|%Fatal|\bERROR\b|\bFATAL\b|\b[Ee]rror:|Assertion failed|did not converge|DIDNOTCONVERGE"
)

BUILTIN_RULES: Final[tuple[LogRule, ...]] = (
    LogRule(
        name="verilator_assertion",
        source=AnchorSource.SIM_LOG_SVA,
        simulators=(),
        pattern=(
            r"\s*\[\s*(?P<time>[^\]\s]+(?: [munpf]?s)?)\s*\] %(?P<severity>Error|Fatal): "
            rf"(?P<file>{_PATH}):(?P<line>\d+): Assertion failed in (?P<scope>[^\s:]+)"
            r"(?::\s?(?P<message>.*))?$"
        ),
    ),
    LogRule(
        name="verilator_convergence",
        source=AnchorSource.SIM_LOG_ERROR,
        pattern=(
            # 5.032: "%Error: converge.sv:2: NBA region did not converge."
            # 5.054: "%Error-DIDNOTCONVERGE: NBA region did not converge after ..."
            rf"\s*%Error(?:-DIDNOTCONVERGE)?: (?:(?P<file>{_PATH}):(?P<line>\d+): )?"
            r"(?P<message>.*(?:did not converge|didn't (?:DC )?converge|DIDNOTCONVERGE).*)$"
        ),
    ),
    LogRule(
        name="icarus_severity",
        source=AnchorSource.SIM_LOG_ERROR,
        lines=2,
        pattern=(
            rf"\s*(?P<severity>ERROR|FATAL): (?P<file>{_PATH}):(?P<line>\d+): ?(?P<message>.*)\n"
            r"\s+Time: (?P<time>\d+)\s+Scope: (?P<scope>\S+)\s*$"
        ),
    ),
    LogRule(
        name="icarus_severity_untimed",
        source=AnchorSource.SIM_LOG_ERROR,
        pattern=rf"\s*(?P<severity>ERROR|FATAL): (?P<file>{_PATH}):(?P<line>\d+): ?(?P<message>.*)$",
    ),
)


def scan_log(text: str, context: LogContext, config: LogParserConfig | None = None) -> LogScan:
    """Classify every line of ``text``. Never raises for a failed build; see ``parse_log``."""
    settings = config if config is not None else LogParserConfig()
    rules = tuple(rule for rule in settings.rules if rule.applies_to(context.simulator)) + BUILTIN_RULES
    default_unit = context.time_unit if context.time_unit is not None else settings.time_unit
    raw_lines = text.splitlines()
    lines = [_clean(line) for line in raw_lines]

    matches: list[LogMatch] = []
    compile_diagnostics: list[CompileDiagnostic] = []
    unclassified: list[LogLine] = []
    notes: list[str] = []
    index = 0
    after_compile = False
    while index < len(lines):
        line = lines[index]
        if after_compile and _CONTINUATION.match(line):
            index += 1
            continue
        diagnostic = _compile_diagnostic(index + 1, line, raw_lines[index])
        if diagnostic is not None:
            compile_diagnostics.append(diagnostic)
            after_compile = True
            index += 1
            continue
        after_compile = False
        hit = _first_match(rules, lines, index)
        if hit is not None:
            rule, match, _ = hit
            raw_record = "\n".join(raw_lines[index : index + rule.lines])
            matches.append(_event(rule, match, raw_record, context, default_unit, index + 1, notes))
            index += rule.lines
            continue
        if not (_NOTES.match(line) or _NOTES.match(line.lstrip())) and _ERRORISH.search(line):
            unclassified.append(LogLine(index + 1, raw_lines[index]))
        index += 1
    return LogScan(tuple(matches), tuple(compile_diagnostics), tuple(unclassified), tuple(notes))


def parse_log(
    text: str,
    context: LogContext,
    config: LogParserConfig | None = None,
    *,
    allow_unclassified: bool = False,
) -> list[RawFailureEvent]:
    """The run-time failure events in ``text``, in log order.

    Raises ``BuildFailedError`` when the log shows a failed compile or
    elaboration, and ``LogParseError`` when a matched record has an invalid
    time or line. A line that looks like an error but matches no rule raises
    ``UnclassifiedLinesError`` unless ``allow_unclassified`` is set, so a
    failure in an unexpected form is never dropped silently.
    """
    scan = scan_log(text, context, config)
    if scan.build_failed:
        raise BuildFailedError(tuple(d for d in scan.compile_diagnostics if d.error))
    if scan.unclassified and not allow_unclassified:
        raise UnclassifiedLinesError(scan.unclassified)
    return list(scan.events)


def match_record(
    record: str, simulator: str, config: LogParserConfig | None = None
) -> dict[str, str] | None:
    """Named groups of the first rule that matches a whole record, such as ``raw_message``."""
    settings = config if config is not None else LogParserConfig()
    record = "\n".join(_clean(line) for line in record.splitlines())
    count = len(record.splitlines()) or 1
    rules = tuple(rule for rule in settings.rules if rule.applies_to(simulator)) + BUILTIN_RULES
    for rule in rules:
        if rule.lines != count:
            continue
        match = rule.regex.match(record)
        if match is not None:
            return {name: value for name, value in match.groupdict().items() if value is not None}
    return None


def _clean(line: str) -> str:
    return _ANSI.sub("", line).replace("\ufeff", "")


def _compile_diagnostic(number: int, line: str, raw: str) -> CompileDiagnostic | None:
    for detector in _COMPILE:
        match = detector.regex.match(line.lstrip())
        if match is None:
            continue
        error = detector.error
        if error is None:
            error = match.group("severity") == "Error"
        return CompileDiagnostic(number, raw, error, detector.kind)
    return None


def _first_match(
    rules: tuple[LogRule, ...], lines: list[str], index: int
) -> tuple[LogRule, re.Match[str], str] | None:
    for rule in rules:
        if index + rule.lines > len(lines):
            continue
        record = "\n".join(lines[index : index + rule.lines])
        match = rule.regex.match(record)
        if match is not None:
            return rule, match, record
    return None


def _event(
    rule: LogRule,
    match: re.Match[str],
    record: str,
    context: LogContext,
    default_unit: str | None,
    number: int,
    notes: list[str],
) -> LogMatch:
    groups = {name: value for name, value in match.groupdict().items() if value is not None}
    unit = rule.time_unit if rule.time_unit is not None else default_unit
    sim_time: int | None = None
    timescale_unit: str | None = None
    time_text = groups.get("time")
    if time_text is not None and time_text.strip():
        try:
            sim_time = log_time_to_ps(time_text, unit)
        except (ValueError, ContractError) as error:
            raise LogParseError(f"line {number} ({rule.name}): {error}") from error
        if sim_time is None:
            notes.append(
                f"line {number}: time {time_text.strip()!r} has no unit, so the event has no time; "
                "set log_parser.time_unit in .waveroot.yml"
            )
        elif time_text.strip().isdigit() and unit is not None:
            # Set only for a converted tick count, so a resolver can check the unit
            # against the trace; a time printed with its own unit needs none.
            timescale_unit = canonical_time_unit(unit)
    rtl_line: int | None = None
    line_text = groups.get("line")
    if line_text is not None:
        if not line_text.isdigit() or int(line_text) < 1:
            raise LogParseError(f"line {number} ({rule.name}): source line {line_text!r} is not a positive integer")
        rtl_line = int(line_text)
    signal = groups.get("signal")
    scope = groups.get("scope") or None
    label = groups.get("label") or None
    try:
        event = RawFailureEvent(
            source=rule.source,
            test_name=context.test_name,
            simulator=context.simulator,
            waveform_path=context.waveform_path,
            sim_time_ps=sim_time,
            rtl_file=groups.get("file"),
            rtl_line=rtl_line,
            scope=scope,  # verbatim (spec 17.1); Verilator 5 appends the label to it
            label=label,
            dut_signal_hints=[signal] if signal else [],
            expected_val=groups.get("expected"),
            actual_val=groups.get("actual"),
            raw_message=record,
            timescale_unit=timescale_unit,
        )
    except ValidationError as error:
        raise LogParseError(f"line {number} ({rule.name}): {error}") from error
    return LogMatch(event, rule.name, number, scope, label)
