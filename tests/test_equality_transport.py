"""Event/config binding and fail-closed replay; synthetic events."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.contracts import ContractError
from src.hooks.cocotb_plugin.capture import write_event
from src.hooks.cocotb_plugin.lifecycle import watch_runner
from src.hooks.equality_transport import (
    context_path,
    load_equality_context,
    write_equality_context,
)
from tests.test_cocotb_resolver import context, event


def test_roundtrip_and_config_is_not_an_anchor(tmp_path: Path) -> None:
    path = write_event(event(), tmp_path)
    write_equality_context(path, context())
    assert load_equality_context(path) == context()
    assert list(tmp_path.glob("*.json")) == [path]


def test_event_rewrite_invalidates_context(tmp_path: Path) -> None:
    path = write_event(event(), tmp_path)
    write_equality_context(path, context())
    write_event(event(waveform_path="different-run.vcd"), tmp_path)
    with pytest.raises(ContractError, match="different event bytes"):
        load_equality_context(path)


def test_replay_is_independent_of_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_event(event(), tmp_path / "run" / "anchors")
    write_equality_context(path, context())
    monkeypatch.chdir(tmp_path)
    assert load_equality_context(path) == context()


def test_missing_and_wrong_identity_never_fall_back(tmp_path: Path) -> None:
    path = write_event(event(), tmp_path)
    with pytest.raises(FileNotFoundError):
        load_equality_context(path)
    with pytest.raises(ContractError, match="test name"):
        write_equality_context(path, context(test_name="different"))
    write_equality_context(path, context())
    sidecar = json.loads(context_path(path).read_text())
    sidecar["context"]["test_name"] = "different"
    context_path(path).write_text(json.dumps(sidecar))
    with pytest.raises(ContractError, match="test name"):
        load_equality_context(path)


@pytest.mark.parametrize("version", [True, 1.0, "1", 2])
def test_refuses_unknown_or_coerced_version(tmp_path: Path, version: object) -> None:
    path = write_event(event(), tmp_path)
    write_equality_context(path, context())
    sidecar = json.loads(context_path(path).read_text())
    sidecar["version"] = version
    context_path(path).write_text(json.dumps(sidecar))
    with pytest.raises(ValidationError):
        load_equality_context(path)


def test_rejects_duplicate_test_context_before_running(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="duplicate"):
        watch_runner(
            lambda: None,
            root=tmp_path,
            runs=[],
            equality_contexts=(context(), context()),
        )


def test_no_transport_in_simulator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_event(event(), tmp_path)
    monkeypatch.setattr("src.hooks.equality_transport.in_simulator", lambda: True)
    with pytest.raises(ContractError, match="parent"):
        write_equality_context(path, context())
