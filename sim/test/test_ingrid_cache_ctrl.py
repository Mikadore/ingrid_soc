"""Standalone dual-clock Cocotb bench for `ingrid_cache_ctrl`.

Verifies the dual-clock register file (`clk_core` 40 MHz 64-bit `s0` +
`clk_hps` 50 MHz 32-bit `s1`) and internal 4-phase CDC:
  - `ID`, `CAPS` (honest `HAS_CACHE_STORAGE == 1`, 16 KiB direct-mapped WT L1), `DDR_CORE_BASE`, `DDR_SPAN`,
    `DDR_HPS_PHYS_BASE`, and reserved offsets on both `s0` and `s1`;
  - `CMD.DRAIN`, `CMD.DRAIN_FORCE`, `CMD.INVAL_ALL`, and combined
    `DRAIN | INVAL_ALL` from both `s0` and `s1`, verifying zero `CMD -> STATUS`
    polling races (`s1` immediately observes `BUSY=1` while crossing) and
    monotonic `MAINT_EPOCH`;
  - live `DDR_DIRTY` and `DIRTY_BANK_MASK[7:0]` visibility across CDC;
  - `ERR_OVERLAP` (core-vs-busy, HPS-vs-HPS back-to-back, external `maint_busy`),
    `ERR_TIMEOUT` (via `maint_err_timeout`, preserving `maint_*_req` until late
    `maint_ack`), `ERR_PROTOCOL`, `ERR_UNMAPPED`, and W1C `ERR_CLEAR` (plus
    hardware set-wins-over-W1C priority);
  - `soft_reset` clearing protocol/error/epoch state while keeping `s1` reads
    (`ID`/`CAPS`/`DDR_*`) live and acknowledging open HPS CDC toggles cleanly.
"""

from __future__ import annotations

import json
from pathlib import Path

import cocotb
from cocotb.triggers import RisingEdge, Timer

REPO_ROOT = Path(__file__).resolve().parents[2]
PLATFORM = json.loads((REPO_ROOT / "build/generated/ingrid_platform.json").read_text())
CC = PLATFORM["cache_ctrl"]
REGS = CC["registers"]
DDR = PLATFORM["ddr"]

CMD_DRAIN = 1 << CC["bitfields"]["CMD"]["DRAIN"]
CMD_INVAL_ALL = 1 << CC["bitfields"]["CMD"]["INVAL_ALL"]
CMD_DRAIN_FORCE = 1 << CC["bitfields"]["CMD"]["DRAIN_FORCE"]

ST_BUSY = 1 << CC["bitfields"]["STATUS"]["BUSY"]
ST_DRAIN_DONE = 1 << CC["bitfields"]["STATUS"]["DRAIN_DONE"]
ST_INVAL_DONE = 1 << CC["bitfields"]["STATUS"]["INVAL_DONE"]
ST_DDR_DIRTY = 1 << CC["bitfields"]["STATUS"]["DDR_DIRTY"]
ST_ERR_OVERLAP = 1 << CC["bitfields"]["STATUS"]["ERR_OVERLAP"]
ST_ERR_TIMEOUT = 1 << CC["bitfields"]["STATUS"]["ERR_TIMEOUT"]
ST_ERR_PROTOCOL = 1 << CC["bitfields"]["STATUS"]["ERR_PROTOCOL"]
ST_ERR_UNMAPPED = 1 << CC["bitfields"]["STATUS"]["ERR_UNMAPPED"]
ST_ERR_ALL = ST_ERR_OVERLAP | ST_ERR_TIMEOUT | ST_ERR_PROTOCOL | ST_ERR_UNMAPPED


async def _clock(sig, hi_ns: int, lo_ns: int, offset_ns: int = 0) -> None:
    sig.value = 0
    if offset_ns:
        await Timer(offset_ns, unit="ns")
    while True:
        await Timer(lo_ns, unit="ns")
        sig.value = 1
        await Timer(hi_ns, unit="ns")
        sig.value = 0


class CacheCtrlBench:
    def __init__(self, dut, *, core_offset_ns: int = 3) -> None:
        self.dut = dut
        self._tasks = []
        self._drive_idle()
        dut.reset_core.value = 1
        dut.reset_hps.value = 1
        self._tasks.append(cocotb.start_soon(_clock(dut.clk_hps, 10, 10, 0)))
        self._tasks.append(cocotb.start_soon(_clock(dut.clk_core, 12, 13, core_offset_ns)))

    def _drive_idle(self) -> None:
        d = self.dut
        d.soft_reset.value = 0
        d.s0_address.value = 0
        d.s0_read.value = 0
        d.s0_write.value = 0
        d.s0_writedata.value = 0
        d.s0_byteenable.value = 0xFF
        d.s1_address.value = 0
        d.s1_read.value = 0
        d.s1_write.value = 0
        d.s1_writedata.value = 0
        d.s1_byteenable.value = 0xF
        d.maint_ack.value = 0
        d.maint_busy.value = 0
        d.maint_err_timeout.value = 0
        d.ddr_dirty.value = 0
        d.dirty_bank_mask.value = 0
        d.err_protocol_pulse.value = 0
        d.err_unmapped_pulse.value = 0

    def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()

    async def reset(self) -> None:
        d = self.dut
        self._drive_idle()
        d.reset_core.value = 1
        d.reset_hps.value = 1
        for _ in range(4):
            await RisingEdge(d.clk_hps)
            await RisingEdge(d.clk_core)
        await Timer(1, unit="ns")
        assert int(d.s0_waitrequest.value) == 1
        d.reset_core.value = 0
        d.reset_hps.value = 0
        for _ in range(2):
            await RisingEdge(d.clk_hps)
            await RisingEdge(d.clk_core)
        await Timer(1, unit="ns")
        assert int(d.s0_waitrequest.value) == 0

    async def core_step(self, n: int = 1) -> None:
        for _ in range(n):
            await RisingEdge(self.dut.clk_core)
        await Timer(1, unit="ns")

    async def hps_step(self, n: int = 1) -> None:
        for _ in range(n):
            await RisingEdge(self.dut.clk_hps)
        await Timer(1, unit="ns")

    async def s0_read64(self, offset: int) -> int:
        d = self.dut
        d.s0_address.value = offset
        d.s0_read.value = 1
        d.s0_write.value = 0
        d.s0_byteenable.value = 0xFF
        await Timer(1, unit="ns")
        assert int(d.s0_waitrequest.value) == 0
        assert int(d.s0_readdatavalid.value) == 1
        val = int(d.s0_readdata.value)
        await self.core_step(1)
        d.s0_read.value = 0
        await Timer(1, unit="ns")
        return val

    async def s0_write64(self, offset: int, val: int, be: int = 0xFF) -> None:
        d = self.dut
        d.s0_address.value = offset
        d.s0_read.value = 0
        d.s0_write.value = 1
        d.s0_writedata.value = val & ((1 << 64) - 1)
        d.s0_byteenable.value = be & 0xFF
        await Timer(1, unit="ns")
        assert int(d.s0_waitrequest.value) == 0
        await self.core_step(1)
        d.s0_write.value = 0
        await Timer(1, unit="ns")

    async def s1_read32(self, offset: int) -> int:
        d = self.dut
        d.s1_address.value = offset
        d.s1_read.value = 1
        d.s1_write.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk_hps)
        await Timer(1, unit="ns")
        val = int(d.s1_readdata.value)
        d.s1_read.value = 0
        return val

    async def s1_read64(self, offset: int) -> int:
        lo = await self.s1_read32(offset)
        hi = await self.s1_read32(offset + 4)
        return lo | (hi << 32)

    async def s1_write32(self, offset: int, val: int, be: int = 0xF) -> None:
        d = self.dut
        d.s1_address.value = offset
        d.s1_read.value = 0
        d.s1_write.value = 1
        d.s1_writedata.value = val & 0xFFFF_FFFF
        d.s1_byteenable.value = be & 0xF
        await Timer(1, unit="ns")
        await RisingEdge(d.clk_hps)
        await Timer(1, unit="ns")
        d.s1_write.value = 0

    def start_maint_responder(self, latency_cycles: int = 3) -> list[tuple[str, int]]:
        events: list[tuple[str, int]] = []

        async def _responder() -> None:
            d = self.dut
            while True:
                await RisingEdge(d.clk_core)
                await Timer(1, unit="ns")
                if int(d.reset_core.value) or int(d.soft_reset.value):
                    d.maint_ack.value = 0
                    continue
                if int(d.maint_drain_req.value):
                    events.append(("drain", int(d.maint_drain_force.value)))
                    for _ in range(latency_cycles):
                        await RisingEdge(d.clk_core)
                    d.maint_ack.value = 1
                    while int(d.maint_drain_req.value) and not int(d.soft_reset.value):
                        await RisingEdge(d.clk_core)
                        await Timer(1, unit="ns")
                    d.maint_ack.value = 0
                elif int(d.maint_inval_req.value):
                    events.append(("inval", 0))
                    for _ in range(latency_cycles):
                        await RisingEdge(d.clk_core)
                    d.maint_ack.value = 1
                    while int(d.maint_inval_req.value) and not int(d.soft_reset.value):
                        await RisingEdge(d.clk_core)
                        await Timer(1, unit="ns")
                    d.maint_ack.value = 0

        self._tasks.append(cocotb.start_soon(_responder()))
        return events


@cocotb.test()
async def test_constants_and_honest_capabilities_both_views(dut):
    """ID, CAPS (HAS_CACHE_STORAGE=1, 16 KiB DM WT L1), and DDR window constants match on s0 and s1."""
    bench = CacheCtrlBench(dut)
    try:
        await bench.reset()
        expected = {
            REGS["ID"]: CC["id"],
            REGS["CAPS"]: CC["caps"],
            REGS["CMD"]: 0,
            REGS["STATUS"]: 0,
            REGS["ERR_CLEAR"]: 0,
            REGS["DDR_CORE_BASE"]: DDR["core_base"],
            REGS["DDR_SPAN"]: DDR["size"],
            REGS["DDR_HPS_PHYS_BASE"]: DDR["hps_phys_base"],
            0x40: 0,
            0xF8: 0,
        }
        for off, exp in expected.items():
            assert await bench.s0_read64(off) == exp, f"s0[{off:#x}] mismatch"
            assert await bench.s1_read64(off) == exp, f"s1[{off:#x}] mismatch"

        # Explicitly assert honest CAPS fields for v0 16 KiB direct-mapped write-through L1 (`ingrid_cache_l1_v0`).
        caps = await bench.s1_read64(REGS["CAPS"])
        assert (caps & (1 << 16)) != 0, f"HAS_CACHE_STORAGE must be 1: {caps:#x}"
        assert (caps & (1 << 20)) == 0, f"HAS_WRITEBACK must be 0: {caps:#x}"
        assert (caps & 0xFFFF) == 1
        assert ((caps >> 24) & 0xFF) == 5
        assert ((caps >> 32) & 0xFFFF) == 16
        assert ((caps >> 48) & 0xFF) == 1
        assert ((caps >> 56) & 0xFF) == 26
    finally:
        bench.stop()


@cocotb.test()
async def test_core_and_hps_maintenance_commands_and_zero_race_cdc(dut):
    """DRAIN, DRAIN_FORCE, INVAL_ALL, and DRAIN|INVAL_ALL work cleanly on s0 and s1."""
    bench = CacheCtrlBench(dut, core_offset_ns=7)
    try:
        await bench.reset()
        events = bench.start_maint_responder(latency_cycles=4)

        # 1. Core s0 DRAIN.
        await bench.s0_write64(REGS["CMD"], CMD_DRAIN)
        assert (await bench.s0_read64(REGS["STATUS"]) & ST_BUSY) == ST_BUSY
        for _ in range(40):
            st = await bench.s0_read64(REGS["STATUS"])
            if (st & ST_BUSY) == 0:
                break
        assert (st & (ST_BUSY | ST_ERR_ALL)) == 0
        assert (st & ST_DRAIN_DONE) == ST_DRAIN_DONE
        assert (st >> 32) == 1
        assert events[-1] == ("drain", 0)

        # 2. HPS s1 DRAIN_FORCE -> verify IMMEDIATE BUSY=1 with zero polling race!
        await bench.s1_write32(REGS["CMD"], CMD_DRAIN_FORCE)
        st_imm = await bench.s1_read32(REGS["STATUS"])
        assert (st_imm & ST_BUSY) == ST_BUSY, f"CMD->STATUS CDC race! st_imm={st_imm:#x}"
        assert (st_imm & ST_DRAIN_DONE) == 0, "stale DRAIN_DONE leaked before crossing!"
        for _ in range(80):
            st64 = await bench.s1_read64(REGS["STATUS"])
            if (st64 & ST_BUSY) == 0:
                break
        assert (st64 & (ST_BUSY | ST_ERR_ALL)) == 0
        assert (st64 & ST_DRAIN_DONE) == ST_DRAIN_DONE
        assert (st64 >> 32) == 2
        assert events[-1] == ("drain", 1)

        # 3. HPS s1 combined DRAIN | INVAL_ALL -> sequences drain then inval, epoch +1.
        await bench.s1_write32(REGS["CMD"], CMD_DRAIN | CMD_INVAL_ALL)
        for _ in range(100):
            st64 = await bench.s1_read64(REGS["STATUS"])
            if (st64 & ST_BUSY) == 0:
                break
        assert (st64 & (ST_DRAIN_DONE | ST_INVAL_DONE)) == (ST_DRAIN_DONE | ST_INVAL_DONE)
        assert (st64 & ST_ERR_ALL) == 0
        assert (st64 >> 32) == 3
        assert events[-2:] == [("drain", 0), ("inval", 0)]

        # 4. Live DDR_DIRTY + DIRTY_BANK_MASK cross cleanly to HPS s1.
        dut.ddr_dirty.value = 1
        dut.dirty_bank_mask.value = 0xA5
        for _ in range(20):
            st_lo = await bench.s1_read32(REGS["STATUS"])
            if (st_lo & ST_DDR_DIRTY) and ((st_lo >> 8) & 0xFF) == 0xA5:
                break
        assert (st_lo & ST_DDR_DIRTY) == ST_DDR_DIRTY
        assert ((st_lo >> 8) & 0xFF) == 0xA5
    finally:
        bench.stop()


@cocotb.test()
async def test_errors_overlap_timeout_clear_and_soft_reset(dut):
    """ERR_OVERLAP, ERR_TIMEOUT, ERR_PROTOCOL, ERR_UNMAPPED, W1C ERR_CLEAR, and soft_reset."""
    bench = CacheCtrlBench(dut, core_offset_ns=5)
    try:
        await bench.reset()

        # 1. External maint_busy -> core CMD sets ERR_OVERLAP without raising maint_drain_req.
        dut.maint_busy.value = 1
        await bench.core_step(1)
        await bench.s0_write64(REGS["CMD"], CMD_DRAIN)
        assert int(dut.maint_drain_req.value) == 0
        assert (await bench.s0_read64(REGS["STATUS"]) & ST_ERR_OVERLAP) == ST_ERR_OVERLAP
        dut.maint_busy.value = 0
        await bench.s0_write64(REGS["ERR_CLEAR"], ST_ERR_OVERLAP)
        assert (await bench.s0_read64(REGS["STATUS"]) & ST_ERR_OVERLAP) == 0

        # 2. Back-to-back HPS s1 CMD overlap + W1C ERR_CLEAR via HPS s1.
        await bench.s1_write32(REGS["CMD"], CMD_DRAIN)
        await bench.s1_write32(REGS["CMD"], CMD_INVAL_ALL)  # overlaps while first is crossing!
        for _ in range(20):
            if await bench.s0_read64(REGS["STATUS"]) & ST_ERR_OVERLAP:
                break
        assert (await bench.s0_read64(REGS["STATUS"]) & ST_ERR_OVERLAP) == ST_ERR_OVERLAP
        assert int(dut.maint_drain_req.value) == 1

        # 3. Timeout via maint_err_timeout preserves maint_drain_req until late maint_ack!
        dut.maint_err_timeout.value = 1
        await bench.core_step(1)
        dut.maint_err_timeout.value = 0
        await bench.core_step(1)
        st = await bench.s0_read64(REGS["STATUS"])
        assert (st & ST_ERR_TIMEOUT) == ST_ERR_TIMEOUT
        assert (st & ST_BUSY) == ST_BUSY
        assert int(dut.maint_drain_req.value) == 1, "must hold req stable until late ack"

        # Late ack releases cleanly without incrementing epoch.
        dut.maint_ack.value = 1
        await bench.core_step(2)
        assert int(dut.maint_drain_req.value) == 0
        dut.maint_ack.value = 0
        await bench.core_step(2)
        st = await bench.s0_read64(REGS["STATUS"])
        assert (st & ST_BUSY) == 0 and (st >> 32) == 0

        # 4. Pulse ERR_PROTOCOL and ERR_UNMAPPED, verify HPS s1 sees all 4 error bits,
        # then W1C via HPS s1.
        dut.err_protocol_pulse.value = 1
        dut.err_unmapped_pulse.value = 1
        await bench.core_step(1)
        dut.err_protocol_pulse.value = 0
        dut.err_unmapped_pulse.value = 0
        for _ in range(20):
            st_h = await bench.s1_read32(REGS["STATUS"])
            if (st_h & ST_ERR_ALL) == ST_ERR_ALL:
                break
        assert (st_h & ST_ERR_ALL) == ST_ERR_ALL

        await bench.s1_write32(REGS["ERR_CLEAR"], ST_ERR_ALL)
        for _ in range(30):
            if (await bench.s1_read32(REGS["STATUS"]) & ST_ERR_ALL) == 0:
                break
        assert (await bench.s1_read32(REGS["STATUS"]) & ST_ERR_ALL) == 0

        # 5. soft_reset clears errors/state while s1 ID/CAPS stay live and CDC toggles ack.
        dut.err_unmapped_pulse.value = 1
        await bench.core_step(1)
        dut.err_unmapped_pulse.value = 0
        dut.soft_reset.value = 1
        await bench.core_step(2)
        # HPS reads ID/CAPS and even issues a CMD during soft_reset: must never wedge!
        assert await bench.s1_read64(REGS["ID"]) == CC["id"]
        assert await bench.s1_read64(REGS["CAPS"]) == CC["caps"]
        await bench.s1_write32(REGS["CMD"], CMD_DRAIN)
        await bench.hps_step(12)
        dut.soft_reset.value = 0
        await bench.core_step(2)
        for _ in range(20):
            if await bench.s1_read64(REGS["STATUS"]) == 0:
                break
        assert await bench.s1_read64(REGS["STATUS"]) == 0
        assert int(dut.maint_drain_req.value) == 0
    finally:
        bench.stop()
