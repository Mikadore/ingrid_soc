"""Whole-core Cocotb verification of Zihintntl, Zicbop, and Zihintpause on `ingrid_spade_core`.

Covers:
  1. `Zihintntl`: all 4 32-bit encodings (`ntl.{p1,pall,s1,all}`) and all 4
     16-bit compressed encodings (`c.ntl.{p1,pall,s1,all}`, `Zca + Zihintntl`)
     across 2-byte alignments and 8-byte straddlers under bus stalls/latency:
     pure NOPs (`pc += 4` / `pc += 2`, `x0..x31` unchanged, `minstret += 1`,
     zero data bus traffic), while `C.EBREAK` still traps cause 3 and `C.JALR`
     still links `pc + 2`.
  2. `Zicbop`: all 3 encodings (`prefetch.{i,r,w}`) with zero, positive, and
     negative 32-byte-aligned offsets and hostile `rs1` addresses (unmapped,
     high-64-bit, MMIO, misaligned, `x0`, and locked PMP-denied) across M, S,
     and U modes: zero faults, zero data bus traffic, `x0..x31` unchanged,
     exact `minstret += 1` in every mode, with a trailing real `ld` to the
     same PMP-denied address proving PMP enforcement was live.
  3. `Zihintpause`: exact `pause` (`0x0100000F`) executes cleanly in M/S/U
     modes with ZERO `order_req` assertions (passes even with `order_ack = 0`
     permanently!), exact `minstret += 1`, `pc += 4`, `x0..x31` unchanged
     (including `x16` matching bits `[24:20]`), cycle count parity with `nop`,
     and `pc = 0xFFFF_FFFC` next-PC fault without `order_req`; meanwhile real
     `FENCE` encodings (`0x0330000F`, `0x0000000F`, `0x8330000F`, and 1-bit
     neighbors of `pause`) still assert `order_req`, and reserved `MISC-MEM`
     `funct3=3` (`0x0000300F` / `0x0100300F`) trap Illegal (cause 2) without
     `order_req`.
  4. QEMU differential cross-check (`-cpu rv64,c=true,zbb=true,a=true,
     zihintntl=true,zicbop=true,zihintpause=true`) matching all 32 registers.
"""

from __future__ import annotations

import cocotb

from sim.ref import qemu_reference as qref
from sim.ref.reference import (
    CAUSE_BREAKPOINT,
    CAUSE_ILLEGAL,
    CAUSE_INSN_ACCESS,
    CAUSE_LOAD_ACCESS,
    CSR_INSTRET,
    CSR_MCAUSE,
    CSR_MCOUNTEREN,
    CSR_MCYCLE,
    CSR_MEPC,
    CSR_MINSTRET,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_PMPADDR0,
    CSR_PMPADDR1,
    CSR_PMPCFG0,
    CSR_SCOUNTEREN,
    CSR_SEPC,
    CSR_SSTATUS,
    MASK64,
    ZIHINTNTL_16,
    ZIHINTNTL_32,
    ZIHINTPAUSE_ENCODING,
    encode_zicbop,
)
from sim.test.spade_core_harness import (
    CoreBench,
    StallPattern,
    addi,
    csrrs,
    csrrw,
    i_type,
    jal,
    jalr,
    li_words,
    lui,
    mailbox_store,
    mret,
    nop,
    run_core,
    s_type,
    sret,
    u_type,
)

TRAP_HANDLER = 0x400
S_CODE = 0x800
U_CODE = 0xC00
PMP_DENIED_ADDR = 0x1400
QEMU_USABLE, QEMU_REASON = qref.qemu_available()

C_NOP = 0x0001
C_EBREAK = 0x9002


def _c_jalr(rs1: int) -> int:
    return (0b100 << 13) | (1 << 12) | ((rs1 & 0x1F) << 7) | 0b10


def _c_jr(rs1: int) -> int:
    return (0b100 << 13) | (0 << 12) | ((rs1 & 0x1F) << 7) | 0b10


def _pack_stream(items: list[tuple[int, int]]) -> bytes:
    out = bytearray()
    for width, value in items:
        out += value.to_bytes(width, "little")
    return bytes(out)


def _auipc(rd: int, imm20: int = 0) -> int:
    return u_type(imm20, rd, 0x17)


@cocotb.test()
async def zihintntl_32bit_and_16bit_nops_and_cebreak_cjalr_intact(dut):
    """All 4 32-bit ntl.* and 4 16-bit c.ntl.* act as pure NOPs; C.EBREAK/C.JALR stay intact."""
    # Seed registers x2..x15 with distinct non-zero 64-bit values (including x2..x5
    # which appear in the rs2 field of ntl.* / c.ntl.*!).
    seed_vals = {
        2: 0xDEAD_BEEF_CAFE_0002,
        3: 0x1234_5678_9ABC_DEF3,
        4: 0xFFFF_FFFF_8400_0004,
        5: 0x8000_0000_0000_0005,
        6: 0x0000_0000_0002_0106,
        7: 0x55AA_55AA_55AA_55A7,
        8: 0x0102_0304_0506_0708,
        9: 0xFEDC_BA98_7654_3219,
    }
    prologue: list[tuple[int, int]] = [
        (4, w) for w in li_words(28, TRAP_HANDLER)
    ] + [
        (4, csrrw(0, CSR_MTVEC, 28)),
        (4, addi(0, 0, 29)),  # x29 = trap counter
    ]
    for reg, val in seed_vals.items():
        prologue += [(4, w) for w in li_words(reg, val)]

    # Align to 8-byte boundary before the NTL test sequence so we control exact
    # halfword offsets (including an 8-byte straddler at pc % 8 == 6!).
    while (sum(w for w, _ in prologue) % 8) != 0:
        prologue.append((4, nop()))

    # Measure pc and minstret across:
    #   - 4x 32-bit ntl.* (16 bytes, +4 retires)
    #   - 1x c.nop (2 bytes -> pc%8 == 2) + 4x 16-bit c.ntl.* (8 bytes -> pc%8 == 2)
    #   - 2x c.nop (4 bytes -> pc%8 == 6) + 1x 32-bit ntl.all straddling 8B boundary (4 bytes -> pc%8 == 2)
    #   - 1x c.ntl.p1 (2 bytes -> pc%8 == 4)
    # Total block: 16 + 2 + 8 + 4 + 4 + 2 = 36 bytes, 13 instructions!
    body: list[tuple[int, int]] = [
        (4, csrrw(0, CSR_MINSTRET, 0)),           # zero minstret
        (4, _auipc(20, 0)),                       # x20 = start_pc (+1 retire)
        (4, ZIHINTNTL_32["ntl.p1"]),              # +4 B, +1
        (4, ZIHINTNTL_32["ntl.pall"]),            # +4 B, +1
        (4, ZIHINTNTL_32["ntl.s1"]),              # +4 B, +1
        (4, ZIHINTNTL_32["ntl.all"]),             # +4 B, +1
        (2, C_NOP),                               # +2 B, +1
        (2, ZIHINTNTL_16["c.ntl.p1"]),            # +2 B, +1
        (2, ZIHINTNTL_16["c.ntl.pall"]),          # +2 B, +1
        (2, ZIHINTNTL_16["c.ntl.s1"]),            # +2 B, +1
        (2, ZIHINTNTL_16["c.ntl.all"]),           # +2 B, +1
        (2, C_NOP),                               # +2 B, +1
        (2, C_NOP),                               # +2 B, +1 (now at pc%8 == 6!)
        (4, ZIHINTNTL_32["ntl.all"]),             # +4 B (8B straddler!), +1
        (2, ZIHINTNTL_16["c.ntl.p1"]),            # +2 B, +1
        (4, _auipc(21, 0)),                       # x21 = end_pc (delta = 4 + 36 = 40 B!)
        (4, csrrs(22, CSR_MINSTRET, 0)),          # x22 = 1 (auipc) + 13 + 1 (auipc) = 15!
        # Immediately verify C.EBREAK (0x9002) still traps cause 3 at halfword alignment,
        # and C.JALR (rs1!=0, rs2=0) still jumps and links x1 = pc + 2!
        (2, ZIHINTNTL_16["c.ntl.pall"]),          # 2 B -> odd halfword
        (2, C_EBREAK),                            # traps cause 3, handler advances mepc+=2
        (2, ZIHINTNTL_16["c.ntl.s1"]),            # resumed right after C.EBREAK
        (4, addi(0x300, 0, 10)),                  # helper address 0x300
        (2, _c_jalr(10)),                         # x1 = pc + 2, jump to 0x300
        (4, mailbox_store()),
    ]
    c_ebreak_pc = sum(w for w, _ in prologue) + sum(w for w, _ in body[:-5])
    c_jalr_pc = sum(w for w, _ in prologue) + sum(w for w, _ in body[:-2])

    # Trap handler: record mcause(x23), mepc(x24), increment x29, advance mepc+=2, MRET.
    handler = [
        csrrs(23, CSR_MCAUSE, 0),
        csrrs(24, CSR_MEPC, 0),
        addi(1, 29, 29),
        addi(2, 24, 25),
        csrrw(0, CSR_MEPC, 25),
        mret(),
    ]
    # Helper at 0x300: set x11 = 0x77 and return via C.JR x1.
    helper = _pack_stream([(4, addi(0x77, 0, 11)), (2, _c_jr(1))])

    stream = _pack_stream(prologue + body)
    res = await run_core(
        dut,
        [],
        program_bytes=stream,
        extra_words={TRAP_HANDLER + 4 * i: w for i, w in enumerate(handler)},
        extra_bytes={0x300: helper},
        stall=StallPattern(period=3, stall=1),
        read_latency=2,
    )
    res.assert_completed()
    assert res.reg(0) == 0
    for reg, val in seed_vals.items():
        assert res.reg(reg) == (val & MASK64), (
            f"Zihintntl disturbed x{reg}: got {res.reg(reg):#018x}, exp {val:#018x}"
        )
    assert (res.reg(21) - res.reg(20)) == 40, (
        f"Zihintntl PC delta mismatch: {res.reg(21) - res.reg(20)} != 40"
    )
    assert res.reg(22) == 15, f"Zihintntl minstret mismatch: got {res.reg(22)}, exp 15"
    assert res.reg(29) == 1, f"expected exactly 1 trap (C.EBREAK), got {res.reg(29)}"
    assert res.reg(23) == CAUSE_BREAKPOINT
    assert res.reg(24) == c_ebreak_pc
    assert res.reg(1) == c_jalr_pc + 2
    assert res.reg(11) == 0x77
    # Zero data bus accesses other than the single final completion mailbox store.
    assert len(res.writes) == 1 and res.writes[0][1] == 0x7F0
    assert all(
        cmd[1] == "read" and cmd[2] < 0x500
        for cmd in res.command_log
        if cmd[2] != 0x7F0
    ), f"unexpected bus traffic during Zihintntl run: {res.command_log}"


@cocotb.test()
async def zicbop_prefetch_non_faulting_in_m_s_u_modes_with_hostile_addresses(dut):
    """Zicbop prefetch.{i,r,w} never faults or touches the bus in M/S/U modes, even on hostile rs1."""
    # Hostile addresses loaded into x5..x10 (kept constant across M, S, U):
    hostile_addrs = {
        5: PMP_DENIED_ADDR,          # 0x1400: locked PMP deny-all (R=0, W=0, X=0, L=1)
        6: 0x8400_0000,              # unmapped above 64 MiB DDR window (also PMP-denied in S/U)
        7: 0xFFFF_FFFF_8000_0000,    # high-64-bit sign-extended address
        8: 0xDEAD_BEEF_CAFE_BABE,    # arbitrary non-canonical 64-bit address
        9: 0x0002_0100,              # UART MMIO address (PMP-denied in S/U)
        10: 0x0000_1403,             # misaligned address inside locked PMP-denied region
    }

    def prefetch_block(start_reg: int, end_reg: int, count_reg: int, instret_csr: int) -> list[int]:
        # 12 prefetch instructions spanning all 3 subops, zero/positive/negative offsets,
        # all 6 hostile base registers, and x0 with negative wraparound offset (-2048).
        insns = [
            csrrs(start_reg, instret_csr, 0),
            encode_zicbop("prefetch.i", 5, 0),
            encode_zicbop("prefetch.r", 5, 32),
            encode_zicbop("prefetch.w", 5, -32),
            encode_zicbop("prefetch.i", 6, 2016),
            encode_zicbop("prefetch.r", 7, -2048),
            encode_zicbop("prefetch.w", 8, 64),
            encode_zicbop("prefetch.i", 9, 0),
            encode_zicbop("prefetch.r", 9, 32),
            encode_zicbop("prefetch.w", 10, 0),
            encode_zicbop("prefetch.i", 0, 0),
            encode_zicbop("prefetch.r", 0, -2048),
            encode_zicbop("prefetch.w", 6, -64),
            csrrs(end_reg, instret_csr, 0),
            # count_reg = end_reg - start_reg (should be 13: 1 start csrrs + 12 prefetches)
            (0b0100000 << 25) | (start_reg << 20) | (end_reg << 15) | (0 << 12) | (count_reg << 7) | 0x33,
        ]
        return insns

    # Trap handler records mcause(x26), mtval(x27), trap_count(x29), advances mepc+=4, MRET.
    handler = [
        csrrs(26, CSR_MCAUSE, 0),
        csrrs(27, CSR_MTVAL, 0),
        addi(1, 29, 29),
        csrrs(28, CSR_MEPC, 0),
        addi(4, 28, 28),
        csrrw(0, CSR_MEPC, 28),
        mret(),
    ]

    # PMP layout:
    #   entry 0: TOR [0x0000, 0x1000) RWX (unlocked -> allows M/S/U code + mailbox 0x7F0)
    #   entry 1: NAPOT 8B at 0x1400 (L=1, R=0, W=0, X=0 -> locked deny-all even in M-mode!)
    # Everything outside [0x0000, 0x1000) is unmatched -> denied in S and U modes.
    m_prog: list[int] = [
        *li_words(28, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 28),
        addi(0, 0, 29),                        # trap_count = 0
        # Enable URO instret/cycle/time for S and U modes.
        addi(0x7, 0, 28),
        csrrw(0, CSR_MCOUNTEREN, 28),
        csrrw(0, CSR_SCOUNTEREN, 28),
        # Configure PMP entries 0 and 1.
        *li_words(28, 0x1000 >> 2),
        csrrw(0, CSR_PMPADDR0, 28),
        *li_words(28, PMP_DENIED_ADDR >> 2),
        csrrw(0, CSR_PMPADDR1, 28),
        # entry0 = TOR(0x08)|RWX(0x07) = 0x0F; entry1 = L(0x80)|NAPOT(0x18) = 0x98
        *li_words(28, (0x98 << 8) | 0x0F),
        csrrw(0, CSR_PMPCFG0, 28),
    ]
    for reg, addr in hostile_addrs.items():
        m_prog += li_words(reg, addr)
    # 1. Execute all 12 Zicbop prefetches in M-mode (x11 = M instret delta).
    m_prog += prefetch_block(14, 15, 11, CSR_MINSTRET)
    # Drop to S-mode at S_CODE via MRET (MPP=S = 0x0800).
    m_prog += [
        *li_words(28, S_CODE),
        csrrw(0, CSR_MEPC, 28),
        *li_words(28, 0x0800),
        csrrw(0, CSR_MSTATUS, 28),
        mret(),
    ]

    # 2. Execute all 12 Zicbop prefetches in S-mode (x12 = S instret delta), then SRET -> U_CODE.
    s_prog: list[int] = [
        *prefetch_block(16, 17, 12, CSR_INSTRET),
        *li_words(28, U_CODE),
        csrrw(0, CSR_SEPC, 28),
        csrrw(0, CSR_SSTATUS, 0),              # SPP=0 -> U-mode
        sret(),
    ]

    # 3. Execute all 12 Zicbop prefetches in U-mode (x13 = U instret delta).
    #    Capture trap_count into x25 BEFORE the trailing negative-control load,
    #    then issue one real `ld x24, 0(x5)` to PMP_DENIED_ADDR (0x1400) proving
    #    PMP truly denies that exact address in U-mode!
    u_prog: list[int] = [
        *prefetch_block(18, 19, 13, CSR_INSTRET),
        addi(0, 29, 25),                       # x25 = trap_count after M+S+U prefetches (must be 0!)
        i_type(0, 5, 3, 24, 0x03),             # ld x24, 0(x5) -> MUST trap CAUSE_LOAD_ACCESS (5), mtval=0x1400!
        mailbox_store(),
    ]

    extra = {}
    for i, w in enumerate(handler):
        extra[TRAP_HANDLER + 4 * i] = w
    for i, w in enumerate(s_prog):
        extra[S_CODE + 4 * i] = w
    for i, w in enumerate(u_prog):
        extra[U_CODE + 4 * i] = w

    res = await run_core(dut, m_prog, extra_words=extra, stall=StallPattern(period=5, stall=1))
    res.assert_completed()

    # Zero traps during all 36 prefetch.{i,r,w} executions across M, S, and U!
    assert res.reg(25) == 0, f"Zicbop prefetch trapped in M/S/U! trap_count={res.reg(25)}"
    # Exact minstret += 1 per prefetch (+1 for the starting csrrs = 13) in all 3 modes!
    assert res.reg(11) == 13, f"M-mode Zicbop instret delta {res.reg(11)} != 13"
    assert res.reg(12) == 13, f"S-mode Zicbop instret delta {res.reg(12)} != 13"
    assert res.reg(13) == 13, f"U-mode Zicbop instret delta {res.reg(13)} != 13"
    # All hostile source registers and x0 untouched.
    assert res.reg(0) == 0
    for reg, addr in hostile_addrs.items():
        assert res.reg(reg) == (addr & MASK64), f"Zicbop modified x{reg}"
    # Trailing real load to PMP_DENIED_ADDR trapped cleanly (proving PMP was active!).
    assert res.reg(29) == 1, f"expected 1 trap from control load, got {res.reg(29)}"
    assert res.reg(26) == CAUSE_LOAD_ACCESS
    assert res.reg(27) == PMP_DENIED_ADDR
    assert res.reg(24) == 0
    # Zero bus commands ever touched any prefetch target (all commands strictly in [0, 0x1000))!
    assert len(res.writes) == 1 and res.writes[0][1] == 0x7F0
    assert all(cmd[2] < 0x1000 for cmd in res.command_log), (
        f"Zicbop prefetch emitted bus traffic outside code/mailbox: {res.command_log}"
    )


@cocotb.test()
async def zihintpause_never_asserts_order_req_while_fence_does(dut):
    """Exact PAUSE (0x0100000F) runs cleanly with order_ack=0 and 0 order_req; FENCE still orders."""
    # Sub-test A: order_ack is PERMANENTLY 0. Execute PAUSE in M, S, and U modes
    # (plus a 4-NOP vs 4-PAUSE cycle comparison and x16 preservation check).
    # If PAUSE asserted order_req or waited for order_ack, the core would hang!
    sentinel_x16 = 0xCAFE_BABE_1234_5678
    m_prog_a: list[int] = [
        *li_words(16, sentinel_x16),          # x16 matches PAUSE bits [24:20]=16!
        # Enable URO instret/cycle and allow S/U code+mailbox via PMP [0, 0x1000).
        addi(0x7, 0, 28),
        csrrw(0, CSR_MCOUNTEREN, 28),
        csrrw(0, CSR_SCOUNTEREN, 28),
        *li_words(28, 0x1000 >> 2),
        csrrw(0, CSR_PMPADDR0, 28),
        addi(0x0F, 0, 28),                    # TOR RWX
        csrrw(0, CSR_PMPCFG0, 28),
        # Measure 4x NOP cycles & instret.
        csrrs(1, CSR_MCYCLE, 0),
        nop(), nop(), nop(), nop(),
        csrrs(2, CSR_MCYCLE, 0),
        # Measure 4x PAUSE cycles, pc delta, and instret.
        csrrw(0, CSR_MINSTRET, 0),
        _auipc(3, 0),
        csrrs(4, CSR_MCYCLE, 0),
        ZIHINTPAUSE_ENCODING,
        ZIHINTPAUSE_ENCODING,
        ZIHINTPAUSE_ENCODING,
        ZIHINTPAUSE_ENCODING,
        csrrs(5, CSR_MCYCLE, 0),
        _auipc(6, 0),
        csrrs(7, CSR_MINSTRET, 0),
        # Drop to S-mode -> PAUSE -> drop to U-mode -> PAUSE -> mailbox.
        *li_words(28, S_CODE),
        csrrw(0, CSR_MEPC, 28),
        *li_words(28, 0x0800),
        csrrw(0, CSR_MSTATUS, 28),
        mret(),
    ]
    s_prog_a = [
        csrrs(8, CSR_INSTRET, 0),
        ZIHINTPAUSE_ENCODING,
        csrrs(9, CSR_INSTRET, 0),
        *li_words(28, U_CODE),
        csrrw(0, CSR_SEPC, 28),
        csrrw(0, CSR_SSTATUS, 0),
        sret(),
    ]
    u_prog_a = [
        csrrs(10, CSR_INSTRET, 0),
        ZIHINTPAUSE_ENCODING,
        csrrs(11, CSR_INSTRET, 0),
        mailbox_store(),
    ]

    bench_a = CoreBench(dut, read_latency=1)
    await bench_a.reset()
    dut.order_ack.value = 0  # Permanently low!
    bench_a.load_program(m_prog_a)
    bench_a.load_program(s_prog_a, base=S_CODE)
    bench_a.load_program(u_prog_a, base=U_CODE)
    for _ in range(4000):
        assert int(dut.order_req.value) == 0, (
            f"PAUSE asserted order_req at cycle {bench_a.cycle}!"
        )
        if await bench_a.step():
            break
    else:
        assert False, "PAUSE hung waiting on order_ack=0!"
    res_a = await bench_a.snapshot_result()
    res_a.assert_completed()
    nop_cycles = res_a.reg(2) - res_a.reg(1)
    pause_cycles = res_a.reg(5) - res_a.reg(4)
    assert pause_cycles == nop_cycles, (
        f"4x PAUSE took {pause_cycles} cycles vs 4x NOP {nop_cycles} cycles"
    )
    # Between _auipc(3, 0) and _auipc(6, 0): auipc + csrrs + 4*pause + csrrs = 7 insns = 28 B!
    assert (res_a.reg(6) - res_a.reg(3)) == 28, (
        f"PAUSE PC advance mismatch: {res_a.reg(6) - res_a.reg(3)} != 28"
    )
    # Between csrrw minstret=0 and csrrs x7: auipc + csrrs + 4*pause + csrrs + auipc = 8!
    assert res_a.reg(7) == 8, f"M-mode PAUSE minstret {res_a.reg(7)} != 8"
    assert (res_a.reg(9) - res_a.reg(8)) == 2, "S-mode PAUSE did not retire exactly 1"
    assert (res_a.reg(11) - res_a.reg(10)) == 2, "U-mode PAUSE did not retire exactly 1"
    assert res_a.reg(16) == sentinel_x16, "PAUSE clobbered x16"
    assert res_a.reg(0) == 0

    # Sub-test B: Verify PAUSE asserts 0 barriers while normal FENCE and every
    # 1-bit-adjacent MISC-MEM funct3=000 encoding STILL assert order_req, and
    # reserved MISC-MEM funct3=3 (0x0000300F / 0x0100300F) trap Illegal (cause 2)
    # without order_req!
    handler_b = [
        csrrs(20, CSR_MCAUSE, 0),
        addi(1, 29, 29),
        csrrs(21, CSR_MEPC, 0),
        addi(4, 21, 21),
        csrrw(0, CSR_MEPC, 21),
        mret(),
    ]
    fence_neighbors = [
        0x0330000F,  # fence rw, rw
        0x0000000F,  # fence (fm=0, pred=0, succ=0)
        0x8330000F,  # fence.tso
        0x0110000F,  # fence w, w (succ=1 != 0)
        0x1100000F,  # fm=1, pred=1, succ=0
        0x0100800F,  # rs1=1, pred=1, succ=0
        0x0100008F,  # rd=1, pred=1, succ=0
    ]
    prog_b = [
        *li_words(28, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 28),
        addi(0, 0, 29),
        ZIHINTPAUSE_ENCODING,  # 0 barriers
        ZIHINTPAUSE_ENCODING,  # 0 barriers
        *fence_neighbors,      # 7 barriers!
        0x0000300F,            # reserved MISC-MEM funct3=3 -> illegal trap 1 (0 barriers)
        0x0100300F,            # funct3=3 with pred=1 -> illegal trap 2 (0 barriers)
        ZIHINTPAUSE_ENCODING,  # 0 barriers
        mailbox_store(),
    ]
    bench_b = CoreBench(dut)
    await bench_b.reset()
    dut.order_ack.value = 0
    bench_b.load_program(prog_b)
    bench_b.load_program(handler_b, base=TRAP_HANDLER)
    barriers = 0
    for _ in range(4000):
        if int(dut.order_req.value):
            barriers += 1
            prev_cmds = bench_b.commands
            for _ in range(6):
                await bench_b.step()
                assert int(dut.order_req.value) == 1
                assert bench_b.commands == prev_cmds
            dut.order_ack.value = 1
            await bench_b.step()
            dut.order_ack.value = 0
        if await bench_b.step():
            break
    else:
        assert False, "Sub-test B did not reach completion"
    res_b = await bench_b.snapshot_result()
    res_b.assert_completed()
    assert barriers == len(fence_neighbors), (
        f"expected {len(fence_neighbors)} FENCE barriers (0 from PAUSE), observed {barriers}"
    )
    assert res_b.reg(29) == 2
    assert res_b.reg(20) == CAUSE_ILLEGAL

    # Sub-test C: PAUSE at top-of-32-bit-space (0xFFFF_FFFC) traps cause 1 (mtval=0x1_0000_0000)
    # without asserting order_req!
    handler_c = [
        csrrs(22, CSR_MCAUSE, 0),
        csrrs(23, CSR_MTVAL, 0),
        mailbox_store(),
    ]
    prog_c = [
        *li_words(28, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 28),
        *li_words(1, 0xFFFF_FFFC),
        jalr(0, 1, 0),
    ]
    bench_c = CoreBench(dut)
    await bench_c.reset()
    dut.order_ack.value = 0
    bench_c.load_program(prog_c)
    bench_c.load_program(handler_c, base=TRAP_HANDLER)
    bench_c.load_program([ZIHINTPAUSE_ENCODING], base=0xFFFF_FFFC)
    for _ in range(2000):
        assert int(dut.order_req.value) == 0, "top-of-memory PAUSE asserted order_req"
        if await bench_c.step():
            break
    else:
        assert False, "Sub-test C did not reach completion"
    res_c = await bench_c.snapshot_result()
    res_c.assert_completed()
    assert res_c.reg(22) == CAUSE_INSN_ACCESS
    assert res_c.reg(23) == 0x1_0000_0000


@cocotb.test(skip=not QEMU_USABLE)
async def qemu_differential_zihintntl_zicbop_zihintpause(dut):
    """Cross-check Zihintntl (32/16-bit), Zicbop prefetch.{i,r,w}, and Zihintpause against QEMU."""
    if not QEMU_USABLE:
        raise RuntimeError(QEMU_REASON)
    items: list[tuple[int, int]] = [
        (4, addi(0, 0, 2)),
        (4, addi(0, 0, 3)),
        (4, addi(17, 0, 4)),
        (4, addi(-9, 0, 5)),
        (4, lui(6, 0x84000)),                         # sign-extended unmapped/hostile pointer
        (4, addi(0x123, 0, 16)),                      # sentinel in x16
        (4, ZIHINTNTL_32["ntl.p1"]),
        (4, ZIHINTNTL_32["ntl.pall"]),
        (4, ZIHINTNTL_32["ntl.s1"]),
        (4, ZIHINTNTL_32["ntl.all"]),
        (2, ZIHINTNTL_16["c.ntl.p1"]),
        (2, ZIHINTNTL_16["c.ntl.pall"]),
        (2, ZIHINTNTL_16["c.ntl.s1"]),
        (2, ZIHINTNTL_16["c.ntl.all"]),
        (4, encode_zicbop("prefetch.i", 6, 0)),
        (4, encode_zicbop("prefetch.r", 6, 32)),
        (4, encode_zicbop("prefetch.w", 6, -32)),
        (4, encode_zicbop("prefetch.i", 0, -2048)),
        (4, ZIHINTPAUSE_ENCODING),
        (4, ZIHINTPAUSE_ENCODING),
        (4, addi(42, 4, 7)),
    ]
    body = _pack_stream(items)
    first_dump_pc = len(body)
    epilogue = _pack_stream([
        (4, addi(93, 0, 17)),
        (4, addi(0, 0, 10)),
        (4, lui(30, 2)),
        (4, addi(0x7F0, 30, 30)),
        (4, s_type(0, 0, 30, 3)),
        (4, 0x00000073),
    ])
    full_bytes = body + epilogue
    expected = qref.run_reference_bytes(
        full_bytes,
        first_dump_pc,
        cpu="rv64,c=true,zbb=true,a=true,zihintntl=true,zicbop=true,zihintpause=true",
    )
    res = await run_core(dut, [], program_bytes=full_bytes, completion_address=0x27F0)
    res.assert_completed()
    for idx in range(32):
        if idx in (10, 17, 30):
            continue
        assert res.reg(idx) == expected[idx], (
            f"Hints QEMU diff mismatch x{idx}: core={res.reg(idx):#018x}, qemu={expected[idx]:#018x}"
        )
