"""End-to-end vertical-slice test of the Zig U-mode + PMP smoke payload.

DUT: ``ingrid_boot_slice_sim`` with the committed bootloader and
``build/sw/umode-payload/umode-payload.bin``. The payload boots in M-mode,
installs its trap handler, configures PMP (RX user code, RW user data, locked
deny protected BRAM, deny MMIO), drops to U-mode via MRET, exercises allowed
and denied U-mode accesses/calls, and publishes RESULT magic INGRIDOK with
counter 9 before parking in M-mode WFI.

The bench verifies:
  - accepted handoff and RESULT magic/counter;
  - allowed U-mode store/load really executed in .umode_data;
  - denied MMIO accesses produced zero UART/CLINT commands (no FIFO side
    effects) and zero additional mailbox commands;
  - denied protected-BRAM store left the seeded canary unchanged;
  - after PASS the core parks with no further Avalon commands.
"""

from __future__ import annotations

from pathlib import Path

import cocotb
from cocotb.triggers import RisingEdge, Timer

from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    PAYLOAD_BASE,
    RESULT,
    RESULT_ACCEPTED,
    REASONS,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROTECTED_BRAM = 0x6000
PROTECTED_CANARY = 0xCAFEBABE12345678
EXPECTED_STAGES = 9


def _umode_payload_bytes() -> bytes:
    return (REPO_ROOT / "build/sw/umode-payload/umode-payload.bin").read_bytes()


@cocotb.test()
async def zig_umode_pmp_smoke_boots_and_passes_without_denied_side_effects(dut):
    payload = _umode_payload_bytes()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=payload)
    await bench.reset()
    # Seed a canary in the PMP-locked protected BRAM page before the core is
    # released; the bootloader does not touch 0x6000.
    bench.responder.mem.write_word(PROTECTED_BRAM, PROTECTED_CANARY)
    await bench.release_core()

    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(payload),
        seq=1,
    )
    result = await bench.wait_result(1)
    assert result["result"] == RESULT_ACCEPTED, (
        f"expected accepted, got {result} ({result['reason']})"
    )
    assert result["ready"] == 1 and result["busy"] == 0
    handoff = await bench.wait_handoff(1)
    assert handoff["state"] == RESULT_ACCEPTED
    assert handoff["reason"] == REASONS["NONE"]
    assert handoff["entry_pc"] == PAYLOAD_BASE
    assert handoff["img_base"] == PAYLOAD_BASE
    assert handoff["img_len"] == len(payload)
    await bench.wait_pending_clear()

    # The bootloader used the mailbox and issues notifyHps after ACK; wait for
    # that publication to complete (HPS_NOTIFY count reaches 2: READY then
    # accepted BOOT), then snapshot baseline counters while the payload runs.
    for _ in range(20000):
        notify = await bench.hps_notify_status()
        if notify["count"] >= 2:
            break
        await Timer(20, unit="ns")
    else:
        raise AssertionError("bootloader HPS_NOTIFY publication did not complete")
    mbox_after_boot = len(bench.responder.mbox_commands)

    magic_addr = RESULT["base"] + RESULT["fields"]["MAGIC"]
    counter_addr = RESULT["base"] + RESULT["fields"]["COUNTER"]
    expected_magic = RESULT["magic"]
    panic_magic = 0x494E475249444552  # "INGRIDERR"
    seen_magic = 0
    for _ in range(50000):
        seen_magic = bench.responder.mem.read_word64(magic_addr)
        if seen_magic in (expected_magic, panic_magic):
            break
        await RisingEdge(dut.clk50)
    counter = bench.responder.mem.read_word64(counter_addr)
    assert seen_magic == expected_magic, (
        f"U-mode + PMP smoke did not PASS: magic={seen_magic:#018x} "
        f"counter/stage={counter}"
    )
    assert counter == EXPECTED_STAGES, (
        f"RESULT counter {counter} != {EXPECTED_STAGES}"
    )

    # Allowed U-mode RW access to .umode_data left the stored value in place;
    # denied protected-BRAM store left the M-seeded canary untouched.
    allow_data = None
    # user_data is exported in the payload ELF; read its link address from the
    # generated audit/disassembly-free ELF symbol table via the built map.
    map_text = (
        REPO_ROOT / "build/sw/umode-payload/umode-payload.map"
    ).read_text()
    for line in map_text.splitlines():
        tokens = line.split()
        if len(tokens) >= 2 and tokens[0] == "umode-payload.user_data":
            allow_data = int(tokens[1], 16)
            break
    assert allow_data is not None, "user_data symbol missing from payload map"
    assert bench.responder.mem.read_word64(allow_data) == 0x12345678, (
        "allowed U-mode store/load did not write .umode_data"
    )
    assert (
        bench.responder.mem.read_word64(PROTECTED_BRAM) == PROTECTED_CANARY
    ), "denied U-mode store modified protected BRAM"

    # Denied UART/CLINT MMIO and mailbox accesses must not reach the slaves.
    assert bench.responder.uart_commands == [], (
        f"denied UART access reached slave: {bench.responder.uart_commands}"
    )
    assert bench.responder.clint_commands == [], (
        f"denied CLINT access reached slave: {bench.responder.clint_commands}"
    )
    assert len(bench.responder.mbox_commands) == mbox_after_boot, (
        "denied U-mode MMIO traps caused mailbox commands: "
        f"{bench.responder.mbox_commands[mbox_after_boot:]}"
    )

    # Final PASS path parks in M-mode WFI with mie=0: no further core bus
    # commands should be accepted.
    for _ in range(2000):
        await RisingEdge(dut.clk50)
    count_before = len(bench.responder.commands)
    for _ in range(1000):
        await RisingEdge(dut.clk50)
    count_after = len(bench.responder.commands)
    assert count_after == count_before, (
        "core continued issuing Avalon commands after PASS park: "
        f"{bench.responder.commands[count_before:]}"
    )
