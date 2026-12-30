"""Standalone Cocotb bench for the RV64 Zba + Zbb + Zbs bit-manipulation unit (`ingrid_spade_bitmanip_dut`).

Cross-checks all 40 RV64 B operations (8 Zba + 24 Zbb + 8 Zbs) against an
independent Python reference across edge cases (0, -1, sign boundaries,
negative upper 32 bits for *.uw, zext.w, shamt=0/31/32/63, rs2>=64 wraparound)
and random vectors.
"""

from __future__ import annotations

import random

import cocotb
from cocotb.triggers import Timer

from sim.ref.reference import BITMANIP_OP, MASK64

MASK32 = 0xFFFF_FFFF


def _s64(x: int) -> int:
    x &= MASK64
    return x - (1 << 64) if (x & (1 << 63)) else x


def _sext32(x: int) -> int:
    x &= MASK32
    return (x | (MASK64 ^ MASK32)) if (x & (1 << 31)) else x


def _sext8(x: int) -> int:
    x &= 0xFF
    return (x | (MASK64 ^ 0xFF)) if (x & 0x80) else x


def _sext16(x: int) -> int:
    x &= 0xFFFF
    return (x | (MASK64 ^ 0xFFFF)) if (x & 0x8000) else x


def _clz(x: int, bits: int) -> int:
    x &= (1 << bits) - 1
    return bits - x.bit_length()


def _ctz(x: int, bits: int) -> int:
    x &= (1 << bits) - 1
    if x == 0:
        return bits
    return (x & -x).bit_length() - 1


def _rol64(a: int, s: int) -> int:
    s &= 63
    a &= MASK64
    return ((a << s) | (a >> (64 - s))) & MASK64 if s else a


def _ror64(a: int, s: int) -> int:
    s &= 63
    a &= MASK64
    return ((a >> s) | (a << (64 - s))) & MASK64 if s else a


def _rol32(a: int, s: int) -> int:
    s &= 31
    a &= MASK32
    r = ((a << s) | (a >> (32 - s))) & MASK32 if s else a
    return _sext32(r)


def _ror32(a: int, s: int) -> int:
    s &= 31
    a &= MASK32
    r = ((a >> s) | (a << (32 - s))) & MASK32 if s else a
    return _sext32(r)


def ref_bitmanip(name: str, a: int, b: int) -> int:
    a &= MASK64
    b &= MASK64
    a_uw = a & MASK32
    idx = b & 63
    if name == "None":
        return 0
    # RV64 Zbb (24 ops)
    if name == "ANDN":
        return a & (~b & MASK64)
    if name == "ORN":
        return (a | (~b & MASK64)) & MASK64
    if name == "XNOR":
        return ~(a ^ b) & MASK64
    if name == "CLZ":
        return _clz(a, 64)
    if name == "CLZW":
        return _clz(a, 32)
    if name == "CTZ":
        return _ctz(a, 64)
    if name == "CTZW":
        return _ctz(a, 32)
    if name == "CPOP":
        return a.bit_count()
    if name == "CPOPW":
        return a_uw.bit_count()
    if name == "MAX":
        return a if _s64(a) >= _s64(b) else b
    if name == "MAXU":
        return a if a >= b else b
    if name == "MIN":
        return a if _s64(a) < _s64(b) else b
    if name == "MINU":
        return a if a < b else b
    if name == "SEXTB":
        return _sext8(a)
    if name == "SEXTH":
        return _sext16(a)
    if name == "ZEXTH":
        return a & 0xFFFF
    if name == "ROL":
        return _rol64(a, b)
    if name == "ROLW":
        return _rol32(a, b)
    if name in ("ROR", "RORI"):
        return _ror64(a, b)
    if name in ("RORW", "RORIW"):
        return _ror32(a, b)
    if name == "ORCB":
        out = 0
        for i in range(8):
            if (a >> (8 * i)) & 0xFF:
                out |= 0xFF << (8 * i)
        return out
    if name == "REV8":
        out = 0
        for i in range(8):
            out |= ((a >> (8 * i)) & 0xFF) << (8 * (7 - i))
        return out
    # RV64 Zba (8 ops)
    if name == "ADDUW":
        return (a_uw + b) & MASK64
    if name == "SH1ADD":
        return (((a << 1) & MASK64) + b) & MASK64
    if name == "SH2ADD":
        return (((a << 2) & MASK64) + b) & MASK64
    if name == "SH3ADD":
        return (((a << 3) & MASK64) + b) & MASK64
    if name == "SH1ADDUW":
        return (((a_uw << 1) & MASK64) + b) & MASK64
    if name == "SH2ADDUW":
        return (((a_uw << 2) & MASK64) + b) & MASK64
    if name == "SH3ADDUW":
        return (((a_uw << 3) & MASK64) + b) & MASK64
    if name == "SLLIUW":
        return (a_uw << idx) & MASK64
    # RV64 Zbs (8 ops)
    if name in ("BCLR", "BCLRI"):
        return a & (~(1 << idx) & MASK64)
    if name in ("BEXT", "BEXTI"):
        return (a >> idx) & 1
    if name in ("BINV", "BINVI"):
        return (a ^ (1 << idx)) & MASK64
    if name in ("BSET", "BSETI"):
        return (a | (1 << idx)) & MASK64
    raise ValueError(name)


EDGES = (
    0,
    1,
    2,
    0x7F,
    0x80,
    0xFF,
    0x7FFF,
    0x8000,
    0xFFFF,
    0x7FFF_FFFF,
    0x8000_0000,
    0xFFFF_FFFF,
    0x1_0000_0000,
    0x7FFF_FFFF_FFFF_FFFF,
    0x8000_0000_0000_0000,
    0xFFFF_FFFF_8000_0000,
    0xFFFF_FFFF_8000_0001,
    0xDEAD_BEEF_FFFF_FFFF,
    0xFFFF_FFFF_FFFF_FFFF,
    0x0100_80FF_00AA_5500,
    0xFEDC_BA98_7654_3210,
)

B_EDGES = (
    0,
    1,
    7,
    31,
    32,
    63,
    64,
    65,
    95,
    96,
    127,
    0x8000_0000_0000_0000,
    0xFFFF_FFFF_FFFF_FFFF,
)


@cocotb.test()
async def all_40_bitmanip_ops_match_reference_on_edges_and_random(dut):
    assert len(BITMANIP_OP) == 41  # None + 24 Zbb + 8 Zba + 8 Zbs
    rng = random.Random(0x2BA2BB2B5)
    for name, op_idx in BITMANIP_OP.items():
        dut.op.value = op_idx
        pairs = [(a, b) for a in EDGES for b in B_EDGES]
        pairs += [(a, rng.getrandbits(64)) for a in EDGES]
        pairs += [(rng.getrandbits(64), rng.getrandbits(64)) for _ in range(120)]
        for a, b in pairs:
            dut.a.value = a
            dut.b.value = b
            await Timer(1, unit="ns")
            got = int(dut.result.value) & MASK64
            exp = ref_bitmanip(name, a, b)
            assert got == exp, f"{name}({a:#018x}, {b:#018x}): got {got:#018x}, exp {exp:#018x}"
