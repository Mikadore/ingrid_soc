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

from sim.ref.reference import CSR_MCAUSE, CSR_MEPC, CSR_MTVAL, CSR_MTVEC
from sim.test.spade_core_harness import (
    addi,
    cbo_clean,
    cbo_flush,
    cbo_inval,
    cbo_zero,
    csrrs,
    csrrw,
    fence_i,
    i_type,
    jal,
    jalr,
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
        0x0002_0500,  # just above ingrid_hdmi.s_ctrl
        0x0003_0000,  # just above ingrid_hdmi.s_fb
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


@cocotb.test()
async def test_zicbom_ddr3_coherence_clean_inval_flush_cbie_and_mmio_faults(dut):
    """End-to-end real wrapper + ingrid_cache_l1_v0 proof of Zicbom v1.0 across DDR3, BRAM, MMIO, and S-mode CBIE=01."""
    bench = BootSliceBench(dut, clk40_offset_ns=3)

    # Addresses in 64 MiB DDR3 (16 KiB direct-mapped L1 stride = 0x4000):
    #   line_a        = 0x8001_0000 (set 0, bank 0)
    #   line_a_alias  = 0x8001_4000 (set 0, DIFFERENT tag -> tag mismatch must NOT evict line_a!)
    #   line_neighbor = 0x8001_0020 (set 1, bank 0 -> must stay valid when line_a is invalidated!)
    #   line_clean    = 0x8002_6000 (bank 6 -> cbo.clean drains bank 6 while keeping L1 hit!)
    #   line_flush    = 0x8002_5000 (bank 5 -> cbo.flush drains bank 5 AND invalidates L1 line!)
    #   line_cbie_fl  = 0x8002_4000 (bank 4 -> S-mode CBIE=01 cbo.inval drains bank 4 + invalidates!)
    #   line_cbie_inv = 0x8002_2000 (bank 2 -> S-mode CBIE=11 cbo.inval invalidates ONLY, zero bank-2 drain!)
    #   bram_slot     = 0x0000_4200 (uncached BRAM -> cbo.inval no-ops on L1, cbo.clean/flush run barrier)
    line_a = DDR_CORE_BASE + 0x10000
    line_a_alias = DDR_CORE_BASE + 0x14000
    line_neighbor = DDR_CORE_BASE + 0x10020
    line_clean = DDR_CORE_BASE + 0x26000
    line_flush = DDR_CORE_BASE + 0x25000
    line_cbie_fl = DDR_CORE_BASE + 0x24000
    line_cbie_inv = DDR_CORE_BASE + 0x22000
    bram_slot = 0x0000_4200

    # Sync mailbox slot in BRAM (0x4300) used to coordinate HPS-side DDR mutation
    # between Phase 1 (warm L1) and Phase 2 (Zicbom ops after HPS writes DDR).
    # We use UART/CLINT? Even simpler: core writes a phase flag to BRAM RESULT+0x38
    # (which is outside RESULT.MAGIC!) and loops reading RESULT+0x30 until HPS writes 1!
    # Wait: writing BRAM triggers auto-drain if dirty_bank_mask!=0, which is actually
    # helpful between phases so dirty_bank_mask starts clean at 0 before each phase!
    # Even better: keep Phase 1..4 crystal clear with BRAM sync handshakes!
    sync_core_ready = 0x0000_4300
    sync_hps_go = 0x0000_4308
    handler_pc = PAYLOAD_BASE + 0x600
    smode_cbie01_pc = PAYLOAD_BASE + 0x700
    smode_cbie11_pc = PAYLOAD_BASE + 0x780

    # Helper to emit: write `phase` to sync_core_ready, poll sync_hps_go until == `phase`.
    def _sync_with_hps(phase: int) -> list[int]:
        out: list[int] = []
        out.extend(_li_u32(28, sync_core_ready))
        out.append(addi(phase, 0, 27))
        out.append(_sd(0, 27, 28))
        out.extend(_li_u32(28, sync_hps_go))
        loop_idx = len(out)
        out.append(_ld(0, 28, 26))
        # bne x26, x27, -4 (loop back to _ld)
        out.append(
            (1 << 31)
            | (0x3F << 25)
            | (27 << 20)
            | (26 << 15)
            | (1 << 12)
            | (0xE << 8)
            | (1 << 7)
            | 0x63
        )
        return out

    insns: list[int] = []
    insns.extend(_li_u32(10, handler_pc))
    insns.append(csrrw(0, 0x305, 10))         # mtvec = handler_pc
    # Allow S-mode full physical access via PMP TOR [0, 0xFFFF_FFFC) RWX.
    insns.extend(_li_u32(10, 0x3FFFFFFF))
    insns.append(csrrw(0, 0x3B0, 10))         # pmpaddr0
    insns.append(addi(0x0F, 0, 10))           # TOR R|W|X
    insns.append(csrrw(0, 0x3A0, 10))         # pmpcfg0
    insns.append(addi(0, 0, 29))              # x29 = trap count = 0
    insns.append(addi(0, 0, 20))              # x20 = packed trap causes

    # --- Phase 1: Warm line_a, line_neighbor, line_clean, line_flush in L1 ---
    insns.extend(_li_u32(1, line_a))
    insns.extend(_li_u32(2, line_neighbor))
    insns.extend(_li_u32(3, line_clean))
    insns.extend(_li_u32(4, line_flush))
    insns.append(_ld(0, 1, 11))               # warm line_a (old=0x1111)
    insns.append(_ld(0, 2, 12))               # warm line_neighbor (old=0x2222)
    insns.append(_ld(0, 3, 13))               # warm line_clean (old=0x3333)
    insns.append(_ld(0, 4, 14))               # warm line_flush (old=0x4444)
    insns.extend(_sync_with_hps(1))           # HPS mutates line_a & line_neighbor behind L1!

    # --- Phase 2: Targeted cbo.inval (tag-mismatch preserves line_a; unaligned match refreshes ONLY line_a!) ---
    insns.extend(_li_u32(5, line_a_alias + 11))
    insns.append(cbo_inval(5))                # tag mismatch -> MUST preserve line_a!
    insns.append(_ld(0, 1, 11))               # x11 MUST still be OLD 0x1111 (hit!)
    insns.extend(_li_u32(5, line_a + 19))
    insns.append(cbo_inval(5))                # matching tag/index (unaligned!) -> clears ONLY line_a!
    insns.append(_ld(0, 1, 12))               # x12 MUST be NEW 0xAAAA (refill!)
    insns.append(_ld(0, 2, 13))               # x13 MUST still be OLD 0x2222 (neighbor hit!)
    insns.extend(_sync_with_hps(2))

    # --- Phase 3: DDR3 cbo.clean (drains bank 6, KEEPS L1 hit!) ---
    insns.extend(_li_u32(5, 0x6666))
    insns.append(_sd(0, 5, 3))                # write-through hit to line_clean (bank 6 dirty!)
    insns.extend(_li_u32(6, line_clean + 7))
    insns.append(cbo_clean(6))                # drains bank 6, keeps line_clean valid in L1!
    # Check CACHE_CTRL.STATUS right after cbo.clean (no BRAM write yet!):
    insns.extend(_li_u32(7, CACHE_CTRL["core_base"]))
    insns.append(_ld(CACHE_CTRL_REGS["STATUS"], 7, 14))  # x14[15:8] dirty_bank_mask MUST be 0!
    insns.append(_ld(0, 3, 15))               # x15 = 0x6666 (MUST HIT in L1, zero DDR refill!)
    insns.extend(_sync_with_hps(3))           # HPS verifies zero refill read of line_clean & mutates line_flush!

    # --- Phase 4: DDR3 cbo.flush (drains bank 5 AND invalidates line_flush!) ---
    insns.extend(_li_u32(5, 0x5555))
    insns.append(_sd(0, 5, 4))                # write-through hit to line_flush (bank 5 dirty!)
    insns.extend(_li_u32(6, line_flush + 29))
    insns.append(cbo_flush(6))                # drains bank 5 AND invalidates line_flush!
    insns.append(_ld(CACHE_CTRL_REGS["STATUS"], 7, 16))  # x16[15:8] dirty_bank_mask MUST be 0!
    insns.extend(_sync_with_hps(4))           # HPS mutates line_flush to 0xF5F5 while it is invalidated!
    insns.append(_ld(0, 4, 17))               # x17 MUST miss & refill 0xF5F5!

    # --- Phase 5: S-mode CBIE=01 (cbo.inval executes as FLUSH -> drains bank 4!) ---
    # Store return address in x25 for ECALL from S-mode.
    insns.append(addi(0x10, 0, 5))            # menvcfg = 0x10 (CBIE=01, CBCFE=0)
    insns.append(csrrw(0, 0x30A, 5))
    insns.extend(_li_u32(5, 0x0800))          # MPP = S
    insns.append(csrrw(0, 0x300, 5))
    insns.extend(_li_u32(5, smode_cbie01_pc))
    insns.append(csrrw(0, 0x341, 5))          # mepc = smode_cbie01_pc
    # Placeholder: x25 = return PC right after mret (patched below!).
    patch_cbie01_idx = len(insns)
    insns.extend(_li_u32(25, 0))
    insns.append(mret())
    after_cbie01_pc = PAYLOAD_BASE + len(insns) * 4

    # --- Phase 6: S-mode CBIE=11 (cbo.inval executes as pure INVAL -> bank 2 stays dirty!) ---
    insns.append(addi(0x30, 0, 5))            # menvcfg = 0x30 (CBIE=11, CBCFE=0)
    insns.append(csrrw(0, 0x30A, 5))
    insns.extend(_li_u32(5, 0x0800))          # MPP = S
    insns.append(csrrw(0, 0x300, 5))
    insns.extend(_li_u32(5, smode_cbie11_pc))
    insns.append(csrrw(0, 0x341, 5))
    patch_cbie11_idx = len(insns)
    insns.extend(_li_u32(25, 0))
    insns.append(mret())
    after_cbie11_pc = PAYLOAD_BASE + len(insns) * 4

    # --- Phase 7: BRAM cbo.{inval,clean,flush} + MMIO/unmapped PMA faults (cause 7!) ---
    insns.extend(_li_u32(5, bram_slot + 5))
    insns.append(cbo_inval(5))                # BRAM inval -> L1 no-op
    insns.append(cbo_clean(5))                # BRAM clean -> drains dirty bank 2!
    insns.append(_ld(CACHE_CTRL_REGS["STATUS"], 7, 19))  # x19[15:8] MUST be 0 after BRAM cbo.clean!
    insns.append(cbo_flush(5))                # BRAM flush -> ordering barrier

    # MMIO & unmapped faults (must trap cause 7 with ZERO bus access & ZERO ERR_UNMAPPED!):
    insns.extend(_li_u32(5, 0x0002_0108))     # UART
    insns.append(cbo_inval(5))                # trap 1: cause 7, mtval=0x20108
    insns.extend(_li_u32(5, 0x0002_0003))     # Mailbox (unaligned)
    insns.append(cbo_clean(5))                # trap 2: cause 7, mtval=0x20003
    insns.extend(_li_u32(5, 0x8400_0005))     # Unmapped above DDR
    insns.append(cbo_flush(5))                # trap 3: cause 7, mtval=0x84000005

    # Publish all results to BRAM RESULT and signal completion!
    insns.extend(_li_u32(28, RESULT["base"]))
    insns.append(_sd(0x08, 11, 28))           # line_a after alias inval (0x1111)
    insns.append(_sd(0x10, 12, 28))           # line_a after true inval (0xAAAA)
    insns.append(_sd(0x18, 13, 28))           # line_neighbor still cached (0x2222)
    insns.append(_sd(0x20, 14, 28))           # CACHE_CTRL.STATUS after cbo.clean (dirty_mask==0)
    insns.append(_sd(0x28, 15, 28))           # line_clean hit value (0x6666)
    insns.append(_sd(0x30, 16, 28))           # CACHE_CTRL.STATUS after cbo.flush (dirty_mask==0)
    insns.append(_sd(0x38, 17, 28))           # line_flush refill value (0xF5F5)
    # Extra telemetry at 0x4100..0x4130 in BRAM!
    insns.extend(_li_u32(28, 0x0000_4100))
    insns.append(_sd(0x00, 18, 28))           # S-mode CBIE=01 STATUS (dirty_mask==0!)
    insns.append(_sd(0x08, 21, 28))           # S-mode CBIE=11 STATUS (dirty_mask[2]==1!)
    insns.append(_sd(0x10, 19, 28))           # STATUS after BRAM cbo.clean (dirty_mask==0!)
    insns.append(_sd(0x18, 29, 28))           # trap_count (3)
    insns.append(_sd(0x20, 20, 28))           # packed causes (7 | (7<<8) | (7<<16))
    insns.append(_sd(0x28, 22, 28))           # last mtval (0x8400_0005)
    insns.extend(_li_u32(28, RESULT["base"]))
    insns.extend(_li_u32(27, 0x43424F31))     # "1OBC"
    insns.append(_sd(0x00, 27, 28))
    insns.append(wfi())

    # Patch x25 return addresses for the two M->S hops.
    insns[patch_cbie01_idx : patch_cbie01_idx + 7] = _li_u32(25, after_cbie01_pc)
    insns[patch_cbie11_idx : patch_cbie11_idx + 7] = _li_u32(25, after_cbie11_pc)
    assert len(insns) * 4 <= 0x600, f"main payload overflowed handler_pc: {len(insns)*4:#x}"

    # Pad to handler_pc (0x600):
    while len(insns) * 4 < 0x600:
        insns.append(addi(0, 0, 0))
    # M-mode trap handler:
    #   If mcause == 9 (S-ECALL), return to M-mode at mepc = x25 (MPP=M)!
    #   Else pack mcause into x20 |= (mcause << (x29*8)), record mtval in x22, x29++, mepc+=4, MRET!
    insns.extend([
        csrrs(23, 0x342, 0),                  # mcause
        addi(-9, 23, 24),
        # bne x24, x0, +24 (skip 6 insns to regular trap log)
        (0 << 31) | (0 << 25) | (0 << 20) | (24 << 15) | (1 << 12) | (0xC << 8) | (0 << 7) | 0x63,
        # S-ECALL -> return to M-mode at x25!
        csrrw(0, 0x341, 25),
        addi(0x600, 0, 24),                   # 0x600 << 2 = 0x1800 (MPP=M)
        slli(24, 24, 2),
        csrrw(0, 0x300, 24),
        mret(),
        # Regular trap log:
        csrrs(22, 0x343, 0),                  # mtval
        slli(24, 29, 3),                      # shift = x29 * 8
        r_type(0, 24, 23, 0b001, 24, 0x33),   # sll
        r_type(0, 24, 20, 0b110, 20, 0x33),   # or x20
        addi(1, 29, 29),
        csrrs(24, 0x341, 0),
        addi(4, 24, 24),
        csrrw(0, 0x341, 24),
        mret(),
    ])
    assert len(insns) * 4 <= 0x700

    # Pad to smode_cbie01_pc (0x700): write DDR bank 4, run cbo.inval (executes as FLUSH!), read STATUS -> x18, ecall!
    while len(insns) * 4 < 0x700:
        insns.append(addi(0, 0, 0))
    insns.extend(_li_u32(8, line_cbie_fl))
    insns.extend(_li_u32(9, 0x4400))
    insns.append(_sd(0, 9, 8))                # dirties bank 4!
    insns.append(cbo_inval(8))                # CBIE=01 -> MUST FLUSH (drain bank 4 + inval)!
    insns.append(_ld(CACHE_CTRL_REGS["STATUS"], 7, 18))  # x18[15:8] MUST be 0!
    insns.append(0x00000073)                  # ecall (cause 9 -> back to M!)
    assert len(insns) * 4 <= 0x780

    # Pad to smode_cbie11_pc (0x780): write DDR bank 2, run cbo.inval (pure INVAL!), read STATUS -> x21, ecall!
    while len(insns) * 4 < 0x780:
        insns.append(addi(0, 0, 0))
    insns.extend(_li_u32(8, line_cbie_inv))
    insns.extend(_li_u32(9, 0x2200))
    insns.append(_sd(0, 9, 8))                # dirties bank 2!
    insns.append(cbo_inval(8))                # CBIE=11 -> pure INVAL (bank 2 stays dirty!)
    insns.append(_ld(CACHE_CTRL_REGS["STATUS"], 7, 21))  # x21[15:8] MUST have bit 2 set!
    insns.append(0x00000073)                  # ecall (cause 9 -> back to M!)

    blob = _pack(insns)
    bench.load_images(payload_bytes=blob)
    bench.ddr.write_word(line_a, 0x1111)
    bench.ddr.write_word(line_neighbor, 0x2222)
    bench.ddr.write_word(line_clean, 0x3333)
    bench.ddr.write_word(line_flush, 0x4444)

    await bench.reset()
    await bench.release_core()
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(blob), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED

    async def wait_phase(p: int) -> None:
        for _ in range(15000):
            if bench.responder.mem.read_word64(sync_core_ready) == p:
                return
            await RisingEdge(dut.clk40)
        raise AssertionError(f"timed out waiting for phase {p}")

    # Phase 1 complete: line_a & line_neighbor are warm in L1. Mutate DDR directly!
    await wait_phase(1)
    bench.ddr.write_word(line_a, 0xAAAA)
    bench.ddr.write_word(line_neighbor, 0xBBBB)
    trace_p1_end = len(bench.ddr_responder.trace)
    bench.responder.mem.write_word(sync_hps_go, 1)

    # Phase 2 complete: check DDR trace during Phase 2:
    #   - cbo.inval(line_a_alias) & cbo.inval(line_a) issued ZERO DDR reads/writes themselves;
    #   - ONLY line_a refilled (1 DDR read at 0x3001_0000), line_neighbor did NOT refill!
    await wait_phase(2)
    p2_reads = [
        pbyte for (_t, kind, _w, pbyte, _be, _d) in bench.ddr_responder.trace[trace_p1_end:]
        if kind == "read" and pbyte >= DDR_HPS_PHYS_BASE + 0x10000
    ]
    assert p2_reads == [DDR_HPS_PHYS_BASE + 0x10000], f"unexpected Phase 2 DDR reads: {[hex(x) for x in p2_reads]}"
    trace_p2_end = len(bench.ddr_responder.trace)
    bench.responder.mem.write_word(sync_hps_go, 2)

    # Phase 3 complete: cbo.clean drained bank 6 (0x3000_6000) AND kept line_clean valid in L1!
    await wait_phase(3)
    p3_trace = bench.ddr_responder.trace[trace_p2_end:]
    assert any(kind == "read" and pbyte == DDR_HPS_PHYS_BASE + (6 << 12) for (_t, kind, _w, pbyte, _be, _d) in p3_trace), (
        "cbo.clean did not issue bank-6 readback barrier!"
    )
    assert not any(kind == "read" and pbyte == DDR_HPS_PHYS_BASE + 0x26000 for (_t, kind, _w, pbyte, _be, _d) in p3_trace), (
        "cbo.clean wrongly invalidated line_clean (caused refill read)!"
    )
    trace_p3_end = len(bench.ddr_responder.trace)
    bench.responder.mem.write_word(sync_hps_go, 3)

    # Phase 4 complete: cbo.flush drained bank 5 (0x3000_5000) AND invalidated line_flush!
    # Mutate line_flush in DDR now; core will refill 0xF5F5 on next load!
    await wait_phase(4)
    p4_trace = bench.ddr_responder.trace[trace_p3_end:]
    assert any(kind == "read" and pbyte == DDR_HPS_PHYS_BASE + (5 << 12) for (_t, kind, _w, pbyte, _be, _d) in p4_trace), (
        "cbo.flush did not issue bank-5 readback barrier!"
    )
    bench.ddr.write_word(line_flush, 0xF5F5)
    trace_p4_end = len(bench.ddr_responder.trace)
    bench.responder.mem.write_word(sync_hps_go, 4)

    # Wait for final RESULT magic "1OBC".
    for _ in range(20000):
        if bench.responder.mem.read_word64(RESULT["base"]) == 0x43424F31:
            break
        await RisingEdge(dut.clk40)
    assert bench.responder.mem.read_word64(RESULT["base"]) == 0x43424F31

    # Verify all recorded results!
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x08) == 0x1111
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x10) == 0xAAAA
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x18) == 0x2222
    st_after_clean = bench.responder.mem.read_word64(RESULT["base"] + 0x20)
    assert ((st_after_clean >> 8) & 0xFF) == 0, f"dirty_bank_mask non-zero after cbo.clean: {st_after_clean:#x}"
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x28) == 0x6666
    st_after_flush = bench.responder.mem.read_word64(RESULT["base"] + 0x30)
    assert ((st_after_flush >> 8) & 0xFF) == 0, f"dirty_bank_mask non-zero after cbo.flush: {st_after_flush:#x}"
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x38) == 0xF5F5

    st_cbie01 = bench.responder.mem.read_word64(0x4100)
    st_cbie11 = bench.responder.mem.read_word64(0x4108)
    st_bram_clean = bench.responder.mem.read_word64(0x4110)
    trap_count = bench.responder.mem.read_word64(0x4118)
    packed_causes = bench.responder.mem.read_word64(0x4120)
    last_mtval = bench.responder.mem.read_word64(0x4128)

    assert ((st_cbie01 >> 8) & 0xFF) == 0, f"CBIE=01 cbo.inval failed to drain bank 4: {st_cbie01:#x}"
    assert ((st_cbie11 >> 8) & 0xFF) == (1 << 2), f"CBIE=11 cbo.inval should NOT drain bank 2: {st_cbie11:#x}"
    assert ((st_bram_clean >> 8) & 0xFF) == 0, f"BRAM cbo.clean failed to drain dirty bank 2: {st_bram_clean:#x}"
    assert trap_count == 3
    assert packed_causes == (7 | (7 << 8) | (7 << 16)), f"bad MMIO/unmapped CBO causes: {packed_causes:#x}"
    assert last_mtval == 0x8400_0005

    # Verify bank-4 barrier fired during Phase 5 (CBIE=01) and zero errors!
    p5_trace = bench.ddr_responder.trace[trace_p4_end:]
    assert any(kind == "read" and pbyte == DDR_HPS_PHYS_BASE + (4 << 12) for (_t, kind, _w, pbyte, _be, _d) in p5_trace)
    st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
    assert (st & (ST_ERR_PROTOCOL | ST_ERR_UNMAPPED)) == 0, f"unexpected cache_ctrl error bits: {st:#x}"


@cocotb.test()
async def test_pause_does_not_drain_dirty_ddr_banks_unlike_fence(dut):
    """Zihintpause PAUSE (0x0100000F) leaves dirty_bank_mask set; FENCE rw,rw drains it."""
    ddr_slot = DDR_CORE_BASE + 0x14000  # bank 4
    cache_ctrl_status = 0x20318         # CACHE_CTRL.STATUS (core s0)
    magic = 0x50415553                  # "SUAP" / PAUS

    insns: list[int] = []
    insns.extend(_li_u32(5, ddr_slot))
    insns.extend(_li_u32(6, cache_ctrl_status))
    insns.extend(_li_u32(7, 0x11223344))
    # Dirty DDR bank 4, run 8x PAUSE, sample CACHE_CTRL.STATUS into x11.
    insns.append(_sd(0, 7, 5))
    insns.extend([0x0100000F] * 8)      # pause x8 (must NOT assert core_order_req!)
    insns.append(_ld(0, 6, 11))         # x11: dirty_bank_mask[4] must still be 1!
    # Now execute real FENCE rw, rw and sample CACHE_CTRL.STATUS into x12.
    insns.append(0x0330000F)            # fence rw, rw (MUST drain bank 4!)
    insns.append(_ld(0, 6, 12))         # x12: dirty_bank_mask must now be 0!
    # Publish x11, x12, and magic to RESULT.
    insns.extend(_li_u32(15, RESULT["base"]))
    insns.append(_sd(0x08, 11, 15))
    insns.append(_sd(0x10, 12, 15))
    insns.extend(_li_u32(10, magic))
    insns.append(_sd(0x00, 10, 15))
    insns.append(wfi())

    payload = _pack(insns)
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=payload)
    await bench.reset()
    await bench.release_core()
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(payload), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED

    for _ in range(12000):
        if bench.responder.mem.read_word64(RESULT["base"]) == magic:
            break
        await RisingEdge(dut.clk40)
    assert bench.responder.mem.read_word64(RESULT["base"]) == magic

    st_after_pause = bench.responder.mem.read_word64(RESULT["base"] + 0x08)
    st_after_fence = bench.responder.mem.read_word64(RESULT["base"] + 0x10)
    mask_after_pause = (st_after_pause >> 8) & 0xFF
    mask_after_fence = (st_after_fence >> 8) & 0xFF
    assert (mask_after_pause & (1 << 4)) != 0, (
        f"PAUSE unexpectedly drained dirty DDR bank 4: status={st_after_pause:#x}"
    )
    assert mask_after_fence == 0, (
        f"FENCE rw,rw did not drain dirty DDR banks: status={st_after_fence:#x}"
    )


@cocotb.test()
async def test_fence_i_self_modifying_code_bram_and_ddr_with_l1_inval_and_bank_drain(dut):
    """End-to-end FENCE.I on real wrapper + L1 cache: DDR SMC, external DDR patch (L1 inval proof!), bank drain, and BRAM SMC."""
    bench = BootSliceBench(dut, clk40_offset_ns=3)
    ddr_stub_core = PAYLOAD_BASE + 0x200       # DDR stub patched by core SW
    ddr_stub_ext = PAYLOAD_BASE + 0x240        # DDR stub patched externally in DDR behind L1's back!
    ddr_bank4_slot = DDR_CORE_BASE + 0x14000   # DDR bank 4 write (modeled with bank reordering!)
    ddr_bank4_word = DDR_F2SDRAM_WORD_BASE + ((ddr_bank4_slot - DDR_CORE_BASE) >> 5)
    ddr_bank4_barrier = DDR_F2SDRAM_WORD_BASE + (4 << 7)
    bram_stub = 0x4400                         # Uncached BRAM stub (reserved area away from HANDOFF/RESULT/m2s)
    trigger_ddr_addr = DDR_CORE_BASE + 0x17000 # Core write here triggers external DDR patch of ddr_stub_ext
    trigger_ddr_word = DDR_F2SDRAM_WORD_BASE + ((trigger_ddr_addr - DDR_CORE_BASE) >> 5)

    # Instruction words for stubs:
    ins_ret = jalr(0, 1, 0)                    # jalr x0, 0(x1)
    ddr_core_old = addi(11, 0, 20)             # x20 = 11
    ddr_core_new = addi(42, 0, 20)             # x20 = 42
    ddr_ext_old = addi(13, 0, 21)              # x21 = 13
    ddr_ext_new = addi(99, 0, 21)              # x21 = 99
    bram_old = addi(55, 0, 22)                 # x22 = 55
    bram_new = addi(88, 0, 22)                 # x22 = 88

    insns: list[int] = []
    # 1. Warm L1 cache by calling BOTH DDR stubs before modification!
    insns.extend(_li_u32(5, ddr_stub_core))
    insns.append(jalr(0, 5, 1))                # x20 = 11 (fills L1 line for ddr_stub_core)
    insns.append(addi(0, 20, 23))              # x23 = 11 (saved pre-patch)
    insns.extend(_li_u32(6, ddr_stub_ext))
    insns.append(jalr(0, 6, 1))                # x21 = 13 (fills L1 line for ddr_stub_ext!)
    insns.append(addi(0, 21, 24))              # x24 = 13 (saved pre-patch)

    # 2. Core writes new instruction into ddr_stub_core (SW), dirties DDR bank 4,
    #    and writes trigger_ddr_addr so the testbench patches ddr_stub_ext directly
    #    in DDR3 backing RAM (WITHOUT going through L1 — stale line remains in L1!).
    insns.extend(_li_u32(7, ddr_core_new))
    insns.append(s_type(0, 7, 5, 2))           # sw x7, 0(ddr_stub_core)
    insns.extend(_li_u32(8, ddr_bank4_slot))
    insns.extend(_li_u32(9, 0xBEEF_1234))
    insns.append(_sd(0, 9, 8))                 # sd x9, 0(ddr_bank4_slot) -> dirties bank 4!
    insns.extend(_li_u32(10, trigger_ddr_addr))
    insns.append(_sd(0, 9, 10))                # triggers external DDR patch of ddr_stub_ext!

    # 3. Execute FENCE.I -> wrapper MUST run 5 low-bus barriers + DDR bank-4 drain + L1 inval_all!
    insns.append(fence_i())

    # 4. Re-execute BOTH DDR stubs: ddr_stub_core must return 42, AND ddr_stub_ext
    #    MUST miss L1 (proving cache.inval_all ran!) and return 99!
    insns.append(jalr(0, 5, 1))                # x20 = 42
    insns.append(jalr(0, 6, 1))                # x21 = 99 (ONLY possible if L1 was invalidated!)

    # 5. BRAM self-modifying code: write bram_old + ret at 0x4400, FENCE.I, call (x22=55),
    #    patch 0x4400 to bram_new, FENCE.I, call (x22=88)!
    insns.extend(_li_u32(11, bram_stub))
    insns.extend(_li_u32(12, bram_old))
    insns.extend(_li_u32(13, ins_ret))
    insns.append(s_type(0, 12, 11, 2))         # sw bram_old, 0(0x4400)
    insns.append(s_type(4, 13, 11, 2))         # sw ret, 4(0x4400)
    insns.append(fence_i())
    insns.append(jalr(0, 11, 1))               # x22 = 55
    insns.append(addi(0, 22, 25))              # x25 = 55 (saved pre-patch BRAM)
    insns.extend(_li_u32(14, bram_new))
    insns.append(s_type(0, 14, 11, 2))         # sw bram_new, 0(0x4400)
    insns.append(fence_i())
    insns.append(jalr(0, 11, 1))               # x22 = 88

    # 6. Publish results to BRAM RESULT and park.
    insns.extend(_li_u32(15, RESULT["base"]))
    insns.append(_sd(0x08, 23, 15))            # pre ddr_core (11)
    insns.append(_sd(0x10, 20, 15))            # post ddr_core (42)
    insns.append(_sd(0x18, 24, 15))            # pre ddr_ext (13)
    insns.append(_sd(0x20, 21, 15))            # post ddr_ext (99)
    insns.append(_sd(0x28, 25, 15))            # pre bram (55)
    insns.append(_sd(0x30, 22, 15))            # post bram (88)
    insns.extend(_li_u32(16, 0x464E4349))      # magic "ICNF" ("FNCI")
    insns.append(_sd(0x00, 16, 15))
    insns.append(wfi())
    insns.append(jal(-4, 0))

    # Place DDR stubs at +0x200 and +0x240.
    assert len(insns) * 4 <= 0x200
    while len(insns) * 4 < 0x200:
        insns.append(addi(0, 0, 0))
    insns.extend([ddr_core_old, ins_ret])
    while len(insns) * 4 < 0x240:
        insns.append(addi(0, 0, 0))
    insns.extend([ddr_ext_old, ins_ret])

    blob = _pack(insns)
    bench.load_images(payload_bytes=blob)

    # Model bank-4 write reordering + external DDR modification on trigger write.
    orig_write = bench.ddr.write_line_by_word_addr
    orig_read = bench.ddr.read_line_by_word_addr
    pending_bank4: list[tuple[int, int, int]] = []
    bank4_barrier_seen = False

    def hooked_write(word_addr: int, data: int, be: int) -> None:
        if word_addr == ddr_bank4_word:
            pending_bank4.append((word_addr, data, be))
            return
        orig_write(word_addr, data, be)
        if word_addr == trigger_ddr_word:
            # Externally patch ddr_stub_ext in backing DDR3 (bypassing L1 cache!).
            bench.ddr.write_word(ddr_stub_ext, (ins_ret << 32) | (ddr_ext_new & 0xFFFF_FFFF))

    def hooked_read(word_addr: int) -> int:
        nonlocal bank4_barrier_seen
        if word_addr == ddr_bank4_barrier and pending_bank4:
            bank4_barrier_seen = True
            while pending_bank4:
                orig_write(*pending_bank4.pop(0))
        return orig_read(word_addr)

    bench.ddr.write_line_by_word_addr = hooked_write
    bench.ddr.read_line_by_word_addr = hooked_read

    await bench.reset()
    await bench.release_core()
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(blob), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED

    for _ in range(30000):
        if bench.responder.mem.read_word64(RESULT["base"]) == 0x464E4349:
            break
        await RisingEdge(dut.clk40)
    assert bench.responder.mem.read_word64(RESULT["base"]) == 0x464E4349

    rbase = RESULT["base"]
    assert bench.responder.mem.read_word64(rbase + 0x08) == 11
    assert bench.responder.mem.read_word64(rbase + 0x10) == 42
    assert bench.responder.mem.read_word64(rbase + 0x18) == 13
    assert bench.responder.mem.read_word64(rbase + 0x20) == 99, (
        "FENCE.I did not invalidate L1 cache (re-executed stale cached DDR instruction)!"
    )
    assert bench.responder.mem.read_word64(rbase + 0x28) == 55
    assert bench.responder.mem.read_word64(rbase + 0x30) == 88
    assert bank4_barrier_seen and not pending_bank4, "FENCE.I did not drain dirty DDR bank 4!"
    assert bench.ddr.read_word64(ddr_bank4_slot) == 0xBEEF_1234
    assert int(dut.dirty_bank_mask.value) == 0
    st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
    assert (st & (ST_ERR_PROTOCOL | ST_ERR_UNMAPPED)) == 0


@cocotb.test()
async def test_zicboz_ddr3_l1_hit_miss_bram_and_mmio_faults(dut):
    """End-to-end Zicboz cbo.zero on real wrapper + L1 cache: DDR hit, DDR miss (NWA), BRAM auto-drain, MMIO/unmapped faults."""
    bench = BootSliceBench(dut, clk40_offset_ns=3)
    # DDR addresses:
    #   line_hit      @ +0x10000 (bank 0, set 0): warmed in L1 before cbo.zero (+19 unaligned)
    #   line_neighbor @ +0x10020 (bank 0, set 1): adjacent line must stay intact
    #   line_alias    @ +0x14000 (bank 4, set 0, different tag from line_miss @ +0x18000):
    #                             warmed in L1; cbo.zero on line_miss MUST NOT evict line_alias!
    #   line_miss     @ +0x18000 (bank 0, set 0, same set as line_alias!): uncached in L1
    #   bram_blk      @ 0x4500   (BRAM, 32B aligned; dirty DDR bank triggers auto-drain!)
    line_hit = DDR_CORE_BASE + 0x10000
    line_neighbor = DDR_CORE_BASE + 0x10020
    line_alias = DDR_CORE_BASE + 0x14000
    line_miss = DDR_CORE_BASE + 0x18000
    bram_blk = 0x4500
    cache_ctrl_status = 0x20318
    trap_handler_pc = PAYLOAD_BASE + 0x300
    magic = 0x5A4F4243  # "CBOZ"

    # Pre-seed DDR lines with non-zero 64-bit patterns.
    for off in (0, 8, 16, 24):
        bench.ddr.write_word(line_hit + off, 0xAAAA_0000_1111_0000 | off)
        bench.ddr.write_word(line_neighbor + off, 0xBBBB_0000_2222_0000 | off)
        bench.ddr.write_word(line_alias + off, 0xCCCC_0000_3333_0000 | off)
        bench.ddr.write_word(line_miss + off, 0xDDDD_0000_4444_0000 | off)

    insns: list[int] = []
    # Install M-mode trap handler at PAYLOAD_BASE + 0x300 (logs cause into x22 packed bytes,
    # count in x21, last mtval in x23, skips 4 bytes).
    insns.extend(_li_u32(20, trap_handler_pc))
    insns.append(csrrw(0, CSR_MTVEC, 20))
    insns.append(addi(0, 0, 21))
    insns.append(addi(0, 0, 22))
    insns.append(addi(0, 0, 23))

    # 1. Warm line_hit and line_neighbor into L1 cache, then cbo.zero(line_hit + 19).
    insns.extend(_li_u32(5, line_hit))
    insns.append(_ld(0, 5, 10))         # fill L1 for line_hit
    insns.extend(_li_u32(6, line_neighbor))
    insns.append(_ld(0, 6, 11))         # fill L1 for line_neighbor
    insns.append(addi(19, 5, 7))
    insns.append(cbo_zero(7))           # L1 HIT cbo.zero! Updates all 4 L1 lanes + writes through to DDR!
    # Read back all 4 doublewords of line_hit (from L1 hit!) and line_neighbor[0].
    insns.append(_ld(0, 5, 12))
    insns.append(_ld(8, 5, 13))
    insns.append(_ld(16, 5, 14))
    insns.append(_ld(24, 5, 15))
    insns.append(_ld(0, 6, 16))
    # Sample CACHE_CTRL.STATUS (dirty_bank_mask bit 0 MUST be set!).
    insns.extend(_li_u32(17, cache_ctrl_status))
    insns.append(_ld(0, 17, 18))

    # 2. Warm line_alias (set 0, bank 4) into L1, then cbo.zero(line_miss + 5) (set 0, L1 MISS).
    #    Because L1 is no-write-allocate, line_alias MUST stay cached; then read line_miss[0,3]!
    insns.extend(_li_u32(8, line_alias))
    insns.append(_ld(0, 8, 19))         # fills L1 set 0 with line_alias
    insns.extend(_li_u32(9, line_miss))
    insns.append(addi(5, 9, 7))
    insns.append(cbo_zero(7))           # L1 MISS cbo.zero! Zeroes DDR without evicting line_alias!
    insns.append(_ld(0, 8, 24))         # MUST hit L1 (line_alias == 0xCCCC_0000_3333_0000)!
    insns.append(_ld(0, 9, 25))         # refills line_miss[0] == 0
    insns.append(_ld(24, 9, 26))        # line_miss[3] == 0

    # 3. Seed BRAM block + guards, dirty DDR bank 4 via store to line_alias, then cbo.zero(bram_blk + 13).
    #    First BRAM write triggers automatic DDR bank drain!
    insns.extend(_li_u32(10, bram_blk))
    insns.extend(_li_u32(11, 0x55AA_1234))
    insns.append(_sd(-8, 11, 10))       # guard before
    insns.append(_sd(0, 11, 10))
    insns.append(_sd(8, 11, 10))
    insns.append(_sd(16, 11, 10))
    insns.append(_sd(24, 11, 10))
    insns.append(_sd(32, 11, 10))       # guard after
    # Dirty bank 4 explicitly, then cbo.zero(bram_blk + 13) -> auto-drains bank 4 & zeroes BRAM!
    insns.append(_sd(0, 19, 8))         # write to line_alias (bank 4 dirty!)
    insns.append(addi(13, 10, 7))
    insns.append(cbo_zero(7))
    insns.append(_ld(0, 17, 27))        # CACHE_CTRL.STATUS after BRAM cbo.zero (dirty_bank_mask MUST be 0!)

    # 4. MMIO (UART, CLINT) and unmapped (0x8400_0005) cbo.zero MUST trap cause 7!
    insns.extend(_li_u32(7, 0x0002_0104))  # UART MMIO
    insns.append(cbo_zero(7))
    insns.extend(_li_u32(7, 0x0002_0208))  # CLINT MMIO
    insns.append(cbo_zero(7))
    insns.extend(_li_u32(7, 0x8400_0005))  # unmapped past DDR window
    insns.append(cbo_zero(7))

    # 5. Publish summary to RESULT area and park.
    insns.extend(_li_u32(5, RESULT["base"]))
    # Combine line_hit[0..3] OR into x12
    insns.append((0 << 25) | (13 << 20) | (12 << 15) | (6 << 12) | (12 << 7) | 0x33)
    insns.append((0 << 25) | (14 << 20) | (12 << 15) | (6 << 12) | (12 << 7) | 0x33)
    insns.append((0 << 25) | (15 << 20) | (12 << 15) | (6 << 12) | (12 << 7) | 0x33)
    insns.append(_sd(0x08, 12, 5))      # OR of line_hit[0..3] (must be 0)
    insns.append(_sd(0x10, 16, 5))      # line_neighbor[0] (must be 0xBBBB_0000_2222_0000)
    insns.append(_sd(0x18, 18, 5))      # STATUS after line_hit cbo.zero (bank 0 dirty!)
    insns.append(_sd(0x20, 24, 5))      # line_alias[0] (must be 0xCCCC_0000_3333_0000)
    insns.append(_sd(0x28, 25, 5))      # line_miss[0] (must be 0)
    insns.append(_sd(0x30, 26, 5))      # line_miss[3] (must be 0)
    insns.append(_sd(0x38, 27, 5))      # STATUS after BRAM cbo.zero (dirty_bank_mask == 0!)
    insns.extend(_li_u32(6, 0x4100))
    insns.append(_sd(0x00, 21, 6))      # trap_count (3)
    insns.append(_sd(0x08, 22, 6))      # packed causes (7 | 7<<8 | 7<<16)
    insns.append(_sd(0x10, 23, 6))      # last mtval (0x8400_0005)
    insns.extend(_li_u32(10, magic))
    insns.append(_sd(0x00, 10, 5))
    insns.append(wfi())
    insns.append(jal(-4, 0))

    assert len(insns) * 4 <= 0x300
    while len(insns) * 4 < 0x300:
        insns.append(addi(0, 0, 0))

    # M-mode trap handler at +0x300: pack cause into x22, save mtval in x23, x21++, mepc+=4, mret.
    insns.extend([
        csrrs(28, CSR_MCAUSE, 0),
        csrrs(23, CSR_MTVAL, 0),
        i_type(3, 21, 0b001, 29, 0x13),        # slli x29, x21, 3
        (0 << 25) | (29 << 20) | (28 << 15) | (1 << 12) | (28 << 7) | 0x33,  # sll x28, x28, x29
        (0 << 25) | (28 << 20) | (22 << 15) | (6 << 12) | (22 << 7) | 0x33,  # or x22, x22, x28
        addi(1, 21, 21),
        csrrs(28, CSR_MEPC, 0),
        addi(4, 28, 28),
        csrrw(0, CSR_MEPC, 28),
        mret(),
    ])

    blob = _pack(insns)
    bench.load_images(payload_bytes=blob)
    await bench.reset()
    await bench.release_core()
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(blob), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED

    for _ in range(30000):
        if bench.responder.mem.read_word64(RESULT["base"]) == magic:
            break
        await RisingEdge(dut.clk40)
    assert bench.responder.mem.read_word64(RESULT["base"]) == magic

    # Verify DDR backing memory for line_hit, line_neighbor, and line_miss.
    for off in (0, 8, 16, 24):
        assert bench.ddr.read_word64(line_hit + off) == 0, f"DDR line_hit+{off} not zeroed!"
        assert bench.ddr.read_word64(line_miss + off) == 0, f"DDR line_miss+{off} not zeroed!"
        assert bench.ddr.read_word64(line_neighbor + off) == (0xBBBB_0000_2222_0000 | off)
    # Verify core-observed L1 & status values.
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x08) == 0
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x10) == 0xBBBB_0000_2222_0000
    st_after_hit = bench.responder.mem.read_word64(RESULT["base"] + 0x18)
    assert (((st_after_hit >> 8) & 0xFF) & (1 << 0)) != 0, f"bank 0 not dirty after DDR cbo.zero: {st_after_hit:#x}"
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x20) == 0xCCCC_0000_3333_0000
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x28) == 0
    assert bench.responder.mem.read_word64(RESULT["base"] + 0x30) == 0
    st_after_bram = bench.responder.mem.read_word64(RESULT["base"] + 0x38)
    assert ((st_after_bram >> 8) & 0xFF) == 0, f"BRAM cbo.zero did not auto-drain DDR banks: {st_after_bram:#x}"

    # Verify BRAM block zeroed & guards intact.
    assert bench.responder.mem.read_word64(bram_blk - 8) == 0x55AA_1234
    for off in (0, 8, 16, 24):
        assert bench.responder.mem.read_word64(bram_blk + off) == 0
    assert bench.responder.mem.read_word64(bram_blk + 32) == 0x55AA_1234

    # Verify MMIO + unmapped traps and zero cache_ctrl error flags!
    assert bench.responder.mem.read_word64(0x4100) == 3
    assert bench.responder.mem.read_word64(0x4108) == (7 | (7 << 8) | (7 << 16))
    assert bench.responder.mem.read_word64(0x4110) == 0x8400_0005
    st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
    assert (st & (ST_ERR_PROTOCOL | ST_ERR_UNMAPPED)) == 0, f"unexpected cache_ctrl errors: {st:#x}"
