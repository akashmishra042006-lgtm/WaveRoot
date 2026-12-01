"""cocotb testbench for PicoRV32 (``picorv32_axi``) — the same file for every variant.

Each test loads one program into an AXI4-Lite memory model, releases reset,
waits for the core to execute ``ebreak`` (``trap``), and compares the result
area word by word with the reference interpreter in ``rv32.py``. A protocol
monitor checks the AXI4-Lite rules this memory relies on (one W beat per write
address, no new request while a response is outstanding) on every cycle of
every test. Nothing here knows about any injected bug.

The first mismatch or protocol error is logged with its simulation time in
picoseconds, which is what a WaveRoot anchor needs.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge
from cocotb.utils import get_sim_time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rv32  # noqa: E402

CLOCK_NS = 10
MAX_CYCLES = int(os.environ.get("PICORV32_MAX_CYCLES", "200000"))


class AxiLiteMemory:
    """Word-addressed AXI4-Lite slave. Outputs change only after a rising edge;
    handshakes are decided from values sampled at the falling edge before it."""

    def __init__(self, dut, words: dict[int, int]) -> None:  # type: ignore[no-untyped-def]
        self.dut = dut
        self.mem = dict(words)
        self.errors: list[str] = []
        self.aw: int | None = None          # accepted write address, waiting for data
        self.w: tuple[int, int] | None = None
        self.w_in_flight = False             # a W beat was accepted for the current write
        self.bvalid = False
        self.ar: int | None = None
        self.rvalid = False
        self.rdata = 0

    def _error(self, message: str) -> None:
        text = f"AXI protocol error at {get_sim_time('ps')} ps: {message}"
        self.dut._log.error(text)
        self.errors.append(text)

    def _drive(self) -> None:
        d = self.dut
        d.mem_axi_awready.value = int(self.aw is None and not self.bvalid)
        d.mem_axi_wready.value = 1           # always ready: an extra beat is visible, not hidden
        d.mem_axi_bvalid.value = int(self.bvalid)
        d.mem_axi_arready.value = int(self.ar is None and not self.rvalid)
        d.mem_axi_rvalid.value = int(self.rvalid)
        d.mem_axi_rdata.value = self.rdata

    async def run(self) -> None:
        d = self.dut
        self._drive()
        while True:
            await FallingEdge(d.clk)
            awvalid, wvalid = int(d.mem_axi_awvalid.value), int(d.mem_axi_wvalid.value)
            arvalid, bready, rready = int(d.mem_axi_arvalid.value), int(d.mem_axi_bready.value), int(d.mem_axi_rready.value)
            hs_aw = awvalid and int(d.mem_axi_awready.value)
            hs_w = wvalid and int(d.mem_axi_wready.value)
            hs_b = self.bvalid and bready
            hs_ar = arvalid and int(d.mem_axi_arready.value)
            hs_r = self.rvalid and rready
            awaddr, wdata, wstrb = int(d.mem_axi_awaddr.value), int(d.mem_axi_wdata.value), int(d.mem_axi_wstrb.value)
            araddr = int(d.mem_axi_araddr.value)
            await RisingEdge(d.clk)  # the handshakes above complete at this edge
            if hs_b:
                self.bvalid = False
                self.w_in_flight = False
            if hs_aw:
                self.aw = awaddr & ~3
            if hs_w:
                if self.w_in_flight:
                    self._error(f"second W beat (data {wdata:#010x}) for one write address")
                self.w_in_flight = True
                self.w = (wdata, wstrb)
            if self.aw is not None and self.w is not None and not self.bvalid:
                data, strb = self.w
                old = self.mem.get(self.aw, 0)
                mask = sum(0xFF << (8 * i) for i in range(4) if strb >> i & 1)
                self.mem[self.aw] = (old & ~mask) | (data & mask)
                self.aw, self.w, self.bvalid = None, None, True
            if hs_r:
                self.rvalid = False
            if hs_ar:
                self.ar = araddr & ~3
            if self.ar is not None and not self.rvalid:
                self.rdata = self.mem.get(self.ar, 0)
                self.ar, self.rvalid = None, True
            self._drive()


def record(name: str, status: str, message: str | None) -> None:
    """One JSON file per test in the run directory: cocotb's results.xml keeps
    only "Test failed with RANDOM_SEED=...", not the assertion text or time."""
    out = Path("failures")
    out.mkdir(exist_ok=True)
    (out / f"{name}.json").write_text(json.dumps(
        {"test": name, "status": status, "message": message, "sim_time_ps": int(get_sim_time("ps"))}) + "\n")


async def run_program(dut, name: str) -> None:  # type: ignore[no-untyped-def]
    try:
        await _run_program(dut, name)
    except AssertionError as exc:
        record(name, "fail", str(exc).splitlines()[0])
        raise
    record(name, "pass", None)


async def _run_program(dut, name: str) -> None:  # type: ignore[no-untyped-def]
    code = rv32.PROGRAMS[name]().assemble()
    expected = rv32.run_reference(code)
    memory = AxiLiteMemory(dut, {4 * i: w for i, w in enumerate(code)})
    for port in ("pcpi_wr", "pcpi_wait", "pcpi_ready", "irq"):
        getattr(dut, port).value = 0
    dut.pcpi_rd.value = 0
    dut.resetn.value = 0
    cocotb.start_soon(Clock(dut.clk, CLOCK_NS, units="ns").start())
    cocotb.start_soon(memory.run())
    await ClockCycles(dut.clk, 5)
    dut.resetn.value = 1
    for _ in range(MAX_CYCLES):
        await RisingEdge(dut.clk)
        if memory.errors:
            break
        if int(dut.trap.value):
            break
    else:
        assert False, f"{name}: no ebreak within {MAX_CYCLES} cycles (core hung or ran away)"
    assert not memory.errors, memory.errors[0]
    mismatches = [
        (addr, expected.get(addr, 0), memory.mem.get(addr, 0))
        for addr in sorted(set(expected) | set(memory.mem))
        if addr >= rv32.RESULTS and expected.get(addr, 0) != memory.mem.get(addr, 0)
    ]
    if mismatches:
        addr, want, got = mismatches[0]
        assert False, (
            f"{name}: {len(mismatches)} result word(s) differ; first at {addr:#06x}: "
            f"expected {want:#010x}, got {got:#010x} (checked at {get_sim_time('ps')} ps)"
        )


@cocotb.test()
async def test_compare(dut):  # type: ignore[no-untyped-def]
    """slt/sltu/slti/sltiu and every conditional branch across the sign boundary."""
    await run_program(dut, "compare")


@cocotb.test()
async def test_memory(dut):  # type: ignore[no-untyped-def]
    """Back-to-back stores and loads through the AXI4-Lite port."""
    await run_program(dut, "memory")
