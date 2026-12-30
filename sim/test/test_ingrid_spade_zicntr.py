"""Whole-core Cocotb verification of Zicntr base counters on `ingrid_spade_core`.

Covers:
  1. mcycle (0xB00) counting across stalls/WFI and exact minstret (0xB02)
     accounting (1 per committed instruction across ALU/CSR/mem/MDU/MRET/SRET/
     completed WFI; 0 on traps/exceptions/interrupts; 0 double-count on stalls).
  2. M-mode write priority on mcycle and minstret (write wins over +1).
  3. mcountinhibit (0x320, mask 0x5): CY/IR freeze counters while `time` (0xC01)
     is NEVER inhibited and reads live `mtime_value`.
  4. mcounteren (0x306, mask 0x7) & scounteren (0x106, mask 0x7) gating for
     URO cycle (0xC00), time (0xC01), instret (0xC02) across M/S/U, URO RO
     write traps (cause 2), and unsupported gap / RV32 *h rejection (cause 2).
"""

from __future__ import annotations

import cocotb

from sim.ref.reference import (
    CAUSE_ILLEGAL,
    CSR_CYCLE,
    CSR_INSTRET,
    CSR_MCAUSE,
    CSR_MCOUNTEREN,
    CSR_MCOUNTINHIBIT,
    CSR_MCYCLE,
    CSR_MEPC,
    CSR_MIE,
    CSR_MINSTRET,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_PMPCFG0,
    CSR_PMPADDR0,
    CSR_SCOUNTEREN,
    CSR_SEPC,
    CSR_SSTATUS,
    CSR_TIME,
    MASK64,
    MIE_MSIE,
    MSTATUS_MIE_BIT,
)
from sim.test.spade_core_harness import (
    CoreBench,
    StallPattern,
    addi,
    csrrs,
    csrrw,
    csrrwi,
    i_type,
    lui,
    mailbox_store,
    mret,
    r_type,
    run_core,
    s_type,
    sret,
    wfi,
)

OP = 0x33
LOAD = 0x03
STORE = 0x23
TRAP_HANDLER = 0x400
S_CODE = 0x800
U_CODE = 0xC00


def _li32(rd: int, value: int) -> list[int]:
    lo = value & 0xFFF
    hi = (value >> 12) & 0xFFFFF
    if lo >= 0x800:
        hi = (hi + 1) & 0xFFFFF
        lo -= 0x1000
    return [lui(rd, hi), addi(lo, rd, rd)]


def _trap_skip_handler(count_reg: int, last_cause_reg: int) -> list[int]:
    """M-mode trap handler: increments count_reg, records mcause, advances mepc+=4, MRET."""
    return [
        csrrs(last_cause_reg, CSR_MCAUSE, 0),
        addi(1, count_reg, count_reg),
        csrrs(28, CSR_MEPC, 0),
        addi(4, 28, 28),
        csrrw(0, CSR_MEPC, 28),
        mret(),
    ]


@cocotb.test()
async def mcycle_minstret_exact_accounting_write_priority_and_inhibit(dut):
    """Verify exact minstret=1/insn under bus stalls, M-write priority, and mcountinhibit."""
    # Sequence after writing minstret=0x100:
    #   1. csrrs x1, minstret, x0   (reads 0x100 because write won over +1! then retires -> 0x101)
    #   2. addi  x2, x0, 7          (retires -> 0x102)
    #   3. mul   x3, x2, x2         (MDU multi-cycle, retires -> 0x103)
    #   4. sw    x3, 0x200(x0)      (store under stall, retires -> 0x104)
    #   5. lw    x4, 0x200(x0)      (load under stall, retires -> 0x105)
    #   6. csrrs x5, minstret, x0   (reads 0x105! retires -> 0x106)
    # Then execute an illegal instruction (0x00000000) caught by trap handler:
    #   - Illegal instruction traps (0 retire!)
    #   - Handler runs 6 instructions (csrrs, addi, csrrs, addi, csrrw, mret -> +6 retires -> 0x10C)
    #   - Next csrrs x6, minstret, x0 reads 0x10C!
    # Then write mcycle=0x5000, read x7=mcycle (must be 0x5000 + small positive delta, write won!).
    # Then set mcountinhibit=0xFFFFFFFF (WARL->0x5), run 3 instructions, read minstret/mcycle frozen,
    # while `time` (0xC01) STILL advances live with mtime_value!
    prog = [
        *_li32(10, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 10),
        addi(0, 0, 29),                      # x29 = trap count = 0
        addi(0x100, 0, 11),
        csrrw(0, CSR_MINSTRET, 11),          # write minstret = 0x100 (wins over +1!)
        csrrs(1, CSR_MINSTRET, 0),           # x1 == 0x100
        addi(7, 0, 2),                       # +1
        r_type(0b0000001, 2, 2, 0b000, 3, OP),  # mul x3, x2, x2 (+1)
        s_type(0x200, 3, 0, 2, STORE),       # sw (+1)
        i_type(0x200, 0, 2, 4, LOAD),        # lw (+1)
        csrrs(5, CSR_MINSTRET, 0),           # x5 == 0x105 (retires -> 0x106)
        0x00000000,                          # illegal -> 0 retire; handler retires 6 insns -> 0x10C
        csrrs(6, CSR_MINSTRET, 0),           # x6 == 0x10C (retires -> 0x10D)
        # Write mcycle = 0x5000 and immediately read it back.
        *_li32(12, 0x5000),
        csrrw(0, CSR_MCYCLE, 12),
        csrrs(7, CSR_MCYCLE, 0),             # x7 >= 0x5000 and < 0x5040 (proves write won!)
        # Freeze CY and IR via mcountinhibit = ~0 -> WARL 0x5.
        addi(-1, 0, 13),
        csrrw(0, CSR_MCOUNTINHIBIT, 13),
        csrrs(8, CSR_MCOUNTINHIBIT, 0),      # x8 == 0x5 (TM bit1 & HPM hardwired 0)
        csrrs(9, CSR_MCYCLE, 0),
        csrrs(14, CSR_MINSTRET, 0),
        csrrs(15, CSR_TIME, 0),              # time BEFORE delay
        addi(1, 0, 16),
        addi(2, 16, 16),
        addi(3, 16, 16),
        csrrs(17, CSR_MCYCLE, 0),            # frozen == x9
        csrrs(18, CSR_MINSTRET, 0),          # frozen == x14
        csrrs(19, CSR_TIME, 0),              # NOT inhibited: x19 > x15!
        csrrw(0, CSR_MCOUNTINHIBIT, 0),      # re-enable
        mailbox_store(),
    ]
    extra = {}
    for i, w in enumerate(_trap_skip_handler(29, 30)):
        extra[TRAP_HANDLER + 4 * i] = w

    result = await run_core(
        dut,
        prog,
        extra_words=extra,
        stall=StallPattern(period=3, stall=1),
        read_latency=2,
        mtime_fn=lambda cyc: 0x1000_0000 + cyc * 3,
    )
    result.assert_completed()
    assert result.reg(1) == 0x100, f"minstret write priority failed: got {result.reg(1):#x}"
    assert result.reg(3) == 49 and result.reg(4) == 49
    assert result.reg(5) == 0x105, f"minstret count mismatch: got {result.reg(5):#x}"
    assert result.reg(29) == 1 and result.reg(30) == CAUSE_ILLEGAL
    assert result.reg(6) == 0x10C, f"minstret after trap+handler mismatch: got {result.reg(6):#x}"
    assert 0x5000 < result.reg(7) < 0x5040, f"mcycle write failed: got {result.reg(7):#x}"
    assert result.reg(8) == 0x5, f"mcountinhibit WARL failed: got {result.reg(8):#x}"
    assert result.reg(17) == result.reg(9), "mcycle was not frozen by mcountinhibit.CY"
    assert result.reg(18) == result.reg(14), "minstret was not frozen by mcountinhibit.IR"
    assert result.reg(19) > result.reg(15), "time CSR must never be inhibited"


@cocotb.test()
async def wfi_retires_exactly_once_and_mcycle_keeps_counting(dut):
    """Completed WFI increments minstret by exactly 1 (never per stalled cycle), while mcycle counts."""
    prog = [
        addi(0, 0, 1),
        csrrw(0, CSR_MSTATUS, 0),            # MIE=0 (wake resumes at pc+4 without trap)
        addi(MIE_MSIE, 0, 2),
        csrrw(0, CSR_MIE, 2),
        csrrw(0, CSR_MINSTRET, 0),
        csrrs(10, CSR_MCYCLE, 0),            # +1 (0->1)
        wfi(),                               # stalls many cycles, retires ONCE (+1 -> 2)
        csrrs(11, CSR_MCYCLE, 0),            # reads mcycle after WFI
        csrrs(12, CSR_MINSTRET, 0),          # must read 3 (1+1+1)!
        mailbox_store(),
    ]
    bench = CoreBench(dut)
    await bench.reset()
    bench.load_program(prog)
    for cyc in range(600):
        # Hold irq_software low for 80 cycles so WFI stalls >= 40 cycles, then wake!
        if await bench.step(irq_software=1 if cyc >= 80 else 0):
            break
    res = await bench.snapshot_result()
    res.assert_completed()
    assert res.reg(12) == 3, f"WFI double-counted or missed minstret: {res.reg(12)}"
    assert (res.reg(11) - res.reg(10)) >= 40, f"mcycle did not count during WFI: {res.reg(11) - res.reg(10)}"


@cocotb.test()
async def counteren_gating_uro_ro_traps_and_unsupported_hpm_rejections(dut):
    """Verify mcounteren/scounteren gating in M/S/U, URO RO write traps, and HPM/*h traps."""
    # Allow S/U full RWX via PMP entry 0 NAPOT covering 4 GiB.
    m_prog = [
        *_li32(10, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 10),
        addi(-1, 0, 11),
        csrrw(0, CSR_PMPADDR0, 11),
        addi(0x1F, 0, 12),                   # NAPOT + RWX
        csrrw(0, CSR_PMPCFG0, 12),
        # Check WARL masks on mcounteren/scounteren.
        csrrw(0, CSR_MCOUNTEREN, 11),
        csrrs(1, CSR_MCOUNTEREN, 0),         # x1 == 0x7
        csrrw(0, CSR_SCOUNTEREN, 11),
        csrrs(2, CSR_SCOUNTEREN, 0),         # x2 == 0x7
        # M-mode URO writes trap Illegal (cause 2); unsupported gap/*h CSRs trap cause 2.
        addi(0, 0, 29),                      # x29 = trap counter
        csrrw(0, CSR_CYCLE, 11),             # trap 1 (RO write)
        csrrw(0, CSR_TIME, 11),              # trap 2 (RO write)
        csrrw(0, CSR_INSTRET, 11),           # trap 3 (RO write)
        csrrs(0, 0xB01, 0),                  # trap 4 (reserved 0xB01 unsupported)
        csrrs(0, 0xC20, 0),                  # trap 5 (0xC20 past hpmcounter31 unsupported)
        csrrs(0, 0xC80, 0),                  # trap 6 (RV32 cycleh unsupported)
        csrrs(0, 0xC81, 0),                  # trap 7 (RV32 timeh unsupported)
        csrrs(0, 0xB80, 0),                  # trap 8 (RV32 mcycleh unsupported)
        # Configure mcounteren = 0x2 (TM only), scounteren = 0x3 (CY|TM).
        addi(0x2, 0, 13),
        csrrw(0, CSR_MCOUNTEREN, 13),
        addi(0x3, 0, 14),
        csrrw(0, CSR_SCOUNTEREN, 14),
        # Enter S-mode at S_CODE via MRET (MPP=S = 0x0800).
        *_li32(15, S_CODE),
        csrrw(0, CSR_MEPC, 15),
        *_li32(16, 0x0800),
        csrrw(0, CSR_MSTATUS, 16),
        mret(),
    ]
    # S-mode code:
    #   - time (0xC01) ALLOWED -> x3 == live mtime_value!
    #   - cycle (0xC00) & instret (0xC02) TRAPPED (mcounteren=0x2) -> +2 traps (9, 10)
    #   - mcycle (0xB00) TRAPPED (M-only) -> +1 trap (11)
    #   - enter U-mode at U_CODE via SRET (SPP=0)
    s_prog = [
        csrrs(3, CSR_TIME, 0),               # allowed!
        csrrs(4, CSR_CYCLE, 0),              # trap 9
        csrrs(5, CSR_INSTRET, 0),            # trap 10
        csrrs(6, CSR_MCYCLE, 0),             # trap 11
        *_li32(15, U_CODE),
        csrrw(0, CSR_SEPC, 15),
        csrrw(0, CSR_SSTATUS, 0),            # SPP=0 -> U-mode
        sret(),
    ]
    # U-mode code (mcounteren=0x2, scounteren=0x3 -> only TM allowed):
    #   - time (0xC01) ALLOWED -> x7
    #   - cycle (0xC00) TRAPPED (mcounteren[0]==0) -> trap 12
    #   - instret (0xC02) TRAPPED -> trap 13
    #   - scounteren (0x106) TRAPPED (S-only) -> trap 14
    u_prog = [
        csrrs(7, CSR_TIME, 0),               # allowed!
        csrrs(8, CSR_CYCLE, 0),              # trap 12
        csrrs(9, CSR_INSTRET, 0),            # trap 13
        csrrs(18, CSR_SCOUNTEREN, 0),        # trap 14
        mailbox_store(),
    ]
    extra = {}
    for i, w in enumerate(_trap_skip_handler(29, 30)):
        extra[TRAP_HANDLER + 4 * i] = w
    for i, w in enumerate(s_prog):
        extra[S_CODE + 4 * i] = w
    for i, w in enumerate(u_prog):
        extra[U_CODE + 4 * i] = w

    result = await run_core(
        dut,
        m_prog,
        extra_words=extra,
        mtime_fn=lambda cyc: 0xABCD_0000 + cyc,
    )
    result.assert_completed()
    assert result.reg(1) == 0x7 and result.reg(2) == 0x7
    assert result.reg(29) == 14, f"expected 14 illegal traps, got {result.reg(29)}"
    assert result.reg(30) == CAUSE_ILLEGAL
    assert 0xABCD_0000 < result.reg(3) < result.reg(7), (
        f"live mtime_value mismatch: S={result.reg(3):#x}, U={result.reg(7):#x}"
    )
