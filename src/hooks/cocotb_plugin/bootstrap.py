"""Classic cocotb regression interceptor, imported as an extra test module.

The private failure callback is version-checked by its signature. Unknown
versions retain JUnit fallback rather than disrupting the regression.
"""

from __future__ import annotations

import functools
import importlib
import inspect
import logging
import os
from pathlib import Path
from typing import Any

from .capture import (
    FailureEvidence,
    MonitorEqualityFailure,
    in_simulator,
    make_event,
    make_evidence,
    write_event,
)


def install() -> None:
    if not in_simulator() or os.environ.get("WAVEROOT_ENABLED") != "1":
        return
    regression = importlib.import_module("cocotb.regression").RegressionManager
    callback = (
        "_record_test_failed"
        if hasattr(regression, "_record_test_failed")
        else "_log_test_failed"
    )
    original = getattr(regression, callback, None)
    if original is None or getattr(original, "_waveroot", False):
        return
    signature = inspect.signature(original)
    if "result" not in signature.parameters:
        logging.getLogger(__name__).warning(
            "WaveRoot: unsupported cocotb regression callback; JUnit fallback only"
        )
        return

    pending: dict[int, FailureEvidence] = {}
    init_test = getattr(regression, "_init_test", None)
    if init_test is not None:

        @functools.wraps(init_test)
        def initialize(manager: Any, *args: Any, **kwargs: Any) -> Any:
            pending.clear()
            test = (
                args[0] if args else kwargs.get("test", getattr(manager, "_test", None))
            )
            attr = "func" if hasattr(test, "func") else "_func"
            function = getattr(test, attr, None)
            if not inspect.iscoroutinefunction(function):
                return init_test(manager, *args, **kwargs)
            name = (
                getattr(test, "fullname", None)
                or f"{getattr(test, '__module__', 'unknown')}.{getattr(test, '__qualname__', 'test')}"
            )

            @functools.wraps(function)
            async def observe(*a: Any, **kw: Any) -> Any:
                try:
                    return await function(*a, **kw)
                except Exception as error:
                    try:
                        pending[id(error)] = make_evidence(error, name)
                    except Exception as capture_error:  # noqa: BLE001 - Optional capture must preserve the original test outcome.
                        logging.getLogger(__name__).warning(
                            "WaveRoot capture failed: %s", capture_error
                        )
                    raise

            setattr(test, attr, observe)
            try:
                return init_test(manager, *args, **kwargs)
            finally:
                setattr(test, attr, function)

        regression._init_test = initialize

    @functools.wraps(original)
    def failed(*args: Any, **kwargs: Any) -> Any:
        try:
            bound = signature.bind(*args, **kwargs)
            error = bound.arguments.get("result")
            manager = args[0]
            test = bound.arguments.get("test", getattr(manager, "_test", None))
            name = getattr(test, "fullname", None)
            if not name:
                name = f"{getattr(test, '__module__', 'unknown')}.{getattr(test, '__qualname__', 'test')}"
            if isinstance(error, BaseException):
                event = pending.pop(id(error), None)
                if event is None:
                    if isinstance(error, MonitorEqualityFailure):
                        raise RuntimeError(
                            "monitor failure was not observed at its exact failure time"
                        )
                    # Background-task/simulator failures can arrive after a
                    # scheduler advance. Never label callback time as failure time.
                    event = make_event(error, str(name)).model_copy(
                        update={"sim_time_ps": None}
                    )
                write_event(
                    event,
                    Path(os.environ.get("WAVEROOT_ANCHOR_DIR", ".waveroot/anchors")),
                )
        except Exception as exc:  # noqa: BLE001 - Optional capture must preserve the original test outcome.
            logging.getLogger(__name__).warning(f"WaveRoot capture failed: {exc}")
        return original(*args, **kwargs)

    failed._waveroot = True  # type: ignore[attr-defined]
    setattr(regression, callback, failed)


install()
