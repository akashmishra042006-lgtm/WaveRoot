"""Classify a Phase 3 gate run in CI (.github/workflows/p3-gate.yml).

Reads the gate's JUnit file and decides whether the grade was attempted:
- **skipped**: every gate test was skipped (Part 2 not on the branch). There
  are no outputs to keep, and that is expected.
- **attempted**: any gate test ran, or the JUnit file is missing, malformed or
  can't be opened (pytest crashed, so the run can't be shown to be a skip).
  An attempted grade must leave every raw output in ``WAVEROOT_P3_E2E_OUT``;
  if one is missing, this exits 1 so the loss can't pass unnoticed.

Writes ``attempted=true|false`` to ``GITHUB_OUTPUT`` and a short summary to
``GITHUB_STEP_SUMMARY`` when those are set.
"""

from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

REQUIRED = ("cluster_report.json", "grade.json", "gate_rules.json")


def classify(junit: Path) -> tuple[bool, str]:
    """Return (attempted, reason)."""
    if not junit.is_file():
        return True, f"no JUnit file at {junit}: pytest did not finish, so this is not a known skip"
    try:
        cases = list(ET.parse(junit).getroot().iter("testcase"))
    except (ET.ParseError, OSError) as exc:
        return True, f"unreadable JUnit file ({type(exc).__name__}: {exc}): not a known skip"
    if not cases:
        return True, "the JUnit file lists no gate tests: not a known skip"
    skips = [s for s in (c.find("skipped") for c in cases) if s is not None]
    if len(skips) == len(cases):
        reasons = sorted({(s.get("message") or "").strip() for s in skips} - {""})
        return False, "all gate tests skipped: " + "; ".join(reasons)
    ran = len(cases) - len(skips)
    return True, f"{ran} of {len(cases)} gate tests ran"


def missing_outputs(out: Path) -> list[str]:
    return [name for name in REQUIRED if not (out / name).is_file()]


def _emit(key: str, line: str) -> None:
    target = os.environ.get(key)
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def main() -> int:
    log_dir = Path(os.environ["P3_E2E_LOG"])
    out_dir = Path(os.environ["WAVEROOT_P3_E2E_OUT"])
    attempted, reason = classify(log_dir / "junit.xml")
    _emit("GITHUB_OUTPUT", f"attempted={'true' if attempted else 'false'}")
    if not attempted:
        print(f"Phase 3 gate skipped (expected): {reason}")
        _emit("GITHUB_STEP_SUMMARY", f"**Phase 3 gate skipped** (expected): {reason}")
        return 0
    missing = missing_outputs(out_dir)
    if missing:
        message = (f"Phase 3 gate attempted ({reason}) but its raw outputs are missing: "
                   f"{', '.join(missing)}. The pytest log and JUnit file are uploaded.")
        print(f"::error::{message}")
        _emit("GITHUB_STEP_SUMMARY", f"**{message}**")
        return 1
    print(f"Phase 3 gate attempted ({reason}); raw outputs present: {', '.join(REQUIRED)}")
    _emit("GITHUB_STEP_SUMMARY", f"**Phase 3 gate attempted** ({reason}); raw outputs uploaded as `p3-e2e-outputs`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
