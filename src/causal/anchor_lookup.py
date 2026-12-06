"""Locate the assertion or severity task behind a simulator's ``file:line`` report.

``AssertionIndex.build`` elaborates SystemVerilog with ``pyslang`` (the slang
front end, bound to Python with nanobind) and records every site in the
analyzed top instance, and the instances below it, that can make a simulator
print a runtime failure:

* concurrent assertions (``assert property``);
* immediate and deferred assertions (``assert``, ``assert #0``, ``assert final``);
* ``$error`` and ``$fatal`` calls outside an assertion's action blocks.

For each site it keeps the asserted expression, every signal the expression
reads, the clocking event, and, when the expression has one of a few simple
forms, the single signal value the expression requires (``check``).

``find`` matches a report against the sites and never guesses:

* A file name matches a source by its trailing path components, because
  Verilator 5 prints only the base name. Several matching sources all count.
* A line matches every site whose source range contains it. Verilator 5
  reports an assertion at the line of its fail-action call when it has one and
  at its first line otherwise, so the whole statement range is searched.
* Code expanded from a macro is matched where the macro is used (its expansion
  location); the macro definition is searched only when no usage matches. A
  site in an ``include`` file is matched in that file.

Several matching sites, for example one module instantiated twice, are all
returned. The caller narrows them with the scope the simulator reported.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePath, PureWindowsPath
from typing import Final

import pyslang
from pyslang import ast, syntax

from src.causal import fourstate as fs


class AnchorLookupError(Exception):
    """The sources cannot be elaborated, or a report names no indexed source."""


class SiteKind(StrEnum):
    CONCURRENT = "concurrent_assertion"
    IMMEDIATE = "immediate_assertion"
    SEVERITY_TASK = "severity_task"


class EdgeKind(StrEnum):
    POSEDGE = "posedge"
    NEGEDGE = "negedge"
    BOTH = "edge"


@dataclass(frozen=True, slots=True)
class SignalRef:
    """A signal read by a site. ``path`` is relative to the analyzed top instance."""

    path: str
    width: int


@dataclass(frozen=True, slots=True)
class ClockEvent:
    """The clocking event of a site. ``signal`` is relative to the analyzed top instance."""

    signal: str
    edge: EdgeKind


@dataclass(frozen=True, slots=True)
class Check:
    """The failed expression required ``signal == expected`` (bits, left bit first)."""

    signal: SignalRef
    expected: str


@dataclass(frozen=True, slots=True)
class AssertionSite:
    """One construct that can report a runtime failure.

    ``instance`` is the instance path relative to the analyzed top instance
    (``""`` for the top itself). ``file`` is relative to the source root when the
    file lies inside it. ``line`` and ``end_line`` are the expanded source range.
    ``expression`` is the asserted property or expression; for a severity task it
    is the condition of the enclosing ``if`` statements that reach the call.
    ``check`` is None when the expression is not a single-signal comparison, and
    ``check_note`` then says why.
    """

    kind: SiteKind
    label: str | None
    instance: str
    file: str
    line: int
    end_line: int
    expression: str
    signals: tuple[SignalRef, ...]
    clock: ClockEvent | None
    disable_iff: str | None
    implication: str | None
    antecedent: str | None
    check: Check | None
    check_note: str | None
    task: str | None
    macro: str | None
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Lines:
    file_key: str
    first: int
    last: int

    def contains(self, keys: frozenset[str], line: int) -> bool:
        return self.file_key in keys and self.first <= line <= self.last


@dataclass(frozen=True, slots=True)
class _Record:
    site: AssertionSite
    expanded: _Lines
    original: _Lines | None


_SEVERITY_TASKS: Final = frozenset({"$error", "$fatal"})
_ADVANCE: Final = ast.VisitAction.Advance
_SKIP: Final = ast.VisitAction.Skip
_LocationKey = tuple[int, int]
_Scope = ast.InstanceSymbol | ast.GenerateBlockSymbol


class AssertionIndex:
    """Failure sites of one elaborated design, searchable by ``file:line``."""

    def __init__(
        self,
        top_instance: str,
        records: Sequence[_Record],
        files: dict[str, str],
    ) -> None:
        self._top = top_instance
        self._records = tuple(records)
        self._files = dict(files)  # file key -> full path

    @property
    def top_instance(self) -> str:
        """Elaborated name of the analyzed top instance, for example ``fifo_chk``."""
        return self._top

    @property
    def sites(self) -> tuple[AssertionSite, ...]:
        return tuple(record.site for record in self._records)

    @classmethod
    def build(
        cls,
        files: Sequence[Path | str],
        *,
        root: Path | str,
        top: str | None = None,
        include_dirs: Sequence[Path | str] = (),
        defines: Sequence[str] = (),
    ) -> AssertionIndex:
        """Elaborate ``files`` and index the failure sites under the top instance ``top``.

        ``defines`` are ``NAME`` or ``NAME=VALUE`` strings. ``top`` is elaborated as
        the root even if another module in the sources instantiates it, so a DUT
        can be analyzed from a file that also holds its testbench. It may be
        omitted when the sources elaborate to exactly one top-level module. Raises
        ``AnchorLookupError`` for a missing file, an elaboration error, or an
        unresolved top module.
        """
        root_path = Path(root).resolve()
        paths: list[Path] = []
        for entry in files:
            path = Path(entry).resolve()
            if not path.is_file():
                raise AnchorLookupError(f"source file not found: {entry}")
            paths.append(path)
        if not paths:
            raise AnchorLookupError("no source files were given")

        options = pyslang.parsing.PreprocessorOptions()
        options.predefines = list(defines)
        options.additionalIncludePaths = [str(Path(d).resolve()) for d in include_dirs]
        compilation_options = ast.CompilationOptions()
        if top is not None:
            # Elaborate ``top`` as the root even when a testbench in the sources instantiates it.
            compilation_options.topModules = {top}
        bag = pyslang.Bag([options, compilation_options])
        manager = pyslang.SourceManager()
        compilation = ast.Compilation(bag)
        for path in sorted(paths):
            compilation.addSyntaxTree(syntax.SyntaxTree.fromFile(str(path), manager, bag))

        engine = pyslang.DiagnosticEngine(manager)
        errors = [
            f"{manager.getFileName(d.location)}:{manager.getLineNumber(d.location)}: "
            f"{engine.formatMessage(d)}"
            for d in compilation.getAllDiagnostics()
            if d.isError()
        ]
        if errors:
            raise AnchorLookupError("SystemVerilog elaboration failed:\n" + "\n".join(errors))

        instances = list(compilation.getRoot().topInstances)
        names = ", ".join(sorted(candidate.name for candidate in instances)) or "none"
        if top is None:
            if len(instances) != 1:
                raise AnchorLookupError(f"expected exactly one top module, found: {names}")
            instance = instances[0]
        else:
            matches = [candidate for candidate in instances if candidate.name == top]
            if not matches:
                raise AnchorLookupError(f"top module {top!r} not found among top instances: {names}")
            instance = matches[0]

        collector = _Collector(manager, root_path, instance.hierarchicalPath)
        records = collector.run(instance)
        return cls(instance.hierarchicalPath, records, collector.files)

    def find(self, file: str, line: int) -> tuple[AssertionSite, ...]:
        """Every site that a report of ``file:line`` can denote (possibly none).

        Raises ``AnchorLookupError`` when ``file`` names no source that holds a
        site. Expansion locations are searched first; macro definitions only
        when no expansion location matches.
        """
        keys = self._match_file(file)
        hits = [record.site for record in self._records if record.expanded.contains(keys, line)]
        if not hits:
            hits = [
                record.site
                for record in self._records
                if record.original is not None and record.original.contains(keys, line)
            ]
        return tuple(hits)

    def _match_file(self, reported: str) -> frozenset[str]:
        text = reported.strip()
        if not text:
            raise AnchorLookupError("the report names no source file")
        reported_path = PureWindowsPath(text) if "\\" in text else PurePath(text)
        if reported_path.is_absolute():
            key = os.path.normcase(str(Path(text).resolve()))
            matched = frozenset({key} & self._files.keys())
        else:
            parts = tuple(
                os.path.normcase(part) for part in reported_path.parts if part not in ("", ".")
            )
            if not parts or ".." in parts:
                raise AnchorLookupError(f"cannot match source file name {reported!r}")
            matched = frozenset(
                key
                for key, full in self._files.items()
                if tuple(os.path.normcase(p) for p in PurePath(full).parts[-len(parts):]) == parts
            )
        if not matched:
            known = ", ".join(sorted(PurePath(full).name for full in self._files.values())) or "none"
            raise AnchorLookupError(
                f"{reported!r} matches no source file with an assertion or severity task "
                f"(sources with sites: {known})"
            )
        return matched


# --------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------


@dataclass(slots=True)
class _Found:
    assertions: list[ast.Statement]
    calls: list[ast.CallExpression]
    blocks: list[ast.ProceduralBlockSymbol]
    conditionals: list[ast.ConditionalStatement]


class _Collector:
    def __init__(self, manager: pyslang.SourceManager, root: Path, top_path: str) -> None:
        self._manager = manager
        self._root = root
        self._prefix = f"{top_path}."
        self._top = top_path
        self.files: dict[str, str] = {}

    def run(self, top: ast.InstanceSymbol) -> list[_Record]:
        records: list[_Record] = []
        pending: list[_Scope] = [top]
        while pending:
            scope = pending.pop(0)
            records.extend(self._instance(scope, pending))
        return records

    def _instance(self, scope: _Scope, pending: list[_Scope]) -> list[_Record]:
        """Sites directly in ``scope``: an instance, or a generate block inside one.

        Each instantiated generate block (``g[0]``, ``genblk1``) is its own scope,
        so a site in a generate loop gets the path the simulator prints for it
        (``dut.g[0]``). A generate branch that is not instantiated never runs and
        is skipped.
        """
        found = _Found([], [], [], [])
        root_path = scope.hierarchicalPath

        def visit(node: object) -> ast.VisitAction:
            if isinstance(node, ast.InstanceSymbol):
                pending.append(node)
                return _SKIP
            if isinstance(node, ast.GenerateBlockSymbol) and node.hierarchicalPath != root_path:
                if not node.isUninstantiated:
                    pending.append(node)
                return _SKIP
            if isinstance(node, (ast.ConcurrentAssertionStatement, ast.ImmediateAssertionStatement)):
                found.assertions.append(node)
            elif isinstance(node, ast.CallExpression):
                if node.isSystemCall and node.subroutineName in _SEVERITY_TASKS:
                    found.calls.append(node)
            elif isinstance(node, ast.ProceduralBlockSymbol):
                found.blocks.append(node)
            elif isinstance(node, ast.ConditionalStatement):
                found.conditionals.append(node)
            return _ADVANCE

        if isinstance(scope, ast.InstanceSymbol):
            scope.body.visit(visit)
        else:
            if scope.isUninstantiated:
                return []
            scope.visit(visit)
        relative = "" if root_path == self._top else self._relative(root_path)
        if relative is None:
            return []

        in_actions: set[_LocationKey] = set()
        for statement in found.assertions:
            for action in (statement.ifTrue, statement.ifFalse):  # type: ignore[attr-defined]
                if action is not None:
                    in_actions |= _call_keys(action)

        records = [self._assertion(statement, relative, found) for statement in found.assertions]
        for call in found.calls:
            if _key(call.sourceRange.start) not in in_actions:
                records.append(self._severity(call, relative, found))
        return [record for record in records if record is not None]

    # ---- sites ------------------------------------------------------------

    def _assertion(self, statement: ast.Statement, instance: str, found: _Found) -> _Record | None:
        lines = self._lines(statement.sourceRange)
        if lines is None:
            return None
        notes: list[str] = []
        clock: ClockEvent | None = None
        disable: str | None = None
        implication: str | None = None
        antecedent: str | None = None
        check: Check | None = None
        check_note: str | None = None

        if isinstance(statement, ast.ConcurrentAssertionStatement):
            kind = SiteKind.CONCURRENT
            prop = statement.propertySpec
            expression = _text(prop)
            if isinstance(prop, ast.ClockingAssertionExpr):
                clock = self._clock(prop.clocking, notes)
                prop = prop.expr
            else:
                clock = self._block_clock(lines, found, notes)
                if clock is None:
                    notes.append("the property names no clocking event; default clocking is not read")
            if isinstance(prop, ast.DisableIffAssertionExpr):
                disable = _text(prop.condition)
                prop = prop.expr
            if isinstance(prop, ast.BinaryAssertionExpr) and prop.op in _IMPLICATIONS:
                implication = _IMPLICATIONS[prop.op]
                antecedent = _text(prop.left)
                prop = prop.right
            if isinstance(prop, ast.SimpleAssertionExpr) and prop.repetition is None:
                check, check_note = self._check(prop.expr)
            else:
                check_note = f"the property {_text(prop)!r} is a sequence, not a boolean expression"
            exclude: set[_LocationKey] = set()
            for action in (statement.ifTrue, statement.ifFalse):
                if action is not None:
                    exclude |= _value_keys(action)
            signals = self._signals(statement, exclude, notes)
        else:
            assert isinstance(statement, ast.ImmediateAssertionStatement)
            kind = SiteKind.IMMEDIATE
            expression = _text(statement.cond)
            clock = self._block_clock(lines, found, notes)
            check, check_note = self._check(statement.cond)
            signals = self._signals(statement.cond, set(), notes)

        return _Record(
            AssertionSite(
                kind=kind,
                label=_label(statement),
                instance=instance,
                file=self._display(lines.file_key),
                line=lines.first,
                end_line=lines.last,
                expression=expression,
                signals=signals,
                clock=clock,
                disable_iff=disable,
                implication=implication,
                antecedent=antecedent,
                check=check,
                check_note=check_note,
                task=None,
                macro=self._macro(statement.sourceRange.start),
                notes=tuple(notes),
            ),
            lines,
            self._original_lines(statement.sourceRange, lines),
        )

    def _severity(self, call: ast.CallExpression, instance: str, found: _Found) -> _Record | None:
        lines = self._lines(call.sourceRange)
        if lines is None:
            return None
        notes: list[str] = []
        guards: list[str] = []
        exclude: set[_LocationKey] = set()
        guard_signals: list[SignalRef] = []
        for conditional in found.conditionals:
            true_lines = self._lines(conditional.ifTrue.sourceRange)
            false = conditional.ifFalse
            false_lines = self._lines(false.sourceRange) if false is not None else None
            taken: bool | None = None
            if true_lines is not None and _inside(lines, true_lines):
                taken = True
            elif false_lines is not None and _inside(lines, false_lines):
                taken = False
            if taken is None:
                continue
            for condition in conditional.conditions:
                text = _text(condition.expr)
                guards.append(text if taken else f"!({text})")
                guard_signals.extend(self._signals(condition.expr, exclude, notes))
        signals: dict[str, SignalRef] = {}
        for ref in guard_signals:
            signals.setdefault(ref.path, ref)
        return _Record(
            AssertionSite(
                kind=SiteKind.SEVERITY_TASK,
                label=None,
                instance=instance,
                file=self._display(lines.file_key),
                line=lines.first,
                end_line=lines.last,
                expression=" && ".join(guards) if guards else "",
                signals=tuple(signals.values()),
                clock=self._block_clock(lines, found, notes),
                disable_iff=None,
                implication=None,
                antecedent=None,
                check=None,
                check_note=(
                    f"{call.subroutineName} reports a condition the code tested, "
                    "not a signal value it requires"
                ),
                task=call.subroutineName,
                macro=self._macro(call.sourceRange.start),
                notes=tuple(notes),
            ),
            lines,
            self._original_lines(call.sourceRange, lines),
        )

    # ---- expressions ------------------------------------------------------

    def _check(self, expression: ast.Expression) -> tuple[Check | None, str | None]:
        """The single signal value ``expression`` requires, for ``s``, ``!s``, ``s == C``."""
        text = _text(expression)
        unsupported = (
            f"{text!r} is not a single-signal check (supported: s, !s, ~s, s == C, "
            "s === C, where s is one signal and C a fully known constant)"
        )
        bare = _strip(expression)
        signal = self._signal_ref(bare)
        if signal is not None:
            if signal.width != 1:
                return None, f"{text!r} tests a {signal.width}-bit value for nonzero"
            return Check(signal, "1"), None
        if isinstance(bare, ast.UnaryExpression) and bare.op in (
            ast.UnaryOperator.LogicalNot,
            ast.UnaryOperator.BitwiseNot,
        ):
            operand = self._signal_ref(_strip(bare.operand))
            if operand is not None and operand.width == 1:
                return Check(operand, "0"), None
            return None, unsupported
        if isinstance(bare, ast.BinaryExpression) and bare.op in (
            ast.BinaryOperator.Equality,
            ast.BinaryOperator.CaseEquality,
        ):
            for side, other in ((bare.left, bare.right), (bare.right, bare.left)):
                ref = self._signal_ref(_strip(side))
                if ref is None:
                    continue
                constant = _constant_bits(other)
                if constant is None:
                    continue
                signed = bool(_strip(side).type.canonicalType.isSigned)
                expected = constant[-ref.width :] if len(constant) >= ref.width else None
                if expected is None or "x" in expected or "z" in expected:
                    return None, f"the constant in {text!r} is not a fully known {ref.width}-bit value"
                if fs.resize(fs.Vec(expected, signed), len(constant)).bits != constant:
                    return None, f"no {ref.width}-bit value of {ref.path} can equal the constant in {text!r}"
                return Check(ref, expected), None
        return None, unsupported

    def _signal_ref(self, expression: ast.Expression) -> SignalRef | None:
        if not isinstance(expression, (ast.NamedValueExpression, ast.HierarchicalValueExpression)):
            return None
        symbol = expression.symbol
        if not isinstance(symbol, (ast.VariableSymbol, ast.NetSymbol)):
            return None
        if isinstance(symbol, ast.LocalAssertionVarSymbol):
            return None
        canonical = symbol.type.canonicalType
        if not canonical.isIntegral or canonical.bitWidth < 1:
            return None
        relative = self._relative(symbol.hierarchicalPath)
        if relative is None:
            return None
        return SignalRef(relative, canonical.bitWidth)

    def _signals(
        self, node: ast.Statement | ast.Expression, exclude: set[_LocationKey], notes: list[str]
    ) -> tuple[SignalRef, ...]:
        refs: dict[str, SignalRef] = {}

        def visit(item: object) -> ast.VisitAction:
            if isinstance(item, (ast.NamedValueExpression, ast.HierarchicalValueExpression)):
                if _key(item.sourceRange.start) in exclude:
                    return _ADVANCE
                symbol = item.symbol
                if isinstance(symbol, (ast.VariableSymbol, ast.NetSymbol)) and not isinstance(
                    symbol, ast.LocalAssertionVarSymbol
                ):
                    ref = self._signal_ref(item)
                    if ref is not None:
                        refs.setdefault(ref.path, ref)
                    else:
                        note = (
                            f"{symbol.hierarchicalPath} is read but is outside the analyzed top "
                            "instance or is not an integral signal"
                        )
                        if note not in notes:
                            notes.append(note)
            return _ADVANCE

        node.visit(visit)
        return tuple(refs.values())

    def _clock(self, timing: ast.TimingControl, notes: list[str]) -> ClockEvent | None:
        if not isinstance(timing, ast.SignalEventControl):
            notes.append(f"clocking event {_text(timing)!r} is not a single signal edge")
            return None
        if timing.iffCondition is not None:
            notes.append(f"clocking event {_text(timing)!r} is gated by iff")
            return None
        ref = self._signal_ref(_strip(timing.expr))
        if ref is None or ref.width != 1:
            notes.append(f"clocking event {_text(timing)!r} does not name a one-bit signal")
            return None
        edge = {
            ast.EdgeKind.PosEdge: EdgeKind.POSEDGE,
            ast.EdgeKind.NegEdge: EdgeKind.NEGEDGE,
            ast.EdgeKind.BothEdges: EdgeKind.BOTH,
        }.get(timing.edge)
        if edge is None:
            notes.append(f"clocking event {_text(timing)!r} names no edge")
            return None
        return ClockEvent(ref.path, edge)

    def _block_clock(self, lines: _Lines, found: _Found, notes: list[str]) -> ClockEvent | None:
        """The timing control of the innermost procedural block around ``lines``."""
        best: tuple[int, ast.ProceduralBlockSymbol] | None = None
        for block in found.blocks:
            block_lines = self._lines(block.body.sourceRange)
            if block_lines is None or not _inside(lines, block_lines):
                continue
            span = block_lines.last - block_lines.first
            if best is None or span < best[0]:
                best = (span, block)
        if best is None:
            return None
        body = best[1].body
        if isinstance(body, ast.TimedStatement):
            return self._clock(body.timing, notes)
        notes.append(f"the enclosing {best[1].procedureKind.name} block has no clocking event")
        return None

    # ---- locations --------------------------------------------------------

    def _relative(self, path: str) -> str | None:
        return path[len(self._prefix) :] if path.startswith(self._prefix) else None

    def _file_key(self, location: pyslang.SourceLocation) -> str | None:
        try:
            full = self._manager.getFullPath(location.buffer)
        except (RuntimeError, ValueError):
            return None
        if not str(full):
            return None
        resolved = str(Path(full).resolve())
        key = os.path.normcase(resolved)
        self.files.setdefault(key, resolved)
        return key

    def _span(self, start: pyslang.SourceLocation, end: pyslang.SourceLocation) -> _Lines | None:
        key = self._file_key(start)
        if key is None:
            return None
        first = self._manager.getLineNumber(start)
        last = first
        if end.buffer == start.buffer and end.offset > start.offset:
            last = max(first, self._manager.getLineNumber(pyslang.SourceLocation(end.buffer, end.offset - 1)))
        return _Lines(key, first, last) if first >= 1 else None

    def _lines(self, source_range: pyslang.SourceRange) -> _Lines | None:
        """Expanded lines: a macro expansion maps to where the macro is used."""
        manager = self._manager
        start = manager.getFullyExpandedLoc(source_range.start)
        end = manager.getFullyExpandedLoc(source_range.end)
        return self._span(start, end)

    def _original_lines(self, source_range: pyslang.SourceRange, expanded: _Lines) -> _Lines | None:
        """Lines of the macro definition text, when a macro produced the site."""
        if not self._manager.isMacroLoc(source_range.start):
            return None
        start = self._manager.getFullyOriginalLoc(source_range.start)
        end = self._manager.getFullyOriginalLoc(source_range.end)
        original = self._span(start, end)
        return None if original == expanded else original

    def _macro(self, location: pyslang.SourceLocation) -> str | None:
        if not self._manager.isMacroLoc(location):
            return None
        name = str(self._manager.getMacroName(location))
        return name or None

    def _display(self, key: str) -> str:
        full = Path(self.files[key])
        try:
            return full.relative_to(self._root).as_posix()
        except ValueError:
            return full.as_posix()


_IMPLICATIONS: Final = {
    ast.BinaryAssertionOperator.OverlappedImplication: "|->",
    ast.BinaryAssertionOperator.NonOverlappedImplication: "|=>",
}


def _inside(inner: _Lines, outer: _Lines) -> bool:
    return inner.file_key == outer.file_key and outer.first <= inner.first and inner.last <= outer.last


def _key(location: pyslang.SourceLocation) -> _LocationKey:
    return (location.buffer.id, location.offset)


def _call_keys(statement: ast.Statement) -> set[_LocationKey]:
    keys: set[_LocationKey] = set()

    def visit(node: object) -> ast.VisitAction:
        if isinstance(node, ast.CallExpression):
            keys.add(_key(node.sourceRange.start))
        return _ADVANCE

    statement.visit(visit)
    return keys


def _value_keys(statement: ast.Statement) -> set[_LocationKey]:
    keys: set[_LocationKey] = set()

    def visit(node: object) -> ast.VisitAction:
        if isinstance(node, (ast.NamedValueExpression, ast.HierarchicalValueExpression)):
            keys.add(_key(node.sourceRange.start))
        return _ADVANCE

    statement.visit(visit)
    return keys


def _strip(expression: ast.Expression) -> ast.Expression:
    """Look through implicit conversions, which only widen an operand for its context."""
    while isinstance(expression, ast.ConversionExpression) and expression.conversionKind in (
        ast.ConversionKind.Implicit,
        ast.ConversionKind.Propagated,
    ):
        expression = expression.operand
    return expression


def _constant_bits(expression: ast.Expression) -> str | None:
    """Bits of a constant operand at its (context-converted) width, or None."""
    constant = expression.constant
    if constant is None:
        return None
    value = constant.value
    if not isinstance(value, pyslang.SVInt):
        return None
    return "".join(str(value[index]) for index in reversed(range(value.bitWidth))).lower()


def _label(statement: ast.Statement) -> str | None:
    node = statement.syntax
    label = getattr(node, "label", None) if node is not None else None
    name = getattr(label, "name", None) if label is not None else None
    if name is None:
        return None
    text = str(getattr(name, "valueText", "") or name).strip()
    return text or None


def _text(node: object) -> str:
    """Source text of ``node`` with its whitespace collapsed."""
    syntax_node = getattr(node, "syntax", None)
    if syntax_node is None:
        kind = getattr(node, "kind", None)
        return kind.name if kind is not None else type(node).__name__
    lines = [line.split("//", 1)[0] for line in str(syntax_node).splitlines()]
    return " ".join(" ".join(lines).split())
