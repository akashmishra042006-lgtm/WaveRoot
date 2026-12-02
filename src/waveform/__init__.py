"""Track A: waveform parsing, time queries, and golden-model comparison."""

from src.waveform.cache import (
    CACHE_FORMAT_VERSION,
    DEFAULT_CACHE_DIR,
    cache_key,
    load_cached,
)
from src.waveform.diff_engine import compare, compare_files
from src.waveform.fst import (
    ConversionFailedError,
    ConverterUnavailableError,
    convert_fst_to_vcd_text,
    load_trace,
)
from src.waveform.options import (
    WaveformOptions,
    add_waveform_arguments,
    exit_code,
    options_from_namespace,
    run_comparison,
)
from src.waveform.parser import (
    InvalidTraceError,
    ParsedTrace,
    SkippedVariable,
    UnsupportedTraceError,
    VcdWaveformProvider,
    parse_vcd,
)
from src.waveform.select import match_paths
from src.waveform.timeline import TimelineError, observation_at_edge

__all__ = [
    "CACHE_FORMAT_VERSION",
    "DEFAULT_CACHE_DIR",
    "ConversionFailedError",
    "ConverterUnavailableError",
    "InvalidTraceError",
    "ParsedTrace",
    "SkippedVariable",
    "TimelineError",
    "UnsupportedTraceError",
    "VcdWaveformProvider",
    "WaveformOptions",
    "add_waveform_arguments",
    "cache_key",
    "compare",
    "compare_files",
    "convert_fst_to_vcd_text",
    "exit_code",
    "load_cached",
    "load_trace",
    "match_paths",
    "observation_at_edge",
    "options_from_namespace",
    "parse_vcd",
    "run_comparison",
]
