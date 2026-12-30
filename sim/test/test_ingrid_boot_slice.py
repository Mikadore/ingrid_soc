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
import struct
from pathlib import Path

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from sw.tools.check_rv64i import decode_instruction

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

REG_CONTROL = PLATFORM["bringup"]["registers"]["CONTROL"]
REG_STATUS = PLATFORM["bringup"]["registers"]["STATUS"]
REG_RESTART_CTRL = PLATFORM["bringup"]["registers"]["RESTART_CTRL"]
REG_RESTART_STATUS = PLATFORM["bringup"]["registers"]["RESTART_STATUS"]
REG_RESTART_TIMEOUT = PLATFORM["bringup"]["registers"]["RESTART_TIMEOUT"]
REG_RESTART_EPOCH = PLATFORM["bringup"]["registers"]["RESTART_EPOCH"]
CORE_RELEASE_MASK = 1 << PLATFORM["bringup"]["bitfields"]["CONTROL"]["CORE_RELEASE"]
RESTART_REQ_BIT = PLATFORM["bringup"]["bitfields"]["RESTART_CTRL"]["RESTART_REQ"]
AUTO_RESUME_BIT = PLATFORM["bringup"]["bitfields"]["RESTART_CTRL"]["AUTO_RESUME"]
RESTART_BUSY_MASK = 1 << PLATFORM["bringup"]["bitfields"]["RESTART_STATUS"]["BUSY"]
RESTART_DONE_MASK = 1 << PLATFORM["bringup"]["bitfields"]["RESTART_STATUS"]["DONE"]
RESTART_ERR_TIMEOUT_MASK = (
    1 << PLATFORM["bringup"]["bitfields"]["RESTART_STATUS"]["ERR_TIMEOUT"]
)
RESTART_ERR_OVERLAP_MASK = (
    1 << PLATFORM["bringup"]["bitfields"]["RESTART_STATUS"]["ERR_OVERLAP"]
)
RESTART_CORE_HELD_MASK = (
    1 << PLATFORM["bringup"]["bitfields"]["RESTART_STATUS"]["CORE_HELD"]
)
STATUS_CORE_RELEASED_MASK = (
    1 << PLATFORM["bringup"]["bitfields"]["STATUS"]["CORE_RELEASED"]
)
STATUS_RESTART_CAPABLE_MASK = (
    1 << PLATFORM["bringup"]["bitfields"]["STATUS"]["RESTART_CAPABLE"]
)
STATUS_CORE_HELD_MASK = (
    1 << PLATFORM["bringup"]["bitfields"]["STATUS"]["CORE_HELD"]
)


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


def _uart_payload_bytes() -> bytes:
    return (REPO_ROOT / "build/sw/uart-payload/uart-payload.bin").read_bytes()


def _rv64i_blob(words: list[int]) -> bytes:
    """Audit and pack raw RV64I instruction words for a small test payload."""
    for word in words:
        decode_instruction(word)
    return b"".join(struct.pack("<I", w) for w in words)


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

    async def hps_notify_status(self) -> dict:
        raw = await self.mbox.read64(MBOX["HPS_NOTIFY"])
        return {
            "raw": raw,
            "pending": raw & 1,
            "count": (raw >> 32) & 0xFFFFFFFF,
        }

    async def ack_hps_notify(self) -> dict:
        await self.mbox.write32(MBOX["HPS_NOTIFY"], 1)
        return await self.hps_notify_status()

    async def wait_hps_irq(self, expected: int = 1, max_clk50_cycles: int = 20000) -> None:
        for _ in range(max_clk50_cycles):
            if _known_int(self.dut.mailbox_hps_irq.value) == expected:
                return
            await RisingEdge(self.dut.clk50)
            await Timer(1, unit="ns")
        raise AssertionError(
            f"timed out waiting for mailbox_hps_irq == {expected}; "
            f"actual={_known_int(self.dut.mailbox_hps_irq.value)} "
            f"notify={await self.hps_notify_status()}"
        )

    async def restart_core(
        self,
        *,
        auto_resume: bool = True,
        timeout_cycles: int | None = None,
        max_clk50_cycles: int = 20000,
    ) -> dict:
        """Issue a warm restart via ingrid_bringup and wait for clean completion."""
        status_before = await self.bringup.read32(REG_STATUS)
        assert status_before & STATUS_RESTART_CAPABLE_MASK, (
            f"RESTART_CAPABLE not set: {status_before:#x}"
        )
        if timeout_cycles is not None:
            await self.bringup.write32(REG_RESTART_TIMEOUT, timeout_cycles)
        epoch_before = await self.bringup.read32(REG_RESTART_EPOCH)
        ctrl = (1 << RESTART_REQ_BIT) | ((1 if auto_resume else 0) << AUTO_RESUME_BIT)
        await self.bringup.write32(REG_RESTART_CTRL, ctrl)
        for _ in range(max_clk50_cycles):
            rstat = await self.bringup.read32(REG_RESTART_STATUS)
            if (rstat & RESTART_BUSY_MASK) == 0:
                assert (rstat & RESTART_DONE_MASK) != 0, f"restart did not complete: {rstat:#x}"
                assert (rstat & RESTART_ERR_TIMEOUT_MASK) == 0, f"unexpected timeout: {rstat:#x}"
                assert (rstat & RESTART_ERR_OVERLAP_MASK) == 0, f"unexpected overlap: {rstat:#x}"
                epoch_after = await self.bringup.read32(REG_RESTART_EPOCH)
                assert epoch_after == epoch_before + 1, (
                    f"RESTART_EPOCH did not advance: {epoch_before} -> {epoch_after}"
                )
                return {
                    "restart_status": rstat,
                    "status": await self.bringup.read32(REG_STATUS),
                    "epoch": epoch_after,
                }
            await RisingEdge(self.dut.clk50)
            await Timer(1, unit="ns")
        raise AssertionError(
            f"warm restart timed out; status={await self.bringup.read32(REG_STATUS):#x} "
            f"rstat={await self.bringup.read32(REG_RESTART_STATUS):#x}"
        )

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


@cocotb.test()
async def hps_notify_for_boot_ready_rejected_and_accepted_requests(dut):
    """Goal 1: verify mailbox_hps_irq ordering for READY, REJECTED, and ACCEPTED."""
    bench = await _boot_slice(dut, clk40_offset_ns=3)
    assert _known_int(dut.mailbox_hps_irq.value) == 0
    assert (await bench.hps_notify_status()) == {"raw": 0, "pending": 0, "count": 0}

    # Release core and wait on mailbox_hps_irq (not polling CORE_STATUS first):
    # CORE_STATUS.READY must already be visible the moment irq_hps rises.
    await bench.bringup.write32(REG_CONTROL, CORE_RELEASE_MASK)
    await bench.wait_hps_irq(1)
    status = await bench.mbox.read64(MBOX["CORE_STATUS"])
    assert status & 1, f"CORE_STATUS.READY not visible when irq_hps rose: {status:#x}"
    assert _known_int(dut.mailbox_irq.value) == 0
    notify = await bench.hps_notify_status()
    assert notify["pending"] == 1 and notify["count"] == 1, notify

    after_ack = await bench.ack_hps_notify()
    assert after_ack["pending"] == 0 and after_ack["count"] == 1, after_ack
    assert _known_int(dut.mailbox_hps_irq.value) == 0

    # Rejected request: HANDOFF, CORE_STATUS, and ACK (PENDING==0) must all be
    # published BEFORE notifyHps() raises mailbox_hps_irq.
    payload = _payload_bytes()
    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(payload),
        seq=1,
        cmd=2,  # BAD_COMMAND
    )
    await bench.wait_hps_irq(1)
    irq_status = await bench.mbox.read64(MBOX["IRQ_STATUS"])
    assert (irq_status & 1) == 0, f"PENDING still set when irq_hps rose: {irq_status:#x}"
    core_status = await bench.mbox.read64(MBOX["CORE_STATUS"])
    assert ((core_status >> 4) & 0x3) == RESULT_REJECTED
    assert ((core_status >> 8) & 0xFF) == REASONS["BAD_COMMAND"]
    assert ((core_status >> 32) & 0xFFFFFFFF) == 1
    handoff = await bench.wait_handoff(1, max_clk50_cycles=2)
    assert handoff["state"] == RESULT_REJECTED and handoff["reason"] == REASONS["BAD_COMMAND"]
    after_ack = await bench.ack_hps_notify()
    assert after_ack["pending"] == 0 and after_ack["count"] == 2
    assert _known_int(dut.mailbox_hps_irq.value) == 0

    # Accepted request: HANDOFF, CORE_STATUS, and ACK visible when irq_hps rises.
    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(payload),
        seq=2,
    )
    await bench.wait_hps_irq(1)
    irq_status = await bench.mbox.read64(MBOX["IRQ_STATUS"])
    assert (irq_status & 1) == 0, f"PENDING still set on accept irq_hps: {irq_status:#x}"
    core_status = await bench.mbox.read64(MBOX["CORE_STATUS"])
    assert ((core_status >> 4) & 0x3) == RESULT_ACCEPTED
    assert ((core_status >> 32) & 0xFFFFFFFF) == 2
    handoff = await bench.wait_handoff(2, max_clk50_cycles=2)
    assert handoff["state"] == RESULT_ACCEPTED
    after_ack = await bench.ack_hps_notify()
    assert after_ack["pending"] == 0 and after_ack["count"] == 3
    assert _known_int(dut.mailbox_hps_irq.value) == 0
    await bench.wait_result_magic(RESULT["magic"])


@cocotb.test()
async def hps_notify_payload_active_rejection_from_uart_payload(dut):
    """Goal 1: uart-payload raises mailbox_hps_irq on PAYLOAD_ACTIVE rejection."""
    uart_payload = _uart_payload_bytes()
    bench = await _boot_slice(dut, clk40_offset_ns=3, payload_bytes=uart_payload)
    await bench.release_core()
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(uart_payload), seq=1)
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()
    await bench.wait_result_magic(RESULT["magic"])
    # Let payload install its trap handler and begin counting.
    await bench.stall(200)

    # Second doorbell must be rejected as PAYLOAD_ACTIVE and raise irq_hps.
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(uart_payload), seq=2)
    await bench.wait_hps_irq(1)
    irq_status = await bench.mbox.read64(MBOX["IRQ_STATUS"])
    assert (irq_status & 1) == 0, f"PENDING not cleared before irq_hps: {irq_status:#x}"
    core_status = await bench.mbox.read64(MBOX["CORE_STATUS"])
    assert ((core_status >> 4) & 0x3) == RESULT_REJECTED
    assert ((core_status >> 8) & 0xFF) == REASONS["PAYLOAD_ACTIVE"]
    assert ((core_status >> 32) & 0xFFFFFFFF) == 2
    handoff = await bench.wait_handoff(2, max_clk50_cycles=2)
    assert handoff["state"] == RESULT_REJECTED and handoff["reason"] == REASONS["PAYLOAD_ACTIVE"]
    after_ack = await bench.ack_hps_notify()
    assert after_ack["pending"] == 0 and after_ack["count"] == 3
    assert _known_int(dut.mailbox_hps_irq.value) == 0


@cocotb.test()
async def hps_notify_unsolicited_payload_without_hps_doorbell(dut):
    """Goal 1: payload notifies HPS directly without any HPS-to-core doorbell."""
    # Pure RV64I blob at PAYLOAD_BASE (a0 = HANDOFF_BASE 0x4000, a1 = MBOX_BASE 0x20000):
    #   0x00: addi t0, x0, 60        (delay so HPS acks boot-accept first)
    #   0x04: addi t0, t0, -1
    #   0x08: bne  t0, x0, -4        (loop at 0x04)
    #   0x0c: addi t1, x0, 1         (HPS_NOTIFY W1S value = 1)
    #   0x10: sd   t1, 0x48(a0)      (RESULT.COUNTER at 0x4048 = 1)
    #   0x14: sd   t1, 0x58(a1)      (HPS_NOTIFY #1)
    #   0x18: addi t0, x0, 60
    #   0x1c: addi t0, t0, -1
    #   0x20: bne  t0, x0, -4        (loop at 0x1c)
    #   0x24: addi t2, x0, 2
    #   0x28: sd   t2, 0x48(a0)      (RESULT.COUNTER at 0x4048 = 2)
    #   0x2c: sd   t1, 0x58(a1)      (HPS_NOTIFY #2)
    #   0x30: jal  x0, 0             (park)
    unsolicited_blob = _rv64i_blob([
        0x03C00293,  # addi t0, x0, 60
        0xFFF28293,  # addi t0, t0, -1
        0xFE029EE3,  # bne  t0, x0, -4
        0x00100313,  # addi t1, x0, 1
        0x04653423,  # sd   t1, 0x48(a0)
        0x0465BC23,  # sd   t1, 0x58(a1)
        0x03C00293,  # addi t0, x0, 60
        0xFFF28293,  # addi t0, t0, -1
        0xFE029EE3,  # bne  t0, x0, -4
        0x00200393,  # addi t2, x0, 2
        0x04753423,  # sd   t2, 0x48(a0)
        0x0465BC23,  # sd   t1, 0x58(a1)
        0x0000006F,  # jal  x0, 0
    ])
    bench = await _boot_slice(dut, clk40_offset_ns=3, payload_bytes=unsolicited_blob)
    await bench.release_core()
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(unsolicited_blob), seq=1)
    await bench.wait_hps_irq(1)
    ack_boot = await bench.ack_hps_notify()
    assert ack_boot["count"] == 2
    assert await bench.mbox.read64(MBOX["DOORBELL_COUNT"]) == 1
    assert _known_int(dut.mailbox_irq.value) == 0

    # Wait for unsolicited notification #1 (no second HPS doorbell ever sent!).
    await bench.wait_hps_irq(1)
    assert await bench.mbox.read64(MBOX["DOORBELL_COUNT"]) == 1
    assert _known_int(dut.mailbox_irq.value) == 0
    assert bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["COUNTER"]) >= 1
    ack1 = await bench.ack_hps_notify()
    assert ack1["count"] >= 3

    # Wait until count reaches 4 (both unsolicited notifications arrived).
    for _ in range(5000):
        st = await bench.hps_notify_status()
        if st["count"] == 4:
            break
        if st["pending"]:
            await bench.ack_hps_notify()
        await RisingEdge(dut.clk50)
    st = await bench.hps_notify_status()
    assert st["count"] == 4, f"expected 4 total notifications, got {st}"
    assert await bench.mbox.read64(MBOX["DOORBELL_COUNT"]) == 1
    assert _known_int(dut.mailbox_irq.value) == 0
    assert bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["COUNTER"]) == 2
    final = await bench.ack_hps_notify()
    assert final["pending"] == 0 and _known_int(dut.mailbox_hps_irq.value) == 0


@cocotb.test()
async def hps_notify_async_ack_vs_notify_race_offset_phase(dut):
    """Goal 1: concurrent core notify burst vs HPS W1C acks across async clocks."""
    # RV64I blob: emit 24 back-to-back HPS_NOTIFY writes, then park.
    #   0x00: addi t0, x0, 24
    #   0x04: addi t1, x0, 1
    #   0x08: sd   t1, 0x58(a1)
    #   0x0c: addi t0, t0, -1
    #   0x10: bne  t0, x0, -8
    #   0x14: jal  x0, 0
    burst_blob = _rv64i_blob([
        0x01800293,  # addi t0, x0, 24
        0x00100313,  # addi t1, x0, 1
        0x0465BC23,  # sd   t1, 0x58(a1)
        0xFFF28293,  # addi t0, t0, -1
        0xFE029CE3,  # bne  t0, x0, -8
        0x0000006F,  # jal  x0, 0
    ])
    bench = await _boot_slice(dut, clk40_offset_ns=7, payload_bytes=burst_blob)
    await bench.release_core()
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(burst_blob), seq=1)
    # Continuously ack while the payload bursts 24 notifications (total 1+1+24=26).
    expected_total = 26
    seen_pending = 0
    for _ in range(10000):
        st = await bench.hps_notify_status()
        if st["pending"]:
            seen_pending += 1
            await bench.ack_hps_notify()
        if st["count"] == expected_total and (await bench.hps_notify_status())["pending"] == 0:
            break
        await RisingEdge(dut.clk50)
    final = await bench.hps_notify_status()
    assert final["count"] == expected_total, f"missed notifications: {final}"
    assert final["pending"] == 0 and _known_int(dut.mailbox_hps_irq.value) == 0
    assert seen_pending > 0


@cocotb.test()
async def warm_restart_multi_run_auto_resume_and_hold(dut):
    """Goal 2 Tier 3: 5 consecutive mixed warm restarts with real Zig firmware."""
    uart_payload = _uart_payload_bytes()
    simple_payload = _payload_bytes()
    bench = await _boot_slice(dut, clk40_offset_ns=3, payload_bytes=uart_payload)

    # Canary word in upper payload region to verify shared RAM stays intact.
    canary_addr = PAYLOAD_END - 8
    canary_val = 0xCAFE_BABE_1234_5678
    bench.responder.mem.write_word(canary_addr, canary_val)

    # --- Run 1: boot uart-payload (seq=1), let it run & reject seq=2 ---
    await bench.release_core()
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(uart_payload), seq=1)
    res1 = await bench.wait_result(1)
    assert res1["result"] == RESULT_ACCEPTED
    await bench.wait_result_magic(RESULT["magic"])
    await bench.stall(250)
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(uart_payload), seq=2)
    res1_rej = await bench.wait_result(2)
    assert res1_rej["reason"] == REASONS["PAYLOAD_ACTIVE"]
    assert await bench.mbox.read64(MBOX["DOORBELL_COUNT"]) == 2

    # --- Warm Restart #1 (AUTO_RESUME=1) mid-execution of uart-payload ---
    r1 = await bench.restart_core(auto_resume=True)
    assert r1["epoch"] == 1
    assert (r1["status"] & STATUS_CORE_RELEASED_MASK) != 0
    assert (r1["status"] & STATUS_CORE_HELD_MASK) == 0
    # Wait for restarted bootloader's fresh READY + HPS_NOTIFY.
    await bench.wait_hps_irq(1)
    cs = await bench.mbox.read64(MBOX["CORE_STATUS"])
    assert (cs & 1) == 1 and ((cs >> 4) & 0x3) == RESULT_NONE and (cs >> 32) == 0
    assert await bench.mbox.read64(MBOX["DOORBELL_COUNT"]) == 0
    assert (await bench.mbox.read64(MBOX["IRQ_STATUS"])) == 0
    notify = await bench.ack_hps_notify()
    assert notify["count"] == 1 and notify["pending"] == 0
    # Bootloader zeroed stale HANDOFF & RESULT before READY.
    assert bench.responder.mem.read_word64(HANDOFF["base"] + HANDOFF["fields"]["MAGIC"]) == 0
    assert bench.responder.mem.read_word64(HANDOFF["base"] + HANDOFF["fields"]["SEQ"]) == 0
    assert bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["MAGIC"]) == 0
    assert bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["COUNTER"]) == 0
    assert _known_int(dut.uart_irq.value) == 0
    assert _known_int(dut.clint_irq_software.value) == 0
    assert _known_int(dut.clint_irq_timer.value) == 0
    assert bench.responder.mem.read_word64(canary_addr) == canary_val

    # --- Run 2: stage simple payload & intentionally reuse seq=1 ---
    bench.responder.mem.load(PAYLOAD_BASE, simple_payload)
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(simple_payload), seq=1)
    res2 = await bench.wait_result(1)
    assert res2["result"] == RESULT_ACCEPTED
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()
    await bench.wait_result_magic(RESULT["magic"])
    await bench.stall(200)
    run2_counter = bench.responder.mem.read_word64(
        RESULT["base"] + RESULT["fields"]["COUNTER"]
    )
    assert run2_counter > 0

    # --- Warm Restart #2 (AUTO_RESUME=0, restart-and-hold) ---
    r2 = await bench.restart_core(auto_resume=False)
    assert r2["epoch"] == 2
    assert (r2["restart_status"] & RESTART_CORE_HELD_MASK) != 0
    assert (r2["status"] & STATUS_CORE_HELD_MASK) != 0
    assert (r2["status"] & STATUS_CORE_RELEASED_MASK) == 0
    assert await bench.mbox.read64(MBOX["CORE_STATUS"]) == 0
    assert await bench.mbox.read64(MBOX["DOORBELL_COUNT"]) == 0
    assert (await bench.hps_notify_status()) == {"raw": 0, "pending": 0, "count": 0}
    assert _known_int(dut.mailbox_hps_irq.value) == 0
    # Verify core issues zero commands while held, and Run 2 RESULT is still
    # intact in shared RAM for post-mortem inspection before CORE_RELEASE!
    cmd_count_held = len(bench.responder.commands)
    await bench.stall(100)
    assert len(bench.responder.commands) == cmd_count_held
    assert bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["MAGIC"]) == RESULT["magic"]
    assert bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["COUNTER"]) >= run2_counter

    # --- Warm Restart #3 (restart while already in C_HELD, AUTO_RESUME=0) ---
    r3 = await bench.restart_core(auto_resume=False)
    assert r3["epoch"] == 3
    assert (r3["status"] & STATUS_CORE_HELD_MASK) != 0
    assert (r3["status"] & STATUS_CORE_RELEASED_MASK) == 0

    # Now release core -> Run 3 boots cleanly, clears stale RESULT, publishes READY.
    await bench.bringup.write32(REG_CONTROL, CORE_RELEASE_MASK)
    await bench.wait_hps_irq(1)
    assert bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["MAGIC"]) == 0
    assert (await bench.ack_hps_notify())["count"] == 1
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(simple_payload), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED
    await bench.wait_result_magic(RESULT["magic"])
    await bench.stall(100)

    # --- Warm Restart #4 (AUTO_RESUME=1) + #5 (AUTO_RESUME=1) ---
    for expected_epoch in (4, 5):
        r = await bench.restart_core(auto_resume=True)
        assert r["epoch"] == expected_epoch
        await bench.wait_hps_irq(1)
        assert (await bench.ack_hps_notify())["count"] == 1
        assert bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["MAGIC"]) == 0
        await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(simple_payload), seq=1)
        assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED
        await bench.wait_result_magic(RESULT["magic"])
        await bench.stall(80)

    # Shared RAM canary survived all 5 warm restarts untouched.
    assert bench.responder.mem.read_word64(canary_addr) == canary_val
