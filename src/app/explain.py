"""``waveroot explain``: terminal triage of a WaveRoot result (Phase 2, part 3).

Reads a saved run record (``waveroot analyze --json`` or a run's
``report.json``) or a bare ``CausalReport``, and prints, in order: the failure
anchor; the causal chain from the top-ranked suspect to the failing signal,
with the value at every step; the top suspects; the suspect's RTL lines; and
any candidate assertion. ``--json`` prints the same content for CI.

Nothing here re-runs analysis or reads a waveform: the record is the evidence.
Source text is shown only when its SHA-256 matches the report, values keep
their exact bits (x and z are never turned into numbers), and times are exact
integers in picoseconds. Exit codes follow spec 8.4 (0 pass, 1 fail, 2 invalid
input or error, 3 unsupported or inconclusive), so a localized failure still
exits 1 and CI keeps treating it as a failure.
"""

from __future__ import annotations

import dataclasses

import hashlib
import json
import os
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from src.app.anchor import AnalysisInputs, AnchorInputError, AnchorOutcome, Evidence, resolve_anchor
from src.app.log_anchor import LogInputs
from src.app.service import EXIT_CODES, RECORD_NAME, load_report
from src.contracts import (
    AnalysisStatus,
    BranchStatus,
    CausalEdge,
    CausalNode,
    CausalReport,
    ComparisonMode,
    ComparisonResult,
    EdgeType,
    FailureAnchor,
    LogicValue,
    Observation,
    SourceSpan,
    SuspectLocation,
)

DEFAULT_STEPS = 5
CONTEXT_LINES = 3
TOP_SUSPECTS = 3
_PHASE = {"before": "just before the clock edge", "settled": "after the clock edge settles"}


class ExplainError(Exception):
    """The input cannot be explained (unreadable, or not a WaveRoot result)."""


@dataclass(frozen=True)
class Result:
    status: AnalysisStatus
    title: str
    case_id: str | None
    failure: FailureAnchor | None
    report: CausalReport | None
    diagnostics: tuple[tuple[str, str], ...] = ()
    evidence: Evidence | None = None  # set for explain --anchor
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Step:
    node: CausalNode
    edge_from_previous: CausalEdge | None


@dataclass(frozen=True)
class Snippet:
    state: str  # verified | mismatch | unavailable | none
    path: str | None = None
    lines: tuple[tuple[int, str, bool], ...] = ()
    note: str = ""


@dataclass(frozen=True)
class Explanation:
    result: Result
    chain: tuple[Step, ...]
    chain_omitted: int
    chain_note: str
    suspects: tuple[SuspectLocation, ...]
    snippet: Snippet
    notes: tuple[str, ...] = field(default=())

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.result.status]


# -- loading ---------------------------------------------------------------


def load(path: Path) -> Result:
    """A run record or a bare CausalReport, re-validated against the contracts."""
    try:
        text = path.read_text()
        raw = json.loads(text)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ExplainError(f"cannot read {path}: {exc}") from None
    if not isinstance(raw, dict):
        raise ExplainError(f"{path} is not a WaveRoot run record or causal report")
    try:
        if raw.get("record") == RECORD_NAME:
            load_report(path)  # validates every contract object in the record
            return _from_record(raw)
        report = CausalReport.model_validate_json(text)
    except ValueError as exc:
        raise ExplainError(f"{path} is not a valid WaveRoot result: {exc}") from None
    diagnostics = tuple((d.code, d.message) for d in report.diagnostics)
    return Result(report.status, "causal report", None, report.failure, report, diagnostics)


def _from_record(raw: dict[str, object]) -> Result:
    status = AnalysisStatus(str(raw["status"]))
    causal = raw.get("causal")
    report = CausalReport.model_validate(causal) if causal is not None else None
    failure = report.failure if report is not None else None
    if failure is None:
        comparisons = raw.get("comparisons")
        primary = raw.get("primary_mode")
        if isinstance(comparisons, dict) and isinstance(primary, str) and primary in comparisons:
            ComparisonMode(primary)
            failure = ComparisonResult.model_validate(comparisons[primary]).failure
    diagnostics: list[tuple[str, str]] = []
    entries = raw.get("diagnostics")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict):
            diagnostics.append((str(entry.get("code")), str(entry.get("message"))))
    if report is not None:
        diagnostics.extend((d.code, d.message) for d in report.diagnostics)
    case_id = raw.get("case_id")
    title = f"{case_id or '?'} {raw.get('variant') or '?'}/{raw.get('schedule') or '?'}"
    return Result(status, title, case_id if isinstance(case_id, str) else None, failure, report, tuple(diagnostics))


# -- analysis of the record ------------------------------------------------


def top_suspects(report: CausalReport | None, count: int = TOP_SUSPECTS) -> tuple[SuspectLocation, ...]:
    return tuple(sorted(report.suspects, key=lambda s: s.rank)[:count]) if report else ()


def causal_chain(report: CausalReport, max_steps: int) -> tuple[tuple[Step, ...], int, str]:
    """Shortest retained path from the top suspect's node to the anchor node,
    cause first. Pruned edges are never followed. Returns (steps, omitted, note):
    when the path is longer than ``max_steps``, the suspect is kept first and the
    steps nearest the failure are kept last (always at least the suspect and the
    failing observation); ``omitted`` counts the rest."""
    nodes = {n.id: n for n in report.nodes}
    suspects = sorted(report.suspects, key=lambda s: s.rank)
    goal = report.anchor_node_id
    if goal is None or goal not in nodes:
        return (), 0, "the report has no anchor node"
    if not suspects:
        return (Step(nodes[goal], None),), 0, "no ranked suspects; showing the failing observation only"
    start = suspects[0].node_id
    outgoing: dict[str, list[CausalEdge]] = {}
    for edge in report.edges:
        if edge.branch is not BranchStatus.PRUNED:
            outgoing.setdefault(edge.source, []).append(edge)
    came: dict[str, CausalEdge | None] = {start: None}
    queue = deque([start])
    while queue and goal not in came:
        current = queue.popleft()
        for edge in outgoing.get(current, ()):
            if edge.target not in came:
                came[edge.target] = edge
                queue.append(edge.target)
    if goal not in came:
        return (
            (Step(nodes[start], None), Step(nodes[goal], None)),
            0,
            "no retained path joins the top suspect to the failing observation in this report",
        )
    path: list[Step] = []
    cursor: str | None = goal
    while cursor is not None:
        step_edge = came[cursor]
        path.append(Step(nodes[cursor], step_edge))
        cursor = step_edge.source if step_edge is not None else None
    path.reverse()
    if len(path) <= max_steps:
        return tuple(path), 0, ""
    keep_tail = max(1, max_steps - 1)
    omitted = len(path) - 1 - keep_tail
    return (path[0], *path[-keep_tail:]), omitted, ""


def source_snippet(report: CausalReport | None, span: SourceSpan | None, rtl_root: Path | None) -> Snippet:
    """Lines around ``span`` from the analyzed file, only if its SHA-256 matches."""
    if report is None or span is None:
        return Snippet("none")
    file = next((s for s in report.sources if s.id == span.source_id), None)
    if file is None:
        return Snippet("none")
    if rtl_root is None:
        return Snippet("unavailable", file.path, note="pass --rtl-root to show the source")
    path = rtl_root / file.path
    try:
        data = path.read_bytes()
    except OSError:
        return Snippet("unavailable", file.path, note=f"{path} not found")
    if hashlib.sha256(data).hexdigest() != file.sha256:
        return Snippet(
            "mismatch", file.path,
            note=f"{path} does not match the analyzed revision (SHA-256 differs); not shown",
        )
    text = data.decode("utf-8", errors="replace").splitlines()
    first = max(1, span.line - CONTEXT_LINES)
    last = min(len(text), span.end_line + CONTEXT_LINES)
    lines = tuple((n, text[n - 1], span.line <= n <= span.end_line) for n in range(first, last + 1))
    return Snippet("verified", file.path, lines)


def explain(result: Result, *, rtl_root: Path | None, max_steps: int = DEFAULT_STEPS) -> Explanation:
    report = result.report
    notes: list[str] = list(result.notes)
    chain: tuple[Step, ...] = ()
    omitted = 0
    chain_note = ""
    if report is not None and result.status is AnalysisStatus.FAIL:
        chain, omitted, chain_note = causal_chain(report, max_steps)
        if report.truncated:
            notes.append("The backward slice was truncated: absent nodes are not evidence of irrelevance.")
    suspects = top_suspects(report)
    snippet = source_snippet(report, suspects[0].location if suspects else None, rtl_root)
    return Explanation(result, chain, omitted, chain_note, suspects, snippet, tuple(notes))


# -- formatting --------------------------------------------------------------


def format_value(value: LogicValue | None) -> str:
    """Exact bits; buses also in hex when every bit is known."""
    if value is None:
        return "not observed"
    if value.width == 1:
        return value.bits
    if set(value.bits) <= {"0", "1"}:
        return f"0x{int(value.bits, 2):0{(value.width + 3) // 4}x} ({value.width}'b{value.bits})"
    return f"{value.width}'b{value.bits} (unknown bits)"


def format_observation(o: Observation) -> str:
    return f"epoch {o.epoch} cycle {o.cycle}, {_PHASE[o.phase.value]}, {o.time_ps} ps"


def location_text(report: CausalReport, span: SourceSpan | None) -> str:
    if span is None:
        return "no source location"
    file = next((s for s in report.sources if s.id == span.source_id), None)
    where = file.path if file else span.source_id
    return f"{where}:{span.line}" if span.line == span.end_line else f"{where}:{span.line}-{span.end_line}"


class _Style:
    def __init__(self, color: bool) -> None:
        self.color = color

    def _wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def bold(self, t: str) -> str:
        return self._wrap("1", t)

    def red(self, t: str) -> str:
        return self._wrap("31", t)

    def green(self, t: str) -> str:
        return self._wrap("32", t)

    def yellow(self, t: str) -> str:
        return self._wrap("33", t)

    def dim(self, t: str) -> str:
        return self._wrap("2", t)


def render_text(ex: Explanation, *, color: bool) -> str:
    s = _Style(color)
    r = ex.result
    out: list[str] = []
    status = r.status.value.upper()
    painted = s.red(status) if r.status is AnalysisStatus.FAIL else s.green(status) if r.status is AnalysisStatus.PASS else s.yellow(status)
    out.append(f"{s.bold('WaveRoot')}  {r.title}  {painted}")

    f = r.failure
    if f is not None:
        out += ["", s.bold("First failure")]
        out.append(f"  signal    {f.signal_path}")
        out.append(f"  when      {format_observation(f.observation)}")
        out.append(f"  expected  {format_value(f.expected)}")
        out.append(f"  actual    {format_value(f.actual)}")
        out.append(f"  kind      {f.kind.value}, {f.mode.value} mode")

    report = r.report
    if r.status is AnalysisStatus.FAIL and report is None:
        out += ["", s.yellow("Not localized: this result carries no causal report.")]
    if ex.chain and report is not None:
        out += ["", s.bold("Causal chain") + s.dim("  (cause first; ranks are ordinal, not probabilities)")]
        for i, step in enumerate(ex.chain):
            if i == 1 and ex.chain_omitted:
                out.append(s.dim(f"      … {ex.chain_omitted} step(s) not shown (use --steps to see more)"))
            if step.edge_from_previous is not None:
                kind = "clock edge" if step.edge_from_previous.edge_type is EdgeType.SEQUENTIAL else "logic"
                out.append(s.dim(f"      ↓ {kind}, {step.edge_from_previous.role.value}"))
            n = step.node
            marker = "→" if n.id == report.anchor_node_id else "•"
            out.append(f"  {marker} {n.signal_path} = {format_value(n.value)}")
            out.append(s.dim(f"      {format_observation(n.observation)}; {location_text(report, n.location)}"))
        if ex.chain_note:
            out.append(s.yellow(f"  note: {ex.chain_note}"))

    if ex.suspects and report is not None:
        out += ["", s.bold("Top suspects")]
        for sus in ex.suspects:
            out.append(f"  #{sus.rank}  {location_text(report, sus.location)}")
            out.append(s.dim(f"      {sus.reason}"))

    snip = ex.snippet
    if snip.state == "verified":
        out += ["", s.bold(f"Source of suspect #1  {snip.path}") + s.dim("  (SHA-256 matches the report)")]
        for number, line, hit in snip.lines:
            text = f"  {'>' if hit else ' '} {number:4d} | {line}"
            out.append(s.yellow(text) if hit else text)
    elif snip.state in ("mismatch", "unavailable"):
        out += ["", s.yellow(f"Source of suspect #1 not shown: {snip.note}")]

    if report is not None and report.assertions:
        a = report.assertions[0]
        label = "candidate, not validated" if a.validation.value == "candidate" else a.validation.value
        out += ["", s.bold("Candidate assertion") + s.dim(f"  ({label})")]
        out += [f"  {line}" for line in a.text.splitlines()]

    for note in ex.notes:
        out += ["", s.yellow(note)]
    if r.evidence is not None:
        e = r.evidence
        out += ["", s.bold("Evidence")]
        out.append(f"  {'log      ' if e.kind == 'sim_log' else 'capture  '} {e.path}")
        out.append(f"  sha256    {e.sha256}")
        out.append(f"  kind      {e.kind}, resolved by {e.resolver}")
        if e.check_id is not None:
            out.append(f"  check     {e.check_id} (monitor-declared, unauthenticated)")
            out.append(f"  oracle    {e.expectation_origin}")
        out.append(f"  waveform  {e.waveform_path or 'none'}")
        if e.context_path is not None:
            label = "config   " if e.kind == "sim_log" else "context  "
            out.append(f"  {label} {e.context_path} (sha256 {e.context_sha256})")
    if r.diagnostics:
        out += ["", s.bold("Diagnostics")]
        out += [f"  {code}: {message}" for code, message in r.diagnostics]
    return "\n".join(out) + "\n"


def to_json(ex: Explanation) -> dict[str, object]:
    report = ex.result.report

    def dump(model: object) -> object:
        return json.loads(model.model_dump_json()) if model is not None else None  # type: ignore[attr-defined]

    return {
        "explain_version": 1,
        "status": ex.result.status.value,
        "exit_code": ex.exit_code,
        "title": ex.result.title,
        "failure": dump(ex.result.failure),
        "chain": [
            {"node": dump(step.node), "edge_from_previous": dump(step.edge_from_previous)}
            for step in ex.chain
        ],
        "chain_omitted": ex.chain_omitted,
        "chain_note": ex.chain_note or None,
        "top_suspects": [dump(s) for s in ex.suspects],
        "source": {"state": ex.snippet.state, "path": ex.snippet.path, "note": ex.snippet.note or None},
        "notes": list(ex.notes),
        "diagnostics": [{"code": c, "message": m} for c, m in ex.result.diagnostics],
        "causal": dump(report),
        "evidence": ex.result.evidence.to_json() if ex.result.evidence is not None else None,
    }


def default_rtl_root(result: Result, cwd: Path) -> Path | None:
    """Benchmark records name their case; sources are relative to its directory."""
    if result.case_id is None:
        return None
    candidate = cwd / "benchmarks" / result.case_id
    return candidate if candidate.is_dir() else None


def use_color(choice: str, stream: TextIO) -> bool:
    if choice == "always":
        return True
    if choice == "never" or os.environ.get("NO_COLOR"):
        return False
    return stream.isatty()


def load_anchor(path: Path, inputs: AnalysisInputs) -> Result:
    """Resolve a captured failure (``--anchor``) and analyze it when inputs allow."""
    try:
        outcome = resolve_anchor(path, inputs)
    except AnchorInputError as exc:
        raise ExplainError(str(exc)) from None
    return _from_outcome(outcome, f"{outcome.evidence.test_name} (anchor)")


def _from_outcome(outcome: AnchorOutcome, title: str) -> Result:
    report = outcome.report if isinstance(outcome.report, CausalReport) else None
    diagnostics = outcome.diagnostics
    if report is not None:
        diagnostics += tuple((d.code, d.message) for d in report.diagnostics)
    return Result(
        outcome.status,
        title,
        None,
        outcome.failure,
        report,
        diagnostics,
        outcome.evidence,
        outcome.notes,
    )


def load_log(log: LogInputs, inputs: AnalysisInputs) -> Result:
    """Resolve a simulator log's failure (``--log``) and analyze it."""
    from src.app.log_anchor import resolve_log

    try:
        outcome = resolve_log(log, inputs)
    except AnchorInputError as exc:
        raise ExplainError(str(exc)) from None
    return _from_outcome(outcome, f"{outcome.evidence.test_name} (log)")


def run(
    record: Path | None, *, rtl_root: Path | None, steps: int, as_json: bool, color: str,
    stdout: TextIO, stderr: TextIO, cwd: Path | None = None,
    anchor: Path | None = None, analysis: AnalysisInputs | None = None,
    log: LogInputs | None = None,
) -> int:
    try:
        if sum(x is not None for x in (record, anchor, log)) != 1:
            raise ExplainError("give exactly one of a saved RECORD, --anchor CAPTURE, or --log LOG")
        if anchor is not None or log is not None:
            inputs = analysis or AnalysisInputs()
            if rtl_root is not None:
                inputs = dataclasses.replace(inputs, rtl_root=rtl_root)
            if anchor is not None:
                result = load_anchor(anchor, inputs)
            else:
                assert log is not None
                result = load_log(log, inputs)
        else:
            assert record is not None
            result = load(record)
    except ExplainError as exc:
        print(f"waveroot explain: {exc}", file=stderr)
        return EXIT_CODES[AnalysisStatus.INVALID_INPUT]
    root = rtl_root if rtl_root is not None else default_rtl_root(result, cwd or Path.cwd())
    if root is None and result.evidence is not None and analysis is not None and analysis.rtl:
        # Source snippets are relative to the same root the analysis used.
        try:
            from src.app.anchor import rtl_sources

            root = rtl_sources(analysis.rtl)[1]
        except AnchorInputError:
            root = None
    ex = explain(result, rtl_root=root, max_steps=steps)
    if as_json:
        stdout.write(json.dumps(to_json(ex), indent=2) + "\n")
    else:
        stdout.write(render_text(ex, color=use_color(color, stdout)))
    return ex.exit_code


__all__: Sequence[str] = ("ExplainError", "explain", "load", "load_anchor", "load_log", "render_text", "run", "to_json")
