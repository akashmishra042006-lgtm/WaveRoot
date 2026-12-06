"""Map reported hierarchical names onto exact trace paths (spec 3.1).

A name in a log, a cocotb handle, or a signal hint can be rooted differently
from the trace. Verilator 4 prefixed ``%m`` with ``TOP.`` (5.032 does not); a
cocotb handle starts at the DUT (``dut.full``); a testbench-rooted name starts
above it (``tb.dut.full``). ``path_candidates`` lists every reading of a
reported name relative to ``trace_scope``, the trace path of the analyzed top
instance: the name as written, without a simulator root the caller configured
(none by default, spec 17.2), and joined
under ``trace_scope`` at each place where the end of ``trace_scope`` overlaps the
start of the name. ``canonical_trace_path`` keeps the readings the trace
declares and accepts exactly one. Nothing is matched by suffix search or by
name similarity, and an escaped identifier is rejected rather than rewritten.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from src.contracts import ContractError, SignalNotFoundError, WaveformProvider

# Spec 17.2: a simulator root such as "TOP" or "$root" is mapped only when the caller
# has established it and passes it explicitly; nothing is stripped by default.
DEFAULT_SIMULATOR_ROOTS: Final[tuple[str, ...]] = ()
_COMPONENT: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*(\[[0-9]+\])*")


class HierarchyError(ContractError):
    """A reported name is not representable, or matches no trace signal or several."""


def split_path(path: str) -> tuple[str, ...]:
    """Components of a dot-separated name that schema 1 can represent."""
    text = path.strip()
    if not text:
        raise HierarchyError("empty hierarchical name")
    if text.startswith("\\") or " " in text:
        raise HierarchyError(f"{path!r} is an escaped identifier, which schema 1 cannot represent")
    parts = tuple(text.split("."))
    for part in parts:
        if not _COMPONENT.fullmatch(part):
            raise HierarchyError(f"{path!r} has a component {part!r} that is not a simple identifier")
    return parts


def path_candidates(
    reported: str,
    *,
    trace_scope: str,
    simulator_roots: Sequence[str] = DEFAULT_SIMULATOR_ROOTS,
) -> tuple[str, ...]:
    """Every trace path ``reported`` can denote, the literal reading first."""
    text = reported.strip()
    readings: list[tuple[str, ...]] = []
    for candidate in [text] + [text[len(root) + 1 :] for root in simulator_roots if text.startswith(f"{root}.")]:
        try:
            readings.append(split_path(candidate))
        except HierarchyError:
            continue
    if not readings:
        split_path(text)  # raises with the reason
    scope = split_path(trace_scope) if trace_scope.strip() else ()
    found: dict[str, None] = {}
    for reading in readings:
        found.setdefault(".".join(reading))
        for overlap in range(min(len(scope), len(reading)), -1, -1):
            if overlap == 0 or scope[len(scope) - overlap :] == reading[:overlap]:
                found.setdefault(".".join(scope + reading[overlap:]))
    return tuple(found)


def canonical_trace_path(
    reported: str,
    wave: WaveformProvider,
    *,
    trace_scope: str,
    simulator_roots: Sequence[str] = DEFAULT_SIMULATOR_ROOTS,
) -> str:
    """The one trace signal ``reported`` denotes. Raises ``HierarchyError`` otherwise."""
    candidates = path_candidates(reported, trace_scope=trace_scope, simulator_roots=simulator_roots)
    declared: list[str] = []
    for candidate in candidates:
        try:
            wave.get_signal_decl(candidate)
        except SignalNotFoundError:
            continue
        declared.append(candidate)
    if len(declared) == 1:
        return declared[0]
    if not declared:
        raise HierarchyError(
            f"{reported!r} names no signal in the trace (tried {', '.join(candidates)})"
        )
    raise HierarchyError(f"{reported!r} is ambiguous: the trace declares {', '.join(declared)}")


def scope_matches(
    reported_scope: str,
    instance_path: str,
    *,
    label: str | None,
    trace_scope: str,
    simulator_roots: Sequence[str] = DEFAULT_SIMULATOR_ROOTS,
) -> bool:
    """Whether a reported scope denotes the trace instance ``instance_path``.

    Verilator 5 appends an assertion's label to the scope it prints, so the
    labeled form ``instance_path.label`` matches too.
    """
    targets = {instance_path}
    if label:
        targets.add(f"{instance_path}.{label}")
    candidates = path_candidates(reported_scope, trace_scope=trace_scope, simulator_roots=simulator_roots)
    return any(candidate in targets for candidate in candidates)
