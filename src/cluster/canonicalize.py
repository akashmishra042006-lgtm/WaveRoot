"""Turn a ``CausalReport`` into a seed-invariant ``NormalizedCone`` (spec §18.2).

Everything that enters a cone comes from the top suspect's *location* and the
RTL source text, never from one run's times, cycles, node ids or data values:

* ``rtl_file``/``line_start``/``line_end``: the rank-1 suspect's source span;
* ``module_name`` and ``active_predicates``: read from a syntax-only pyslang
  parse of that source file (the enclosing module, and the line and
  normalized text of each ``if``/``case``/generate condition that encloses the
  suspect statement);
* ``statement_text``/``statement_occurrence``: the suspect span's normalized
  source and its occurrence index (the hashed stand-ins for line numbers,
  spec §18.2.3);
* ``signal_stem``: the suspect node's signal relative to the declared DUT
  trace scope (or, explicitly, with named testbench roots removed);
* ``archetype``: a fixed rule over the suspect statement's text and signal name
  (:func:`classify_archetype`).

The source file is read from the analysis source root and must still match the
SHA-256 recorded in the report; otherwise the report's line numbers cannot be
trusted and canonicalization refuses (:class:`CanonicalizationError`) instead
of guessing.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pyslang import syntax

from src.cluster.contracts import (
    ActivePredicate,
    FailureArchetype,
    NormalizedCone,
    normalize_source_text,
    statement_occurrence,
)
from src.contracts import AnalysisStatus, CausalReport, ContractError, SuspectLocation

DEFAULT_TESTBENCH_ROOTS: Final[tuple[str, ...]] = ("TOP", "tb", "tb_top")
PROFILE_DEPTH: Final = 5

__all__ = [
    "DEFAULT_TESTBENCH_ROOTS",
    "PROFILE_DEPTH",
    "CanonicalizationError",
    "SourceFacts",
    "SourceIndex",
    "canonicalize",
    "classify_archetype",
    "normalize_rtl_path",
    "declared_trace_scope",
    "relative_to_scope",
    "strip_testbench_root",
    "suspect_profile",
    "top_suspect",
]


class CanonicalizationError(ContractError):
    """A report cannot be reduced to a cone. ``code`` is stable and upper-case."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------
# Paths and signal names
# --------------------------------------------------------------------------

_DRIVE_RE: Final = re.compile(r"^([A-Za-z]):(/.*)?$")
_WSL_RE: Final = re.compile(r"^/mnt/([A-Za-z])(/.*)?$")


def _split(raw: str) -> tuple[str | None, list[str]]:
    """``(anchor, parts)``: anchor is ``None`` (relative), ``"/"`` or a drive letter."""
    text = raw.replace("\\", "/")
    anchor: str | None = None
    if m := _DRIVE_RE.match(text):
        anchor, text = m.group(1).lower(), m.group(2) or "/"
    elif m := _WSL_RE.match(text):
        anchor, text = m.group(1).lower(), m.group(2) or "/"
    elif text.startswith("/"):
        anchor = "/"
    elif re.match(r"^[A-Za-z]:", text):
        raise CanonicalizationError("PATH_UNSUPPORTED", f"drive-relative path {raw!r} is ambiguous")
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                raise CanonicalizationError("PATH_OUTSIDE_ROOT", f"{raw!r} escapes its root")
            parts.pop()
            continue
        parts.append(part)
    return anchor, parts


def normalize_rtl_path(raw: str, source_root: str | None = None) -> str:
    """A relative POSIX path for ``raw``, relative to ``source_root`` when absolute.

    Accepts POSIX, Windows (``C:\\x\\y``, ``C:/x/y``) and WSL (``/mnt/c/x/y``)
    spellings; a Windows drive and its WSL mount are the same anchor. Only the
    root is matched case-insensitively. The rest keeps its case, because the
    result is later used to open and serve the file, so ``RTL\\a.sv`` and
    ``rtl\\a.sv`` stay two spellings (callers pass one spelling per batch).
    Relative inputs are only cleaned (``./``, ``\\``, ``..``).
    """
    anchor, parts = _split(raw)
    if anchor is not None:
        if source_root is None:
            raise CanonicalizationError("PATH_OUTSIDE_ROOT", f"absolute path {raw!r} needs a source root")
        root_anchor, root_parts = _split(source_root)
        if root_anchor is None:
            raise CanonicalizationError("PATH_UNSUPPORTED", f"source root {source_root!r} must be absolute")
        fold = anchor != "/"  # a Windows drive: case-insensitive
        same_anchor = anchor == root_anchor
        prefix = parts[: len(root_parts)]
        if fold:
            matches = [p.lower() for p in prefix] == [p.lower() for p in root_parts]
        else:
            matches = prefix == root_parts
        if not same_anchor or not matches or len(parts) <= len(root_parts):
            raise CanonicalizationError("PATH_OUTSIDE_ROOT", f"{raw!r} is not under {source_root!r}")
        parts = parts[len(root_parts):]
    if not parts:
        raise CanonicalizationError("PATH_UNSUPPORTED", f"{raw!r} names no file")
    if any(":" in p for p in parts):
        raise CanonicalizationError("PATH_UNSUPPORTED", f"{raw!r} has a ':' in a path component")
    return "/".join(parts)


def declared_trace_scope(trace_scope_prefix: str, top: str, dut_instance: str) -> str:
    """The DUT's trace scope as ``waveroot analyze`` declares it:
    ``f"{trace_scope_prefix}{top}.{dut_instance}"`` (``src/app/adapters.py``).

    ``trace_scope_prefix`` is the run record's detected prefix (``""``, or a
    dotted prefix such as ``"TOP."`` from Verilator 5.020); ``top`` and
    ``dut_instance`` come from the case manifest. Part 2's batch and the tests
    use this one rule, so the scope is never rebuilt two ways.
    """
    if trace_scope_prefix and (not trace_scope_prefix.endswith(".") or trace_scope_prefix.startswith(".")):
        raise CanonicalizationError("SCOPE_UNDECLARED", f"invalid trace scope prefix {trace_scope_prefix!r}")
    parts = [*top.split("."), *dut_instance.split(".")]
    if not all(parts):
        raise CanonicalizationError("SCOPE_UNDECLARED", f"top {top!r} and DUT instance {dut_instance!r} must be set")
    return f"{trace_scope_prefix}{top}.{dut_instance}"


def relative_to_scope(signal_path: str, trace_scope: str) -> str:
    """``signal_path`` relative to the declared DUT ``trace_scope``:
    ``tb.dut.wptr`` under ``tb.dut`` -> ``wptr``.

    The scope is what the analysis declared (``analyze``: the recorded trace
    prefix plus the manifest's top and DUT instance; ``explain``:
    ``--trace-scope``), never inferred from names (spec §17.2). A signal outside
    it is refused (``SIGNAL_OUTSIDE_SCOPE``).
    """
    prefix = trace_scope + "."
    if not signal_path.startswith(prefix) or len(signal_path) == len(prefix):
        raise CanonicalizationError(
            "SIGNAL_OUTSIDE_SCOPE", f"{signal_path!r} is not inside the declared trace scope {trace_scope!r}"
        )
    return signal_path[len(prefix):]


def strip_testbench_root(
    signal_path: str, roots: Sequence[str] = DEFAULT_TESTBENCH_ROOTS, *, unnamed_root: str | None = None
) -> str:
    """Explicit fallback when no trace scope is declared: remove leading
    components named in ``roots`` (and ``unnamed_root``): ``TOP.tb.dut.x`` ->
    ``dut.x``.

    Name matching can be wrong (a design instance named ``tb`` loses a level; a
    testbench top named ``top`` keeps one), so callers pass ``roots`` on
    purpose; ``sign_report`` strips nothing by name unless asked. Only leading
    components are removed, and never the last one.
    """
    strip = set(roots) | ({unnamed_root} if unnamed_root else set())
    parts = signal_path.split(".")
    while len(parts) > 1 and parts[0] in strip:
        parts.pop(0)
    return ".".join(parts)


# --------------------------------------------------------------------------
# Source facts (syntax only, no elaboration)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceFacts:
    module_name: str
    predicates: tuple[tuple[int, str], ...]  # (line, normalized condition text), by line
    is_condition: bool
    statement_text: str  # normalized (contract's normalize_source_text)
    statement_occurrence: int


_MODULE_KINDS: Final = {
    syntax.SyntaxKind.ModuleDeclaration,
    syntax.SyntaxKind.InterfaceDeclaration,
    syntax.SyntaxKind.ProgramDeclaration,
}


@dataclass(frozen=True)
class _Region:
    header: tuple[int, int]  # [start, end) of the condition header (keyword .. body)
    body: tuple[int, int]  # [start, end) of everything the condition controls
    predicate: tuple[int, int]  # [start, end) of the condition expression


class _ParsedSource:
    """Plain-Python facts from one syntax-only parse. No pyslang object is kept,
    so a warm ``SourceIndex`` pickles into ``ProcessPoolExecutor`` workers."""

    def __init__(self, data: bytes, name: str) -> None:
        self.text = data.decode("utf-8", errors="replace")
        # pyslang offsets index the UTF-8 encoding of the text it was given. For
        # valid UTF-8 that is ``data``; otherwise every replaced byte changes the
        # length, so slice and count lines in the re-encoded text, never ``data``.
        self.data = self.text.encode("utf-8")
        self.modules: list[tuple[int, int, str]] = []
        self.regions: list[_Region] = []
        syntax.SyntaxTree.fromText(self.text, name).root.visit(self._visit)
        self.line_starts = [0]
        for i, byte in enumerate(self.data):
            if byte == 0x0A:
                self.line_starts.append(i + 1)

    @staticmethod
    def _range(node: syntax.SyntaxNode) -> tuple[int, int]:
        r = node.sourceRange
        return r.start.offset, r.end.offset

    def line_of(self, offset: int) -> int:
        lo, hi = 0, len(self.line_starts)
        while lo + 1 < hi:
            mid = (lo + hi) // 2
            if self.line_starts[mid] <= offset:
                lo = mid
            else:
                hi = mid
        return lo + 1

    def _visit(self, node: syntax.SyntaxNode) -> None:
        if isinstance(node, syntax.ModuleDeclarationSyntax) and node.kind in _MODULE_KINDS:
            start, end = self._range(node)
            self.modules.append((start, end, node.header.name.valueText))
        elif isinstance(node, syntax.ConditionalStatementSyntax):
            start, end = self._range(node)
            body = self._range(node.statement)[0]
            self.regions.append(_Region((start, body), (body, end), self._range(node.predicate)))
        elif isinstance(node, syntax.IfGenerateSyntax):
            start, end = self._range(node)
            body = self._range(node.block)[0]
            self.regions.append(_Region((start, body), (body, end), self._range(node.condition)))
        elif isinstance(node, (syntax.CaseStatementSyntax, syntax.CaseGenerateSyntax)):
            start, end = self._range(node)
            items = list(node.items)
            body = self._range(items[0])[0] if items else end
            expr = node.expr if isinstance(node, syntax.CaseStatementSyntax) else node.condition
            self.regions.append(_Region((start, body), (body, end), self._range(expr)))

    def facts(self, line_start: int, line_end: int) -> SourceFacts:
        if not 1 <= line_start <= line_end <= len(self.line_starts):
            raise CanonicalizationError("SOURCE_CHANGED", f"lines {line_start}-{line_end} are outside the file")
        begin = self.line_starts[line_start - 1]
        stop = self.line_starts[line_end] if line_end < len(self.line_starts) else len(self.data)
        lines = self.data[begin:stop]
        offset = begin + (len(lines) - len(lines.lstrip()))
        # `else if (...)` and `end else if (...)` (optionally `end : label`): the
        # line's statement is the nested `if`, not the closing `end` or the else.
        if m := re.match(rb"(?:end\b\s*(?::\s*[A-Za-z_]\w*\s*)?)?else\s+(?=if\b)", lines.lstrip()):
            offset += m.end()
        enclosing = [m for m in self.modules if m[0] <= offset < m[1]]
        if not enclosing:
            raise CanonicalizationError("NO_ENCLOSING_MODULE", f"line {line_start} is not inside a module")
        module = max(enclosing, key=lambda m: m[0])[2]
        enclosing_conditions = sorted(
            {r.predicate for r in self.regions if r.body[0] <= offset < r.body[1]}
        )
        by_line: dict[int, str] = {}
        for start_off, end_off in enclosing_conditions:
            text = normalize_source_text(self.data[start_off:end_off].decode("utf-8", errors="replace"))
            line = self.line_of(start_off)
            # Two conditions on one line (rare): keep both texts, in source order.
            by_line[line] = f"{by_line[line]} ; {text}" if line in by_line else text
        is_condition = any(r.header[0] <= offset < r.header[1] for r in self.regions)
        statement = normalize_source_text(lines.decode("utf-8", errors="replace"))
        if not statement:
            raise CanonicalizationError("SOURCE_CHANGED", f"lines {line_start}-{line_end} hold no source text")
        occurrence = statement_occurrence(self.text, line_start, statement)
        return SourceFacts(module, tuple(sorted(by_line.items())), is_condition, statement, occurrence)


class SourceIndex:
    """Reads and parses RTL sources under ``source_root``, verified by SHA-256.

    One instance can serve a whole batch: each ``(path, sha256)`` is parsed once.
    """

    def __init__(self, source_root: Path) -> None:
        self.source_root = Path(source_root)
        self._parsed: dict[tuple[str, str], _ParsedSource] = {}

    def facts(self, path: str, sha256: str, line_start: int, line_end: int) -> SourceFacts:
        key = (path, sha256)
        parsed = self._parsed.get(key)
        if parsed is None:
            file = self.source_root / path
            try:
                data = file.read_bytes()
            except OSError as error:
                raise CanonicalizationError("SOURCE_UNAVAILABLE", f"cannot read {path!r}: {error}") from error
            if hashlib.sha256(data).hexdigest() != sha256:
                raise CanonicalizationError(
                    "SOURCE_CHANGED", f"{path!r} no longer matches the analyzed source (SHA-256 differs)"
                )
            parsed = self._parsed[key] = _ParsedSource(data, path)
        return parsed.facts(line_start, line_end)


# --------------------------------------------------------------------------
# Archetype
# --------------------------------------------------------------------------

# A based literal with an X/Z digit (``4'bx1z0``, ``8'hzz``) or an unsized
# ``'x``/``'z``. ``?`` is not counted: in ``casez`` labels it is a wildcard, and
# ``2'b11?a:b`` is a ternary.
_XZ_LITERAL: Final = re.compile(r"'[sS]?(?:[bBoOhHdD][0-9a-fA-F_xXzZ?]*[xXzZ]|[xXzZ](?![0-9A-Za-z_]))")
# Name rules match whole ``_``-separated segments (an optional ``r``/``w``
# read/write prefix for pointers and counters), so ``freq``, ``feedback``,
# ``account`` or ``detail`` do not match.
_COUNTER_NAME: Final = re.compile(
    r"(?:^|_)[rw]?(?:ptr|cnt|count|counter|addr|idx|index|head|tail)(?:_|\d|$)", re.IGNORECASE
)
_HANDSHAKE_NAME: Final = re.compile(
    r"(?:^|_)(?:valid|ready|ack|req|full|empty|stall|grant|busy)(?:_|\d|$)", re.IGNORECASE
)
_ARITH: Final = re.compile(r"(\+|\*|<<|(?<![<=!>])-(?!>))")


def classify_archetype(signal_leaf: str, statement_text: str, *, is_condition: bool) -> FailureArchetype:
    """A fixed, data-independent rule (first match wins).

    1. ``x_propagation``: the statement contains an X/Z literal (``'x``,
       ``4'bx1z0``; not a ``casez`` ``?`` wildcard).
    2. ``control_branch``: the suspect is itself an ``if``/``case`` condition.
    3. ``counter_or_ptr_wrap``: a ``_``-separated segment of the driven
       signal's name is a pointer or counter name (``wptr``, ``rd_cnt``), or
       the statement increments/decrements its own target.
    4. ``handshake_drop``: a segment names a handshake/flow flag (``s_ready``).
    5. ``arithmetic_overflow``: the right-hand side uses ``+``, ``-``, ``*`` or ``<<``.
    6. ``unknown`` otherwise.
    """
    text = statement_text
    if _XZ_LITERAL.search(text):
        return FailureArchetype.X_PROPAGATION
    if is_condition:
        return FailureArchetype.CONTROL_BRANCH
    leaf = re.sub(r"\[.*$", "", signal_leaf)
    self_step = re.search(rf"\b{re.escape(leaf)}\b[^;=<]*(<=|=)\s*{re.escape(leaf)}\b\s*[-+]", text)
    if _COUNTER_NAME.search(leaf) or self_step:
        return FailureArchetype.COUNTER_OR_PTR_WRAP
    if _HANDSHAKE_NAME.search(leaf):
        return FailureArchetype.HANDSHAKE_DROP
    rhs = re.split(r"<=|(?<![=!<>])=(?!=)", text, maxsplit=1)
    if len(rhs) == 2 and _ARITH.search(re.sub(r"\[[^\]]*\]", "", rhs[1])):
        return FailureArchetype.ARITHMETIC_OVERFLOW
    return FailureArchetype.UNKNOWN


# --------------------------------------------------------------------------
# Report -> cone
# --------------------------------------------------------------------------


def top_suspect(report: CausalReport) -> SuspectLocation:
    """The rank-1 suspect, which must have a source location."""
    if report.status is not AnalysisStatus.FAIL or not report.suspects:
        raise CanonicalizationError("NOT_LOCALIZED", f"a {report.status.value} report without suspects")
    first = min(report.suspects, key=lambda s: s.rank)
    if first.location is None:
        raise CanonicalizationError("TOP_SUSPECT_UNLOCATED", "the rank-1 suspect has no source location")
    return first


def suspect_profile(report: CausalReport, depth: int = PROFILE_DEPTH) -> frozenset[tuple[str, int]]:
    """``(file, line)`` of the top ``depth`` located suspects, for near-duplicate merging."""
    paths = {s.id: s.path for s in report.sources}
    located = sorted((s for s in report.suspects if s.location is not None), key=lambda s: s.rank)
    return frozenset(
        (paths[s.location.source_id], s.location.line) for s in located[:depth] if s.location is not None
    )


def canonicalize(
    report: CausalReport,
    sources: SourceIndex,
    *,
    trace_scope: str | None = None,
    testbench_roots: Iterable[str] = (),
    unnamed_root: str | None = None,
) -> NormalizedCone:
    """``signal_stem`` is relative to ``trace_scope`` when one is declared;
    otherwise only ``unnamed_root`` and the explicitly passed
    ``testbench_roots`` are stripped."""
    suspect = top_suspect(report)
    location = suspect.location
    assert location is not None  # checked by top_suspect
    source = next(s for s in report.sources if s.id == location.source_id)  # contract-checked
    rtl_file = normalize_rtl_path(source.path)
    facts = sources.facts(source.path, source.sha256, location.line, location.end_line)
    node = next(n for n in report.nodes if n.id == suspect.node_id)  # contract-checked
    if trace_scope is not None:
        stem = relative_to_scope(node.signal_path, trace_scope)
    else:
        stem = strip_testbench_root(node.signal_path, tuple(testbench_roots), unnamed_root=unnamed_root)
    archetype = classify_archetype(stem.rsplit(".", 1)[-1], facts.statement_text, is_condition=facts.is_condition)
    return NormalizedCone(
        rtl_file=rtl_file,
        line_start=location.line,
        line_end=location.end_line,
        module_name=facts.module_name,
        signal_stem=stem,
        statement_text=facts.statement_text,
        statement_occurrence=facts.statement_occurrence,
        active_predicates=tuple(ActivePredicate(line=line, text=text) for line, text in facts.predicates),
        archetype=archetype,
    )
