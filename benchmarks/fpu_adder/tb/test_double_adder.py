"""cocotb testbench for the double-precision adder, the same file for every variant.

Each operation is one transaction: ``input_a`` then ``input_b`` through their
stb/ack handshakes, then one result through ``output_z``'s. The result is
compared with the reference model in ``operands.py`` (Python ``float``; any NaN
matches an expected NaN). The operand distribution is ``operands.py``'s and is
fixed before any held-out bug is selected (#88).

Inputs are driven at falling edges, away from the rising edge the unit samples
on. ``output_z_ack`` is held high, so each result is valid for exactly one
cycle: from the rising edge that raises ``output_z_stb`` to the next.

The first wrong result fails the test, with that rising edge's time in
picoseconds, which is what a WaveRoot anchor needs. An operation that produces
no result within ``MAX_CYCLES_PER_OP`` also fails. Nothing here knows about any
injected bug.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import cocotb
from cocotb import simulator
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge
from cocotb.utils import get_sim_time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import operands  # noqa: E402

CLOCK_NS = 10
# align takes up to 2,045 cycles and normalise_1 up to ~110; anything longer is a hang.
MAX_CYCLES_PER_OP = 2400


def time_ps() -> int:
    """Exact simulator ticks converted to ps; never round a fractional ps."""
    ticks = get_sim_time(units="step")
    if not isinstance(ticks, int):
        raise ValueError("simulator did not return integer ticks")
    exponent = simulator.get_precision() + 12
    if exponent >= 0:
        return ticks * 10 ** exponent
    result, remainder = divmod(ticks, 10 ** -exponent)
    if remainder:
        raise ValueError("simulator time is not representable as integer picoseconds")
    return result


class AdderFailure(AssertionError):
    def __init__(self, message: str, edge_ps: int | None) -> None:
        super().__init__(message)
        self.edge_ps = edge_ps


def record(name: str, status: str, message: str | None, failure_edge_ps: int | None = None) -> None:
    """One JSON file per test in the run directory: cocotb's results.xml keeps
    only "Test failed with RANDOM_SEED=...", not the assertion text or time."""
    out = Path("failures")
    out.mkdir(exist_ok=True)
    (out / f"{name}.json").write_text(json.dumps(
        {"test": name, "status": status, "message": message, "sim_time_ps": time_ps(),
         "failure_edge_ps": failure_edge_ps}) + "\n")


async def reset(dut) -> None:  # type: ignore[no-untyped-def]
    dut.input_a_stb.value = 0
    dut.input_b_stb.value = 0
    dut.output_z_ack.value = 1
    dut.input_a.value = 0
    dut.input_b.value = 0
    dut.rst.value = 1
    cocotb.start_soon(Clock(dut.clk, CLOCK_NS, units="ns").start())
    await ClockCycles(dut.clk, 5)
    await FallingEdge(dut.clk)  # release reset away from a rising edge
    dut.rst.value = 0


async def send(dut, stb, ack, data, value: int, what: str) -> None:  # type: ignore[no-untyped-def]
    """Offer ``value`` from a falling edge until the unit takes it. The unit
    takes it at the rising edge after a falling edge where ack and stb are both
    high (ack is a register, so it is stable between rising edges)."""
    data.value = value
    stb.value = 1
    for _ in range(MAX_CYCLES_PER_OP):
        taken = int(ack.value) == 1
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)
        if taken:
            stb.value = 0
            return
    raise AdderFailure(f"{what} was not accepted within {MAX_CYCLES_PER_OP} cycles "
                       f"(checked at {time_ps()} ps)", None)


async def receive(dut, what: str) -> tuple[int, int]:  # type: ignore[no-untyped-def]
    """The next result and the rising edge (ps) that presented it."""
    for _ in range(MAX_CYCLES_PER_OP):
        await RisingEdge(dut.clk)
        edge = time_ps()
        await FallingEdge(dut.clk)
        if int(dut.output_z_stb.value) == 1:
            if not dut.output_z.value.is_resolvable:
                raise AdderFailure(f"{what}: output_z is {dut.output_z.value.binstr} "
                                   f"at the clock edge at {edge} ps", edge)
            return int(dut.output_z.value), edge
    raise AdderFailure(f"{what}: no result within {MAX_CYCLES_PER_OP} cycles "
                       f"(checked at {time_ps()} ps)", None)


async def run_ops(dut, name: str, ops: list[operands.Op]) -> None:  # type: ignore[no-untyped-def]
    try:
        await reset(dut)
        for index, op in enumerate(ops):
            what = f"op {index} {op.name}"
            await send(dut, dut.input_a_stb, dut.input_a_ack, dut.input_a, op.a, f"{what}: input_a")
            await send(dut, dut.input_b_stb, dut.input_b_ack, dut.input_b, op.b, f"{what}: input_b")
            got, edge = await receive(dut, what)
            if not operands.matches(op.expected, got):
                raise AdderFailure(
                    f"wrong result at the clock edge at {edge} ps: {what}: "
                    f"{operands.describe(op.a)} + {operands.describe(op.b)} expected "
                    f"{operands.describe(op.expected)}, got {operands.describe(got)}", edge)
    except AssertionError as exc:
        record(name, "fail", str(exc).splitlines()[0], getattr(exc, "edge_ps", None))
        raise
    record(name, "pass", None)


@cocotb.test()
async def test_directed(dut):  # type: ignore[no-untyped-def]
    """Zeros, infinities, NaNs, subnormals, rounding ties, overflow and extreme exponent gaps."""
    await run_ops(dut, "directed", list(operands.DIRECTED))


@cocotb.test()
async def test_random(dut):  # type: ignore[no-untyped-def]
    """Seeded random normal operands with exponent gaps in 0..64, every 4th a near cancellation."""
    await run_ops(dut, "random", operands.random_ops())
