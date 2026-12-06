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

### December 3 decision: transport the exact equality declaration with each event

Use a per-event JSON sidecar, not runtime lookup from `.waveroot.yml`.
A central test-keyed file is convenient to author and avoids repetition, but
lookup depends on checkout/cwd, mutable configuration, and exact parameterized
test naming. A sidecar costs another file and requires binding/atomic writes,
but preserves the declaration for replay and moves with the captured run.
The latter properties decide this choice. A future authoring configuration may
produce these snapshots; consumers must not use it as a fallback at replay time.

`EqualityContextSidecar` lives at `anchors/contexts/<event-filename>.json` within
the same run. Its `kind` is `equality_context`, `version` is integer 1,
`event_sha256` hashes the exact event bytes, and `context` is the complete
validated `EqualityContext`. The nested directory avoids the hook's event glob.
The parent writes it atomically **after** finalizing the current-run waveform
snapshot path. The digest binds configuration to the event, not to waveform
contents or an authenticated producer; artifact provenance remains a separate
obligation. Rewriting even whitespace in the event invalidates its sidecar.

Supply explicit declarations through
`waveroot_watch(runner.test, equality_contexts=(context,))` or the internal
`watch_runner` equivalent. Exact test-name matching only; duplicate declarations
are rejected before running. This first implementation covers the explicit
runner helper, not automatic/native pytest configuration discovery.
`write_equality_context(event_path, context)` also supports a caller that has
already waited for its simulator and finalized the event. No writer helper can
itself prove that an arbitrary caller actually waited for a separate process.

Track C's `explain --anchor FILE` adoption should use
`src.hooks.equality_transport.load_equality_context(FILE)` for a raw cocotb
equality event. The loader rejects missing, unknown-version, test-mismatched
or digest-mismatched context rather than finding another configuration. It must
not parse a context sidecar as an event or treat a monitor envelope as a raw
event. The CLI integration is still Track C's pending work.

### December 3 timing decision and producer helpers

A value read at falling-edge time `s` must retain `sample_time_ps=s`, even if
the testbench expects it to stay stable until rising-edge time `r`. Record
`edge_time_ps=r` separately and retain the later Python failure time in the
enclosing raw event. Relabeling the read as `sample_time_ps=r` bypasses the
historical-stability obligation in spec §17.3 and is not permitted.

`src.hooks.monitor_capture.sample_monitor_value(handle, clock=clock, phase=...)`
captures exact simulator time and the unmodified four-state vector at the call.
For a settled read, establish it explicitly with `await ReadOnly()` after the
desired falling edge. Retain that immutable sample until the actual next
`RisingEdge(clock)`, then call `record_monitor_equality_edge(sample, expected=...,
check_id=..., expectation_origin=..., phase=SamplingPhase.BEFORE)`. It reads the
current simulator time rather than accepting a guessed edge timestamp, and
retains the earlier bits even if the live signal has since changed.

These helpers do not establish the trigger, oracle, handshake validity or
predicate by themselves. The benchmark must associate the correct captured
sample with the accepted transaction and refuse partial writes, address-only
errors mislabeled as data errors, and protocol-history checks. Both helpers
require an active simulator and never read waveform files or run analysis.

The future monitor resolver must reproduce both observations and check the
whole intervening interval for transitions, dump gaps, ambiguous clocks and
reset changes. Equal endpoints alone are insufficient. These helpers return
capture evidence only.

### Binding a monitor check to its failure

To attach a check to the failing test, raise
`MonitorEqualityFailure(check)` (exported from `src.hooks.monitor_capture`).
Capture then writes a versioned `MonitorFailureEvidence` envelope
(`evidence_kind="monitor_equality"`, `evidence_version=1`) that encloses the
raw failure event and the exact sample. Binding is by exception identity only.
No global pending sample is kept. An unrelated exception chained from a monitor
failure (`__cause__`) is captured as a plain raw event, so no evidence is
inferred from a wrapped exception. If the scheduler reports a
`MonitorEqualityFailure` that the assertion-site wrapper never observed, the
classic hook raises rather than relabel callback time as failure time.

Runner snapshotting rewrites only the enclosed failure's `waveform_path`, so the
check survives unchanged. JUnit fallback and post-exit dispatch read both
shapes. Raw events keep their existing format, and equality-context sidecars
are still written only for raw events. Unknown envelope versions are rejected.
`tests/test_monitor_lifecycle.py` covers binding, versioning, snapshot, JUnit
and single dispatch. The real Icarus case in `tests/test_cocotb_resolver.py`
raises the failure under both cocotb 1.9.2 and 2.1.0. It asserts that the
saved envelope keeps the 25 ns edge and the 27 ns failure time and points at
the snapshotted VCD.

### Monitor resolver (spec §17.5)

`MonitorAnchorResolver(context, evidence).resolve(evidence.failure, wave)` in
`src/hooks/monitor_resolver.py` turns an envelope into a schema-1 cycle anchor.
It returns one only when every §17.5 check passes:

- The waveform reproduces the sample.
- The edge is the first recorded rising edge after the sample.
- Between them the signal holds its value, the clock is known, reset is known
  and inactive, and there is no dump gap.
- The shared `observation_at_edge` accepts the edge.

Anything else raises `MonitorResolutionError` with a stable `code`
(`MonitorRefusal`). Track A's own typed errors pass through unchanged.

`MonitorContext` declares the test, the exact signal and clock hints with their
trace paths, the reset path and polarity, and the sample and edge phase policy.
The resolver never pins `check_id`, the expectation, or anything from the Python
message. A non-null parsed `expected_val`/`actual_val` is refused as a competing
predicate.

Pass runner-level contexts with
`watch_runner(..., monitor_contexts=(MonitorContext(...),))` or
`waveroot_watch(...)`. After snapshotting, the parent writes an
envelope-bound `monitor_context` sidecar at `anchors/contexts/<event>.json`.
`src.hooks.monitor_transport.load_monitor_context(path)` replays it and returns
`(context, evidence)`. It refuses missing, stale, or unknown-version context and
never reads the working directory.

Coverage:
- `tests/test_monitor_resolver.py` runs synthetic success cases and every
  refusal code, plus transport and lifecycle checks.
- The real Icarus test, under cocotb 1.9.2 and 2.1.0, goes from capture to
  envelope to sidecar to resolver. Its anchor is the 25 ns edge (epoch 0,
  cycle 1), and Track B's `analyze_failure` returns a FAIL report with
  suspects.

`waveroot explain --anchor` now calls this resolver (see
`docs/plan_p2_part3.md`, P3-04). PicoRV32 does not emit envelopes, so no
PicoRV32 or five-minute onboarding claim is made.

Real Icarus tests under cocotb 1.9 and 2.1 now exercise parent-written context
replay after snapshotting, and record an earlier monitor sample and later edge.
The closed VCD reproduces the sample at the edge's `before` phase while its
`settled` value differs. This is timing/capture evidence, not a completed
monitor resolver or PicoRV32 end-to-end acceptance result.

Validation: 955 unit tests passed, 6 skipped (124 integration tests deselected).
The contracts' consumers were typechecked across 35 source files; Ruff on
changed Python files and diff checks passed. The focused transport, monitor,
resolver and hook suite passed 75 cases with 2 unsupported cocotb-1.9/native-IPC
skips after rerunning the two native-IPC cases with local socket permission.
The initial sandbox run blocked those two socket binds; neither failure was
hidden or counted as a pass. Both real 1.9/2.1 context-and-timing cases passed.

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

Dispatch invokes `waveroot explain --anchor <json> [--rtl <path>]
[--trace-scope <scope>] [--top <module>]` as an argv list, without a shell.
Pass the trace scope and top with `waveroot_watch(..., trace_scope=, top=)`,
`watch_runner`, or `--waveroot-trace-scope`/`--waveroot-top`. Without them,
`explain` resolves the failure but runs no causal analysis. A CLI error is
visible and is never reported as a successful diagnosis. No clock, phase, reset epoch, expected width, or edge is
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
