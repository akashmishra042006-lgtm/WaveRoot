"""The vendored double-precision adder (benchmarks/fpu_adder, Phase 4 item 1).

These check provenance only: that the RTL and its licence are the pinned
upstream bytes. They are not functional coverage of the adder; its testbench
and runner come later.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

BENCH = Path(__file__).resolve().parents[2] / "benchmarks" / "fpu_adder"
RTL = BENCH / "rtl" / "double_adder.v"
LICENCE = BENCH / "COPYING.txt"
UPSTREAM_COMMIT = "c45d5e0a9f1b7e945e2be6770dbc1203825a05c4"
UPSTREAM_SHA256 = "fab4f4ccd43c8d45077c51e75687fcc4438903d08cb01d6360f33374978864cc"
LICENCE_SHA256 = "0f111bf03b5cc1d1478c17bc9e85bae461d4c92eba297210365f2f0f58091972"


def test_vendored_adder_is_the_pinned_upstream_file() -> None:
    upstream = (BENCH / "UPSTREAM.md").read_text()
    assert hashlib.sha256(RTL.read_bytes()).hexdigest() == UPSTREAM_SHA256
    assert UPSTREAM_SHA256 in upstream
    assert UPSTREAM_COMMIT in upstream
    assert RTL.read_text().startswith("//IEEE Floating Point Adder (Double Precision)\n"
                                      "//Copyright (C) Jonathan P Dawson 2013\n")


def test_the_mit_licence_is_kept_unchanged() -> None:
    assert hashlib.sha256(LICENCE.read_bytes()).hexdigest() == LICENCE_SHA256
    assert LICENCE_SHA256 in (BENCH / "UPSTREAM.md").read_text()
    assert "The above copyright notice and this permission notice shall be included" in LICENCE.read_text()
