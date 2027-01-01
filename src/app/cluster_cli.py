"""``waveroot cluster``: collapse a regression's failures into root causes (spec §18).

Two inputs:

* ``waveroot cluster --report REPORT.json`` renders a saved ``ClusterReport``.
* ``waveroot cluster ARTIFACTS_DIR ...`` builds one from a regression's
  artifacts through Phase 3 Part 2's batch runner. Until that runner exists, this
  form refuses (exit 2) rather than produce a report it cannot back.

A report built from ARTIFACTS_DIR is also saved in the cluster store
(``src/app/cluster_store.py``, under ``--state-dir``, default ``.waveroot``) as
its branch's latest run, which ``waveroot serve`` shows. A report that cannot be
stored is still printed, with a warning; the exit code stays the report's.

Outputs: a terminal summary (default), ``--json`` (the validated report), and ``--markdown OUT.md``, a
self-contained PR comment that stays under ``MARKDOWN_LIMIT`` bytes and holds no
external URL.

Exit codes (spec §18.5.5, in line with §8.4): 0 when at least one artifact was
scanned and none failed; 1 when any artifact failed, localized or not; 2 when the
batch itself is unusable (no artifacts scanned, an unreadable or invalid report,
a missing artifacts directory, no batch runner yet, or Part 2's
``BatchUnusableError``, including its ``HistoryStoreError``). Any other exception
from the batch runner is a bug: it also exits 2, never 1 ("failing artifacts"),
and its traceback goes to stderr so it stays visible.
"""

from __future__ import annotations

import argparse
import importlib
import math
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, TextIO

from src.app.cluster_store import DEFAULT_STATE_DIR, ClusterStoreError, save_cluster_report
from src.app.explain import _Style, use_color
from src.cluster.contracts import (
    ClusterReport,
    DriftStatus,
    FailureCluster,
    ResolvedSignature,
    SignatureKind,
)
from src.contracts import AssertionValidation, ProvenanceKind

MARKDOWN_LIMIT = 15_000  # bytes; GitHub comments allow 65,536, Phase 4's Action posts this
EXIT_PASS, EXIT_FAIL, EXIT_UNUSABLE = 0, 1, 2
SHOWN_MEMBERS = 5  # per cluster in the terminal; --json has them all
DEFAULT_HISTORY_DB = DEFAULT_STATE_DIR / "history.db"  # the playbook's name; --db overrides
DEFAULT_TRACE_TIMEOUT_S = 300.0
DEFAULT_LOOKBACK_RUNS = 10
DEFAULT_FUZZY_THRESHOLD = 0.80

# Part 2's seam: (artifacts_dir, options) -> ClusterReport. None until Part 2 lands.
ReportBuilder = Callable[[Path, "BuildOptions"], ClusterReport]


class ClusterInputError(Exception):
    """The batch is unusable (exit 2)."""


class BuilderCrash(ClusterInputError):
    """The batch runner raised something other than its "unusable" errors: a bug (exit 2)."""

    def __init__(self, error: BaseException) -> None:
        super().__init__(f"the batch runner failed unexpectedly ({type(error).__name__}: {error}); this is a bug")
        self.trace = "".join(traceback.format_exception(error))


@dataclass(frozen=True)
class BuildOptions:
    """What ``waveroot cluster ARTIFACTS_DIR`` passes to Part 2's batch runner."""

    rtl: tuple[Path, ...] = ()
    top: str | None = None
    workers: int = 1
    db: Path | None = DEFAULT_HISTORY_DB
    commit_sha: str | None = None
    branch: str | None = None
    rtl_root: Path | None = None
    # Track B's trace path of the analyzed instance and the unnamed-root mapping,
    # for artifacts that still need analysis (anchor captures, simulator logs).
    trace_scope: str | None = None
    unnamed_root: str | None = None
    trace_timeout_s: float = DEFAULT_TRACE_TIMEOUT_S
    case_dirs: tuple[Path, ...] = ()
    localize_truncated: bool = False
    fuzzy_threshold: float | None = DEFAULT_FUZZY_THRESHOLD
    merge_same_driver: bool = False
    history_without_source: bool = False
    lookback_runs: int = DEFAULT_LOOKBACK_RUNS
    # A .waveroot.yml declaring log_runs (Part 2's P2-T4); never looked up implicitly.
    config: Path | None = None


def report_builder() -> ReportBuilder | None:
    """Part 2's batch entry point, when it exists (``src.cluster.batch.build_cluster_report``)."""
    try:
        batch = importlib.import_module("src.cluster.batch")
    except ModuleNotFoundError as error:
        if error.name != "src.cluster.batch":
            raise  # a real import error inside Part 2's module is not "not there yet"
        return None
    builder = getattr(batch, "build_cluster_report", None)
    return builder if callable(builder) else None


def unusable_errors() -> tuple[type[Exception], ...]:
    """Part 2's "batch unusable" errors (``src.cluster.options.BatchUnusableError``,
    whose subclasses include ``HistoryStoreError``), when Part 2 is present."""
    try:
        options = importlib.import_module("src.cluster.options")
    except ModuleNotFoundError as error:
        if error.name != "src.cluster.options":
            raise
        return ()
    cls = getattr(options, "BatchUnusableError", None)
    return (cls,) if isinstance(cls, type) and issubclass(cls, Exception) else ()


def load_report(path: Path) -> ClusterReport:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ClusterInputError(f"cannot read {path}: {error}") from None
    try:
        return ClusterReport.model_validate_json(text)
    except ValueError as error:
        raise ClusterInputError(f"{path} is not a valid cluster report: {error}") from None


def build_report(artifacts: Path, options: BuildOptions) -> ClusterReport:
    if not artifacts.is_dir():
        raise ClusterInputError(f"artifacts directory {artifacts} does not exist")
    builder = report_builder()
    if builder is None:
        raise ClusterInputError(
            "clustering an artifacts directory needs Phase 3 Part 2's batch runner "
            "(src/cluster/batch.py), which is not on this branch yet; render a saved "
            "report with --report REPORT.json"
        )
    unusable = unusable_errors()
    try:
        return builder(artifacts, options)
    except ClusterInputError:
        raise
    except unusable as error:
        raise ClusterInputError(str(error)) from None
    except Exception as error:  # noqa: BLE001 - a bug in the runner: exit 2 with its traceback
        raise BuilderCrash(error) from error


def exit_code(report: ClusterReport) -> int:
    """Spec §18.5.5."""
    if report.scanned_artifacts == 0:
        return EXIT_UNUSABLE
    return EXIT_FAIL if report.total_artifacts else EXIT_PASS


# -- shared text -----------------------------------------------------------


def headline(report: ClusterReport) -> str:
    if report.scanned_artifacts == 0:
        return "No artifacts were found, so nothing is known about this regression."
    if report.total_artifacts == 0:
        return f"0 of {report.scanned_artifacts} scanned runs failed."
    roots = sum(1 for c in report.clusters if c.signature.kind is SignatureKind.ROOT_CAUSE)
    unlocalized = report.total_artifacts - report.localized_count
    text = (
        f"{report.total_artifacts} failing run(s) of {report.scanned_artifacts} scanned "
        f"collapsed into {roots} root cause(s)"
    )
    if unlocalized:
        text += f"; {unlocalized} run(s) not localized"
    return text + "."


def suspect(cluster: FailureCluster) -> str:
    cone = cluster.signature.normalized_cone
    if cone is None:
        return "-"
    lines = str(cone.line_start) if cone.line_start == cone.line_end else f"{cone.line_start}-{cone.line_end}"
    return f"{cone.rtl_file}:{lines}"


def bucket(cluster: FailureCluster) -> str:
    key = cluster.signature.fallback_key
    kind = cluster.signature.kind.value
    return f"{kind} ({key})" if key else kind


def drift(status: DriftStatus) -> str:
    return status.value.upper()


def new_count(report: ClusterReport) -> int:
    return sum(1 for c in report.clusters if c.drift_status is DriftStatus.NEW)


def resolved_text(entry: ResolvedSignature) -> str:
    where = ""
    if entry.signature is not None and entry.signature.normalized_cone is not None:
        cone = entry.signature.normalized_cone
        where = f", {cone.rtl_file}:{cone.line_start}"
    last = f", last seen at {entry.last_seen_commit}" if entry.last_seen_commit else ""
    return f"{entry.signature_id} {entry.human_label} ({entry.kind.value}{where}; {entry.last_blast_radius} run(s){last})"


def same_register(cluster: FailureCluster, ranks: dict[str, int]) -> str:
    """``#2, #3``: the other root causes driving this cluster's register
    (spec §18.3.6), by their rank in this report. A link, never a merge."""
    return ", ".join(f"#{ranks[other]}" for other in cluster.same_register_as if other in ranks)


SAME_REGISTER_NOTE: Final = ("not merged: one bug ranked at different lines in different runs, "
                             "or more than one bug in that register")


def sva_label(cluster: FailureCluster) -> str:
    sva = cluster.suggested_sva
    assert sva is not None
    if sva.validation is AssertionValidation.CANDIDATE:
        return "candidate, not validated"
    return f"{sva.validation.value} by {sva.tool}" if sva.tool else sva.validation.value


# -- terminal --------------------------------------------------------------


def _table(rows: list[list[str]]) -> list[str]:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return ["  " + "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in rows]


def render_text(report: ClusterReport, *, color: bool) -> str:
    s = _Style(color)
    title = f"WaveRoot cluster  {report.run_id}"
    if report.commit_sha:
        title += f"  @ {report.commit_sha}"
    if report.branch:
        title += f" ({report.branch})"
    out = [s.bold(title)]
    if report.provenance.kind is ProvenanceKind.SYNTHETIC_FIXTURE:
        out.append(s.yellow("NOTE: fixture report — hand-authored, not analysis"))
    out += ["", headline(report)]
    if new_count(report):
        out.append(s.red(f"{new_count(report)} new root cause(s) since the last comparable run."))

    roots = [c for c in report.clusters if c.signature.kind is SignatureKind.ROOT_CAUSE]
    fallbacks = [c for c in report.clusters if c.signature.kind is not SignatureKind.ROOT_CAUSE]
    paint = {DriftStatus.NEW: s.red, DriftStatus.PERSISTENT: s.yellow, DriftStatus.FLAKY: s.yellow}
    if roots:
        out += ["", s.bold("Root causes") + s.dim("  (ranked by failing runs)")]
        rows = [["#", "signature", "drift", "runs", "top suspect", "representative"]]
        for i, c in enumerate(roots, 1):
            rows.append([str(i), c.signature.signature_id, drift(c.drift_status), str(c.blast_radius),
                         suspect(c), c.representative_member.test_name])
        table = _table(rows)
        out.append(s.dim(table[0]))
        for line, c in zip(table[1:], roots, strict=True):
            out.append(paint[c.drift_status](line) if c.drift_status in paint else line)
        ranks = {c.signature.signature_id: i for i, c in enumerate(roots, 1)}
        for i, c in enumerate(roots, 1):
            out += ["", f"{s.bold(f'#{i}')} {c.signature.human_label}"]
            out.append(f"  modules   {', '.join(c.affected_modules)}")
            if c.same_register_as:
                out.append(f"  same register as {same_register(c, ranks)}  {s.dim('(' + SAME_REGISTER_NOTE + ')')}")
            if c.first_seen_commit:
                out.append(f"  first seen {c.first_seen_commit}")
            if c.merged_signature_ids:
                out.append(f"  merged    {', '.join(c.merged_signature_ids)} (near-duplicate signatures, listed)")
            if c.representative_report_path:
                out.append(f"  report    {c.representative_report_path}")
            out += _members(c, s)
            if c.suggested_sva is not None:
                out.append(f"  suggested assertion  {s.dim('(' + sva_label(c) + ')')}")
                out += [f"    {line}" for line in c.suggested_sva.text.splitlines()]
    if fallbacks:
        out += ["", s.bold("Not localized") + s.dim("  (no root cause; never merged with root causes)")]
        for c in fallbacks:
            out.append(f"  {bucket(c)}: {c.blast_radius} run(s)  {c.signature.signature_id}  {c.signature.human_label}")
            out += _members(c, s)
    if report.resolved:
        out += ["", s.bold("Resolved") + s.dim("  (failed in an earlier run; every test that failed with it passes now)")]
        out += [f"  {s.green(resolved_text(r))}" for r in report.resolved]
    return "\n".join(out) + "\n"


def _members(cluster: FailureCluster, s: _Style) -> list[str]:
    lines = []
    for m in cluster.members[:SHOWN_MEMBERS]:
        mark = " (merged)" if m.signature_id != cluster.signature.signature_id else ""
        note = f"  {s.dim(m.detail)}" if m.detail else ""
        lines.append(f"    {m.test_name}  {m.artifact_path}{mark}{note}")
    hidden = len(cluster.members) - SHOWN_MEMBERS
    if hidden > 0:
        lines.append(s.dim(f"    ... and {hidden} more (--json lists every member)"))
    return lines


# -- markdown --------------------------------------------------------------


def _cell(text: str) -> str:
    """A table cell: no pipes or newlines, and no autolinked URL."""
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").replace("://", ":&#47;&#47;")


def _code(text: str) -> str:
    return "`" + text.replace("`", "'") + "`"


def render_markdown(report: ClusterReport, *, limit: int = MARKDOWN_LIMIT) -> str:
    """A PR comment of at most ``limit`` UTF-8 bytes; drops whole rows and says how many."""
    head = ["### WaveRoot regression triage", ""]
    if report.provenance.kind is ProvenanceKind.SYNTHETIC_FIXTURE:
        head += ["> **Fixture report:** hand-authored, not analysis.", ""]
    meta = f"Run `{_cell(report.run_id)}`"
    if report.commit_sha:
        meta += f" at `{report.commit_sha}`"
    if report.branch:
        meta += f" on `{_cell(report.branch)}`"
    head += [f"**{_cell(headline(report))}** {meta}.", ""]
    if new_count(report):
        head += [f"**{new_count(report)} new** root cause(s) since the last comparable run.", ""]

    sections: list[tuple[list[str], list[str], str]] = []  # (header lines, rows, noun)
    roots = [c for c in report.clusters if c.signature.kind is SignatureKind.ROOT_CAUSE]
    ranks = {c.signature.signature_id: i for i, c in enumerate(roots, 1)}
    if roots:
        rows = [
            f"| {i} | {_code(c.signature.signature_id)} | {drift(c.drift_status)} | {c.blast_radius} "
            f"| {_code(suspect(c))} | {_cell(c.signature.human_label)}"
            f"{' (same register as ' + same_register(c, ranks) + ')' if c.same_register_as else ''} "
            f"| {_cell(c.representative_member.test_name)} |"
            for i, c in enumerate(roots, 1)
        ]
        sections.append((
            ["| # | Signature | Drift | Runs | Top suspect | Cause | Representative test |",
             "|---:|---|---|---:|---|---|---|"],
            rows, "root cause"))
    fallbacks = [c for c in report.clusters if c.signature.kind is not SignatureKind.ROOT_CAUSE]
    if fallbacks:
        rows = [f"| {_cell(bucket(c))} | {c.blast_radius} | {_cell(c.signature.human_label)} |" for c in fallbacks]
        sections.append((["", "**Not localized**", "", "| Bucket | Runs | Detail |", "|---|---:|---|"], rows, "bucket"))
    if report.resolved:
        rows = [f"| {_code(r.signature_id)} | {_cell(r.human_label)} | {r.last_blast_radius} |" for r in report.resolved]
        sections.append((["", "**Resolved**", "", "| Signature | Cause | Last runs |", "|---|---|---:|"], rows, "resolved"))
    merged = [c for c in roots if c.merged_signature_ids]
    footer = [""]
    if merged:
        footer.append(f"{len(merged)} root cause(s) include listed near-duplicate signatures; "
                      "`waveroot cluster --report` shows them.")
    if any(c.same_register_as for c in roots):
        footer.append("Root causes marked \"same register\" drive one register and are shown apart, "
                      f"{SAME_REGISTER_NOTE}.")
    if any(c.suggested_sva is not None for c in roots):
        footer.append("Suggested assertions are candidates, not validated.")
    footer.append("Generated by `waveroot cluster`.")

    def assemble(kept: list[int]) -> str:
        lines = list(head)
        for (header, rows, noun), n in zip(sections, kept, strict=True):
            lines += header + rows[:n]
            if n < len(rows):
                lines.append(f"\n_{len(rows) - n} more {noun}(s) not shown; see the full report._")
        return "\n".join(lines) + "\n" + "\n\n".join(footer) + "\n"

    kept = [len(rows) for _, rows, _ in sections]
    text = assemble(kept)
    while len(text.encode("utf-8")) > limit and any(kept):
        # Drop from the last section with rows first, so root causes go last.
        index = max(i for i, n in enumerate(kept) if n)
        kept[index] -= 1
        text = assemble(kept)
    if len(text.encode("utf-8")) > limit:
        raise ClusterInputError(f"the summary alone exceeds {limit} bytes")
    return text


# -- command ---------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("artifacts", type=Path, nargs="?", default=None,
                        help="a regression's artifacts directory")
    parser.add_argument("--report", type=Path, default=None, metavar="REPORT_JSON",
                        help="render a saved ClusterReport instead of building one")
    parser.add_argument("--rtl", type=Path, action="append", default=[], metavar="PATH",
                        help="with ARTIFACTS: RTL file or directory (repeatable)")
    parser.add_argument("--rtl-root", type=Path, default=None, metavar="DIR",
                        help="with ARTIFACTS: source root for the RTL paths shown in the report; relative --rtl "
                             "paths are still read from the working directory")
    parser.add_argument("--top", default=None, metavar="MODULE", help="with ARTIFACTS: top module")
    parser.add_argument("--workers", type=int, default=1, metavar="N", help="with ARTIFACTS: parallel workers")
    parser.add_argument("--db", type=Path, default=None, metavar="PATH",
                        help=f"with ARTIFACTS: history database for drift (default {DEFAULT_HISTORY_DB})")
    parser.add_argument("--history-without-source", action="store_true",
                        help="with ARTIFACTS: store no statement/predicate text in the history database")
    parser.add_argument("--lookback", type=int, default=None, metavar="N",
                        help=f"with ARTIFACTS: prior runs consulted for drift (default {DEFAULT_LOOKBACK_RUNS})")
    parser.add_argument("--commit-sha", default=None, metavar="SHA", help="with ARTIFACTS: this run's commit")
    parser.add_argument("--branch", default=None, help="with ARTIFACTS: this run's branch")
    parser.add_argument("--trace-scope", default=None, metavar="SCOPE",
                        help="with ARTIFACTS: trace path of the analyzed module instance, e.g. tb.dut, for "
                             "anchor captures and simulator logs (never guessed)")
    parser.add_argument("--unnamed-root", default=None, metavar="NAME",
                        help="with ARTIFACTS: name for the trace's unnamed root scope (e.g. TOP for older Verilator)")
    parser.add_argument("--trace-timeout", type=float, default=None, metavar="SECONDS",
                        help=f"with ARTIFACTS: per-trace Track B wall-clock limit (default {DEFAULT_TRACE_TIMEOUT_S:g} s)")
    parser.add_argument("--case-dir", type=Path, action="append", default=[], metavar="DIR",
                        help="with ARTIFACTS: extra directory holding <case_id>/manifest.json (repeatable)")
    parser.add_argument("--localize-truncated", action="store_true",
                        help="with ARTIFACTS: keep the rank-1 suspect of a truncated fail report instead of bucketing it unlocalized")
    parser.add_argument("--fuzzy-threshold", type=float, default=None, metavar="RATIO",
                        help=f"with ARTIFACTS: near-duplicate merge threshold in (0, 1] (default {DEFAULT_FUZZY_THRESHOLD:g})")
    parser.add_argument("--no-fuzzy", action="store_true",
                        help="with ARTIFACTS: disable near-duplicate merging")
    parser.add_argument("--merge-same-driver", action="store_true",
                        help="with ARTIFACTS: merge root causes driving the same register (default off)")
    parser.add_argument("--config", type=Path, default=None, metavar="WAVEROOT_YML",
                        help="with ARTIFACTS: a .waveroot.yml whose log_runs section says how to read run "
                             "directories holding a simulator log and its trace (never looked up implicitly)")
    parser.add_argument("--state-dir", type=Path, default=None, metavar="DIR",
                        help=f"with ARTIFACTS: where the report is stored for waveroot serve (default {DEFAULT_STATE_DIR})")
    parser.add_argument("--json", action="store_true", help="print the validated ClusterReport")
    parser.add_argument("--markdown", type=Path, default=None, metavar="OUT_MD",
                        help=f"also write a PR-comment summary (at most {MARKDOWN_LIMIT:,} bytes, no external URLs)")
    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                        help="ANSI colour (auto: only on a terminal, and never when NO_COLOR is set)")


def run(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    build_flags = [flag for flag, value in (
        ("--rtl", args.rtl), ("--rtl-root", args.rtl_root), ("--top", args.top),
        ("--workers", None if args.workers == 1 else args.workers),
        ("--db", args.db), ("--history-without-source", args.history_without_source or None),
        ("--lookback", args.lookback), ("--commit-sha", args.commit_sha), ("--branch", args.branch),
        ("--state-dir", args.state_dir), ("--trace-scope", args.trace_scope),
        ("--unnamed-root", args.unnamed_root), ("--trace-timeout", args.trace_timeout),
        ("--case-dir", args.case_dir), ("--localize-truncated", args.localize_truncated or None),
        ("--fuzzy-threshold", args.fuzzy_threshold), ("--no-fuzzy", args.no_fuzzy or None),
        ("--merge-same-driver", args.merge_same_driver or None), ("--config", args.config),
    ) if value not in (None, [])]
    try:
        if (args.artifacts is None) == (args.report is None):
            raise ClusterInputError("give exactly one of ARTIFACTS or --report REPORT.json")
        if args.report is not None:
            if build_flags:
                raise ClusterInputError(f"{', '.join(build_flags)} apply only when clustering ARTIFACTS")
            report = load_report(args.report)
        else:
            if args.workers < 1:
                raise ClusterInputError("--workers must be at least 1")
            trace_timeout_s = DEFAULT_TRACE_TIMEOUT_S if args.trace_timeout is None else args.trace_timeout
            if not math.isfinite(trace_timeout_s) or trace_timeout_s <= 0:
                raise ClusterInputError("--trace-timeout must be a positive finite number")
            lookback_runs = DEFAULT_LOOKBACK_RUNS if args.lookback is None else args.lookback
            if lookback_runs < 1:
                raise ClusterInputError("--lookback must be at least 1")
            if args.no_fuzzy and args.fuzzy_threshold is not None:
                raise ClusterInputError("give at most one of --fuzzy-threshold and --no-fuzzy")
            fuzzy_threshold: float | None
            if args.no_fuzzy:
                fuzzy_threshold = None
            else:
                fuzzy_threshold = DEFAULT_FUZZY_THRESHOLD if args.fuzzy_threshold is None else args.fuzzy_threshold
                if not math.isfinite(fuzzy_threshold) or not 0.0 < fuzzy_threshold <= 1.0:
                    raise ClusterInputError("--fuzzy-threshold must be in (0, 1]")
            report = build_report(args.artifacts, BuildOptions(
                tuple(args.rtl), args.top, args.workers, args.db or DEFAULT_HISTORY_DB, args.commit_sha, args.branch,
                rtl_root=args.rtl_root, trace_scope=args.trace_scope, unnamed_root=args.unnamed_root,
                trace_timeout_s=trace_timeout_s, case_dirs=tuple(args.case_dir),
                localize_truncated=args.localize_truncated, fuzzy_threshold=fuzzy_threshold,
                merge_same_driver=args.merge_same_driver, history_without_source=args.history_without_source,
                lookback_runs=lookback_runs, config=args.config))
        markdown = render_markdown(report) if args.markdown is not None else None
    except ClusterInputError as error:
        if isinstance(error, BuilderCrash):
            stderr.write(error.trace)
        print(f"waveroot cluster: {error}", file=stderr)
        return EXIT_UNUSABLE
    if args.artifacts is not None:
        try:
            save_cluster_report(args.state_dir or DEFAULT_STATE_DIR, report, args.artifacts)
        except (ClusterStoreError, OSError) as error:
            print(f"waveroot cluster: warning: the report was not stored for waveroot serve: {error}", file=stderr)
    if markdown is not None:
        try:
            args.markdown.write_text(markdown, encoding="utf-8")
        except OSError as error:
            print(f"waveroot cluster: cannot write {args.markdown}: {error}", file=stderr)
            return EXIT_UNUSABLE
    if args.json:
        stdout.write(report.model_dump_json(indent=2) + "\n")
    else:
        stdout.write(render_text(report, color=use_color(args.color, stdout)))
    return exit_code(report)


__all__: Sequence[str] = (
    "BuildOptions", "BuilderCrash", "ClusterInputError", "DEFAULT_HISTORY_DB", "MARKDOWN_LIMIT", "add_arguments", "build_report", "exit_code",
    "headline", "load_report", "render_markdown", "render_text", "report_builder", "run", "unusable_errors",
)
