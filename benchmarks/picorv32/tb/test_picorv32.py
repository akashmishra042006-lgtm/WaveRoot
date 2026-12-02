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
from cocotb import simulator

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rv32  # noqa: E402

CLOCK_NS = 10
MAX_CYCLES = int(os.environ.get("PICORV32_MAX_CYCLES", "200000"))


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


class AxiLiteMemory:
    """Word-addressed AXI4-Lite slave. Outputs change only at falling edges;
    handshakes are decided from values sampled at the falling edge before it."""

    def __init__(self, dut, words: dict[int, int], expected_stores: list[tuple[int, int]]) -> None:  # type: ignore[no-untyped-def]
        self.dut = dut
        self.mem = dict(words)
        self.errors: list[str] = []
        self.failure_edge_ps: int | None = None
        self._handshake_edge_ps: int | None = None
        # Every write into the checked area is compared, in order, with the
        # reference model's stores, so a wrong value fails at the cycle it is
        # written rather than when the program ends.
        self.expected_stores = list(expected_stores)
        self.stores_seen = 0
        self.aw: int | None = None          # accepted write address, waiting for data
        self.w: tuple[int, int] | None = None
        self.w_in_flight = False             # a W beat was accepted for the current write
        self.bvalid = False
        self.ar: int | None = None
        self.rvalid = False
        self.rdata = 0

    def _edge_ps(self) -> int:
        """The recorded rising edge where the pending handshake completed."""
        assert self._handshake_edge_ps is not None
        return self._handshake_edge_ps

    def _remember_failure(self) -> None:
        if self.failure_edge_ps is None:
            self.failure_edge_ps = self._edge_ps()

    def _error(self, message: str) -> None:
        text = f"AXI protocol error at the clock edge at {self._edge_ps()} ps: {message}"
        self.dut._log.error(text)
        self.errors.append(text)
        self._remember_failure()

    def _drive(self) -> None:
        d = self.dut
        d.mem_axi_awready.value = int(self.aw is None and not self.bvalid)
        d.mem_axi_wready.value = 1           # always ready: an extra beat is visible, not hidden
        d.mem_axi_bvalid.value = int(self.bvalid)
        d.mem_axi_arready.value = int(self.ar is None and not self.rvalid)
        d.mem_axi_rvalid.value = int(self.rvalid)
        d.mem_axi_rdata.value = self.rdata

    def _check_store(self, addr: int, value: int) -> None:
        if addr < rv32.RESULTS:
            return
        k = self.stores_seen
        self.stores_seen += 1
        if k >= len(self.expected_stores):
            self._fail(f"store #{k} to {addr:#06x} ({value:#010x}) after the program's last expected store")
            return
        want_addr, want = self.expected_stores[k]
        if (addr, value) != (want_addr, want):
            self._fail(f"store #{k}: expected {want:#010x} to {want_addr:#06x}, got {value:#010x} to {addr:#06x}")

    def _fail(self, message: str) -> None:
        text = f"wrong store at the clock edge at {self._edge_ps()} ps: {message}"
        self.dut._log.error(text)
        self.errors.append(text)
        self._remember_failure()

    async def run(self) -> None:
        """All writes happen at falling edges, away from the rising edges
        where the core samples: a trace then never shows an input changing at a
        clock edge's own timestamp, whose order relative to the edge a trace
        cannot record (spec 3: no ordering is inferred from record order)."""
        d = self.dut
        pending: tuple[int, ...] | None = None
        self._drive()
        while True:
            await FallingEdge(d.clk)
            if pending is not None:
                self._apply(*pending)  # completed at the recorded preceding rising edge
            self._drive()  # seen by the core at the next rising edge
            # The core's outputs change only after rising edges and none depends
            # combinationally on this memory's outputs, so what is read now is
            # what the next rising edge samples; readiness never depends on valid.
            awvalid, wvalid = int(d.mem_axi_awvalid.value), int(d.mem_axi_wvalid.value)
            arvalid, bready, rready = int(d.mem_axi_arvalid.value), int(d.mem_axi_bready.value), int(d.mem_axi_rready.value)
            pending = (
                int(awvalid and self.aw is None and not self.bvalid),
                int(wvalid),  # wready is always 1
                int(self.bvalid and bready),
                int(arvalid and self.ar is None and not self.rvalid),
                int(self.rvalid and rready),
                int(d.mem_axi_awaddr.value), int(d.mem_axi_wdata.value), int(d.mem_axi_wstrb.value),
                int(d.mem_axi_araddr.value),
            )
            await RisingEdge(d.clk)
            self._handshake_edge_ps = time_ps()

    def _apply(self, hs_aw: int, hs_w: int, hs_b: int, hs_ar: int, hs_r: int,
               awaddr: int, wdata: int, wstrb: int, araddr: int) -> None:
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
            self._check_store(self.aw, self.mem[self.aw])
            self.aw, self.w, self.bvalid = None, None, True
        if hs_r:
            self.rvalid = False
        if hs_ar:
            self.ar = araddr & ~3
        if self.ar is not None and not self.rvalid:
            self.rdata = self.mem.get(self.ar, 0)
            self.ar, self.rvalid = None, True

def record(name: str, status: str, message: str | None, failure_edge_ps: int | None = None) -> None:
    """One JSON file per test in the run directory: cocotb's results.xml keeps
    only "Test failed with RANDOM_SEED=...", not the assertion text or time."""
    out = Path("failures")
    out.mkdir(exist_ok=True)
    (out / f"{name}.json").write_text(json.dumps(
        {"test": name, "status": status, "message": message, "sim_time_ps": time_ps(),
         "failure_edge_ps": failure_edge_ps}) + "\n")


class MonitoredFailure(AssertionError):
    """An assertion raised after the monitor recorded an offending bus edge."""

    def __init__(self, message: str, edge_ps: int | None) -> None:
        super().__init__(message)
        self.edge_ps = edge_ps


async def run_program(dut, name: str) -> None:  # type: ignore[no-untyped-def]
    try:
        await _run_program(dut, name)
    except AssertionError as exc:
        record(name, "fail", str(exc).splitlines()[0],
               exc.edge_ps if isinstance(exc, MonitoredFailure) else None)
        raise
    record(name, "pass", None)


async def _run_program(dut, name: str) -> None:  # type: ignore[no-untyped-def]
    code = rv32.PROGRAMS[name]().assemble()
    stores: list[tuple[int, int]] = []
    expected = rv32.run_reference(code, stores=stores)
    memory = AxiLiteMemory(dut, {4 * i: w for i, w in enumerate(code)}, stores)
    for port in ("pcpi_wr", "pcpi_wait", "pcpi_ready", "irq"):
        getattr(dut, port).value = 0
    dut.pcpi_rd.value = 0
    dut.resetn.value = 0
    cocotb.start_soon(Clock(dut.clk, CLOCK_NS, units="ns").start())
    cocotb.start_soon(memory.run())
    await ClockCycles(dut.clk, 5)
    await FallingEdge(dut.clk)  # release reset away from a rising edge
    dut.resetn.value = 1
    for _ in range(MAX_CYCLES):
        await RisingEdge(dut.clk)
        if memory.errors:
            break
        if int(dut.trap.value):
            break
    else:
        assert False, f"{name}: no ebreak within {MAX_CYCLES} cycles (core hung or ran away)"
    if memory.errors:
        raise MonitoredFailure(memory.errors[0], memory.failure_edge_ps)
    assert memory.stores_seen == len(stores), (
        f"{name}: {memory.stores_seen} stores into the result area, expected {len(stores)}"
    )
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
