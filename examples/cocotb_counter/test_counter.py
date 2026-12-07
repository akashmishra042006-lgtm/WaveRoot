"""A failing cocotb test for WaveRoot to explain (see README, "Phase 2")."""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge, Timer


@cocotb.test()
async def counts_by_one(tb):  # the cocotb top is the testbench `tb`
    cocotb.start_soon(Clock(tb.clk, 10, unit="ns").start())
    await ClockCycles(tb.clk, 2)
    await FallingEdge(tb.clk)  # change reset away from the clock edge
    tb.rst_n.value = 1
    await RisingEdge(tb.clk)
    await ReadOnly()
    assert tb.dut.q.value == 1  # the counter instance is tb.dut


@cocotb.test()
async def finish_trace(tb):
    """Runs last: lets the trace cover the failing instant (its last timestamp is excluded)."""
    await Timer(1, unit="ns")
