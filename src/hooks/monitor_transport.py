"""Parent-written, envelope-bound MonitorContext sidecars (spec §17.5 item 9).

The sidecar shares the equality-context location
(``anchors/contexts/<event-filename>.json``). Its ``kind`` keeps it distinct:
an event file holds either a raw event or a monitor envelope, never both.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from src.contracts import ContractError, ContractModel, MonitorFailureEvidence
from src.hooks.cocotb_plugin.capture import in_simulator
from src.hooks.equality_transport import context_path
from src.hooks.monitor_resolver import MonitorContext


# Reconciled decision 4 (§17.5 item 9): ship transport now (Dev 3's seat)
# rather than defer it (Dev 2's seat); without it explain --anchor could not
# replay an envelope without reading config from the working directory,
# which §17.4 forbids.
class MonitorContextSidecar(ContractModel):
    kind: Literal["monitor_context"] = "monitor_context"
    version: Annotated[int, Field(strict=True, ge=1, le=1)] = 1
    event_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    context: MonitorContext


def _envelope_bytes(event_path: Path) -> tuple[bytes, MonitorFailureEvidence]:
    if in_simulator():
        raise ContractError(
            "context transport belongs to the parent after simulator exit"
        )
    raw = event_path.read_bytes()
    try:
        evidence = MonitorFailureEvidence.model_validate_json(raw)
    except ValidationError as error:
        raise ContractError(f"not a monitor evidence envelope: {error}") from error
    return raw, evidence


def write_monitor_context(event_path: Path, context: MonitorContext) -> Path:
    """Write after the parent finalizes the envelope's current-run waveform path."""
    raw, evidence = _envelope_bytes(event_path)
    if context.test_name != evidence.failure.test_name:
        raise ContractError("monitor context test name does not match the evidence")
    sidecar = MonitorContextSidecar(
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


def load_monitor_context(
    event_path: Path,
) -> tuple[MonitorContext, MonitorFailureEvidence]:
    """Refuse missing or stale context; never discover configuration from cwd."""
    raw, evidence = _envelope_bytes(event_path)
    sidecar_path = context_path(event_path)
    if not sidecar_path.is_file():
        raise ContractError("monitor evidence has no context sidecar")
    try:
        sidecar = MonitorContextSidecar.model_validate_json(sidecar_path.read_bytes())
    except ValidationError as error:
        raise ContractError(f"invalid monitor context sidecar: {error}") from error
    if sidecar.event_sha256 != hashlib.sha256(raw).hexdigest():
        raise ContractError("monitor context is bound to different evidence bytes")
    if sidecar.context.test_name != evidence.failure.test_name:
        raise ContractError("monitor context test name does not match the evidence")
    return sidecar.context, evidence


__all__ = [
    "MonitorContextSidecar",
    "load_monitor_context",
    "write_monitor_context",
]
