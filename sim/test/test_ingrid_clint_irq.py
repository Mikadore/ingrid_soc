"""Vertical-slice integration bench for CLINT mtime/mtimecmp and msip IRQs.

DUT: ``ingrid_boot_slice_sim`` (real Spade core wrapper, bring-up, mailbox,
UART, and real 40 MHz CLINT at 0x20200). Boots a small RV64I payload through
the real bootloader handoff and verifies end-to-end:

1. ``MTIME`` advances as read by the core through the Avalon-MM fabric;
2. ``WFI`` wakes on ``MTIMECMP`` timer interrupt (mcause = 0x8000...0007)
   and the handler disarms ``MTIMECMP`` to clear ``mip.MTIP``;
3. ``MSIP = 1`` delivers the machine software interrupt (mcause = 0x8000...0003)
   through ``WFI`` and the handler clears ``MSIP = 0`` to drop ``mip.MSIP``;
4. when both ``MSIP`` and ``MTIMECMP`` are simultaneously pending before
   enabling ``mstatus.MIE``, software interrupt (cause 3) takes priority over
   timer interrupt (cause 7), and both are delivered cleanly in order.
"""

from __future__ import annotations

import cocotb
from cocotb.triggers import RisingEdge

from sim.test.spade_core_harness import (
    b_type,
    csrrc,
    csrrs,
    csrrw,
    i_type,
    jal,
    lui,
    mret,
    nop,
    r_type,
    s_type,
    u_type,
    wfi,
)
from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    CLINT_BASE,
    PAYLOAD_BASE,
    RESULT_ACCEPTED,
)

LOG_BASE = 0x4100
HANDLER_OFFSET = 0x100
CAUSE_MSIP = 0x8000000000000003
CAUSE_MTIP = 0x8000000000000007
DONE_MAGIC = 0x434C494E544F4B21  # "CLINTOK!"


def _addi(imm: int, rs1: int, rd: int) -> int:
    return i_type(imm, rs1, 0, rd, 0x13)


def _add(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0, rs2, rs1, 0, rd, 0x33)


def _ld(offset: int, rs1: int, rd: int) -> int:
    return i_type(offset, rs1, 3, rd, 0x03)


def _sd(offset: int, rs2: int, rs1: int) -> int:
    return s_type(offset, rs2, rs1, 3)


def _beq(offset: int, rs1: int, rs2: int) -> int:
    return b_type(offset, rs2, rs1, 0)


def _nop_pad(words: list[int], target_index: int) -> None:
    while len(words) < target_index:
        words.append(nop())


def _build_program() -> bytes:
    """Assemble the CLINT timer/software/priority test payload.

    Log layout at LOG_BASE (0x4100):
      +0x00: t0 (first MTIME read)
      +0x08: t1 (second MTIME read, must be > t0)
      +0x10: trap_count (expected 4: timer, software, software-prio, timer-prio)
      +0x18: cause[0] (expected CAUSE_MTIP)
      +0x20: cause[1] (expected CAUSE_MSIP)
      +0x28: cause[2] (expected CAUSE_MSIP -- software beats timer)
      +0x30: cause[3] (expected CAUSE_MTIP -- timer delivered second)
      +0x38: post-service mip snapshot after final trap (expected 0)
      +0x40: DONE_MAGIC
      +0x48: t_before_wfi (MTIME captured before scheduling timer + WFI)
      +0x50: scheduled_mtimecmp (t_before_wfi + 200)
      +0x58: t_in_timer_handler (MTIME read inside the first timer trap handler)
    """
    main: list[int] = []
    # x5 = CLINT_BASE (0x20200), x15 = LOG_BASE (0x4100), x16 = trap_count (0)
    main.append(lui(5, CLINT_BASE >> 12))
    main.append(_addi(CLINT_BASE & 0xFFF, 5, 5))
    main.append(lui(15, LOG_BASE >> 12))
    main.append(_addi(LOG_BASE & 0xFFF, 15, 15))
    main.append(_addi(0, 0, 16))

    # mtvec = PAYLOAD_BASE + HANDLER_OFFSET (PC-relative auipc avoids RV64 lui sign-extension at 0x8000_0000)
    mtvec_pc_offset = len(main) * 4
    main.append(u_type(0, 6, 0x17))  # auipc x6, 0 -> current PC
    main.append(_addi(HANDLER_OFFSET - mtvec_pc_offset, 6, 6))
    main.append(csrrw(0, 0x305, 6))

    # 1. Read MTIME twice and log t0, t1.
    main.append(_ld(0x08, 5, 7))
    main.append(_sd(0x00, 7, 15))
    main.append(_ld(0x08, 5, 8))
    main.append(_sd(0x08, 8, 15))

    # Enable mie.MSIE (bit 3) and mie.MTIE (bit 7) -> 0x88.
    main.append(_addi(0x88, 0, 9))
    main.append(csrrs(0, 0x304, 9))

    # 2. Schedule MTIMECMP = mtime + 200 (large enough that WFI genuinely waits
    #    for MTIME to advance), enable mstatus.MIE, and execute WFI.
    main.append(_ld(0x08, 5, 7))
    main.append(_sd(0x48, 7, 15))     # log t_before_wfi
    main.append(_addi(200, 7, 7))
    main.append(_sd(0x50, 7, 15))     # log scheduled_mtimecmp
    main.append(_sd(0x10, 7, 5))
    main.append(_addi(8, 0, 9))
    main.append(csrrs(0, 0x300, 9))
    main.append(wfi())

    # 3. Clear mstatus.MIE, raise MSIP = 1, verify WFI wakes on locally-enabled
    #    MSIP with MIE=0 (resuming at pc+4), then enable mstatus.MIE to take
    #    the software interrupt (cause 3).
    main.append(_addi(8, 0, 9))
    main.append(csrrc(0, 0x300, 9))  # clear mstatus.MIE
    main.append(_addi(1, 0, 10))
    main.append(_sd(0x00, 10, 5))    # MSIP = 1
    main.append(wfi())               # wakes immediately on (mie & mip) != 0
    main.append(csrrs(0, 0x300, 9))  # set mstatus.MIE -> takes CAUSE_MSIP
    main.append(nop())

    # 4. Priority check: mask mstatus.MIE, arm BOTH MSIP=1 and MTIMECMP=0
    #    (so both mip.MSIP and mip.MTIP are asserted together), then re-enable
    #    mstatus.MIE and wait for both traps to fire in priority order.
    main.append(csrrc(0, 0x300, 9))  # clear mstatus.MIE
    main.append(_sd(0x10, 0, 5))     # MTIMECMP = 0 (mtime >= 0 -> MTIP=1)
    main.append(_sd(0x00, 10, 5))    # MSIP = 1 (-> MSIP=1)
    main.append(csrrs(0, 0x300, 9))  # set mstatus.MIE: MSIP fires first, then MTIP
    main.append(nop())
    main.append(nop())

    # Record final trap_count, final mip, and DONE_MAGIC, then park.
    main.append(_sd(0x10, 16, 15))
    main.append(csrrs(11, 0x344, 0))  # mip
    main.append(_sd(0x38, 11, 15))
    # Load exact 64-bit DONE_MAGIC (0x434C494E544F4B21) and store at +0x40.
    main.append(lui(12, 0x434C5))     # 0x434C5000
    main.append(_addi(-0x6B2, 12, 12))  # 0x434C494E
    main.append(i_type(32, 12, 1, 12, 0x13))  # slli x12, x12, 32 -> 0x434C494E_00000000
    main.append(lui(13, 0x544F5))     # 0x544F5000
    main.append(_addi(-0x4DF, 13, 13))  # 0x544F4B21
    main.append(r_type(0, 13, 12, 6, 12, 0x33))  # or x12, x12, x13 -> DONE_MAGIC
    main.append(_sd(0x40, 12, 15))
    main.append(jal(0, 0))

    handler_index = HANDLER_OFFSET // 4
    _nop_pad(main, handler_index)

    # Handler at 0x8100:
    # - reads mcause into x20
    # - stores mcause at LOG_BASE + 0x18 + 8 * x16
    # - increments x16
    # - if mcause == CAUSE_MSIP (bit 2 clear -> (mcause & 0xF) == 3), clears MSIP=0
    #   else disarms MTIMECMP = -1 (0xFFFFFFFFFFFFFFFF)
    # - returns via MRET
    h: list[int] = []
    h.append(csrrs(20, 0x342, 0))             # x20 = mcause
    h.append(i_type(3, 16, 1, 21, 0x13))      # x21 = x16 << 3
    h.append(_add(21, 15, 21))                # x21 = LOG_BASE + 8 * x16
    h.append(_sd(0x18, 20, 21))               # log cause[x16]
    h.append(_addi(1, 16, 16))                # x16 += 1
    h.append(i_type(0xF, 20, 7, 22, 0x13))    # x22 = mcause & 0xF
    h.append(_addi(3, 0, 23))                 # x23 = 3 (MSIP)
    branch_to_timer = len(h)
    h.append(b_type(12, 23, 22, 1))           # bne x22, x23, +12 (timer path)
    # Software interrupt path: clear MSIP = 0
    h.append(_sd(0x00, 0, 5))
    h.append(mret())
    # Timer interrupt path: capture MTIME on the first trap (x16 == 1), then
    # disarm MTIMECMP = -1 and return via MRET.
    assert len(h) - branch_to_timer == 3
    h.append(_addi(1, 0, 25))
    h.append(b_type(12, 25, 16, 1))           # bne x16, 1, +12 (skip log on 2nd timer IRQ)
    h.append(_ld(0x08, 5, 24))                # x24 = current MTIME
    h.append(_sd(0x58, 24, 15))               # log t_in_timer_handler
    h.append(_addi(-1, 0, 24))
    h.append(_sd(0x10, 24, 5))
    h.append(mret())

    program = main[:handler_index] + h
    return b"".join(word.to_bytes(4, "little") for word in program)


@cocotb.test()
async def clint_timer_software_wfi_and_priority(dut):
    payload = _build_program()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=payload)
    await bench.reset()
    await bench.release_core()

    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(payload),
        seq=1,
    )
    result = await bench.wait_result(1)
    assert result["result"] == RESULT_ACCEPTED, result
    await bench.wait_pending_clear()

    # Wait for the payload to record DONE_MAGIC after all 4 interrupts complete.
    for _ in range(10000):
        if bench.responder.mem.read_word64(LOG_BASE + 0x40) == DONE_MAGIC:
            break
        await RisingEdge(dut.clk40)
    else:
        raise AssertionError(
            "CLINT payload did not reach DONE_MAGIC; "
            f"trap_count={bench.responder.mem.read_word64(LOG_BASE + 0x10)}, "
            f"causes={[hex(bench.responder.mem.read_word64(LOG_BASE + 0x18 + 8 * i)) for i in range(4)]}"
        )

    t0 = bench.responder.mem.read_word64(LOG_BASE + 0x00)
    t1 = bench.responder.mem.read_word64(LOG_BASE + 0x08)
    trap_count = bench.responder.mem.read_word64(LOG_BASE + 0x10)
    causes = [
        bench.responder.mem.read_word64(LOG_BASE + 0x18 + 8 * i)
        for i in range(4)
    ]
    final_mip = bench.responder.mem.read_word64(LOG_BASE + 0x38)
    t_before_wfi = bench.responder.mem.read_word64(LOG_BASE + 0x48)
    scheduled_mtimecmp = bench.responder.mem.read_word64(LOG_BASE + 0x50)
    t_in_timer_handler = bench.responder.mem.read_word64(LOG_BASE + 0x58)

    assert t1 > t0, f"MTIME did not advance across consecutive reads: t0={t0}, t1={t1}"
    assert scheduled_mtimecmp == t_before_wfi + 200
    assert t_in_timer_handler >= scheduled_mtimecmp, (
        f"timer handler ran before scheduled MTIMECMP: "
        f"t_in_handler={t_in_timer_handler}, scheduled={scheduled_mtimecmp}"
    )
    assert trap_count == 4, f"expected 4 traps, got {trap_count}"
    assert causes == [CAUSE_MTIP, CAUSE_MSIP, CAUSE_MSIP, CAUSE_MTIP], (
        f"unexpected interrupt order: {[hex(c) for c in causes]}"
    )
    assert final_mip == 0, f"expected mip == 0 after servicing all IRQs, got {final_mip:#x}"
    assert int(dut.clint_irq_software.value) == 0
    assert int(dut.clint_irq_timer.value) == 0
    assert bench.responder.clint_commands, "expected CLINT MMIO commands on the fabric"
