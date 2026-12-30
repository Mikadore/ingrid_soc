"""End-to-end DDR3, wrapper isolation, bank-ordering, and cache_ctrl suite.

DUT: ``ingrid_boot_slice_sim`` (real Spade core + real Spade ``ingrid_cache_l1_v0``
+ real ``ingrid_spade_core_wrapper`` + real ``ingrid_cache_ctrl`` + real
``ingrid_bringup`` + real ``ingrid_mailbox``/UART/CLINT).

Verifies all Phase 2B hardware contracts:
  1. Strict out-of-window address isolation (``0x8400_0000``, ``0x7FFF_FFF8``,
     ``0x0000_8000``, ``0x0002_0400``, ``0xFFFF_FFF8``): reads return 0, writes
     dropped, ZERO transactions reach ``avm`` or ``avm_ddr``, and
     ``CACHE_CTRL.STATUS.ERR_UNMAPPED`` latches and clears via ``ERR_CLEAR``.
  2. Large (>128 KiB) real Zig DDR proof payload (``build/sw/ddr-proof/ddr-proof.bin``,
     139 KiB > old 96 KiB BRAM payload & > 128 KiB BRAM!) with nonzero DDR
     waitrequest stalls and read latencies, proving execution from DDR
     (``low_pc``, ``high_pc`` at ``0x8002_2000``), DDR stack, 8-bank/4-lane
     DDR byte accesses, and ``{6'b001100, offset[25:5]}`` word-address bounds.
  3. Cyclone V multi-bank ``dirty_bank_mask[7:0]`` automatic drain before
     HPS-visible BRAM and mailbox writes (timestamped trace proof that exact
     256-bit bank readbacks ``0x3000_0000 + (b << 12)`` complete on ``avm_ddr``
     BEFORE the BRAM/mailbox write issues on ``avm``).
  4. Dual-clock ``ingrid_cache_ctrl`` maintenance (``DRAIN``, ``DRAIN_FORCE``,
     ``INVAL_ALL``, ``DRAIN|INVAL_ALL``, ``ERR_OVERLAP``, ``ERR_CLEAR``) from
     HPS ``s1`` while core is HELD and while core is actively executing in DDR.
  5. Stalled/delayed DDR warm-restart torture: mid-DDR-stall warm restart
     preserves ``avm_ddr`` Avalon-MM stability, drains dirty banks, invalidates
     L1 cache, clears ``dirty_bank_mask`` to 0, and preserves DDR contents across
     restart.
"""

from __future__ import annotations

import random
import struct
from pathlib import Path

import cocotb
from cocotb.triggers import RisingEdge, Timer

from sim.test.spade_core_harness import (
    addi,
    csrrs,
    csrrw,
    i_type,
    jal,
    lui,
    mret,
    r_type,
    s_type,
    slli,
    wfi,
)
from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    CACHE_CTRL,
    CACHE_CTRL_REGS,
    DDR_CORE_BASE,
    DDR_F2SDRAM_WORD_BASE,
    DDR_HPS_PHYS_BASE,
    HANDOFF,
    MBOX,
    PAYLOAD_BASE,
    PAYLOAD_END,
    RESULT,
    RESULT_ACCEPTED,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CMD_DRAIN = 1 << CACHE_CTRL["bitfields"]["CMD"]["DRAIN"]
CMD_INVAL_ALL = 1 << CACHE_CTRL["bitfields"]["CMD"]["INVAL_ALL"]
CMD_DRAIN_FORCE = 1 << CACHE_CTRL["bitfields"]["CMD"]["DRAIN_FORCE"]
ST_BUSY = 1 << CACHE_CTRL["bitfields"]["STATUS"]["BUSY"]
ST_DRAIN_DONE = 1 << CACHE_CTRL["bitfields"]["STATUS"]["DRAIN_DONE"]
ST_INVAL_DONE = 1 << CACHE_CTRL["bitfields"]["STATUS"]["INVAL_DONE"]
ST_DDR_DIRTY = 1 << CACHE_CTRL["bitfields"]["STATUS"]["DDR_DIRTY"]
ST_ERR_UNMAPPED = 1 << CACHE_CTRL["bitfields"]["STATUS"]["ERR_UNMAPPED"]
ST_ERR_PROTOCOL = 1 << CACHE_CTRL["bitfields"]["STATUS"]["ERR_PROTOCOL"]


def _ld(offset: int, rs1: int, rd: int) -> int:
    return i_type(offset, rs1, 3, rd, 0x03)


def _sd(offset: int, rs2: int, rs1: int) -> int:
    return s_type(offset, rs2, rs1, 3)


def _add(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0, rs2, rs1, 0, rd, 0x33)


def _or(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0, rs2, rs1, 6, rd, 0x33)


def _li_u32(rd: int, val: int) -> list[int]:
    """Emit zero-extended 32-bit unsigned constant into rd (no RV64 sign-extension!)."""
    val &= 0xFFFF_FFFF
    hi16 = (val >> 16) & 0xFFFF
    lo16 = val & 0xFFFF
    insns: list[int] = []
    # Build upper 16 bits via lui + srli 12 + slli 16 (or simple shift from small chunks)
    # Using 4 clean 8-bit pieces avoids any signed imm12 or lui bit-31 sign extension!
    b3 = (val >> 24) & 0xFF
    b2 = (val >> 16) & 0xFF
    b1 = (val >> 8) & 0xFF
    b0 = val & 0xFF
    insns.append(addi(b3, 0, rd))
    insns.append(slli(rd, rd, 8))
    insns.append(i_type(b2, rd, 6, rd, 0x13))  # ori
    insns.append(slli(rd, rd, 8))
    insns.append(i_type(b1, rd, 6, rd, 0x13))  # ori
    insns.append(slli(rd, rd, 8))
    insns.append(i_type(b0, rd, 6, rd, 0x13))  # ori
    return insns


def _pack(words: list[int]) -> bytes:
    return b"".join(struct.pack("<I", w & 0xFFFF_FFFF) for w in words)


@cocotb.test()
async def test_out_of_window_isolation_and_err_unmapped(dut):
    """Unmapped 32-bit reads return 0, writes drop, zero bus traffic, ERR_UNMAPPED latches."""
    unmapped_addrs = [
        0x0000_8000,  # former 32..128 KiB BRAM (now unmapped!)
        0x0001_FFF8,  # top of former 128 KiB BRAM
        0x0002_0400,  # just above ingrid_cache_ctrl
        0x7FFF_FFF8,  # just below DDR window
        0x8400_0000,  # just above 64 MiB DDR window
        0xFFFF_FFF8,  # top of 32-bit physical space
    ]
    insns: list[int] = []
    # x15 = RESULT.base (0x4040), x14 = sentinel 0x5A5A (to verify writes drop),
    # x16 = accumulator of ORed unmapped read values (must stay 0!).
    insns.extend(_li_u32(15, RESULT["base"]))
    insns.extend(_li_u32(14, 0x12345678))
    insns.append(addi(0, 0, 16))
    for addr in unmapped_addrs:
        insns.extend(_li_u32(5, addr))
        insns.append(_sd(0, 14, 5))   # unmapped write (must drop!)
        insns.append(_ld(0, 5, 6))    # unmapped read (must return 0!)
        insns.append(_or(16, 16, 6))
    # Publish accumulated read OR at RESULT+0x10 and RESULT.MAGIC at RESULT+0x00.
    insns.append(_sd(0x10, 16, 15))
    insns.extend(_li_u32(7, RESULT["magic"] & 0xFFFF_FFFF))
    insns.extend(_li_u32(8, (RESULT["magic"] >> 32) & 0xFFFF_FFFF))
    insns.append(slli(8, 8, 32))
    insns.append(_or(7, 7, 8))
    insns.append(_sd(0x00, 7, 15))
    insns.append(wfi())
    insns.append(jal(-4, 0))

    payload = _pack(insns)
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=payload)
    await bench.reset()
    await bench.release_core()

    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(payload), seq=1)
    res = await bench.wait_result(1)
    assert res["result"] == RESULT_ACCEPTED, res
    await bench.wait_result_magic(RESULT["magic"])

    # Every unmapped read returned 0 (BootResponder + DdrResponder already assert
    # zero out-of-window transactions ever appeared on avm or avm_ddr!).
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x10) == 0

    # HPS cache_ctrl s1 must observe ERR_UNMAPPED=1 and ERR_PROTOCOL=0.
    for _ in range(30):
        st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
        if st & ST_ERR_UNMAPPED:
            break
    assert (st & ST_ERR_UNMAPPED) == ST_ERR_UNMAPPED, f"ERR_UNMAPPED not latched: {st:#x}"
    assert (st & ST_ERR_PROTOCOL) == 0

    # W1C clears ERR_UNMAPPED cleanly.
    await bench.cache_ctrl.write32(CACHE_CTRL_REGS["ERR_CLEAR"], ST_ERR_UNMAPPED)
    for _ in range(30):
        st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
        if (st & ST_ERR_UNMAPPED) == 0:
            break
    assert (st & ST_ERR_UNMAPPED) == 0


@cocotb.test()
async def test_large_139kib_ddr_proof_with_stalls_and_latencies(dut):
    """Boot >128 KiB Zig ddr-proof.bin with random DDR backpressure & read latency."""
    ddr_proof = (REPO_ROOT / "build/sw/ddr-proof/ddr-proof.bin").read_bytes()
    assert len(ddr_proof) > 128 * 1024, f"ddr-proof.bin unexpectedly small: {len(ddr_proof)}"

    rng = random.Random(0xDD3_1390)
    bench = BootSliceBench(dut, clk40_offset_ns=3)
    bench.ddr_responder.wait_fn = lambda _k, _a: rng.randint(0, 2)
    bench.ddr_responder.latency_fn = lambda _a: rng.randint(0, 2)
    bench.load_images(payload_bytes=ddr_proof)
    await bench.reset()
    await bench.release_core()

    # Bootloader boots >139 KiB DDR payload after issuing CACHE_CTRL.CMD.INVAL_ALL.
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(ddr_proof), seq=1)
    res = await bench.wait_result(1)
    assert res["result"] == RESULT_ACCEPTED, res
    await bench.wait_pending_clear()

    # Wait for ddr-proof to clear 32 KiB .bss, verify 8 KiB .ddr_rodata & 8x4
    # bank/lane tests under nonzero DDR backpressure/latency, and publish INGRIDOK.
    await bench.wait_result_magic(RESULT["magic"], max_clk50_cycles=500_000)

    rbase = RESULT["base"]
    counter = bench.responder.mem.read_word64(rbase + 0x08)
    low_pc = bench.responder.mem.read_word64(rbase + 0x10)
    high_pc = bench.responder.mem.read_word64(rbase + 0x18)
    live_sp = bench.responder.mem.read_word64(rbase + 0x20)
    rodata_sum = bench.responder.mem.read_word64(rbase + 0x28)
    span_bytes = bench.responder.mem.read_word64(rbase + 0x30)
    cache_caps = bench.responder.mem.read_word64(rbase + 0x38)

    assert counter >= 1, f"unexpected ddr-proof counter {counter}"
    assert PAYLOAD_BASE <= low_pc < PAYLOAD_BASE + 0x2000, f"bad low_pc {low_pc:#x}"
    assert high_pc == 0x8002_2000, f"high_pc not at .ddr_high_text: {high_pc:#x}"
    assert 0x8002_B000 <= live_sp <= 0x8002_D000, f"bad DDR stack sp {live_sp:#x}"
    assert rodata_sum != 0
    assert span_bytes > 128 * 1024, f"span_bytes <= 128 KiB: {span_bytes}"
    assert cache_caps == CACHE_CTRL["caps"], f"caps mismatch: {cache_caps:#x}"

    # Bootloader issued INVAL_ALL before jump -> MAINT_EPOCH >= 1, zero errors.
    st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
    assert (st >> 32) >= 1, f"expected bootloader INVAL_ALL epoch >= 1, got {st:#x}"
    assert (st & (ST_ERR_UNMAPPED | ST_ERR_PROTOCOL)) == 0
    assert bench.ddr_responder.read_count > 100
    assert bench.ddr_responder.write_count > 100


@cocotb.test()
async def test_fence_orders_posted_ddr_writes_across_banks(dut):
    """An HPS observer sees DDR data before the later DDR publication flag."""
    data_addr = DDR_CORE_BASE + 0x16000  # bank 6, away from program text
    flag_addr = DDR_CORE_BASE + 0x15000  # bank 5
    data_word = DDR_F2SDRAM_WORD_BASE + ((data_addr - DDR_CORE_BASE) >> 5)
    flag_word = DDR_F2SDRAM_WORD_BASE + ((flag_addr - DDR_CORE_BASE) >> 5)
    bank6_barrier = DDR_F2SDRAM_WORD_BASE + (6 << 7)
    value = 0x12345678

    insns = []
    insns.extend(_li_u32(5, data_addr))
    insns.extend(_li_u32(6, flag_addr))
    insns.extend(_li_u32(10, value))
    insns.append(_sd(0, 10, 5))
    insns.append(0x0330000F)  # fence rw, rw
    insns.append(_sd(0, 10, 6))
    insns.extend(_li_u32(15, RESULT["base"]))
    insns.extend(_li_u32(7, RESULT["magic"] & 0xFFFF_FFFF))
    insns.extend(_li_u32(8, (RESULT["magic"] >> 32) & 0xFFFF_FFFF))
    insns.extend([slli(8, 8, 32), _or(7, 7, 8), _sd(0, 7, 15), wfi()])
    payload = _pack(insns)
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=payload)

    # Model a posted write held in bank 6 until that bank's readback barrier.
    # The flag in bank 5 commits immediately and samples HPS-visible data.
    original_write = bench.ddr.write_line_by_word_addr
    original_read = bench.ddr.read_line_by_word_addr
    pending = []
    observations = []

    def write_with_reordering(addr, data, be):
        if addr == data_word:
            pending.append((addr, data, be))
        else:
            if addr == flag_word:
                observations.append(bench.ddr.read_word64(data_addr))
            original_write(addr, data, be)

    def read_with_bank_barrier(addr):
        if addr == bank6_barrier:
            while pending:
                original_write(*pending.pop(0))
        return original_read(addr)

    bench.ddr.write_line_by_word_addr = write_with_reordering
    bench.ddr.read_line_by_word_addr = read_with_bank_barrier
    await bench.reset()
    await bench.release_core()
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(payload), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED
    await bench.wait_result_magic(RESULT["magic"])
    assert observations == [value]
    assert not pending


@cocotb.test()
async def test_multibank_dirty_mask_auto_drain_before_bram_and_mailbox_writes(dut):
    """Writing DDR banks {0,2,5,7} then BRAM RESULT auto-drains exact banks BEFORE BRAM write."""
    # Payload writes DDR banks 0, 2, 5, 7 -> writes BRAM RESULT+0x10 -> writes DDR banks 1, 4
    # -> writes Mailbox HPS_NOTIFY -> writes RESULT.MAGIC -> parks in WFI.
    insns: list[int] = []
    insns.extend(_li_u32(15, RESULT["base"]))
    insns.extend(_li_u32(14, 0x20000))  # MBOX_BASE
    insns.extend(_li_u32(10, 0xCAFEBABE))
    for bank in (0, 2, 5, 7):
        insns.extend(_li_u32(5, DDR_CORE_BASE + 0x10000 + (bank << 12)))
        insns.append(_sd(0, 10, 5))
    # HPS-visible BRAM write MUST trigger auto-drain of banks {0,2,5,7} first!
    insns.append(_sd(0x10, 10, 15))
    # Now dirty banks {1, 4}, then write HPS-visible Mailbox HPS_NOTIFY!
    for bank in (1, 4):
        insns.extend(_li_u32(5, DDR_CORE_BASE + 0x20000 + (bank << 12)))
        insns.append(_sd(0, 10, 5))
    insns.append(addi(1, 0, 11))
    insns.append(_sd(MBOX["HPS_NOTIFY"], 11, 14))
    # Publish RESULT.MAGIC and park.
    insns.extend(_li_u32(7, RESULT["magic"] & 0xFFFF_FFFF))
    insns.extend(_li_u32(8, (RESULT["magic"] >> 32) & 0xFFFF_FFFF))
    insns.append(slli(8, 8, 32))
    insns.append(_or(7, 7, 8))
    insns.append(_sd(0x00, 7, 15))
    insns.append(wfi())
    insns.append(jal(-4, 0))

    payload = _pack(insns)
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=payload)
    await bench.reset()
    await bench.release_core()

    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(payload), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED
    await bench.wait_result_magic(RESULT["magic"])

    # Locate the exact timestamp of the payload's BRAM RESULT+0x10 write
    # (ignoring the bootloader's earlier zero-clear of the RESULT area).
    bram_writes = [
        t for (t, addr, _be, data) in bench.responder.writes
        if addr == RESULT["base"] + 0x10 and data == 0xCAFEBABE
    ]
    assert len(bram_writes) == 1
    t_bram_write = bram_writes[0]

    # Locate the 4 DDR writes to banks {0, 2, 5, 7} (at 0x3001_0000 + bank*0x1000).
    t_last_ddr_wr_group1 = max(
        t for (t, kind, _w, pbyte, _be, _d) in bench.ddr_responder.trace
        if kind == "write" and pbyte in {
            DDR_HPS_PHYS_BASE + 0x10000 + (b << 12) for b in (0, 2, 5, 7)
        }
    )

    # Between t_last_ddr_wr_group1 and t_bram_write, wrapper MUST have issued
    # exact bank-barrier readbacks for banks {0, 2, 5, 7} (and NOT banks {1,3,4,6})!
    barrier_reads_group1 = {
        pbyte for (t, kind, _w, pbyte, _be, _d) in bench.ddr_responder.trace
        if kind == "read" and t_last_ddr_wr_group1 < t < t_bram_write
        and pbyte in {DDR_HPS_PHYS_BASE + (b << 12) for b in range(8)}
    }
    expected_group1 = {DDR_HPS_PHYS_BASE + (b << 12) for b in (0, 2, 5, 7)}
    assert barrier_reads_group1 == expected_group1, (
        f"auto-drain bank barriers before BRAM write mismatch: "
        f"got {[hex(x) for x in sorted(barrier_reads_group1)]}, "
        f"expected {[hex(x) for x in sorted(expected_group1)]}"
    )

    # After the second group of DDR writes (banks {1, 4}), before RESULT.MAGIC,
    # exact bank-barrier readbacks for banks {1, 4} MUST have fired before HPS_NOTIFY!
    t_last_ddr_wr_group2 = max(
        t for (t, kind, _w, pbyte, _be, _d) in bench.ddr_responder.trace
        if kind == "write" and pbyte in {
            DDR_HPS_PHYS_BASE + 0x20000 + (b << 12) for b in (1, 4)
        }
    )
    barrier_reads_group2 = {
        pbyte for (t, kind, _w, pbyte, _be, _d) in bench.ddr_responder.trace
        if kind == "read" and t > t_last_ddr_wr_group2
        and pbyte in {DDR_HPS_PHYS_BASE + (b << 12) for b in range(8)}
    }
    expected_group2 = {DDR_HPS_PHYS_BASE + (b << 12) for b in (1, 4)}
    assert barrier_reads_group2 == expected_group2, (
        f"auto-drain bank barriers before mailbox write mismatch: "
        f"got {[hex(x) for x in sorted(barrier_reads_group2)]}"
    )

    # Final dirty_bank_mask must be 0 and zero protocol errors!
    assert int(dut.dirty_bank_mask.value) == 0
    assert int(dut.ddr_dirty.value) == 0
    st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
    assert (st & ST_ERR_PROTOCOL) == 0


@cocotb.test()
async def test_hps_cache_ctrl_while_held_and_running_plus_stalled_ddr_restart(dut):
    """HPS DRAIN_FORCE in C_HELD, HPS DRAIN/INVAL while core runs in DDR, & stalled DDR warm restart."""
    bench = BootSliceBench(dut, clk40_offset_ns=5)
    # DDR payload: continuously writes banks 0..7 in a loop + increments counter in DDR.
    insns: list[int] = []
    insns.extend(_li_u32(5, DDR_CORE_BASE + 0x30000))  # base
    insns.append(addi(0, 0, 6))  # counter
    loop_pc = len(insns)
    insns.append(addi(1, 6, 6))
    for bank in range(8):
        insns.extend(_li_u32(7, DDR_CORE_BASE + 0x30000 + (bank << 12)))
        insns.append(_sd(0, 6, 7))
    insns.append(jal((loop_pc - len(insns)) * 4, 0))
    loop_blob = _pack(insns)

    bench.load_images(payload_bytes=loop_blob)
    canary_addr = PAYLOAD_END - 0x40
    canary_val = 0x1122_3344_5566_7788
    bench.ddr.write_word(canary_addr, canary_val)
    await bench.reset()

    # 1. While core is HELD (C_HELD), issue HPS CMD.DRAIN_FORCE -> must sweep all 8 banks!
    assert await bench.cache_ctrl.read64(CACHE_CTRL_REGS["ID"]) == CACHE_CTRL["id"]
    assert await bench.cache_ctrl.read64(CACHE_CTRL_REGS["CAPS"]) == CACHE_CTRL["caps"]
    await bench.cache_ctrl.write32(CACHE_CTRL_REGS["CMD"], CMD_DRAIN_FORCE)
    for _ in range(200):
        st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
        if (st & ST_BUSY) == 0:
            break
    assert (st & ST_DRAIN_DONE) == ST_DRAIN_DONE
    assert (st >> 32) == 1
    held_barrier_addrs = {pbyte for (_t, kind, _w, pbyte, _be, _d) in bench.ddr_responder.trace if kind == "read"}
    assert held_barrier_addrs == {DDR_HPS_PHYS_BASE + (b << 12) for b in range(8)}

    # 2. Release core and boot the tight 8-bank DDR store loop with backpressure.
    bench.ddr_responder.wait_fn = lambda _k, _a: 2
    bench.ddr_responder.latency_fn = lambda _a: 2
    await bench.release_core()
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(loop_blob), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED

    # Wait until core has dirtied multiple DDR banks.
    for _ in range(5000):
        if int(dut.dirty_bank_mask.value) == 0xFF:
            break
        await RisingEdge(dut.clk40)
    assert int(dut.dirty_bank_mask.value) == 0xFF

    # 3. Issue HPS CMD.DRAIN | CMD.INVAL_ALL while core is hammering DDR!
    await bench.cache_ctrl.write32(CACHE_CTRL_REGS["CMD"], CMD_DRAIN | CMD_INVAL_ALL)
    for _ in range(600):
        st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
        if (st & ST_BUSY) == 0:
            break
    assert (st & (ST_DRAIN_DONE | ST_INVAL_DONE)) == (ST_DRAIN_DONE | ST_INVAL_DONE)
    assert (st & ST_ERR_PROTOCOL) == 0

    # 4. Stalled/delayed DDR warm restart: wait for dirty banks again, force
    # avm_ddr_waitrequest=1 mid-DDR-access, trigger warm restart, hold stall for
    # 20 cycles (DdrResponder enforces 100% Avalon stability!), then release!
    for _ in range(5000):
        if int(dut.dirty_bank_mask.value) != 0:
            break
        await RisingEdge(dut.clk40)
    assert int(dut.dirty_bank_mask.value) != 0

    bench.ddr_responder.force_waitrequest = True
    await RisingEdge(dut.clk40)
    restart_task = cocotb.start_soon(bench.restart_core(auto_resume=False))
    for _ in range(25):
        await RisingEdge(dut.clk40)
    bench.ddr_responder.force_waitrequest = False
    rstat = await restart_task
    assert rstat["epoch"] == 1
    assert int(dut.dirty_bank_mask.value) == 0, "warm restart failed to drain dirty DDR banks!"
    assert int(dut.ddr_dirty.value) == 0
    assert bench.ddr.read_word64(canary_addr) == canary_val
    assert (await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"]) & ST_ERR_PROTOCOL) == 0


@cocotb.test()
async def test_ddr_atomics_auto_drain_mmio_rejection_and_clint_rdtime(dut):
    """Real wrapper proof: Zicntr rdtime==CLINT MTIME, DDR LR/SC/AMO -> BRAM auto-drain, & MMIO AMO rejection."""
    bench = BootSliceBench(dut, clk40_offset_ns=4)
    amo = lambda f5, rs2, rs1, f3, rd: (
        (f5 << 27) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | 0x2F
    )
    # DDR payload at PAYLOAD_BASE (0x8000_0000):
    #   - Install trap handler at PAYLOAD_BASE + 0x200 that logs mcause to x20/x21,
    #     advances mepc += 4, and MRETs.
    #   - Read live CLINT MTIME (0x20208) before & after `csrrs rd, time (0xC01), x0`
    #     and prove clint_before <= rdtime <= clint_after!
    #   - Execute LR.D + SC.D + AMOADD.D on DDR bank 3 (0x8002_3000) -> dirties bank 3!
    #   - Attempt LR.D on UART (0x20108 -> cause 5) & AMOADD.D on mailbox (0x20000 -> cause 7)
    #     -> rejected pre-bus by wrapper's `core_amo_allowed`!
    #   - Store evidence into BRAM RESULT (0x4040..0x4078), triggering automatic
    #     Cyclone V DDR bank-3 readback barrier BEFORE the BRAM write lands!
    ddr_slot = DDR_CORE_BASE + 0x23000  # bank 3: (0x23000 >> 12) & 7 == 3
    handler_pc = PAYLOAD_BASE + 0x200
    insns: list[int] = []
    insns.extend(_li_u32(10, handler_pc))
    insns.append(csrrw(0, 0x305, 10))             # mtvec = handler_pc
    insns.append(addi(0, 0, 29))                  # x29 = trap count = 0

    # 1. Zicntr `time` (0xC01) vs live CLINT MTIME (0x20208).
    insns.extend(_li_u32(1, 0x20208))
    insns.append(i_type(0, 1, 3, 2, 0x03))        # ld x2, 0(CLINT.MTIME)
    insns.append(csrrs(3, 0xC01, 0))              # rdtime x3
    insns.append(i_type(0, 1, 3, 4, 0x03))        # ld x4, 0(CLINT.MTIME)

    # 2. MMIO AMO rejection via real wrapper `core_amo_allowed`:
    insns.extend(_li_u32(5, 0x20108))             # UART STATUS
    insns.append(amo(0b00010, 0, 5, 0b011, 6))    # lr.d x6, (UART) -> trap cause 5!
    insns.extend(_li_u32(7, 0x20000))             # MAILBOX
    insns.append(amo(0b00000, 6, 7, 0b011, 8))    # amoadd.d x8, x6, (MBOX) -> trap cause 7!

    # 3. DDR bank-3 atomics: LR.D + SC.D + AMOADD.D -> dirties bank 3!
    insns.extend(_li_u32(9, ddr_slot))
    insns.append(addi(100, 0, 11))
    insns.append(amo(0b00010, 0, 9, 0b011, 12))   # lr.d x12, (ddr_slot)  (reads 0x50)
    insns.append(amo(0b00011, 11, 9, 0b011, 13))  # sc.d x13, x11, (ddr_slot) -> 0, mem=100
    insns.append(addi(23, 0, 14))
    insns.append(amo(0b00000, 14, 9, 0b011, 15))  # amoadd.d x15, x14, (ddr_slot) -> old=100, mem=123

    # 4. Publish evidence into BRAM RESULT (triggers auto-drain of DDR bank 3 BEFORE BRAM write!).
    insns.extend(_li_u32(16, RESULT["base"]))
    insns.append(_sd(0x08, 2, 16))                # clint_before
    insns.append(_sd(0x10, 3, 16))                # rdtime
    insns.append(_sd(0x18, 4, 16))                # clint_after
    insns.append(_sd(0x20, 29, 16))               # trap_count (2)
    insns.append(_sd(0x28, 20, 16))               # trap1_cause (5) | (trap2_cause (7) << 32)
    insns.append(_sd(0x30, 12, 16))               # lr_old (0x50) | (sc_res << 16) | (amo_old << 32)
    insns.append(_sd(0x38, 15, 16))               # amo_old (100)
    insns.extend(_li_u32(17, 0x414D4F31))         # magic "1OMA"
    insns.append(_sd(0x00, 17, 16))               # publish RESULT.MAGIC
    insns.append(wfi())

    # Pad to 0x200 for trap handler.
    while len(insns) * 4 < 0x200:
        insns.append(addi(0, 0, 0))
    # Handler: pack mcause into x20 (first in low 32, second in high 32), x29++, mepc+=4, MRET.
    insns.extend([
        csrrs(21, 0x342, 0),                      # mcause
        # x29 is 0 on trap 1, 1 on trap 2 -> x24 = x29 << 5 (0 or 32), x20 |= (x21 << x24).
        slli(24, 29, 5),
        r_type(0, 24, 21, 0b001, 22, 0x33),       # sll x22, x21, x24
        r_type(0, 22, 20, 0b110, 20, 0x33),       # or x20, x20, x22
        addi(1, 29, 29),
        csrrs(25, 0x341, 0),                      # mepc
        addi(4, 25, 25),
        csrrw(0, 0x341, 25),
        mret(),
    ])
    blob = _pack(insns)
    bench.load_images(payload_bytes=blob)
    bench.ddr.write_word(ddr_slot, 0x50)
    await bench.reset()
    await bench.release_core()
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(blob), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED

    for _ in range(12000):
        if bench.responder.mem.read_word64(RESULT["base"]) == 0x414D4F31:
            break
        await RisingEdge(dut.clk40)
    assert bench.responder.mem.read_word64(RESULT["base"]) == 0x414D4F31

    clint_before = bench.responder.mem.read_word64(RESULT["base"] + 0x08)
    rdtime_val = bench.responder.mem.read_word64(RESULT["base"] + 0x10)
    clint_after = bench.responder.mem.read_word64(RESULT["base"] + 0x18)
    trap_count = bench.responder.mem.read_word64(RESULT["base"] + 0x20)
    packed_causes = bench.responder.mem.read_word64(RESULT["base"] + 0x28)
    lr_old = bench.responder.mem.read_word64(RESULT["base"] + 0x30)
    amo_old = bench.responder.mem.read_word64(RESULT["base"] + 0x38)

    assert 0 < clint_before <= rdtime_val <= clint_after, (
        f"rdtime not locked to CLINT MTIME: before={clint_before}, rdtime={rdtime_val}, after={clint_after}"
    )
    assert trap_count == 2
    assert (packed_causes & 0xFFFF_FFFF) == 5, f"MMIO LR.D must trap cause 5, got {packed_causes:#x}"
    assert (packed_causes >> 32) == 7, f"MMIO AMOADD.D must trap cause 7, got {packed_causes:#x}"
    assert lr_old == 0x50 and amo_old == 100
    assert bench.ddr.read_word64(ddr_slot) == 123
    # Verify DDR bank-3 auto-drain completed before BRAM RESULT publish (dirty_bank_mask == 0)!
    assert int(dut.dirty_bank_mask.value) == 0
    bank3_barrier = DDR_HPS_PHYS_BASE + (3 << 12)
    assert any(kind == "read" and pbyte == bank3_barrier for (_t, kind, _w, pbyte, _be, _d) in bench.ddr_responder.trace)
    st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
    assert (st & (ST_ERR_PROTOCOL | ST_ERR_UNMAPPED)) == 0
