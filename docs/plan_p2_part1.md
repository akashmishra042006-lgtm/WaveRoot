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
  edge/epoch helper are proposed in PR #53; adoption remains pending review.

Review order: agree #47; review the shared helper/mapping APIs and cocotb
resolver context; implement those Track A/Dev 2 changes; wire Dev 3's raw-event
CLI inputs; then run the three PicoRV32 bugs through the real hook, resolver,
and bounded causal step. Detection-only benchmark runs do not satisfy that
last acceptance test.

Reference APIs checked against installed cocotb 2.1.0 and 1.9.2 source and
https://docs.cocotb.org/en/stable/pytest_plugin.html.

### Caller-declared cocotb equality resolver (December 2 proposal)

`src.hooks.cocotb_resolver.CocotbAnchorResolver` implements `AnchorResolver`
for an explicitly declared single-signal equality check. This proposal stacks
on the capture work in #50 (including contracts #47) and the exact-edge helper
in #53. It changes no shared contract or Track B/C implementation.

The caller must establish the Python predicate and sampling phase. Raw events
cannot prove those semantics or distinguish decimal `10` from binary `10`.
`EqualityContext` therefore requires the exact test name, captured signal hint,
explicit waveform path mapping, clock/reset/polarity, phase, expected bits, and
both value encodings (`bits`, `unsigned_decimal`, `signed_decimal`, `boolean`).
For example, after the synchronous simulator invocation returns:

```python
from pathlib import Path
from src.hooks.cocotb_resolver import CocotbAnchorResolver, EqualityContext
from src.waveform import VcdWaveformProvider

context = EqualityContext.model_validate({
    "test_name": "test_design.fails",
    "signal_hint": "tb.dut.q", "signal_path": "tb.dut.q",
    "clock_path": "tb.dut.clk", "reset_path": "tb.dut.rst_n",
    "reset_active": "0", "phase": "settled",
    "expected": {"width": 4, "bits": "0001"},
    "expected_encoding": "unsigned_decimal", "actual_encoding": "bits",
})
# event is a validated RawFailureEvent from the completed capture run.
# The caller verifies current-run provenance and loads that closed waveform.
assert event.waveform_path
wave = VcdWaveformProvider.from_path(Path(event.waveform_path))
anchor = CocotbAnchorResolver(context).resolve(event, wave)
```

Resolution requires the captured expected value to match the declaration and
the waveform to reproduce the captured actual value at the exact recorded
rising edge and declared phase. It preserves X/Z, rejects missing values and
unrelated operand hints, and refuses invalid timeline/reset context. Enclosing
handle hints such as `tb` are allowed. It never shifts time, tries alternative
phases, parses the exception message, guesses radix, or truncates values.
The provider/event file binding remains the caller's responsibility; this API
does not authenticate waveform provenance. Analysis inside the simulator is
rejected.

Two real Icarus tests exercise capture, closed-waveform loading, this resolver,
and the actual bounded causal engine for an increment bug under cocotb 2.1 and
1.9.2. These are direct library integration tests, not `explain --anchor` or
PicoRV32 acceptance coverage. The modern runner test explicitly enables VCD
output because its default invocation disables dumps.

Arbitrary Python predicates, dynamic scoreboard expectations, multi-signal
checks, and PicoRV32's `memory.errors` assertion remain unsupported by this
path. They need richer evidence or a separately reviewed declaration model.
Dev 3's raw-event CLI wiring and the three-bug PicoRV32 integration remain
outstanding; the existing RTL log resolver is not a substitute for this path.

Validation of this combined proposal: 861 unit tests passed, 4 skipped,
119 integration tests deselected; the resolver suite separately passed all
37 tests, including both real simulator cases. Mypy passed for 32 source
files; Ruff passed for the new resolver and its tests. This does not rerun or
supersede every integration result recorded for the prerequisite PRs.

### Combined-branch integration check (December 2, 2026)

`codex/p2-integration-check` combines resolver #54 (`2b4f22a`), Dev 2's
#51 (`27fd515`, including #48), and benchmark follow-up #52 (`5a94220`,
including Dev 3's #49 at `36dbfdf`). This is a review branch, not a merge to
main or approval of the shared API proposals. The only merge conflict was
`uv.lock`; regeneration preserved the cocotb extras and added exactly #48's
PyYAML and type-stub versions. No dependent implementation was rewritten.

The fresh Icarus tests now carry each cocotb 1.9/2.1 failure through capture,
exact-edge resolution, causal analysis, report serialization, and the real
`python -m src.app.cli explain RECORD --json` subprocess. They assert exit 1,
unchanged failure/report data, and a populated chain and suspect list. The
hook's automatic `explain --anchor` dispatch is deliberately not represented
as covered: that CLI input does not exist yet.

Four additional cross-track tests replay Dev 2's checked-in Verilator captures.
They verify that the log resolver and Track A's shared helper agree on epoch,
cycle, phase and exact time for labeled, macro and included assertions, and
both reject the real abort trace that ends before the failing edge. These are
recorded simulator evidence, not fresh Verilator runs or exhaustive equivalence
proof for the two timeline implementations.

Validation on the combined branch: **992 passed, 6 skipped** in the unit
regression (124 integration tests deselected); **37 passed** in the resolver
suite including both fresh cocotb-to-saved-report CLI cases; **8 passed** in
the existing real directed simulator/Track A/Track B benchmark suite. Locked
optional-dependency setup, mypy on 40 source files, Ruff on the changed tests,
diff checks, and the frontend production build passed. The frontend retains
its existing large-bundle warning. PicoRV32's real simulator suite and the full
hook simulator matrix were not rerun in this compatibility check.

Remaining integration gates and owners:

- Dev 2 reviews/adopts the proposed shared helper and additive identity fields;
  the existing log resolver still has its own timeline implementation.
- Dev 3 adds raw-event CLI ingestion with explicit resolution configuration and
  adopts the explicit unnamed-root mapping. Saved-report rendering works now.
- Dev 1 coordinates a reviewed evidence model for dynamic scoreboard failures.
  PicoRV32's recorded handshake edge and later assertion time cannot be silently
  substituted, and `memory.errors` is not a single-signal equality operand.
- After those interfaces agree, Dev 1 runs the complete automatic hook-to-CLI
  path and the three PicoRV32 bugs. The direct library tests do not satisfy this
  final acceptance gate.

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
