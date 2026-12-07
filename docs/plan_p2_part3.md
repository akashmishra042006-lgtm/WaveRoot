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

### P3-04 `waveroot explain --anchor` (done; implemented by Dev 1 on Dev 3's behalf)
`waveroot explain --anchor CAPTURE [--rtl PATH ...] [--trace-scope SCOPE]
[--top MODULE] [--rtl-root DIR] [--json]` explains one cocotb capture from
`.waveroot/runs/<id>/anchors/`. `src/app/anchor.py` does the work:
1. It reads the capture, which is a raw event or a monitor envelope.
2. It requires that capture's own context sidecar (spec §17.4, §17.5) and never
   reads configuration from the working directory.
3. It loads the snapshotted waveform with Track A's `load_trace`, which handles
   both VCD and FST.
4. It resolves the failure with `CocotbAnchorResolver` or `MonitorAnchorResolver`.
5. When `--rtl` and `--trace-scope` are given, it runs Track B's
   `analyze_failure`, with reset taken from the context.

A directory passed to `--rtl` contributes its own `.sv`/`.v` files, not
recursively. Name the files when the directory also holds testbench sources.
Sources are relative to `--rtl-root`, or by default to that directory or the
files' common parent (decision 13).

Statuses follow spec 8.4:

| Case | Status | Exit |
| --- | --- | --- |
| Unreadable capture, missing or stale context, missing waveform | `invalid_input` | 2 |
| Any source other than `cocotb_hook` | `unsupported` | 3 |
| Resolver refusal | `inconclusive` | 3 |
| Resolved failure | `fail` | 1 |

A resolver refusal reports a diagnostic code: `MONITOR_<REFUSAL>`,
`EQUALITY_NOT_RESOLVED`, or Track A's own code such as `RESET_AT_EDGE`. A
resolved failure includes the causal report when analysis ran.

The text and JSON output always include an `evidence` block: the capture's
path and SHA-256, its kind and resolver, its waveform, the context sidecar's
path and SHA-256, and, for a monitor check, its id and expectation origin.
This keeps the report linked to its evidence (§17.3 obligation 4). Tests:
`tests/track_c/test_explain_anchor.py` (synthetic). The real Icarus test runs
the CLI with Track B on monitor and equality captures under cocotb 1.9.2 and
2.1.0.


Follow-up (December 6, Akash's suggestion on #63): both context sidecars may
record `unnamed_root` (spec §17.5 item 9). `explain --anchor` loads the trace
with the recorded mapping and reports it in the notes. `--unnamed-root` is
then only for captures that recorded none, and a different value is refused
(exit 2). A trace that fails to load because its root scope is unnamed gets
an error saying how to map it.
### P3-05 PicoRV32 monitor evidence (done; Dev 1, spec §17.5 item 10)

```
uv run --with cocotb==1.9.2 python benchmarks/picorv32/run.py --bug NAME --waveroot
```

This is opt-in. Without `--waveroot` the run, the testbench's behaviour and the
failure records are unchanged.

The testbench's store check now produces evidence for one case only: a
full-word store (`wstrb == 0b1111`) to the expected address with wrong data.
- **Sample:** `mem_axi_wdata` at the W beat's falling edge, settled after
  `ReadOnly`.
- **Edge:** the beat's own rising edge, recorded when it happens.
- **Failure:** raised as `MonitorEqualityFailure`. The check id is
  `<program>.store[k].wdata`, and the expectation comes from the reference
  interpreter.

Partial writes, address errors, extra or missing stores, and protocol errors
stay plain failures.

`run.py` wraps the runner with `watch_runner`. After the simulator exits, it
detects the trace layout (as `localize.py` does) and writes each envelope's
`monitor_context` sidecar, with the signal and clock hints declared rather than
copied from the evidence.

`waveroot explain --anchor` gained `--unnamed-root NAME`. It passes Track A's
explicit mapping through, which CI's Verilator 5.020 layout needs.

Results:

| Run | Capture |
| --- | --- |
| Bugs 1 and 3 | One monitor envelope each |
| Bug 2 (duplicate W, excluded by §17.3) | Plain captures only |
| Clean core | Nothing |

For bug 3, the sample is taken at 5,365,000 ps and the edge is at 5,370,000
ps, with the Python failure at 5,380,000 ps. `explain --anchor` resolves this
to `picorv32_axi.mem_axi_wdata`, epoch 0, cycle 532, expected `…0000`, actual
`…0001`, and Track B produces a report. Tests:
`test_waveroot_monitor_evidence_is_explained` (bugs 1 and 3) and
`test_waveroot_monitor_evidence_only_for_data_checks`.

**Localization finding (Track B; corrected by Neil on #67).** With these
anchors, the mutated lines (1260, 1262) are not among the suspects. This holds
even with #60 merged and generous limits (`max_nodes=50000`,
`max_suspects=None`, and 3, 8 or unbounded cycles back).

The lines are **not** inside generate block `genblk3`, which spans lines
1229–1247. They are in the `always @*` at line 1249 that computes `alu_out_0`,
and Track B already models that block. The `UNSUPPORTED_SCOPE genblk3`
diagnostic is a design-wide caveat that is repeated in every report
(`_GLOBAL_CAVEATS`); it is not a stop the slice reached.

The slice actually stops at registers driven by blocking assignments in
clocked processes (B-06: `UNSUPPORTED_DRIVER … intra-process ordering is not
reconstructed yet`). Every path from the memory port back to `alu_out_0`
crosses one of them: `alu_out_q`, `reg_out`, `reg_op1`/`reg_op2`,
`latched_branch`, `reg_pc`, and others. Ranking bugs 1 and 3 needs B-06
(issue #67). Constant-condition generate traversal would later extend the
slice into `alu_lts`/`alu_ltu`, but isn't required. The monitor path itself
(capture → resolve → anchor → report) is complete.

### P3-02 PicoRV32 harness (done)
`benchmarks/picorv32/` (see its README): `picorv32.v` vendored unchanged at
upstream `ef203c2` with its ISC notice and SHA-256 (`UPSTREAM.md`); a cocotb
1.9 testbench for `picorv32_axi` that is the same for every variant (AXI4-Lite
memory model, a protocol monitor, two programs whose expected results come
from a small RV32I reference interpreter, every word also checked with
`llvm-mc`); `run.py` builds with `--assert --trace-fst --trace-structs
--x-assign unique --x-initial unique` and prints a JSON summary with each
failure's message and time in picoseconds. The clean core passes; a build and
run takes about 30 s. cocotb is fetched with `uv run --with cocotb==1.9.2`
(no `pyproject.toml` change). The integration tests run in the existing
simulators job (about 70 s for the clean core and three bugs). CSRs are not
exercised (the core's counters are the only CSRs; no CSR bug was chosen).

### P3-03 Three injected bugs with graders (done)
`bug_01_branch_bgeu_signed` (line 1260), `bug_02_axi_wvalid_held` (line
2781), `bug_03_alu_slt_unsigned` (line 1262): one-line patches with graders
(line, patched SHA-256). Verilator is two-state, so the plan's "ALU x-prop" bug
became a signed/unsigned compare bug; unknown values stay covered by
`case_04_alu_xprop` (Icarus). All three are detected by the unchanged
testbench (bugs 1 and 3 by `test_compare`; bug 2 by the protocol monitor in
both tests). Recorded before any analysis (in each grader): all three lines are
on drivers Track B supports, but bugs 1 and 3 sit in one `always @*` block
(lines 1249-1290) that Track B treats as a single driver, so a suspect there is
not line-precise; the path back from the failure may cross clocked processes
with blocking assignments (B-06). Finding for P3-04/05: bugs 1 and 3 are
detected only when results are checked at the end of the program (85,350,000
ps), far from the cycle that computed the wrong value; bug 2 is detected at the
cycle it happens.

### P3-03b Per-store checking and a localization baseline (done)
- The testbench compares every store with the reference model's stores in
  order, so bugs 1 and 3 fail at the clock edge they write a wrong value
  (6,820,000 and 5,370,000 ps) instead of at the end of the program.
- All testbench writes moved to falling edges. Writes right after `await
  RisingEdge` (the usual cocotb style) land on the edge's own timestamp, and
  Track A correctly refuses such a trace (`RESET_AT_EDGE`). **Parts 1 and 2
  must handle unchanged testbenches that drive this way.**
- cocotb's Verilator main writes an unnamed root scope; Track A rejects it by
  default. Resolved by #53 (explicit `unnamed_root`); `localize.py` uses it and
  reports `UNNAMED_ROOT_MAPPED` instead of editing the trace (results
  identical).
- Baseline with today's pipeline (golden from the clean run, Track A, Track B):
  bug 2 rank 1, line-precise; bugs 1 and 3 not ranked, because the slice stops
  at the core's memory port, whose process calls the empty task behind the
  `` `assert`` macro. **Track B (Dev 2): treat empty-task and `$display` calls
  as no-ops.** Reported as found, single run (README of the benchmark).
- Rerun after #60 (December 6, 2026, `main` at `a0ee0b5`), kept beside the
  baseline: bug 2 still rank 1, line-precise; bugs 1 and 3 still not ranked.
  The slice now reaches into the core (suspects at lines 379-617) but not the
  ALU compare. Raising `max_nodes` to 50,000 removes `SLICE_NODE_LIMIT` and
  changes nothing else: the slice stops at clocked-process drivers with
  blocking assignments (`reg_op2`, `latched_branch`, ...). **The blocker is
  B-06 (#67), not the node limit.**

### P3-04 `explain` inputs from parts 1 and 2 (after they merge)
`--anchor .waveroot/anchors/<test>.json` and `--log sim.log --wave dump.fst
--rtl DIR` call Part 2's `AnchorResolver` to build a `FailureAnchor`, then run
Track B through the existing bounded causal step (`src/app/bounded.py`). Exit 2
when no runtime failure is found or the log shows a compile/elaboration error
(never analyze a stale waveform), exit 3 when the waveform and RTL disagree.

Done for `--anchor` (Dev 1's resolver, #63/#66/#71): Track B now runs in a
child process through `src/app/bounded.py`, killed on `--causal-timeout`
(default 120 s, as for `analyze`) or Ctrl-C. A timeout keeps the failure,
unlocalized, with `CAUSAL_TIMEOUT` (exit 1); a cancel reports no verdict
(`error`/`CANCELLED`, exit 2). The child reloads the capture's waveform with
the same unnamed-root mapping. Tests: `tests/track_c/test_explain_anchor_bounded.py`.

Done for `--log` (`src/app/log_anchor.py`): `scan_log` (built-in rules, plus an
explicit `--config` `.waveroot.yml`), then Dev 2's `LogAnchorResolver` against
an `AssertionIndex` of `--rtl` built with `--define`/`--include-dir`, then the
same bounded Track B step (`anchor.analyze_resolved`, shared with `--anchor`).
`--wave`, `--simulator`, `--rtl`, `--trace-scope`, `--clock`, `--reset` and
`--reset-active` are required; `--phase` defaults to `before` and is checked by
the resolver; the trace's `$timescale` is read from the trace and the resolver
refuses a `--time-unit` that differs. Exit 2 for a failed build, unclassified
error lines (unless `--allow-unclassified`), no run-time failure, or RTL that
does not elaborate; exit 3 for a resolver or Track A refusal, with a
`+verilator+error+limit+N` hint when a default Verilator run aborted before the
failing edge reached the trace. Tests (real Verilator 5.032 / Icarus 12
captures): `tests/track_c/test_explain_log.py`. Every Icarus capture with a trace is refused
(its checks are not single-signal), so only Verilator localizes today.

### P3-05 End-to-end test and onboarding check (test done; onboarding pending)

`tests/test_p2_e2e.py` (integration) runs the clean core and every injected bug
through the Phase 2 path as a user runs it:

1. `run.py --waveroot` (the same `watch_runner` that the pytest plugin and
   `waveroot_watch` use);
2. `waveroot explain --anchor` on every capture, with `--rtl`,
   `--trace-scope` and `--top` declared;
3. Track B's ranked suspects, graded against each bug's grader.

It measures the same runs on the Phase 1 golden path (`localize.py`) too. Every
run and every capture keeps a row; refusals and errors are rows, not drops.
Ranks are reported, not asserted. The JSON report is printed with `-s`, and
written to `$WAVEROOT_E2E_REPORT` when set.

First result (December 6, 2026; macOS, Verilator 5.054, cocotb 1.9.2; single
run, reported as found):

| Run | Phase 2: capture → `explain --anchor` → Track B | Phase 1: golden path |
| --- | --- | --- |
| Clean core | No captures | n/a |
| Bug 1 | Resolved: `mem_axi_wdata`, epoch 0, cycle 677, `before`, 6,820,000 ps. Mutated line not in the top 10 (truncated) | Not in the top 10 |
| Bug 2 | 2 captures, both refused (exit 2, no context). This is a protocol-history check, excluded by §17.3 | **Rank 1** of 10 |
| Bug 3 | Resolved: `mem_axi_wdata`, epoch 0, cycle 532, `before`, 5,370,000 ps. Mutated line not in the top 10 (truncated) | Not in the top 10 |

The Phase 2 path ranks 0 of 3 today; the golden path ranks 1 of 3.

The measurement is also a script, `benchmarks/picorv32/e2e.py` (Dev 3), which
the test calls. It reruns both paths in one command and adds counts over all
bugs. Rerun on Linux with Verilator 5.020 (CI's version) on December 7, 2026:
same outcome, with bug 1 at cycle 677 (6,820,000 ps) and bug 3 at cycle 532
(5,370,000 ps). Phase 2: resolved 2/3, analyzed 2/3, top-3 0/3. Golden:
top-1 1/3. Table in the benchmark's README.
- **Bugs 1 and 3** are blocked by Track B: blocking assignments in clocked
  processes (B-06, issue #67) stop the slice before the ALU compare logic.
- **Bug 2** is blocked by design. Its failure is a duplicate W beat, which
  single-vector monitor evidence does not cover.

Deviations from this ticket as first written:
- **Testbench edits.** Monitor evidence uses the PicoRV32 testbench's opt-in
  `WAVEROOT_MONITOR` hook (§17.5 item 10). A cocotb failure with no declared
  signal cannot be anchored without guessing, so "no testbench edits" is not
  achievable for these failures.
- **`pytest --waveroot` alone cannot explain monitor failures.** The plugin
  patches `Runner.test` but has no option to supply `monitor_contexts`, so its
  dispatched `explain` refuses them (no context). Runner scripts use
  `waveroot_watch(..., monitor_contexts=...)`, or write the sidecars after the
  run as `run.py` does. A plugin option is a possible follow-up.

Still open: the cold five-minute onboarding test, by someone who did not build
it. The steps, rules, task cards and answer key are in
[onboarding_test.md](onboarding_test.md). Add a Phase 2 section to the README
first, since the README covers Phase 1 only.

### P3-06 Rich output (optional, shared PR)
Only after P3-01's text output is agreed; must keep `--color never`, `NO_COLOR`
and identical `--json`.
