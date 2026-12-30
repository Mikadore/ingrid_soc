"""Exhaustive Cocotb bench for the Spade RV64C (Zca + Zcb + Zcmop) decompressor (`ingrid_spade_decompress_dut`).

Verifies all 65,536 16-bit encodings against an independent Python RV64C
(Zca + Zcb v1.0 + Zcmop v1.0) specification oracle (including all 12 RV64 Zcb
instructions, spec HINT / C.MOP.n -> NOP, Reserved & F/D -> Illegal with
zero-extended raw16, and 32-bit passthrough with length_bytes=4).
"""

from __future__ import annotations

import cocotb
from cocotb.triggers import Timer

NOP = 0x00000013
ILLEGAL = 0x00000000


def _enc_r(f7: int, rs2: int, rs1: int, f3: int, rd: int, op: int) -> int:
    return ((f7 & 0x7F) << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | ((f3 & 7) << 12) | ((rd & 0x1F) << 7) | (op & 0x7F)


def _enc_i(imm: int, rs1: int, f3: int, rd: int, op: int) -> int:
    return ((imm & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | ((f3 & 7) << 12) | ((rd & 0x1F) << 7) | (op & 0x7F)


def _enc_s(imm: int, rs2: int, rs1: int, f3: int, op: int) -> int:
    imm &= 0xFFF
    return ((imm >> 5) << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | ((f3 & 7) << 12) | ((imm & 0x1F) << 7) | (op & 0x7F)


def _enc_b(imm: int, rs2: int, rs1: int, f3: int, op: int) -> int:
    imm &= 0x1FFF
    return (
        (((imm >> 12) & 1) << 31)
        | (((imm >> 5) & 0x3F) << 25)
        | ((rs2 & 0x1F) << 20)
        | ((rs1 & 0x1F) << 15)
        | ((f3 & 7) << 12)
        | (((imm >> 1) & 0xF) << 8)
        | (((imm >> 11) & 1) << 7)
        | (op & 0x7F)
    )


def _enc_u(imm20: int, rd: int, op: int) -> int:
    return ((imm20 & 0xFFFFF) << 12) | ((rd & 0x1F) << 7) | (op & 0x7F)


def _enc_j(imm: int, rd: int, op: int) -> int:
    imm &= 0x1FFFFF
    return (
        (((imm >> 20) & 1) << 31)
        | (((imm >> 1) & 0x3FF) << 21)
        | (((imm >> 11) & 1) << 20)
        | (((imm >> 12) & 0xFF) << 12)
        | ((rd & 0x1F) << 7)
        | (op & 0x7F)
    )


def _sext(val: int, bits: int) -> int:
    val &= (1 << bits) - 1
    return val - (1 << bits) if (val & (1 << (bits - 1))) else val


def ref_decompress_rv64c(h: int) -> int:
    """Independent RV64C (Zca + Zcb integer only) reference decompressor."""
    h &= 0xFFFF
    quad = h & 3
    f3 = (h >> 13) & 7
    rd = (h >> 7) & 0x1F
    rs1 = rd
    rs2 = (h >> 2) & 0x1F
    rdp = 8 + ((h >> 2) & 7)
    rs1p = 8 + ((h >> 7) & 7)
    rs2p = rdp
    b = lambda i: (h >> i) & 1

    imm6 = (b(12) << 5) | ((h >> 2) & 0x1F)
    simm6 = _sext(imm6, 6)

    if quad == 0b00:
        if f3 == 0b000:
            nzuimm = (
                (((h >> 7) & 0xF) << 6)
                | (((h >> 11) & 3) << 4)
                | (b(5) << 3)
                | (b(6) << 2)
            )
            return ILLEGAL if nzuimm == 0 else _enc_i(nzuimm, 2, 0, rdp, 0x13)
        if f3 == 0b010:
            uimm = (b(5) << 6) | (((h >> 10) & 7) << 3) | (b(6) << 2)
            return _enc_i(uimm, rs1p, 2, rdp, 0x03)
        if f3 == 0b011:
            uimm = (((h >> 5) & 3) << 6) | (((h >> 10) & 7) << 3)
            return _enc_i(uimm, rs1p, 3, rdp, 0x03)
        if f3 == 0b100:
            sub = (h >> 10) & 7
            uimm_b = (b(5) << 1) | b(6)
            uimm_h = b(5) << 1
            if sub == 0b000:
                return _enc_i(uimm_b, rs1p, 0b100, rdp, 0x03)  # c.lbu -> lbu
            if sub == 0b001:
                return _enc_i(uimm_h, rs1p, 0b001 if b(6) else 0b101, rdp, 0x03)  # c.lh / c.lhu
            if sub == 0b010:
                return _enc_s(uimm_b, rs2p, rs1p, 0b000, 0x23)  # c.sb -> sb
            if sub == 0b011:
                return ILLEGAL if b(6) else _enc_s(uimm_h, rs2p, rs1p, 0b001, 0x23)  # c.sh / reserved
            return ILLEGAL
        if f3 == 0b110:
            uimm = (b(5) << 6) | (((h >> 10) & 7) << 3) | (b(6) << 2)
            return _enc_s(uimm, rs2p, rs1p, 2, 0x23)
        if f3 == 0b111:
            uimm = (((h >> 5) & 3) << 6) | (((h >> 10) & 7) << 3)
            return _enc_s(uimm, rs2p, rs1p, 3, 0x23)
        return ILLEGAL

    if quad == 0b01:
        if f3 == 0b000:
            return NOP if (rd == 0 or imm6 == 0) else _enc_i(simm6, rd, 0, rd, 0x13)
        if f3 == 0b001:
            return ILLEGAL if rd == 0 else _enc_i(simm6, rd, 0, rd, 0x1B)
        if f3 == 0b010:
            return NOP if rd == 0 else _enc_i(simm6, 0, 0, rd, 0x13)
        if f3 == 0b011:
            if rd == 2:
                nz = (
                    (b(12) << 9)
                    | (((h >> 3) & 3) << 7)
                    | (b(5) << 6)
                    | (b(2) << 5)
                    | (b(6) << 4)
                )
                return ILLEGAL if nz == 0 else _enc_i(_sext(nz, 10), 2, 0, 2, 0x13)
            if imm6 == 0:
                # Zcmop v1.0: C.MOP.{1,3,5,7,9,11,13,15} (odd rd in 1..15) -> NOP.
                if (rd & 0x11) == 0x01:
                    return NOP
                return ILLEGAL
            if rd == 0:
                return NOP
            return _enc_u(simm6 & 0xFFFFF, rd, 0x37)
        if f3 == 0b100:
            f2 = (h >> 10) & 3
            if f2 == 0b00:
                return NOP if imm6 == 0 else _enc_i(imm6, rs1p, 5, rs1p, 0x13)
            if f2 == 0b01:
                return NOP if imm6 == 0 else _enc_i(0x400 | imm6, rs1p, 5, rs1p, 0x13)
            if f2 == 0b10:
                return _enc_i(simm6, rs1p, 7, rs1p, 0x13)
            sub = (h >> 5) & 3
            if b(12) == 0:
                return {
                    0: _enc_r(0x20, rs2p, rs1p, 0, rs1p, 0x33),
                    1: _enc_r(0x00, rs2p, rs1p, 4, rs1p, 0x33),
                    2: _enc_r(0x00, rs2p, rs1p, 6, rs1p, 0x33),
                    3: _enc_r(0x00, rs2p, rs1p, 7, rs1p, 0x33),
                }[sub]
            if sub == 0:
                return _enc_r(0x20, rs2p, rs1p, 0, rs1p, 0x3B)
            if sub == 1:
                return _enc_r(0x00, rs2p, rs1p, 0, rs1p, 0x3B)
            if sub == 2:
                return _enc_r(0x01, rs2p, rs1p, 0, rs1p, 0x33)  # c.mul -> mul
            # sub == 3: Zcb unary extend / not on rd' (= rs1')
            sub3 = (h >> 2) & 7
            if sub3 == 0b000:
                return _enc_i(0x0FF, rs1p, 0b111, rs1p, 0x13)  # c.zext.b -> andi rd', rd', 255
            if sub3 == 0b001:
                return _enc_i(0x604, rs1p, 0b001, rs1p, 0x13)  # c.sext.b -> sext.b
            if sub3 == 0b010:
                return _enc_r(0x04, 0, rs1p, 0b100, rs1p, 0x3B)  # c.zext.h -> zext.h (RV64 OP-32)
            if sub3 == 0b011:
                return _enc_i(0x605, rs1p, 0b001, rs1p, 0x13)  # c.sext.h -> sext.h
            if sub3 == 0b100:
                return _enc_r(0x04, 0, rs1p, 0b000, rs1p, 0x3B)  # c.zext.w -> add.uw rd', rd', x0
            if sub3 == 0b101:
                return _enc_i(0xFFF, rs1p, 0b100, rs1p, 0x13)  # c.not -> xori rd', rd', -1
            return ILLEGAL
        if f3 == 0b101:
            off = (
                (b(12) << 11) | (b(8) << 10) | (b(10) << 9) | (b(9) << 8)
                | (b(6) << 7) | (b(7) << 6) | (b(2) << 5) | (b(11) << 4)
                | (b(5) << 3) | (b(4) << 2) | (b(3) << 1)
            )
            return _enc_j(_sext(off, 12), 0, 0x6F)
        if f3 in (0b110, 0b111):
            off = (
                (b(12) << 8) | (b(6) << 7) | (b(5) << 6) | (b(2) << 5)
                | (b(11) << 4) | (b(10) << 3) | (b(4) << 2) | (b(3) << 1)
            )
            return _enc_b(_sext(off, 9), 0, rs1p, 0 if f3 == 0b110 else 1, 0x63)
        return ILLEGAL

    if quad == 0b10:
        if f3 == 0b000:
            return NOP if (rd == 0 or imm6 == 0) else _enc_i(imm6, rd, 1, rd, 0x13)
        if f3 == 0b010:
            if rd == 0:
                return ILLEGAL
            uimm = (((h >> 2) & 3) << 6) | (b(12) << 5) | (((h >> 4) & 7) << 2)
            return _enc_i(uimm, 2, 2, rd, 0x03)
        if f3 == 0b011:
            if rd == 0:
                return ILLEGAL
            uimm = (((h >> 2) & 7) << 6) | (b(12) << 5) | (((h >> 5) & 3) << 3)
            return _enc_i(uimm, 2, 3, rd, 0x03)
        if f3 == 0b100:
            if b(12) == 0:
                if rs2 == 0:
                    return ILLEGAL if rs1 == 0 else _enc_i(0, rs1, 0, 0, 0x67)
                return NOP if rd == 0 else _enc_r(0, rs2, 0, 0, rd, 0x33)
            if rs2 == 0:
                return 0x00100073 if rs1 == 0 else _enc_i(0, rs1, 0, 1, 0x67)
            return NOP if rd == 0 else _enc_r(0, rs2, rd, 0, rd, 0x33)
        if f3 == 0b110:
            uimm = (((h >> 7) & 3) << 6) | (((h >> 9) & 0xF) << 2)
            return _enc_s(uimm, rs2, 2, 2, 0x23)
        if f3 == 0b111:
            uimm = (((h >> 7) & 7) << 6) | (((h >> 10) & 7) << 3)
            return _enc_s(uimm, rs2, 2, 3, 0x23)
        return ILLEGAL

    return ILLEGAL


@cocotb.test()
async def exhaustive_all_65536_halfwords_match_spec(dut):
    """Test every 16-bit pattern 0x0000..0xFFFF with non-zero upper noise bits."""
    dut.fetch_fault_in.value = 0
    for h in range(0x10000):
        # Place non-zero upper halfword noise to prove 16-bit raw_instruction
        # NEVER leaks the following halfword into mtval/stval!
        noisy = 0xCAFE0000 | h
        dut.raw_in.value = noisy
        await Timer(1, unit="ns")
        got_raw = int(dut.raw_instruction.value)
        got_canon = int(dut.canonical_instruction.value)
        got_len = int(dut.length_bytes.value)
        got_fault = int(dut.fetch_fault.value)
        assert got_fault == 0
        if (h & 3) == 3:
            assert got_len == 4, f"{h:#06x}: expected len 4, got {got_len}"
            assert got_raw == noisy
            assert got_canon == noisy
        else:
            exp_canon = ref_decompress_rv64c(h)
            assert got_len == 2, f"{h:#06x}: expected len 2, got {got_len}"
            assert got_raw == h, f"{h:#06x}: raw leaked upper bits: {got_raw:#010x}"
            assert got_canon == exp_canon, (
                f"RV64C mismatch for {h:#06x}: got {got_canon:#010x}, exp {exp_canon:#010x}"
            )


@cocotb.test()
async def fetch_fault_propagates_cleanly(dut):
    dut.fetch_fault_in.value = 1
    dut.raw_in.value = 0x12340001
    await Timer(1, unit="ns")
    assert int(dut.fetch_fault.value) == 1
    assert int(dut.raw_instruction.value) == 0
    assert int(dut.canonical_instruction.value) == 0
    assert int(dut.length_bytes.value) == 2

    dut.raw_in.value = 0x12340013
    await Timer(1, unit="ns")
    assert int(dut.fetch_fault.value) == 1
    assert int(dut.length_bytes.value) == 4


@cocotb.test()
async def zihintntl_compressed_hints_and_cebreak_cjalr_exact(dut):
    """Explicitly verify Zihintntl c.ntl.{p1,pall,s1,all} -> NOP, C.EBREAK -> EBREAK, C.JALR -> JALR."""
    dut.fetch_fault_in.value = 0
    for name, half in (
        ("c.ntl.p1", 0x900A),
        ("c.ntl.pall", 0x900E),
        ("c.ntl.s1", 0x9012),
        ("c.ntl.all", 0x9016),
    ):
        dut.raw_in.value = 0xBEEF0000 | half
        await Timer(1, unit="ns")
        assert int(dut.raw_instruction.value) == half, name
        assert int(dut.canonical_instruction.value) == NOP, name
        assert int(dut.length_bytes.value) == 2, name
        assert int(dut.fetch_fault.value) == 0, name

    # C.EBREAK (0x9002) must remain EBREAK (0x00100073).
    dut.raw_in.value = 0xCAFE9002
    await Timer(1, unit="ns")
    assert int(dut.raw_instruction.value) == 0x9002
    assert int(dut.canonical_instruction.value) == 0x00100073
    assert int(dut.length_bytes.value) == 2

    # C.JALR (bit12=1, rd!=0, rs2=0) must remain JALR x1, 0(rs1).
    for rs1 in (1, 2, 10, 31):
        half = (0b100 << 13) | (1 << 12) | (rs1 << 7) | 0b10
        dut.raw_in.value = 0xDEAD0000 | half
        await Timer(1, unit="ns")
        assert int(dut.raw_instruction.value) == half
        assert int(dut.canonical_instruction.value) == _enc_i(0, rs1, 0, 1, 0x67)
        assert int(dut.length_bytes.value) == 2


@cocotb.test()
async def zcb_directed_canonical_expansions_and_reserved(dut):
    """Explicit canonical 32-bit expansion anchors for all 12 RV64 Zcb instructions & reserved encodings."""
    dut.fetch_fault_in.value = 0
    # Register encoding reminders: x8=0, x9=1, x10=2, x11=3, x12=4, x15=7.
    anchors = [
        # (name, raw16, expected_canonical32)
        ("c.lbu x9, 0(x8)",  0x8004, _enc_i(0, 8, 4, 9, 0x03)),
        ("c.lbu x9, 1(x8)",  0x8044, _enc_i(1, 8, 4, 9, 0x03)),
        ("c.lbu x9, 2(x8)",  0x8024, _enc_i(2, 8, 4, 9, 0x03)),
        ("c.lbu x9, 3(x8)",  0x8064, _enc_i(3, 8, 4, 9, 0x03)),
        ("c.lhu x10, 0(x9)", 0x8488, _enc_i(0, 9, 5, 10, 0x03)),
        ("c.lhu x10, 2(x9)", 0x84A8, _enc_i(2, 9, 5, 10, 0x03)),
        ("c.lh  x10, 0(x9)", 0x84C8, _enc_i(0, 9, 1, 10, 0x03)),
        ("c.lh  x10, 2(x9)", 0x84E8, _enc_i(2, 9, 1, 10, 0x03)),
        ("c.sb  x11, 3(x10)", 0x896C, _enc_s(3, 11, 10, 0, 0x23)),
        ("c.sh  x11, 0(x10)", 0x8D0C, _enc_s(0, 11, 10, 1, 0x23)),
        ("c.sh  x11, 2(x10)", 0x8D2C, _enc_s(2, 11, 10, 1, 0x23)),
        ("c.mul x12, x15",    0x9E5D, _enc_r(0x01, 15, 12, 0, 12, 0x33)),
        ("c.zext.b x8",       0x9C61, _enc_i(0x0FF, 8, 7, 8, 0x13)),
        ("c.sext.b x9",       0x9CE5, _enc_i(0x604, 9, 1, 9, 0x13)),
        ("c.zext.h x10",      0x9D69, _enc_r(0x04, 0, 10, 4, 10, 0x3B)),
        ("c.sext.h x11",      0x9DED, _enc_i(0x605, 11, 1, 11, 0x13)),
        ("c.zext.w x12",      0x9E71, _enc_r(0x04, 0, 12, 0, 12, 0x3B)),
        ("c.not    x15",      0x9FF5, _enc_i(0xFFF, 15, 4, 15, 0x13)),
        # Reserved encodings in Zcb space MUST map to ILLEGAL (0x00000000):
        ("reserved c.sh b6=1",       0x8C40, ILLEGAL),
        ("reserved Q0 f3=4 sub=4",   0x9000, ILLEGAL),
        ("reserved Q0 f3=4 sub=5",   0x9400, ILLEGAL),
        ("reserved Q0 f3=4 sub=6",   0x9800, ILLEGAL),
        ("reserved Q0 f3=4 sub=7",   0x9C00, ILLEGAL),
        ("reserved Q1 unary sub3=6", 0x9C79, ILLEGAL),
        ("reserved Q1 unary sub3=7", 0x9C7D, ILLEGAL),
    ]
    for name, raw16, want in anchors:
        dut.raw_in.value = 0xDEAD0000 | raw16
        await Timer(1, unit="ns")
        got = int(dut.canonical_instruction.value)
        assert int(dut.length_bytes.value) == 2
        assert int(dut.raw_instruction.value) == raw16
        assert got == want, f"{name} ({raw16:#06x}): got {got:#010x}, expected {want:#010x}"


@cocotb.test()
async def zcmop_exact_eight_and_reserved_neighbors(dut):
    """Explicitly pin all 8 Zcmop encodings (0x6081..0x6781 -> NOP) and reserved Q01 f3=011 imm=0."""
    dut.fetch_fault_in.value = 0
    zcmop_words = {0x6081 + (i << 8) for i in range(8)}
    assert zcmop_words == {0x6081, 0x6181, 0x6281, 0x6381, 0x6481, 0x6581, 0x6681, 0x6781}
    for rd in range(32):
        h = (0b011 << 13) | (rd << 7) | 0b01
        dut.raw_in.value = 0xBEEF0000 | h
        await Timer(1, unit="ns")
        assert int(dut.length_bytes.value) == 2
        assert int(dut.raw_instruction.value) == h
        got = int(dut.canonical_instruction.value)
        if h in zcmop_words:
            assert got == NOP, f"C.MOP.{rd} ({h:#06x}) must expand to NOP, got {got:#010x}"
        else:
            assert got == ILLEGAL, f"Reserved Q01 f3=011 rd={rd} imm=0 ({h:#06x}) must be ILLEGAL, got {got:#010x}"
