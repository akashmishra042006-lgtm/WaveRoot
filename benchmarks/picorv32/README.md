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

`sim_time_ps` is when the Python test reports its result (the assertion time
for a failure). `failure_edge_ps` is the earlier rising edge recorded by the
bus monitor for its first offending handshake, or null for failures without
that evidence. The monitor records the edge directly; it does not subtract
an assumed period from the current time. These are separate observations:
the cocotb hook captures the assertion time, and a resolver must not silently
replace it with the handshake time. Both use integer simulator ticks and
reject fractional-picosecond conversion.

Reusing `--out` clears generated result XML, failure details and waveforms for
that variant before starting. Missing/malformed results and skipped tests are
errors; evidence from a previous run cannot stand in for the current run.

cocotb 1.9 is used because cocotb 2.x needs Verilator 5.036 or newer and CI has
5.020. Verilator flags: `--assert --trace-fst --trace-structs --x-assign unique
--x-initial unique`. Verilator is two-state, so there is no X-propagation bug
here; the existing `case_04_alu_xprop` (Icarus) covers unknown values.

## Testbench (`tb/`)

- `rv32.py`: a small RV32I assembler and a reference interpreter. Expected
  results always come from the interpreter, never typed by hand; every word of
  both programs also disassembles cleanly with `llvm-mc`.
- `test_picorv32.py`: an AXI4-Lite memory model, a protocol monitor (one W beat
  per write address), a per-store check (every store into the result area is
  compared, in order, with the reference model's stores, so a wrong value fails
  after the clock edge it is written, retaining that edge separately), and two tests:
  - `test_compare`: slt/sltu/slti/sltiu and all six branches on 49 operand
    pairs around the sign boundary (256 result words);
  - `test_memory`: back-to-back stores and loads folded into a checksum.

## Bugs

| Bug | Line | Detected by (unchanged testbench) | Failure time |
| --- | ---: | --- | --- |
| `bug_01_branch_bgeu_signed`: bgeu uses the signed compare | 1260 | `test_compare`, store #31 | 6,820,000 ps |
| `bug_02_axi_wvalid_held`: W valid not dropped after its handshake | 2781 | protocol monitor, both tests | 410,000 ps |
| `bug_03_alu_slt_unsigned`: slt/slti/blt use the unsigned compare | 1262 | `test_compare`, store #24 | 5,370,000 ps |

Graders (`graders/`) give the line, the patched file's SHA-256, and what Track
B could model **before any analysis**: all three lines are on supported
drivers, but bugs 1 and 3 sit in one `always @*` block (lines 1249-1290) that
Track B treats as a single driver, so a suspect there covers the line without
being line-precise. The path back from a failing result may also cross clocked
processes with blocking assignments (Track B B-06), where the slice stops.

All testbench writes (reset release, memory outputs) happen at falling edges.
A cocotb write right after `await RisingEdge` lands at the edge's own
timestamp; a trace cannot record whether it came before or after the edge, so
Track A refuses such a trace (`RESET_AT_EDGE`), as the spec requires. Most
cocotb testbenches drive that way, which parts 1 and 2 must handle.

## Localization, measured with today's pipeline (`localize.py`)

```bash
uv run python benchmarks/picorv32/localize.py --runs DIR   # DIR from run.py --out DIR, clean and all bugs
```

A cycle-mode golden of the core's AXI outputs is taken from the clean run;
Track A compares each bug run against it; Track B slices back from the first
failure; the grader is read only afterwards. This is a measurement, not the
Phase 2 path. cocotb's Verilator main writes an unnamed root scope
(`$scope module  $end`), which Track A rejects by default; the script asks
Track A to map it explicitly (`unnamed_root="TOP"`, #53) and reports the
mapping (`UNNAMED_ROOT_MAPPED`). No trace text is edited. Rerun after #53 on
December 3, 2026 with fresh runs: identical to the table below.

Single run, December 1, 2026 (Verilator 5.020, cocotb 1.9.2), reported as found:

| Bug | Track A's first failure | Track B | Mutated line |
| --- | --- | --- | --- |
| `bug_01_branch_bgeu_signed` | `mem_axi_awaddr`, 6,740,000 ps | 5 suspects, truncated | not ranked |
| `bug_02_axi_wvalid_held` | `mem_axi_wvalid`, 300,000 ps | 8 suspects, truncated | **rank 1**, line-precise |
| `bug_03_alu_slt_unsigned` | `mem_axi_wdata`, 5,360,000 ps | 5 suspects, truncated | not ranked |

Bugs 1 and 3 stop at the core's memory port: `mem_addr` and `mem_wdata` are
driven by a clocked process that also calls `` `assert`` macros, which expand to
a call of the empty task `empty_statement` when `FORMAL` is not defined. Track B
does not model task calls, so it stops the whole process (`UNSUPPORTED_DRIVER`,
"ExpressionStatement"). Treating empty-task and `$display` calls as no-ops is a
Track B change; beyond that point the slice may still meet B-06.

### Rerun after #60 (Track B: empty-task calls are no-ops)

Single run, December 6, 2026, on `main` at `a0ee0b5` (Verilator 5.020, cocotb
1.9.2, fresh runs, 9,146 golden records), reported as found. The baseline
above stays as it was.

| Bug | Track A's first failure | Track B | Mutated line | Top three suspects (lines) |
| --- | --- | --- | --- | --- |
| `bug_01_branch_bgeu_signed` | `mem_axi_awaddr`, 6,740,000 ps | 10 suspects, truncated | not ranked | 397, 617, 607 |
| `bug_02_axi_wvalid_held` | `mem_axi_wvalid`, 300,000 ps | 10 suspects, truncated | **rank 1**, line-precise (2781) | 2781, 624-625, 581-586 |
| `bug_03_alu_slt_unsigned` | `mem_axi_wdata`, 5,360,000 ps | 10 suspects, truncated | not ranked | 617, 379, 587 |

The slice now passes the memory port and reaches into the core (suspects at
lines 379-617), but still not the ALU compare (lines 1249-1290). Bugs 1 and 3
report `SLICE_NODE_LIMIT` and `UNSUPPORTED_DRIVER`. A diagnostic rerun with
`max_nodes` raised from 5,000 to 50,000 finishes without the node limit
(12,679 and 16,001 nodes) and still does not reach `alu_out_0`, `alu_lts` or
`alu_ltu`, and the mutated line is still not ranked. The slice stops at
clocked-process drivers it does not model (`reg_op2`, `latched_branch`,
`latched_store`, `reg_out`, `mem_do_*`, `mem_wordsize`, `trap`): blocking
assignments in clocked processes, Track B ticket B-06 (#67). The node limit is
therefore not the blocker; B-06 is.

## Phase 2 end to end (`e2e.py`, P3-05)

```bash
uv run --with cocotb==1.9.2 python benchmarks/picorv32/e2e.py --out DIR
```

Every bug goes through the Phase 2 path with no golden: `run.py --waveroot`
runs the unchanged testbench and captures its failures with the cocotb hook,
each capture is explained with `waveroot explain --anchor` (patched RTL, the
trace scope the run detected), and only then the grader is read. Every bug is
a row and every count is over all bugs, errored runs included.
`tests/test_p2_e2e.py` runs it in CI and asserts the pipeline's behaviour,
never the ranks.

Single run, December 6, 2026, on `main` at `cdd52a1` (Verilator 5.020, cocotb
1.9.2), reported as found:

| Bug | Captures | `explain --anchor` | Mutated line |
| --- | --- | --- | --- |
| `bug_01_branch_bgeu_signed` | 1, monitor evidence with context | resolved to `mem_axi_wdata` @ 6,820,000 ps; 10 suspects, truncated | not ranked |
| `bug_02_axi_wvalid_held` | 2, plain (protocol check) | refused: no context (exit 2) | not analyzed |
| `bug_03_alu_slt_unsigned` | 1, monitor evidence with context | resolved to `mem_axi_wdata` @ 5,370,000 ps; 10 suspects, truncated | not ranked |

Counts: detected 3/3, captured 3/3, resolved 2/3, analyzed 2/3, top-1 0/3,
top-3 0/3, run errors 0/3.

- Bugs 1 and 3 are not ranked for the same reason as in the golden-based
  measurement above: the slice stops at clocked-process drivers with blocking
  assignments (B-06, #67) before the ALU compare.
- Bug 2, rank 1 in the golden-based measurement, is not reachable on this
  path: the testbench's protocol monitor raises a plain failure, and spec 17.3
  excludes protocol-history checks from monitor evidence, so there is no
  context to resolve it with. `explain --anchor` refuses it as invalid input
  rather than guessing. A log or protocol anchor resolver would be needed.
