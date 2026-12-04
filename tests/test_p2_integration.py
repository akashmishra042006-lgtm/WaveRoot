"""Cross-track compatibility using checked-in real simulator captures.

These tests replay Dev 2's recorded Verilator runs; they do not run a simulator
or establish raw-event CLI support. Fresh cocotb runs live in test_cocotb_resolver.
"""

import pytest

from src.contracts import ContractError
from src.waveform import observation_at_edge
from tests.test_log_anchor import FIFO_CONFIG, fifo_resolver, real_event, real_wave


@pytest.mark.parametrize("case", ["sva_label", "macro", "include"])
def test_log_resolver_and_shared_timeline_agree_on_real_captures(case: str) -> None:
    stem = f"verilator_case_{case}_continue"
    provider = real_wave(stem + ".vcd")
    event = real_event(stem + ".log")
    anchor = fifo_resolver(f"CASE_{case.upper()}").resolve(event, provider)
    observed = observation_at_edge(
        provider,
        clock_path=FIFO_CONFIG.clock_path,
        reset_path=FIFO_CONFIG.reset_path,
        reset_active="0",
        time_ps=anchor.observation.time_ps,
        phase=FIFO_CONFIG.phase,
    )
    assert observed == anchor.observation
    assert (observed.epoch, observed.cycle, observed.time_ps) == (0, 4, 65000)


def test_both_paths_reject_real_abort_before_failure_edge() -> None:
    provider = real_wave("verilator_case_sva_label.vcd")
    event = real_event("verilator_case_sva_label.log")
    with pytest.raises(ContractError):
        fifo_resolver("CASE_SVA_LABEL").resolve(event, provider)
    with pytest.raises(ContractError):
        observation_at_edge(
            provider,
            clock_path=FIFO_CONFIG.clock_path,
            reset_path=FIFO_CONFIG.reset_path,
            reset_active="0",
            time_ps=65000,
            phase=FIFO_CONFIG.phase,
        )
