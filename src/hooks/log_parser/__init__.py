"""Simulator log ingestion (Dev 2).

``parse_log`` turns a Verilator or Icarus Verilog log into ``RawFailureEvent``
records, excluding every compile-time diagnostic; ``LogAnchorResolver`` turns
one event into a ``FailureAnchor`` using the elaborated RTL and the trace.
"""

from src.hooks.log_parser.config import (
    CONFIG_FILENAME,
    LogConfigError,
    LogParserConfig,
    LogRunsConfig,
    LogRule,
    WaverootConfig,
    canonical_time_unit,
    load_config,
    load_config_from,
    log_time_to_ps,
    parse_config,
    parse_time_unit,
)
from src.hooks.log_parser.hierarchy import (
    HierarchyError,
    canonical_trace_path,
    path_candidates,
    scope_matches,
    split_path,
)
from src.hooks.log_parser.parser import (
    BUILTIN_RULES,
    BuildFailedError,
    CompileDiagnostic,
    LogContext,
    LogMatch,
    LogParseError,
    LogScan,
    UnclassifiedLinesError,
    match_record,
    parse_log,
    scan_log,
)
from src.hooks.log_parser.resolver import AnchorResolutionError, LogAnchorResolver, ResolverConfig

__all__ = [
    "BUILTIN_RULES",
    "CONFIG_FILENAME",
    "AnchorResolutionError",
    "BuildFailedError",
    "CompileDiagnostic",
    "HierarchyError",
    "LogAnchorResolver",
    "LogConfigError",
    "LogContext",
    "LogMatch",
    "LogParseError",
    "LogParserConfig",
    "LogRunsConfig",
    "LogRule",
    "LogScan",
    "ResolverConfig",
    "UnclassifiedLinesError",
    "WaverootConfig",
    "canonical_time_unit",
    "canonical_trace_path",
    "load_config",
    "load_config_from",
    "log_time_to_ps",
    "match_record",
    "parse_config",
    "parse_log",
    "parse_time_unit",
    "path_candidates",
    "scan_log",
    "scope_matches",
    "split_path",
]
