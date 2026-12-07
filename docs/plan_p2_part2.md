# Phase 2, Dev 2, part 2: log fixtures, sanitizer targets, `.waveroot.yml` validation

Audience: Claude Opus 5.5 (or any engineer) continuing Dev 2's Phase 2 work on
`feat/p2-log-anchor`. Do the tickets in order. Each one says what exists, what
to build, how to verify it, and what to leave alone.

`spec.md` and `src/contracts.py` are the source of truth. The Phase 2 contracts
(`AnchorSource`, `RawFailureEvent`, `AnchorResolver`, spec section 17) are still
a draft in PR #47 (Dev 1). Build against them, but do not change them: propose
changes on PR #47 instead (P2-B-07).

## 1. What part 1 delivered

| File | Role |
| --- | --- |
| `src/hooks/log_parser/parser.py` | `scan_log` / `parse_log`: Verilator and Icarus run-time failures become `RawFailureEvent`s; compile and elaboration diagnostics never do, and a failed build raises `BuildFailedError`. |
| `src/hooks/log_parser/config.py` | `.waveroot.yml` (`version: 1`, `log_parser.time_unit`, custom `rules`), pydantic-validated; exact tick and unit-suffixed time conversion. |
| `src/hooks/log_parser/hierarchy.py` | `path_candidates`, `canonical_trace_path`, `scope_matches`: reported names (`TOP.tb.dut.x`, `tb.dut.x`, `dut.x`) to exactly one trace path, or an error. |
| `src/hooks/log_parser/resolver.py` | `LogAnchorResolver` (implements `AnchorResolver`): event plus RTL plus trace to a schema-1 `FailureAnchor`, or `AnchorResolutionError`. |
| `src/causal/anchor_lookup.py` | `AssertionIndex`: pyslang elaboration indexing concurrent and immediate assertions and `$error` / `$fatal` calls by expanded and original (macro) location, including include files. |
| `tests/test_log_anchor.py` | Parser, config, hierarchy, lookup, and resolver tests. Real-capture tests use `tests/fixtures/log_anchor/real`; synthetic inputs are labeled in each test. |
| `tests/fixtures/log_anchor/` | `capture.sh`, the capture RTL, real Verilator 5.032 and Icarus 12.0 logs and VCDs, and a README of what each shows. |

Decisions taken in part 1 (with the user, 2026-12-01):

- **No C++ in the repository.** The brief assumed C++ slang + nanobind files in
  `src/causal/`; there were none. pyslang *is* slang's C++ front end bound with
  nanobind, so the AST lookup is Python on pyslang. Adding a native module would
  replace the hatchling build backend and needs a shared-files PR.
- **Time is exact or refused.** Spec section 17 forbids rounding and snapping. A
  log time is converted with a declared unit (or its own unit suffix) and must
  be a rising edge of the configured clock in the trace; otherwise the resolver
  raises. Nothing searches for a nearby edge.
- **PyYAML** arrived through its own shared-files PR (#48); this branch merges it.
- **Anchors only for single-signal checks.** A schema-1 `FailureAnchor` names one
  signal with one expected value. Sites whose expression is `s`, `!s`, `~s`,
  `s == C`, or `s === C` (alone or as the consequent of `|->` / `|=>`) resolve.
  Other sites are located (`LogAnchorResolver.locate`) with their expression
  and signals, but `resolve` raises. See P2-B-07.

Facts the real captures established are listed in
`tests/fixtures/log_anchor/README.md`. One of them shapes the tickets below:
**a Verilator run that aborts on a failed assertion writes no trace for the
failing edge**, so the resolver refuses it. Runs meant for anchoring must pass
`+verilator+error+limit+<n>` (see P2-B-06).

## 2. Verification commands

Run from the repository root under WSL2 (native Windows cannot type-check
`src/app/` and cannot run the simulators):

    uv sync --locked
    uv run mypy src/
    uv run pytest
    uv run pytest tests/test_log_anchor.py -v
    uv run pytest tests/test_contracts.py -v

Re-capture real fixtures with
`bash tests/fixtures/log_anchor/capture.sh tests/fixtures/log_anchor/rtl tests/fixtures/log_anchor/real`
and review the diff: only temporary build directory names and dates should
change unless the simulator version did.

Rules that apply to every ticket (CLAUDE.md): never convert x/z to integers,
round a timestamp, assume a clock period, or infer a scheduling phase from VCD
record order; never present a synthetic fixture as simulator output; never add
a test that only imports a module.

## 3. Tickets

### P2-B-01. Verilator log coverage across versions and options

Goal: the built-in Verilator rules are verified against real output from more
than one release and from the options users actually pass.

1. Capture with Verilator 4.228 and the newest 5.x as well as 5.032. Use the
   official images (`verilator/verilator:v4.228`, `verilator/verilator:latest`)
   under Docker in WSL; record each version in `real/versions.txt`. Extend
   `capture.sh` with a `VERILATOR=` override instead of copying it.
2. Cases to add to `rtl/fifo_chk.sv`, each behind a new `CASE_*` define:
   `$timeformat(-9, 3, "ns", 10)` before the failure (unit-suffixed times);
   `$warning` and `$info` actions (must stay non-events); `assert #0` and
   `assert final`; `$fatal(2, ...)`; an assertion inside a generate loop
   (`gen[1]` in the scope); a build with `--threads 2`.
3. Verilator 4 is expected to print `TOP.` before the scope and in VCD scopes.
   Confirm it from the capture; do not assume it. If the trace is rooted at
   `TOP`, add a resolver test that uses `trace_scope="TOP.tb"`.
4. If a version prints a form the rules miss, change `BUILTIN_RULES` /
   `_COMPILE` in `parser.py` and say in a comment which version needs it.

Done when every new capture is parsed by a parametrized test in
`tests/test_log_anchor.py` that pins file, line, time, scope, and the absence
of unclassified lines, and `uv run pytest tests/test_log_anchor.py` passes.

### P2-B-02. Icarus log coverage

Goal: the same for Icarus Verilog 11, 12, and 13 (if packaged).

1. Capture `$error`, `$fatal(0|1|2)`, a failed unlabeled immediate assertion
   with and without an `else` action, and `-gsupported-assertions` with a
   concurrent assertion (expected: compiled out, no event).
2. Capture `$stop` **without** `vvp -n`: Icarus then prints
   `** VVP Stop(0) **` and waits for input. Decide with the user whether such a
   log is a failure event or a note; until then it must land in
   `LogScan.unclassified`, never be dropped silently.
3. Confirm the unit of the `Time:` field under `` `timescale 1ns/1ps `` and
   `` `timescale 1ns/1ns `` (part 1 saw ps under 1ns/1ps, the global precision).
   Write the result into the fixture README.

Done when the new captures are pinned by tests as in P2-B-01.

### P2-B-03. Mixed and hostile logs

Goal: compile-time exclusion holds on logs that real flows produce.

1. Real captures of: a `make` flow that rebuilds after a source edit (warnings
   then run); a build that fails in the C++ stage (force a missing include with
   `-CFLAGS -include/nonexistent.h`); a cocotb run log (Dev 1's plugin owns
   cocotb capture; only read its log, do not touch `src/hooks/cocotb_plugin/`).
2. Synthetic tests (labeled) for: CRLF line endings; a log truncated mid-record
   (the Icarus `Time:` line missing, which must use `icarus_severity_untimed`);
   ANSI color codes (decide whether to strip them before matching, and test it).
3. Keep the rule that custom rules can never claim a compile diagnostic.

Done when `scan_log` on every new log has no unexpected `unclassified` lines and
`parse_log` raises `BuildFailedError` on every failed build.

### P2-B-04. Sanitizer targets for the native boundary

Goal: run the pyslang-backed code under AddressSanitizer and
UndefinedBehaviorSanitizer, since all native code on this path is slang and
nanobind inside pyslang.

1. Add a Linux-only script `scripts/sanitize_pyslang.sh` (shared CI: coordinate
   through a focused PR, see CLAUDE.md) that builds pyslang 12.1.0 from its
   sdist with clang and `CMAKE_CXX_FLAGS="-fsanitize=address,undefined
   -fno-omit-frame-pointer"`, installs it into a throwaway virtual environment,
   and runs:

       LD_PRELOAD="$(clang -print-file-name=libclang_rt.asan-x86_64.so)" \
       ASAN_OPTIONS=detect_leaks=0 UBSAN_OPTIONS=halt_on_error=1:print_stacktrace=1 \
       python -m pytest tests/test_log_anchor.py tests/test_causal.py -p no:cacheprovider

   `detect_leaks=0` because CPython itself is reported as leaking; say so in the
   script.
2. Add one test that builds an `AssertionIndex`, drops every reference to the
   compilation (`del` plus `gc.collect()`), and then reads every field of every
   site. `AssertionIndex` stores only Python values; the test guards that.
3. Add a CI job (`workflow_dispatch` plus a weekly schedule, not every push)
   once the script passes locally. The job builds slang from source, which
   takes minutes.
4. If a native helper is ever added in `src/causal/` (the brief's original
   `anchor_resolver.cpp`), the same job must build it with the same flags.
   Do not add one in this ticket.

Done when the script passes locally under WSL2 with zero sanitizer reports, and
the CI job is proposed in a separate PR.

### P2-B-05. `.waveroot.yml` schema: errors people can act on

Goal: a bad config fails with the file, line, and a fix, and the schema is
published.

1. Report YAML positions: compose the document with `yaml.compose` and map each
   pydantic error location (`log_parser.rules.0.pattern`) to the node's
   `start_mark` (line and column). Error format:
   `.waveroot.yml:7:16: log_parser.rules[0].pattern: unknown named group 'when'`.
2. Publish the schema: write `WaverootConfig.model_json_schema()` to
   `docs/waveroot.schema.json`, and add a test that the checked-in file equals
   the generated one (so it cannot drift).
3. Add validation, each with a test:
   - a pattern that can match the empty string is rejected;
   - a rule with a `time` group and neither a `time_unit` (rule or file) nor a
     unit in its own pattern produces a load-time warning, returned by a new
     `check_config(path) -> list[str]`;
   - `simulators` entries outside a known set (`verilator`, `icarus`, plus
     names already used in `src/app/`) produce a warning, not an error;
   - unknown keys keep failing (already true).
4. Regex cost: Python's `re` has no timeout. Bound each record to
   `MAX_RULE_LINES` lines and 4096 characters, and add a test that every rule
   in an example config runs over all real fixtures in under one second.
5. Do not wire a CLI command. Track C owns `src/app/cli.py`; offer
   `check_config` to them in the PR description.

Done when `uv run pytest tests/test_log_anchor.py -k config` covers every new
rule and `uv run mypy src/` is clean.

### P2-B-06. Traces that cover the failing edge (coordinate with Track C)

Part 1 showed that a default Verilator run aborts before the failing edge is
written. Ask Track C, in a focused issue, to run assertion-checked simulations
with `+verilator+error+limit+<n>` when a log anchor is wanted, and to keep the
default run's log as well. The resolver already refuses the aborted trace
("outside the trace coverage"); add a Verilator hint to that message only after
Track C agrees on the runner change.

### P2-B-07. Contract proposals for PR #47 (Dev 1 decides)

Post these on PR #47 as proposals; change no contract code in this branch:

1. `RawFailureEvent.scope: str | None` (and `label`). The resolver now
   re-matches `raw_message` against the parser rules to recover the scope,
   which works only for rules the resolver was given.
2. An anchor for an assertion over an expression (for example
   `full || count != DEPTH`): a new `FailureKind` whose slice roots are the
   expression's signals, so Track B can slice from it. Today such sites cannot
   be anchored.
3. A shared epoch and cycle helper in `src/contracts.py`. `resolver.py`
   mirrors Track A's `diff_engine` walk (spec 6.1 and 7) because tracks may not
   import each other.

## 4. Out of scope for Dev 2

- `src/hooks/cocotb_plugin/` (Dev 1) and `src/app/` (Track C).
- Changing `spec.md` or `src/contracts.py` without a reviewed proposal.
- Snapping, rounding, or period-based time recovery in any form.
