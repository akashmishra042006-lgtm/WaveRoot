"""A small RV32I assembler and reference interpreter for the PicoRV32 benchmark.

The testbench never hard-codes expected results: each program is run on this
interpreter first, and the core must leave the same words in the result area.
Only the instructions the programs use are implemented; anything else raises,
so an unsupported encoding can never pass silently.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

MASK = 0xFFFF_FFFF
RESULTS = 0x2000  # byte address of the result area the testbench compares


def _signed(value: int) -> int:
    value &= MASK
    return value - (1 << 32) if value & 0x8000_0000 else value


def _check_reg(r: int) -> int:
    if not 0 <= r < 32:
        raise ValueError(f"register x{r} does not exist")
    return r


def _imm(value: int, bits: int) -> int:
    lo, hi = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    if not lo <= value <= hi:
        raise ValueError(f"immediate {value} does not fit in {bits} bits")
    return value & ((1 << bits) - 1)


def r_type(funct7: int, rs2: int, rs1: int, funct3: int, rd: int) -> int:
    return (funct7 << 25) | (_check_reg(rs2) << 20) | (_check_reg(rs1) << 15) | (funct3 << 12) | (_check_reg(rd) << 7) | 0x33


def i_type(imm: int, rs1: int, funct3: int, rd: int, opcode: int) -> int:
    return (_imm(imm, 12) << 20) | (_check_reg(rs1) << 15) | (funct3 << 12) | (_check_reg(rd) << 7) | opcode


def s_type(imm: int, rs2: int, rs1: int, funct3: int) -> int:
    i = _imm(imm, 12)
    return ((i >> 5) << 25) | (_check_reg(rs2) << 20) | (_check_reg(rs1) << 15) | (funct3 << 12) | ((i & 0x1F) << 7) | 0x23


def b_type(offset: int, rs2: int, rs1: int, funct3: int) -> int:
    if offset % 2:
        raise ValueError("branch offsets are even")
    i = _imm(offset, 13)
    return (
        (((i >> 12) & 1) << 31) | (((i >> 5) & 0x3F) << 25) | (_check_reg(rs2) << 20) | (_check_reg(rs1) << 15)
        | (funct3 << 12) | (((i >> 1) & 0xF) << 8) | (((i >> 11) & 1) << 7) | 0x63
    )


def u_type(imm20: int, rd: int, opcode: int) -> int:
    return ((imm20 & 0xFFFFF) << 12) | (_check_reg(rd) << 7) | opcode


def j_type(offset: int, rd: int) -> int:
    i = _imm(offset, 21)
    return (
        (((i >> 20) & 1) << 31) | (((i >> 1) & 0x3FF) << 21) | (((i >> 11) & 1) << 20) | (((i >> 12) & 0xFF) << 12)
        | (_check_reg(rd) << 7) | 0x6F
    )


EBREAK = 0x0010_0073

BRANCHES = {"beq": 0, "bne": 1, "blt": 4, "bge": 5, "bltu": 6, "bgeu": 7}


@dataclass
class Program:
    """Builds a word list; branch and jump targets are labels resolved at the end."""

    words: list[int | Callable[[int], int]] = field(default_factory=list)
    labels: dict[str, int] = field(default_factory=dict)

    @property
    def pc(self) -> int:
        return 4 * len(self.words)

    def label(self, name: str) -> None:
        if name in self.labels:
            raise ValueError(f"label {name} defined twice")
        self.labels[name] = self.pc

    def emit(self, word: int) -> None:
        self.words.append(word & MASK)

    def li(self, rd: int, value: int) -> None:
        """Load a 32-bit constant (lui + addi, as an assembler would)."""
        value &= MASK
        lo = _signed(value << 20) >> 20  # sign-extended low 12 bits
        hi = ((value - lo) >> 12) & 0xFFFFF
        if hi:
            self.emit(u_type(hi, rd, 0x37))
            if lo:
                self.emit(i_type(lo, rd, 0, rd, 0x13))
        else:
            self.emit(i_type(lo, 0, 0, rd, 0x13))

    def addi(self, rd: int, rs1: int, imm: int) -> None:
        self.emit(i_type(imm, rs1, 0, rd, 0x13))

    def slti(self, rd: int, rs1: int, imm: int) -> None:
        self.emit(i_type(imm, rs1, 2, rd, 0x13))

    def sltiu(self, rd: int, rs1: int, imm: int) -> None:
        self.emit(i_type(imm, rs1, 3, rd, 0x13))

    def add(self, rd: int, rs1: int, rs2: int) -> None:
        self.emit(r_type(0, rs2, rs1, 0, rd))

    def sub(self, rd: int, rs1: int, rs2: int) -> None:
        self.emit(r_type(0x20, rs2, rs1, 0, rd))

    def xor(self, rd: int, rs1: int, rs2: int) -> None:
        self.emit(r_type(0, rs2, rs1, 4, rd))

    def slt(self, rd: int, rs1: int, rs2: int) -> None:
        self.emit(r_type(0, rs2, rs1, 2, rd))

    def sltu(self, rd: int, rs1: int, rs2: int) -> None:
        self.emit(r_type(0, rs2, rs1, 3, rd))

    def lw(self, rd: int, rs1: int, imm: int) -> None:
        self.emit(i_type(imm, rs1, 2, rd, 0x03))

    def sw(self, rs2: int, rs1: int, imm: int) -> None:
        self.emit(s_type(imm, rs2, rs1, 2))

    def branch(self, op: str, rs1: int, rs2: int, target: str) -> None:
        funct3, here = BRANCHES[op], self.pc
        self.words.append(lambda base: b_type(self.labels[target] - here, rs2, rs1, funct3))

    def jal(self, rd: int, target: str) -> None:
        here = self.pc
        self.words.append(lambda base: j_type(self.labels[target] - here, rd))

    def ebreak(self) -> None:
        self.emit(EBREAK)

    def assemble(self) -> list[int]:
        return [w(0) if callable(w) else w for w in self.words]


class Unsupported(Exception):
    pass


def run_reference(
    code: list[int], *, max_steps: int = 100_000, stores: list[tuple[int, int]] | None = None,
) -> dict[int, int]:
    """Execute ``code`` from address 0 until ebreak; return memory as {byte address: word}.
    When ``stores`` is given, every store at or above RESULTS is appended to it
    as (address, value), in program order."""
    mem = {4 * i: w for i, w in enumerate(code)}
    x = [0] * 32
    pc = 0
    for _ in range(max_steps):
        ins = mem.get(pc)
        if ins is None:
            raise Unsupported(f"fetch from unmapped address {pc:#x}")
        if ins == EBREAK:
            return mem
        op, rd, f3 = ins & 0x7F, (ins >> 7) & 0x1F, (ins >> 12) & 7
        rs1, rs2, f7 = (ins >> 15) & 0x1F, (ins >> 20) & 0x1F, ins >> 25
        a, b = x[rs1], x[rs2]
        imm_i = _signed(ins) >> 20
        nxt = pc + 4
        result: int | None = None
        if op == 0x37:
            result = ins & 0xFFFFF000
        elif op == 0x13:
            if f3 == 0:
                result = a + imm_i
            elif f3 == 2:
                result = int(_signed(a) < imm_i)
            elif f3 == 3:
                result = int(a < (imm_i & MASK))
            else:
                raise Unsupported(f"OP-IMM funct3 {f3}")
        elif op == 0x33:
            if (f3, f7) == (0, 0):
                result = a + b
            elif (f3, f7) == (0, 0x20):
                result = a - b
            elif (f3, f7) == (4, 0):
                result = a ^ b
            elif (f3, f7) == (2, 0):
                result = int(_signed(a) < _signed(b))
            elif (f3, f7) == (3, 0):
                result = int(a < b)
            else:
                raise Unsupported(f"OP funct3 {f3} funct7 {f7}")
        elif op == 0x03 and f3 == 2:
            addr = (a + imm_i) & MASK
            if addr % 4:
                raise Unsupported("misaligned load")
            result = mem.get(addr, 0)
        elif op == 0x23 and f3 == 2:
            addr = (a + ((_signed(ins) >> 25 << 5) | rd)) & MASK
            if addr % 4:
                raise Unsupported("misaligned store")
            mem[addr] = b
            if stores is not None and addr >= RESULTS:
                stores.append((addr, b & MASK))
        elif op == 0x63:
            off = (
                ((ins >> 31) & 1) << 12 | ((ins >> 7) & 1) << 11 | ((ins >> 25) & 0x3F) << 5 | ((ins >> 8) & 0xF) << 1
            )
            off = off - (1 << 13) if off & 0x1000 else off
            taken = {
                0: a == b, 1: a != b, 4: _signed(a) < _signed(b), 5: _signed(a) >= _signed(b), 6: a < b, 7: a >= b,
            }.get(f3)
            if taken is None:
                raise Unsupported(f"branch funct3 {f3}")
            if taken:
                nxt = pc + off
        elif op == 0x6F:
            off = (
                ((ins >> 31) & 1) << 20 | ((ins >> 12) & 0xFF) << 12 | ((ins >> 20) & 1) << 11 | ((ins >> 21) & 0x3FF) << 1
            )
            off = off - (1 << 21) if off & 0x10_0000 else off
            result, nxt = pc + 4, pc + off
        else:
            raise Unsupported(f"opcode {op:#x} at {pc:#x}")
        if result is not None and rd:
            x[rd] = result & MASK
        pc = nxt & MASK
    raise Unsupported(f"no ebreak within {max_steps} instructions")


# -- the benchmark programs ---------------------------------------------------

# Operands chosen around the signed/unsigned boundary, where signed and unsigned
# comparisons disagree, plus ordinary values where they agree.
OPERANDS = (0, 1, 5, -5, -1, 0x7FFF_FFFF, 0x8000_0000)


def compare_program() -> Program:
    """slt/sltu/slti/sltiu and every conditional branch on each operand pair;
    one result word per check, in order, from RESULTS."""
    p = Program()
    p.li(10, RESULTS)  # x10: result pointer
    n = 0
    for i, a in enumerate(OPERANDS):
        for j, b in enumerate(OPERANDS):
            p.li(1, a)
            p.li(2, b)
            p.slt(3, 1, 2)
            p.sw(3, 10, 0)
            p.sltu(3, 1, 2)
            p.sw(3, 10, 4)
            p.addi(10, 10, 8)
            for op in BRANCHES:
                p.addi(3, 0, 1)           # assume taken
                p.branch(op, 1, 2, f"t{n}")
                p.addi(3, 0, 0)           # not taken
                p.label(f"t{n}")
                p.sw(3, 10, 0)
                p.addi(10, 10, 4)
                n += 1
        p.slti(3, 1, -1)
        p.sw(3, 10, 0)
        p.sltiu(3, 1, -1)
        p.sw(3, 10, 4)
        p.addi(10, 10, 8)
    p.ebreak()
    return p


def memory_program() -> Program:
    """Back-to-back stores and loads through the AXI port, folded into a checksum."""
    p = Program()
    p.li(10, RESULTS)
    p.li(11, RESULTS + 0x400)  # scratch area
    p.addi(12, 0, 0)          # checksum
    for k in range(16):
        p.li(1, (0x1234_5678 * (k + 1)) & MASK)
        p.sw(1, 11, 4 * k)
    for k in range(16):
        p.lw(2, 11, 4 * k)
        p.xor(12, 12, 2)
        p.add(12, 12, 2)
        p.sw(12, 10, 4 * k)
    p.ebreak()
    return p


PROGRAMS = {"compare": compare_program, "memory": memory_program}
