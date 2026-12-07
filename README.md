# WaveRoot

WaveRoot is a local-first debugger that compares RTL simulation waveforms with
golden-model outputs, locates the first divergence, and traces candidate causes
back to SystemVerilog source locations.

## Current status

All three tracks are implemented on `main`, and Phase 2 adds explaining
failures from cocotb testbenches (see "Explain a failing cocotb test" below):

- **Track A** (`src/waveform/`): VCD/FST parsing, time queries, and golden-model
  comparison.
- **Track B** (`src/causal/`): SystemVerilog dependency graph, backward slice,
  ranked suspects, and candidate assertions.
- **Track C** (`src/app/`, `benchmarks/`, `ui/`): simulator runner, CLI, local
  API, React UI, the four-case benchmark corpus, and release evidence.

The cross-track contract is [spec.md](spec.md) and `src/contracts.py`. The
0.1.0 release notes, with results and known limits, are in
[docs/release-notes.md](docs/release-notes.md). The four benchmarks are a smoke
suite, not an accuracy estimate.

Supported platforms: Linux (verified in CI) and macOS. Windows is supported only
through WSL2; the simulator runner uses POSIX-only process calls.

## Development setup

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then:

```sh
git clone https://github.com/akashmishra042006-lgtm/WaveRoot.git
cd WaveRoot
uv sync --locked
uv run mypy src/
uv run pytest -m "not integration"
```

`.python-version` selects Python 3.12; uv can download it if missing. The
committed `uv.lock` pins the resolved dependencies.

The simulator gate needs Verilator, Icarus Verilog, and GTKWave (for
`vcd2fst`/`fst2vcd`) on `PATH`; they are not installed by `uv sync`:

```sh
uv run pytest -m integration      # real simulators, about 12-15 minutes
npm --prefix ui ci && npm --prefix ui test && npm --prefix ui run build
```

Run commands from the repository root. The project keeps the team's
`src.waveform`, `src.causal`, and `src.app` imports; `uv sync` installs it in
editable mode with a `waveroot` command (`uv run waveroot --help`), equivalent
to `uv run python -m src.app.cli`. It is meant for a checkout: the benchmark
golden models are imported from the repository.

## Usage

```sh
uv run waveroot analyze benchmarks/case_01_fifo_wrap/manifest.json \
    --variant mutant --schedule directed
uv run waveroot serve --dev        # local API; prints a UI link with its access token
npm --prefix ui ci && npm --prefix ui run dev
```

To reproduce the release numbers, see "Reproducing the evidence" in
[docs/release-notes.md](docs/release-notes.md).

## Explain a failing cocotb test (Phase 2)

WaveRoot can start from a failure your cocotb testbench already reports, with
no golden model. It:
1. captures the failure;
2. after the simulator exits, finds the exact signal, cycle and clock edge in
   that run's waveform;
3. runs the same causal analysis as `analyze`, ranking candidate source lines.

```sh
uv sync --locked --extra cocotb       # cocotb plus pytest; the simulators are separate
uv run --extra cocotb python examples/cocotb_counter/run.py
```

That example (Icarus, about 10 s) runs a counter that counts by two where its
test expects one. The output ends with:

```
WaveRoot  test_counter.counts_by_one (anchor)  FAIL
  signal    tb.dut.q
  when      epoch 0 cycle 0, after the clock edge settles, 20000 ps
  expected  0x1 (4'b0001)
  actual    0x2 (4'b0010)
Top suspects
  #1  counter.sv:4
      `q <= q + 4'd2` executed at the cycle 0 clock edge (20000 ps) ...
```

### On your own testbench

Follow [examples/cocotb_counter/](examples/cocotb_counter/):

1. **Wrap your runner** with `waveroot_watch`:
   ```python
   from src.hooks.cocotb_plugin import waveroot_watch
   test = waveroot_watch(runner.test, rtl="rtl/", trace_scope="tb.dut", top="dut",
                         equality_contexts=(...), monitor_contexts=(...))
   test(hdl_toplevel="tb", test_module="test_dut", waves=True)
   ```
   - **`trace_scope`** is the trace path of the analyzed instance, and **`top`**
     is its module. WaveRoot never guesses them. Without `rtl` and
     `trace_scope`, the failure is located but not analyzed.
   - **The waveform:** WaveRoot needs exactly one fresh `.vcd`/`.fst` in the test
     or build directory, or the path in `extra_env={"WAVEROOT_WAVEFORM": ...}`.
2. **Declare what each failing check compares.** Captures without a
   declaration are kept, but not explained (exit 2):
   - **A plain `assert` on one signal:** an `EqualityContext`, giving the test
     name, the signal, the DUT's own clock and reset ports, the reset polarity,
     the phase the test reads in, the expected value, and how both values are
     written.
   - **A monitor or scoreboard check:** sample with
     `src.hooks.monitor_capture.sample_monitor_value`, record the clock edge you
     compare at with `record_monitor_equality_edge`, and raise
     `MonitorEqualityFailure(check)`. Declare it with a `MonitorContext`.
     `benchmarks/picorv32/` does this; try it with
     `uv run --with cocotb==1.9.2 python benchmarks/picorv32/run.py --bug bug_03_alu_slt_unsigned --waveroot`.
3. **Read the result.** WaveRoot prints its explanation after the run. To
   explain a capture again later:
   ```sh
   uv run waveroot explain --anchor .waveroot/runs/<id>/anchors/<test>.json \
       --rtl rtl/ --trace-scope tb.dut --top dut [--json]
   ```

**Without cocotb: explain a simulator log.** A Verilator or Icarus Verilog
assertion failure can be explained straight from the log and the same run's
trace. Declare everything the log does not say; WaveRoot never guesses it:
```sh
uv run waveroot explain --log sim.log --wave dump.vcd --simulator verilator \
    --rtl rtl/fifo_chk.sv --include-dir rtl --define CASE_SVA_LABEL --top tb \
    --trace-scope tb --clock tb.clk --reset tb.rst_n --reset-active 0 --time-unit 1ps
```
- **`--time-unit`** is the unit of the bare tick counts the simulator prints (its
  global time precision). It must equal the trace's `$timescale`, or the
  failure is refused. A `.waveroot.yml` given with `--config` can set it, and add
  log rules.
- **`--define` and `--include-dir`** must match the simulation's build, so the
  assertion the log names is found in the RTL.
- **Run Verilator with `+verilator+error+limit+N`.** By default it stops at the
  first failed assertion, before the failing edge reaches the trace, and the
  result is inconclusive.
- `--event N` explains the Nth failure in the log (default: the first). A failed
  build, a log without a run-time failure, or an error line no rule recognizes
  is unusable input (exit 2).

**Exit codes:**

| Code | Meaning |
| --- | --- |
| 1 | The failure was found in the waveform (with suspects, if analyzed) |
| 2 | Unusable input, such as no declaration or no waveform |
| 3 | Inconclusive; the reason code is printed |

**Things that make a result inconclusive** (WaveRoot refuses rather than
guessing):
- **The failure is the trace's last instant.** The trace's final timestamp
  may be incomplete, so it is never read. If the failing test runs last, add a
  short test after it (see the example's `finish_trace`).
- **Reset changes on a clock edge.** Drive reset on the falling edge.
- **Clock or reset paths outside the analyzed instance.** Declare the DUT's own
  ports (`tb.dut.clk`, not `tb.clk`); otherwise Track B stops at the failing
  signal.

**Current limits:**
- **One signal against one expected value.** Multi-signal and protocol-history
  checks are not supported (spec §17).
- **cocotb versions:** 1.9 and 2.1 are tested. Verilator below 5.036 needs
  cocotb 1.9. On Apple silicon, cocotb 1.9.2 must be built from source; see
  `benchmarks/picorv32/README.md`.
- **`pytest --waveroot` captures only.** It has no way to supply
  declarations yet, so its captures can't be explained. Use `waveroot_watch`.
- **Localization on large designs is limited by Track B's coverage.** On
  PicoRV32, the failures resolve but the injected lines are not ranked yet
  (issue #67).

## Team ownership

| Owner | Files | Responsibility |
| --- | --- | --- |
| Dev 1 / Track A | `src/waveform/` | Waveform parsing, time queries, golden-model comparison |
| Dev 2 / Track B | `src/causal/` | SystemVerilog dependency graph and causal analysis |
| Dev 3 / Track C | `src/app/`, `benchmarks/`, `ui/` | Simulator runner, CLI/API, benchmark corpus, UI |
| Coordinated by Dev 1 | `spec.md`, `src/contracts.py`, shared fixtures | Cross-track interfaces and integration |

See [CLAUDE.md](CLAUDE.md) for boundaries and verification commands. The
existing `.claude/settings.json` contains the team's shared command allowlist;
individual overrides belong in the ignored `.claude/settings.local.json`.
These settings do not select or pin subagent models.

## Changing shared contracts

A change to `spec.md` or `src/contracts.py` goes in its own pull request,
reviewed by all three tracks, and updates the spec, code, fixtures, and tests
together (spec §2). The cross-track decisions in spec §15.1 are final for
schema 1; a change in meaning needs a new schema version.

Keep each branch within its track. Keep generated simulations, traces, and
reports in `artifacts/`; keep small, deterministic test inputs in
`tests/fixtures/`.

## License

MIT. See [LICENSE](LICENSE).
