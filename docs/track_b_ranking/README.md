# Reproducing the ranking note's table

Experiment code for `../track_b_ranking_note.md`. It is not product code and
nothing in `src/` uses it. It needs Verilator and Icarus on `PATH` (the note
used Verilator 5.032 on Ubuntu under WSL2). From the repository root:

```sh
uv sync --locked
uv run python -m docs.track_b_ranking.collect /tmp/ranking
uv run python -m docs.track_b_ranking.replay /tmp/ranking
```

- `collect` runs 134 simulations, one build each, and saves the trace of every
  failing run. The directory must not exist yet. `--workers` sets how many run
  at once (default 8). It exits with an error if any run neither passes nor
  fails (a build or simulation error, say): the saved set is then incomplete,
  so don't replay it.
- `replay` ranks every saved trace with today's order and with variants A-D,
  and prints one table row per set. It takes seconds, so a new variant is
  cheap to try: add a mode to `rank()`.

For the numbers in `../contract_shared_trail_writes.md`, on the same saved
traces:

```sh
uv run python -m docs.track_b_ranking.links /tmp/ranking
uv run pytest docs/track_b_ranking/test_shared.py
```

- `links` signs and groups the runs with the product's code and today's
  ranking, then reports which clusters share register writes. It takes seconds.
- `shared.py` is the proposed rule on its own. Its tests are not part of the
  default suite.

| Name in the output | Set in the note |
| --- | --- |
| `case_*.dev`, `case_*.new` | committed and new schedules of the four cases |
| `fifoB.dev`, `fifoB.new` | two-bug fixture (bug B) |
| `styleOmit` | FIFO restyled, same bug |
| `styleExtra` | FIFO opposite bug |

New schedules use the namespace `track_b_ranking/dev1`. `regression_suite/v1`
is never generated or run. Everything here is development data.
