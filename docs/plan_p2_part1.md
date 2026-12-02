# Phase 2 / Dev 1: failure capture and post-exit dispatch

## Scope and review order

The shared contract proposal is draft PR #47:
https://github.com/akashmishra042006-lgtm/WaveRoot/pull/47

Review the additive contract with all tracks before merging dependent work.
The feature branch is stacked on that proposal; no existing causal, waveform,
or app implementation is changed. The repository packages `src`, so the
pytest11 target is `src.hooks.cocotb_plugin.plugin`, not the email's nonexistent
`waveroot.hooks` import. The installable distribution remains `waveroot`.

The email's model-switch prompts and direct-main instructions are background;
this implementation follows the repository's focused-PR contract process.

## Sequential implementation tickets

1. **Shared contract proposal — implemented, review pending.** Append
   AnchorSource, RawFailureEvent, and AnchorResolver; preserve every V1 type.
   Document unresolved phase/clock/reset evidence, exact ps serialization, raw
   values, and explicit missing waveform. Add synthetic cocotb and Verilator
   fixtures and validation tests.
2. **Capture — implemented.** Resolve safe assertion operands and HDL handles
   without eval or executing arbitrary assertion calls. Preserve X/Z. Read
   integer simulator ticks and precision rather than rounding ps floats. Write
   deterministic JSON with safe hashed test names, fsync, and atomic rename.
3. **Lifecycle — implemented.** Opt-in pytest hooks support in-simulator pytest
   capture and parent-only dispatch. Classic Runner.test is wrapped at its
   synchronous process boundary. Capture evidence at coroutine failure, before
   cocotb 1.9 advances a tick for its regression callback. Commit that evidence
   only for outcomes cocotb classifies as failed. Unknown callback APIs retain
   JUnit fallback. Expected failures do not produce ordinary failure sidecars.
4. **Packaging and fallback — implemented.** Register pytest11; add optional
   cocotb dependencies and a separate integration-test extra. Parse only fresh
   failed JUnit cases from the current runner's result file. JUnit duration is
   never interpreted as the failure timestamp. Preserve original test failures
   and log capture/analysis problems without replacing them.
5. **Isolation and regression checks — implemented.** Each runner gets a UUID
   directory. Reject stale/ambiguous dumps, recognize explicit runner trace
   arguments, and copy completed waveforms before a later run can overwrite
   them. Dispatch each event once. Verify classic and native IPC flows with
   real Icarus/Verilator processes and decode FST after exit.

## Usage

```sh
uv sync --locked --extra cocotb
uv run --extra cocotb pytest --waveroot --waveroot-rtl path/to/rtl
```

Native cocotb 2.1 pytest projects enable their existing
`cocotb_tools._pytest.plugin` as documented by cocotb. The WaveRoot plugin does
not replace that plugin or its IPC reporting. Standard classic Python runners
are intercepted automatically with `--waveroot`; their testbench is unchanged.
Waveform generation must already be enabled (`waves=True` or simulator flags).

Outside pytest, wrap a **bound, synchronous** runner method:

```python
from src.hooks.cocotb_plugin import waveroot_watch
waveroot_watch(runner.test, rtl="rtl")(
    hdl_toplevel="dut", test_module="test_dut", waves=True,
)
```

For a classic Makefile testbench, the capture-only decorator goes below
`@cocotb.test()`:

```python
from src.hooks.cocotb_plugin import waveroot_capture

@cocotb.test()
@waveroot_capture
async def test_fifo(dut):
    ...
```

It writes `.waveroot/anchors/` relative to the simulator's working directory.
Set WAVEROOT_ANCHOR_DIR to an absolute destination if needed. Run analysis in
the shell/parent only **after make has exited**. The decorator never starts an
analysis process. Unlike standard Runner.test, arbitrary Makefile subprocesses
are not automatically tracked by the pytest plugin.

Managed runner output lives under `.waveroot/runs/<uuid>/anchors/`, with
completed traces under the adjacent `waveforms/` directory. Custom
`+dumpfile_path=...` and `--trace-file ...` arguments are propagated to capture;
WAVEROOT_WAVEFORM can supply an explicit path. A trace must be a current-run
file. No unique trace means evidence is retained and analysis is skipped.

## Integration seam and limits

Dispatch invokes `waveroot explain --anchor <json> [--rtl <path>]` as an argv
list, without a shell. Dev 3 owns that command and Dev 2 owns anchor resolution.
They are absent on this base; a CLI error is visible and never reported as
successful diagnosis. No clock, phase, reset epoch, expected width, or edge is
inferred by this plugin. In particular, raw capture cannot resolve pre-NBA vs
post-NBA semantics. The resolver must supply and validate that context.

No pywellen or causal engine imports occur in capture or lifecycle code.
Pywellen appears only in the optional tests to validate closed FST files.
Dispatch must not be called from the simulator or for an unfinished runner.
A killed simulator can leave no Python failure or JUnit result: no evidence is
invented in that case. A terminated process can also leave a corrupt trace;
termination establishes lifecycle safety, not file validity. Downstream readers
must still reject corrupt input. Custom asynchronous runner implementations and
concurrent simulations sharing one build/test directory are not supported.

Classic interception uses guarded private cocotb callback interfaces; test new
cocotb releases before widening the tested version range. The async wrapper
supports modern async tests; legacy generator-based coroutines and background
failure callbacks without assertion-site evidence retain unknown failure time.

## Verification

```sh
uv sync --locked --extra cocotb-test
uv run --extra cocotb-test mypy src/
uv run --extra cocotb-test pytest tests/test_contracts.py tests/test_cocotb_hook.py -v
uv run --extra cocotb-test pytest
npm --prefix ui ci
npm --prefix ui run build
```

To include real cocotb 1.9 compatibility runs, point
WAVEROOT_COCOTB19_PYTHON at a separate interpreter with cocotb==1.9.2, pytest,
and pydantic installed. The two native-IPC/1.9 combinations are skipped because
1.9 has no native pytest plugin. Tests otherwise distinguish unavailable tools
from passes. Local HTTP/IPC tests require permission to bind local sockets.

On this macOS host, building cocotb 1.9 from PyPI required a clean build cache
and setuptools<74. Verilator 5.054 FST builds require the Homebrew lz4 include
and library directories; the test harness supplies them when present.

Real integration tests intentionally replace only Dev 3's pending CLI with a
recording executable. They verify capture, failure-time fidelity, original test
exit status, post-exit dispatch, and FST decoding. They are **not** causal
end-to-end coverage, PicoRV32 coverage, or proof of the five-minute onboarding
goal. Those cross-track acceptance tests remain with Dev 3 after integration.

### Integration follow-up after reviewing PRs #49 and #51

- Contract PR #47 now proposes optional verbatim `scope`/`label` fields and
  records the disposition of Dev 2's P2-B-07 proposals. Multi-signal anchors
  remain outside schema 1. The proposed shared Track A edge/epoch helper must
  preserve existing reset, gap and unknown-clock refusals; its API and adoption
  remain to be reviewed. The hook does not fabricate simulator scope or an RTL
  assertion label from a Python test name.
- PR #49 implements `explain RECORD`, not `explain --anchor`. PR #51's
  `LogAnchorResolver` requires an RTL file and line. Hook events from Python
  assertions do not provide that site. End-to-end work needs a separately
  reviewed cocotb resolution path with explicit clock/reset/phase context,
  unambiguous signal and value representation, and waveform reproduction.
  Neither substituting the log resolver nor guessing a phase closes that gap.
- The PicoRV32 follow-up in PR #52 clears stale run evidence and records the
  monitor's actual handshake edge separately from the later Python assertion
  time. The hook continues to capture assertion time. No automatic shift to
  the monitor's edge is authorized by the raw-event contract.
- The unnamed Verilator root needs an explicit, reported hierarchy mapping;
  it must not silently become `TOP`. Reset-at-edge ambiguity remains an
  inconclusive result. Parser support for an explicit mapping and the shared
  edge/epoch helper are outstanding Track A work, not completed coverage.

Review order: agree #47; review the shared helper/mapping APIs and cocotb
resolver context; implement those Track A/Dev 2 changes; wire Dev 3's raw-event
CLI inputs; then run the three PicoRV32 bugs through the real hook, resolver,
and bounded causal step. Detection-only benchmark runs do not satisfy that
last acceptance test.

Reference APIs checked against installed cocotb 2.1.0 and 1.9.2 source and
https://docs.cocotb.org/en/stable/pytest_plugin.html.

### Recorded validation (December 1, 2026)

- Full Python regression: **875 passed, 16 skipped** (864.52 seconds).
  This completed before the final isolated snapshot-error and compatibility
  refinements; the final targeted suite below covers those refinements.
- Final contracts + hook suite, with the separate 1.9 interpreter:
  **155 passed, 2 skipped**. The two skips are the unsupported native IPC/1.9
  combinations. Six real simulator combinations passed (two classic 1.9,
  two classic 2.1, two native IPC 2.1), with expected-failure suppression and
  assertion-time tick oracles.
- `mypy src/`, Ruff on new hook code/tests, and `git diff --check`: passed.
- `uv sync --locked --extra cocotb-test`: passed.
- `npm --prefix ui run build`: passed after locked dependency installation.
- Source distribution and wheel built; wheel contents include all five hook
  modules and the correct pytest11 entry point.

The initial sandboxed full-suite attempt was interrupted after local socket
permission failures; the reported passing full run was repeated with sockets
available. No test was changed to hide that environment limitation.
