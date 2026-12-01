# PicoRV32 benchmark (Phase 2, part 3)

A real RISC-V core (`picorv32_axi`) with a cocotb testbench that is the same
for every variant, and three injected one-line bugs with graders. It is the
benchmark for the Phase 2 ingestion path (cocotb hook and log parser, parts 1
and 2); until those land, it checks **detection only**.

```bash
uv run --no-project --with cocotb==1.9.2 python benchmarks/picorv32/run.py
```
```bash
uv run --no-project --with cocotb==1.9.2 python benchmarks/picorv32/run.py --bug bug_01_branch_bgeu_signed
```

Each run prints one JSON line (status, every test's message and failure time
in picoseconds, the FST trace path) and exits 0 on pass, 1 on fail, 2 when the
build failed or the tests did not run. A build takes about 30 s.

cocotb 1.9 is used because cocotb 2.x needs Verilator 5.036 or newer and CI has
5.020. Verilator flags: `--assert --trace-fst --trace-structs --x-assign unique
--x-initial unique`. Verilator is two-state, so there is no X-propagation bug
here; the existing `case_04_alu_xprop` (Icarus) covers unknown values.

## Testbench (`tb/`)

- `rv32.py`: a small RV32I assembler and a reference interpreter. Expected
  results always come from the interpreter, never typed by hand; every word of
  both programs also disassembles cleanly with `llvm-mc`.
- `test_picorv32.py`: an AXI4-Lite memory model, a protocol monitor (one W beat
  per write address), and two tests:
  - `test_compare`: slt/sltu/slti/sltiu and all six branches on 49 operand
    pairs around the sign boundary (256 result words);
  - `test_memory`: back-to-back stores and loads folded into a checksum.

## Bugs

| Bug | Line | Detected by (unchanged testbench) | Failure time |
| --- | ---: | --- | --- |
| `bug_01_branch_bgeu_signed`: bgeu uses the signed compare | 1260 | `test_compare` (24 words differ) | end of program |
| `bug_02_axi_wvalid_held`: W valid not dropped after its handshake | 2781 | protocol monitor, both tests | the cycle it happens |
| `bug_03_alu_slt_unsigned`: slt/slti/blt use the unsigned compare | 1262 | `test_compare` (52 words differ) | end of program |

Graders (`graders/`) give the line, the patched file's SHA-256, and what Track
B could model **before any analysis**: all three lines are on supported
drivers, but bugs 1 and 3 sit in one `always @*` block (lines 1249-1290) that
Track B treats as a single driver, so a suspect there covers the line without
being line-precise. The path back from a failing result may also cross clocked
processes with blocking assignments (Track B B-06), where the slice stops.

The compare bugs are detected when results are checked at the end of the
program, not when the wrong value is computed. An anchor at that time is far
from the cause; part 1's in-test capture or a per-check assertion would move
it to the right cycle (see `docs/plan_p2_part3.md`).
