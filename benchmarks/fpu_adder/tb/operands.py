"""Operands and the reference model for the double-precision adder benchmark.

Pure Python, no cocotb: the testbench imports it, and the unit tests check it
without a simulator.

Reference model: Python's ``float`` addition, which is IEEE 754 binary64 with
round-to-nearest, ties to even, and gradual underflow. Results are compared bit
for bit, with one documented exception: when the reference result is NaN, any
NaN is accepted ("is NaN"), because NaN payloads and signs are not specified by
IEEE 754 for addition and the unit returns its own NaN pattern.

The operand distribution is fixed here before the #88 selection runs and is
never changed after seeing results (docs/second_design_scouting.md, "Operand
distribution"):

- ``RANDOM_OPS`` seeded random operations, ``RANDOM_SEED``. Both operands are
  normal numbers with uniform signs and mantissas. The exponent gap
  |exp_a - exp_b| is uniform in 0..``MAX_RANDOM_GAP`` (64). ``a_m``/``b_m`` are
  56 bits wide, so beyond 56 shifts only the sticky bit changes; 0..64 covers
  every shift that matters while keeping ``align`` short.
- One operation in ``NEAR_CANCEL_EVERY`` (every 4th) is a near cancellation
  instead: opposite signs, an exponent gap of 0 or 1, and mantissas that differ
  only in their low bits. This drives the long ``normalise_1`` loop.
- Extreme gaps, infinities, NaNs, zeros and subnormals are ``DIRECTED`` cases
  only, few and named.
"""

from __future__ import annotations

import math
import random
import struct
from dataclasses import dataclass

RANDOM_SEED = 20261210
RANDOM_OPS = 400
MAX_RANDOM_GAP = 64
NEAR_CANCEL_EVERY = 4

EXP_MASK = 0x7FF
FRAC_MASK = (1 << 52) - 1


def to_bits(x: float) -> int:
    return int(struct.unpack("<Q", struct.pack("<d", x))[0])


def from_bits(bits: int) -> float:
    return float(struct.unpack("<d", struct.pack("<Q", bits))[0])


def make(sign: int, exp: int, frac: int) -> int:
    """A binary64 bit pattern from its fields (exp is the biased exponent)."""
    assert sign in (0, 1) and 0 <= exp <= EXP_MASK and 0 <= frac <= FRAC_MASK
    return (sign << 63) | (exp << 52) | frac


def exponent(bits: int) -> int:
    return (bits >> 52) & EXP_MASK


def is_nan(bits: int) -> bool:
    return exponent(bits) == EXP_MASK and bits & FRAC_MASK != 0


def reference(a: int, b: int) -> int:
    """The expected result bits of a + b."""
    return to_bits(from_bits(a) + from_bits(b))


def matches(expected: int, got: int) -> bool:
    """Bit for bit, except that any NaN matches an expected NaN."""
    if is_nan(expected):
        return is_nan(got)
    return expected == got


def describe(bits: int) -> str:
    x = from_bits(bits)
    text = "nan" if math.isnan(x) else repr(x)
    return f"{bits:#018x} ({text})"


@dataclass(frozen=True)
class Op:
    name: str
    a: int
    b: int

    @property
    def expected(self) -> int:
        return reference(self.a, self.b)


POS_ZERO = make(0, 0, 0)
NEG_ZERO = make(1, 0, 0)
ONE = to_bits(1.0)
POS_INF = make(0, EXP_MASK, 0)
NEG_INF = make(1, EXP_MASK, 0)
QNAN = make(0, EXP_MASK, 1 << 51)
MIN_SUB = make(0, 0, 1)
MAX_SUB = make(0, 0, FRAC_MASK)
MIN_NORMAL = make(0, 1, 0)
MAX_FINITE = make(0, 2046, FRAC_MASK)


def _neg(bits: int) -> int:
    return bits ^ (1 << 63)


DIRECTED: tuple[Op, ...] = (
    # zeros and exact cancellation
    Op("pos_zero_plus_pos_zero", POS_ZERO, POS_ZERO),
    Op("neg_zero_plus_neg_zero", NEG_ZERO, NEG_ZERO),
    Op("pos_zero_plus_neg_zero", POS_ZERO, NEG_ZERO),
    Op("zero_plus_one", POS_ZERO, ONE),
    Op("one_plus_neg_zero", ONE, NEG_ZERO),
    Op("one_minus_one", ONE, _neg(ONE)),
    Op("neg_three_plus_three", to_bits(-3.0), to_bits(3.0)),
    # infinities and NaN
    Op("inf_plus_one", POS_INF, ONE),
    Op("one_plus_neg_inf", ONE, NEG_INF),
    Op("inf_plus_inf", POS_INF, POS_INF),
    Op("inf_minus_inf", POS_INF, NEG_INF),
    Op("neg_inf_plus_inf", NEG_INF, POS_INF),
    Op("nan_plus_one", QNAN, ONE),
    Op("one_plus_nan", ONE, QNAN),
    Op("nan_plus_inf", QNAN, POS_INF),
    # subnormals
    Op("min_sub_plus_min_sub", MIN_SUB, MIN_SUB),
    Op("max_sub_plus_min_sub_becomes_normal", MAX_SUB, MIN_SUB),
    Op("min_normal_minus_min_sub_becomes_sub", MIN_NORMAL, _neg(MIN_SUB)),
    Op("sub_plus_neg_sub_cancels", MAX_SUB, _neg(MAX_SUB)),
    Op("small_normal_plus_sub", make(0, 3, 12345), make(1, 0, 1 << 40)),
    # rounding: ties to even, sticky, carry out of the mantissa
    Op("tie_rounds_down_to_even", ONE, to_bits(2.0 ** -53)),
    Op("tie_rounds_up_to_even", to_bits(1.0 + 2.0 ** -52), to_bits(2.0 ** -53)),
    Op("sticky_breaks_tie_up", ONE, to_bits(2.0 ** -53 + 2.0 ** -105)),
    Op("below_half_rounds_down", ONE, to_bits(2.0 ** -54)),
    Op("round_carries_into_exponent", make(0, 1023, FRAC_MASK), to_bits(2.0 ** -53)),
    Op("subtract_borrows_across_exponent", to_bits(2.0), to_bits(-(2.0 ** -53))),
    # overflow
    Op("max_plus_max_overflows", MAX_FINITE, MAX_FINITE),
    Op("max_plus_half_ulp_ties_to_inf", MAX_FINITE, make(0, 2046 - 53, 0)),
    Op("neg_max_plus_neg_max_overflows", _neg(MAX_FINITE), _neg(MAX_FINITE)),
    # extreme exponent gaps (long align; directed only)
    Op("gap_1022_one_plus_min_sub", ONE, MIN_SUB),
    Op("gap_1023_max_plus_one", MAX_FINITE, ONE),
    Op("gap_2045_max_plus_min_sub", MAX_FINITE, MIN_SUB),
    Op("gap_2045_min_sub_plus_neg_max", MIN_SUB, _neg(MAX_FINITE)),
)


def _gap_pair(rng: random.Random, gap: int) -> tuple[int, int]:
    """Two normal biased exponents exactly ``gap`` apart, in either order."""
    while True:
        ea = rng.randint(1, 2046)
        eb = ea + gap if rng.random() < 0.5 else ea - gap
        if 1 <= eb <= 2046:
            return ea, eb


def random_ops(seed: int = RANDOM_SEED, count: int = RANDOM_OPS) -> list[Op]:
    rng = random.Random(seed)
    ops: list[Op] = []
    for i in range(count):
        if i % NEAR_CANCEL_EVERY == NEAR_CANCEL_EVERY - 1:
            ea, eb = _gap_pair(rng, rng.randint(0, 1))
            frac = rng.getrandbits(52)
            other = frac ^ rng.getrandbits(rng.randint(1, 12))
            sign = rng.getrandbits(1)
            ops.append(Op(f"random_{i}_near_cancel", make(sign, ea, frac), make(1 - sign, eb, other)))
        else:
            ea, eb = _gap_pair(rng, rng.randint(0, MAX_RANDOM_GAP))
            ops.append(Op(f"random_{i}", make(rng.getrandbits(1), ea, rng.getrandbits(52)),
                          make(rng.getrandbits(1), eb, rng.getrandbits(52))))
    return ops
