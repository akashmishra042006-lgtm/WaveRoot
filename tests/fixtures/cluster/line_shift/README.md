# A line-shifting commit (Phase 3 P1-T2)

`rtl/mutant/fifo.sv` is `benchmarks/case_01_fifo_wrap/rtl/mutant/fifo.sv` (the
shipped bug at its line 38) with **one unrelated comment line inserted at line
3**, so every later line moves down by one. It is copied byte-for-byte,
because the reports' SHA-256 must match.

`reports/` holds real `waveroot analyze --json` output for this "second
commit" on the 9 schedules where the shipped mutant fails, produced on
December 8, 2026 with a temporary copy of the case directory. The waveform
windows are dropped. The source root for these reports is this directory.

Each report pairs with `../real/case_01_fifo_wrap__<schedule>.json`. The
signatures must be identical, because line numbers are not hashed (spec
§18.2.3).
