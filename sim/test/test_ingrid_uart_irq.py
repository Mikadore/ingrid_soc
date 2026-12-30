"""Integration simulation: simultaneous mailbox + UART external IRQs.

DUT: ``ingrid_boot_slice_sim`` with the real core wrapper, mailbox, and UART
on separate/related clocks (mailbox 50 -> 40 MHz crossing modeled by the
three-stage IRQ crosser; UART in the 40 MHz core domain). A small RV64I test
payload is booted through the normal bootloader handoff, then:

1. enables UART RX-not-empty IRQ and mie.MEIE, and polls until both
   UART STATUS.RX_READY and mailbox IRQ_STATUS.PENDING are true (mstatus.MIE
   is still 0, so no trap is taken yet);
2. enables mstatus.MIE; the combined external interrupt fires with both
   sources asserted at the same time;
3. its handler records the observed source state, services both sources
   (mailbox ACK for the pending sequence and one UART DATA read), records
   that both pending conditions cleared, and returns via MRET.

The bench drives one 8N1 frame on the fabric UART RX pin, rings a second
mailbox doorbell, and checks the handler's observations and the dropped IRQ
levels after both sides are serviced.
"""

from __future__ import annotations

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from sim.test.spade_core_harness import (
    b_type,
    csrrc,
    csrrw,
    csrrs,
    i_type,
    jal,
    lui,
    mret,
    nop,
    r_type,
    s_type,
    slli,
    srli,
    u_type,
)
from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    PAYLOAD_BASE,
    UART_BIT_PERIOD_PS,
)

LOG_BASE = 0x4100
HANDLER_OFFSET = 0x100
EXPECTED_CAUSE = 0x800000000000000B  # machine external interrupt


def _addi(imm: int, rs1: int, rd: int) -> int:
    return i_type(imm, rs1, 0, rd, 0x13)


def _andi(imm: int, rs1: int, rd: int) -> int:
    return i_type(imm, rs1, 7, rd, 0x13)


def _or(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0, rs2, rs1, 6, rd, 0x33)


def _and(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0, rs2, rs1, 7, rd, 0x33)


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
    """Assemble the tiny polling/handler payload into a raw image."""
    # Register conventions: x5=0x20000 mailbox, x6=0x20100 UART,
    # x15=LOG_BASE; x7-x14 scratch.
    main: list[int] = []
    # mtvec = PAYLOAD_BASE + HANDLER_OFFSET (PC-relative auipc avoids RV64 lui sign-extension at 0x8000_0000)
    mtvec_pc_offset = len(main) * 4
    main.append(u_type(0, 5, 0x17))  # auipc x5, 0 -> current PC
    main.append(_addi(HANDLER_OFFSET - mtvec_pc_offset, 5, 5))
    main.append(csrrw(0, 0x305, 5))
    # UART IRQ_ENABLE = RX_READY (bit 0)
    main.append(_addi(1, 0, 7))
    main.append(lui(5, 0x20))
    main.append(_addi(0x100, 5, 6))
    main.append(_sd(0x10, 7, 6))
    # mie.MEIE (bit 11) = 1; mstatus.MIE remains 0 while polling
    main.append(_addi(1, 0, 8))
    main.append(slli(8, 8, 11))
    main.append(csrrs(0, 0x304, 8))
    loop_uart = len(main)
    main.append(_ld(0x08, 6, 9))  # UART STATUS
    main.append(_andi(1, 9, 9))
    main.append(_beq((loop_uart - len(main)) * 4, 9, 0))
    main.append(_ld(0x38, 5, 10))  # mailbox IRQ_STATUS
    main.append(_andi(1, 10, 10))
    main.append(_beq((loop_uart - len(main)) * 4, 10, 0))
    # Both sources are now pending; enable MIE and park until the trap.
    main.append(_addi(8, 0, 11))
    main.append(csrrs(0, 0x300, 11))
    main.append(jal(0, 0))

    handler_index = HANDLER_OFFSET // 4
    _nop_pad(main, handler_index)

    h: list[int] = []
    h.append(lui(15, 0x4))
    h.append(_addi(0x100, 15, 15))  # x15 = LOG_BASE 0x4100
    h.append(csrrs(9, 0x342, 0))  # mcause (stored last as the done marker)
    h.append(lui(5, 0x20))  # x5 = mailbox base
    h.append(_addi(0x100, 5, 6))  # x6 = UART base
    # Observe both source conditions before servicing.
    h.append(_ld(0x38, 5, 11))  # mailbox PENDING word
    h.append(_andi(1, 11, 11))
    h.append(_ld(0x18, 6, 10))  # UART IRQ_PENDING
    h.append(_ld(0x10, 6, 7))  # UART IRQ_ENABLE
    h.append(_and(10, 10, 7))  # active UART pending bits
    h.append(slli(7, 10, 1))  # flags bit1 = any UART active
    h.append(_or(8, 11, 7))  # flags bit0 = mailbox pending
    h.append(_sd(0, 8, 15))
    # Service mailbox: ACK the pending sequence (2 << 32).
    h.append(_addi(2, 0, 13))
    h.append(slli(13, 13, 32))
    h.append(_sd(0x40, 13, 5))
    # Service UART: pop the received byte and record it.
    h.append(_ld(0, 6, 12))
    h.append(_sd(8, 12, 15))
    # Observe post-service source state (must be zero for both).
    h.append(_ld(0x18, 6, 10))
    h.append(_ld(0x10, 6, 7))
    h.append(_and(10, 10, 7))
    h.append(_ld(0x38, 5, 11))
    h.append(_andi(1, 11, 11))
    h.append(slli(7, 10, 1))
    h.append(_or(8, 11, 7))
    h.append(_sd(16, 8, 15))
    h.append(_sd(24, 9, 15))
    h.append(mret())

    program = main[:handler_index] + h
    return b"".join(word.to_bytes(4, "little") for word in program)


async def _drive_uart_rx(dut, byte: int) -> None:
    await FallingEdge(dut.clk40)
    dut.uart_rx.value = 0
    await Timer(UART_BIT_PERIOD_PS, unit="ps")
    for bit in range(8):
        dut.uart_rx.value = (byte >> bit) & 1
        await Timer(UART_BIT_PERIOD_PS, unit="ps")
    dut.uart_rx.value = 1
    await Timer(UART_BIT_PERIOD_PS, unit="ps")


@cocotb.test()
async def simultaneous_mailbox_and_uart_irq_serviced_until_clear(dut):
    payload = _build_program()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=payload)
    await bench.reset()
    await bench.release_core()

    # Boot the custom payload through the bootloader (seq=1).
    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(payload),
        seq=1,
    )
    result = await bench.wait_result(1)
    assert result["result"] == 1, f"custom payload was not accepted: {result}"
    await bench.wait_pending_clear()

    # Deliver one UART RX frame (payload polling will observe RX_READY).
    uart_byte = 0x5A
    await _drive_uart_rx(dut, uart_byte)

    # Ring the mailbox with seq=2 while the payload is still holding MIE=0.
    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(payload),
        seq=2,
    )

    # Wait for the payload handler to record mcause (proves the trap ran).
    for _ in range(20000):
        if bench.responder.mem.read_word64(LOG_BASE + 24) == EXPECTED_CAUSE:
            break
        await Timer(20, unit="ns")
    else:
        raise AssertionError(
            "combined IRQ handler never completed; "
            f"flags={bench.responder.mem.read_word64(LOG_BASE):#x} "
            f"mcause={bench.responder.mem.read_word64(LOG_BASE + 24):#x} "
            f"irq_vector={int(dut.irq_external_vector.value)}"
        )

    observed = bench.responder.mem.read_word64(LOG_BASE)
    received = bench.responder.mem.read_word64(LOG_BASE + 8)
    post = bench.responder.mem.read_word64(LOG_BASE + 16)
    mcause = bench.responder.mem.read_word64(LOG_BASE + 24)
    assert observed == 3, (
        f"handler must observe both mailbox (bit0) and UART (bit1): {observed:#x}"
    )
    assert received == uart_byte, f"received UART byte {received:#x} != {uart_byte:#x}"
    assert post == 0, f"pending sources remained after service: {post:#x}"
    assert mcause == EXPECTED_CAUSE

    # Both external IRQ levels must drop and stay low (no re-entry storm).
    for _ in range(16):
        await RisingEdge(dut.clk40)
    assert int(dut.mailbox_irq.value) == 0
    assert int(dut.uart_irq.value) == 0
    assert int(dut.irq_external_vector.value) == 0
    assert await bench.mbox.read64(0x38) & 1 == 0
