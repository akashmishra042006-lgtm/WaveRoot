# Log-anchor fixtures (Dev 2, Phase 2)

`real/` holds unmodified simulator output. It was captured on 2026-12-01 under
WSL2 (Ubuntu) with Verilator 5.032 (Debian 5.032-1) and Icarus Verilog 12.0
(`real/versions.txt`) by running, from the repository root:

    bash tests/fixtures/log_anchor/capture.sh tests/fixtures/log_anchor/rtl tests/fixtures/log_anchor/real

`capture.sh` builds `rtl/fifo_chk.sv` once per `CASE_*` define with each
simulator, runs it, and keeps the log and `dump.vcd`. It also builds
`rtl/pair_chk.sv` (one checker module, two instances) and `rtl/converge.sv` (a
process that never settles). The only directory the logs name is the temporary
build directory. The RTL was written for these captures; it is not a benchmark.

| Files | What they show |
| --- | --- |
| `verilator_case_<case>.log` / `.vcd` | Default Verilator behavior: `-Wall` lint warnings, then the first failed check, `$stop`, and an abort. The trace ends before the failing edge. |
| `verilator_case_<case>_continue.log` / `.vcd` | The same binary run with `+verilator+error+limit+100`: every failure is reported and the run reaches `$finish`, so the trace covers the failing edge. |
| `icarus_case_<case>.log` / `.vcd` | Icarus 12.0. `$error` does not stop the run. Labeled immediate assertions and concurrent assertions do not compile in 12.0 (`syntax error`, `sorry:`); Icarus 13.0 compiles labeled immediate assertions (#51 review). |
| `*_compile_error.log` | Failed builds; nothing runs. |
| `verilator_didnotconverge.log` | Run-time `NBA region did not converge.` (DIDNOTCONVERGE). |
| `verilator_pair*.log` / `.vcd` | One assertion line in two instances; only the printed scope tells them apart. |

Behavior these captures established, which the parser and resolver rely on:

- Verilator 5.032 prints `[<time>] %Error: <base name>:<line>: Assertion failed
  in <scope>: <message>` for concurrent assertions, immediate assertions, and
  `$error` alike (`%Fatal` for `$fatal`). It prints no `TOP.` prefix, appends a
  labeled assertion's label to the scope, reports an assertion with an
  `else $error(...)` action at the action's line, and reports an assertion built
  by a macro at the line where the macro is used.
- Both simulators print run-time times in the global time precision (1 ps here),
  so a log's bare tick counts need that unit (`log_parser.time_unit`).
- Icarus 12 prints `ERROR: <file>:<line>: <message>` followed by
  `       Time: <time>  Scope: <scope>`; for a failed immediate assertion the
  message is empty.
- A Verilator run that aborts on an assertion leaves a VCD whose last complete
  timestamp precedes the failure, so the failing edge is outside the trace.
