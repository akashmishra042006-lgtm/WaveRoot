"""``.waveroot.yml``: the log time unit and optional custom log rules.

Example::

    version: 1
    log_parser:
      time_unit: 1ps          # unit of the bare tick counts the simulator prints
      rules:
        - name: uvm_error
          source: sim_log_error
          pattern: '^UVM_ERROR (?P<file>[^(]+)\\((?P<line>\\d+)\\) @ (?P<time>\\d+): (?P<scope>\\S+) (?P<message>.*)$'

``time_unit`` is the simulator's global time precision, which is the unit both
Verilator 5 and Icarus Verilog 12 print run-time times in. A rule may override
it. A time printed with its own unit (``55.000ns``) needs none.

A rule's ``pattern`` is a Python regular expression matched at the start of a
record of ``lines`` consecutive log lines joined by newlines. Its named groups
fill the event: ``time``, ``file``, ``line``, ``scope`` (the hierarchical scope
the simulator printed), ``label`` (the failing assertion's label, which the
resolver checks against the RTL; not a message ID), ``message``, ``expected``,
``actual``, ``signal``, and ``severity`` (kept in the raw message only). Custom rules are tried in file order before the built-in rules, and the
first rule that matches a record wins. They can never turn a compile-time
diagnostic into an event: those lines are classified first.
"""

from __future__ import annotations

import re
from fractions import Fraction
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, model_validator

from src.contracts import AnchorSource, TimeUnit, UnsupportedPrecisionError, to_picoseconds

CONFIG_FILENAME: Final = ".waveroot.yml"
RULE_GROUPS: Final = frozenset(
    {"time", "file", "line", "scope", "label", "message", "expected", "actual", "signal", "severity"}
)
MAX_RULE_LINES: Final = 8

_UNIT_RE: Final = re.compile(r"(1|10|100)\s*(s|ms|us|ns|ps|fs)")
_TICKS_RE: Final = re.compile(r"[0-9]+")
_QUANTITY_RE: Final = re.compile(r"([0-9]+)(?:\.([0-9]+))?\s*(s|ms|us|ns|ps|fs)")
_FS_PER_UNIT: Final = {"s": 10**15, "ms": 10**12, "us": 10**9, "ns": 10**6, "ps": 10**3, "fs": 1}


class LogConfigError(ValueError):
    """``.waveroot.yml`` or a log rule is malformed."""


def parse_time_unit(text: str) -> tuple[int, TimeUnit]:
    """``"1ps"``, ``"10 ns"`` or ``"100fs"`` as (magnitude, unit)."""
    match = _UNIT_RE.fullmatch(text.strip())
    if match is None:
        raise LogConfigError(f"time unit {text!r} is not 1, 10, or 100 followed by s, ms, us, ns, ps, or fs")
    return int(match.group(1)), TimeUnit(match.group(2))


def canonical_time_unit(text: str) -> str:
    """One spelling of a time unit: ``"1ps"``, ``"10ns"``. A bare unit (``"ps"``) means 1."""
    stripped = text.strip()
    if stripped in _FS_PER_UNIT:
        stripped = f"1{stripped}"
    magnitude, unit = parse_time_unit(stripped)
    return f"{magnitude}{unit.value}"


def log_time_to_ps(text: str, unit: str | None) -> int | None:
    """Exact picoseconds of a time printed in a log, or None when its unit is unknown.

    A bare tick count needs ``unit``; a number with its own unit suffix, such as
    ``55.000ns``, is converted directly. Nothing is rounded: a value that is not
    a whole number of picoseconds raises ``UnsupportedPrecisionError``. Text that
    is neither form raises ``ValueError``.
    """
    stripped = text.strip()
    if _TICKS_RE.fullmatch(stripped):
        if unit is None:
            return None
        magnitude, base = parse_time_unit(unit)
        return to_picoseconds(int(stripped), magnitude, base)
    match = _QUANTITY_RE.fullmatch(stripped)
    if match is None:
        raise ValueError(f"{text!r} is neither a tick count nor a time with a unit")
    whole, fraction, suffix = match.group(1), match.group(2) or "", match.group(3)
    femtoseconds = Fraction(int(whole + fraction), 10 ** len(fraction)) * _FS_PER_UNIT[suffix]
    picoseconds = femtoseconds / 1000
    if picoseconds.denominator != 1:
        raise UnsupportedPrecisionError(f"{text!r} is not a whole number of picoseconds")
    return picoseconds.numerator


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LogRule(_Model):
    """One log rule. See the module docstring for the pattern and its groups."""

    name: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:\-]+$")]
    pattern: Annotated[str, Field(min_length=1)]
    source: AnchorSource
    simulators: tuple[str, ...] = ()
    lines: Annotated[int, Field(strict=True, ge=1, le=MAX_RULE_LINES)] = 1
    time_unit: str | None = None

    _regex: re.Pattern[str] = PrivateAttr()

    @model_validator(mode="after")
    def _compile(self) -> Self:
        try:
            regex = re.compile(self.pattern)
        except re.error as error:
            raise ValueError(f"rule {self.name}: pattern does not compile: {error}") from error
        unknown = set(regex.groupindex) - RULE_GROUPS
        if unknown:
            raise ValueError(
                f"rule {self.name}: unknown named group(s) {sorted(unknown)}; "
                f"allowed: {sorted(RULE_GROUPS)}"
            )
        if self.time_unit is not None:
            try:
                parse_time_unit(self.time_unit)
            except LogConfigError as error:
                raise ValueError(f"rule {self.name}: {error}") from error
        self._regex = regex
        return self

    @property
    def regex(self) -> re.Pattern[str]:
        return self._regex

    def applies_to(self, simulator: str) -> bool:
        return not self.simulators or simulator in self.simulators


class LogParserConfig(_Model):
    time_unit: str | None = None
    rules: tuple[LogRule, ...] = ()

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.time_unit is not None:
            try:
                parse_time_unit(self.time_unit)
            except LogConfigError as error:
                raise ValueError(str(error)) from error
        names = [rule.name for rule in self.rules]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate rule name(s): {duplicates}")
        return self


class LogRunsConfig(_Model):
    """``waveroot cluster --config``: run directories that hold a simulator log
    and its trace. Everything the log does not say is declared here, as
    ``waveroot explain --log`` takes it on the command line; nothing is guessed.

    Example::

        log_runs:
          log_file: sim.log        # the log's name in each run directory
          simulator: verilator     # or icarus
          clock: tb.clk            # trace paths
          reset: tb.rst_n
          reset_active: "0"
          include_dirs: [rtl]      # relative to this file
          defines: [CASE_A]
    """

    log_file: Annotated[str, Field(pattern=r"^[^/\\]+\.log$")] = "sim.log"
    simulator: Literal["verilator", "icarus"]
    clock: Annotated[str, Field(min_length=1)]
    reset: Annotated[str, Field(min_length=1)]
    reset_active: Literal["0", "1"]
    phase: Literal["before", "settled"] = "before"
    include_dirs: tuple[str, ...] = ()
    defines: tuple[str, ...] = ()
    simulator_roots: tuple[str, ...] = ()
    allow_unclassified: bool = False

    @model_validator(mode="before")
    @classmethod
    def _level_as_text(cls, data: Any) -> Any:
        # YAML reads an unquoted 0 or 1 as an integer; the level is the same.
        if isinstance(data, dict) and type(data.get("reset_active")) is int:
            return {**data, "reset_active": str(data["reset_active"])}
        return data


class WaverootConfig(_Model):
    version: Literal[1]
    log_parser: LogParserConfig = LogParserConfig()
    log_runs: LogRunsConfig | None = None


def parse_config(text: str, *, origin: str = CONFIG_FILENAME) -> WaverootConfig:
    """Validate ``.waveroot.yml`` text. Raises ``LogConfigError`` with the reason."""
    try:
        data: Any = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise LogConfigError(f"{origin}: not valid YAML: {error}") from error
    if not isinstance(data, dict):
        raise LogConfigError(f"{origin}: expected a mapping with 'version: 1'")
    try:
        return WaverootConfig.model_validate(data)
    except ValidationError as error:
        raise LogConfigError(f"{origin}: {error}") from error


def load_config(path: Path | str) -> WaverootConfig:
    """Read and validate a ``.waveroot.yml`` file."""
    file = Path(path)
    return parse_config(file.read_text(encoding="utf-8"), origin=str(file))


def load_config_from(directory: Path | str) -> WaverootConfig | None:
    """``directory/.waveroot.yml`` if it exists, else None (built-in rules only)."""
    file = Path(directory) / CONFIG_FILENAME
    return load_config(file) if file.is_file() else None
