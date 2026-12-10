# Second design for Phase 4 item 1: scouting (Track C, Dev 3)

Phase 4 item 1 grades localization on a second realistic design, alongside
PicoRV32 (`docs/PHASE4_PROPOSAL.md`). This note picks it. Dev 3 scouts and
proposes it, and Dev 2 reviews what it exercises in Track B (#100, #113).

**Recommendation: the double-precision adder from
[dawsonjon/fpu](https://github.com/dawsonjon/fpu)** (`double_adder.v`, MIT).
The double multiplier and divider from the same library are the fallbacks. The
choice is made now, before any analysis runs on it, and is not revisited after
seeing results.

Nothing here runs WaveRoot on a candidate. The numbers come from static checks
and from Track B's front end (`build_design_graph`), which only elaborates the
RTL. No mutation site was selected: the site counts are candidates only.

## Criteria

1. **Spec §1.1:** one clock, a reset sampled synchronously, and synthesizable
   RTL. Asynchronous resets are excluded by §1.2, and they rule out most open
   cores.
2. **Track B can trace all of it.** No driver is marked unsupported by
   `build_design_graph`. In practice this means:
   - no generate blocks: B-05 is optional in Phase 4 (#113);
   - no `for` loops: `ForLoop` is outside the modeled statement subset;
   - no functions on the datapath, since subroutine bodies aren't analyzed;
   - no `` `include`` dependencies, since the front end takes no include paths.
3. **Licence:** permissive (MIT, BSD, ISC or Apache), because the RTL is
   vendored into this MIT repository, as PicoRV32 is. GPL is out.
4. **Not a CPU,** with a deep datapath, so item 1 tests generality rather than
   a second RISC-V core.
5. **Enough mutation sites** for 10 held-out bugs under the #88 picker's
   operators (`ops-v1`, #110).
6. **A trustworthy reference model** for the testbench.
7. **Both simulators** (Verilator and Icarus) build it.

## Results

Each candidate was measured at the commit shown (shallow clones, never
executed), with `benchmarks/second_design/scout.py`.

| Candidate | Licence | Lines | Clocks | Async reset blocks | Drivers | Unsupported | Why unsupported | Picker sites |
| --- | --- | ---: | --- | ---: | ---: | ---: | --- | ---: |
| **fpu `double_adder`** | MIT | 293 | 1 | 0 | 25 | **0** | | 84 |
| fpu `double_multiplier` | MIT | 278 | 1 | 0 | 25 | 0 | | 58 |
| fpu `double_divider` | MIT | 316 | 1 | 0 | 29 | 0 | | 68 |
| verilog-i2c `i2c_master` | MIT | 897 | 1 | 0 | 75 | 0 | | 54 |
| verilog-uart `uart` | MIT | 370 | 1 | 0 | 41 | 0 | | 17 |
| verilog-axis `axis_rate_limit` | MIT | 260 | 1 | 0 | 43 | 0 | | 13 |
| verilog-axis `axis_frame_length_adjust` | MIT | 617 | 1 | 0 | 70 | 21 | `for` loops | |
| verilog-axis `axis_arb_mux` | MIT | 561 | 1 | 0 | 96 | 16 | `for` loops, generate | |
| verilog-axis `axis_fifo` | MIT | 566 | 1 | 0 | 4,150 | 25 | generate, `for` loops | |
| verilog-axis `axis_adapter` | MIT | 327 | 1 | 0 | 9 | 8 | generate | |
| secworks `sha256_core` | BSD-2 | 928 | 1 | 2 | 105 | 55 | async reset, array writes | |
| secworks `aes_core` | BSD-2 | 1,967 | 1 | 4 | 168 | 79 | async reset, array writes | |
| ultraembedded `jpeg_core` | Apache-2.0 | 8,146 | 3 RAM ports | 2 | 3,927 | 29 | async reset, generate, functions | |
| BaseJump STL `bsg_fpu_*` | Solderpad 0.51 | 1,589 | 1 | | | not loaded | needs `` `include`` paths and macros | |
| openhwgroup `cvfpu` | Apache/Solderpad | | | async (`FF` macros) | | not loaded | async reset, git submodule | |
| PicoRV32 (for scale) | ISC | ~3,000 | 1 | 0 | | | | 627 |

Commits:
- dawsonjon/fpu `c45d5e0a9f1b`;
- alexforencich/verilog-i2c `a65be4045e89`;
- alexforencich/verilog-uart `1b867e53af73`;
- alexforencich/verilog-axis `48ff7a7e2ef7`;
- secworks/sha256 `ccb3c08a2e26`;
- secworks/aes `422caf0c7099`;
- ultraembedded/core_jpeg `bb03cce45d0b`;
- bespoke-silicon-group/basejump_stl `dcd79bb`;
- openhwgroup/cvfpu `d50d385`.

**Simulators:** Icarus compiles all four front-runners (`double_adder`,
`double_multiplier`, `double_divider`, `i2c_master`) with no errors. Verilator
5.020 lints them with only width and incomplete-case warnings: 8, 6, 7 and 35
under `-Wall`. The run needs `-Wno-fatal`, which Verilator's lint otherwise
treats as an error.

## Why the double adder

- **A deep datapath, traced completely.** The adder unpacks both operands,
  aligns exponents, adds or subtracts the mantissas, normalizes, and rounds
  with guard, round and sticky bits, including denormals. Track B traces every
  driver: 0 of 25 are unsupported. A localization miss on it is a ranking
  result, not a front-end gap or a truncated slice. That separates the ranking
  question from the slice-size question PicoRV32 raises.
- **An exact reference model.** The library claims IEEE 754 with denormals and
  round-to-nearest, ties to even (its README). Python's `float` is IEEE 754
  binary64 with that rounding, so the testbench can compare every result bit
  for bit, with no hand-written golden values.
- **Enough sites:** 84 candidate sites on 45 lines. That's the most of the
  three units, with `+`/`-`, `==`, `&&`, `|` and `$signed` comparisons on the
  exponent path, so 10 detected held-out bugs are reachable.
- **Fits the harness:** one clock, a synchronous active-high `rst`, and
  stb/ack handshakes on the inputs and the output (in-order transactions).
  The testbench drives inputs away from the clock edge (§1.1), which is what
  tripped PicoRV32 (`RESET_AT_EDGE`).

## Caveats

- **Small.** It's 293 lines, against PicoRV32's ~3,000, so it tests whether
  the ranking generalizes beyond a CPU, not whether it scales. PicoRV32 stays
  the scale test.
- **One process.** The unit is a single `always @(posedge clk)` state machine,
  so every register is driven from one process. The FIFO benchmark case has
  the same shape, and Track B ranks statements, not processes, so this should
  be fine. Dev 2 should confirm.
- **NaN encoding.** The unit's NaN bit pattern may differ from Python's.
  Proposal: the testbench compares NaN results as "is NaN", and every other
  result bit for bit. This would be documented in the grader, not silently
  relaxed.
- **Fallbacks:** if Dev 2 sees a Track B reason against the adder, use the
  double multiplier (58 sites) or divider (68 sites). They have the same
  style, licence and reference model. The fallback is chosen before any
  analysis runs, never after seeing results.
- **Runner-up:** `i2c_master` (897 lines, 0 unsupported). It's control-heavy
  rather than datapath-heavy, but its testbench needs an I2C target model, and
  checks must be on data read back, not bus timing, because protocol-history
  checks are out (§17.3).

## Next steps (after Dev 2's review)

1. Vendor `double_adder.v` unchanged under `benchmarks/fpu_adder/rtl/`, with
   an `UPSTREAM.md` holding its source, commit, SHA-256 and licence, as
   PicoRV32 does. Its hash is pinned by a test.
2. A cocotb testbench and runner, modeled on `benchmarks/picorv32/run.py`:
   - directed and seeded random operands: denormals, infinities, NaNs, ties,
     cancellation, and exponent extremes;
   - the Python `float` reference model;
   - the same exit codes as `run.py`, and `--patch` for #88.
3. The #88 picker then runs on `double_adder.v` with a fresh sealed seed.
   Dev 3 runs the selection, never with `--waveroot`.

## Reproducing

From the repository root, after shallow-cloning the candidates into a
directory `REPOS` (each repository by name, at the commits above):

```bash
uv run python benchmarks/second_design/scout.py REPOS
```

It prints one JSON line per candidate. Other blocks can be added on the
command line as `name=repo:file1,file2:top`.
