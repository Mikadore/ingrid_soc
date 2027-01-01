"""Standalone Cocotb bench for the Spade unified L1 cache (`ingrid_cache_l1_v0`).

Verifies the 16 KiB direct-mapped write-through, no-write-allocate unified L1
cache (`ingrid_cache_l1_v0`, `src/cache_l1_v0.spade`), including:
  - synchronous reset defaults and mid-transaction reset recovery;
  - all 4 64-bit lanes, RV64 byte enables (SB/SH/SW/SD + zero-BE no-op), and
    64 MiB boundary addresses (`0x000_0000` .. `0x3FF_FFF8`);
  - 32-byte line alignment (`ddr_address[4:0] == 0`) and strict Avalon-MM
    command stability across arbitrary `ddr_waitrequest` stalls;
  - zero-posted-write-buffer ordering (core write retires only after DDR accepts);
  - both same-cycle (latency 0) and delayed (latency >= 1) `ddr_readdatavalid`;
  - `drain_req`/`drain_ack` and `inval_req`/`inval_ack` 4-phase handshakes
    while idle, concurrent (drain priority), and mid-read/mid-write/mid-stall;
  - `err_protocol` detection for simultaneous `core_read && core_write` and
    unexpected `ddr_readdatavalid`;
  - randomized scoreboard stress against a 256-bit byte-addressable reference
    DDR model;
  - cache-storage behavior: read hits without DDR traffic (and conflict
    eviction), `inval_req/ack` forcing refill (including mid-refill invalidate),
    and partial-BE write-through hit coherence + write-miss no-write-allocate.
"""

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass
from typing import Callable

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

MAX_U64 = (1 << 64) - 1
MAX_U26 = (1 << 26) - 1
ALL_BYTES_32 = 0xFFFFFFFF


def start_clock(dut) -> None:
    """Start a 40 MHz clock accepted by both Verilator and Questa."""
    cocotb.start_soon(Clock(dut.clk, 25, unit="ns", period_high=13).start())


async def settle() -> None:
    await Timer(1, unit="ns")


async def step(dut, cycles: int = 1) -> None:
    for _ in range(cycles):
        await RisingEdge(dut.clk)
        await settle()


def drive_idle_inputs(dut) -> None:
    dut.core_address.value = 0
    dut.core_read.value = 0
    dut.core_write.value = 0
    dut.core_writedata.value = 0
    dut.core_byteenable.value = 0
    dut.core_uncached.value = 0
    dut.ddr_waitrequest.value = 0
    dut.ddr_readdata.value = 0
    dut.ddr_readdatavalid.value = 0
    dut.drain_req.value = 0
    dut.inval_req.value = 0
    dut.inval_line_req.value = 0
    dut.inval_line_addr.value = 0


async def reset_dut(dut) -> None:
    dut.clk.value = 0
    dut.rst.value = 1
    drive_idle_inputs(dut)
    start_clock(dut)
    await step(dut, 2)
    dut.rst.value = 0
    await settle()


@dataclass
class DdrTransaction:
    kind: str  # "read" or "write"
    address: int
    writedata: int
    byteenable: int


class Ddr256SlaveBfm:
    """256-bit (32-byte line) Avalon-MM DDR slave model with strict protocol monitors."""

    def __init__(
        self,
        dut,
        *,
        wait_fn: Callable[[str, int], int] | None = None,
        latency_fn: Callable[[int], int] | None = None,
        allow_err_protocol: bool = False,
    ) -> None:
        self.dut = dut
        self.wait_fn = wait_fn or (lambda _kind, _addr: 0)
        self.latency_fn = latency_fn or (lambda _addr: 1)
        self.allow_err_protocol = allow_err_protocol
        self.mem: dict[int, bytearray] = {}
        self.trace: list[DdrTransaction] = []
        self.read_count = 0
        self.write_count = 0
        self._running = False
        self._task = None

    def read_line_bytes(self, line_addr: int) -> bytearray:
        assert (line_addr & 0x1F) == 0, f"unaligned line addr {line_addr:#x}"
        return bytearray(self.mem.get(line_addr, bytearray(32)))

    def read_line_int(self, line_addr: int) -> int:
        return int.from_bytes(self.read_line_bytes(line_addr), "little")

    def write_line_bytes(self, line_addr: int, data: int, be: int) -> None:
        assert (line_addr & 0x1F) == 0, f"unaligned line addr {line_addr:#x}"
        buf = self.mem.setdefault(line_addr, bytearray(32))
        raw = data.to_bytes(32, "little")
        for idx in range(32):
            if (be >> idx) & 1:
                buf[idx] = raw[idx]

    def read_u64(self, byte_addr: int) -> int:
        line_addr = byte_addr & ~0x1F
        lane = (byte_addr >> 3) & 0x3
        buf = self.read_line_bytes(line_addr)
        return int.from_bytes(buf[lane * 8 : lane * 8 + 8], "little")

    def seed_u64(self, byte_addr: int, value: int) -> None:
        line_addr = byte_addr & ~0x1F
        lane = (byte_addr >> 3) & 0x3
        buf = self.mem.setdefault(line_addr, bytearray(32))
        buf[lane * 8 : lane * 8 + 8] = (value & MAX_U64).to_bytes(8, "little")

    def start(self) -> None:
        assert not self._running
        self._running = True
        self._task = cocotb.start_soon(self._run())

    def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        dut = self.dut
        stall_remaining: int | None = None
        stalled_cmd: tuple[int, int, int, int, int] | None = None
        pending_reads: deque[list[int]] = deque()  # [cycles_until_drive, line_data]

        while self._running:
            # Sample settled DUT command outputs shortly after the rising edge.
            await settle()

            rst = int(dut.rst.value)
            d_read = int(dut.ddr_read.value)
            d_write = int(dut.ddr_write.value)
            d_addr = int(dut.ddr_address.value)
            d_wdata = int(dut.ddr_writedata.value)
            d_be = int(dut.ddr_byteenable.value)
            drain_ack = int(dut.drain_ack.value)
            inval_ack = int(dut.inval_ack.value)
            inval_line_ack = int(dut.inval_line_ack.value)
            core_wrq = int(dut.core_waitrequest.value)

            # Global command/maintenance invariants.
            assert not (d_read and d_write), "ddr_read and ddr_write asserted together"
            assert (drain_ack + inval_ack + inval_line_ack) <= 1, (
                "multiple maintenance acks asserted together"
            )
            if drain_ack or inval_ack or inval_line_ack:
                assert core_wrq == 1, "core_waitrequest must stay high during maintenance ack"
                assert d_read == 0 and d_write == 0, "DDR command active during maintenance ack"

            if rst:
                stall_remaining = None
                stalled_cmd = None
                pending_reads.clear()
                dut.ddr_waitrequest.value = 0
                dut.ddr_readdatavalid.value = 0
                dut.ddr_readdata.value = 0
                await RisingEdge(dut.clk)
                continue

            # Advance any delayed pending read response.
            rdv_out = 0
            rdata_out = 0
            if pending_reads:
                pending_reads[0][0] -= 1
                if pending_reads[0][0] == 0:
                    _, rdata_out = pending_reads.popleft()
                    rdv_out = 1

            cmd_active = bool(d_read or d_write)
            if cmd_active:
                assert (d_addr & 0x1F) == 0, f"unaligned ddr_address {d_addr:#x}"
                assert 0 <= d_addr <= MAX_U26
                if d_read:
                    assert d_be == ALL_BYTES_32, f"read ddr_byteenable={d_be:#x} != 0xFFFFFFFF"
                if d_write:
                    assert d_be != 0, "zero-byteenable write must not reach DDR"

                sig = (d_read, d_write, d_addr, d_wdata, d_be)
                if stalled_cmd is not None:
                    assert sig == stalled_cmd, (
                        f"Avalon-MM stability violation under waitrequest: "
                        f"prev={stalled_cmd} now={sig}"
                    )
                else:
                    kind = "read" if d_read else "write"
                    stall_remaining = max(0, int(self.wait_fn(kind, d_addr)))

                assert stall_remaining is not None
                if stall_remaining > 0:
                    dut.ddr_waitrequest.value = 1
                    stalled_cmd = sig
                    stall_remaining -= 1
                else:
                    dut.ddr_waitrequest.value = 0
                    stalled_cmd = None
                    stall_remaining = None
                    if d_write:
                        assert core_wrq == 1, "zero-posted-buffer violation: write retired early"
                        self.write_line_bytes(d_addr, d_wdata, d_be)
                        self.write_count += 1
                        self.trace.append(DdrTransaction("write", d_addr, d_wdata, d_be))
                    else:
                        assert core_wrq == 1, "read accepted on core port before DDR returned"
                        line_val = self.read_line_int(d_addr)
                        self.read_count += 1
                        self.trace.append(DdrTransaction("read", d_addr, 0, d_be))
                        lat = max(0, int(self.latency_fn(d_addr)))
                        if lat == 0:
                            assert rdv_out == 0, "overlapping read response in BFM"
                            rdv_out = 1
                            rdata_out = line_val
                        else:
                            pending_reads.append([lat, line_val])
            else:
                assert stalled_cmd is None, "stalled DDR command dropped before waitrequest=0"
                dut.ddr_waitrequest.value = 0

            dut.ddr_readdatavalid.value = rdv_out
            dut.ddr_readdata.value = rdata_out
            # Sample err_protocol after this cycle's DDR inputs have settled
            # (matching what edge-triggered logic sees at the upcoming RisingEdge).
            await settle()
            if not self.allow_err_protocol:
                assert int(dut.err_protocol.value) == 0, "unexpected err_protocol pulse"
            await RisingEdge(dut.clk)


async def core_write(
    dut,
    address: int,
    data: int,
    byteenable: int = 0xFF,
    *,
    uncached: bool = False,
    max_cycles: int = 64,
    back_to_back: bool = False,
) -> int:
    """Issue one 64-bit Avalon-MM write on the core port; return elapsed cycles."""
    dut.core_address.value = address & MAX_U26
    dut.core_read.value = 0
    dut.core_write.value = 1
    dut.core_writedata.value = data & MAX_U64
    dut.core_byteenable.value = byteenable & 0xFF
    dut.core_uncached.value = int(bool(uncached))

    for cycle in range(1, max_cycles + 1):
        await Timer(2, unit="ns")
        assert int(dut.core_readdatavalid.value) == 0, "readdatavalid during write"
        wrq = int(dut.core_waitrequest.value)
        await RisingEdge(dut.clk)
        if wrq == 0:
            if not back_to_back:
                dut.core_write.value = 0
                dut.core_byteenable.value = 0
                dut.core_uncached.value = 0
            return cycle
    raise AssertionError(f"core_write timed out at addr={address:#x}")


async def core_read(
    dut,
    address: int,
    byteenable: int = 0xFF,
    *,
    uncached: bool = False,
    max_cycles: int = 64,
    back_to_back: bool = False,
) -> tuple[int, int]:
    """Issue one 64-bit Avalon-MM read on the core port; return (data, elapsed cycles)."""
    dut.core_address.value = address & MAX_U26
    dut.core_read.value = 1
    dut.core_write.value = 0
    dut.core_writedata.value = 0
    dut.core_byteenable.value = byteenable & 0xFF
    dut.core_uncached.value = int(bool(uncached))

    for cycle in range(1, max_cycles + 1):
        await Timer(2, unit="ns")
        wrq = int(dut.core_waitrequest.value)
        rdv = int(dut.core_readdatavalid.value)
        rdata = int(dut.core_readdata.value) & MAX_U64
        if wrq == 1:
            assert rdv == 0, "core_readdatavalid asserted while core_waitrequest=1"
        else:
            assert rdv == 1, "expected latency-0 core_readdatavalid with core_waitrequest=0"
        await RisingEdge(dut.clk)
        if wrq == 0:
            if not back_to_back:
                dut.core_read.value = 0
                dut.core_byteenable.value = 0
                dut.core_uncached.value = 0
            return rdata, cycle
    raise AssertionError(f"core_read timed out at addr={address:#x}")


def ref_merge_u64(old: int, new: int, be: int) -> int:
    out = old
    for lane_b in range(8):
        if (be >> lane_b) & 1:
            mask = 0xFF << (lane_b * 8)
            out = (out & ~mask) | (new & mask)
    return out


@cocotb.test()
async def test_reset_defaults_and_reset_recovery(dut):
    """Reset forces safe defaults even with active inputs, and recovers cleanly mid-op."""
    dut.clk.value = 0
    dut.rst.value = 1
    dut.core_address.value = 0x123456
    dut.core_read.value = 1
    dut.core_write.value = 1
    dut.core_writedata.value = 0xDEADBEEFCAFEBABE
    dut.core_byteenable.value = 0xFF
    dut.core_uncached.value = 1
    dut.ddr_waitrequest.value = 0
    dut.ddr_readdata.value = (1 << 256) - 1
    dut.ddr_readdatavalid.value = 1
    dut.drain_req.value = 1
    dut.inval_req.value = 1
    dut.inval_line_req.value = 1
    dut.inval_line_addr.value = 0x123456
    start_clock(dut)
    await step(dut, 2)

    assert int(dut.core_waitrequest.value) == 1
    assert int(dut.core_readdatavalid.value) == 0
    assert int(dut.core_readdata.value) == 0
    assert int(dut.ddr_read.value) == 0
    assert int(dut.ddr_write.value) == 0
    assert int(dut.ddr_address.value) == 0
    assert int(dut.ddr_writedata.value) == 0
    assert int(dut.ddr_byteenable.value) == 0
    assert int(dut.drain_ack.value) == 0
    assert int(dut.inval_ack.value) == 0
    assert int(dut.inval_line_ack.value) == 0
    assert int(dut.busy.value) == 0
    assert int(dut.err_protocol.value) == 0

    drive_idle_inputs(dut)
    dut.rst.value = 0
    await settle()
    assert int(dut.core_waitrequest.value) == 1
    assert int(dut.busy.value) == 0
    assert int(dut.err_protocol.value) == 0

    # Start a write stalled on DDR, then assert synchronous rst mid-stall.
    dut.core_address.value = 0x000040
    dut.core_write.value = 1
    dut.core_writedata.value = 0x1122334455667788
    dut.core_byteenable.value = 0xFF
    dut.ddr_waitrequest.value = 1
    await step(dut, 1)  # Idle -> Lookup
    assert int(dut.ddr_write.value) == 0
    assert int(dut.busy.value) == 1
    await step(dut, 1)  # Lookup -> IssueWrite
    assert int(dut.ddr_write.value) == 1
    assert int(dut.busy.value) == 1

    dut.rst.value = 1
    await settle()
    assert int(dut.ddr_write.value) == 0
    assert int(dut.core_waitrequest.value) == 1
    assert int(dut.busy.value) == 0
    await step(dut, 1)

    drive_idle_inputs(dut)
    dut.rst.value = 0
    await step(dut, 1)
    assert int(dut.ddr_write.value) == 0
    assert int(dut.busy.value) == 0

    # Verify normal read/write works cleanly after mid-flight reset.
    bfm = Ddr256SlaveBfm(dut, wait_fn=lambda *_: 1, latency_fn=lambda *_: 2)
    bfm.start()
    try:
        await core_write(dut, 0x000040, 0x0102030405060708, 0xFF)
        got, _ = await core_read(dut, 0x000040)
        assert got == 0x0102030405060708
    finally:
        bfm.stop()


@cocotb.test()
async def test_all_lanes_byteenables_boundaries_and_zero_be(dut):
    """Verify all 4 64-bit lanes, SB/SH/SW/SD byte enables, 64 MiB boundaries, and BE=0."""
    await reset_dut(dut)
    bfm = Ddr256SlaveBfm(dut, wait_fn=lambda *_: 0, latency_fn=lambda *_: 1)
    bfm.start()
    try:
        # Seed a full 32-byte line at base 0x000_0000 and at top 64 MiB line 0x3FF_FFE0.
        for line_base in (0x0000000, 0x0001020, 0x3FFFFE0):
            expected = [
                0xA000_0000_0000_0000 | (line_base << 4) | lane
                for lane in range(4)
            ]
            for lane in range(4):
                addr = line_base + lane * 8
                await core_write(dut, addr, expected[lane], 0xFF)
                tx = bfm.trace[-1]
                assert tx.kind == "write"
                assert tx.address == line_base
                assert tx.byteenable == (0xFF << (lane * 8))
                assert tx.writedata == (expected[lane] << (lane * 64))

            # Verify all 4 lanes read back independently without cross-lane corruption.
            for lane in range(4):
                got, _ = await core_read(dut, line_base + lane * 8)
                assert got == expected[lane]

            # Exercise SB (8 positions), SH (4 positions), SW (2 positions), SD
            # across all 4 lanes, plus non-zero addr[2:0] ignored by line/lane decode.
            patterns = [
                (0x01, 0x0000_0000_0000_00B0, 0),
                (0x02, 0x0000_0000_0000_B100, 1),
                (0x04, 0x0000_0000_00B2_0000, 2),
                (0x08, 0x0000_0000_B300_0000, 3),
                (0x10, 0x0000_00B4_0000_0000, 4),
                (0x20, 0x0000_B500_0000_0000, 5),
                (0x40, 0x00B6_0000_0000_0000, 6),
                (0x80, 0xB700_0000_0000_0000, 7),
                (0x03, 0x0000_0000_0000_C1C0, 0),
                (0x0C, 0x0000_0000_C3C2_0000, 2),
                (0x30, 0x0000_C5C4_0000_0000, 4),
                (0xC0, 0xC7C6_0000_0000_0000, 6),
                (0x0F, 0x0000_0000_D3D2_D1D0, 0),
                (0xF0, 0xD7D6_D5D4_0000_0000, 4),
                (0xFF, 0xE7E6_E5E4_E3E2_E1E0 ^ (lane_salt := (line_base & 0xFF)), 0),
            ]
            for lane in range(4):
                for be, wdata, sub_offset in patterns:
                    wval = (wdata ^ (lane << 56)) & MAX_U64
                    addr = line_base + lane * 8 + sub_offset
                    await core_write(dut, addr, wval, be)
                    tx = bfm.trace[-1]
                    assert tx.address == line_base
                    assert tx.byteenable == (be << (lane * 8))
                    assert tx.writedata == (wval << (lane * 64))
                    expected[lane] = ref_merge_u64(expected[lane], wval, be)
                for check_lane in range(4):
                    got, _ = await core_read(dut, line_base + check_lane * 8)
                    assert got == expected[check_lane]

        # Zero-byteenable write must complete locally with ZERO DDR writes issued.
        writes_before = bfm.write_count
        await core_write(dut, 0x0000008, 0xFFFFFFFFFFFFFFFF, byteenable=0x00)
        assert bfm.write_count == writes_before
        got, _ = await core_read(dut, 0x0000008)
        assert got == bfm.read_u64(0x0000008)
    finally:
        bfm.stop()


@cocotb.test()
async def test_read_latency_zero_and_delayed_responses(dut):
    """Both same-edge (latency 0) and delayed (latency 1..10) DDR reads work across all lanes."""
    await reset_dut(dut)
    latencies = [0, 0, 1, 2, 5, 10]
    lat_idx = 0

    def next_lat(_addr: int) -> int:
        nonlocal lat_idx
        val = latencies[lat_idx % len(latencies)]
        lat_idx += 1
        return val

    bfm = Ddr256SlaveBfm(dut, wait_fn=lambda _k, a: (a >> 5) % 3, latency_fn=next_lat)
    bfm.start()
    try:
        for line_i in range(6):
            base = line_i * 32
            for lane in range(4):
                bfm.seed_u64(base + lane * 8, 0x55AA_0000_0000_0000 | (line_i << 16) | lane)
        for line_i in range(6):
            base = line_i * 32
            for lane in range(4):
                got, _ = await core_read(dut, base + lane * 8, byteenable=0x0F)
                expected = 0x55AA_0000_0000_0000 | (line_i << 16) | lane
                assert got == expected, f"line={line_i} lane={lane} got={got:#x} exp={expected:#x}"
    finally:
        bfm.stop()


@cocotb.test()
async def test_backpressure_and_zero_posted_write_buffer(dut):
    """DDR waitrequest stalls keep DDR outputs bit-stable and never retire core writes early."""
    await reset_dut(dut)

    # Direct cycle-exact check of write backpressure (12 stall cycles).
    dut.core_address.value = 0x000128  # line 0x120, lane 1
    dut.core_write.value = 1
    dut.core_writedata.value = 0xCAFEBABE_12345678
    dut.core_byteenable.value = 0x5A
    dut.ddr_waitrequest.value = 1

    await step(dut, 1)  # Idle -> Lookup
    assert int(dut.ddr_write.value) == 0
    assert int(dut.core_waitrequest.value) == 1
    assert int(dut.busy.value) == 1
    await step(dut, 1)  # Lookup -> IssueWrite
    expected_wdata = 0xCAFEBABE_12345678 << 64
    expected_be = 0x5A << 8

    for stall_cycle in range(12):
        assert int(dut.ddr_write.value) == 1
        assert int(dut.ddr_read.value) == 0
        assert int(dut.ddr_address.value) == 0x000120
        assert int(dut.ddr_writedata.value) == expected_wdata
        assert int(dut.ddr_byteenable.value) == expected_be
        assert int(dut.core_waitrequest.value) == 1, f"retired early on stall {stall_cycle}"
        assert int(dut.busy.value) == 1
        assert int(dut.err_protocol.value) == 0
        await step(dut, 1)

    # Release ddr_waitrequest: DDR accepts on this rising edge; core still sees waitrequest=1
    # during IssueWrite and only gets core_waitrequest=0 on the following WriteAck cycle.
    dut.ddr_waitrequest.value = 0
    await settle()
    assert int(dut.core_waitrequest.value) == 1, "combinational path from ddr_waitrequest!"
    await step(dut, 1)  # IssueWrite -> WriteAck

    assert int(dut.ddr_write.value) == 0
    assert int(dut.core_waitrequest.value) == 0
    assert int(dut.core_readdatavalid.value) == 0
    assert int(dut.busy.value) == 1
    await step(dut, 1)  # WriteAck -> Idle

    dut.core_write.value = 0
    await settle()
    assert int(dut.core_waitrequest.value) == 1
    assert int(dut.busy.value) == 0


@cocotb.test()
async def test_drain_and_inval_idle_priority_and_mid_transaction(dut):
    """Maintenance handshakes work while idle, prioritize drain, and complete mid-flight ops."""
    await reset_dut(dut)

    # 1. Idle drain 4-phase handshake.
    dut.drain_req.value = 1
    await step(dut, 1)
    assert int(dut.drain_ack.value) == 1
    assert int(dut.inval_ack.value) == 0
    assert int(dut.core_waitrequest.value) == 1
    assert int(dut.busy.value) == 1
    await step(dut, 2)
    assert int(dut.drain_ack.value) == 1
    dut.drain_req.value = 0
    await step(dut, 1)
    assert int(dut.drain_ack.value) == 0
    assert int(dut.busy.value) == 0

    # 2. Simultaneous drain_req + inval_req while idle -> drain wins, then inval runs next.
    dut.drain_req.value = 1
    dut.inval_req.value = 1
    await step(dut, 1)
    assert int(dut.drain_ack.value) == 1
    assert int(dut.inval_ack.value) == 0
    dut.drain_req.value = 0
    await step(dut, 1)  # DrainAck -> Idle (clean 1-cycle gap)
    assert int(dut.drain_ack.value) == 0
    assert int(dut.inval_ack.value) == 0
    assert int(dut.core_waitrequest.value) == 1
    await step(dut, 1)  # Idle -> InvalAck
    assert int(dut.inval_ack.value) == 1
    assert int(dut.drain_ack.value) == 0
    assert int(dut.core_waitrequest.value) == 1
    dut.inval_req.value = 0
    await step(dut, 1)
    assert int(dut.inval_ack.value) == 0
    assert int(dut.busy.value) == 0

    # 3. Drain asserted MID-WRITE during DDR backpressure; next core command stalls until drain ends.
    dut.core_address.value = 0x000210  # line 0x200, lane 2
    dut.core_write.value = 1
    dut.core_writedata.value = 0x1111_2222_3333_4444
    dut.core_byteenable.value = 0xFF
    dut.ddr_waitrequest.value = 1
    await step(dut, 2)  # Idle -> Lookup -> IssueWrite
    assert int(dut.ddr_write.value) == 1

    dut.drain_req.value = 1
    await step(dut, 2)  # Still stalled on DDR: drain_ack must stay 0!
    assert int(dut.drain_ack.value) == 0
    assert int(dut.ddr_write.value) == 1
    assert int(dut.ddr_address.value) == 0x000200

    dut.ddr_waitrequest.value = 0
    await step(dut, 1)  # IssueWrite -> WriteAck
    assert int(dut.core_waitrequest.value) == 0
    assert int(dut.drain_ack.value) == 0
    assert int(dut.ddr_write.value) == 0
    await step(dut, 1)  # WriteAck -> DrainAck (directly, blocking back-to-back core cmds!)

    # Keep driving a new back-to-back core write while drain_req is high.
    dut.core_address.value = 0x000218
    dut.core_writedata.value = 0x9999_8888_7777_6666
    await settle()
    assert int(dut.drain_ack.value) == 1
    assert int(dut.core_waitrequest.value) == 1
    assert int(dut.ddr_write.value) == 0
    await step(dut, 2)
    assert int(dut.drain_ack.value) == 1
    assert int(dut.ddr_write.value) == 0

    # Drop drain_req -> returns to Idle, then picks up the waiting back-to-back core write!
    dut.drain_req.value = 0
    await step(dut, 1)  # DrainAck -> Idle
    assert int(dut.drain_ack.value) == 0
    await step(dut, 2)  # Idle -> Lookup -> IssueWrite (for 0x218, lane 3)
    assert int(dut.ddr_write.value) == 1
    assert int(dut.ddr_address.value) == 0x000200
    assert int(dut.ddr_byteenable.value) == (0xFF << 24)
    await step(dut, 1)  # IssueWrite -> WriteAck
    assert int(dut.core_waitrequest.value) == 0
    await step(dut, 1)  # WriteAck -> Idle
    dut.core_write.value = 0

    # 4. Inval asserted MID-READ during WaitRead -> read data returns cleanly, then inval_ack!
    dut.core_address.value = 0x000318  # line 0x300, lane 3
    dut.core_read.value = 1
    dut.core_byteenable.value = 0xFF
    dut.ddr_waitrequest.value = 0
    dut.ddr_readdatavalid.value = 0
    await step(dut, 2)  # Idle -> Lookup -> IssueRead
    assert int(dut.ddr_read.value) == 1
    await step(dut, 1)  # IssueRead -> WaitRead
    assert int(dut.ddr_read.value) == 0

    dut.inval_req.value = 1
    await step(dut, 2)  # Waiting for DDR read data: inval_ack must remain 0!
    assert int(dut.inval_ack.value) == 0
    assert int(dut.core_readdatavalid.value) == 0

    dut.ddr_readdata.value = 0xABCD_EF01_2345_6789 << 192
    dut.ddr_readdatavalid.value = 1
    await step(dut, 1)  # WaitRead -> ReadAckRespond
    dut.ddr_readdatavalid.value = 0
    await settle()
    assert int(dut.core_waitrequest.value) == 0
    assert int(dut.core_readdatavalid.value) == 1
    assert int(dut.core_readdata.value) == 0xABCD_EF01_2345_6789
    assert int(dut.inval_ack.value) == 0

    await step(dut, 1)  # ReadAckRespond -> InvalAck
    dut.core_read.value = 0
    await settle()
    assert int(dut.inval_ack.value) == 1
    assert int(dut.core_waitrequest.value) == 1
    assert int(dut.core_readdatavalid.value) == 0

    dut.inval_req.value = 0
    await step(dut, 1)
    assert int(dut.inval_ack.value) == 0
    assert int(dut.busy.value) == 0


@cocotb.test()
async def test_protocol_error_detection(dut):
    """Illegal core_read&&core_write and spurious ddr_readdatavalid pulse err_protocol."""
    await reset_dut(dut)

    # 1. Simultaneous core_read && core_write in Idle.
    dut.core_address.value = 0x000000
    dut.core_read.value = 1
    dut.core_write.value = 1
    dut.core_byteenable.value = 0xFF
    await settle()
    assert int(dut.err_protocol.value) == 1
    assert int(dut.core_waitrequest.value) == 1
    await step(dut, 1)
    assert int(dut.ddr_read.value) == 0
    assert int(dut.ddr_write.value) == 0
    dut.core_read.value = 0
    dut.core_write.value = 0
    await settle()
    assert int(dut.err_protocol.value) == 0

    # 2. Spurious ddr_readdatavalid in Idle.
    dut.ddr_readdatavalid.value = 1
    await settle()
    assert int(dut.err_protocol.value) == 1
    await step(dut, 1)
    dut.ddr_readdatavalid.value = 0
    await settle()
    assert int(dut.err_protocol.value) == 0

    # 3. Spurious ddr_readdatavalid during IssueWrite (write still finishes cleanly).
    dut.core_address.value = 0x000020
    dut.core_write.value = 1
    dut.core_writedata.value = 0x1234
    dut.core_byteenable.value = 0xFF
    dut.ddr_waitrequest.value = 1
    await step(dut, 2)  # Idle -> Lookup -> IssueWrite
    assert int(dut.ddr_write.value) == 1
    dut.ddr_readdatavalid.value = 1
    await settle()
    assert int(dut.err_protocol.value) == 1
    await step(dut, 1)
    dut.ddr_readdatavalid.value = 0
    dut.ddr_waitrequest.value = 0
    await step(dut, 1)  # IssueWrite -> WriteAck
    assert int(dut.core_waitrequest.value) == 0
    assert int(dut.err_protocol.value) == 0
    await step(dut, 1)  # WriteAck -> Idle
    dut.core_write.value = 0

    # 4. Spurious ddr_readdatavalid during stalled IssueRead (ddr_waitrequest=1)
    # must pulse err_protocol and NOT prematurely exit IssueRead or latch bad data.
    # (0x000020 was a write miss above -> no-write-allocate -> this read misses.)
    dut.core_address.value = 0x000020
    dut.core_read.value = 1
    dut.core_byteenable.value = 0xFF
    dut.ddr_waitrequest.value = 1
    await step(dut, 2)  # Idle -> Lookup -> IssueRead
    assert int(dut.ddr_read.value) == 1
    dut.ddr_readdata.value = 0xBAD0_BAD0_BAD0_BAD0
    dut.ddr_readdatavalid.value = 1
    await settle()
    assert int(dut.err_protocol.value) == 1
    await step(dut, 1)
    assert int(dut.ddr_read.value) == 1, "prematurely exited IssueRead on spurious rdv"
    assert int(dut.core_readdatavalid.value) == 0

    # Now accept the real latency-0 response with good data.
    dut.ddr_waitrequest.value = 0
    dut.ddr_readdata.value = 0x600D_F00D_1234_5678
    dut.ddr_readdatavalid.value = 1
    await settle()
    assert int(dut.err_protocol.value) == 0
    await step(dut, 1)  # IssueRead -> ReadAckRespond
    dut.ddr_readdatavalid.value = 0
    await settle()
    assert int(dut.core_waitrequest.value) == 0
    assert int(dut.core_readdatavalid.value) == 1
    assert int(dut.core_readdata.value) == 0x600D_F00D_1234_5678
    await step(dut, 1)  # ReadAckRespond -> Idle
    dut.core_read.value = 0

    # 5. Spurious ddr_readdatavalid during DrainAck.
    dut.drain_req.value = 1
    await step(dut, 1)
    dut.ddr_readdatavalid.value = 1
    await settle()
    assert int(dut.err_protocol.value) == 1
    assert int(dut.drain_ack.value) == 1
    dut.ddr_readdatavalid.value = 0
    dut.drain_req.value = 0
    await step(dut, 1)
    assert int(dut.err_protocol.value) == 0
    assert int(dut.drain_ack.value) == 0


@cocotb.test()
async def test_randomized_scoreboard_with_backpressure_and_maintenance(dut):
    """250 randomized back-to-back ops + random stalls, latencies, and maintenance."""
    await reset_dut(dut)
    rng = random.Random(0x2026CA5E)
    bfm = Ddr256SlaveBfm(
        dut,
        wait_fn=lambda _kind, _addr: rng.randint(0, 6),
        latency_fn=lambda _addr: rng.randint(0, 5),
    )
    bfm.start()

    # Pool of 16 lines including bottom (0x0) and top (0x3FF_FFE0) of 64 MiB window.
    line_pool = [
        0x0000000,
        0x0000020,
        0x0000040,
        0x0000FC0,
        0x0001000,
        0x0002000,
        0x0003000,
        0x0004000,
        0x0005000,
        0x0006000,
        0x0007000,
        0x0100000,
        0x1234560,
        0x2AAAAC0,
        0x3FFFFC0,
        0x3FFFFE0,
    ]
    rv64_be_pool = [
        0x00,  # zero-BE no-op
        0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80,  # SB
        0x03, 0x0C, 0x30, 0xC0,  # SH
        0x0F, 0xF0,  # SW
        0xFF, 0xFF, 0xFF,  # SD (weighted higher)
    ]

    ref_mem: dict[int, int] = {}
    for line in line_pool:
        for lane in range(4):
            addr = line + lane * 8
            val = rng.getrandbits(64)
            ref_mem[addr] = val
            bfm.seed_u64(addr, val)

    async def pulse_maintenance(kind: str) -> None:
        req = dut.drain_req if kind == "drain" else dut.inval_req
        ack = dut.drain_ack if kind == "drain" else dut.inval_ack
        req.value = 1
        for _ in range(40):
            await Timer(2, unit="ns")
            if int(ack.value) == 1:
                break
            await RisingEdge(dut.clk)
        else:
            raise AssertionError(f"{kind}_ack timed out")
        await RisingEdge(dut.clk)
        req.value = 0
        for _ in range(10):
            await Timer(2, unit="ns")
            if int(ack.value) == 0:
                return
            await RisingEdge(dut.clk)
        raise AssertionError(f"{kind}_ack failed to deassert")

    try:
        for op_idx in range(250):
            line = rng.choice(line_pool)
            lane = rng.randint(0, 3)
            aligned_addr = line + lane * 8
            # Occasionally pass non-zero addr[2:0] to verify masking.
            cmd_addr = aligned_addr + (rng.randint(0, 7) if rng.random() < 0.2 else 0)
            # Occasionally launch a concurrent maintenance request mid-transaction!
            maint_task = None
            if rng.random() < 0.12:
                maint_kind = "drain" if rng.random() < 0.5 else "inval"

                async def delayed_maint(k: str = maint_kind, delay: int = rng.randint(0, 3)):
                    for _ in range(delay):
                        await RisingEdge(dut.clk)
                    await pulse_maintenance(k)

                maint_task = cocotb.start_soon(delayed_maint())

            # Do not leave a stale command asserted while awaiting post-op maintenance.
            keep_b2b = (maint_task is None) and (rng.random() < 0.65)

            if rng.random() < 0.5:
                be = rng.choice(rv64_be_pool)
                wdata = rng.getrandbits(64)
                writes_before = bfm.write_count
                await core_write(
                    dut,
                    cmd_addr,
                    wdata,
                    be,
                    max_cycles=128,
                    back_to_back=keep_b2b,
                )
                if be == 0:
                    assert bfm.write_count == writes_before
                else:
                    assert bfm.write_count == writes_before + 1
                    ref_mem[aligned_addr] = ref_merge_u64(ref_mem[aligned_addr], wdata, be)
            else:
                be = rng.choice([0x01, 0x0F, 0xF0, 0xFF])
                got, _ = await core_read(
                    dut,
                    cmd_addr,
                    be,
                    max_cycles=128,
                    back_to_back=keep_b2b,
                )
                assert got == ref_mem[aligned_addr], (
                    f"op {op_idx}: addr={aligned_addr:#x} got={got:#x} exp={ref_mem[aligned_addr]:#x}"
                )

            if maint_task is not None:
                await maint_task

        # Clear core signals and do a final full-memory verification sweep.
        dut.core_read.value = 0
        dut.core_write.value = 0
        await step(dut, 1)
        for addr, expected in ref_mem.items():
            assert bfm.read_u64(addr) == expected
            got, _ = await core_read(dut, addr, 0xFF)
            assert got == expected
    finally:
        bfm.stop()


# ===========================================================================
# Cache-storage contract tests (16 KiB direct-mapped, 512 sets x 32 B,
# synchronous write-through, no-write-allocate).
# ===========================================================================
async def run_inval_handshake(dut) -> None:
    """Execute one complete 4-phase inval_req -> inval_ack handshake."""
    dut.inval_req.value = 1
    for _ in range(32):
        await Timer(2, unit="ns")
        if int(dut.inval_ack.value) == 1:
            break
        await RisingEdge(dut.clk)
    else:
        raise AssertionError("inval_ack timed out")
    await RisingEdge(dut.clk)
    dut.inval_req.value = 0
    for _ in range(10):
        await Timer(2, unit="ns")
        if int(dut.inval_ack.value) == 0:
            await RisingEdge(dut.clk)
            return
        await RisingEdge(dut.clk)
    raise AssertionError("inval_ack failed to deassert")


@cocotb.test()
async def test_cache_read_hit_avoids_ddr_traffic(dut):
    """Read hits serve all 4 lanes with zero DDR reads; same-index different-tag evicts."""
    await reset_dut(dut)
    bfm = Ddr256SlaveBfm(dut, wait_fn=lambda *_: 1, latency_fn=lambda *_: 3)
    bfm.start()
    try:
        # 16 KiB direct-mapped stride = 512 * 32 = 0x4000.
        # line_a and line_b alias to the same set index (0x15) with distinct tags (0 vs 1).
        line_a = 0x000_02A0
        line_b = 0x000_42A0
        # Boundary tags: tag 0x000 (set 0) and tag 0xFFF (set 511, top of 64 MiB).
        line_lo = 0x000_0000
        line_hi = 0x3FF_FFE0

        for tag_seed, base in ((1, line_a), (2, line_b), (3, line_lo), (4, line_hi)):
            for lane in range(4):
                bfm.seed_u64(base + lane * 8, (tag_seed << 56) | (base << 8) | lane)

        # Cold miss on lane 0 of line_a -> 1 DDR read fills all 4 lanes.
        got, miss_cycles = await core_read(dut, line_a)
        assert got == bfm.read_u64(line_a)
        assert bfm.read_count == 1

        # Subsequent reads to all 4 lanes (including non-zero addr[2:0]) must hit locally.
        for lane in range(4):
            got, hit_cycles = await core_read(dut, line_a + lane * 8 + lane)
            assert got == bfm.read_u64(line_a + lane * 8)
            assert bfm.read_count == 1, f"unexpected DDR read on lane {lane} hit"
            assert hit_cycles == 3, f"expected 3-cycle read hit (Idle->Lookup->Ack), got {hit_cycles}"
            assert hit_cycles < miss_cycles

        # Reading line_b (same set index, different tag) causes a conflict miss & eviction.
        got, _ = await core_read(dut, line_b + 16)
        assert got == bfm.read_u64(line_b + 16)
        assert bfm.read_count == 2
        for lane in range(4):
            got, _ = await core_read(dut, line_b + lane * 8)
            assert got == bfm.read_u64(line_b + lane * 8)
            assert bfm.read_count == 2

        # line_a was evicted by line_b, so reading line_a again must miss and refill.
        got, _ = await core_read(dut, line_a + 24)
        assert got == bfm.read_u64(line_a + 24)
        assert bfm.read_count == 3

        # Boundary tag/index extremes (0x000_0000 and 0x3FF_FFE0) both cache independently.
        for base in (line_lo, line_hi):
            reads_before = bfm.read_count
            got, _ = await core_read(dut, base)
            assert got == bfm.read_u64(base)
            assert bfm.read_count == reads_before + 1
            for lane in range(4):
                got, _ = await core_read(dut, base + lane * 8)
                assert got == bfm.read_u64(base + lane * 8)
                assert bfm.read_count == reads_before + 1
    finally:
        bfm.stop()


@cocotb.test()
async def test_cache_invalidate_forces_refill(dut):
    """inval_req/ack clears all 512 valid bits (incl. set 511 and mid-refill lines)."""
    await reset_dut(dut)
    bfm = Ddr256SlaveBfm(dut, wait_fn=lambda *_: 0, latency_fn=lambda *_: 2)
    bfm.start()
    try:
        # Exercise both a low set (index 8) and the highest set (index 511 -> bit 511).
        lines = (0x000_0100, 0x000_3FE0)
        for base in lines:
            for lane in range(4):
                bfm.seed_u64(base + lane * 8, 0x1111_0000_0000_0000 | base | lane)

        # Warm both lines in cache.
        for base in lines:
            got, _ = await core_read(dut, base)
            assert got == bfm.read_u64(base)
        assert bfm.read_count == 2

        # Mutate backing DDR directly (simulating HPS staging) without notifying cache.
        for base in lines:
            for lane in range(4):
                bfm.seed_u64(base + lane * 8, 0x2222_0000_0000_0000 | base | lane)

        # Before invalidate, cache still returns old data with zero DDR reads.
        for base in lines:
            got, _ = await core_read(dut, base + 8)
            assert got == (0x1111_0000_0000_0000 | base | 1)
        assert bfm.read_count == 2

        # Full 4-phase invalidate clears all 512 valid bits.
        await run_inval_handshake(dut)

        # After invalidate, both lines must miss and observe the new backing DDR contents.
        for base in lines:
            reads_before = bfm.read_count
            for lane in range(4):
                got, _ = await core_read(dut, base + lane * 8)
                assert got == (0x2222_0000_0000_0000 | base | lane)
            assert bfm.read_count == reads_before + 1

        # Mid-refill invalidation: assert inval_req while a miss read is in flight;
        # the in-flight read returns old data, then InvalAck wipes even that new line.
        mid_line = 0x000_0800
        bfm.seed_u64(mid_line, 0xAAAA_BBBB_CCCC_DDDD)

        async def trigger_mid_inval():
            await step(dut, 3)  # During WaitRead of the miss refill
            await run_inval_handshake(dut)

        inval_task = cocotb.start_soon(trigger_mid_inval())
        got, _ = await core_read(dut, mid_line)
        assert got == 0xAAAA_BBBB_CCCC_DDDD
        await inval_task

        bfm.seed_u64(mid_line, 0x5555_6666_7777_8888)
        reads_before = bfm.read_count
        got, _ = await core_read(dut, mid_line)
        assert got == 0x5555_6666_7777_8888
        assert bfm.read_count == reads_before + 1
    finally:
        bfm.stop()


@cocotb.test()
async def test_cache_write_through_coherence(dut):
    """Partial-BE write hits merge cleanly + write through; write misses are no-write-allocate."""
    await reset_dut(dut)
    bfm = Ddr256SlaveBfm(dut, wait_fn=lambda *_: 1, latency_fn=lambda *_: 2)
    bfm.start()
    try:
        # line_a and line_b share set index 0x28 with distinct tags (0 vs 1).
        line_a = 0x000_0500
        line_b = 0x000_4500
        expected_a = [
            0x0102_0304_0506_0708,
            0x1112_1314_1516_1718,
            0x2122_2324_2526_2728,
            0x3132_3334_3536_3738,
        ]
        for lane in range(4):
            bfm.seed_u64(line_a + lane * 8, expected_a[lane])
            bfm.seed_u64(line_b + lane * 8, 0x9000_0000_0000_0000 | lane)

        # Warm line_a in cache (1 DDR read).
        got, _ = await core_read(dut, line_a)
        assert got == expected_a[0]
        assert bfm.read_count == 1

        # Partial-BE and full-BE write hits across all 4 lanes + BE=0 local no-op.
        writes = [
            (0, 0x01, 0x0000_0000_0000_00AA),  # SB byte 0
            (0, 0x80, 0xBB00_0000_0000_0000),  # SB byte 7
            (1, 0x0C, 0x0000_0000_CCDD_0000),  # SH bytes 2..3
            (2, 0xF0, 0xEEFF_1234_0000_0000),  # SW upper word
            (3, 0x5A, 0xFE_DC_BA_98_76_54_32_10),  # non-contiguous BE
            (1, 0xFF, 0xCAFE_BABE_DEAD_BEEF),  # full SD
            (2, 0x00, 0xFFFF_FFFF_FFFF_FFFF),  # zero-BE local no-op
        ]
        for lane, be, wdata in writes:
            writes_before = bfm.write_count
            await core_write(dut, line_a + lane * 8, wdata, be)
            if be == 0:
                assert bfm.write_count == writes_before
            else:
                assert bfm.write_count == writes_before + 1
                expected_a[lane] = ref_merge_u64(expected_a[lane], wdata, be)
            # Immediate backing DDR visibility (zero posted write buffer).
            assert bfm.read_u64(line_a + lane * 8) == expected_a[lane]

            # Every lane of line_a must still HIT in cache with exact merged bytes!
            for check_lane in range(4):
                got, _ = await core_read(dut, line_a + check_lane * 8)
                assert got == expected_a[check_lane], (
                    f"lane {check_lane} mismatch after write (lane={lane}, be={be:#x}): "
                    f"got={got:#x} exp={expected_a[check_lane]:#x}"
                )
            assert bfm.read_count == 1, "write hit caused unexpected DDR read"

        # No-write-allocate: writing line_b (same set index, different tag) writes DDR
        # without evicting or corrupting cached line_a, and without allocating line_b.
        writes_before = bfm.write_count
        await core_write(dut, line_b + 8, 0xABCD_1234_5678_EF01, 0xFF)
        assert bfm.write_count == writes_before + 1
        assert bfm.read_u64(line_b + 8) == 0xABCD_1234_5678_EF01

        # line_a must still hit in cache with all 4 lanes intact!
        for lane in range(4):
            got, _ = await core_read(dut, line_a + lane * 8)
            assert got == expected_a[lane]
        assert bfm.read_count == 1, "write miss evicted cached line (violated no-write-allocate)"

        # Reading line_b must miss in cache and observe the written-through value from DDR.
        got, _ = await core_read(dut, line_b + 8)
        assert got == 0xABCD_1234_5678_EF01
        assert bfm.read_count == 2
    finally:
        bfm.stop()


async def run_inval_line_handshake(dut, addr: int) -> None:
    """Execute one complete 4-phase inval_line_req -> inval_line_ack handshake."""
    dut.inval_line_addr.value = addr & MAX_U26
    dut.inval_line_req.value = 1
    for _ in range(32):
        await Timer(2, unit="ns")
        if int(dut.inval_line_ack.value) == 1:
            break
        await RisingEdge(dut.clk)
    else:
        raise AssertionError(f"inval_line_ack timed out for addr={addr:#x}")
    await RisingEdge(dut.clk)
    dut.inval_line_req.value = 0
    for _ in range(10):
        await Timer(2, unit="ns")
        if int(dut.inval_line_ack.value) == 0:
            await RisingEdge(dut.clk)
            return
        await RisingEdge(dut.clk)
    raise AssertionError(f"inval_line_ack failed to deassert for addr={addr:#x}")


@cocotb.test()
async def test_cache_targeted_line_invalidate_hit_mismatch_and_zero_ddr(dut):
    """Targeted inval_line clears ONLY matching (tag,index), preserves tag mismatches & other sets, zero DDR traffic."""
    await reset_dut(dut)
    bfm = Ddr256SlaveBfm(dut, wait_fn=lambda *_: 1, latency_fn=lambda *_: 2)
    bfm.start()
    try:
        # line_a and line_alias share set index 0x15 with distinct tags (0 vs 1).
        line_a = 0x000_02A0
        line_alias = 0x000_42A0
        line_neighbor = 0x000_02C0  # set 0x16
        line_lo = 0x000_0000        # set 0, tag 0x000
        line_lo_alias = 0x000_4000  # set 0, tag 0x001
        line_hi = 0x3FF_FFE0        # set 511, tag 0xFFF
        line_hi_alias = 0x3FB_FFE0  # set 511, tag 0xFFE

        cached_lines = (line_a, line_neighbor, line_lo, line_hi)
        for idx, base in enumerate(cached_lines, start=1):
            for lane in range(4):
                bfm.seed_u64(base + lane * 8, (idx << 56) | (base << 8) | lane)
            got, _ = await core_read(dut, base)
            assert got == bfm.read_u64(base)
        assert bfm.read_count == 4
        assert bfm.write_count == 0

        # Mutate backing DDR for ALL four cached lines (simulating HPS DMA).
        for idx, base in enumerate(cached_lines, start=1):
            for lane in range(4):
                bfm.seed_u64(base + lane * 8, (0x80 | idx) << 56 | (base << 8) | lane)

        # 1. Tag-mismatch targeted invalidations on line_alias, line_lo_alias, line_hi_alias:
        #    MUST preserve every cached line and generate ZERO DDR traffic!
        for alias_addr in (line_alias + 7, line_lo_alias + 31, line_hi_alias + 13):
            await run_inval_line_handshake(dut, alias_addr)
        assert bfm.read_count == 4 and bfm.write_count == 0

        # All four cached lines must still HIT with their OLD data!
        for idx, base in enumerate(cached_lines, start=1):
            got, _ = await core_read(dut, base + 8)
            assert got == ((idx << 56) | (base << 8) | 1), (
                f"tag-mismatch inval_line evicted cached line {base:#x}!"
            )
        assert bfm.read_count == 4

        # 2. Targeted invalidate of line_a using UNALIGNED offset (+19):
        #    clears ONLY line_a; neighbor, lo, and hi MUST remain cached hits!
        await run_inval_line_handshake(dut, line_a + 19)
        assert bfm.read_count == 4 and bfm.write_count == 0

        # line_neighbor, line_lo, line_hi still hit old data with ZERO DDR reads.
        for idx, base in ((2, line_neighbor), (3, line_lo), (4, line_hi)):
            got, _ = await core_read(dut, base + 16)
            assert got == ((idx << 56) | (base << 8) | 2)
        assert bfm.read_count == 4

        # line_a misses and refills the NEW backing DDR data across all 4 lanes!
        for lane in range(4):
            got, _ = await core_read(dut, line_a + lane * 8)
            assert got == ((0x81 << 56) | (line_a << 8) | lane)
        assert bfm.read_count == 5

        # 3. Targeted invalidate of boundary sets (set 0 tag 0, set 511 tag 0xFFF).
        await run_inval_line_handshake(dut, line_lo + 31)
        await run_inval_line_handshake(dut, line_hi + 5)
        assert bfm.read_count == 5 and bfm.write_count == 0

        # line_neighbor still hits old data!
        got, _ = await core_read(dut, line_neighbor + 24)
        assert got == ((2 << 56) | (line_neighbor << 8) | 3)
        assert bfm.read_count == 5

        # line_lo and line_hi refill new DDR data!
        got_lo, _ = await core_read(dut, line_lo)
        assert got_lo == ((0x83 << 56) | (line_lo << 8) | 0)
        got_hi, _ = await core_read(dut, line_hi + 24)
        assert got_hi == ((0x84 << 56) | (line_hi << 8) | 3)
        assert bfm.read_count == 7
        assert bfm.write_count == 0
    finally:
        bfm.stop()


@cocotb.test()
async def test_cache_targeted_line_invalidate_mid_flight_and_priority(dut):
    """Verify drain > inval > inval_line priority and mid-read/mid-write targeted line invalidate ordering."""
    await reset_dut(dut)
    bfm = Ddr256SlaveBfm(dut, wait_fn=lambda *_: 1, latency_fn=lambda *_: 3)
    bfm.start()
    try:
        # 1. Priority when drain_req + inval_req + inval_line_req are asserted together:
        #    drain_ack -> inval_ack -> inval_line_ack.
        dut.drain_req.value = 1
        dut.inval_req.value = 1
        dut.inval_line_req.value = 1
        dut.inval_line_addr.value = 0x000_0100
        await step(dut, 1)
        assert int(dut.drain_ack.value) == 1
        assert int(dut.inval_ack.value) == 0
        assert int(dut.inval_line_ack.value) == 0
        dut.drain_req.value = 0
        await step(dut, 1)  # DrainAck -> Idle
        assert int(dut.drain_ack.value) == 0
        await step(dut, 1)  # Idle -> InvalAck
        assert int(dut.inval_ack.value) == 1
        assert int(dut.inval_line_ack.value) == 0
        dut.inval_req.value = 0
        await step(dut, 1)  # InvalAck -> Idle
        assert int(dut.inval_ack.value) == 0
        await step(dut, 1)  # Idle -> InvalLineLookup
        assert int(dut.inval_line_ack.value) == 0
        await step(dut, 1)  # InvalLineLookup -> InvalLineAck
        assert int(dut.inval_line_ack.value) == 1
        dut.inval_line_req.value = 0
        await step(dut, 1)  # InvalLineAck -> Idle
        assert int(dut.inval_line_ack.value) == 0
        assert int(dut.busy.value) == 0

        # 2. Mid-refill targeted invalidate on the SAME line: in-flight refill returns
        #    old data, then InvalLineLookup immediately clears the newly refilled line.
        mid_line = 0x000_0800
        bfm.seed_u64(mid_line, 0x1111_2222_3333_4444)

        async def trigger_mid_inval_same():
            await step(dut, 3)
            await run_inval_line_handshake(dut, mid_line + 12)

        t1 = cocotb.start_soon(trigger_mid_inval_same())
        got, _ = await core_read(dut, mid_line)
        assert got == 0x1111_2222_3333_4444
        await t1

        bfm.seed_u64(mid_line, 0x5555_6666_7777_8888)
        reads_before = bfm.read_count
        got, _ = await core_read(dut, mid_line)
        assert got == 0x5555_6666_7777_8888
        assert bfm.read_count == reads_before + 1

        # 3. Mid-refill targeted invalidate on a DIFFERENT tag at the same set:
        #    in-flight refill completes AND stays valid (not evicted!).
        mid_line2 = 0x000_0820
        mid_line2_alias = 0x000_4820
        bfm.seed_u64(mid_line2, 0xAAAA_0000_BBBB_0000)

        async def trigger_mid_inval_alias():
            await step(dut, 3)
            await run_inval_line_handshake(dut, mid_line2_alias)

        t2 = cocotb.start_soon(trigger_mid_inval_alias())
        got, _ = await core_read(dut, mid_line2)
        assert got == 0xAAAA_0000_BBBB_0000
        await t2

        bfm.seed_u64(mid_line2, 0x9999_9999_9999_9999)
        reads_before = bfm.read_count
        got, _ = await core_read(dut, mid_line2)
        assert got == 0xAAAA_0000_BBBB_0000, "mid-refill alias inval_line wrongly cleared target line!"
        assert bfm.read_count == reads_before

        # 4. Mid-write targeted invalidate: write finishes on DDR and retires cleanly,
        #    then line is invalidated so next read refills from DDR!
        writes_before = bfm.write_count

        async def trigger_mid_write_inval():
            await step(dut, 2)
            await run_inval_line_handshake(dut, mid_line2)

        t3 = cocotb.start_soon(trigger_mid_write_inval())
        await core_write(dut, mid_line2, 0xFEED_FACE_CAFE_BEEF, 0xFF)
        await t3
        assert bfm.write_count == writes_before + 1
        assert bfm.read_u64(mid_line2) == 0xFEED_FACE_CAFE_BEEF

        # Mutate DDR after write-through + invalidate -> next read MUST miss and see new DDR!
        bfm.seed_u64(mid_line2, 0x0BAD_C0DE_1234_5678)
        reads_before = bfm.read_count
        got, _ = await core_read(dut, mid_line2)
        assert got == 0x0BAD_C0DE_1234_5678
        assert bfm.read_count == reads_before + 1
    finally:
        bfm.stop()


@cocotb.test()
async def test_uncached_svpbmt_bypass_no_allocate_and_write_coherence(dut):
    """Svpbmt core_uncached=1 bypasses L1 hits, suppresses read allocation, and keeps writes coherent."""
    await reset_dut(dut)
    bfm = Ddr256SlaveBfm(dut, wait_fn=lambda *_: 1, latency_fn=lambda *_: 2)
    bfm.start()
    try:
        # line_a and line_alias share set index 0x15 (distinct tags 0 vs 1).
        # line_cold occupies an empty set index 0x40.
        line_a = 0x000_02A0
        line_alias = 0x000_42A0
        line_cold = 0x000_0800

        for lane in range(4):
            bfm.seed_u64(line_a + lane * 8, 0x1111_0000_0000_0000 | lane)
            bfm.seed_u64(line_alias + lane * 8, 0x2222_0000_0000_0000 | lane)
            bfm.seed_u64(line_cold + lane * 8, 0x4444_0000_0000_0000 | lane)

        # 1. Warm line_a via cached (PMA) read.
        got, _ = await core_read(dut, line_a, uncached=False)
        assert got == 0x1111_0000_0000_0000
        assert bfm.read_count == 1

        # External HPS mutates backing DDR for line_a behind L1.
        for lane in range(4):
            bfm.seed_u64(line_a + lane * 8, 0xAAAA_0000_0000_0000 | lane)

        # Cached read still hits stale L1 (0 DDR reads).
        got, _ = await core_read(dut, line_a + 8, uncached=False)
        assert got == 0x1111_0000_0000_0001
        assert bfm.read_count == 1

        # Uncached (NC/IO) read MUST bypass L1 hit across all 4 lanes and see fresh DDR!
        for lane in range(4):
            reads_before = bfm.read_count
            got, _ = await core_read(dut, line_a + lane * 8, uncached=True)
            assert got == (0xAAAA_0000_0000_0000 | lane)
            assert bfm.read_count == reads_before + 1

        # Cached read immediately after uncached reads still hits L1 (uncached read did NOT overwrite L1).
        reads_before = bfm.read_count
        got, _ = await core_read(dut, line_a + 16, uncached=False)
        assert got == 0x1111_0000_0000_0002
        assert bfm.read_count == reads_before

        # 2. Uncached read miss on same-set alias MUST NOT evict cached line_a or allocate line_alias!
        reads_before = bfm.read_count
        got, _ = await core_read(dut, line_alias + 8, uncached=True)
        assert got == 0x2222_0000_0000_0001
        assert bfm.read_count == reads_before + 1

        bfm.seed_u64(line_alias + 8, 0x3333_0000_0000_0001)
        got, _ = await core_read(dut, line_alias + 8, uncached=True)
        assert got == 0x3333_0000_0000_0001
        assert bfm.read_count == reads_before + 2

        # Cached line_a is STILL valid and hits with zero DDR reads!
        reads_before = bfm.read_count
        got, _ = await core_read(dut, line_a + 24, uncached=False)
        assert got == 0x1111_0000_0000_0003
        assert bfm.read_count == reads_before

        # 3. Uncached read on cold empty set MUST NOT allocate into L1!
        reads_before = bfm.read_count
        got, _ = await core_read(dut, line_cold, uncached=True)
        assert got == 0x4444_0000_0000_0000
        assert bfm.read_count == reads_before + 1

        bfm.seed_u64(line_cold, 0x5555_0000_0000_0000)
        # First cached read MUST miss and observe fresh 0x5555... from DDR!
        got, _ = await core_read(dut, line_cold, uncached=False)
        assert got == 0x5555_0000_0000_0000
        assert bfm.read_count == reads_before + 2

        # 4. Uncached write to cached line_a writes through to DDR AND updates L1 coherently!
        writes_before = bfm.write_count
        await core_write(dut, line_a, 0x0000_0000_DEAD_BEEF, byteenable=0x0F, uncached=True)
        await core_write(dut, line_a + 16, 0xCAFE_BABE_1234_5678, byteenable=0xFF, uncached=True)
        assert bfm.write_count == writes_before + 2
        # Backing DDR has updated bytes (merged over 0xAAAA_0000_0000_0000 on lane 0, full lane 2).
        assert bfm.read_u64(line_a) == 0xAAAA_0000_DEAD_BEEF
        assert bfm.read_u64(line_a + 16) == 0xCAFE_BABE_1234_5678

        # Cached (PMA) alias hits L1 with zero DDR reads and sees updated bytes!
        reads_before = bfm.read_count
        got_l0, _ = await core_read(dut, line_a, uncached=False)
        got_l2, _ = await core_read(dut, line_a + 16, uncached=False)
        assert got_l0 == 0x1111_0000_DEAD_BEEF
        assert got_l2 == 0xCAFE_BABE_1234_5678
        assert bfm.read_count == reads_before

        # Uncached read bypasses L1 and sees DDR's updated bytes!
        got_u0, _ = await core_read(dut, line_a, uncached=True)
        got_u2, _ = await core_read(dut, line_a + 16, uncached=True)
        assert got_u0 == 0xAAAA_0000_DEAD_BEEF
        assert got_u2 == 0xCAFE_BABE_1234_5678
        assert bfm.read_count == reads_before + 2

        # 5. Uncached write miss on line_alias writes through without evicting line_a or allocating line_alias!
        writes_before = bfm.write_count
        await core_write(dut, line_alias, 0x7777_8888_9999_AAAA, byteenable=0xFF, uncached=True)
        assert bfm.write_count == writes_before + 1
        assert bfm.read_u64(line_alias) == 0x7777_8888_9999_AAAA

        reads_before = bfm.read_count
        got_still, _ = await core_read(dut, line_a + 16, uncached=False)
        assert got_still == 0xCAFE_BABE_1234_5678
        assert bfm.read_count == reads_before
    finally:
        bfm.stop()
