# WaveRoot 0.2.0 — release notes

Phase 2. Drafted by Dev 1. Every number below comes from a command listed
under "Reproducing the evidence", run on `main` at b1e84fc on December 7, 2026,
unless it says otherwise. Nothing was adjusted after it was observed.

## What's new

0.1.0 needed a golden model of expected values. Phase 2 starts from **the
failure a testbench already reports** instead: a cocotb assertion, a monitor
check or a simulator log line. WaveRoot ties that failure to the exact signal,
cycle and time in the waveform, then runs the same causal analysis on it.

### Explain a captured failure: `waveroot explain --anchor` (#50, #54, #58, #61–#63, merged in #71)

```sh
uv sync --locked --extra cocotb
uv run --extra cocotb python examples/cocotb_counter/run.py   # a runnable example (#79)
uv run waveroot explain --anchor .waveroot/runs/<id>/anchors/<test>.json \
    --rtl rtl/dut.sv --trace-scope tb.dut [--top dut] [--json]
```

The README's "Explain a failing cocotb test" section (#79) walks through it:
wrap the cocotb runner with `waveroot_watch`, declare what each failing check
compares, and read the explanation printed after the run.

- **Capture (#50):** the cocotb hook records failed tests, including the exact
  simulator time of the failure, without changing the testbench. Analysis runs
  only after the simulator has exited, against that run's own waveform, which
  is snapshotted so a later run can't overwrite it.
- **Equality checks (#54, #58):** a caller declares which signal, clock, reset
  and phase a check compares. The resolver then confirms the waveform really
  shows the failing value at that instant before it reports anything. The
  declaration is saved next to the capture, bound to the capture's exact bytes,
  so replaying it later never reads configuration from the current folder.
- **Monitor checks (#58, #61, #62):** a monitor can raise
  `MonitorEqualityFailure` carrying the value it sampled and the clock edge it
  checked. The resolver accepts this only when all of the following hold:
  - the waveform reproduces the sample;
  - the edge is the first rising edge after the sample;
  - the value, clock and reset stayed steady and available in between.

  The rules are in spec §17.5. Otherwise it refuses with a named reason.
- **`explain --anchor` (#63):**
  - **Exit codes:** `fail` (1) for a resolved failure, with Track B's report
    when `--rtl` and `--trace-scope` are given. `inconclusive` (3) with the
    refusal code when the evidence doesn't hold up. `invalid_input` (2) for
    unusable input.
  - **Evidence link:** the output always names the capture file and its
    SHA-256, so a report can be traced back to its evidence.
  - **Bounded analysis (#75):** Track B runs in a child process that
    `--causal-timeout` (default 120 s) or Ctrl-C stops cleanly.
  - **A failure at the trace's last instant (#80):** the refusal now says what
    to do (let the simulation run past the failure) instead of only "outside
    trace coverage".

### Explain a simulator log: `waveroot explain --log` (#86; parser and resolver #51, #81)

```sh
uv run waveroot explain --log sim.log --wave dump.vcd --simulator verilator \
    --rtl rtl/dut.sv --top tb --trace-scope tb \
    --clock tb.clk --reset tb.rst_n --reset-active 0 --time-unit 1ps [--json]
```

- **No cocotb needed:** it starts from a Verilator or Icarus assertion failure
  in the simulator's own log, plus the same run's trace.
- **Nothing is guessed:** the clock, reset, reset polarity and trace scope
  are required (exit 2 names what is missing). The tick unit must match the
  trace's `$timescale`, and the sampling phase is checked against the
  assertion.
- **Evidence:** the log's path and SHA-256 are in the report, with which
  failure event of how many was explained, and at which log line.
- **A default Verilator run** stops at the first failed assertion before the
  failing edge reaches the trace. That result is inconclusive (exit 3), with a
  hint to rerun with `+verilator+error+limit+N`.
- **Checked independently by Dev 1** on a design the tests never used, with
  Verilator 5.054 on macOS (#86's own tests use 5.032 captures):
  - a counter that steps by two, failing `assert property (... !over)`;
  - exit 1 at the first failing edge (45,000 ps);
  - **top suspect: the bug line** (`q <= q + 4'd2`).

  The default (aborting) run of the same binary gave exit 3 with the rerun
  hint.

How the log path works:

- **Log parser:** Verilator and Icarus run-time failures (`Assertion failed`,
  `$error`, `$fatal`, convergence failures) become failure events. Compile
  diagnostics never do, and a failed build is refused, so a stale waveform is
  never analyzed. cocotb's and GPI's own log records are not mistaken for
  errors (#81). An optional `.waveroot.yml` adds custom rules.
- **Assertion lookup (pyslang):** finds the assertion or `$error` site a log
  line names, including macro expansions and include files.
- **Log anchor resolver:** turns a site whose expression is one signal with
  one required value into an exact failure anchor, checked against the trace.
  Otherwise it refuses with the reason.

### PicoRV32 benchmark (#49, #52, #59, #65, #66)

- **A larger design (#49):** a real RISC-V core (`picorv32_axi`, vendored
  unchanged) with a cocotb 1.9 testbench, an AXI4-Lite memory model, a protocol
  monitor and three injected one-line bugs with graders. `waveroot explain`
  reads saved results (`explain RECORD`).
- **Trace handling (#52, #53, #59):**
  - stale run evidence is discarded;
  - handshake time is kept separate from assertion time;
  - older Verilator's unnamed root scope is mapped explicitly
    (`unnamed_root="TOP"`) instead of the trace being edited.
- **macOS and newer Verilator (#65):** builds on macOS (Homebrew
  lz4), and `localize.py` recognizes both the Verilator 5.020 and 5.054 trace
  layouts.
- **Monitor evidence (#66):** `run.py --waveroot` turns a wrong
  full-word store into monitor evidence that `explain --anchor` resolves.

- **Apple silicon (#69):** how to build cocotb 1.9.2, which has no arm64
  wheel, for the benchmark.
- **End-to-end test (#77):** `tests/test_p2_e2e.py` runs the clean core and
  every bug through capture, `explain --anchor` and Track B, next to the
  Phase 1 golden path. Ranks are reported, not asserted. It also adds the cold
  onboarding test steps (`docs/onboarding_test.md`), not run yet.

### Other changes on `main`

- **UI (#44, #46, #57, #78):**
  - a `waveroot` command in the UI;
  - a public read-only viewer for Vercel;
  - clearer suspect cards;
  - the failure's evidence on the first screen;
  - thousands separators and an optional light theme (#78).
- **Track B (#60):** a call statement that changes no signal (PicoRV32's empty
  `` `assert`` task) no longer stops the slice.
- **Track B, B-06 step 1 (#85):** a clocked process that
  contains a blocking assignment is no longer refused as a whole.
  - Targets written only by nonblocking assignments are traced.
  - A read that may follow a blocking write to the same signal in that
    process is treated as unknown and not followed (`INTERMEDIATE_VALUE`).
  - Targets written by a blocking assignment stay refused, since other
    processes see them in simulator order.

  In PicoRV32 this cuts refused drivers from 54 to 5.
- **CI (#74):** fails when `AGENTS.md` drifts from `CLAUDE.md`.
- **Contracts (#47, #56):** additive failure-ingestion contracts and the
  monitor evidence envelope. Schema-1 models are unchanged.
- **Licensing and dependencies (#45, #48):** MIT license; PyYAML for the
  log-parser rules.

## Results

Measured on macOS (Apple silicon, Verilator 5.054, Icarus 13.0, cocotb 1.9.2
and 2.1.0). The small-DUT results are from December 3, 2026, with the then
pending PRs merged locally. The PicoRV32 results and the test suite were
re-run on the final `main` (b1e84fc) on December 7, 2026. Akash (Dev 3) got the
same PicoRV32 results on Linux with Verilator 5.020 (#77).

### Capture to explanation, real simulators

- **Small DUT:** under both cocotb 1.9.2 and 2.1.0, an Icarus run is captured,
  resolved and analyzed by Track B. This is done once for an equality check and
  once for a monitor check. `explain --anchor` exits 1 with suspects, and the
  evidence hash matches the capture.
- **PicoRV32 with `--waveroot`:**

  | Run | Result |
  | --- | --- |
  | Bug 1 (`bgeu` signed) | Monitor evidence |
  | Bug 3 (`slt` unsigned) | Monitor evidence |
  | Bug 2 (AXI `wvalid` held; protocol error, excluded by the spec) | Plain capture only |
  | Clean core | Nothing captured |

  For bug 3, the sample is at 5,365,000 ps, the edge at 5,370,000 ps and the
  Python failure at 5,380,000 ps. `explain --anchor` resolves it to
  `picorv32_axi.mem_axi_wdata`, epoch 0, cycle 532. Bug 1 resolves to the same
  signal at cycle 677 (6,820,000 ps).

### PicoRV32 localization

From `tests/test_p2_e2e.py` (#77) on merged `main`:

| Bug | Phase 2 path (capture → `explain --anchor`) | Phase 1 golden path |
| --- | --- | --- |
| Bug 1 (`bgeu` signed) | Resolved; mutated line not ranked | Not ranked |
| Bug 2 (AXI `wvalid` held) | Both captures refused (exit 2): no declaration for a protocol check | **Rank 1**, line-precise |
| Bug 3 (`slt` unsigned) | Resolved; mutated line not ranked | Not ranked |
| Clean core | Nothing captured | — |

Top-3 on the Phase 2 path: 0/3. Bug 2's golden rank is the same on Verilator
5.020 (CI) and 5.054. The table is the same with and without #85 (B-06 step
1), because the default report lists 10 suspects. Before #85, bugs 1 and 3
stayed unranked on both paths, even with #60 merged and much higher limits.

**With #85 (B-06 step 1)**, the slice reaches both mutated lines for the first
time. These ranks are from the full suspect list (`max_suspects=None`,
default node limit) on the Phase 2 captures:

| Bug | Mutated line | Rank | Distance from the failing store |
| --- | --- | ---: | --- |
| Bug 1 | 1260 | 116 | 5 storage boundaries |
| Bug 3 | 1262 | 153 | 4 storage boundaries, 16 hops |

Both stay outside the default top 10. The ranking puts the fewest storage
boundaries first, so the memory state machine next to the failing store
outranks the ALU. Ranking is not tuned in this release: tuning it on these
three bugs would make them no longer an independent check (see Limits).
#85 leaves the four Phase 1 benchmarks' ranks unchanged (12/12 ranked, top-2
12/12: FIFO 1, AXI skid 1, MAC 2, ALU 2). The slice stops at blocking
assignments in clocked processes (B-06, issue #67) before it reaches the ALU
compare logic. Generate-block traversal is a later step.

### Test suite

On the final `main` (b1e84fc), December 7, 2026: `mypy src/` is clean, and
the unit suite gives **1189 passed, 6 skipped**. The PicoRV32 suite plus the
end-to-end test (`tests/track_c/test_picorv32.py`, `tests/test_p2_e2e.py`)
gives **21 passed, 2 skipped**.

## Limits

- **Track B coverage and ranking on PicoRV32:**
  - Reads of a blocking-written value inside a clocked process are left
    unknown (B-06 remaining: versioned values per statement).
  - Signals written by blocking assignments in clocked processes, and
    generate blocks (B-05), still end the slice.
  - The mutated lines of bugs 1 and 3 are reached but rank 116 and 153.
  - Improving the ranking needs new bugs, written by someone who hasn't seen
    the ranking, held back to check it. This is planned after 0.2.0.
- **Monitor evidence** covers one predicate only: one unmodified HDL vector
  against an externally supplied expected value. It excludes:
  - partial or byte-masked writes;
  - address-only errors;
  - extra or missing transactions;
  - protocol-history checks (such as bug 2's duplicate W beat).

  Multi-signal predicates need a future contract (spec §17.1).
- **Configuration is explicit.** Signal, clock and reset paths, reset polarity,
  phase, trace scope and top module are declared by the user, never guessed.
  Without `--rtl` and `--trace-scope`, `explain --anchor` resolves the failure
  but runs no analysis.
- **Supported versions:** cocotb 1.9 and 2.1, through classic runners and
  pytest. Other versions should be tested before the range is widened.
  Verilator below 5.036 needs cocotb 1.9.
- **`pytest --waveroot` only captures.** It cannot supply declarations yet,
  so its captures are refused (exit 2) by `explain --anchor`. Use
  `waveroot_watch`.
- **A failure at the trace's last instant can't be explained.** The trace's
  final timestamp is never read, so the run must go past the failure (#80
  says so when it happens).
- **Simulator logs:** only a check on one signal against one required value
  can be explained (`s`, `!s`, `s == C`, or the consequent of `|->`/`|=>`).
  Icarus 12's captures are refused today, because its checks there are not
  single-signal, so only Verilator localizes.
- **Platforms:** Windows is supported only through WSL2 (unchanged).

## Reproducing the evidence

```sh
uv sync --locked --extra cocotb-test
uv run mypy src/
WAVEROOT_COCOTB19_PYTHON=<python with cocotb==1.9.2, pytest, pydantic> \
  uv run --extra cocotb-test pytest -m "integration or not integration"
# PicoRV32 (Verilator; on macOS needs Homebrew lz4 and GTKWave's fst2vcd on PATH)
uv run pytest tests/track_c/test_picorv32.py tests/test_p2_e2e.py -m "integration or not integration" -v
WAVEROOT_E2E_REPORT=e2e.json uv run pytest tests/test_p2_e2e.py -m integration -s   # the PicoRV32 table
uv run --with cocotb==1.9.2 python benchmarks/picorv32/run.py --bug bug_03_alu_slt_unsigned --waveroot
uv run --extra cocotb python examples/cocotb_counter/run.py   # README example; top suspect counter.sv:4
```

## Release decisions (Dev 1)

- **§17.3 / §17.5 rulings by stand-in review.** The Dev 2 and Dev 3 reviews of
  the monitor-evidence spec were done by two independent AI reviewers at Dev
  1's request. Dev 1 reconciled their five disagreements; the table is on #61.
  Neil (Dev 2) reviewed the rulings himself on December 6 and accepted all of
  them. Akash (Dev 3) confirmed them the same day, after checking the stack
  on Linux with Verilator 5.020.
- **The release waits for `explain --log`** (P3-04), which Akash (Dev 3) is
  building. December 7, 2026.
- **Dev 1 takes B-06 (#67) from Track B;** step 1 is #85. December 7, 2026.
- **PicoRV32 ranking is not tuned for 0.2.0.** It will be checked on new bugs
  held back from tuning. December 7, 2026.
- **Reviews.** No GitHub reviews are required on `main`, and none were
  recorded. Every PR passed CI (Python, simulators on Verilator 5.020, UI).
  Dev 1 checked `explain --log` (#86) independently on Verilator 5.054, and
  Dev 3 reproduced the PicoRV32 results on Linux (#77). December 7, 2026.
- *(Dev 1: add the tag, v0.2.0 on the commit that merges these notes, and the
  date.)*

---

# WaveRoot 0.1.0 — release notes

Released November 20, 2026. Drafted by Track C; reviewed and finalized by
Dev 1. Every number below comes from a command listed under "Reproducing the
evidence"; nothing was adjusted after it was observed.

## What it is

A local-first debugger for RTL simulations. Given a benchmark manifest, it
runs the design under Verilator or Icarus Verilog, compares the waveform with a
golden model's expected values, reports the first divergence exactly (signal,
epoch, cycle, sampling phase, picosecond time; X and Z kept as X and Z), and
ranks candidate SystemVerilog source lines that could have caused it.

- **Track A** (`src/waveform/`): VCD/FST parsing, time queries, comparison.
- **Track B** (`src/causal/`): dependency graph, backward slice, ranked
  suspects, candidate assertion.
- **Track C** (`src/app/`, `benchmarks/`, `ui/`): simulator runner, CLI, local
  API, React UI, benchmark corpus, release evidence.

```sh
uv sync --locked
uv run python -m src.app.cli analyze benchmarks/case_01_fifo_wrap/manifest.json \
    --variant mutant --schedule directed
uv run python -m src.app.cli serve --dev     # local API; prints a UI link with its access token
npm --prefix ui ci && npm --prefix ui run dev
```

After `uv sync`, `uv run waveroot ...` is the same command as
`uv run python -m src.app.cli ...` (console script added in #37).

## Results

### The benchmark suite is a smoke suite

Four designs, one injected mutation each:

| Case | Simulator | Mutation |
| --- | --- | --- |
| FIFO wrap | Verilator | write pointer keeps its wrap bit instead of toggling it |
| AXI skid buffer | Verilator | a stall clears the stored transaction's valid |
| MAC overflow | Verilator | overflow is checked on the narrowed sum, so it is lost before clamping |
| ALU X-propagation | Icarus (four-state) | the selector register is never reset and starts X |

These four are not an accuracy estimate. They show that the pipeline
works end to end on real simulators. They don't show how often it finds a
defect.

### Detection (16 authored schedules per engine)

Both comparison engines (Track A's waveform engine, and Track C's independent
benchmark self-check) match all 32 documented verdicts:

- mutant detected on the 12 schedules documented to expose it: 12/12;
- mutant passes the 4 documented masking controls (no false detection): 4/4;
- the correct design passes all 16 schedules: 16/16.

### Localization (Track B, on Track A's first failure)

Rank of the mutated line among the ranked suspects:

| Set | Detected | Ranked | Top-1 | Top-2 | Top-5 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Authored schedules | 12/12 | 12/12 | 6/12 | 12/12 | 12/12 |
| Held-out schedules | 17/20 | 17/17 | 6/17 | 12/17 | 15/17 |
| Same schedules after B-12 (post-change; ALU no longer held out) | 17/20 | 17/17 | 6/17 | 14/17 | 15/17 |
| Profiles 06-08 (#39, written by the Track B Claude session) | 12/12 | 12/12 | 5/12 | 11/12 | 12/12 |

- **Authored:** the mutated line ranks 1st for FIFO and AXI skid and 2nd for MAC
  and ALU. Suspects repeat across a case's schedules, so these 12 rows are about
  4 independent observations.
- **Held-out:** 20 seeded schedules, 5 per case. They were generated once from
  fixed seeds without consulting a mutant, run once, and reported as found.
  - The correct design passed all 40 runs (both engines).
  - Track A and the self-check agree on status and first failure 20/20.
  - Errored runs: 0/20.
  - The 3 undetected mutants are FIFO held_out_03 and MAC held_out_01 and 02.
    On those schedules the mutant's compared outputs matched the golden model.
    Why the mutation stayed hidden has not been analyzed.
- **After B-12 (post-change):** Track B's ticket B-12 (#34) was prompted by
  the ALU held-out rows, so those rows are no longer held out. Rerun on the
  same seeds after it merged, exactly two rows changed: ALU held_out_01 and
  held_out_03 moved from rank 3 to rank 2. Detection, agreement and every other
  rank were identical. The held-out row above stays the held-out result.
- **Profiles 06-08:** 12 more schedules, 3 per case, appended by the Track B
  Claude session (#39). That author knew the four mutations, had studied the
  rankings of held_out_01-05 and wrote B-12, so these rows are held out from
  tuning only. No mutant was run on them before Track C's single run on
  November 19, 2026 (`main` at c03a73a, with B-12), reported here as found:
  - the correct design passed all 24 runs (both engines);
  - the mutant was detected on all 12, with no errored runs;
  - Track A and the self-check agree on status and first failure 12/12;
  - mutated-line ranks: FIFO 1, 1, 5; AXI skid 1, 1, 1; MAC 2, 2, 2; ALU 2, 2, 2.

  The same run reproduced the authored matrix and rows 01-05 of the post-B-12
  rerun exactly.
- **The only claim we make:** the mutated line is in the top 2 for all four
  authored cases, and for 12 of the 17 detected held-out mutants (14 of 17
  after B-12, where the 2 changed rows are no longer held out), and for 11
  of the 12 on profiles 06-08, whose author knew the mutations.

### Why localization drops on held-out schedules

Track B checked these explanations on FIFO held_out_01 and 05, ALU held_out_01
and MAC held_out_03:

- **FIFO (ranks 10, 5, 10 on three schedules): a known limit.** The defect is
  a missing toggle of the pointer's wrap bit, and later increments carry the
  stale bit forward. The faulty line never changes the bit, and neither do
  the later ones. So no sound rule singles it out once more recent writes
  come between it and the failure. Track B records this as a limit and
  doesn't tune ranking for it.
- **ALU (rank 3 on two schedules):** Track B agreed this ordering was wrong. A
  hold that only keeps an X should not outrank the missing reset assignment.
  Fixed by Track B ticket B-12 (#34), tested on a made-up design; after it both
  rows rank 2nd. Because the fix was prompted by these schedules, the ALU
  held-out schedules no longer count as held out, and the post-B-12 numbers are
  reported beside the held-out ones, never replacing them.
- **MAC (always rank 2): deliberate.** The clamp is one step closer to the
  failure than the mutated comparison.

## Limits

- **Small suite.** 4 designs and 4 mutations.
- **Held out from tuning, not from authorship.** The held-out schedules were
  written by the same session that built the tools, and they reuse the same
  designs. Independently authored profiles (`PROFILES` in
  `benchmarks/held_out/generate.py`) or new designs are needed before any
  accuracy claim. New profiles are run once and reported alongside these
  numbers, and nothing is ever re-seeded. Profiles 06-08 per case (#39) do not
  meet this bar either: they were written by the Track B Claude session, which
  knew the four mutations and had studied the per-row rankings of
  held_out_01-05.
- **No human review.** The independent reviews were by models only: a
  fresh-session cold review of Track C, and a separate model's audit of
  Track B. Neither is a substitute for a human review. Dev 1 decided to release
  0.1.0 without one; a human review is still needed before any stronger claim.
- **Handshake goldens need a transfer in every reset epoch.** Spec §8.1 forbids
  an epoch with no golden records, so a handshake-mode golden file cannot
  describe a reset epoch in which nothing transfers (for example a mid-run
  reset with nothing in flight); `build_goldens` refuses such schedules. Dev 1
  confirmed this rule for schema 1 on November 19, 2026. Allowing empty epochs
  changes the meaning of the golden format, so it waits for a new schema
  version (spec §2).
- **Candidate assertions can assume latency.** When the cause is more than
  one clock edge before the failure, the generated assertion assumes a fixed
  latency and says so (`SVA_LATENCY_ASSUMED`). It doesn't encode conditions in
  the cycles between. This is shown on every MAC run.
- **Local API.**
  - It binds to loopback only.
  - It has Host and Origin guards and a per-start access token.
  - The token stops other local users and stray clients. It doesn't stop your
    own processes, which can read the terminal or the token file.
  - Job records are kept in memory only.
- **Platforms.**
  - Linux (Ubuntu 24.04, Verilator 5.020, Icarus 12.0) is verified, and CI
    runs everything on it.
  - macOS (one machine: arm64, macOS 26, Verilator 5.054, Icarus 13.0):
    `mypy src/` clean, unit tests passed, and on November 20, 2026
    `uv run pytest -m integration` gave 98 passed, 0 failed, including Track A's
    FST round trip, using the `poll()` runner path. The 11 skipped tests cover
    the Linux-only `os.waitid` path. Homebrew no longer packages GTKWave, so
    `vcd2fst`/`fst2vcd` were built from GTKWave 3.3.116's source; on non-Linux
    builds they accept short options only, which Track A handles.
  - Windows natively is not supported for 0.1.0 (Dev 1, November 19, 2026);
    use WSL2. The simulator runner uses POSIX-only
    process and signal calls (`mypy src/` reports them on Windows), and
    Verilator and Icarus were run only under WSL. Under WSL2 (Ubuntu 26.04,
    Verilator 5.032, Icarus 12.0) on November 19, 2026: on `main` at 77c6f22
    plus B-12, `mypy src/` was clean and 700 unit tests and 183 causal,
    adapter and end-to-end tests passed; on `main` at 432d37a, a UI served
    from Windows ran four real analyses against the WSL API in Chrome. One
    machine, one run each.
- **Not evidence.** Fixture causal data (`--fixture-causal`) is hand-authored
  and labeled synthetic in every output. It is never reported as analysis.

## Reproducing the evidence

```sh
uv run mypy src/
uv run pytest -m "not integration"
uv run pytest -m integration                               # needs Verilator, Icarus, GTKWave (~12 min)
uv run python -m benchmarks.release_evidence               # authored matrix
uv run python -m benchmarks.release_evidence --held-out    # plus held-out schedules (~15 min)
npm --prefix ui ci && npm --prefix ui test && npm --prefix ui run build
```

The held-out run is deterministic. A second run on November 19, 2026, with the
same seeds and tools, reproduced every number above. That makes it a
reproduction, not a second observation.

## Release decisions (Dev 1)

- The spec §8.1 rule stays for schema 1 (see Limits). November 19, 2026.
- Windows is unsupported natively; use WSL2. November 19, 2026.
- Profiles 06-08 (#39) were run once by Track C (#42) and are reported as
  their own row. November 20, 2026.
- 0.1.0 is released without a human review of Tracks B and C (see Limits).
  November 20, 2026.
