"""Elaborate a batch's design once (Phase 3 gate G2b; P2-T1).

Every anchor capture in a batch is analyzed against the same RTL and ``top``
(``BuildOptions.rtl``/``top``). Without this module each capture's Track B
child elaborated that design again. Here the batch builds the design graph
once, with ``build_design_graph``, and every capture's child loads it
(``AnalysisInputs.design_graph``, which Track C's ``AnchorCausal`` checks
against the RTL before slicing).

* The graph is built with the same files and source root that
  ``analyze_resolved`` gives Track B (``rtl_sources``, then ``rtl_root`` when
  set), so a sliced report is the one per-capture elaboration would give.
* With a time limit, the build runs in a separate, killable interpreter (the
  ``src/app/bounded.py`` convention: ``subprocess``, never ``fork``), so an
  elaboration that hangs is stopped at the batch's per-artifact limit.
  Without one it runs in this process.
* The graph is written to a private temporary directory that lives only as
  long as the batch. Nothing is cached between batches, so a graph can never
  be stale, and nothing is written into the artifacts directory.
* When the build fails, the failure is kept and reported for every capture
  (``CAUSAL_DESIGN_ERROR``, ``CAUSAL_FAILED`` or ``CAUSAL_TIMEOUT``, as a
  per-capture elaboration would have); the design is not elaborated again.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from src.private_output import write_private

POLL_S: Final = 0.05

# The child: read {sys_path, files, root, top} on stdin, print one JSON result.
_BOOTSTRAP: Final = """
import json, sys
request = json.loads(sys.stdin.buffer.read())
sys.path[:0] = request["sys_path"]
out = sys.stdout
sys.stdout = sys.stderr
try:
    from src.causal import DesignError, build_design_graph, dump_design_graph
    try:
        graph = build_design_graph(request["files"], root=request["root"], top=request["top"])
        result = {"kind": "ok", "payload": dump_design_graph(graph)}
    except DesignError as exc:
        result = {"kind": "design_error", "payload": str(exc)}
except BaseException as exc:
    result = {"kind": "error", "payload": f"{type(exc).__name__}: {exc}"}
out.write(json.dumps(result))
out.flush()
"""


@dataclass(frozen=True)
class SharedGraph:
    """The batch's design graph: a file to load, or the one reason there is none."""

    path: Path | None
    code: str | None = None  # CAUSAL_DESIGN_ERROR, CAUSAL_FAILED or CAUSAL_TIMEOUT
    message: str | None = None


def _in_process(files: Sequence[Path], root: Path, top: str | None) -> tuple[str, str]:
    from src.causal import DesignError, build_design_graph, dump_design_graph

    try:
        return "ok", dump_design_graph(build_design_graph(files, root=root, top=top))
    except DesignError as error:
        return "design_error", str(error)


def _in_child(files: Sequence[Path], root: Path, top: str | None, timeout_s: float) -> tuple[str, str]:
    request = json.dumps(
        {"sys_path": sys.path, "files": [str(f) for f in files], "root": str(root), "top": top}
    ).encode()
    deadline = time.monotonic() + timeout_s
    proc = subprocess.Popen(
        [sys.executable, "-c", _BOOTSTRAP],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    pending: bytes | None = request
    try:
        while True:
            try:
                out, err = proc.communicate(pending, timeout=POLL_S)
                break
            except subprocess.TimeoutExpired:
                pending = None  # sent; a retry must not send it again
                if time.monotonic() >= deadline:
                    return "timeout", f"elaborating the design exceeded {timeout_s:g} s"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    try:
        result = json.loads(out)
        return str(result["kind"]), str(result["payload"])
    except (ValueError, KeyError, TypeError):
        tail = err.decode("utf-8", errors="replace").strip()[-500:]
        return "error", f"the elaboration process exited with status {proc.returncode} without a result: {tail}"


def build_shared_graph(
    files: Sequence[Path], root: Path, top: str | None, directory: Path, *, timeout_s: float | None
) -> SharedGraph:
    """Elaborate ``files`` once and write the graph (0600) into ``directory``."""
    if timeout_s is None:
        kind, payload = _in_process(files, root, top)
    else:
        kind, payload = _in_child(files, root, top, timeout_s)
    if kind == "ok":
        path = directory / "design_graph.json"
        try:
            write_private(path, payload)
        except OSError as error:
            return SharedGraph(None, "CAUSAL_FAILED", f"cannot write the shared design graph: {error}")
        return SharedGraph(path)
    code = {"design_error": "CAUSAL_DESIGN_ERROR", "timeout": "CAUSAL_TIMEOUT"}.get(kind, "CAUSAL_FAILED")
    return SharedGraph(None, code, payload)


__all__ = ["SharedGraph", "build_shared_graph"]
