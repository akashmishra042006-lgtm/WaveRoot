# Vendored double-precision adder

| | |
| --- | --- |
| Source | https://github.com/dawsonjon/fpu |
| Commit | `c45d5e0a9f1b7e945e2be6770dbc1203825a05c4` (2021-12-04) |
| File | `double_adder/double_adder.v`, copied unchanged to `rtl/double_adder.v` |
| SHA-256 | `fab4f4ccd43c8d45077c51e75687fcc4438903d08cb01d6360f33374978864cc` |
| Licence | MIT. The file itself carries only a copyright line, so the repository's `COPYING.txt` is copied unchanged next to it (SHA-256 `0f111bf03b5cc1d1478c17bc9e85bae461d4c92eba297210365f2f0f58091972`). |

This is the second design for Phase 4 item 1, chosen in
`docs/second_design_scouting.md` (#114).

Bugs are never edited into `rtl/double_adder.v`. As for PicoRV32, they will
live in patches applied to a copy at run time.
`tests/track_c/test_fpu_adder.py` checks both hashes.

Nothing has been selected or analyzed on this file yet. The testbench's
operand distribution is fixed before the #88 selection runs (see "Operand
distribution" in the scouting doc), and Dev 3 runs that selection, never with
`--waveroot`.

## Lint

`verilator --lint-only -Wno-fatal rtl/double_adder.v` reports 8 warnings and
no errors, all from the upstream style:
- `WIDTHEXPAND` ×4 (lines 87-90): the unpacked mantissas and exponents are
  zero-extended;
- `WIDTHTRUNC` ×3 (lines 128, 134, 140): 53-bit selects into 52-bit fields;
- `CASEINCOMPLETE` ×1 (line 63): the state `case` has no `default`.

`run.py` waives these three warning kinds by name rather than with a blanket
`-Wno-lint`. It also passes `-Wno-fatal`, as PicoRV32's runner does, so any
other warning from a patched copy is printed in the build log without failing
the build. A held-out mutant is then never discarded just for a new width
warning.
