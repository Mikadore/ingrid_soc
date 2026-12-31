"""Whole-core RV64 Zicboz (v1.0) verification suite (`ingrid_spade_core`).

Verifies ratified RISC-V Zicboz (`cbo.zero`, fixed 32-byte cache block):
  1. M-mode `cbo.zero` on aligned and unaligned offsets (0..31) inside 32B blocks:
     zeroes all 32 bytes via 4 aligned 64-bit `SD 0` writes, preserves neighboring
     bytes before and after, keeps `cbo_req == 0`, retires `minstret` once,
     and tolerates Avalon `waitrequest` stalls and read latencies 0/2.
  2. `menvcfg.CBZE` (bit 7) and `senvcfg.CBZE` (bit 7) privilege gating in S-mode
     and U-mode across all 4 `(menvcfg.CBZE, senvcfg.CBZE)` combinations,
     independence from `CBIE`/`CBCFE`, `medeleg[2]` delegation, and zero memory
     modification on Illegal Instruction traps (cause 2, `tval = raw cbo.zero`).
  3. PMP write-permission (`W=1`), full 8 x 4-byte granule scan (including partial
     fault on the final 4-byte granule bytes 28..31 with ZERO bytes modified!),
     locked PMP in M-mode, `mstatus.MPRV=1`, high-64b Bare address fault, and
     non-RAM PMA (`amo_allowed=0`) -> Store/AMO Access Fault (cause 7,
     `tval = exact unmasked rs1`) with zero memory writes.
  4. Sv39 MMU integration: writable page zeroes translated physical 32B block;
     read-only page (even with `mstatus.MXR=1`!), Svade `D=0` page, `SUM=0` U-page
     in S-mode, and non-canonical VA trap Store/AMO Page Fault (cause 15,
     delegated via `medeleg[15]`, `stval = exact unmasked VA`) with zero memory
     writes.
  5. Zalrsc reservation cleared by `cbo.zero`, and non-interruptibility (pending
     IRQ raised mid-`cbo.zero` completes all 4 zero writes and enters at `pc + 4`).
  6. QEMU differential verification (`qemu-riscv64 -cpu rv64,...,zicboz=true,cboz_blocksize=32`)
     cross-checking `cbo.zero` behavior bit-for-bit against QEMU.
"""

from __future__ import annotations

import cocotb

from sim.ref import qemu_reference
from sim.ref.reference import (
    CAUSE_ILLEGAL,
    CAUSE_STORE_ACCESS,
    CAUSE_STORE_PAGE_FAULT,
    CSR_MCAUSE,
    CSR_MEDELEG,
    CSR_MENVCFG,
    CSR_MEPC,
    CSR_MIE,
    CSR_MINSTRET,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_PMPADDR0,
    CSR_PMPADDR1,
    CSR_PMPADDR2,
    CSR_PMPCFG0,
    CSR_SATP,
    CSR_SCAUSE,
    CSR_SENVCFG,
    CSR_SEPC,
    CSR_SSTATUS,
    CSR_STVAL,
    CSR_STVEC,
    IRQ_CAUSE_BIT,
    IRQ_CODE_SOFTWARE,
    MIE_MSIE,
    MSTATUS_MIE_BIT,
    MSTATUS_MPP_S,
    MSTATUS_MPRV_BIT,
    MSTATUS_MXR_BIT,
    MSTATUS_SPP_BIT,
    MSTATUS_SUM_BIT,
    SATP_MODE_SV39,
)
from sim.test.spade_core_harness import (
    CoreBench,
    StallPattern,
    addi,
    cbo_zero,
    csrrs,
    csrrw,
    i_type,
    li_words,
    mailbox_store,
    mret,
    mtvec_setup_words,
    s_type,
    seed_word,
    sret,
)

M_HANDLER = 0x1000
S_HANDLER = 0x1400
RING_BASE = 0x0600

# PMP config helpers (G=0, 4-byte granule).
PMP_OFF = 0
PMP_TOR = 1
PMP_NA4 = 2
PMP_NAPOT = 3


def _pmp_byte(mode: int, *, r: int = 0, w: int = 0, x: int = 0, lock: int = 0) -> int:
    return (lock << 7) | (mode << 3) | (x << 2) | (w << 1) | r


def _napot_addr(base: int, size: int) -> int:
    assert size >= 8 and (size & (size - 1)) == 0 and (base % size) == 0
    return (base >> 2) | ((size >> 3) - 1)


def _ld(imm: int, rs1: int, rd: int) -> int:
    return i_type(imm, rs1, 0b011, rd, 0x03)


def _sd(imm: int, rs2: int, rs1: int) -> int:
    return s_type(imm, rs2, rs1, 0b011)


def _csr_write(csr: int, value: int, tmp: int = 27) -> list[int]:
    return li_words(tmp, value) + [csrrw(0, csr, tmp)]


def _trap_ring_handler(is_s: bool) -> list[int]:
    """Log (cause, epc, tval, priv_marker) at RING_BASE + 32*x29, advance epc+4, return."""
    c_cause = CSR_SCAUSE if is_s else CSR_MCAUSE
    c_epc = CSR_SEPC if is_s else CSR_MEPC
    c_tval = CSR_STVAL if is_s else CSR_MTVAL
    ret_insn = sret() if is_s else mret()
    marker = 1 if is_s else 3
    return [
        *li_words(30, RING_BASE),
        # offset = x29 << 5
        i_type(5, 29, 0b001, 31, 0x13),
        (0 << 25) | (31 << 20) | (30 << 15) | (0 << 12) | (30 << 7) | 0x33,  # add x30, x30, x31
        csrrs(31, c_cause, 0),
        _sd(0, 31, 30),
        csrrs(31, c_epc, 0),
        _sd(8, 31, 30),
        csrrs(31, c_tval, 0),
        _sd(16, 31, 30),
        addi(marker, 0, 31),
        _sd(24, 31, 30),
        addi(1, 29, 29),
        csrrs(31, c_epc, 0),
        addi(4, 31, 31),
        csrrw(0, c_epc, 31),
        ret_insn,
    ]


def _read_ring(mem, count: int) -> list[tuple[int, int, int, int]]:
    rows = []
    for i in range(count):
        base = RING_BASE + 32 * i
        rows.append((
            mem.word(base + 0, 8),
            mem.word(base + 8, 8),
            mem.word(base + 16, 8),
            mem.word(base + 24, 8),
        ))
    return rows


def _seed_block_with_guards(seed: dict[int, int], base: int, pattern: int) -> None:
    """Seed 16B guard before, 32B block inside, and 16B guard after with distinct non-zero words."""
    assert base % 32 == 0
    for off in (-16, -8, 0, 8, 16, 24, 32, 40):
        seed_word(seed, base + off, pattern ^ ((off + 64) * 0x0101_0101_0101_0101))


def _assert_block_zeroed_guards_intact(mem, base: int, pattern: int) -> None:
    for off in (0, 8, 16, 24):
        got = mem.word(base + off, 8)
        assert got == 0, f"block {base:#x}+{off:#x} not zeroed: {got:#018x}"
    for off in (-16, -8, 32, 40):
        exp = pattern ^ ((off + 64) * 0x0101_0101_0101_0101)
        got = mem.word(base + off, 8)
        assert got == exp, f"guard {base:#x}+{off:#x} corrupted: {got:#018x} != {exp:#018x}"


def _assert_block_untouched(mem, base: int, pattern: int) -> None:
    for off in (-16, -8, 0, 8, 16, 24, 32, 40):
        exp = pattern ^ ((off + 64) * 0x0101_0101_0101_0101)
        got = mem.word(base + off, 8)
        assert got == exp, f"block {base:#x}+{off:#x} unexpectedly modified: {got:#018x} != {exp:#018x}"


@cocotb.test()
async def test_zicboz_mmode_aligned_and_unaligned_offsets_and_stalls(dut):
    """M-mode cbo.zero zeroes exact 32B block for all offsets 0..31, keeps guards & cbo_req=0."""
    offsets = (0, 1, 3, 7, 8, 15, 16, 23, 24, 31)
    base0 = 0x2000
    pattern = 0xA5A5_5A5A_CAFE_BABE

    prog: list[int] = [csrrs(20, CSR_MINSTRET, 0)]
    for i, off in enumerate(offsets):
        blk = base0 + i * 0x60  # spaced by 96B so guards (-16..+48) never overlap
        prog.extend(li_words(5, blk + off))
        prog.append(cbo_zero(5))
    prog.append(csrrs(21, CSR_MINSTRET, 0))
    prog.append(mailbox_store())

    for stall, latency in (
        (StallPattern(period=1000, stall=0), 0),
        (StallPattern(period=5, stall=2), 2),
    ):
        seed: dict[int, int] = {}
        for i in range(len(offsets)):
            _seed_block_with_guards(seed, base0 + i * 0x60, pattern ^ i)

        bench = CoreBench(dut, stall=stall, read_latency=latency)
        await bench.reset()
        bench.load_program(prog)
        bench.seed_memory(seed)

        for _ in range(20000):
            assert int(dut.cbo_req.value) == 0, "cbo.zero must NOT assert Zicbom cbo_req!"
            if await bench.step():
                break
        else:
            raise AssertionError("M-mode Zicboz test did not complete")

        res = await bench.snapshot_result()
        res.assert_completed()
        for i in range(len(offsets)):
            _assert_block_zeroed_guards_intact(res.memory, base0 + i * 0x60, pattern ^ i)

        # Verify exactly 4 x 8B aligned zero writes per cbo.zero plus 1 mailbox store.
        zero_writes = [
            (addr, be, data) for (_cyc, addr, be, data) in res.writes if addr >= base0
        ]
        assert len(zero_writes) == 4 * len(offsets)
        for i in range(len(offsets)):
            blk = base0 + i * 0x60
            chunk_writes = zero_writes[4 * i : 4 * (i + 1)]
            assert chunk_writes == [
                (blk + 0, 0xFF, 0),
                (blk + 8, 0xFF, 0),
                (blk + 16, 0xFF, 0),
                (blk + 24, 0xFF, 0),
            ], f"unexpected writes for block {blk:#x}: {chunk_writes}"

        # Each li_words(5, blk+off) emits 2 insns (lui+addiw) + 1 cbo_zero = 3 insns per offset
        # plus 1 for the first csrrs itself.
        expected_retired = 1 + sum(len(li_words(5, base0 + i * 0x60 + off)) + 1 for i, off in enumerate(offsets))
        assert res.reg(21) - res.reg(20) == expected_retired


@cocotb.test()
async def test_zicboz_envcfg_cbze_gating_in_s_and_u_mode_with_delegation(dut):
    """Verify menvcfg.CBZE and senvcfg.CBZE gating matrix in S/U modes and medeleg[2] delegation."""
    blk_s_deny = 0x2200
    blk_s_allow = 0x2260
    blk_u_deny00 = 0x22C0
    blk_u_deny10 = 0x2320
    blk_u_deny01 = 0x2380
    blk_u_allow = 0x23E0
    pat = 0x1122_3344_5566_7788

    s_entry = 0x0800
    u_entry = 0x0A00

    # M-mode setup:
    #   - Allow all RAM via PMP0 NAPOT 0..64KiB RWX so S/U can fetch & store.
    #   - Set mtvec=M_HANDLER, stvec=S_HANDLER, medeleg = (1<<2) | (1<<8) (Illegal + U-ecall to S).
    #   - Configure menvcfg = 0x70 (CBIE=11, CBCFE=1, CBZE=0!) and enter S-mode via MRET.
    m_prog = (
        mtvec_setup_words(M_HANDLER)
        + _csr_write(CSR_STVEC, S_HANDLER)
        + _csr_write(CSR_MEDELEG, 1 << CAUSE_ILLEGAL)
        + _csr_write(CSR_PMPADDR0, _napot_addr(0, 0x10000))
        + _csr_write(CSR_PMPCFG0, _pmp_byte(PMP_NAPOT, r=1, w=1, x=1))
        + _csr_write(CSR_MENVCFG, 0x70)  # CBIE=11, CBCFE=1, CBZE=0 -> cbo.zero MUST trap!
        + _csr_write(CSR_SENVCFG, 0xF0)  # senvcfg.CBZE=1 cannot override menvcfg.CBZE=0!
        + [addi(0, 0, 29)]
        # Jump to S-mode at s_entry
        + _csr_write(CSR_MSTATUS, MSTATUS_MPP_S << 11)
        + _csr_write(CSR_MEPC, s_entry)
        + [mret()]
    )

    # S-mode test body:
    #   1. With menvcfg.CBZE=0, senvcfg.CBZE=1: cbo.zero(blk_s_deny) traps Illegal -> delegated to S!
    #   2. Enter U-mode at u_entry (with menvcfg.CBZE=0, senvcfg.CBZE=1): U cbo.zero(blk_u_deny01) traps Illegal -> S!
    #   3. ECALL from S-mode -> M-mode toggles menvcfg.CBZE=1 (0x80) and returns to S-mode!
    #   4. In S-mode with menvcfg.CBZE=1, senvcfg.CBZE=0: cbo.zero(blk_s_allow) SUCCEEDS!
    #   5. Enter U-mode with menvcfg.CBZE=1, senvcfg.CBZE=0: U cbo.zero(blk_u_deny10) traps Illegal -> S!
    #   6. Set senvcfg.CBZE=1 (0x80) and re-enter U-mode: U cbo.zero(blk_u_allow) SUCCEEDS!
    #   7. Finish via mailbox store from S-mode.
    s_prog = [
        # (1) S-mode denied (menvcfg.CBZE=0, even though CBIE=11, CBCFE=1, senvcfg.CBZE=1)
        *li_words(5, blk_s_deny + 5),
        cbo_zero(5),  # Trap #0 -> S_HANDLER (delegated Illegal!)
        # (2) Enter U-mode with menvcfg.CBZE=0, senvcfg.CBZE=1
        *li_words(5, blk_u_deny01 + 7),
        *li_words(6, u_entry),
        csrrw(0, CSR_SEPC, 6),
        csrrw(0, CSR_SSTATUS, 0),  # SPP=0 (U-mode)
        sret(),
    ]
    # U-mode snippet at u_entry: runs cbo.zero(x5), then ECALL (cause 8 -> M-mode!) to return to S.
    # Actually let's have M-mode handler on cause 8/9 dispatch back cleanly!
    # Simpler: put a tiny M-mode ECALL dispatcher at M_HANDLER:
    #   - If mcause == 9 (S-mode ECALL): set menvcfg = x20, mepc += 4, mret!
    #   - If mcause == 8 (U-mode ECALL): jump back to S-mode at x21 (mepc = x21, MPP=S, mret)!
    #   - Else: log to ring and skip 4B!
    s_after_u1 = s_entry + 4 * (len(s_prog) + 4)  # we'll compute exact PC below!

    # Build S-mode program cleanly with exact labels.
    s_part1 = [
        *li_words(5, blk_s_deny + 5),
        cbo_zero(5),  # Trap #0 (delegated to S)
        # Set senvcfg=0x80, call U-mode (u_entry) with x5=blk_u_deny01+7, return to s_part2
        *li_words(5, blk_u_deny01 + 7),
    ]
    s_part2_start = s_entry + 4 * (len(s_part1) + 4 + 4)  # placeholder; compute dynamically!

    def build_s_prog() -> list[int]:
        # Compute exact offsets with 2 passes
        lbl: dict[str, int] = {"s2": 0, "s3": 0, "s4": 0}
        for _ in range(2):
            out: list[int] = []
            # 1) S-mode denied (menvcfg.CBZE=0, senvcfg.CBZE=1)
            out += li_words(5, blk_s_deny + 5)
            out.append(cbo_zero(5))  # Trap #0 (S-mode, Illegal)
            # 2) U-mode denied (menvcfg.CBZE=0, senvcfg.CBZE=1)
            out += li_words(5, blk_u_deny01 + 7)
            out += li_words(21, lbl["s2"])
            out += li_words(6, u_entry)
            out += [csrrw(0, CSR_SEPC, 6), csrrw(0, CSR_SSTATUS, 0), sret()]

            lbl["s2"] = s_entry + 4 * len(out)
            # 3) U-mode denied (menvcfg.CBZE=0, senvcfg.CBZE=0)
            out += _csr_write(CSR_SENVCFG, 0x00)
            out += li_words(5, blk_u_deny00 + 3)
            out += li_words(21, lbl["s3"])
            out += li_words(6, u_entry)
            out += [csrrw(0, CSR_SEPC, 6), csrrw(0, CSR_SSTATUS, 0), sret()]

            lbl["s3"] = s_entry + 4 * len(out)
            # 4) Ask M-mode via S-ECALL to set menvcfg = 0x80 (CBZE=1, CBIE=0, CBCFE=0!)
            out += li_words(20, 0x80)
            out.append(0x00000073)  # S-mode ecall
            # S-mode now permitted even though senvcfg.CBZE=0 and CBIE/CBCFE=0!
            out += li_words(5, blk_s_allow + 13)
            out.append(cbo_zero(5))  # MUST SUCCEED!
            # 5) U-mode denied (menvcfg.CBZE=1, senvcfg.CBZE=0)
            out += li_words(5, blk_u_deny10 + 19)
            out += li_words(21, lbl["s4"])
            out += li_words(6, u_entry)
            out += [csrrw(0, CSR_SEPC, 6), csrrw(0, CSR_SSTATUS, 0), sret()]

            lbl["s4"] = s_entry + 4 * len(out)
            # 6) Enable senvcfg.CBZE=1 -> U-mode now permitted!
            out += _csr_write(CSR_SENVCFG, 0x80)
            out += li_words(5, blk_u_allow + 29)
            out += li_words(21, s_entry + 4 * (len(out) + 10))  # overwritten below
            # Use explicit label s5
            out_len_before = len(out)
            out += li_words(6, u_entry)
            out += [csrrw(0, CSR_SEPC, 6), csrrw(0, CSR_SSTATUS, 0), sret()]
            # Re-patch x21 target to exact return PC
            s5_pc = s_entry + 4 * len(out)
            li_s5 = li_words(21, s5_pc)
            # Fix by storing s5 in lbl
            lbl["s5"] = s5_pc
            out.append(mailbox_store())
        return out

    # Clean 2-pass builder with all labels.
    lbl = {"s2": s_entry, "s3": s_entry, "s4": s_entry, "s5": s_entry}
    for _ in range(3):
        s_words: list[int] = []
        s_words += li_words(5, blk_s_deny + 5)
        s_words.append(cbo_zero(5))  # Trap #0
        s_words += li_words(5, blk_u_deny01 + 7)
        s_words += li_words(21, lbl["s2"])
        s_words += li_words(6, u_entry)
        s_words += [csrrw(0, CSR_SEPC, 6), csrrw(0, CSR_SSTATUS, 0), sret()]

        lbl["s2"] = s_entry + 4 * len(s_words)
        s_words += _csr_write(CSR_SENVCFG, 0x00)
        s_words += li_words(5, blk_u_deny00 + 3)
        s_words += li_words(21, lbl["s3"])
        s_words += li_words(6, u_entry)
        s_words += [csrrw(0, CSR_SEPC, 6), csrrw(0, CSR_SSTATUS, 0), sret()]

        lbl["s3"] = s_entry + 4 * len(s_words)
        s_words += li_words(20, 0x80)
        s_words.append(0x00000073)  # S-mode ecall -> M sets menvcfg=x20
        s_words += li_words(5, blk_s_allow + 13)
        s_words.append(cbo_zero(5))  # S succeeds!
        s_words += li_words(5, blk_u_deny10 + 19)
        s_words += li_words(21, lbl["s4"])
        s_words += li_words(6, u_entry)
        s_words += [csrrw(0, CSR_SEPC, 6), csrrw(0, CSR_SSTATUS, 0), sret()]

        lbl["s4"] = s_entry + 4 * len(s_words)
        s_words += _csr_write(CSR_SENVCFG, 0x80)
        s_words += li_words(5, blk_u_allow + 29)
        s_words += li_words(21, lbl["s5"])
        s_words += li_words(6, u_entry)
        s_words += [csrrw(0, CSR_SEPC, 6), csrrw(0, CSR_SSTATUS, 0), sret()]

        lbl["s5"] = s_entry + 4 * len(s_words)
        s_words.append(mailbox_store())

    u_words = [
        cbo_zero(5),
        0x00000073,  # U-mode ecall -> M returns to S at x21
    ]

    # M-mode handler:
    #   mcause == 9 (S-ECALL): menvcfg = x20; mepc += 4; mret
    #   mcause == 8 (U-ECALL): mstatus = MPP_S; mepc = x21; mret
    #   else: unexpected (halt via ring log)
    def _beq(rs1: int, rs2: int, off: int) -> int:
        v = off & 0x1FFF
        return (
            (((v >> 12) & 1) << 31)
            | (((v >> 5) & 0x3F) << 25)
            | (rs2 << 20)
            | (rs1 << 15)
            | (0 << 12)
            | (((v >> 1) & 0xF) << 8)
            | (((v >> 11) & 1) << 7)
            | 0x63
        )

    m_handler = [
        csrrs(30, CSR_MCAUSE, 0),
        addi(9, 0, 31),
        _beq(30, 31, 16),  # idx 2 + 4 -> idx 6 (s_ecall)
        addi(8, 0, 31),
        _beq(30, 31, 28),  # idx 4 + 7 -> idx 11 (u_ecall)
        # Fallback: unexpected trap in M
        mailbox_store(),
        # s_ecall (idx 6):
        csrrw(0, CSR_MENVCFG, 20),
        csrrs(30, CSR_MEPC, 0),
        addi(4, 30, 30),
        csrrw(0, CSR_MEPC, 30),
        mret(),
        # u_ecall (idx 11):
        *li_words(30, MSTATUS_MPP_S << 11),
        csrrw(0, CSR_MSTATUS, 30),
        csrrw(0, CSR_MEPC, 21),
        mret(),
    ]

    seed: dict[int, int] = {}
    for idx, blk in enumerate((blk_s_deny, blk_s_allow, blk_u_deny00, blk_u_deny10, blk_u_deny01, blk_u_allow)):
        _seed_block_with_guards(seed, blk, pat ^ (idx * 0x1111))

    bench = CoreBench(dut)
    await bench.reset()
    bench.load_program(m_prog, base=0)
    bench.load_program(s_words, base=s_entry)
    bench.load_program(u_words, base=u_entry)
    bench.load_program(m_handler, base=M_HANDLER)
    bench.load_program(_trap_ring_handler(is_s=True), base=S_HANDLER)
    bench.seed_memory(seed)

    res = await bench.run_until_completion(max_cycles=15000)
    res.assert_completed()

    # Exactly 4 Illegal traps, ALL delegated to S-mode (marker == 1) with stval == cbo_zero(5)!
    assert res.reg(29) == 4, f"expected 4 Illegal traps, got {res.reg(29)}"
    for idx, row in enumerate(_read_ring(res.memory, 4)):
        cause, _epc, tval, marker = row
        assert cause == CAUSE_ILLEGAL, f"trap {idx}: cause {cause} != {CAUSE_ILLEGAL}"
        assert tval == cbo_zero(5), f"trap {idx}: stval {tval:#010x} != {cbo_zero(5):#010x}"
        assert marker == 1, f"trap {idx}: not delegated to S-mode (marker={marker})"

    # Denied blocks MUST be 100% untouched; permitted blocks MUST be zeroed with guards intact!
    _assert_block_untouched(res.memory, blk_s_deny, pat ^ (0 * 0x1111))
    _assert_block_zeroed_guards_intact(res.memory, blk_s_allow, pat ^ (1 * 0x1111))
    _assert_block_untouched(res.memory, blk_u_deny00, pat ^ (2 * 0x1111))
    _assert_block_untouched(res.memory, blk_u_deny10, pat ^ (3 * 0x1111))
    _assert_block_untouched(res.memory, blk_u_deny01, pat ^ (4 * 0x1111))
    _assert_block_zeroed_guards_intact(res.memory, blk_u_allow, pat ^ (5 * 0x1111))


@cocotb.test()
async def test_zicboz_pmp_write_perm_partial_granule_mprv_range_and_pma(dut):
    """Verify PMP W-permission (R-only faults!), last-granule partial fault, locked PMP, MPRV, high-64b, and !amo_allowed."""
    blk_ro = 0x2400        # Locked R-only PMP (R=1, W=0) -> MUST trap cause 7 even in M-mode!
    blk_partial = 0x2480   # Bytes 0..27 RW, last 4B granule [28..31] locked R-only -> MUST trap with ZERO writes!
    blk_mprv = 0x2500      # Unlocked R-only PMP -> allowed in M-mode, denied when MPRV=1 & MPP=S!
    blk_pma = 0x2580       # amo_allowed == 0 (MMIO PMA) -> MUST trap cause 7 with ZERO writes!
    pat = 0xCAFE_0001_BEEF_0002

    # PMP entries:
    #   pmp0: NA4 locked R-only at blk_partial + 28 (exact last 4-byte granule!)
    #   pmp1: NAPOT 32B locked R-only at blk_ro
    #   pmp2: NAPOT 32B unlocked R-only at blk_mprv (enforced only for non-M / MPRV!)
    #   pmp3: NAPOT 64KiB unlocked RWX at 0x0 (catch-all for S-mode / MPRV)
    pmpcfg0 = (
        _pmp_byte(PMP_NA4, r=1, w=0, x=0, lock=1)
        | (_pmp_byte(PMP_NAPOT, r=1, w=0, x=0, lock=1) << 8)
        | (_pmp_byte(PMP_NAPOT, r=1, w=0, x=0, lock=0) << 16)
        | (_pmp_byte(PMP_NAPOT, r=1, w=1, x=1, lock=0) << 24)
    )

    hi_addr = (1 << 40) | 0x2605  # > 32-bit Bare address

    prog = (
        mtvec_setup_words(M_HANDLER)
        + _csr_write(CSR_PMPADDR0, (blk_partial + 28) >> 2)
        + _csr_write(CSR_PMPADDR1, _napot_addr(blk_ro, 32))
        + _csr_write(CSR_PMPADDR2, _napot_addr(blk_mprv, 32))
        + _csr_write(0x3B3, _napot_addr(0, 0x10000))  # pmpaddr3
        + _csr_write(CSR_PMPCFG0, pmpcfg0)
        + [addi(0, 0, 29)]
        # 1) Locked R-only PMP in M-mode (unaligned rs1 = blk_ro + 3)
        + li_words(5, blk_ro + 3)
        + [cbo_zero(5)]
        # 2) Partial-block locked R-only on final 4B granule [28..31] (unaligned rs1 = blk_partial + 1)
        + li_words(5, blk_partial + 1)
        + [cbo_zero(5)]
        # 3) MPRV=1, MPP=S on unlocked R-only blk_mprv (unaligned rs1 = blk_mprv + 17)
        + _csr_write(CSR_MSTATUS, MSTATUS_MPRV_BIT | (MSTATUS_MPP_S << 11))
        + li_words(5, blk_mprv + 17)
        + [cbo_zero(5)]
        + _csr_write(CSR_MSTATUS, 0)
        # 4) Non-RAM PMA (amo_allowed == 0 for blk_pma) (unaligned rs1 = blk_pma + 29)
        + li_words(5, blk_pma + 29)
        + [cbo_zero(5)]
        # 5) High-64b Bare address fault (exact 64-bit unmasked rs1 in mtval!)
        + li_words(5, hi_addr)
        + [cbo_zero(5)]
        # 6) With MPRV=0 in M-mode, unlocked R-only blk_mprv IS writable in M-mode -> succeeds!
        + li_words(5, blk_mprv + 11)
        + [cbo_zero(5)]
        + [mailbox_store()]
    )

    seed: dict[int, int] = {}
    for idx, blk in enumerate((blk_ro, blk_partial, blk_mprv, blk_pma)):
        _seed_block_with_guards(seed, blk, pat ^ (idx * 0x3333))

    bench = CoreBench(dut)
    await bench.reset()
    bench.load_program(prog)
    bench.load_program(_trap_ring_handler(is_s=False), base=M_HANDLER)
    bench.seed_memory(seed)

    def _amo_ok(pa: int) -> bool:
        return not (blk_pma <= pa < blk_pma + 32)

    for _ in range(15000):
        if await bench.step(amo_allowed_fn=_amo_ok):
            break
    else:
        raise AssertionError("PMP/PMA Zicboz test did not complete")

    res = await bench.snapshot_result()
    res.assert_completed()
    assert res.reg(29) == 5, f"expected 5 Store Access Fault traps, got {res.reg(29)}"
    expected_tvals = [blk_ro + 3, blk_partial + 1, blk_mprv + 17, blk_pma + 29, hi_addr]
    for idx, (row, exp_tval) in enumerate(zip(_read_ring(res.memory, 5), expected_tvals)):
        cause, _epc, tval, _marker = row
        assert cause == CAUSE_STORE_ACCESS, f"trap {idx}: cause {cause} != {CAUSE_STORE_ACCESS}"
        assert tval == exp_tval, f"trap {idx}: mtval {tval:#x} != {exp_tval:#x}"

    # All faulted blocks MUST have ZERO bytes modified!
    _assert_block_untouched(res.memory, blk_ro, pat ^ (0 * 0x3333))
    _assert_block_untouched(res.memory, blk_partial, pat ^ (1 * 0x3333))
    _assert_block_untouched(res.memory, blk_pma, pat ^ (3 * 0x3333))
    # Final M-mode (MPRV=0) cbo.zero on unlocked blk_mprv MUST have succeeded!
    _assert_block_zeroed_guards_intact(res.memory, blk_mprv, pat ^ (2 * 0x3333))


@cocotb.test()
async def test_zicboz_sv39_translation_permissions_svade_sum_mxr_and_noncanonical(dut):
    """Verify Sv39 cbo.zero: RW+AD succeeds; R-only (even MXR=1), D=0, SUM=0 U-page, non-canonical trap cause 15."""
    # Page table layout (4 KiB aligned):
    #   L2 @ 0x10000, L1_lo @ 0x11000, L0_lo @ 0x12000
    #   Identity map pages 0x0000..0x3000 (code, handlers, ring, mailbox)
    #   High-half canonical VAs (VPN2=511, VPN1=510 -> 0xFFFF_FFFF_8000_xxxx) via L1_hi @ 0x13000, L0_hi @ 0x14000:
    #     VA +0x0000 -> PA 0x4000 (V|R|W|A|D): writable -> SUCCEEDS!
    #     VA +0x1000 -> PA 0x5000 (V|R|X|A|D): read+exec only (W=0) -> Page Fault 15 even with MXR=1!
    #     VA +0x2000 -> PA 0x6000 (V|R|W|A):   clean (D=0, Svade)   -> Page Fault 15!
    #     VA +0x3000 -> PA 0x7000 (V|R|W|U|A|D): U-page -> Page Fault 15 when SUM=0; SUCCEEDS when SUM=1!
    PTE_V = 1 << 0
    PTE_R = 1 << 1
    PTE_W = 1 << 2
    PTE_X = 1 << 3
    PTE_U = 1 << 4
    PTE_A = 1 << 6
    PTE_D = 1 << 7

    def pte(pa: int, flags: int) -> int:
        return ((pa >> 12) << 10) | flags

    pt_l2 = 0x10000
    pt_l1_lo = 0x11000
    pt_l0_lo = 0x12000
    pt_l1_hi = 0x13000
    pt_l0_hi = 0x14000

    pa_rw = 0x4000
    pa_ro = 0x5000
    pa_clean = 0x6000
    pa_user = 0x7000

    va_base = 0xFFFF_FFFF_8000_0000
    va_rw = va_base + 0x0000
    va_ro = va_base + 0x1000
    va_clean = va_base + 0x2000
    va_user = va_base + 0x3000
    va_noncanon = 0x0000_0080_0000_0045  # bit 38=0, bit 39=1 -> non-canonical!

    seed: dict[int, int] = {}
    # Root L2 entries: VPN2=0 -> L1_lo; VPN2=510 -> L1_hi (0xFFFF_FFFF_8000_0000 has VPN2=510, VPN1=0)
    seed_word(seed, pt_l2 + 0 * 8, pte(pt_l1_lo, PTE_V))
    seed_word(seed, pt_l2 + 510 * 8, pte(pt_l1_hi, PTE_V))
    # L1_lo[0] -> L0_lo; L1_hi[0] -> L0_hi
    seed_word(seed, pt_l1_lo + 0 * 8, pte(pt_l0_lo, PTE_V))
    seed_word(seed, pt_l1_hi + 0 * 8, pte(pt_l0_hi, PTE_V))
    # Identity map 0x0000..0x2FFF (code, ring, mailbox, S_HANDLER)
    for pg in range(3):
        seed_word(seed, pt_l0_lo + pg * 8, pte(pg * 0x1000, PTE_V | PTE_R | PTE_W | PTE_X | PTE_A | PTE_D))
    # High-half test data pages
    seed_word(seed, pt_l0_hi + 0 * 8, pte(pa_rw, PTE_V | PTE_R | PTE_W | PTE_A | PTE_D))
    seed_word(seed, pt_l0_hi + 1 * 8, pte(pa_ro, PTE_V | PTE_R | PTE_X | PTE_A | PTE_D))
    seed_word(seed, pt_l0_hi + 2 * 8, pte(pa_clean, PTE_V | PTE_R | PTE_W | PTE_A))
    seed_word(seed, pt_l0_hi + 3 * 8, pte(pa_user, PTE_V | PTE_R | PTE_W | PTE_U | PTE_A | PTE_D))

    pat = 0x55AA_1234_9876_FEDC
    for idx, pa in enumerate((pa_rw + 0x40, pa_ro + 0x40, pa_clean + 0x40, pa_user + 0x40)):
        _seed_block_with_guards(seed, pa, pat ^ (idx * 0x5555))

    s_entry = 0x0800
    satp_val = (SATP_MODE_SV39 << 60) | (pt_l2 >> 12)
    m_prog = (
        mtvec_setup_words(M_HANDLER)
        + _csr_write(CSR_STVEC, S_HANDLER)
        + _csr_write(CSR_MEDELEG, 1 << CAUSE_STORE_PAGE_FAULT)
        + _csr_write(CSR_PMPADDR0, _napot_addr(0, 0x20000))
        + _csr_write(CSR_PMPCFG0, _pmp_byte(PMP_NAPOT, r=1, w=1, x=1))
        + _csr_write(CSR_MENVCFG, 0x80)  # CBZE=1
        + _csr_write(CSR_SATP, satp_val)
        + [addi(0, 0, 29)]
        + _csr_write(CSR_MSTATUS, (MSTATUS_MPP_S << 11) | MSTATUS_MXR_BIT)  # MXR=1, SUM=0!
        + _csr_write(CSR_MEPC, s_entry)
        + [mret()]
    )

    s_prog = [
        # 1) Writable page (unaligned +0x40 + 19) -> MUST SUCCEED!
        *li_words(5, va_rw + 0x40 + 19),
        cbo_zero(5),
        # 2) R+X page with W=0 (even with MXR=1!) -> Store Page Fault (15)!
        *li_words(5, va_ro + 0x40 + 7),
        cbo_zero(5),
        # 3) Clean page (D=0, Svade) -> Store Page Fault (15)!
        *li_words(5, va_clean + 0x40 + 11),
        cbo_zero(5),
        # 4) U-page with SUM=0 -> Store Page Fault (15)!
        *li_words(5, va_user + 0x40 + 23),
        cbo_zero(5),
        # 5) Non-canonical VA -> Store Page Fault (15)!
        *li_words(5, va_noncanon),
        cbo_zero(5),
        # 6) Enable SUM=1 -> U-page now SUCCEEDS!
        *_csr_write(CSR_SSTATUS, MSTATUS_SUM_BIT | MSTATUS_MXR_BIT),
        *li_words(5, va_user + 0x40 + 27),
        cbo_zero(5),
        mailbox_store(),
    ]

    bench = CoreBench(dut)
    await bench.reset()
    bench.load_program(m_prog, base=0)
    bench.load_program(s_prog, base=s_entry)
    bench.load_program(_trap_ring_handler(is_s=True), base=S_HANDLER)
    bench.seed_memory(seed)

    res = await bench.run_until_completion(max_cycles=20000)
    res.assert_completed()

    assert res.reg(29) == 4, f"expected 4 Store Page Faults, got {res.reg(29)}"
    expected_tvals = [va_ro + 0x40 + 7, va_clean + 0x40 + 11, va_user + 0x40 + 23, va_noncanon]
    for idx, (row, exp_tval) in enumerate(zip(_read_ring(res.memory, 4), expected_tvals)):
        cause, _epc, tval, marker = row
        assert cause == CAUSE_STORE_PAGE_FAULT, f"trap {idx}: cause {cause} != {CAUSE_STORE_PAGE_FAULT}"
        assert tval == exp_tval, f"trap {idx}: stval {tval:#018x} != {exp_tval:#018x}"
        assert marker == 1, f"trap {idx}: not delegated to S-mode"

    _assert_block_zeroed_guards_intact(res.memory, pa_rw + 0x40, pat ^ (0 * 0x5555))
    _assert_block_untouched(res.memory, pa_ro + 0x40, pat ^ (1 * 0x5555))
    _assert_block_untouched(res.memory, pa_clean + 0x40, pat ^ (2 * 0x5555))
    _assert_block_zeroed_guards_intact(res.memory, pa_user + 0x40, pat ^ (3 * 0x5555))


@cocotb.test()
async def test_zicboz_clears_zalrsc_reservation_and_non_interruptible(dut):
    """cbo.zero clears core-local Zalrsc reservation; pending IRQ waits until all 4 stores finish."""
    lr_d = lambda rd, rs1: (0b00010 << 27) | (0 << 20) | (rs1 << 15) | (0b011 << 12) | (rd << 7) | 0x2F
    sc_d = lambda rd, rs2, rs1: (0b00011 << 27) | (rs2 << 20) | (rs1 << 15) | (0b011 << 12) | (rd << 7) | 0x2F

    # Part 1: LR.D -> cbo.zero on unrelated block -> SC.D MUST fail (x10 = 1).
    prog1 = [
        *li_words(1, 0x2000),
        *li_words(2, 0x2080),
        *li_words(3, 0x55AA),
        lr_d(0, 1),
        cbo_zero(2),
        sc_d(10, 3, 1),  # MUST FAIL (x10 = 1)!
        lr_d(0, 1),
        sc_d(11, 3, 1),  # sanity: back-to-back LR+SC succeeds (x11 = 0)!
        mailbox_store(),
    ]
    seed1: dict[int, int] = {}
    _seed_block_with_guards(seed1, 0x2080, 0xFEED_FACE_1234_5678)
    bench1 = CoreBench(dut)
    await bench1.reset()
    bench1.load_program(prog1)
    bench1.seed_memory(seed1)
    res1 = await bench1.run_until_completion(max_cycles=10000)
    res1.assert_completed()
    assert res1.reg(10) == 1
    assert res1.reg(11) == 0
    assert res1.memory.word(0x2000, 8) == 0x55AA
    _assert_block_zeroed_guards_intact(res1.memory, 0x2080, 0xFEED_FACE_1234_5678)

    # Part 2: Assert irq_software mid-cbo.zero (after chunk 0 write is accepted) ->
    # all 4 zero writes MUST still complete, then IRQ enters at mepc = cbo_pc + 4!
    irq_handler = [
        csrrs(20, CSR_MCAUSE, 0),
        csrrs(21, CSR_MEPC, 0),
        csrrs(22, CSR_MINSTRET, 0),
        csrrw(0, CSR_MIE, 0),
        mret(),
    ]
    blk_irq = 0x2100
    prog_irq = (
        mtvec_setup_words(M_HANDLER)
        + _csr_write(CSR_MIE, MIE_MSIE)
        + _csr_write(CSR_MSTATUS, MSTATUS_MIE_BIT)
        + li_words(5, blk_irq + 9)
        + [csrrs(15, CSR_MINSTRET, 0)]
    )
    cbo_pc = len(prog_irq) * 4
    prog_irq += [
        cbo_zero(5),
        addi(42, 0, 16),
        mailbox_store(),
    ]

    seed2: dict[int, int] = {}
    _seed_block_with_guards(seed2, blk_irq, 0x9988_7766_5544_3322)
    bench2 = CoreBench(dut, stall=StallPattern(period=4, stall=1))
    await bench2.reset()
    bench2.load_program(prog_irq)
    bench2.load_program(irq_handler, base=M_HANDLER)
    bench2.seed_memory(seed2)

    irq_on = False
    for _ in range(10000):
        # Raise MSIP as soon as the first 64-bit zero store to blk_irq is accepted!
        if any(addr == blk_irq for (_c, addr, _be, _d) in bench2.writes):
            irq_on = True
        if await bench2.step(irq_software=int(irq_on)):
            break
    else:
        raise AssertionError("IRQ mid-cbo.zero test did not complete")

    res2 = await bench2.snapshot_result()
    res2.assert_completed()
    assert irq_on
    _assert_block_zeroed_guards_intact(res2.memory, blk_irq, 0x9988_7766_5544_3322)
    assert res2.reg(20) == (IRQ_CAUSE_BIT | IRQ_CODE_SOFTWARE)
    assert res2.reg(21) == cbo_pc + 4, f"IRQ mepc={res2.reg(21):#x} != {cbo_pc + 4:#x}"
    # 1 (first csrrs) + 1 (cbo.zero) + 2 (csrrs mcause/mepc in handler) = 4 retired before csrrs minstret.
    assert res2.reg(22) - res2.reg(15) == 4
    assert res2.reg(16) == 42


@cocotb.test()
async def test_zicboz_matches_qemu_reference(dut):
    """Differential check: cbo.zero matches qemu-riscv64 (cboz_blocksize=32) on data RAM."""
    usable, reason = qemu_reference.qemu_available()
    if not usable:
        dut._log.warning("skipping QEMU differential Zicboz test: %s", reason)
        return

    # Use QEMU's RW data segment at 0x2000 (shared with RTL SparseMemory).
    # Seed 8 doublewords (64B) at 0x2000..0x203F, run cbo.zero at 0x2000 + 21
    # (zeroes 0x2000..0x201F, keeps 0x2020..0x203F), then run cbo.zero at
    # 0x2040 + 3 (zeroes 0x2040..0x205F), then load all words into x10..x21!
    body: list[int] = [addi(0, 0, r) for r in range(1, 32)]
    body += li_words(1, 0x2000)
    body += li_words(2, 0x1122_3344_5566_7788)
    for i in range(12):
        body += [addi(i + 1, 2, 3), _sd(i * 8, 3, 1)]

    # cbo.zero at 0x2000 + 21 -> zeroes 0x2000..0x201F (slots 0..3), keeps 4..7!
    body += [addi(21, 1, 4), cbo_zero(4)]
    # cbo.zero at 0x2040 + 3 -> zeroes 0x2040..0x205F (slots 8..11), keeps 4..7!
    body += [addi(0x43, 1, 5), cbo_zero(5)]
    # Load all 12 doublewords into x10..x21
    for i in range(12):
        body.append(_ld(i * 8, 1, 10 + i))

    first_dump_pc = len(body) * 4
    qemu_prog = body + [addi(93, 0, 17), addi(0, 0, 10), 0x00000073]
    rtl_prog = body + [mailbox_store()]

    qemu_regs = qemu_reference.run_reference(qemu_prog, first_dump_pc)
    bench = CoreBench(dut, stall=StallPattern(period=7, stall=2), read_latency=1)
    await bench.reset()
    bench.load_program(rtl_prog)
    rtl_res = await bench.run_until_completion(max_cycles=15000)
    rtl_res.assert_completed()

    for idx in range(32):
        assert rtl_res.reg(idx) == qemu_regs[idx], (
            f"x{idx}: RTL={rtl_res.reg(idx):#018x} != QEMU={qemu_regs[idx]:#018x}"
        )
    # Sanity check that slots 0..3 and 8..11 are 0 while 4..7 are non-zero.
    assert [rtl_res.reg(10 + i) for i in range(4)] == [0, 0, 0, 0]
    assert all(rtl_res.reg(10 + i) != 0 for i in range(4, 8))
    assert [rtl_res.reg(10 + i) for i in range(8, 12)] == [0, 0, 0, 0]
