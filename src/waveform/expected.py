"""Place a cycle-mode golden trace on a trace's own clock edges.

Epochs and cycles are counted exactly as the comparison counts them
(``src.waveform.timeline``), so a consumer that needs the expected values by
time, such as Track B's repair search, never assumes a clock period.
"""

from __future__ import annotations

from src.contracts import ComparisonMode, ExpectedRun, GoldenTrace, InvalidQueryError, WaveformProvider
from src.waveform.timeline import _clock_edges, _Timeline


def expected_run(provider: WaveformProvider, golden: GoldenTrace) -> ExpectedRun:
    """``golden``'s values keyed by the clock edge each one belongs to.

    Raises ``InvalidQueryError`` for a handshake golden, whose records are not
    tied to edges, and ``ContractError`` when the clock or reset is ambiguous.
    """
    header = golden.header
    if header.mode is not ComparisonMode.CYCLE:
        raise InvalidQueryError("only a cycle-mode golden has one record per clock edge")
    paths = {signal.name: signal.path for signal in header.signals}
    records = {(record.epoch, record.index): record.values for record in golden.records}
    timeline = _Timeline(provider, header.clock, header.reset, header.reset_active)
    edges, _ = _clock_edges(timeline)
    values: dict[int, dict[str, str]] = {}
    for time_ps in edges:
        if timeline.advance(time_ps):
            expected = records.get((timeline.epoch, timeline.cycle))
            if expected:
                values[time_ps] = {paths[name]: bits for name, bits in expected.items()}
    return ExpectedRun(edges=edges, phase=header.sampling, values=values)
