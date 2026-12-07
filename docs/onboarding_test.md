# Cold onboarding test (Phase 2, P3-05)

This checks whether someone who did not build WaveRoot can use it **from the
repository's own docs**, unaided, in about five minutes. It tests the docs as
much as the tool. A person can only be "cold" once, so don't spend a tester
until the docs are ready (see "Before you run it").

**Roles.**
- **Tester:** someone who has not worked on WaveRoot (not Dev 1, 2 or 3). They
  know Verilog and Python, but not this repository.
- **Observer:** one of us. Watches, keeps time, takes notes, and does not help
  (see "Rules").

## Before you run it

1. **Fix the known gap first.** The README covers only Phase 1 (`waveroot
   analyze`). Nothing on `main` tells a user how to capture a cocotb failure or
   run `waveroot explain --anchor`; that lives in design notes
   (`docs/plan_p2_part1.md`) and `benchmarks/picorv32/run.py`'s docstring. Task
   3 below would fail for that reason alone, and we already know it. #79 adds
   that section ("Explain a failing cocotb test") and a runnable example; merge
   it before running this test, so the test measures something we don't know
   yet.
2. **Install the prerequisites on the tester's machine before the clock
   starts.** Installing simulators is not what we're timing.
   - `uv`, `git`, Verilator (5.020 or newer), Icarus Verilog, and GTKWave's
     `fst2vcd`/`vcd2fst` on `PATH`. Check with `verilator --version`,
     `iverilog -V` and `which fst2vcd`.
   - **macOS on Apple silicon:** cocotb 1.9.2 has no arm64 wheel, so build it
     once beforehand. The steps are in `benchmarks/picorv32/README.md` (#69):
     export `LDSHARED`/`LDCXXSHARED`, then run
     `uv run --no-project --with cocotb==1.9.2 python -c "import cocotb"`.
     On macOS the benchmark also needs Homebrew `lz4`.
3. **Start from a fresh clone** of `main` in an empty folder, with no
   `.venv`, `.waveroot/` or `artifacts/`.
4. Have this page's task cards ready to hand over, and the answer key out of
   the tester's sight.

## Rules

- The tester may use **only the repository** (README, `docs/`, `--help`,
  reading code) and a terminal. No web search, no AI assistant, and no asking
  us.
- The observer **does not help**. If the tester is stuck for **2 minutes**, or
  asks for help, the observer may give one hint. That task is then marked
  **helped**, and the hint is written down word for word.
- Ask the tester to think aloud: what they're looking for, and what they expect
  to happen.
- Time each task separately. Stop a task at **10 minutes** and mark it **not
  done**.

## Task cards (hand these over, one at a time)

> **Task 1. Set up.** You have a fresh clone of WaveRoot. Get it installed and
> its fast test suite passing.

> **Task 2. Find a bug (Phase 1).** WaveRoot ships a FIFO benchmark with an
> injected bug. Run WaveRoot on the buggy version and tell us which source line
> it blames first.

> **Task 3. Explain a failing cocotb test (Phase 2), the timed task.** The
> PicoRV32 benchmark has a bug called `bug_03_alu_slt_unsigned` that makes a
> cocotb test fail. Using WaveRoot, capture that failure and get WaveRoot's
> explanation: which signal was wrong, at which cycle, and which line it
> suspects first.

**Pass:** Task 3 done within **5 minutes**, unaided. Tasks 1 and 2 are warm-ups,
recorded but not part of the pass.

## Answer key (observer only)

Verified December 6, 2026 on macOS, Verilator 5.054, cocotb 1.9.2.

**Task 1** (about 1 minute, most of it `uv sync`):
```sh
uv sync --locked
uv run pytest -m "not integration"     # about 30 s; all pass, a few skipped
```

**Task 2** (about 10 s):
```sh
uv run waveroot analyze benchmarks/case_01_fifo_wrap/manifest.json --variant mutant --schedule directed
uv run waveroot explain artifacts/runs/case_01_fifo_wrap-mutant-directed-*/report.json
```
- **First failure:** `tb.dut.full` at epoch 0, cycle 3, settled, 55,000 ps;
  expected 1, actual 0.
- **Top suspect:** `rtl/mutant/fifo.sv:38`, `wptr <= {wptr[2], 2'b00}`. This is
  the injected bug: the wrap bit no longer toggles.
- **Likely stumble:** `analyze` prints only "10 ranked suspect(s)" and a record
  path. The lines appear only with `waveroot explain <record>`.

**Task 3** (about 15 s of compute):
```sh
uv run --with cocotb==1.9.2 python benchmarks/picorv32/run.py --bug bug_03_alu_slt_unsigned --out /tmp/pico --waveroot
# the last line is JSON; waveroot.anchors[0] is the capture
uv run waveroot explain --anchor /tmp/pico/bug_03_alu_slt_unsigned/.waveroot/runs/*/anchors/*.json \
    --rtl /tmp/pico/bug_03_alu_slt_unsigned/src/rtl/picorv32.v --trace-scope picorv32_axi --top picorv32_axi
```
- **Expected:** `FAIL`, signal `picorv32_axi.mem_axi_wdata`, epoch 0, cycle
  532, just before the clock edge, 5,370,000 ps; expected `0x00000000`, actual
  `0x00000001`. Exit code 1.
- **Top suspect:** `picorv32.v:617` (`mem_state <= …`). That is **not** the
  injected line (1262). Track B does not reach the ALU yet (B-06, issue #67).
  Count the task as done if the tester reports the signal, the cycle and the
  top suspect; finding the real bug is not expected.
- **Accept any equivalent route:**
  - Without `--waveroot`, the run still fails, but there is nothing to explain,
    so the task is not done.
  - Without `--rtl`/`--trace-scope`/`--top`, `explain` shows the signal and
    cycle but no suspects. That gives a partial result.
  - With CI's Verilator 5.020, the trace scope is `TOP.picorv32_axi`. The run's
    JSON reports it, and no `--unnamed-root` is needed.
- **Where people are likely to get stuck:**
  - finding that `--waveroot` exists at all;
  - the run needs `--with cocotb==1.9.2`;
  - getting the capture path out of the JSON line;
  - knowing the trace scope and top.

## What to record (one row per task)

| Field | Notes |
| --- | --- |
| Task | 1, 2 or 3 |
| Start and end time | wall clock; also the time to the first correct command |
| Result | done / helped / not done |
| Docs they opened | in order (README, `docs/…`, `--help`, source files) |
| Commands typed | copy the shell history afterwards |
| Errors they hit | the exact message, and whether the message told them what to do |
| Hints given | word for word |
| Their own words | the most telling thing they said while stuck |

Afterwards, ask them three questions: What was the hardest part? Where did you
expect to find instructions? What would you change first?

## After the test

Summarize the results under P3-05 in `docs/plan_p2_part3.md`: time per task,
result, each place they got stuck, and each hint. Turn each place they got
stuck into a fix, usually a doc change or an error message, and link the PR.
Report the result as found, including a fail.
