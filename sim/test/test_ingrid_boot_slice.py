"""Vertical-slice bench: Quartus-style bootloader -> doorbell -> payload.

DUT: ``ingrid_boot_slice_sim`` (core wrapper + bring-up block + real
ingrid_mailbox).  The bench models the shared RAM behind the core's 64-bit
Avalon master exactly like ``test_ingrid_bringup_core``, bridges commands in
the mailbox window (INGRID_MAILBOX_BASE) to the mailbox's 50 MHz core-side
port the way Platform Designer's handshake crossing does (waitrequest until
the destination-side transaction completes), and drives the HPS-side views.

The real linked images are used: ``build/sw/bootloader/bootloader.bin`` is
the image Quartus would initialize the on-chip RAM with, and
``build/sw/payload/payload.bin`` is the example application the HPS stages.
Layout/register constants come from the generated
``build/generated/ingrid_platform.json`` view, so the bench and the firmware
cannot drift apart silently.

Covered (docs/19 sections 3-7):
  - held reset issues no Avalon commands; CORE_RELEASE starts the bootloader;
    the bootloader publishes CORE_STATUS.READY and then issues no further bus
    commands (it waits in WFI);
  - HPS stages a request + payload image, reads the staging registers back,
    rings the doorbell, the IRQ level rises, the core traps, validates,
    acknowledges (level drops), and executes the payload: the handoff record
    and the payload's RESULT area prove execution, not just acceptance;
  - every reject class (bad command, bad image bounds/length/overflow-safe
    edge, bad entry) yields the documented reason and the core recovers to
    serve a later valid request;
  - a doorbell while a request is pending is reported as OVERRUN without
    losing the in-flight request; the diagnostic is W1C.
"""

from __future__ import annotations

import json
from pathlib import Path

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_platform() -> dict:
    path = REPO_ROOT / "build/generated/ingrid_platform.json"
    if not path.is_file():
        raise RuntimeError(
            "build/generated/ingrid_platform.json missing; run the register-map target"
        )
    return json.loads(path.read_text())


PLATFORM = _load_platform()
CORE_CLOCK_HZ = int(PLATFORM["core_clock_hz"])
CORE_CLOCK_PERIOD_PS = round(1_000_000_000_000 / CORE_CLOCK_HZ)
RAM_BASE = PLATFORM["ram"]["base"]
RAM_SIZE = PLATFORM["ram"]["size"]
PAYLOAD_BASE = PLATFORM["payload"]["base"]
PAYLOAD_SIZE = PLATFORM["payload"]["size"]
PAYLOAD_END = PAYLOAD_BASE + PAYLOAD_SIZE
HANDOFF = PLATFORM["handoff"]
RESULT = PLATFORM["result"]
MAILBOX_BASE = PLATFORM["mailbox"]["core_base"]
MBOX = PLATFORM["mailbox"]["registers"]
UART_BASE = PLATFORM["uart"]["core_base"]
UART_SPAN = PLATFORM["uart"]["core_span"]
UART_REGS = PLATFORM["uart"]["registers"]
UART_BAUD_DIVISOR = int(PLATFORM["uart"]["baud_divisor"])
UART_OVERSAMPLE = int(PLATFORM["uart"]["oversample"])
UART_BIT_PERIOD_PS = UART_OVERSAMPLE * UART_BAUD_DIVISOR * CORE_CLOCK_PERIOD_PS
CLINT_BASE = PLATFORM["clint"]["core_base"]
CLINT_SPAN = PLATFORM["clint"]["core_span"]
CLINT_REGS = PLATFORM["clint"]["registers"]
REASONS = PLATFORM["reasons"]

RESULT_NONE = 0
RESULT_ACCEPTED = 1
RESULT_REJECTED = 2
CMD_BOOT = 1

REG_CONTROL = 0x00
REG_STATUS = 0x04
CORE_RELEASE_MASK = 0x1


def _known_int(value):
    """int(LogicArray), or None for simulator X/Z values (early power-up)."""
    try:
        return int(value)
    except ValueError:
        return None


def _bootloader_bytes() -> bytes:
    return (REPO_ROOT / "build/sw/bootloader/bootloader.bin").read_bytes()


def _payload_bytes() -> bytes:
    return (REPO_ROOT / "build/sw/payload/payload.bin").read_bytes()


class ByteMemory:
    """Sparse-friendly flat byte model of the 128 KiB shared RAM."""

    def __init__(self, size: int = RAM_SIZE):
        self.data = bytearray(size)

    def load(self, base: int, blob: bytes) -> None:
        start = base - RAM_BASE
        self.data[start:start + len(blob)] = blob

    def write_word(self, address: int, word: int) -> None:
        base = address - RAM_BASE
        for lane in range(8):
            self.data[base + lane] = (word >> (8 * lane)) & 0xFF

    def read_word64(self, address: int) -> int:
        base = address - RAM_BASE
        value = 0
        for lane in range(8):
            value |= self.data[base + lane] << (8 * lane)
        return value

    def write_bytes(self, address: int, byteenable: int, writedata: int) -> None:
        base = address - RAM_BASE
        for lane in range(8):
            if byteenable & (1 << lane):
                self.data[base + lane] = (writedata >> (8 * lane)) & 0xFF


class BootResponder:
    """Core-domain Avalon model: RAM at 0, mailbox at 0x20000, UART at 0x20100, CLINT at 0x20200."""

    def __init__(self, dut):
        self.dut = dut
        self.mem = ByteMemory()
        self.commands = []
        self.writes = []
        self.pending_read = None
        self.mbox_commands = []
        self.uart_commands = []
        self.clint_commands = []
        self._mbox_idle()
        self._uart_idle()
        self._clint_idle()
        cocotb.start_soon(self.run())

    def _mbox_idle(self) -> None:
        d = self.dut
        d.mbox_s0_address.value = 0
        d.mbox_s0_read.value = 0
        d.mbox_s0_write.value = 0
        d.mbox_s0_writedata.value = 0
        d.mbox_s0_byteenable.value = 0

    def _uart_idle(self) -> None:
        d = self.dut
        d.uart_s_address.value = 0
        d.uart_s_read.value = 0
        d.uart_s_write.value = 0
        d.uart_s_writedata.value = 0
        d.uart_s_byteenable.value = 0

    def _clint_idle(self) -> None:
        d = self.dut
        d.clint_s_address.value = 0
        d.clint_s_read.value = 0
        d.clint_s_write.value = 0
        d.clint_s_writedata.value = 0
        d.clint_s_byteenable.value = 0

    async def _clint_transaction(self, address, is_read, is_write, byteenable, writedata):
        """Bridge one core command to the real 40 MHz CLINT Avalon slave."""
        d = self.dut
        offset = address - CLINT_BASE
        assert 0 <= offset < CLINT_SPAN, f"CLINT command outside window: {address:#x}"
        assert offset % 8 == 0, f"CLINT command at unaligned offset {offset:#x}"
        assert offset < 0x100
        d.clint_s_address.value = offset
        d.clint_s_writedata.value = writedata
        d.clint_s_byteenable.value = byteenable
        d.clint_s_read.value = 1 if is_read else 0
        d.clint_s_write.value = 1 if is_write else 0
        await Timer(1, unit="ns")
        d.avm_waitrequest.value = int(d.clint_s_waitrequest.value)
        while int(d.clint_s_waitrequest.value):
            await RisingEdge(d.clk40)
            await Timer(1, unit="ns")
            d.avm_waitrequest.value = int(d.clint_s_waitrequest.value)
        read_data = int(d.clint_s_readdata.value) if is_read else 0
        await RisingEdge(d.clk40)
        await FallingEdge(d.clk40)
        self._clint_idle()
        d.avm_waitrequest.value = 0
        self.clint_commands.append((offset, is_read, is_write, byteenable, writedata))
        if is_read:
            self.pending_read = read_data

    async def _uart_transaction(self, address, is_read, is_write, byteenable, writedata):
        """Bridge one core command to the real 40 MHz UART Avalon slave.

        Waitrequest stalls the core while the UART TX FIFO is full; reads are
        captured at the acceptance edge and returned on the following cycle,
        matching the core's response contract.
        """
        d = self.dut
        offset = address - UART_BASE
        assert 0 <= offset < UART_SPAN, f"UART command outside window: {address:#x}"
        assert offset % 8 == 0, f"UART command at unaligned offset {offset:#x}"
        assert offset < 0x100
        d.uart_s_address.value = offset
        d.uart_s_writedata.value = writedata
        d.uart_s_byteenable.value = byteenable
        d.uart_s_read.value = 1 if is_read else 0
        d.uart_s_write.value = 1 if is_write else 0
        await Timer(1, unit="ns")
        d.avm_waitrequest.value = int(d.uart_s_waitrequest.value)
        while int(d.uart_s_waitrequest.value):
            await RisingEdge(d.clk40)
            await Timer(1, unit="ns")
            d.avm_waitrequest.value = int(d.uart_s_waitrequest.value)
        read_data = int(d.uart_s_readdata.value) if is_read else 0
        await RisingEdge(d.clk40)
        await FallingEdge(d.clk40)
        self._uart_idle()
        d.avm_waitrequest.value = 0
        self.uart_commands.append((offset, is_read, is_write, byteenable, writedata))
        if is_read:
            self.pending_read = read_data

    async def _mbox_transaction(self, address, is_read, is_write, byteenable, writedata):
        """One core-visible command bridged to the mailbox's 50 MHz s0 port.

        The core holds its command while ``avm_waitrequest`` is high, matching
        the Platform Designer handshake clock crossing this models.
        """
        d = self.dut
        offset = address - MAILBOX_BASE
        assert offset % 8 == 0, f"mailbox command at unaligned offset {offset:#x}"
        d.avm_waitrequest.value = 1
        d.mbox_s0_address.value = offset >> 3
        d.mbox_s0_writedata.value = writedata
        d.mbox_s0_byteenable.value = byteenable
        d.mbox_s0_read.value = bool(is_read)
        d.mbox_s0_write.value = bool(is_write)
        await Timer(1, unit="ns")
        await RisingEdge(d.clk50)
        await Timer(1, unit="ns")
        data = int(d.mbox_s0_readdata.value) if is_read else 0
        self._mbox_idle()
        self.mbox_commands.append((offset, is_read, is_write, byteenable, writedata))
        # Re-align to the core clock domain before releasing the command.
        await FallingEdge(d.clk40)
        d.avm_waitrequest.value = 0
        if is_read:
            self.pending_read = data

    async def run(self) -> None:
        d = self.dut
        d.avm_waitrequest.value = 0
        d.avm_readdata.value = 0
        d.avm_readdatavalid.value = 0
        self._mbox_idle()
        while True:
            await FallingEdge(d.clk40)
            d.avm_readdatavalid.value = 0
            if self.pending_read is not None:
                d.avm_readdata.value = self.pending_read
                d.avm_readdatavalid.value = 1
                self.pending_read = None
                continue
            read = _known_int(d.avm_read.value)
            write = _known_int(d.avm_write.value)
            if read is None or write is None:
                continue
            assert not (read and write), "core asserted read and write together"
            if not (read or write):
                continue
            address = _known_int(d.avm_address.value)
            byteenable = _known_int(d.avm_byteenable.value)
            writedata = _known_int(d.avm_writedata.value)
            assert address is not None and byteenable is not None and writedata is not None
            self.commands.append((address, read, write, byteenable, writedata))
            assert address % 8 == 0, f"core issued unaligned word address {address:#x}"
            if MAILBOX_BASE <= address < MAILBOX_BASE + PLATFORM["mailbox"]["core_span"]:
                await self._mbox_transaction(
                    address, read, write, byteenable, writedata
                )
                continue
            if UART_BASE <= address < UART_BASE + UART_SPAN:
                await self._uart_transaction(
                    address, read, write, byteenable, writedata
                )
                continue
            if CLINT_BASE <= address < CLINT_BASE + CLINT_SPAN:
                await self._clint_transaction(
                    address, read, write, byteenable, writedata
                )
                continue
            if read:
                assert self.pending_read is None, "command issued with a read pending"
                self.pending_read = self.mem.read_word64(address)
            else:
                self.mem.write_bytes(address, byteenable, writedata)
                self.writes.append((address, byteenable, writedata))


class RegisterBus:
    """Single-cycle Avalon-MM master for one 32-bit register file."""

    def __init__(self, dut, prefix: str):
        self.dut = dut
        self.prefix = prefix
        self.idle()

    def _sig(self, name):
        return getattr(self.dut, f"{self.prefix}_{name}")

    def idle(self) -> None:
        self._sig("address").value = 0
        self._sig("read").value = 0
        self._sig("write").value = 0
        self._sig("writedata").value = 0
        self._sig("byteenable").value = 0xF

    async def write32(self, address: int, value: int, byteenable: int = 0xF) -> None:
        self._sig("address").value = address
        self._sig("writedata").value = value
        self._sig("byteenable").value = byteenable
        self._sig("write").value = 1
        await Timer(1, unit="ns")
        await RisingEdge(self.dut.clk50)
        await Timer(1, unit="ns")
        self.idle()

    async def read32(self, address: int) -> int:
        self._sig("address").value = address
        self._sig("read").value = 1
        await Timer(1, unit="ns")
        await RisingEdge(self.dut.clk50)
        await Timer(1, unit="ns")
        value = int(self._sig("readdata").value)
        self.idle()
        return value

    async def write64(self, offset: int, value: int) -> None:
        """Two ordered 32-bit stores; the pair is not atomic (docs/19 4.2)."""
        await self.write32(offset, value & 0xFFFFFFFF)
        await self.write32(offset + 4, (value >> 32) & 0xFFFFFFFF)

    async def read64(self, offset: int) -> int:
        lo = await self.read32(offset)
        hi = await self.read32(offset + 4)
        return lo | (hi << 32)


class BootSliceBench:
    def __init__(self, dut, clk40_offset_ns: int = 0):
        self.dut = dut
        self.clk40_offset_ns = clk40_offset_ns
        dut.clk50.value = 0
        dut.clk40.value = 0
        dut.base_reset.value = 1
        dut.dbg_addr.value = 0
        dut.uart_rx.value = 1
        self.responder = BootResponder(dut)
        self.bringup = RegisterBus(dut, "bu")
        self.mbox = RegisterBus(dut, "mbox")
        cocotb.start_soon(self._clock_ps(dut.clk50, 10_000, 10_000, 0))
        # Core clock derived from build.py PlatformMapConfig.core_clock_hz;
        # offsets exercise CDC phase relative to the 50 MHz clk_0 domain.
        low_ps = CORE_CLOCK_PERIOD_PS // 2
        high_ps = CORE_CLOCK_PERIOD_PS - low_ps
        cocotb.start_soon(
            self._clock_ps(dut.clk40, high_ps, low_ps, clk40_offset_ns * 1000)
        )

    @staticmethod
    async def _clock_ps(signal, high_ps: int, low_ps: int, offset_ps: int):
        signal.value = 0
        if offset_ps:
            await Timer(offset_ps, unit="ps")
        while True:
            await Timer(low_ps, unit="ps")
            signal.value = 1
            await Timer(high_ps, unit="ps")
            signal.value = 0

    async def reset(self, cycles: int = 4) -> None:
        d = self.dut
        d.base_reset.value = 1
        for _ in range(cycles):
            await RisingEdge(d.clk50)
        await Timer(1, unit="ns")
        d.base_reset.value = 0
        for _ in range(4):
            await RisingEdge(d.clk50)
        await Timer(1, unit="ns")

    def load_images(self, payload_bytes: bytes | None = None) -> None:
        self.responder.mem.load(RAM_BASE, _bootloader_bytes())
        self.responder.mem.load(
            PAYLOAD_BASE,
            _payload_bytes() if payload_bytes is None else payload_bytes,
        )

    async def release_core(self) -> None:
        await self.bringup.write32(REG_CONTROL, CORE_RELEASE_MASK)
        await self.wait_core_status(lambda status: status & 1)

    async def stall(self, clk40_cycles: int = 100) -> None:
        for _ in range(clk40_cycles):
            await RisingEdge(self.dut.clk40)

    async def wait_core_status(self, predicate, max_clk50_cycles: int = 20000) -> int:
        for _ in range(max_clk50_cycles):
            status = await self.mbox.read64(MBOX["CORE_STATUS"])
            if predicate(status):
                return status
            await Timer(20, unit="ns")
        raise AssertionError(
            f"bounded CORE_STATUS wait timed out; "
            f"status={await self.mbox.read64(MBOX['CORE_STATUS']):#x} "
            f"irq={_known_int(self.dut.mailbox_irq.value)} "
            f"pending={await self.mbox.read64(MBOX['IRQ_STATUS']):#x}"
        )

    async def wait_handoff(self, seq: int, max_clk50_cycles: int = 5000) -> dict:
        for _ in range(max_clk50_cycles):
            magic = self.responder.mem.read_word64(HANDOFF["base"] + HANDOFF["fields"]["MAGIC"])
            got_seq = self.responder.mem.read_word64(HANDOFF["base"] + HANDOFF["fields"]["SEQ"])
            if magic == HANDOFF["magic"] and got_seq == seq:
                fields = HANDOFF["fields"]
                return {
                    "seq": got_seq,
                    "state": self.responder.mem.read_word64(HANDOFF["base"] + fields["STATE"]),
                    "reason": self.responder.mem.read_word64(HANDOFF["base"] + fields["REASON"]),
                    "entry_pc": self.responder.mem.read_word64(HANDOFF["base"] + fields["ENTRY_PC"]),
                    "img_base": self.responder.mem.read_word64(HANDOFF["base"] + fields["IMG_BASE"]),
                    "img_len": self.responder.mem.read_word64(HANDOFF["base"] + fields["IMG_LEN"]),
                }
            await Timer(20, unit="ns")
        raise AssertionError(f"handoff record for seq {seq} never appeared")

    async def wait_result_magic(self, magic: int, max_clk50_cycles: int = 5000) -> None:
        for _ in range(max_clk50_cycles):
            got = self.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["MAGIC"])
            if got == magic:
                return
            await Timer(20, unit="ns")
        raise AssertionError("payload result magic never appeared")

    async def submit(self, entry: int, img_base: int, img_len: int, seq: int, cmd: int = CMD_BOOT) -> None:
        """Stage + verify + ring, mirroring the HPS boundary library's ordering."""
        await self.mbox.write64(MBOX["ENTRY_PC"], entry)
        await self.mbox.write64(MBOX["IMG_BASE"], img_base)
        await self.mbox.write64(MBOX["IMG_LEN"], img_len)
        await self.mbox.write64(MBOX["REQ_META"], (seq << 32) | (cmd & 0xFF))
        # Readback is the ordering proof (docs/19 section 6.5).
        assert await self.mbox.read64(MBOX["ENTRY_PC"]) == entry
        assert await self.mbox.read64(MBOX["IMG_BASE"]) == img_base
        assert await self.mbox.read64(MBOX["IMG_LEN"]) == img_len
        assert await self.mbox.read64(MBOX["REQ_META"]) == ((seq << 32) | (cmd & 0xFF))
        await self.mbox.write32(MBOX["DOORBELL"], 1)

    async def wait_pending_clear(self, max_clk50_cycles: int = 2000) -> None:
        """Bounded wait for the core's ACK to reach the mailbox.

        CORE_STATUS is published before the ACK store (docs/19 section 6.2),
        so a single IRQ_STATUS read right after observing the result can
        still see PENDING set: the ACK write is ordered after but crosses
        separately. Poll instead of asserting immediately.
        """
        for _ in range(max_clk50_cycles):
            irq_status = await self.mbox.read64(MBOX["IRQ_STATUS"])
            if irq_status & 1 == 0:
                return
            await Timer(20, unit="ns")
        raise AssertionError(
            f"PENDING never cleared: IRQ_STATUS={await self.mbox.read64(MBOX['IRQ_STATUS']):#x}"
        )

    async def wait_result(self, seq: int, max_clk50_cycles: int = 20000):
        def predicate(status: int) -> bool:
            result = (status >> 4) & 0x3
            got_seq = (status >> 32) & 0xFFFFFFFF
            return result != RESULT_NONE and got_seq == seq

        # The HPS view reads each 64-bit register as two ordered 32-bit
        # accesses, so a core update between the low and high words can tear
        # an old result word onto a new sequence. Confirm a matching snapshot
        # with a second read before accepting it.
        for _ in range(max_clk50_cycles):
            status = await self.mbox.read64(MBOX["CORE_STATUS"])
            if predicate(status):
                confirm = await self.mbox.read64(MBOX["CORE_STATUS"])
                if confirm == status:
                    return {
                        "ready": status & 1,
                        "busy": (status >> 1) & 1,
                        "result": (status >> 4) & 0x3,
                        "reason": (status >> 8) & 0xFF,
                        "seq": (status >> 32) & 0xFFFFFFFF,
                    }
            await Timer(20, unit="ns")
        raise AssertionError(
            f"bounded CORE_STATUS wait timed out; "
            f"status={await self.mbox.read64(MBOX['CORE_STATUS']):#x} "
            f"irq={_known_int(self.dut.mailbox_irq.value)} "
            f"pending={await self.mbox.read64(MBOX['IRQ_STATUS']):#x}"
        )


def _decode_reason(reason: int) -> str:
    for name, value in REASONS.items():
        if value == reason:
            return name
    return f"UNKNOWN({reason})"


async def _boot_slice(
    dut,
    clk40_offset_ns: int = 0,
    payload_bytes: bytes | None = None,
) -> BootSliceBench:
    bench = BootSliceBench(dut, clk40_offset_ns=clk40_offset_ns)
    bench.load_images(payload_bytes=payload_bytes)
    await bench.reset()
    return bench


@cocotb.test()
async def bootloader_releases_publishes_ready_and_waits_in_wfi(dut):
    bench = await _boot_slice(dut)

    # Held reset: the core must not touch the bus even with the image loaded.
    assert bench.responder.commands == []
    await bench.stall(40)
    assert bench.responder.commands == [], "core issued commands while held in reset"

    # The mailbox identity is visible from HPS before release.
    assert await bench.mbox.read64(MBOX["ID"]) == PLATFORM["mailbox"]["id"]
    assert await bench.mbox.read64(MBOX["CAPS"]) == PLATFORM["mailbox"]["caps"]
    assert await bench.mbox.read64(MBOX["CORE_STATUS"]) == 0
    assert _known_int(dut.mailbox_irq.value) == 0

    # Release and wait for the bootloader to publish READY.
    await bench.release_core()
    status = await bench.mbox.read64(MBOX["CORE_STATUS"])
    assert status & 1, f"READY not set: {status:#x}"
    assert (status >> 4) & 0x3 == RESULT_NONE

    # After READY the bootloader finishes its setup fetches and enters WFI:
    # let those settle, then prove the core issues no further commands and no
    # request is pending. This is the "genuinely waits" check.
    await bench.stall(200)
    count = len(bench.responder.commands)
    assert count > 0, "core never fetched"
    await bench.stall(300)
    assert len(bench.responder.commands) == count, (
        "core kept issuing commands after READY instead of waiting in WFI: "
        f"{bench.responder.commands[count:]}"
    )
    assert _known_int(dut.mailbox_irq.value) == 0
    # The payload has not run: the result area is untouched.
    assert bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["MAGIC"]) == 0


@cocotb.test()
async def doorbell_boots_payload_with_observable_execution(dut):
    bench = await _boot_slice(dut)
    await bench.release_core()

    payload = _payload_bytes()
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

    # The interrupt was acknowledged: pending clears (the ACK store crosses
    # after the status publication), and the level drops.
    await bench.wait_pending_clear()
    irq_status = await bench.mbox.read64(MBOX["IRQ_STATUS"])
    assert irq_status & 1 == 0, f"pending not cleared: {irq_status:#x}"
    assert (irq_status >> 32) & 0xFFFFFFFF == 1
    await bench.stall(40)
    assert _known_int(dut.mailbox_irq.value) == 0
    assert await bench.mbox.read64(MBOX["DOORBELL_COUNT"]) == 1

    # Handoff record written by the bootloader.
    handoff = await bench.wait_handoff(1)
    assert handoff["state"] == RESULT_ACCEPTED
    assert handoff["reason"] == REASONS["NONE"]
    assert handoff["entry_pc"] == PAYLOAD_BASE
    assert handoff["img_base"] == PAYLOAD_BASE
    assert handoff["img_len"] == len(payload)

    # The payload actually ran: magic plus a live counter.
    await bench.wait_result_magic(RESULT["magic"])
    counter_1 = bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["COUNTER"])
    for _ in range(400):
        await RisingEdge(dut.clk50)
    counter_2 = bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["COUNTER"])
    assert counter_2 > counter_1, (
        f"payload counter did not advance ({counter_1} -> {counter_2})"
    )


@cocotb.test()
async def invalid_requests_reject_with_reasons_and_core_recovers(dut):
    bench = await _boot_slice(dut)
    await bench.release_core()
    payload = _payload_bytes()
    seq = 10
    cases = [
        # (entry, base, length, cmd, expected reason)
        (PAYLOAD_BASE, PAYLOAD_BASE, len(payload), 2, "BAD_COMMAND"),
        (PAYLOAD_BASE, PAYLOAD_BASE, 0, CMD_BOOT, "BAD_IMAGE"),
        (PAYLOAD_BASE, PAYLOAD_BASE - 0x100, len(payload), CMD_BOOT, "BAD_IMAGE"),
        (PAYLOAD_BASE, PAYLOAD_END, 8, CMD_BOOT, "BAD_IMAGE"),
        (PAYLOAD_BASE, PAYLOAD_BASE, PAYLOAD_SIZE + 1, CMD_BOOT, "BAD_IMAGE"),
        (PAYLOAD_END - 8, PAYLOAD_END - 8, 16, CMD_BOOT, "BAD_IMAGE"),
        (PAYLOAD_BASE + 1, PAYLOAD_BASE, len(payload), CMD_BOOT, "BAD_ENTRY"),
        (PAYLOAD_BASE - 0x4, PAYLOAD_BASE, len(payload), CMD_BOOT, "BAD_ENTRY"),
        (PAYLOAD_BASE + len(payload), PAYLOAD_BASE, len(payload), CMD_BOOT, "BAD_ENTRY"),
    ]
    for entry, base, length, cmd, expected in cases:
        await bench.submit(entry=entry, img_base=base, img_len=length, seq=seq, cmd=cmd)
        result = await bench.wait_result(seq)
        assert result["result"] == RESULT_REJECTED, (
            f"case {expected}: expected rejection, got {result}"
        )
        assert _decode_reason(result["reason"]) == expected, (
            f"case {expected}: got reason {_decode_reason(result['reason'])}"
        )
        handoff = await bench.wait_handoff(seq)
        assert handoff["state"] == RESULT_REJECTED
        await bench.wait_pending_clear()

        # The bootloader recovered to the wait loop (a few setup fetches after
        # MRET), then waits again; no payload execution.
        assert bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["MAGIC"]) == 0
        await bench.stall(200)
        count = len(bench.responder.commands)
        await bench.stall(200)
        assert len(bench.responder.commands) == count, (
            "core kept executing after a rejected request"
        )
        seq += 1

    # A valid request after all rejections still boots.
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(payload), seq)
    result = await bench.wait_result(seq)
    assert result["result"] == RESULT_ACCEPTED, f"recovery boot failed: {result}"
    await bench.wait_result_magic(RESULT["magic"])


@cocotb.test()
async def doorbell_while_pending_sets_overrun_without_losing_request(dut):
    bench = await _boot_slice(dut)
    await bench.release_core()
    payload = _payload_bytes()

    await bench.submit(entry=PAYLOAD_BASE, img_base=PAYLOAD_BASE, img_len=len(payload), seq=3)
    # Immediately ring again while the core is still handling the first one.
    await bench.mbox.write32(MBOX["DOORBELL"], 1)

    result = await bench.wait_result(3)
    assert result["result"] == RESULT_ACCEPTED

    irq_status = await bench.mbox.read64(MBOX["IRQ_STATUS"])
    assert irq_status & (1 << 1), "OVERRUN must be set for the refused doorbell"
    assert await bench.mbox.read64(MBOX["DOORBELL_COUNT"]) == 1

    # W1C clears the diagnostic.
    await bench.mbox.write32(MBOX["IRQ_STATUS"], 1 << 1)
    irq_status = await bench.mbox.read64(MBOX["IRQ_STATUS"])
    assert irq_status & (1 << 1) == 0

    await bench.wait_result_magic(RESULT["magic"])
