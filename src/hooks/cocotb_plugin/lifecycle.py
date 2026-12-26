"""Synchronous runner boundary and post-exit analysis dispatch."""

from __future__ import annotations

import functools
import inspect
import logging
import os
import shutil
import subprocess
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.contracts import AnchorSource, RawFailureEvent
from src.private_output import protect_state_dir

from .capture import (
    find_waveform,
    in_simulator,
    raw_failure,
    read_evidence,
    with_waveform,
    write_event,
)

if TYPE_CHECKING:
    from src.hooks.cocotb_resolver import EqualityContext
    from src.hooks.monitor_resolver import MonitorContext


@dataclass
class Run:
    anchors: Path
    started_ns: int
    completed: bool = False
    ready: bool = True
    dispatched: set[Path] = field(default_factory=set)


def junit_fallback(path: Path, run: Run, waveform: str, simulator: str) -> None:
    """JUnit duration is NOT failure time. Do not fabricate hints or timestamps."""
    if not path.is_file() or path.stat().st_mtime_ns < run.started_ns:
        return
    captured = {
        raw_failure(read_evidence(p)).test_name for p in run.anchors.glob("*.json")
    }
    root = ET.parse(path).getroot()
    for case in root.iter("testcase"):
        failures = [c for c in case if c.tag in ("failure", "error")]
        if not failures:
            continue
        name = ".".join(filter(None, [case.get("classname"), case.get("name")]))
        if name in captured:
            continue
        write_event(
            RawFailureEvent(
                source=AnchorSource.COCOTB_HOOK,
                test_name=name,
                simulator=simulator,
                waveform_path=waveform,
                raw_message="JUnit fallback; exact failure time and signal unavailable.\n"
                + "\n".join(
                    (f.get("message", "") + "\n" + (f.text or "")) for f in failures
                ),
            ),
            run.anchors,
        )


def dispatch(
    run: Run,
    rtl: str | None = None,
    *,
    trace_scope: str | None = None,
    top: str | None = None,
) -> list[subprocess.CompletedProcess[str]]:
    if in_simulator() or not run.completed or not run.ready:
        raise RuntimeError("analysis requires a completed parent simulator invocation")
    results = []
    for path in sorted(run.anchors.glob("*.json")):
        if path in run.dispatched:
            continue
        evidence = read_evidence(path)
        event = raw_failure(evidence)
        wave = Path(event.waveform_path)
        if (
            not event.waveform_path
            or not wave.is_file()
            or wave.stat().st_mtime_ns < run.started_ns
        ):
            logging.getLogger(__name__).warning(
                f"WaveRoot: no unique current-run waveform for {event.test_name}",
                stacklevel=2,
            )
            continue
        # Dev 3 owns explain. A missing command is reported, never treated as analysis.
        command = ["waveroot", "explain", "--anchor", str(path)]
        if rtl:
            command += ["--rtl", rtl]
        # Track B needs the analyzed instance's trace path; it is never guessed.
        if trace_scope:
            command += ["--trace-scope", trace_scope]
        if top:
            command += ["--top", top]
        result = subprocess.run(command, text=True, capture_output=True, check=False)
        run.dispatched.add(path)
        results.append(result)
        if result.stdout:
            print(result.stdout, end="")
        if result.returncode:
            logging.getLogger(__name__).warning(
                f"WaveRoot explain exited {result.returncode}: {result.stderr.strip()}",
                stacklevel=2,
            )
    return results


def watch_runner(
    test: Callable[..., Any],
    *,
    root: Path,
    runs: list[Run],
    rtl: str | None = None,
    trace_scope: str | None = None,
    top: str | None = None,
    analyze: bool = False,
    equality_contexts: tuple[EqualityContext, ...] = (),
    monitor_contexts: tuple[MonitorContext, ...] = (),
) -> Callable[..., Any]:
    """Wrap synchronous cocotb Runner.test (bound or unbound), preserving errors.

    Each invocation has its own sidecar directory, so old and concurrent runs
    cannot be dispatched by this invocation. No background processes are joined
    by guessing PIDs or waiting for file sizes to stabilize.
    """
    contexts = {context.test_name: context for context in equality_contexts}
    if len(contexts) != len(equality_contexts):
        raise ValueError("duplicate equality context test names")
    monitors = {context.test_name: context for context in monitor_contexts}
    if len(monitors) != len(monitor_contexts):
        raise ValueError("duplicate monitor context test names")
    if getattr(test, "_waveroot_watched", False):
        if contexts or monitors:
            raise ValueError("cannot attach new context to an already watched runner")
        return test
    signature = inspect.signature(test)

    @functools.wraps(test)
    def watched(*args: Any, **kwargs: Any) -> Any:
        if in_simulator():
            return test(*args, **kwargs)
        bound = signature.bind(*args, **kwargs)
        runner = bound.arguments.get("self", getattr(test, "__self__", None))
        anchors = root.resolve() / "runs" / uuid.uuid4().hex / "anchors"
        protect_state_dir(anchors)
        anchors.mkdir(parents=True)
        # Compared with file mtimes below, so read it from the same clock. Linux
        # may stamp a new file a few ms before an earlier time.time_ns().
        run = Run(anchors, anchors.stat().st_mtime_ns)
        runs.append(run)
        extra = dict(bound.arguments.get("extra_env", {}))
        extra.update(
            WAVEROOT_ANCHOR_DIR=str(run.anchors),
            WAVEROOT_STARTED_NS=str(run.started_ns),
            WAVEROOT_ENABLED="1",
        )
        directory = Path(
            bound.arguments.get("test_dir")
            or bound.arguments.get("build_dir")
            or getattr(runner, "build_dir", None)
            or Path.cwd()
        ).resolve()
        arguments = list(bound.arguments.get("test_args", [])) + list(
            bound.arguments.get("plusargs", [])
        )
        for index, argument in enumerate(arguments):
            arg = str(argument)
            value = None
            if arg.startswith(("+dumpfile_path=", "--trace-file=")):
                value = arg.split("=", 1)[1]
            elif arg == "--trace-file" and index + 1 < len(arguments):
                value = str(arguments[index + 1])
            if value:
                extra["WAVEROOT_WAVEFORM"] = str((directory / value).resolve())
        bound.arguments["extra_env"] = extra
        # Classic regression imports modules before discovering tests. The small
        # bootstrap observes failed regression results without changing tests.
        entry = extra.get("PYGPI_USERS", os.environ.get("PYGPI_USERS", ""))
        if "_pytest" not in entry:
            modules = bound.arguments.get("test_module")
            bootstrap = "src.hooks.cocotb_plugin.bootstrap"
            if isinstance(modules, str):
                bound.arguments["test_module"] = bootstrap + "," + modules
            elif modules is not None:
                bound.arguments["test_module"] = [bootstrap, *modules]
        try:
            return test(*bound.args, **bound.kwargs)
        finally:
            # Runner.test uses synchronous subprocess execution. Returning or
            # raising from it means that invocation's simulator has terminated.
            run.completed = True
            try:
                directory = Path(getattr(runner, "test_dir", Path.cwd()))
                waveform = find_waveform(
                    directory, run.started_ns, extra.get("WAVEROOT_WAVEFORM")
                )
                for path in run.anchors.glob("*.json"):
                    evidence = read_evidence(path)
                    event = raw_failure(evidence)
                    if not event.waveform_path and waveform:
                        write_event(
                            with_waveform(evidence, waveform),
                            run.anchors,
                        )
                xml_name = bound.arguments.get("results_xml")
                if not xml_name:
                    current = getattr(runner, "current_test_name", None)
                    xml_name = (
                        f"{current}.result.xml"
                        if os.environ.get("PYTEST_CURRENT_TEST") and current
                        else "results.xml"
                    )
                junit_fallback(
                    directory / xml_name, run, waveform, type(runner).__name__
                )
                # A later test may overwrite the same dump filename. Preserve
                # each completed run before returning control to the caller.
                copies: dict[str, str] = {}
                for path in run.anchors.glob("*.json"):
                    evidence = read_evidence(path)
                    event = raw_failure(evidence)
                    source = event.waveform_path
                    if (
                        source
                        and Path(source).is_file()
                        and Path(source).stat().st_mtime_ns >= run.started_ns
                    ):
                        if source not in copies:
                            destination = (
                                run.anchors.parent
                                / "waveforms"
                                / str(len(copies))
                                / Path(source).name
                            )
                            destination.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(source, destination)
                            copies[source] = str(destination)
                        write_event(
                            with_waveform(evidence, copies[source]),
                            run.anchors,
                        )
                if contexts:
                    # Import only in the parent, after all event rewrites finish.
                    from src.hooks.equality_transport import write_equality_context

                    for path in run.anchors.glob("*.json"):
                        evidence = read_evidence(path)
                        event = raw_failure(evidence)
                        if (
                            isinstance(evidence, RawFailureEvent)
                            and event.test_name in contexts
                        ):
                            write_equality_context(path, contexts[event.test_name])
                if monitors:
                    # Envelopes only; written after every event rewrite above.
                    from src.contracts import MonitorFailureEvidence
                    from src.hooks.monitor_transport import write_monitor_context

                    for path in run.anchors.glob("*.json"):
                        evidence = read_evidence(path)
                        name = raw_failure(evidence).test_name
                        if (
                            isinstance(evidence, MonitorFailureEvidence)
                            and name in monitors
                        ):
                            write_monitor_context(path, monitors[name])
                if analyze:
                    dispatch(run, rtl, trace_scope=trace_scope, top=top)
            except Exception as exc:  # noqa: BLE001 - Optional capture must preserve the original test outcome.
                run.ready = False
                logging.getLogger(__name__).warning(
                    f"WaveRoot post-exit processing failed: {exc}", stacklevel=2
                )

    watched._waveroot_watched = True  # type: ignore[attr-defined]
    return watched
