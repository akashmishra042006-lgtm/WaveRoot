"""Capture evidence only. No waveform reader or causal engine is imported here."""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import linecache
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from types import FrameType, TracebackType
from typing import Any

from src.contracts import (
    AnchorSource,
    MonitorEqualitySample,
    MonitorFailureEvidence,
    RawFailureEvent,
    UnsupportedPrecisionError,
)
from src.private_output import protect_state_dir

_CAPTURE_STARTED_NS = time.time_ns()


class MonitorEqualityFailure(AssertionError):
    """Raise this exception to bind one typed check to a test failure.

    No global pending sample is retained. Wrapped exceptions are not inferred.
    """

    def __init__(self, check: MonitorEqualitySample) -> None:
        self.check = check
        super().__init__(
            f"{check.check_id}: expected {check.expected.bits}, got {check.actual.bits}"
        )


FailureEvidence = RawFailureEvent | MonitorFailureEvidence


def read_evidence(path: Path) -> FailureEvidence:
    payload = json.loads(path.read_text())
    if "evidence_kind" in payload:
        return MonitorFailureEvidence.model_validate(payload)
    return RawFailureEvent.model_validate(payload)


def raw_failure(evidence: FailureEvidence) -> RawFailureEvent:
    return (
        evidence.failure if isinstance(evidence, MonitorFailureEvidence) else evidence
    )


def with_waveform(evidence: FailureEvidence, waveform: str) -> FailureEvidence:
    failure = raw_failure(evidence).model_copy(update={"waveform_path": waveform})
    if isinstance(evidence, MonitorFailureEvidence):
        return evidence.model_copy(update={"failure": failure})
    return failure


def in_simulator() -> bool:
    try:
        cocotb = importlib.import_module("cocotb")
        # 1.9 has no is_simulation flag. A populated top is simulator-only.
        if hasattr(cocotb, "is_simulation"):
            return cocotb.is_simulation is True
        return _handle(getattr(cocotb, "top", None))
    except ImportError:
        return False


def simulation_time_ps() -> int:
    """Read exact simulator ticks; never int() a potentially rounded ps float."""
    try:
        simtime = importlib.import_module("cocotb.simtime")
        ticks = simtime.get_sim_time(unit="step")
    except ImportError:
        simtime = importlib.import_module("cocotb.utils")
        ticks = simtime.get_sim_time(units="step")
    precision = importlib.import_module("cocotb.simulator").get_precision()
    if type(ticks) is not int or type(precision) is not int:
        raise UnsupportedPrecisionError("simulator did not return exact integer ticks")
    exponent = precision + 12
    if exponent >= 0:
        return int(ticks * 10**exponent)
    result, remainder = divmod(ticks, 10**-exponent)
    if remainder:
        raise UnsupportedPrecisionError("failure occurred at sub-picosecond precision")
    return int(result)


def _handle(value: Any) -> bool:
    try:
        return isinstance(value, importlib.import_module("cocotb.handle").SimHandleBase)
    except (ImportError, AttributeError):
        return False


def _path(value: Any) -> str | None:
    if not _handle(value):
        return None
    for attr in ("_path", "_name"):
        path = getattr(value, attr, None)
        if isinstance(path, str) and path:
            return path
    return None


def _text(value: Any) -> str | None:
    # Restrict values: do not execute arbitrary repr or user conversion methods.
    if type(value) in (str, int, bool):
        return str(value)
    if _handle(value):
        try:
            resolved = value.value
            binary = (
                getattr(resolved, "binstr", None)
                if type(resolved).__module__ == "cocotb.binary"
                else None
            )
            return binary if isinstance(binary, str) else str(resolved)
        except Exception:  # noqa: BLE001 - Optional capture must preserve the original test outcome.
            return None
    return None


def _operand(node: ast.expr, frame: FrameType) -> tuple[Any, Any]:
    """Resolve only locals/constants and HDL handle paths; never eval calls."""
    if isinstance(node, ast.Name):
        value = frame.f_locals.get(node.id)
        return value, value if _handle(value) else None
    if isinstance(node, ast.Constant):
        return node.value, None
    if isinstance(node, ast.Attribute):
        parent, handle = _operand(node.value, frame)
        if _handle(parent):
            if node.attr == "value":
                return parent, parent  # Keep handle for X/Z-preserving conversion.
            if not node.attr.startswith("_"):
                child = getattr(parent, node.attr, None)
                return child, child if _handle(child) else handle
        if node.attr in ("integer", "signed_integer") and handle is not None:
            return handle, handle
    # int(dut.q.value) is inspected without calling int or losing unknown bits.
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("int", "str")
        and len(node.args) == 1
        and not node.keywords
    ):
        return _operand(node.args[0], frame)
    return None, None


def inspect_failure(
    tb: TracebackType | None,
) -> tuple[list[str], str | None, str | None]:
    hints: set[str] = set()
    expected = actual = None
    while tb is not None:
        frame = tb.tb_frame
        # Inspect the actual assertion, including multiline statements.
        try:
            source = "".join(linecache.getlines(frame.f_code.co_filename))
            tree = ast.parse(source)
            assertions = [
                n
                for n in ast.walk(tree)
                if isinstance(n, ast.Assert)
                and n.lineno <= tb.tb_lineno <= (n.end_lineno or n.lineno)
            ]
            for assertion in assertions:
                expr = assertion.test
                if (
                    not isinstance(expr, ast.Compare)
                    or len(expr.ops) != 1
                    or not isinstance(expr.ops[0], ast.Eq)
                ):
                    continue
                left, lh = _operand(expr.left, frame)
                right, rh = _operand(expr.comparators[0], frame)
                for handle in (lh, rh):
                    path = _path(handle)
                    if path:
                        hints.add(path)
                if (lh is None) != (rh is None):
                    actual = _text(left if lh is not None else right)
                    expected = _text(right if lh is not None else left)
        except Exception:
            logging.getLogger(__name__).debug(
                "Assertion introspection unavailable", exc_info=True
            )
        for value in list(frame.f_locals.values()):
            path = _path(value)
            if path:
                hints.add(path)
        tb = tb.tb_next
    return sorted(hints), expected, actual


def find_waveform(
    directory: Path, started_ns: int = 0, explicit: str | None = None
) -> str:
    """Select only a unique, current-run artifact; never pick the newest stale dump."""
    if explicit:
        candidates = [Path(explicit)]
        if not candidates[0].is_absolute():
            candidates = [directory / candidates[0]]
    else:
        candidates = list(directory.glob("*.fst")) + list(directory.glob("*.vcd"))
        candidates += list((directory / "sim_build").glob("*.fst"))
        candidates += list((directory / "sim_build").glob("*.vcd"))
    valid = sorted(
        {
            p.resolve()
            for p in candidates
            if p.is_file() and p.stat().st_mtime_ns >= started_ns
        }
    )
    return str(valid[0]) if len(valid) == 1 else ""


def write_event(event: FailureEvidence, directory: Path) -> Path:
    protect_state_dir(directory)
    directory.mkdir(parents=True, exist_ok=True)
    test_name = raw_failure(event).test_name
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", test_name).strip(".")[:80] or "test"
    digest = hashlib.sha256(test_name.encode()).hexdigest()[:12]
    destination = directory / f"{safe}-{digest}.json"
    content = json.dumps(event.model_dump(mode="json"), sort_keys=True, indent=2) + "\n"
    fd, name = tempfile.mkstemp(prefix=".capture-", dir=directory)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, destination)
    finally:
        Path(name).unlink(missing_ok=True)
    return destination


def make_event(error: BaseException, test_name: str) -> RawFailureEvent:
    if not in_simulator():
        raise RuntimeError("failure capture requires an active simulator")
    cocotb = importlib.import_module("cocotb")
    hints, expected, actual = inspect_failure(error.__traceback__)
    message = str(error)
    try:
        time_ps: int | None = simulation_time_ps()
    except Exception as exc:  # noqa: BLE001 - Optional capture must preserve the original test outcome.
        time_ps = None
        message += f"\nWaveRoot time unavailable: {exc}"
    event = RawFailureEvent(
        source=AnchorSource.COCOTB_HOOK,
        test_name=test_name,
        simulator=str(getattr(cocotb, "SIM_NAME", "unknown")),
        waveform_path=find_waveform(
            Path.cwd(),
            int(os.environ.get("WAVEROOT_STARTED_NS", str(_CAPTURE_STARTED_NS))),
            os.environ.get("WAVEROOT_WAVEFORM"),
        ),
        sim_time_ps=time_ps,
        dut_signal_hints=hints,
        expected_val=expected,
        actual_val=actual,
        raw_message=message,
        timescale_unit="ps",
    )
    return event


def make_evidence(error: BaseException, test_name: str) -> FailureEvidence:
    event = make_event(error, test_name)
    evidence: FailureEvidence = event
    if isinstance(error, MonitorEqualityFailure):
        evidence = MonitorFailureEvidence(
            evidence_kind="monitor_equality", failure=event, check=error.check
        )
    return evidence


def capture_failure(error: BaseException, test_name: str) -> Path:
    return write_event(
        make_evidence(error, test_name),
        Path(os.environ.get("WAVEROOT_ANCHOR_DIR", ".waveroot/anchors")),
    )
