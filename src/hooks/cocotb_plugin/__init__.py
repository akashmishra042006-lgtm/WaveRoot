"""Optional cocotb capture and synchronous runner helpers."""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .capture import capture_failure
from .lifecycle import Run, watch_runner

if TYPE_CHECKING:
    from src.hooks.cocotb_resolver import EqualityContext
    from src.hooks.monitor_resolver import MonitorContext


def waveroot_capture[**P, T](
    test: Callable[P, Awaitable[T]],
) -> Callable[P, Awaitable[T]]:
    """Place below @cocotb.test() for classic Makefile testbenches."""

    @functools.wraps(test)
    async def captured(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return await test(*args, **kwargs)
        except Exception as exc:
            try:
                capture_failure(exc, f"{test.__module__}.{test.__qualname__}")
            except Exception as capture_error:  # noqa: BLE001 - Optional capture must preserve the original test outcome.
                logging.getLogger(__name__).warning(
                    f"WaveRoot capture failed: {capture_error}", stacklevel=2
                )
            raise

    return captured


def waveroot_watch(
    test: Callable[..., Any],
    *,
    rtl: str | None = None,
    trace_scope: str | None = None,
    top: str | None = None,
    root: Path = Path(".waveroot"),
    equality_contexts: tuple[EqualityContext, ...] = (),
    monitor_contexts: tuple[MonitorContext, ...] = (),
) -> Callable[..., Any]:
    """Wrap a bound synchronous Runner.test; analyze after its subprocess exits."""
    runs: list[Run] = []
    return watch_runner(
        test,
        root=root,
        runs=runs,
        rtl=rtl,
        trace_scope=trace_scope,
        top=top,
        analyze=True,
        equality_contexts=equality_contexts,
        monitor_contexts=monitor_contexts,
    )


__all__ = ["waveroot_capture", "waveroot_watch"]
