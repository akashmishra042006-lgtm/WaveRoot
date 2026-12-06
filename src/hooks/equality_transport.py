"""Parent-written, event-bound EqualityContext sidecars for replayable analysis."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from src.contracts import AnchorSource, ContractError, ContractModel, RawFailureEvent
from src.hooks.cocotb_plugin.capture import in_simulator
from src.hooks.cocotb_resolver import EqualityContext


class EqualityContextSidecar(ContractModel):
    kind: Literal["equality_context"] = "equality_context"
    version: Annotated[int, Field(strict=True, ge=1, le=1)] = 1
    event_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    context: EqualityContext


def context_path(event_path: Path) -> Path:
    """A nested directory keeps context files out of the hook's event glob."""
    return event_path.parent / "contexts" / event_path.name


def _event_bytes(event_path: Path) -> tuple[bytes, RawFailureEvent]:
    if in_simulator():
        raise ContractError(
            "context transport belongs to the parent after simulator exit"
        )
    raw = event_path.read_bytes()
    event = RawFailureEvent.model_validate_json(raw)
    if event.source is not AnchorSource.COCOTB_HOOK:
        raise ContractError("equality context requires a cocotb_hook event")
    return raw, event


def write_equality_context(event_path: Path, context: EqualityContext) -> Path:
    """Write after the parent finalizes the event's current-run waveform path."""
    raw, event = _event_bytes(event_path)
    if context.test_name != event.test_name:
        raise ContractError("equality context test name does not match the event")
    sidecar = EqualityContextSidecar(
        event_sha256=hashlib.sha256(raw).hexdigest(), context=context
    )
    destination = context_path(event_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".context-", dir=destination.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(sidecar.model_dump_json(indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, destination)
    finally:
        Path(name).unlink(missing_ok=True)
    return destination


def load_equality_context(event_path: Path) -> EqualityContext:
    """Reject missing/stale context; never discover configuration from cwd."""
    raw, event = _event_bytes(event_path)
    sidecar = EqualityContextSidecar.model_validate_json(
        context_path(event_path).read_bytes()
    )
    if sidecar.event_sha256 != hashlib.sha256(raw).hexdigest():
        raise ContractError("equality context is bound to different event bytes")
    if sidecar.context.test_name != event.test_name:
        raise ContractError("equality context test name does not match the event")
    return sidecar.context
