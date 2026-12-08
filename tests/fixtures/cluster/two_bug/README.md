# Two bugs in one register's logic (Phase 3 P1-T1)

`rtl/mutant/fifo.sv` is `benchmarks/case_01_fifo_wrap/rtl/mutant/fifo.sv` with
the shipped bug **fixed** (line 38 toggles the wrap bit again) and a
**different** bug added at line 40 (`wptr <= wptr + 3'd2`, which skips an
entry). It is copied byte-for-byte, because the reports' SHA-256 must match.
Its header comment still says "mutant variant".

`reports/` holds real `waveroot analyze --json` output for this design on all 12
case_01 schedules (all fail), produced on December 8, 2026 with a temporary
copy of the case directory. The waveform windows are dropped. The source root
for these reports is this directory.

Together with `../real/case_01_*` (the shipped bug at line 38), this measures
whether grouping keeps two bugs in one register apart. See
`docs/plan_p3_part1.md`.
