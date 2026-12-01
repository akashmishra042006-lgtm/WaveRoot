# Phase 2, part 3: `waveroot explain` and the PicoRV32 benchmark (Dev 3 / Track C)

Owner: Dev 3 (Track C). Files: `src/app/` (explain lives in `src/app/explain.py`,
because `src/app/cli.py` already exists and a `src/app/cli/` package would
shadow it), `benchmarks/picorv32/`, `tests/track_c/`, and the Track C docs.

## Facts the Phase 2 plan got wrong (checked on `main`, December 1, 2026)

| The plan says | The repository has |
| --- | --- |
| An existing C++ slicer and a C++/Rust core, with nanobind and pywellen | No C++, Rust, nanobind or pywellen. Track B's engine is Python on `pyslang` (slang's own Python bindings); Track A reads VCD in Python and converts FST with `fst2vcd`. Part 2's resolver should be Python on `pyslang`, not `anchor_resolver.cpp`. |
| `waveroot explain` in `src/app/cli/` | `src/app/cli.py` exists; explain is `src/app/explain.py`, wired as `waveroot explain`. |
| Exit 0 when a root cause is isolated | Spec 8.4 (decided: kept): 0 pass, 1 fail, 2 invalid input or error, 3 unsupported or inconclusive. A localized failure exits 1, so CI still fails. |
| cocotb 2.x with our Verilator | cocotb 2.0.1 requires Verilator 5.036 or newer (`VLT_MIN := 5.036` in its Makefile). CI and the cloud environment have 5.020. cocotb 1.9.2 requires 4.106 or newer. Decided: the benchmark targets cocotb 1.9 first. |
| `RawFailureEvent` locked on `main` | Not yet: Dev 1's step 0. `explain --anchor` waits for it; nothing here builds a substitute. |
| Rich + Click/Typer | Decided: standard library first (argparse, plain text with optional ANSI colour); propose Rich separately in a small shared `pyproject.toml` PR once the output is settled. |

## Measured risk: Track B on PicoRV32

`build_design_graph(["picorv32.v"], top="picorv32_axi")` on the upstream
PicoRV32 (YosysHQ, ISC licence) elaborates 325 signals and 311 drivers, of
which **77 (25%) are unsupported**: 54 blocking assignments in clocked processes
(Track B ticket B-06), 14 drivers inside generate blocks (B-05), and 9
statement kinds outside the modeled subset. The slicer stops at an unsupported
driver, so a bug in that logic cannot be localized. "Top 2 for all three
injected bugs" is therefore a target to measure, not a promise: each bug's
result is reported as found, and a bug behind an unsupported driver is reported
as such, never re-placed to make the number better.

## Tickets

### P3-01 `waveroot explain` v1 on existing results (done in this PR)
`waveroot explain RECORD [--rtl-root DIR] [--steps N] [--json] [--color auto|always|never]`
reads a run record (`analyze --json`, `report.json`) or a bare `CausalReport`
and prints the failure anchor, the causal chain from the top suspect to the
failing signal (pruned edges never followed; long chains keep the suspect and
the steps nearest the failure), the top three suspects, the suspect's RTL lines
(only when the file's SHA-256 matches the report), the candidate assertion
labelled "not validated", truncation notes and diagnostics. `--json` prints the
same plus the `CausalReport` unchanged. Tests: `tests/track_c/test_explain.py`.

### P3-02 PicoRV32 harness (next PR)
- Vendor `picorv32.v` at a pinned upstream commit with its ISC notice; record
  the commit and SHA-256.
- cocotb 1.9 testbench and Verilator runner (`--assert --trace-fst
  --trace-structs --x-assign unique --x-initial unique`) with a small firmware
  that exercises branches, CSRs and the AXI-Lite port; check it passes on the
  unpatched core.
- `uv run --with cocotb==1.9.2` for now; adding cocotb to the dev group is a
  shared `pyproject.toml` change.
- CI: a separate job, so the existing simulator job's time does not grow.

### P3-03 Three injected bugs with graders
`patches/bug_01_branch.patch`, `bug_02_handshake.patch`,
`bug_03_alu_xprop.patch`, each with a grader (file, line span, SHA-256) read
only after analysis, as for the four existing benchmarks. Before analysis,
record for each bug whether its line is behind an unsupported Track B driver
(from `build_design_graph` diagnostics), so a miss caused by B-05/B-06 is
labelled as such. Each bug must fail the unpatched testbench (detection is
checked; the testbench is not edited per bug).

### P3-04 `explain` inputs from parts 1 and 2 (after they merge)
`--anchor .waveroot/anchors/<test>.json` and `--log sim.log --wave dump.fst
--rtl DIR` call Part 2's `AnchorResolver` to build a `FailureAnchor`, then run
Track B through the existing bounded causal step (`src/app/bounded.py`). Exit 2
when no runtime failure is found or the log shows a compile/elaboration error
(never analyze a stale waveform), exit 3 when the waveform and RTL disagree.

### P3-05 End-to-end test and onboarding check (after parts 1 and 2)
`tests/test_p2_e2e.py`: all three PicoRV32 bugs through `pytest --waveroot`
with no testbench edits; report each bug's rank with denominators and errored
runs kept. Then the cold five-minute onboarding test by someone who did not
build it.

### P3-06 Rich output (optional, shared PR)
Only after P3-01's text output is agreed; must keep `--color never`, `NO_COLOR`
and identical `--json`.
