"""Opt-in pytest plugin. In-sim capture and parent analysis are separate."""

from __future__ import annotations

import importlib
import logging
import os
from collections.abc import Generator
from typing import Any

import pytest

from .capture import capture_failure, in_simulator
from .lifecycle import Run, dispatch, watch_runner

_RUNS: pytest.StashKey[list[Run]] = pytest.StashKey()
_PATCHES: pytest.StashKey[list[tuple[Any, Any]]] = pytest.StashKey()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("waveroot")
    group.addoption(
        "--waveroot",
        action="store_true",
        help="Capture cocotb failures and analyze after simulator exit",
    )
    group.addoption(
        "--waveroot-rtl", metavar="PATH", help="RTL path passed to waveroot explain"
    )
    group.addoption(
        "--waveroot-trace-scope",
        metavar="SCOPE",
        help="trace path of the analyzed RTL instance (e.g. tb.dut), for explain",
    )
    group.addoption(
        "--waveroot-top",
        metavar="MODULE",
        help="top RTL module to analyze when the sources hold several",
    )


def _enabled(config: pytest.Config) -> bool:
    return bool(
        config.getoption("waveroot") or os.environ.get("WAVEROOT_ENABLED") == "1"
    )


def pytest_configure(config: pytest.Config) -> None:
    config.stash[_RUNS] = []
    config.stash[_PATCHES] = []
    if not _enabled(config) or in_simulator():
        return
    for module_name in ("cocotb_tools.runner", "cocotb.runner"):
        try:
            module = importlib.import_module(module_name)
            runner = getattr(module, "Runner", None) or getattr(
                module, "Simulator", None
            )
            if runner is None:
                continue
        except ImportError:
            continue
        original = runner.test
        config.stash[_PATCHES].append((runner, original))
        runner.test = watch_runner(
            original, root=config.rootpath / ".waveroot", runs=config.stash[_RUNS]
        )


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[Any]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if (
        _enabled(item.config)
        and in_simulator()
        and report.failed
        and call.excinfo is not None
    ):
        try:
            test = getattr(item, "obj", None)
            module = getattr(test, "__module__", "")
            qualname = getattr(test, "__qualname__", item.name)
            parameter = item.name[item.name.index("[") :] if "[" in item.name else ""
            name = f"{module}.{qualname}{parameter}" if module else item.nodeid
            capture_failure(call.excinfo.value, name)
        except Exception as exc:  # noqa: BLE001 - Optional capture must preserve the original test outcome.
            logging.getLogger(__name__).warning(
                f"WaveRoot capture failed: {exc}", stacklevel=2
            )
    return report


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if not _enabled(session.config) or in_simulator():
        return
    for run in session.config.stash.get(_RUNS, []):
        if run.completed and run.ready:
            try:
                dispatch(
                    run,
                    session.config.getoption("waveroot_rtl"),
                    trace_scope=session.config.getoption("waveroot_trace_scope"),
                    top=session.config.getoption("waveroot_top"),
                )
            except Exception as exc:  # noqa: BLE001 - Optional capture must preserve the original test outcome.
                logging.getLogger(__name__).warning(
                    f"WaveRoot analysis unavailable: {exc}", stacklevel=2
                )


def pytest_unconfigure(config: pytest.Config) -> None:
    patches = config.stash.get(_PATCHES, [])
    for runner, original in reversed(patches):
        runner.test = original
