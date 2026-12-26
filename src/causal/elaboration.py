"""One SystemVerilog compilation, shared by the design graph and the assertion index.

``compile_design`` parses and elaborates the RTL once, with the include
directories and defines the simulator was given, and records every file the
preprocessor read through `` `include`` (transitively). ``build_design_graph``
and ``AssertionIndex.build`` both start from it, so a caller that needs both
(``waveroot cluster`` over simulator logs) elaborates the design once and both
see exactly the same compilation (Phase 3 gate G2b).
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyslang
from pyslang import ast, syntax


class DesignError(Exception):
    """The RTL could not be read, elaborated, or matched to a top module."""


@dataclass(frozen=True)
class IncludedFile:
    """A file read through `` `include``: its path (relative to the source root
    when it lies inside it, else absolute, ``/``-separated) and its SHA-256."""

    path: str
    sha256: str


@dataclass(frozen=True)
class IncludeSearch:
    """One `` `include "name"`` directive: the file it is in (``source``), the
    name as written, and the file it read (``resolved``). Paths are shown as in
    ``IncludedFile``. Kept so a check can repeat the search (``search_include``)."""

    source: str
    name: str
    resolved: str


@dataclass(frozen=True)
class CompiledDesign:
    """An elaborated design. ``files`` are the sources as given (resolved,
    sorted); ``includes`` every other file the preprocessor read."""

    compilation: Any  # pyslang.ast.Compilation
    manager: Any  # pyslang.SourceManager
    instance: Any  # the top InstanceSymbol
    files: tuple[Path, ...]
    includes: tuple[Path, ...]
    include_dirs: tuple[str, ...]
    defines: tuple[str, ...]
    top: str | None = None  # as requested; ``instance`` is what it elaborated to
    searches: tuple[tuple[Path, str, Path], ...] = ()  # (including file, name, file read)


def search_include(name: str, includer: Path, include_dirs: Sequence[Path | str]) -> Path | None:
    """The file slang's preprocessor reads for `` `include "name"`` in ``includer``:
    the including file's own directory first, then ``include_dirs`` in order
    (``tests/test_causal.py`` checks this against slang). An absolute ``name``
    is that file. Links are followed. ``None``: not found."""
    for directory in (includer.parent, *(Path(d) for d in include_dirs)):
        candidate = directory / name
        if candidate.is_file():
            return candidate.resolve()
    return None


def compile_design(
    files: Sequence[Path | str],
    *,
    top: str | None = None,
    include_dirs: Sequence[Path | str] = (),
    defines: Sequence[str] = (),
) -> CompiledDesign:
    """Parse and elaborate ``files``; ``top`` is elaborated as the root.

    ``defines`` are ``NAME`` or ``NAME=VALUE`` strings. ``top`` is elaborated as
    the root even if another module in the sources instantiates it, so a DUT
    can be analyzed from a file that also holds its testbench. It may be omitted
    when the sources elaborate to exactly one top-level module. Raises
    ``DesignError`` for a missing file, no files, an unresolved top module, or
    an elaboration error.
    """
    paths: list[Path] = []
    for entry in files:
        path = Path(entry).resolve()
        if not path.is_file():
            raise DesignError(f"source file not found: {entry}")
        paths.append(path)
    if not paths:
        raise DesignError("no source files were given")
    paths = sorted(set(paths))

    options = pyslang.parsing.PreprocessorOptions()
    options.predefines = list(defines)
    options.additionalIncludePaths = [str(Path(d).resolve()) for d in include_dirs]
    compilation_options = ast.CompilationOptions()
    if top is not None:
        compilation_options.topModules = {top}
    bag = pyslang.Bag([options, compilation_options])
    manager = pyslang.SourceManager()
    compilation = ast.Compilation(bag)
    trees = [syntax.SyntaxTree.fromFile(str(path), manager, bag) for path in paths]
    for tree in trees:
        compilation.addSyntaxTree(tree)

    given = {os.path.normcase(str(path)) for path in paths}
    included: dict[str, Path] = {}
    searches: set[tuple[Path, str, Path]] = set()
    for tree in trees:
        for directive in tree.getIncludeDirectives():
            if directive.buffer is None or not directive.buffer.id:
                continue  # not found: reported as an elaboration error below
            full = Path(manager.getFullPath(directive.buffer.id)).resolve()
            key = os.path.normcase(str(full))
            if key not in given:
                included.setdefault(key, full)
            if not directive.isSystem or Path(directive.path).is_absolute():
                # A relative <name> only searches system directories, which are never set.
                # An absolute name is not searched for, but it may be a link to another file.
                includer = Path(manager.getFullPath(directive.syntax.sourceRange.start.buffer)).resolve()
                searches.add((includer, str(directive.path), full))

    instances = list(compilation.getRoot().topInstances)
    missing_top = top is not None and not any(candidate.name == top for candidate in instances)
    engine = pyslang.DiagnosticEngine(manager)
    errors = [
        f"{manager.getFileName(d.location)}:{manager.getLineNumber(d.location)}: "
        f"{engine.formatMessage(d)}"
        for d in compilation.getAllDiagnostics()
        # slang's own report of an unknown top is replaced by the clearer one below
        if d.isError() and not (missing_top and d.code == pyslang.Diags.InvalidTopModule)
    ]
    if errors:
        raise DesignError("SystemVerilog elaboration failed:\n" + "\n".join(errors))
    if missing_top:
        raise DesignError(f"top module {top!r} not found in the sources")
    if top is None:
        if len(instances) != 1:
            names = ", ".join(sorted(candidate.name for candidate in instances)) or "none"
            raise DesignError(f"expected exactly one top module, found: {names}")
        instance = instances[0]
    else:
        instance = next(candidate for candidate in instances if candidate.name == top)
    return CompiledDesign(
        compilation=compilation,
        manager=manager,
        instance=instance,
        files=tuple(paths),
        includes=tuple(sorted(included.values())),
        include_dirs=tuple(Path(d).resolve().as_posix() for d in include_dirs),
        defines=tuple(defines),
        top=top,
        searches=tuple(sorted(searches)),
    )


def shown_path(path: Path, root: Path) -> str:
    """``path`` relative to ``root`` when it lies inside it, else absolute; ``/``-separated."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def include_searches(compiled: CompiledDesign, root: Path) -> tuple[IncludeSearch, ...]:
    """``compiled.searches`` with paths shown relative to ``root`` where possible."""
    return tuple(
        IncludeSearch(shown_path(source, root), name, shown_path(resolved, root))
        for source, name, resolved in compiled.searches
    )


def included_files(compiled: CompiledDesign, root: Path) -> tuple[IncludedFile, ...]:
    """``compiled.includes`` hashed, with paths relative to ``root`` where possible."""
    return tuple(
        IncludedFile(shown_path(path, root), hashlib.sha256(path.read_bytes()).hexdigest())
        for path in compiled.includes
    )
