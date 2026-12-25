"""Vertical-slice simulation of the committed Rust RV64I payload.

DUT: ``ingrid_boot_slice_sim`` (bootloader is embedded as usual; the HPS
stages the linked Rust payload ``build/sw/rust-payload/ingrid-payload.bin``).
Reuses the boot-slice bench/responder from ``test_ingrid_boot_slice.py`` so
the modeled RAM/mailbox/crossing contract is identical; only the staged
payload image differs.

The bench prefills payload memory after the staged image (including the
payload's .bss range) with 0xAA before releasing the core. A successful run
proves the Rust startup cleared .bss (the counter must start near zero, not
at the prefilled sentinel), preserved the handoff stack pointer, published
the RESULT magic, and keeps advancing the counter.
"""

from __future__ import annotations

from pathlib import Path

import cocotb
from cocotb.triggers import RisingEdge, Timer

from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    PAYLOAD_BASE,
    PAYLOAD_END,
    RESULT,
    RESULT_ACCEPTED,
    _decode_reason,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _rust_payload_bytes() -> bytes:
    return (REPO_ROOT / "build/sw/rust-payload/ingrid-payload.bin").read_bytes()


async def _rust_boot_slice(dut) -> tuple[BootSliceBench, bytes]:
    payload = _rust_payload_bytes()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=payload)
    await bench.reset()
    # Stale non-zero RAM after the staged image must be cleared by startup's
    # .bss loop; this includes the Rust payload's BSS counter.
    bench.responder.mem.data[PAYLOAD_BASE + len(payload):PAYLOAD_END] = b"\xaa" * (
        PAYLOAD_END - PAYLOAD_BASE - len(payload)
    )
    return bench, payload


@cocotb.test()
async def rust_payload_boots_clears_bss_and_advances_counter(dut):
    bench, payload = await _rust_boot_slice(dut)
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
    counter_1 = 0
    for _ in range(200):
        counter_1 = bench.responder.mem.read_word64(
            RESULT["base"] + RESULT["fields"]["COUNTER"]
        )
        if counter_1 != 0:
            break
        await RisingEdge(dut.clk50)
    assert 0 < counter_1 < 0x10000, (
        "Rust payload counter started at an uninitialized .bss value: "
        f"{counter_1:#x}"
    )
    for _ in range(400):
        await RisingEdge(dut.clk50)
    counter_2 = bench.responder.mem.read_word64(
        RESULT["base"] + RESULT["fields"]["COUNTER"]
    )
    assert counter_2 > counter_1, (
        f"Rust payload counter did not advance ({counter_1:#x} -> {counter_2:#x})"
    )
    assert counter_2 < 0x10000, (
        f"Rust payload counter left the cleared range: {counter_2:#x}"
    )

    # The inherited handoff stack pointer is still BOOT_STACK_TOP.
    dut.dbg_addr.value = 2  # x2 = sp
    await Timer(1, unit="ns")
    assert int(dut.dbg_value.value) == 0x4000, (
        f"sp changed from the handoff value: {int(dut.dbg_value.value):#x}"
    )
