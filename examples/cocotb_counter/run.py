"""Run a failing cocotb test with WaveRoot capture, then explain it.

From the repository root:

    uv run --extra cocotb python examples/cocotb_counter/run.py

Needs Icarus Verilog. WaveRoot prints its explanation after the simulator
exits; the capture stays in examples/cocotb_counter/.waveroot/ for
`waveroot explain --anchor` later.
"""

from pathlib import Path

from cocotb_tools.runner import get_runner

from src.contracts import LogicValue, SamplingPhase
from src.hooks.cocotb_plugin import waveroot_watch
from src.hooks.cocotb_resolver import EqualityContext, ValueEncoding

here = Path(__file__).parent
runner = get_runner("icarus")
runner.build(
    sources=[here / "counter.sv", here / "tb.sv"],
    hdl_toplevel="tb",
    build_dir=here / "sim_build",
    waves=True,
    timescale=("1ns", "1ps"),
)

# What the failing assertion compares. WaveRoot never guesses any of this.
check = EqualityContext(
    test_name="test_counter.counts_by_one",  # <test module>.<test function>
    signal_hint="tb.dut.q",  # the handle the test reads
    signal_path="tb.dut.q",  # the same signal's path in the trace
    clock_path="tb.dut.clk",  # the DUT's own clock and reset ports,
    reset_path="tb.dut.rst_n",  # inside trace_scope below
    reset_active="0",
    phase=SamplingPhase.SETTLED,  # the test reads after ReadOnly()
    expected=LogicValue.from_unsigned(1, 4),
    expected_encoding=ValueEncoding.UNSIGNED_DECIMAL,  # how `== 1` is written
    actual_encoding=ValueEncoding.BITS,
)
test = waveroot_watch(
    runner.test,
    rtl=str(here / "counter.sv"),  # analyzed by Track B
    trace_scope="tb.dut",  # trace path of the analyzed instance
    top="counter",  # its module
    equality_contexts=(check,),
    root=here / ".waveroot",
)
test(hdl_toplevel="tb", test_module="test_counter", test_dir=here, waves=True)
