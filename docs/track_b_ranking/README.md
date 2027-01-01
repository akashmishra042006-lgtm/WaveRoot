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

| Name in the output | Set in the note |
| --- | --- |
| `case_*.dev`, `case_*.new` | committed and new schedules of the four cases |
| `fifoB.dev`, `fifoB.new` | two-bug fixture (bug B) |
| `styleOmit` | FIFO restyled, same bug |
| `styleExtra` | FIFO opposite bug |

New schedules use the namespace `track_b_ranking/dev1`. `regression_suite/v1`
is never generated or run. Everything here is development data.

For [`../track_b_repair_note.md`](../track_b_repair_note.md) (Icarus only, about a
minute on 12 cores):

```sh
uv run python -m docs.track_b_ranking.mutants /tmp/confirm1 --namespace track_b_ranking/confirm1 \
    --per-case 60 --schedules 8 --doubles 12 --known 30
uv run python -m docs.track_b_ranking.c4 /tmp/confirm1
```

- `mutants` applies each operator wherever it matches in the four correct
  designs and simulates the results. `repair.py` finds the changes that explain a
  run, and `c4` signs, groups and scores the runs with the product's code. Its
  `every` columns are the proposed rule; `run` and `batch` are rejected variants.

`one_execution/` holds the second rule as it was frozen (`frozen.sha` has the hashes
before its paths were made relative) and its results. Set `WAVEROOT_EXP` to a
folder beside the capture sets, then run `combo.py <set> ...`. `fresh.py` wraps
`mutants` with a seed that depends on the namespace (#139).
