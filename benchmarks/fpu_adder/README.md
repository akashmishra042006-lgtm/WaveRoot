# Double-precision adder benchmark (Phase 4 item 1)

The second design for Phase 4 item 1, chosen in
`docs/second_design_scouting.md` (#114): dawsonjon/fpu's `double_adder.v`,
vendored unchanged (`UPSTREAM.md`).

```bash
uv run --no-project --with cocotb==1.9.2 python benchmarks/fpu_adder/run.py [--patch FILE] [--out DIR]
```

The runner prints one JSON summary line and exits:
- **0** when every test passed;
- **1** when a test failed (the #88 picker reads this as "detected");
- **2** on anything else: a patch that does not apply, a build or tool error,
  cocotb missing, or tests that did not run.

`--patch` applies an external patch to a copy, never to `rtl/`. It is for the
sealed held-out bugs (#88), whose paths are relative to the copy's root
(`rtl/double_adder.v`):

```bash
uv run python benchmarks/mutation/select_sites.py ... \
  --rtl benchmarks/fpu_adder/rtl/double_adder.v --patch-path rtl/double_adder.v \
  --detect "uv run --no-project --with cocotb==1.9.2 python benchmarks/fpu_adder/run.py --patch {patch} --out {work}"
```

Dev 3 runs that selection, never with `--waveroot` (#100, decision 2). This
runner has no `--waveroot` mode.

## Testbench

`tb/test_double_adder.py` has two tests, the same for every variant:
- `test_directed`: 33 named operations in `tb/operands.py` (`DIRECTED`):
  - zeros and exact cancellation;
  - infinities and NaN;
  - subnormals, including results that cross the normal boundary;
  - rounding ties, sticky bits and carries into the exponent;
  - overflow;
  - extreme exponent gaps (1022, 1023 and 2045).
- `test_random`: 400 seeded random operations (`random_ops()`).

Each operation sends `input_a` and `input_b` through their stb/ack handshakes,
driven at falling edges, and reads one result while `output_z_ack` is held
high. The first wrong result fails the test, with the time in picoseconds of
the rising edge that presented it. An operation with no result within 2,400
cycles also fails.

### Reference model

Python's `float` addition: IEEE 754 binary64, round to nearest, ties to even,
with gradual underflow. Results are compared bit for bit, including the sign
of zero. **One exception:** when the reference result is NaN, any NaN is
accepted, because IEEE 754 does not specify the payload or sign of a NaN
produced by addition, and the unit returns its own pattern.

### Operand distribution

This was fixed before any held-out bug was selected and is never changed after
seeing results (Dev 2's condition on #114):
- **Seed** `20261210`, **400** operations.
- **Random operations** use two normal numbers with uniform signs and
  mantissas. Their exponent gap is uniform in **0-64**. `a_m`/`b_m` are 56 bits
  wide, so beyond 56 shifts only the sticky bit changes, and `align` (one bit
  per cycle) stays short.
- **Every 4th operation** is a near cancellation instead: opposite signs, a gap
  of 0 or 1, and mantissas that differ only in their low 1-12 bits.
- **Extreme gaps, infinities, NaNs, zeros and subnormals** are directed tests
  only.

The item 1 grade reports truncated WaveRoot reports separately (count and
bugs). A budget stop is never counted as a ranking miss.

## Checked

- The clean adder passes both tests (433 operations, about 20 s locally with
  Verilator 5.020).
- A patch that inverts the output register (`s_output_z <= ~z`) fails both
  tests at their first operation, and the runner exits 1. That is a unary
  operator, which the #88 picker's `ops-v1` operators never produce, so the
  check reveals nothing about held-out sites.
