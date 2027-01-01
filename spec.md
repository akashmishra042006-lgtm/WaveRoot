# WaveRoot shared specification

Schema version 1, with proposed causal repair reports v2 (§12). Status: decided by the contracts coordinator (Dev 1). Changes
from here go through the process in section 2. `src/contracts.py` implements the types named here; where this document
and the code disagree, that is a bug in one of them and must be fixed in both.

This specification reconciles `docs/brief_track_a.md`, `docs/brief_track_b.md`,
and `docs/brief_track_c.md` (with `docs/track-c/contract-proposal.md`). Section
15 records every place the briefs disagreed and what was chosen.

## 1. Scope

WaveRoot compares an RTL simulation waveform with expected values from a Python
golden model, reports the first divergence, and traces candidate causes back to
SystemVerilog source. A suspect is evidence for investigation, not proof.

### 1.1 MVP assumptions

- Local execution. Raw HDL and traces stay on the machine.
- One explicitly named clock. Sampling happens on its rising edges.
- One explicitly named reset with configured polarity, sampled synchronously.
- Synthesizable synchronous RTL: `assign`, `always_comb`, `always_ff`, `if`,
  `case`/`casez`/`casex`, `?:`, packed vectors, part-selects, module instances.
- Digital four-state signals. VCD input, or FST converted through the Track A
  adapter (§1.3). Output transactions are in order.
- Input changes and reset changes never coincide with a sampling clock edge.
- Explicit hierarchical signal paths; nothing is discovered by name guessing.

### 1.2 Exclusions

Multiple clock domains, clock or reset autodetection, asynchronous reset
analysis, latches, real-valued signals, gate-level or delayed timing,
sub-picosecond precision, out-of-order protocols, protocol-violation checks,
don't-care masks in expected values, sample offsets from the clock edge,
escaped identifiers in signal paths, automatic RTL patches, and calibrated
confidence scores. Assertion synthesis is optional and never gates a diagnosis.

Unsupported input is reported as `unsupported` or `invalid_input`. It is never
approximated silently.

### 1.3 FST input adapter

Track A accepts `.vcd` and `.fst` paths (case-insensitive suffixes). FST input
uses GTKWave's local `fst2vcd` executable, available on `PATH`; WaveRoot does
not decode FST natively. `src/waveform/fst.py` converts to VCD text in memory
and passes it through the same parser and provider as VCD input, without
writing a converted file beside the input.

The opt-in `analyze --cache-dir` parse cache is separate: it stores parsed
signal declarations and values as JSON in the selected directory. Its FST
identity includes the converter executable's SHA-256 and `--version` output.
These files contain design-bearing trace data; the selected cache directory
may be outside `.waveroot/`.

The converted trace is subject to the same signal-path, four-state value,
exact-picosecond time, sampling-phase, and coverage rules as VCD (§§3–6, §9).
Conversion does not reconstruct simulator scheduling phases or relax any
other scope exclusion. The converter has a positive, finite timeout (120 s
by default); Track A's comparison options expose it as `--fst-timeout`.

For file comparison, a missing or unstartable converter produces `error`
with `CONVERTER_UNAVAILABLE`; a nonzero exit, timeout, empty output, or
non-UTF-8 output produces `error` with `CONVERSION_FAILED`. Converted text
still undergoes the normal VCD validation: malformed VCD produces
`invalid_input` with `TRACE_INVALID`, and unsupported trace features remain
unsupported. An unreadable input produces `error` with `FILE_UNREADABLE`.
These are failures to obtain usable evidence, never passing comparisons.

`explain --anchor` and `explain --log --wave` also accept FST through
`load_trace`. They use its default 120 s conversion timeout and expose no
`--fst-timeout` option. Conversion failures on these paths are reported as
anchor input errors, not as the file-comparison diagnostic codes above.

## 2. Data flow and ownership

```
benchmark + golden model (C) ──▶ simulator run (C) ──▶ VCD + golden JSONL
FST ──▶ local fst2vcd adapter (A) ──▶ VCD
VCD ──▶ WaveformProvider (A)
golden JSONL + WaveformProvider ──▶ comparison (A) ──▶ ComparisonResult
FailureAnchor + WaveformProvider + SystemVerilog source ──▶ slicing (B) ──▶ CausalReport
ComparisonResult + CausalReport ──▶ CLI, service, UI (C)
```

| Owner | Paths | Produces | Consumes |
| --- | --- | --- | --- |
| Track A | `src/waveform/` | A `WaveformProvider` implementation; `ComparisonResult` | VCD or FST (§1.3), `GoldenTrace` |
| Track B | `src/causal/` | `CausalReport` | `FailureAnchor`, `WaveformProvider`, RTL source |
| Track C | `src/app/`, `benchmarks/`, `ui/` | VCD, golden JSONL, CLI/service/UI | `ComparisonResult`, `CausalReport` |
| Dev 1 | `spec.md`, `src/contracts.py`, `tests/test_contracts.py`, `tests/fixtures/mock_fifo_*` | Shared contracts | All three briefs |

Rules:

- Tracks exchange only the types in `src/contracts.py`. No track imports another
  track's package; Track C wires A and B together in `src/app/`.
- `src/contracts.py` imports no track package.
- Track A defines waveform options; Track C wires them into the CLI.
- A change to `spec.md` or `src/contracts.py` is proposed in its own pull
  request, reviewed by all three tracks, and updates the spec, code, fixtures,
  and tests together. A change in meaning requires a new schema version even if
  field names stay the same.

## 3. Signals and values

### 3.1 Canonical signal paths

A signal path is the dot-separated hierarchy from the trace's top scope, for
example `tb.dut.wptr`. Each component is a simple identifier
(`[A-Za-z_][A-Za-z0-9_$]*`) optionally followed by `[index]` suffixes for
generate or array instances, for example `tb.gen[2].u.q`.

- Paths are case-sensitive and must resolve to exactly one signal.
- Identifier-code aliases in a VCD resolve to every path that declares them.
- Schema 1 cannot represent escaped identifiers. A provider must reject a name
  it cannot represent; it must not flatten or rewrite it.
- Track C supplies the mapping between RTL hierarchy and trace hierarchy in its
  manifest. Track B maps elaborated names to these paths and does not assume a
  simulator-generated prefix.

### 3.2 Declarations, widths, and bit order

`SignalDecl` carries `path`, `width` (at least 1), `bit_range`, and `signed`.

- `bit_range` is the declared packed range `[left:right]` using RTL indices.
  `[7:0]` and `[0:7]` are different declarations and are never reordered. It is
  null only for an unranged one-bit signal.
- `signed` is metadata. No value is interpreted as signed without it.

### 3.3 Four-state values

`LogicValue` is `{ "width": N, "bits": "..." }`.

- `bits` has exactly `width` characters from `0`, `1`, `x`, `z`.
- `bits[0]` is the declared left bit. For `[7:0]`, `bits[0]` is bit 7.
- The canonical form is lowercase. Uppercase input is normalized on load.
- `x` and `z` are distinct and are preserved through every operation.
- There is no implicit integer conversion. `to_unsigned()` raises if any bit is
  `x` or `z`.
- A provider zero-extends shortened known VCD vectors and extends leading `x`/`z`
  per VCD rules before constructing a `LogicValue`. Over-width values are
  rejected.

## 4. Time

- Every timestamp is a non-negative integer number of picoseconds.
- Arithmetic is exact. No floating point and no rounding anywhere.
- `to_picoseconds(count, magnitude, unit)` converts trace ticks. `magnitude` is
  1, 10, or 100. A femtosecond result that is not a whole number of picoseconds
  raises `UnsupportedPrecisionError`.
- A trace without a valid timescale is `invalid_input`.
- Timestamps are trace times. Nothing is renormalized so that cycle 0 lands on a
  fixed time; `Observation` carries the cycle index and the real edge time
  together. Track C may record its own offsets in its run metadata.
- Timestamps are bounded: `0 <= t <= MAX_TIME_PS = 2**128 - 1`. Every legal
  64-bit tick count at every legal timescale fits. `TraceCoverage.end_ps` is
  strictly less than `MAX_TIME_PS`, so an exclusive interval end is always
  representable. A trace with a timestamp above the bound is `unsupported`; a
  contract model rejects it. See section 11 for JSON encoding.

## 5. Sampling phases

A value immediately before a clock edge and the value after sequential updates
are different observations. Every query and every observation names its phase.

| Phase | Meaning at time T |
| --- | --- |
| `before` | The final recorded state at a timestamp strictly less than T. |
| `settled` | The final recorded state at or before T, after every record carrying T. |

- These are conventions about the recorded trace. They do not reconstruct
  simulator scheduling regions, and record order within one timestamp carries no
  meaning.
- No code subtracts or adds a time unit to move between phases. `before` at T is
  exactly the value at T−1 ps, which the provider computes itself.
- Handshake acceptance (ready, valid, payload) samples `before` at the edge.
- Registered-output checks in cycle mode normally sample `settled` at the edge.
  The golden header states the phase.
- A trace that cannot support the required phase (for example, only post-edge
  snapshots) is `unsupported`.

### 5.1 Reproducing a failure

`FailureAnchor` carries `signal_path`, `clock_path`, and an `Observation`
(`epoch`, `cycle`, `phase`, `time_ps`). `time_ps` is the time of the clock edge.

```
provider.get_value_at(anchor.signal_path, anchor.observation.time_ps,
                      phase=anchor.observation.phase) == anchor.actual
```

holds whenever `actual` is present. Track B starts its slice from exactly this
observation.

## 6. Clock edges and sequential semantics

### 6.1 Edge detection

- A rising edge at T: `before` is known `0` and `settled` is known `1`. A
  falling edge is the reverse.
- A transition from or to `x`/`z` is not an edge. After reset has first been
  observed active, such a transition means an edge may have been missed: the
  comparison stops as `inconclusive` with diagnostic `CLOCK_UNKNOWN_TRANSITION`
  at the first rising edge after it, unless a failure was already found at an
  earlier edge or the comparison had already completed. Before reset is first
  observed active, such transitions are ignored. Consequently every observation
  in a `ComparisonResult`, from the first reset-active edge to the failing or
  final edge, lies on a clock with no unknown transitions.
- A clock must be one bit wide.
- Several transitions of the clock at one timestamp are ambiguous. A provider
  that retains same-timestamp history raises `IndeterminateClockError`.
- Glitches are kept in the trace and are never filtered globally.
- The edge list comes from the trace. A paused clock simply has no edges during
  the pause. Nothing computes an edge from an assumed period.

### 6.2 Graph semantics

The causal graph is time-unrolled: a `CausalNode` is a signal (or part-select)
at one `Observation`. The same signal at two cycles is two nodes. A `CausalEdge`
runs from the node that is depended on (`source`) to the dependent node
(`target`).

| `edge_type` | Rule |
| --- | --- |
| `sequential` | One storage boundary at one actual clock edge. `source` is sampled `before` that edge; `target` is `settled` at the same edge. Both share `epoch`, `cycle`, and `time_ps`. |
| `combinational` | No storage boundary. Either both nodes share one observation, or the edge is a carry: the same signal, from `settled` at an earlier cycle to `before` at a later cycle of the same epoch, with an unchanged value. |

Consequences:

- A register's `settled` value at edge k depends sequentially on its next-state
  operands sampled `before` edge k. This matches Track B's
  `q[k+1] = F(q[k], u[k])` with pre-edge sampling.
- To continue backward, a carry edge links a signal's `before` value at edge k to
  its `settled` value at the earlier edge that produced it. A register that held
  for several cycles may carry across several cycles in one edge.
- No edge implies "one clock period earlier". Every hop names real observations.
- A testbench-driven input sampled `before` edge k is a leaf; it is not carried
  back to an earlier `settled` observation unless its value is unchanged.
- Each edge has a `role` (`data` or `control`) and a `branch` status
  (`retained`, `pruned`, or `unknown`). An unknown control value never prunes a
  branch.
- Same-observation combinational cycles are legal in the model. Track B reports
  them in diagnostics; the report is not promised to be acyclic.

## 7. Reset, epochs, and indexing

- The golden header names the reset signal and its active level (`"0"` or `"1"`).
- Comparison requires an observed asserted reset. A design with no reset is
  `unsupported` in schema 1.
- Reset is sampled `before` each rising clock edge.
- Epoch 0 begins at the first rising edge whose pre-edge reset is known
  inactive, after reset was observed active. That edge is cycle 0. Cycles count
  rising edges from 0 within the epoch.
- An edge whose pre-edge reset is active ends the current epoch immediately.
  Expectations of that epoch not yet observed are cancelled: they are never
  matched against a later epoch. They are not waived: if any remain, the
  comparison stops at that edge as `inconclusive` (`EPOCH_ENDED_EARLY` in cycle
  mode, `EXPECTATIONS_CANCELLED_BY_RESET` in handshake mode). The golden model
  must list, per epoch, only expectations it guarantees are observed before the
  reset that ends it. The next inactive edge starts the next epoch at cycle 0.
- Once reset has first been observed active, an `x`/`z` reset at a sampling
  edge, or a reset change at the edge timestamp, makes the comparison
  `inconclusive`. Before that, `x`/`z` reset values and reset changes at edges
  are ignored, as for the clock (section 6.1): epoch 0 needs a known active
  reset followed by a known inactive one, so they cannot move its start, and
  no value is compared before it.
- Handshake transactions are indexed from 0 within each epoch. A stall consumes
  no index.

## 8. Golden JSONL and comparison

### 8.1 File format

One JSON object per line, no blank lines. The first line is the metadata
record; every other line is an expected record. Models: `GoldenHeader`,
`GoldenRecord`, `GoldenTrace`; parser: `parse_golden_jsonl`.

```json
{"type":"metadata","schema_version":1,"mode":"cycle","clock":"tb.dut.clk","reset":"tb.dut.rst_n","reset_active":"0","sampling":"settled","signals":[{"name":"full","path":"tb.dut.full","width":1}]}
{"type":"expected","epoch":0,"cycle_index":0,"values":{"full":"0"}}
```

Metadata fields: `type`, `schema_version`, `mode` (`cycle` or `handshake`),
`clock`, `reset`, `reset_active`, `sampling`, `signals` (an ordered list of
`name`, `path`, `width`), and for handshake mode `valid`, `ready`, and optional
`deadline_cycle`.

Expected fields: `type`, `epoch`, exactly one of `cycle_index` or
`transaction_index`, and `values` mapping a declared name to its expected bits.

Validation:

- Expected values are exactly `width` characters of `0`/`1`, left bit first.
  Hex, shortened values, and `x`/`z` are rejected.
- Epochs start at 0 and never skip or decrease. Within an epoch the index starts
  at 0 and increases by one. Every epoch has at least one record.
- Cycle-mode records may omit signals that are not compared in that cycle (for
  example `out_data` while `out_valid` is expected low). Handshake records must
  give every declared signal.
- Mixed modes, undeclared names, duplicate declarations, unknown fields, and
  unsupported schema versions are rejected. A trace with no expected value at
  all is rejected.

### 8.2 Cycle mode

At each cycle that has a record, compare every listed signal at the header's
sampling phase against the trace. The comparison is complete when every listed
cycle of every epoch was observed inside trace coverage.

### 8.3 Handshake mode

`sampling` must be `before`. At each rising edge of an active epoch:

1. Check reset and coverage before consuming any expectation.
2. Evaluate `valid` and `ready` with four-state logic. A known `0` on either
   means no transfer. Both known `1` means a transfer. Anything else is
   `inconclusive`; transfers are never guessed.
3. No transfer consumes no expectation.
4. A transfer compares the pre-edge payload with the next expected record of the
   epoch. A mismatch stops the comparison at this edge. The comparison never
   searches ahead for a later matching payload.
5. A transfer with no expectations left is `extra_transaction`.

Completion: when `deadline_cycle` is set and that cycle of the final epoch is
observed with expectations outstanding, the result is `missing_transaction`
anchored at that edge. If the trace ends before the deadline, or no deadline is
set and expectations remain, the result is `inconclusive`. A non-final epoch is
complete only if all of its transactions transferred before the reset that
ended it; otherwise section 7 applies.

### 8.4 Result

`ComparisonResult.status`:

| Status | Meaning | `failure` |
| --- | --- | --- |
| `pass` | Every required expectation was observed and matched; at least one value was compared. | null |
| `fail` | A divergence was found. | the first divergence |
| `inconclusive` | Coverage, sampling, clock, or reset evidence was insufficient. | null |
| `unsupported` | Input exceeds the MVP capability. | null |
| `invalid_input` | The trace or golden data is malformed. | null |
| `error` | Tooling or infrastructure failed. | null |

Every status other than `pass` and `fail` must carry at least one diagnostic.
A comparison in which no value was compared is `inconclusive`
(`NOTHING_COMPARED`).
`compared_values` counts expected values checked, including those at a failing
observation. Track C's CLI maps `pass` to exit 0, `fail` to 1, `invalid_input`
and `error` to 2, and `unsupported` and `inconclusive` to 3.

`FailureKind`:

| Kind | Mode | `expected` | `actual` |
| --- | --- | --- | --- |
| `value_mismatch` | either | known | known and different |
| `unknown_value` | either | known | contains `x`/`z` |
| `missing_transaction` | handshake | known | null |
| `extra_transaction` | handshake | null | observed payload |

A known expected value against an actual value with `x`/`z` is always a failure.
`x` is never a wildcard. No payload is invented for a missing transfer.

## 9. Coverage, gaps, and missing data

- `TraceCoverage` is the inclusive range `[start_ps, end_ps]`. A signal's last
  change does not extend or limit it. VCD has no end-of-file
  marker, so a timestep is known complete only when a later timestamp follows
  it: for VCD, `end_ps` is the final timestamp minus 1 ps, and records at the
  final timestamp are not exposed. A trailing timestamp with no records (as
  Icarus and Verilator write at `$finish`) therefore costs nothing. A
  `$dumpoff` that is still in effect at the final timestamp makes
  `[a, end_ps + 1)` unavailable. Benchmarks must dump at least one timestep
  after the last compared edge.
- A `$dumpoff`/`$dumpon` span is an unavailable interval `[a, b)`. Values inside
  it are unknown data, not held values. Each signal restates its value at `b`.
- A malformed or detectably truncated trace is `invalid_input`: an
  unterminated block or `$comment`, an incomplete record, a file that does not
  end with a newline, or fewer than two distinct timestamps. Truncation at a
  timestep boundary is not detectable in VCD; it shortens coverage and can only
  make a result `inconclusive`, never change a compared value.

| Situation | Behavior |
| --- | --- |
| Path not in the trace | `SignalNotFoundError`. Never `x`, never `0`. |
| Time outside coverage | `OutOfRangeError`. |
| Time inside a dump gap | `DataUnavailableError`. |
| Signal has no record yet at the observed instant | all-`x` at the declared width. This includes `before` at the trace start. |
| `before` at the time dumping resumes | `DataUnavailableError`; `settled` there is known. |
| Malformed request | `InvalidQueryError`. |

An explicit first record that is all-`x` is not a change and never appears as a
window sample, except as the restatement where a dump gap ends.

Errors are raised in this order: malformed request, missing signal, out of
range, unavailable. No method returns a placeholder for a failed query.

`WaveformProvider` methods:

| Method | Returns | Interval and errors |
| --- | --- | --- |
| `get_coverage()` | `TraceCoverage` | none |
| `get_signal_decl(signal_path)` | `SignalDecl` | `SignalNotFoundError` |
| `get_value_at(signal_path, time_ps, *, phase=settled)` | `LogicValue` | `time_ps` must be inside coverage |
| `get_clock_edges(clock_path, start_ps, end_ps, *, edge=rising)` | ascending tuple of edge times | `[start_ps, end_ps)`; every picosecond covered; raises `DataUnavailableError` if the interval, or the instant before it, touches a dump gap |
| `get_window_slice(signal_paths, start_ps, end_ps)` | `WaveformWindow` | `[start_ps, end_ps)`; every picosecond covered; gaps are returned, not raised |

`WaveformWindow`:

- Signals appear in request order. The request must be a non-empty list of
  distinct paths. Empty intervals are rejected.
- `initial` is the settled value at `start_ps`. A change exactly at `start_ps`
  is folded into it. It is null only when `start_ps` lies in a dump gap.
- `samples` are strictly inside `(start_ps, end_ps)`, ascending, one per
  timestamp. Each is a real change, except a sample exactly where a dump gap
  ends, which restates the value and does not assert a change.
- `unavailable` lists dump gaps clipped to the window.
- A value holds until the next sample or the next unavailable interval.

## 10. Determinism

- The first failure is the earliest failing clock edge in trace order.
- When several signals fail at the same observation, the anchor is the one
  declared first in the golden header's `signals` list. The others are kept, in
  declaration order, in `additional_mismatches`. This order breaks ties; it does
  not claim one signal failed physically before another.
- Clock edge lists are ascending with no duplicates.
- Suspect ranks are exactly 1..N with no ties. Rank is ordinal and is not a
  probability or confidence.
- Node, edge, suspect, source, and assertion identifiers are unique within a
  report.
- Two runs on the same inputs produce identical contract objects. Wall-clock and
  host metadata are kept outside these models.

## 11. JSON conventions

- Field names are snake_case. Enumerations are lowercase strings.
- Unknown fields are rejected. Missing required fields are rejected.
- Timestamps serialize as canonical decimal strings (`"55000"`), so values above
  2^53 survive JavaScript. Input accepts an integer or a canonical decimal
  string. Floats, booleans, signs, leading zeros, and exponents are rejected.
  A timestamp string is at most 39 digits and is checked for length before
  conversion.
- Counts, widths, indices, and line numbers are JSON integers. Floats and
  booleans are rejected.
- Absent or inapplicable data is `null`. It is never a fabricated value.
- Every top-level document (`GoldenHeader`, `ComparisonResult`, `CausalReport`,
  `MockFixture`) carries `schema_version`, the integer `1` except for a
  `CausalReport` carrying repair evidence (§12), which uses `2`. Readers
  reject other versions. Enclosing documents retain their own version.
- Models are immutable. A JSON round-trip reproduces an equal object.

## 12. Causal report

`CausalReport` contains `provenance`, `status`, `failure`, `anchor_node_id`,
`nodes`, `edges`, `suspects`, `sources`, `assertions`, `waveform`, `truncated`,
`diagnostics`, and, in version 2 only, `repairs`. Version 1 forbids that key,
even if null. Version 2 requires a repair search object and a localized failure.
Reports without a search keep the version 1 wire format.

- `pass`: no failure and no graph.
- `fail`: the failure is present. The graph may be empty when localization was
  not possible; diagnostics must say why.
- Any other status: no failure, no graph, at least one diagnostic.
- When nodes exist, `anchor_node_id` names the node whose signal, observation,
  and value equal the failure's.
- `CausalNode.value` is the observed value, or null when the signal was not
  observed. `location` may be null with the reason given in diagnostics.
- `truncated` means the slice stopped at a depth, time, or capability limit.
  Absent nodes are then not evidence of irrelevance.
- `SourceFile` is `id`, a normalized relative POSIX `path`, and the file's
  SHA-256. `SourceSpan` is an inclusive 1-based line range in that file. Track C
  checks the hash before showing a line as the analyzed code.
- `SourceFile.path` is relative to the analysis source root: the directory the
  caller passes to Track B as `root`. Every analyzed file lies inside it. For a
  benchmark case run, the source root is the case directory (the directory that
  holds the case manifest). For the mock fixture of section 16, it is the
  repository root. The report does not record its root; a consumer resolves
  `path` against the root the analysis used, refuses a path that resolves
  outside it, and never shows a file whose hash does not match as the analyzed
  code.
- `CandidateAssertion.validation` is `candidate`, `validated`, `failed`, or
  `unsupported`. `validated` and `failed` must name the tool. Text alone is
  never presented as validated.
- `provenance.kind` is `analysis` or `synthetic_fixture`. Fixture data is always
  labeled.
- `repairs` (`RepairSearch`) says which single lines could repair the failing
  run. It is present only when a cycle-mode golden was available and the search
  ran; otherwise the key is absent. A candidate is a statement (one result bit
  inverted) or a condition (negated), with two separate claims:
  - `one_execution`: changing it during one clock cycle, or one unbroken run of
    at most 40 active cycles, within 40 cycles of the failure makes every
    expected value match up to and including the failure;
  - `every_execution`: the listed changes, made every time it runs, make every
    expected value of the whole run match. This is claimed only for a testbench
    declared open loop (`"open_loop": true` in the case manifest): one whose
    inputs never depend on the design's outputs. It is never inferred.
    Changes are unique strings, either `condition` or `bit N` with N an unsigned
    ASCII decimal integer without leading zeros except for zero itself.
    If any compared signal cannot be mapped, skip the entire search.
- The search simulates only the difference from the recorded trace. A signal
  whose driver is unmodeled, or whose model does not reproduce the trace, becomes
  `x` once something it reads differs, and an expected value never matches `x`.
  State the model cannot follow (a latch, an asynchronous reset, a register on
  another or a disturbed clock, a block that is not analyzed) becomes `x` at once
  and stays `x`. A signal that is unknown because of the change also gives `x`
  through operators that would turn `x` into a known value, such as `===`. So a
  line can be missing from the candidates because the model is limited; its
  absence is not evidence that the line is correct.
- Candidates that repair one execution rank first, those active in the fewest
  cycles first, then by `slice_rank`. When the failing value has `x` or `z` bits
  the slice's order stands instead, because inverting a bit cannot turn `x` into
  a value. The other suspects follow in the backward
  slice's order. `slice_rank` is the candidate's rank by the slice alone, so that
  order can always be rebuilt (`src/repair_order.py`). Every candidate is a
  suspect, and its line is one suspect only; one the slice did not list gets a
  node at the failing observation and no edges. `slice_rank` values are distinct
  ranks among the suspects the slice listed. The candidate assertion is still built from the slice's first suspect.
- When a cycle-mode golden is available but the search cannot run, or hits its
  time limit, `repairs` is absent and a `REPAIR_*` diagnostic says why; the
  slice's order stands. The product counts that limit from the start of the
  causal step, not of the search. When the search hits its evaluation limit,
  `complete` is false: the most preferred candidates were tried first, but a line
  that is not listed may not have been tried.

## 13. Four-state validation

Literal X propagation cannot be validated with ordinary Verilator runs, because
Verilator is mostly two-state. Its initialization options are not evidence of
literal X propagation.

- Contract level: `tests/test_contracts.py` checks that `x`/`z` survive models,
  JSON, and the mock provider. The mock FIFO trace contains real `x` values
  before reset.
- Track A: handcrafted four-state VCD fixtures cover `x`/`z` parsing, extension,
  clocks, and comparison.
- Track C: `case_04_alu_xprop` runs on Icarus Verilog in SystemVerilog mode. The
  run must confirm the produced VCD actually contains unknown bits. A Verilator
  randomized-initialization run may be added but does not satisfy this gate.
- A missing Icarus installation fails the gate. A skipped X test is not
  completion, and all-four end-to-end coverage is not claimed without it.

## 14. Acceptance criteria

### 14.1 Shared foundation (this change)

- `uv run pytest tests/test_contracts.py` and `uv run mypy src/` pass.
- The mock FIFO fixture loads, round-trips through JSON, and its failure is
  reproducible from the mock provider.
- These are contract tests. They are not engine or end-to-end coverage.

### 14.2 Track A

- The real provider passes the same query, phase, interval, and error behavior
  the mock provider demonstrates, on real VCD input.
- FST adapter verification includes a real `vcd2fst`/`fst2vcd` round trip:
  declarations, coverage, window values, and comparison results match the
  original VCD (`tests/test_waveform_fst.py`). Tests with stand-in converters
  cover process and error handling, not real FST decoding.
- Equivalent 1 ns and 1 ps traces give identical results; fractional
  picoseconds are rejected; large timestamps stay exact.
- Aliases, both range directions, shortened vectors, and mixed-case `x`/`z`
  normalize without losing bit positions.
- Clock pauses, falling edges, `x` clocks, and same-time glitches are handled as
  section 6.1 requires.
- With and without stalls, handshake comparison gives the same matched sequence.
  First wrong, extra, or missing transaction, reset mid-stream, and repeated
  payloads cannot be hidden by alignment.
- Several mismatches at one edge yield the deterministic anchor of section 10.
- Lookups and slices agree with a linear-scan oracle under property tests.
- A clock that becomes `x` mid-epoch makes the comparison `inconclusive`; a
  failure found before it is still `fail`.
- A reset that ends an epoch with expectations outstanding is `inconclusive` in
  both modes, never `pass`.
- A timestamp above `MAX_TIME_PS` is `unsupported`, never a crash.
- Every byte-prefix of a valid VCD is either `invalid_input` or agrees with the
  full trace on its covered range.

### 14.3 Track B

- Developed against `MockWaveformProvider` and `mock_fifo_failure.json` before
  Track A's provider exists.
- Every emitted report validates as a `CausalReport`, including the edge rules
  of section 6.2.
- Unknown control values keep both branches. Missing signals and unsupported
  constructs appear in diagnostics, and limits set `truncated`.
- Suspect locations reference real source files with matching hashes.

### 14.4 Track C

- Each correct benchmark variant passes; each mutant fails at its documented
  first observation. A build or simulator error is never counted as a found bug.
- Golden models are independent of the RTL under test and emit valid golden
  JSONL.
- CLI, service, and UI consume `ComparisonResult` and `CausalReport` without
  redefining them, and render every status, null value, and unknown value
  honestly.
- The four-state gate of section 13 is met.

### 14.5 Integration

- One real FIFO trace passes through A, then B, then C before the full UI is
  built.
- All four benchmarks run end to end with real simulator output.
- Detection, localization, and replay are reported separately, with counts and
  denominators. Four directed cases are a smoke suite, not an accuracy estimate.

## 15. Reconciliation of the briefs

| Topic | Track A | Track B | Track C | Decision |
| --- | --- | --- | --- | --- |
| Phase names | `before` / `settled` | pre-edge / post-NBA | `pre_edge` / `post_settle` | `before` / `settled`. |
| Phase time | Query at T with a phase | Do not subtract a time unit | Sample at edge −1 ps and +1 ps | Query at the edge time T with a phase. Observations store T. With inputs stable around the edge, C's ±1 ps samples equal these. |
| Timestamps in JSON | Integers | — | Decimal strings | Integers in Python, decimal strings in JSON, both accepted on input. |
| Time origin | Trace time | — | Normalized so cycle 0 is 5000 ps | Trace time. Cycle index plus edge time are stored together. |
| Bit characters | `0/1/X/Z`, normalize case | — | Lowercase `01xz` | Lowercase canonical, uppercase accepted. |
| Golden values | Hex at declared width | — | Exact-width bit strings | Exact-width `0`/`1` strings. |
| Tie-break | Canonical path order | — | Per-benchmark priority list | Declaration order in the golden header, which the benchmark author controls. |
| Hierarchy root | `top.*` | Elaborated names | `tb.dut.*` | Whatever the trace declares. Fixtures use `tb.dut.*`. |
| Sequential edge | Do not shift blindly | −1 cycle, evaluated before the producing event | Explicit source and target observations | `before` to `settled` at one real clock edge, plus carry edges. |
| Failure kinds | Mismatch, extra, missing, invalid, incomplete | — | Adds `unknown_value`, `protocol_violation` | Four kinds in section 8.4. `protocol_violation` is deferred; C's stall benchmark is caught as a cycle-mode `value_mismatch` on `m_valid`. |
| Statuses | Typed outcomes | — | pass/fail/inconclusive/unsupported/error | Those five plus `invalid_input`. |
| Ranking | — | Score and rank | Ordinal rank, no probabilities | Ordinal rank only. |
| Reset | Configured polarity | Async needs event edges | Active-low synchronous | Configured polarity, synchronous sampling. Async is excluded. |
| Missing signal | Error | Unavailable, not zero | Missing, never fake X | `SignalNotFoundError`. |
| Assertions | — | Templates | Optional, with validation status | Optional `CandidateAssertion` with status. |
| Source in report | — | File and line | Embedded content plus hash | Path plus hash. Track C serves text by source id. |

### 15.1 Decisions with cross-track impact

These change behavior for more than one track. They are final for schema 1. A
track that finds one unworkable during implementation raises it through the
change process in section 2 rather than working around it locally:

1. Observations use the clock edge time with a phase, not edge ±1 ps.
2. Timestamps are decimal strings in JSON.
3. The same-observation tie-break is golden declaration order.
4. Golden expected values are exact-width binary strings only.
5. `protocol_violation` is not a failure kind in schema 1.
6. Sequential edges are defined per clock edge, with carry edges for held values.
7. A design without an observed reset is unsupported in schema 1.
8. Timestamps are bounded by `MAX_TIME_PS = 2**128 - 1`; JSON timestamp strings
   are at most 39 digits.
9. A clock transition to or from `x`/`z` after reset is first observed makes the
   comparison `inconclusive`.
10. Expectations cancelled by reset are not waived: an epoch ended with
    expectations outstanding is `inconclusive` in both modes, and a comparison
    with nothing compared is `inconclusive`.
11. VCD coverage ends 1 ps before the final timestamp; a VCD must end with a
    newline and contain at least two distinct timestamps. Verified against real
    output from Icarus Verilog 13.0 and Verilator 5.054 and 5.020: both end
    files with a newline and write a bare timestamp at `$finish`, so a normal
    `$finish` loses no records.
12. An `x`/`z` reset, or a reset change at an edge, is ignored until reset has
    first been observed active, matching the clock rule of decision 9. After
    that it makes the comparison `inconclusive` (section 7).
13. `SourceFile.path` is relative to the analysis source root that the caller
    passes to Track B: the case directory for benchmark runs and the repository
    root for the mock fixture (section 12). This records existing behavior of
    Track B (`build_design_graph(root=...)`) and Track C (the API resolves
    sources inside the job's case directory); no code changes.

## 16. Mock fixture

`tests/fixtures/mock_fifo_failure.json` is a synthetic eight-cycle synchronous
FIFO wrap failure. `tests/fixtures/mock_fifo_golden.jsonl` is its golden trace
and `tests/fixtures/mock_fifo_wrap.sv` is the source its locations point at.
Its source paths are relative to the repository root (decision 13), so a
consumer that resolves sources against a case directory does not find them.

- Clock `tb.dut.clk` rises at 5000 ps and every 10000 ps after. Reset
  `tb.dut.rst_n` is low until 20000 ps. Cycles 0 to 7 are the edges at 25000 ps
  to 95000 ps. Coverage is `[0, 100000]`.
- Four writes fill the depth-4 FIFO. At cycle 3 the write pointer wraps to `000`
  without toggling its wrap bit, so it equals the read pointer.
- First divergence: `tb.dut.full`, cycle 3, `settled`, 55000 ps, expected `1`,
  actual `0`. `empty` and `out_valid` also differ at that observation.
- The trace values were produced by stepping the fixture RTL with a script, not
  by an HDL simulator. The comparison result, causal graph, suspects, and
  ranking are hand-authored fixture data. They are not the output of a working
  comparison or causal engine and must not be cited as analysis results.

## 17. Phase 2 ingestion contract proposal (Dev 1)

This additive proposal is submitted separately for cross-track review before
integration. Existing schema-1 models and their meanings remain unchanged.

`AnchorSource` wire values are `cocotb_hook`, `sim_log_sva`, `sim_log_error`,
`golden_diff`, and `manual_cli`. `RawFailureEvent` contains required source,
test_name, simulator, waveform_path, and raw_message strings; optional
sim_time_ps, rtl_file, rtl_line, scope, label, expected_val, actual_val, and timescale_unit;
and dut_signal_hints (a list, default empty). rtl_line is a positive integer.
Time uses the existing exact integer-ps / decimal-string JSON representation.
Unknown fields, fractional times, booleans as times/lines, and negative times
are rejected. Unknown time is null, never zero. Unknown waveform is an empty
string; consumers must refuse analysis until a unique current-run artifact is
identified. Relative paths are relative to the capture working directory;
producers should emit absolute paths for parent-process use.

Signal hints are unnormalized evidence. Values are verbatim strings (including
X/Z), not necessarily binary; consumers must establish width and representation
before constructing LogicValue. The raw event does not determine a sampling
phase, clock, reset epoch, or cycle. Neither rounding timestamps nor snapping to
an assumed edge/period is permitted. A Python assertion line is not an RTL line.

`AnchorResolver.resolve(event, wave) -> FailureAnchor` accepts configured
clock/reset/phase and hierarchy context at construction. It raises ContractError
when that context or evidence is insufficient, ambiguous, or inconsistent with
the waveform. The resulting anchor must satisfy section 5.1. No new resolver or
change to existing dependent modules is included in the contract proposal.

The new cocotb and Verilator fixtures are synthetic capture/log examples, not
engine results. Capture writes an atomic sidecar inside the simulator. Analysis
belongs exclusively to a parent after its synchronous simulator invocation has
returned; file existence, elapsed time, and stable file size do not prove exit.

### 17.1 Dev 1 disposition of the P2-B-07 proposals (review pending)

1. **Preserve reported scope and assertion label.** `scope` and `label` are
   optional nonempty strings, default null, copied verbatim from the simulator.
   A scope is not necessarily a signal path; a label is not a globally unique
   assertion identifier. Do not put either into `dut_signal_hints` unless it
   independently names a signal. Old events without the fields remain valid.
   Producers must retain `raw_message`. Consumers must check the supplied
   evidence against the elaborated site and trace hierarchy; contradictory
   evidence or multiple remaining instances raises `ContractError`. An
   explicitly supplied label must not silently fall back to a different label
   when no site matches. If a consumer also parses the raw message, conflicting
   parsed and structured evidence must be rejected, not silently overwritten.
   Existing parser/resolver consumers adopt these fields in their own reviewed
   change after this proposal is agreed.
2. **Defer multi-signal anchors to a separate contract proposal.** Schema 1
   requires one signal and one expected value. A predicate such as
   `valid && ready` does not authorize choosing one arbitrary operand as the
   failure. Keep its raw evidence and reject resolution if no supported
   single-signal check can be established. A future predicate anchor must
   specify expression semantics, per-signal observations, reproduction checks,
   and effects on causal slicing, report validation and UI consumers together;
   simply adding a failure-kind enum member is insufficient. No schema-1
   failure kinds or resolver return types change in this proposal.
3. **Share Track A's edge/epoch calculation.** Accept the direction of a
   public Track A helper, with the precise API reviewed separately before
   replacing either caller. It must preserve sections 6.1 and 7: exact recorded
   rising edges, reset sampled before the edge, epoch/cycle numbering from an
   observed active reset, and rejection of gaps, unknown clock transitions and
   reset changes at an edge. Tests must cover irregular periods, multiple
   resets, the first cycle after reset, and failures preceding later bad trace
   evidence. No copied resolver algorithm becomes a second source of truth.

### 17.2 Cross-track integration boundaries

PR #49's `explain RECORD` does not yet accept a raw event. `explain --anchor`
needs a resolver for the event's source and explicit clock/reset/phase context.
PR #51's log resolver requires an RTL site; a cocotb Python assertion does not
supply one, so routing every hook event through that resolver is unsupported.
Capture time is the time of the reported failure, not necessarily the time of
the earlier transaction described in its message. Neither a fixed-period
subtraction nor parsing a benchmark-specific message silently changes it.

An unnamed simulator root scope requires an explicit, reported mapping before
it can be compared with elaborated RTL; it is not evidence that the root's
name was `TOP`. A reset change at a clock edge remains ambiguous under schema
1, even when a testbench commonly drives that way. Retain an inconclusive
result rather than infer simulator phases from waveform record order.

### 17.3 Monitor equality evidence proposal (decided December 3 by stand-in review; confirmed by Dev 2 and Dev 3 December 6; see §17.5)

The PicoRV32 monitor exposes three distinct times: it reads bus values, records
a later rising handshake edge, and eventually raises a Python failure. Its
current `memory.errors` assertion does not identify an HDL equality operand.
Adding only an earlier edge timestamp to a raw event would not establish which
signal, value, phase or expectation was checked.

This proposal adds two evidence models, not a new schema-1 anchor or a new
`AnchorResolver` signature. `MonitorFailureEvidence` is a **separate envelope**
with `evidence_kind: "monitor_equality"`, integer `evidence_version: 1`, a
`failure: RawFailureEvent`, and a `check: MonitorEqualitySample`. Unknown
versions and fields are rejected. Old raw-event consumers reject the envelope
shape instead of silently ignoring an earlier observation. Producers must not
strip the envelope and feed its failure to a different resolver as a fallback.
RawFailureEvent, its existing JSON shape, and all schema-1 models are unchanged.

`MonitorEqualitySample` contains:

| Field | Meaning |
| --- | --- |
| `check_id` | Nonblank producer identifier for this exact check occurrence, e.g. `store[17].data`; not an RTL label. |
| `expectation_origin` | Nonblank description identifying the external oracle and occurrence that supplied the expected bits. This is attribution, not authenticated proof. |
| `signal_hint`, `clock_hint` | Explicit HDL paths from the monitor, to be bound unambiguously to waveform paths by the consumer. |
| `sample_time_ps`, `sample_phase` | Exact time and declared waveform phase of the captured, unmodified HDL vector. |
| `edge_time_ps`, `edge_phase` | Separately recorded rising edge and declared phase for the proposed equality observation. Never computed by subtracting a period from failure time. |
| `expected`, `actual` | Equal-width LogicValues; expected fully known, actual may contain X/Z; values must differ. No radix inference, padding, masking or truncation. |

All times use section 4's exact integer-ps/string-JSON convention. The envelope
requires a cocotb_hook failure with a nonblank test name and known failure time,
and `sample_time_ps <= edge_time_ps <= failure.sim_time_ps`. A same-time sample
requires identical sample/edge phases. An earlier sample is restricted to a
declared `settled` sample and `before` edge. The raw failure time is preserved
even when later than both monitor times. These are structural checks only:
successful validation does not establish that the monitor told the truth or
that a waveform reproduces its claim. An empty failure.waveform_path may be
retained as unresolved capture evidence; it never permits analysis.

Future producer and consumer obligations, requiring cross-track review:

1. **Explicit opt-in producer binding.** Attach the check to the exact failed
   test/exception and current simulator invocation. Do not scrape an error
   message, reuse a previous run's check, select a stale global monitor record,
   or associate an unrelated failure with the first recorded bus error. If
   several checks compete and no unique check is identified, refuse resolution.
   The producer records both the actual signal sample and the actual edge as
   they occur; a fixed-period estimate is not evidence.
2. **Closed artifact and identity.** Preserve the enclosing failure and current
   run's waveform together through parent-side snapshotting. Only resolve after
   the synchronous simulator has returned. Bind test/check identity and map the
   signal and clock hints explicitly; refuse ambiguity. Clock/reset/polarity
   and phase policy remain required consumer configuration. Never infer them
   from text or try phases until one happens to match.
3. **Reproduce the sampling claim.** Check signal width and actual bits against
   the waveform at the declared sample observation and target observation.
   For an earlier sample, the target must be the first recorded rising edge
   after that sample. Verify the signal is continuously available and unchanged
   throughout `(sample_time_ps, edge_time_ps)`; equal endpoint values alone do
   not suffice (a toggle away and back invalidates the transfer). Ambiguous
   same-timestamp changes, unknown clock transitions, dump gaps and incomplete
   coverage are refusals, not guessed scheduling. Check the target with the
   shared edge/epoch helper, including reset rules. A reset between sample and
   edge invalidates a historical transfer, even if the value returns unchanged.
4. **Preserve the declared predicate.** This proposal only represents an
   explicit `one unmodified HDL vector == externally supplied expected vector`
   check. Expected values may vary between check occurrences, but cannot be
   derived by inspecting the failing waveform or the injected bug. The check
   identity/oracle declaration and the full envelope must remain available
   alongside the report; anchor detail identifies sample, edge and failure
   times and the declared check. An eventual resolver returns a schema-1
   single-signal anchor only when all obligations hold; otherwise it retains
   evidence and returns a typed refusal. No adapter is implemented here.

PicoRV32 adoption is **not** automatic. Its pending write address and data can
come from different handshakes. Its memory word is byte-mask merged, so that
word cannot be labeled as the raw `wdata` sample. A separately justified,
unambiguous full-vector address or data check may use this proposal only with
the corresponding signal's own sample and edge. Partial-write/masked-memory
predicates, extra/missing stores, duplicate-W protocol history, and compound
address/data checks remain outside this proposal. In particular, declaring
`wvalid == 0` without proving the historical protocol condition does not turn
a duplicate-W violation into a supported equality check. No claim is made that
this evidence model closes all three benchmark cases or five-minute onboarding.

Review sequence: Dev 1 proposes these models and synthetic contract fixtures;
Dev 2 reviews reproduction/refusal and resolver API requirements; Dev 3 reviews
monitor adoption, artifact transport and CLI dispatch. Only after agreement
should capture, resolvers, benchmarks or app modules adopt the envelope. The
synthetic fixture and validation tests are contract coverage only, not monitor,
simulator, functional resolver or end-to-end coverage.

### 17.4 Equality-context transport and monitor timestamp decision (December 3)

For caller-declared cocotb equality resolution, persist the complete
`EqualityContext` in a per-event JSON sidecar at
`anchors/contexts/<event-filename>.json`. Its kind is `equality_context`, version
is integer 1, and `event_sha256` binds it to the exact bytes of the finalized
raw event. The parent writes this atomically after waveform snapshotting.
Consumers validate the version, digest and test-name binding; absent or invalid
context is a refusal, not a request to discover configuration in the current
directory. `.waveroot.yml` is not the replay source of truth. The sidecar's
digest does not authenticate a producer or prove waveform provenance.

Monitor sample time means the actual read time, not an equivalent value's
later observation time. A falling-edge sample must not be labeled as a
same-time `before` sample at the following rising edge. Retain the actual read
and edge timestamps and perform §17.3's historical stability checks. The
two-step helpers in `src.hooks.monitor_capture` capture those times at separate
calls; they do not prove that the caller awaited the correct trigger. A full
monitor resolver and CLI adoption remain required before claiming automatic
monitor-to-analysis coverage.

### 17.5 Monitor resolver and transport decision (December 3; stand-in review; confirmed by Dev 2 and Dev 3 December 6)

Dev 2's and Dev 3's §17.3 reviews were done by two independent AI reviewers at
Dev 1's request, not by Akash or Neil. Each seat ruled separately; Dev 1
reconciled the five points where they disagreed: items 1, 2, 3 and 9 below
(marked *reconciled*), and this section's own status. On status, Dev 2's seat
would have accepted only its own review and left Dev 3's pending; Dev 3's seat
accepted §17.3 as decided provided the stand-in review is disclosed. Dev 1 took
the second option, since both seats have now reviewed, and records the
disclosure here. Akash and Neil may reopen any ruling. Until then, these
rulings bind the implementation.

**Confirmation.** On December 6, Neil (Dev 2) reviewed these rulings himself
and accepted all ten without reopening any. That includes the three points
where the Dev 2 seat lost: items 2 and 9, and the status above (comment on
#61). Akash (Dev 3) confirmed the five reconciled rulings the same day, again
without reopening any. He checked them against the implementation on Linux with
Verilator 5.020 (comment on #61). Both seats are now confirmed by the people who
hold them, so the stand-in review is recorded here only as history.

1. **API.** `MonitorAnchorResolver(context, evidence)` conforms to the existing
   `AnchorResolver.resolve(event, wave)`. It refuses unless `event` equals
   `evidence.failure` exactly. The envelope is required at construction, so a
   stripped failure cannot reach this resolver. *(reconciled: Dev 3 preferred
   a separate envelope-typed method.)*
2. **Consumer configuration.** `MonitorContext` holds `test_name`,
   `signal_hint`, `signal_path`, `clock_hint`, `clock_path`, `reset_path`,
   `reset_active`, `sample_phase` and `edge_phase`. Every hint, name and
   phase must equal the evidence exactly: no prefix matching, case folding or
   phase trial. `signal_path` must differ from the clock and reset paths.
   `check_id`, `expectation_origin` and `expected` are not pinned, because they
   vary by occurrence. They are reported verbatim and labelled unauthenticated.
   *(reconciled: Dev 2 proposed pinning `check_id`.)*
3. **Message fields.** `failure.expected_val` and `actual_val` must be null.
   Non-null values mean a parsed assertion competes with the typed check, so
   the resolver refuses. `dut_signal_hints` are frame-local scrapes. They are
   ignored and never used as fallback evidence. *(reconciled: Dev 3 proposed
   ignoring both.)*
4. **Reproduction.** These checks run in addition to the §17.3 envelope
   validation:
   - The trace width of `signal_path` must equal the check width.
   - The sample and edge times must lie inside coverage. The failure time may
     lie past coverage end.
   - The waveform value at `(sample_time, sample_phase)` must equal
     `check.actual`, compared exactly in four states.
5. **Edge identity.** For an earlier sample, the provider's recorded rising
   edges in `(sample_time, edge_time]` must be exactly `edge_time`. "Strictly
   after" applies even when the sample is a settled read at a rising edge.
   Both cases then use the shared Track A `observation_at_edge(edge_time,
   edge_phase)` for epoch, cycle, gap, unknown-clock and reset-at-edge rules.
   No copied edge algorithm is used (§17.1 item 3).
6. **Stability.** For an earlier sample, the half-open window
   `[sample_time, edge_time)` must meet all of these conditions:
   - It has no unavailable interval.
   - The signal's initial value equals `check.actual`, and the window holds no
     signal changes.
   - The clock is known (0/1) throughout.
   - Reset is known and at its inactive level, with no reset change.

   `get_value_at(signal, edge_time, before)` must then equal `check.actual`.
   Equal endpoints alone never suffice. A reset pulse that leaves the value
   unchanged still refuses.
7. **Anchor.** `observation` is the edge observation. `expected` is
   `check.expected`, and `actual` is the reproduced value. The kind is
   `value_mismatch`, or `unknown_value` when the actual contains x/z. The mode
   is `cycle`. The resolver refuses if the reproduced value equals expected.
   `detail` names the check id, expectation origin, hint-to-path mappings,
   sample, edge and failure times and phases, and the expected and actual
   bits. The no-upper-bound rule for edge-to-failure delay is kept.
8. **Refusals.** Resolver refusals raise `MonitorResolutionError(ContractError)`
   with a stable `code`. Track A's typed errors (`TimelineError`,
   `DataUnavailableError`, `SignalNotFoundError`, `OutOfRangeError`)
   propagate unchanged with their diagnostics. Resolution inside the
   simulator, or for an envelope with an empty waveform path, refuses. The
   caller must load the provider from `failure.waveform_path`.
9. **Transport.** A parent-written sidecar at
   `anchors/contexts/<event-filename>.json` carries kind `monitor_context`,
   integer version 1, `event_sha256` over the finalized envelope bytes, and the
   `MonitorContext`. The kind literal keeps it distinct from equality context.
   `watch_runner(monitor_contexts=...)` takes runner-level contexts keyed by
   unique test name and writes them after waveform snapshotting, for monitor
   envelopes only. Equality sidecars stay raw-event only. The loader refuses
   absent, stale, mismatched or unknown-kind or unknown-version context, and
   never discovers configuration from the working directory. *(reconciled:
   Dev 2 proposed deferring transport.)* Both `MonitorContext` and
   `EqualityContext` may record `unnamed_root`, Track A's explicit name for a
   trace's unnamed root scope (§17.2), alongside the paths it qualifies. When
   it is set, every declared trace path must start with that root, and replay
   loads the trace with the same mapping, so no flag and no working-directory
   config is needed. It is never applied implicitly. *(Added December 6 at Dev
   3's suggestion on #63.)*
10. **Out of scope.** `waveroot explain --anchor` adoption, including linking
    the evidence path and digest from the report (§17.3 obligation 4), stays
    with Track C. PicoRV32 is not adopted. A later benchmark change may adopt
    one full-word (`wstrb == 0b1111`) W-beat data check whose sample is taken
    after `ReadOnly` on that beat. No schema or contract version changes.

## 18. Phase 3 regression clustering contract (Dev 1; proposed December 7, review pending)

Phase 3 groups many failing runs into unique root causes and tracks them across
commits (`docs/PHASE3_PLAYBOOK.md`). Its models live in
`src/cluster/contracts.py`, cluster schema version 1. They are additive: no
schema-1 or Phase 2 model in `src/contracts.py` changes, and
`src/cluster/contracts.py` imports only `src.contracts`. Changes follow §2 (own
pull request, all three tracks review). `tests/fixtures/cluster/mock_cluster_report.json`
is the hand-authored fixture (12 failing runs, 3 clusters, 1 resolved
signature); it is not analysis output.

| Owner | Paths | Produces | Consumes |
| --- | --- | --- | --- |
| Dev 1 (Part 1) | `src/cluster/canonicalize.py`, `signature.py`, `grouper.py` | `RootCauseSignature`, `FailureCluster` groups | `CausalReport`, `ClusterMember` |
| Dev 2 (Part 2) | `src/cluster/discovery.py`, `batch.py`, `store.py` | `SignedArtifact`s via Part 1's `signature.py` seam (`sign_report`, `sign_without_report`), `scanned_artifacts`, `DriftStatus`, `ResolvedSignature` | artifacts, signatures |
| Dev 3 (Part 3) | `src/app/cluster_cli.py`, cluster API routes, `ui/`, `benchmarks/regression_suite/` | CLI/API/UI, `ClusterReport` JSON | `ClusterReport` |

### 18.1 Members

1. A `ClusterMember` is one **failing** artifact. Passing tests are never
   members, so `ClusterReport.total_artifacts` counts failing artifacts only
   and equals the number of members. `ClusterReport.scanned_artifacts` counts
   every artifact discovery examined, passing ones included, and is at least
   `total_artifacts`. An empty report with `scanned_artifacts` 0 means nothing
   was found, which is not evidence that the regression passed.
2. `status` is `localized` (Track B produced a complete, untruncated fail
   report with a ranked, located top suspect), `unlocalized` (a fail report
   without one, a **truncated** fail report, or an inconclusive or unsupported
   analysis), `compile_error` or `timeout`. A localized member names its top
   suspect file and line; any other member names none and explains itself in
   `detail`. A truncated slice's missing nodes are not evidence of
   irrelevance (§12), so its rank-1 suspect is not treated as a root cause by
   default. On PicoRV32 two different bugs' truncated slices rank the same
   downstream line first. The producer keeps that rank-1 line in `detail` and
   may offer an explicit opt-out.
3. `artifact_path` is relative to the artifacts root given to `waveroot
   cluster`. Each `(test_name, artifact_path)` appears in exactly one cluster.
4. `signature_id` is the member's **own** exact signature (§18.3).

### 18.2 Signatures

1. A signature has a `kind`: `root_cause`, or one fallback bucket per
   non-localized status (`unlocalized`, `compile_error`, `timeout`). A member
   joins only a signature of its own status's kind. Fallback buckets never mix
   with RTL root causes.
2. A `root_cause` signature carries a `NormalizedCone`:
   - the top suspect's `rtl_file` and line span (`line_start`, `line_end`);
   - `statement_text`: the span's source, normalized by
     `normalize_source_text` (comments removed, whitespace runs collapsed,
     trimmed);
   - `statement_occurrence`: how many times that text already occurs, at a
     token boundary, in the normalized file text before `line_start`;
   - its defining `module_name`;
   - the `signal_stem` of the top suspect's signal (the signal its node
     drives), with the testbench or simulator root removed;
   - the `active_predicates`: the `if`/`case`/generate conditions enclosing
     the top suspect in the same file, each with its `line` and normalized
     condition `text`, ordered by line;
   - a `FailureArchetype`.

   The observed failing signal is deliberately not part of the cone, because
   different seeds of one bug can fail on different observed signals. A
   fallback bucket carries no cone and may carry a `fallback_key` (for example
   a diagnostic code) that splits it deterministically.
3. **Identity rule.** `signature_id` is the first 16 lowercase hex digits of
   SHA-256 over the ASCII canonical JSON (sorted keys, separators `,` and `:`,
   no whitespace, `ensure_ascii`) of
   `{cluster_schema_version, kind, normalized_cone, fallback_key}`. The cone
   enters as `NormalizedCone.identity()`: `rtl_file`, `module_name`,
   `signal_stem`, `statement_text`, `statement_occurrence`, the predicate
   **texts** in line order, and `archetype`. **Line numbers are not hashed.**
   They stay in the cone for display only. On
   the case_01 FIFO, one comment line inserted above the bug kept 0 of 9
   line-based ids and 9 of 9 text-based ids (Part 1, P1-T2), so drift does not
   report an untouched bug as resolved plus new. Editing the buggy statement
   or an enclosing condition changes the id, by design. Nothing else enters
   the hash: no timestamps, data values, seeds, test names, absolute paths or
   `human_label`. Validation recomputes the digest and rejects a mismatch. Any
   change to this rule or to the hashed fields changes every stored id, so it
   needs a new cluster schema version.
4. **Portability.** Every path in these models is a normalized relative POSIX
   path (no leading `/`, `\`, `:`, empty, `.` or `..` component). Paths are
   relative to the analysis source root (decision 13). Producers normalize OS
   spellings before building a cone; the contract rejects what is left, so a
   Windows or absolute spelling cannot silently produce a second id.
5. The archetype is part of the identity, so producers derive it only from
   the RTL structure of the top suspect, never from run observations. Even
   the failure kind varies by seed for one bug: case_04 is `unknown_value` on
   10 schedules and `value_mismatch` on 1 (P1-T4). When the structure does not
   decide it, producers use `unknown` rather than let one seed split a bug.
   The playbook's `top-5 suspect` similarity is **not** part of the identity;
   it is only used for §18.3 merges.

6. **Ranking a batch together.** Localized reports of the same RTL (equal set of
   source paths and hashes) in one batch are ranked together before signing
   (`src/repair_order.py`). First come lines where one same `every_execution`
   change repairs every run. If there is none, lines that repair every run in
   `one_execution` come first, but only when each run's own best such line is
   among them: a line near the output can repair one execution of any bug behind
   it, so it must not join runs whose best lines do not repair each other. Both
   kinds are ordered by the smallest mean share of active cycles, then by the
   smallest sum of slice ranks, so every run gets the same order. If there is no
   such line after complete searches, each run keeps the slice's order.
   If any search is missing or incomplete, skip joint ranking and retain
   each report's individual order. If ranking them together fails, each keeps its own
   first signature and its `detail` says so. So a run's signature can depend on the other runs of that RTL in the
   batch. Saved reports are not rewritten, and may show another first suspect
   than their cluster.

### 18.3 Clusters and near-duplicate merges

1. A `FailureCluster` is keyed by one signature. `blast_radius` equals the
   number of members. Members are sorted by `(test_name, artifact_path)`, and
   `affected_modules` are sorted and unique (required for `root_cause`).
2. Members whose own `signature_id` equals the cluster's name a top suspect
   in the cone's `rtl_file`. Their lines are not checked against the cone's
   span: line numbers are not hashed (§18.2.3), so one batch may hold the same
   bug before and after a line shift, at different lines. The cone's span is
   the representative's.
3. An optional near-duplicate pass may merge `root_cause` signatures into one
   cluster. A merge is never hidden: `merged_signature_ids` lists exactly the
   members' signature ids other than the cluster's own, and each member keeps
   its own id. Fallback buckets are never merged. A signature id (own or
   merged) belongs to exactly one cluster.
4. The `representative_member` is a member carrying the cluster's own
   signature (not a merged one). A `root_cause` cluster links its
   representative's `CausalReport` by `representative_report_path` (relative to
   the artifacts root).
5. `suggested_sva` reuses schema-1 `CandidateAssertion`, so an unvalidated
   assertion is never shown as validated.
6. **Same register.** `same_register_as` lists, sorted, the other clusters in
   the report whose cone drives the same register: equal `rtl_file`,
   `module_name`, `signal_stem` and `archetype`
   (`NormalizedCone.driver_key()`). Validation recomputes it from the cones, so
   it can't be missing or stale. Fallback buckets list none.
   - It is a display link, never a merge. The clusters may be one bug that
     Track B ranked differently by seed (the FIFO bug splits between lines 38
     and 40 of `wptr`), or two bugs in one register.
   - The link applies only within this `ClusterReport`. It does not link to
     earlier runs or change drift classification. A signature that appears
     only in history is not included; cross-run same-register context is
     separate history-store work (P2-T10).
   - Compatibility: the field defaults to an empty tuple in cluster schema 1,
     but report validation still requires every same-register link. A saved
     report written before this field was introduced may fail validation if
     it contains a same-register split and omits those links. Reports with
     no such split can still omit the field, subject to the other validation
     rules; no schema-version bump is implied by this clarification.
   - Displays show it ("same register as …"). That is what makes a
     same-register split visible to users, which the Phase 3 gate relies on
     (`docs/phase3_gate.md`, D1 and G6).

### 18.4 Drift

1. `drift_status` on a cluster is `new`, `persistent`, `flaky` or `unknown` (no
   history consulted; then `first_seen_commit` is null). History records each
   artifact's individual signature, the one it has before joint ranking, and
   the displayed one where joint ranking changed it. With history enabled,
   a changed member's `detail` identifies its individual signature. Signatures
   that one run links this way were one bug in its report, so none of them is
   resolved while any of them still occurs, and a cluster is `persistent` or
   `flaky` through any of them. When they are resolved, the list names the
   displayed signature. A `new` cluster's
   `first_seen_commit`, when set, is this report's commit.
2. `resolved` never labels a cluster: a resolved signature has no current
   members, so no representative. It is listed in `ClusterReport.resolved` as
   a `ResolvedSignature`: `signature_id`, `kind`, `human_label`,
   `last_seen_commit`, `last_blast_radius` and, unless the store keeps no
   source text (item 4), the full `signature`, which must agree with those
   fields. A signature is never both current and resolved.
3. The exact lookback semantics (`new`/`persistent`/`flaky`/`resolved` across
   skipped or aborted runs) are Part 2's to propose in `store.py`, and they get
   reviewed in that PR.
4. **What the history store keeps** (Dev 1 ruling, Dec 8, on Neil's
   proposal in the #90 review). This replaces the playbook's "zero raw RTL
   source code":
   - The store keeps **no RTL files, waveforms or logs**.
   - Each signature row stores its canonical identity JSON (§18.2.3), its
     line numbers and its `human_label`. For a root cause that is one
     normalized statement and its enclosing conditions, which is the same
     content every `ClusterReport` already publishes. The store recomputes
     `signature_id` from the stored JSON when it loads a row and rejects a
     mismatch.
   - Each row records its `cluster_schema_version`. Ids are matched only
     between rows of the same version, so a later schema never reads an old
     row as the same bug or as a resolved one.
   - **Opt-out:** a store setting (surfaced by `waveroot cluster` as
     `--history-without-source`) keeps only `signature_id`, `kind` and
     `human_label` per signature. Drift works the same, because it compares
     ids, but `resolved` entries then carry no `signature`. The setting is
     recorded with the history so a later run cannot silently mix modes.
   - Treat `history.db` like the reports: it holds source excerpts unless the
     opt-out is set.

### 18.5 Report

1. `ClusterReport` carries `schema_version` 1, schema-1 `Provenance`, `run_id`,
   `commit_sha` (lowercase hex, 7 to 64 digits, or null), an optional `branch`,
   `created_at_utc` (ISO 8601 ending in `Z`), and per-status counts
   (`localized_count`, `unlocalized_count`, `compile_error_count`,
   `timeout_count`) that must match the members. `timeout_count` is an addition
   to the playbook list, so the counts add up to `total_artifacts`.
2. `clusters` are sorted by `blast_radius` descending, then `signature_id`
   ascending. `resolved` is sorted by `signature_id`. An empty report (no
   failing artifacts) is valid.
3. Enum values are lowercase in JSON, as in schema 1. Displays may show them
   in upper case (`NEW`).
4. Models are immutable and reject unknown fields. A serialized report is
   byte-identical across runs and platforms for the same inputs and
   `created_at_utc`.
5. **`waveroot cluster` exit codes** (in line with §8.4):
   - `0`: at least one artifact was scanned and none failed;
   - `1`: at least one failing artifact, localized or not (the failures are
     real even without a root cause);
   - `2`: the batch itself is unusable: a missing artifacts directory, no
     artifacts at all (`scanned_artifacts` 0), or an unreadable history
     database.

   One artifact that fails to compile, times out or cannot be analyzed
   becomes a member of its fallback bucket. It never fails the whole batch,
   so it cannot hide the other failures.
