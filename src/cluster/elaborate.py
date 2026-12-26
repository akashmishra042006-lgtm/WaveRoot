"""Elaborate a batch's design once (Phase 3 gate G2b; P2-T1, P2-T4).

Every artifact in a batch is analyzed against the same RTL and ``top``
(``BuildOptions.rtl``/``top``). Without this module each one's Track B child
elaborated that design again, and each simulator log indexed it again. Here
the batch compiles the design once, with Track B's ``compile_design``, and
from that one compilation lowers the design graph and, for simulator logs,
builds the assertion index. Every capture's child loads the graph
(``AnalysisInputs.design_graph``, which Track C's ``AnchorCausal`` checks with
Track B's ``check_design_graph`` before slicing), and every log resolves
against the index (``LogInputs.assertion_index``).

* The compilation uses the same files, source root, include directories and
  defines that ``analyze_resolved`` and ``resolve_log`` give Track B, so a
  report is the one per-artifact elaboration would give.
* With a time limit, the compilation runs in a separate, killable interpreter
  (the ``src/app/bounded.py`` convention: ``subprocess``, never ``fork``), so
  an elaboration that hangs is stopped at the batch's per-artifact limit, and
  the timeout is kept for every artifact. Without one it runs in this process.
* The graph is written to a private temporary directory that lives only as
  long as the batch. Nothing is cached between batches, so a graph can never
  be stale, and nothing is written into the artifacts directory. The index
  comes back from the child pickled; it is only ever read from that child.
* When the build fails, the failure is kept and reported for every artifact
  (``CAUSAL_DESIGN_ERROR``, ``CAUSAL_FAILED`` or ``CAUSAL_TIMEOUT``, as a
  per-artifact elaboration would have); the design is not elaborated again.
"""

from __future__ import annotations

import base64
import json
import pickle
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from src.private_output import write_private

POLL_S: Final = 0.05

# The child: read the request on stdin, print one JSON result (see ``elaborate``).
_BOOTSTRAP: Final = """
import json, sys
request = json.loads(sys.stdin.buffer.read())
sys.path[:0] = request.pop("sys_path")
out = sys.stdout
sys.stdout = sys.stderr
try:
    from src.cluster.elaborate import elaborate
    result = elaborate(**request)
except BaseException as exc:
    result = {"graph": ["error", f"{type(exc).__name__}: {exc}"], "index": None}
out.write(json.dumps(result))
out.flush()
"""


@dataclass(frozen=True)
class SharedGraph:
    """The batch's one compilation: a design graph file to load, or the one
    reason there is none; and, when asked for, the assertion index or why
    there is none (``index_error``, a timeout when ``code`` is ``CAUSAL_TIMEOUT``)."""

    path: Path | None
    code: str | None = None  # CAUSAL_DESIGN_ERROR, CAUSAL_FAILED or CAUSAL_TIMEOUT
    message: str | None = None
    index: Any = None  # src.causal.anchor_lookup.AssertionIndex
    index_error: str | None = None


def elaborate(
    files: Sequence[str], root: str, top: str | None, include_dirs: Sequence[str] = (),
    defines: Sequence[str] = (), index_root: str | None = None,
) -> dict[str, Any]:
    """Compile once; lower the graph and, with ``index_root``, index the assertions.

    Returns ``{"graph": [kind, payload], "index": None | [kind, payload]}``:
    a graph is ``["ok", json]``, ``["design_error", message]`` or ``["error",
    message]``; an index is ``["ok", base64 pickle]`` or ``["error", message]``.
    """
    from src.causal import DesignError, dump_design_graph, elaboration
    from src.causal.anchor_lookup import AnchorLookupError, AssertionIndex
    from src.causal.ast_graph import lower_design

    base = Path(root).resolve()
    result: dict[str, Any] = {"index": None}
    outside = [f for f in files if not Path(f).resolve().is_relative_to(base)]
    try:
        compiled = elaboration.compile_design(files, top=top, include_dirs=include_dirs, defines=defines)
    except DesignError as error:
        result["graph"] = ["design_error", str(error)]
        if index_root is not None:
            result["index"] = ["error", f"cannot index the RTL: {error}"]
        return result
    if outside:
        result["graph"] = ["design_error", f"{Path(outside[0]).resolve()} is not inside the source root {base}"]
    else:
        try:
            result["graph"] = ["ok", dump_design_graph(lower_design(compiled, base))]
        except DesignError as error:
            result["graph"] = ["design_error", str(error)]
    if index_root is not None:
        try:
            index = AssertionIndex.from_compiled(compiled, index_root)
            result["index"] = ["ok", base64.b64encode(pickle.dumps(index)).decode("ascii")]
        except AnchorLookupError as error:
            result["index"] = ["error", f"cannot index the RTL: {error}"]
    return result


def _in_child(request: dict[str, Any], timeout_s: float) -> dict[str, Any] | str:
    """The child's result, or why there is none (a timeout message starts with "timeout:")."""
    payload = json.dumps({"sys_path": sys.path, **request}).encode()
    deadline = time.monotonic() + timeout_s
    proc = subprocess.Popen(
        [sys.executable, "-c", _BOOTSTRAP],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    pending: bytes | None = payload
    try:
        while True:
            try:
                out, err = proc.communicate(pending, timeout=POLL_S)
                break
            except subprocess.TimeoutExpired:
                pending = None  # sent; a retry must not send it again
                if time.monotonic() >= deadline:
                    return f"timeout:elaborating the design exceeded {timeout_s:g} s"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    try:
        result = json.loads(out)
        if not isinstance(result, dict) or "graph" not in result:
            raise ValueError
        return result
    except ValueError:
        tail = err.decode("utf-8", errors="replace").strip()[-500:]
        return f"the elaboration process exited with status {proc.returncode} without a result: {tail}"


def build_shared_graph(
    files: Sequence[Path], root: Path, top: str | None, directory: Path, *, timeout_s: float | None,
    include_dirs: Sequence[Path] = (), defines: Sequence[str] = (), index_root: Path | None = None,
) -> SharedGraph:
    """Compile ``files`` once; write the graph (0600) into ``directory`` and,
    with ``index_root``, build the assertion index from the same compilation."""
    request: dict[str, Any] = {
        "files": [str(f) for f in files], "root": str(root), "top": top,
        "include_dirs": [str(d) for d in include_dirs], "defines": list(defines),
        "index_root": None if index_root is None else str(index_root),
    }
    found = elaborate(**request) if timeout_s is None else _in_child(request, timeout_s)
    if isinstance(found, str):
        timed_out = found.startswith("timeout:")
        message = found.removeprefix("timeout:")
        return SharedGraph(None, "CAUSAL_TIMEOUT" if timed_out else "CAUSAL_FAILED", message,
                           index_error=None if index_root is None else message)
    index, index_error = None, None
    if found["index"] is not None:
        kind, value = found["index"]
        if kind == "ok":
            index = pickle.loads(base64.b64decode(value))  # noqa: S301 - written by our own child
        else:
            index_error = str(value)
    kind, payload = found["graph"]
    if kind == "ok":
        path = directory / "design_graph.json"
        try:
            write_private(path, payload)
        except OSError as error:
            return SharedGraph(None, "CAUSAL_FAILED", f"cannot write the shared design graph: {error}",
                               index, index_error)
        return SharedGraph(path, index=index, index_error=index_error)
    code = "CAUSAL_DESIGN_ERROR" if kind == "design_error" else "CAUSAL_FAILED"
    return SharedGraph(None, code, str(payload), index, index_error)


__all__ = ["SharedGraph", "build_shared_graph", "elaborate"]
