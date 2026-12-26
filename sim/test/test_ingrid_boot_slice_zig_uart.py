"""Vertical-slice simulation of the committed Zig UART demo payload.

DUT: ``ingrid_boot_slice_sim`` (bootloader is embedded as usual; the HPS
stages the linked Zig UART payload ``build/sw/uart-payload/uart-payload.bin``).
Reuses the boot-slice bench/responder from ``test_ingrid_boot_slice.py`` so
the modeled RAM/mailbox/crossing contract is identical; only the staged
payload image differs.

The bench prefills payload memory after the staged image (including the
payload's .bss range) with 0xAA before releasing the core. A successful run
proves the Zig startup cleared .bss (the counter must start near zero, not
at the prefilled sentinel), preserved the handoff stack pointer, published
the RESULT magic, and keeps advancing the counter.
"""

from __future__ import annotations

from pathlib import Path

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer, with_timeout

from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    PAYLOAD_BASE,
    PAYLOAD_END,
    RESULT,
    RESULT_ACCEPTED,
    RESULT_REJECTED,
    REASONS,
    _decode_reason,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_UART_BANNER = b"INGRID\r\n"
BIT_PERIOD_NS = 16 * 22 * 25  # fixed UART divisor 22 at 40 MHz


async def _capture_uart_bytes(dut, count: int) -> bytes:
    """Decode ``count`` 8N1 frames from the JTAG/bench-visible UART TX pin."""
    tx = dut.uart_tx
    received = bytearray()
    for _ in range(count):
        await FallingEdge(tx)
        # First data bit center is 1.5 bit periods after the start transition.
        await Timer((3 * BIT_PERIOD_NS) // 2, unit="ns")
        value = 0
        for bit in range(8):
            if int(tx.value):
                value |= 1 << bit
            await Timer(BIT_PERIOD_NS, unit="ns")
        # Now at stop-bit center.
        assert int(tx.value) == 1, "UART TX stop bit was not high"
        received.append(value)
    return bytes(received)


def _uart_payload_bytes() -> bytes:
    return (REPO_ROOT / "build/sw/uart-payload/uart-payload.bin").read_bytes()


async def _drive_uart_rx(dut, byte: int) -> None:
    """Drive one 8N1 frame into the fabric UART RX pin (divisor 22 @ 40 MHz)."""
    await FallingEdge(dut.clk40)
    dut.uart_rx.value = 0
    await Timer(BIT_PERIOD_NS, unit="ns")
    for bit in range(8):
        dut.uart_rx.value = (byte >> bit) & 1
        await Timer(BIT_PERIOD_NS, unit="ns")
    dut.uart_rx.value = 1
    await Timer(BIT_PERIOD_NS, unit="ns")


async def _uart_boot_slice(dut) -> tuple[BootSliceBench, bytes]:
    payload = _uart_payload_bytes()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=payload)
    await bench.reset()
    # Stale non-zero RAM after the staged image must be cleared by startup's
    # .bss loop; this includes the UART payload's .bss counter.
    bench.responder.mem.data[PAYLOAD_BASE + len(payload):PAYLOAD_END] = b"\xaa" * (
        PAYLOAD_END - PAYLOAD_BASE - len(payload)
    )
    return bench, payload


@cocotb.test()
async def uart_payload_boots_clears_bss_and_advances_counter(dut):
    bench, payload = await _uart_boot_slice(dut)
    banner_task = cocotb.start_soon(
        _capture_uart_bytes(dut, len(EXPECTED_UART_BANNER))
    )
    await bench.release_core()

    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(payload),
        seq=1,
    )

    result = await bench.wait_result(1)
    assert result["result"] == RESULT_ACCEPTED, (
        f"expected accepted, got {result} ({_decode_reason(result['reason'])})"
    )
    assert result["ready"] == 1 and result["busy"] == 0

    await bench.wait_pending_clear()
    handoff = await bench.wait_handoff(1)
    assert handoff["state"] == RESULT_ACCEPTED
    assert handoff["reason"] == 0
    assert handoff["entry_pc"] == PAYLOAD_BASE
    assert handoff["img_base"] == PAYLOAD_BASE
    assert handoff["img_len"] == len(payload)

    await bench.wait_result_magic(RESULT["magic"])
    banner = await banner_task
    assert banner == EXPECTED_UART_BANNER, (
        f"unexpected fabric UART boot message: {banner!r}"
    )
    # The console must use the generated UART window (control/status/data
    # accesses all through the real UART slave, never RAM aliasing).
    assert bench.responder.uart_commands, "UART was never accessed"
    assert any(
        offset == 0 and is_write
        for offset, _is_read, is_write, _be, _data in bench.responder.uart_commands
    ), "no DATA lane-0 write observed"

    counter_1 = 0
    for _ in range(200):
        counter_1 = bench.responder.mem.read_word64(
            RESULT["base"] + RESULT["fields"]["COUNTER"]
        )
        if counter_1 != 0:
            break
        await RisingEdge(dut.clk50)
    assert 0 < counter_1 < 0x10000, (
        "UART payload counter started at an uninitialized .bss value: "
        f"{counter_1:#x}"
    )
    for _ in range(400):
        await RisingEdge(dut.clk50)
    counter_2 = bench.responder.mem.read_word64(
        RESULT["base"] + RESULT["fields"]["COUNTER"]
    )
    assert counter_2 > counter_1, (
        f"UART payload counter did not advance ({counter_1:#x} -> {counter_2:#x})"
    )
    assert counter_2 < 0x10000, (
        f"UART payload counter left the cleared range: {counter_2:#x}"
    )

    # The inherited handoff stack pointer is still BOOT_STACK_TOP.
    dut.dbg_addr.value = 2  # x2 = sp
    await Timer(1, unit="ns")
    assert int(dut.dbg_value.value) == 0x4000, (
        f"sp changed from the handoff value: {int(dut.dbg_value.value):#x}"
    )

    # Small RX/IRQ demo: after the boot message and result magic, the payload
    # installed its own M-mode external handler, enabled UART RX-not-empty,
    # and echoes received bytes through its polled DATA writes. Drive one frame
    # and verify the echo plus continued result counter progress, with the
    # handler restoring the inherited stack pointer.
    rx_byte = 0xA5
    echo_task = cocotb.start_soon(_capture_uart_bytes(dut, 1))
    await _drive_uart_rx(dut, rx_byte)
    try:
        echo = await with_timeout(echo_task, 2_000_000, "ns")
    except TimeoutError:
        raise AssertionError("Zig UART RX IRQ handler did not echo the received byte")
    assert echo == bytes([rx_byte]), f"Zig UART RX echo mismatch: {echo!r}"

    # A payload cannot jump back into the bootloader after replacing mtvec.
    # A new HPS boot doorbell must therefore publish an explicit rejection
    # before ACK, rather than silently clearing the request.
    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(payload),
        seq=2,
    )
    rejected = await bench.wait_result(2)
    assert rejected["result"] == RESULT_REJECTED, rejected
    assert rejected["reason"] == REASONS["PAYLOAD_ACTIVE"], rejected
    assert rejected["ready"] == 1 and rejected["busy"] == 0
    handoff_rejected = await bench.wait_handoff(2)
    assert handoff_rejected["state"] == RESULT_REJECTED
    assert handoff_rejected["reason"] == REASONS["PAYLOAD_ACTIVE"]
    assert handoff_rejected["entry_pc"] == PAYLOAD_BASE
    assert handoff_rejected["img_base"] == PAYLOAD_BASE
    assert handoff_rejected["img_len"] == len(payload)
    await bench.wait_pending_clear()
    dut.dbg_addr.value = 2
    for _ in range(2048):
        await Timer(1, unit="ns")
        if (
            int(dut.dbg_value.value) == 0x4000
            and int(dut.irq_external_vector.value) == 0
        ):
            break
        await RisingEdge(dut.clk40)
    else:
        raise AssertionError(
            "payload IRQ handler did not return to its inherited stack; "
            f"sp={int(dut.dbg_value.value):#x} "
            f"irq={int(dut.irq_external_vector.value):#x}"
        )
    for _ in range(16):
        await RisingEdge(dut.clk40)
    assert int(dut.mailbox_irq.value) == 0
    assert int(dut.irq_external_vector.value) == 0

    assert int(dut.dbg_value.value) == 0x4000, (
        f"handler changed sp: {int(dut.dbg_value.value):#x}"
    )
    counter_3 = bench.responder.mem.read_word64(
        RESULT["base"] + RESULT["fields"]["COUNTER"]
    )
    for _ in range(400):
        await RisingEdge(dut.clk50)
    counter_4 = bench.responder.mem.read_word64(
        RESULT["base"] + RESULT["fields"]["COUNTER"]
    )
    assert counter_4 > counter_3, (
        f"counter stopped after RX IRQ: {counter_3:#x} -> {counter_4:#x}"
    )
