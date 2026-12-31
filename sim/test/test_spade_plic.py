"""Standalone Cocotb contract bench for the Spade Avalon-MM PLIC (`ingrid_plic`).

Verifies the standard RISC-V / SiFive PLIC (`sifive,plic-1.0.0` / `riscv,plic0`)
register map and hardware contract:
  - Reset defaults, hardwired-zero Source 0 / bit-0 enables, 3-bit priority and
    threshold masking, and unimplemented offsets (read 0, ignore writes, no stall).
  - Dual 32-bit lane decoding on Ingrid's 64-bit Avalon-MM bus (`lw`/`sw` at
    `+0x0` with `byteenable=0x0F` and `+0x4` with `byteenable=0xF0`, plus 64-bit
    `byteenable=0xFF`, and side-effect isolation between `THRESHOLD` and `CLAIM`).
  - Priority ordering, lowest-ID tie-breaking, and priority-0 disable semantics.
  - Priority threshold masking (`prio > thresh`).
  - Context 0 (Hart 0 M-mode -> `irq_m_external`) vs Context 1 (Hart 0 S-mode ->
    `irq_s_external`) isolation, cross-context complete rejection, and shared
    source single-claim exclusion.
  - Level-triggered gateway claim/complete semantics including immediate
    re-assertion while `irq_in` remains high and clean drop when `irq_in` falls.
  - Synchronous `soft_rst` clearing all priorities, enables, thresholds, and
    `claimed` flops while stalling bus commands and deasserting both IRQs.
"""

from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

MAX_U32 = (1 << 32) - 1
MAX_U64 = (1 << 64) - 1

# Standard SiFive PLIC 1.0.0 32-bit register offsets inside the 4 MiB window.
REG_PRIO_0 = 0x00_0000
REG_PRIO_1 = 0x00_0004
REG_PRIO_2 = 0x00_0008
REG_PRIO_3 = 0x00_000C
REG_PRIO_4 = 0x00_0010
REG_PENDING = 0x00_1000
REG_ENABLE_M = 0x00_2000
REG_ENABLE_S = 0x00_2080
REG_THRESH_M = 0x20_0000
REG_CLAIM_M = 0x20_0004
REG_THRESH_S = 0x20_1000
REG_CLAIM_S = 0x20_1004


def start_clock(dut) -> None:
    """Start a 50 MHz core clock accepted by both Verilator and Questa."""
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())


async def step(dut, cycles: int = 1) -> None:
    for _ in range(cycles):
        await RisingEdge(dut.clk)
        await Timer(1, unit="ns")


async def reset_dut(dut) -> None:
    dut.clk.value = 0
    dut.rst.value = 1
    dut.soft_rst.value = 0
    dut.s_address.value = REG_PENDING
    dut.s_read.value = 1
    dut.s_write.value = 0
    dut.s_writedata.value = 0
    dut.s_byteenable.value = 0x0F
    dut.irq_in.value = 0
    start_clock(dut)
    await step(dut, 2)
    # Commands during reset must stall and never assert readdatavalid or IRQs.
    assert int(dut.s_waitrequest.value) == 1
    assert int(dut.s_readdatavalid.value) == 0
    assert int(dut.irq_m_external.value) == 0
    assert int(dut.irq_s_external.value) == 0
    dut.s_read.value = 0
    dut.s_byteenable.value = 0
    dut.rst.value = 0
    await Timer(1, unit="ns")
    assert int(dut.s_waitrequest.value) == 0


async def avm_read64(dut, addr: int, byteenable: int = 0xFF) -> int:
    dut.s_address.value = addr & 0x3F_FFFF
    dut.s_read.value = 1
    dut.s_write.value = 0
    dut.s_byteenable.value = byteenable & 0xFF
    await Timer(1, unit="ns")
    assert int(dut.s_waitrequest.value) == 0
    assert int(dut.s_readdatavalid.value) == 1
    value = int(dut.s_readdata.value) & MAX_U64
    await step(dut, 1)
    dut.s_read.value = 0
    dut.s_byteenable.value = 0
    await Timer(1, unit="ns")
    return value


async def avm_write64(dut, addr: int, value: int, byteenable: int = 0xFF) -> None:
    dut.s_address.value = addr & 0x3F_FFFF
    dut.s_read.value = 0
    dut.s_write.value = 1
    dut.s_writedata.value = value & MAX_U64
    dut.s_byteenable.value = byteenable & 0xFF
    await Timer(1, unit="ns")
    assert int(dut.s_waitrequest.value) == 0
    await step(dut, 1)
    dut.s_write.value = 0
    dut.s_byteenable.value = 0
    await Timer(1, unit="ns")


async def plic_read32(dut, offset: int, *, align_addr: bool = True) -> int:
    """Issue a 32-bit `lw`-style Avalon-MM read on Ingrid's 64-bit bus."""
    assert offset % 4 == 0
    is_hi = (offset & 0x4) != 0
    bus_addr = (offset & ~0x7) if align_addr else offset
    be = 0xF0 if is_hi else 0x0F
    raw = await avm_read64(dut, bus_addr, byteenable=be)
    if is_hi:
        assert (raw & MAX_U32) == 0, f"unselected low lane non-zero: 0x{raw:016x}"
        return (raw >> 32) & MAX_U32
    assert ((raw >> 32) & MAX_U32) == 0, f"unselected high lane non-zero: 0x{raw:016x}"
    return raw & MAX_U32


async def plic_write32(dut, offset: int, value: int, *, align_addr: bool = True) -> None:
    """Issue a 32-bit `sw`-style Avalon-MM write on Ingrid's 64-bit bus."""
    assert offset % 4 == 0
    is_hi = (offset & 0x4) != 0
    bus_addr = (offset & ~0x7) if align_addr else offset
    be = 0xF0 if is_hi else 0x0F
    wdata = ((value & MAX_U32) << 32) if is_hi else (value & MAX_U32)
    await avm_write64(dut, bus_addr, wdata, byteenable=be)


@cocotb.test()
async def reset_defaults_masking_and_unimplemented_offsets(dut):
    await reset_dut(dut)

    # All implemented registers reset to 0.
    for off in (
        REG_PRIO_0,
        REG_PRIO_1,
        REG_PRIO_2,
        REG_PRIO_3,
        REG_PRIO_4,
        REG_PENDING,
        REG_ENABLE_M,
        REG_ENABLE_S,
        REG_THRESH_M,
        REG_CLAIM_M,
        REG_THRESH_S,
        REG_CLAIM_S,
    ):
        assert await plic_read32(dut, off) == 0, f"offset 0x{off:x} non-zero after reset"

    assert int(dut.irq_m_external.value) == 0
    assert int(dut.irq_s_external.value) == 0

    # Source 0 priority is hardwired 0.
    await plic_write32(dut, REG_PRIO_0, MAX_U32)
    assert await plic_read32(dut, REG_PRIO_0) == 0

    # Priorities 1..4 and thresholds mask to 3 bits [2:0].
    for off in (REG_PRIO_1, REG_PRIO_2, REG_PRIO_3, REG_PRIO_4, REG_THRESH_M, REG_THRESH_S):
        await plic_write32(dut, off, MAX_U32)
        assert await plic_read32(dut, off) == 7

    # Enable bits mask to [4:1] (bit 0 = Source 0 hardwired 0).
    for off in (REG_ENABLE_M, REG_ENABLE_S):
        await plic_write32(dut, off, MAX_U32)
        assert await plic_read32(dut, off) == 0x1E

    # PENDING is read-only (writes are ignored).
    await plic_write32(dut, REG_PENDING, MAX_U32)
    assert await plic_read32(dut, REG_PENDING) == 0

    # Unimplemented offsets read 0 and ignore writes without stalling.
    for off in (0x00_0014, 0x00_0018, 0x00_1004, 0x00_2004, 0x00_2100, 0x20_2000, 0x3F_FFF8, 0x3F_FFFC):
        await plic_write32(dut, off, 0xDEAD_BEEF)
        assert await plic_read32(dut, off) == 0


@cocotb.test()
async def dual_32bit_lanes_64bit_access_and_claim_isolation(dut):
    await reset_dut(dut)

    # Write PRIO_2 (lo half of 0x00_0008) and PRIO_3 (hi half of 0x00_0008)
    # independently via 32-bit lane-0 and lane-4 accesses.
    await plic_write32(dut, REG_PRIO_2, 5)
    assert await plic_read32(dut, REG_PRIO_2) == 5
    assert await plic_read32(dut, REG_PRIO_3) == 0

    await plic_write32(dut, REG_PRIO_3, 3)
    assert await plic_read32(dut, REG_PRIO_2) == 5
    assert await plic_read32(dut, REG_PRIO_3) == 3

    # Also check unaligned-to-8 byte address (offset = +4 directly with be=0xF0).
    await plic_write32(dut, REG_PRIO_1, 6, align_addr=False)
    assert await plic_read32(dut, REG_PRIO_1, align_addr=False) == 6
    assert await plic_read32(dut, REG_PRIO_1, align_addr=True) == 6

    # 64-bit ld/sd accesses both halves of 0x00_0008 in one beat.
    await avm_write64(dut, REG_PRIO_2, (4 << 32) | 2, byteenable=0xFF)
    assert await avm_read64(dut, REG_PRIO_2, byteenable=0xFF) == ((4 << 32) | 2)

    # Partial byte-enable write excluding byte 0 of the 32-bit word leaves reg unchanged.
    await avm_write64(dut, REG_PRIO_2, (7 << 32) | 7, byteenable=0xEE)
    assert await avm_read64(dut, REG_PRIO_2, byteenable=0xFF) == ((4 << 32) | 2)

    # Critical side-effect isolation: reading THRESHOLD_M (+0x00, be=0x0F)
    # MUST NOT trigger CLAIM_M (+0x04, be=0xF0) in the same 8-byte word!
    await plic_write32(dut, REG_ENABLE_M, 1 << 1)
    await plic_write32(dut, REG_THRESH_M, 2)
    dut.irq_in.value = 0b0001  # Source 1 (prio 6 > thresh 2)
    await Timer(1, unit="ns")
    assert int(dut.irq_m_external.value) == 1
    assert await plic_read32(dut, REG_PENDING) == (1 << 1)

    # Read THRESHOLD_M twice: Source 1 must stay pending and irq_m_external high.
    assert await plic_read32(dut, REG_THRESH_M) == 2
    assert await plic_read32(dut, REG_THRESH_M) == 2
    assert int(dut.irq_m_external.value) == 1
    assert await plic_read32(dut, REG_PENDING) == (1 << 1)

    # Zero-byteenable read of 0x20_0000 must also have no claim side effect.
    assert await avm_read64(dut, REG_THRESH_M, byteenable=0x00) == 0
    assert int(dut.irq_m_external.value) == 1

    # Now read CLAIM_M (+0x04, be=0xF0): claims Source 1!
    assert await plic_read32(dut, REG_CLAIM_M) == 1
    assert int(dut.irq_m_external.value) == 0
    assert await plic_read32(dut, REG_PENDING) == 0

    # Writing THRESHOLD_M (+0x00, be=0x0F) MUST NOT accidentally COMPLETE Source 1!
    await plic_write32(dut, REG_THRESH_M, 1)
    assert await plic_read32(dut, REG_THRESH_M) == 1
    assert await plic_read32(dut, REG_PENDING) == 0
    assert int(dut.irq_m_external.value) == 0


@cocotb.test()
async def priority_ordering_tie_breaking_and_zero_priority_disable(dut):
    await reset_dut(dut)

    # Configure S-mode (Context 1): enable all 4 sources, thresh=0.
    # Priorities: src1=2, src2=5, src3=5 (tie with src2!), src4=3.
    await plic_write32(dut, REG_PRIO_1, 2)
    await plic_write32(dut, REG_PRIO_2, 5)
    await plic_write32(dut, REG_PRIO_3, 5)
    await plic_write32(dut, REG_PRIO_4, 3)
    await plic_write32(dut, REG_ENABLE_S, 0x1E)
    await plic_write32(dut, REG_THRESH_S, 0)

    dut.irq_in.value = 0b1111
    await Timer(1, unit="ns")
    assert await plic_read32(dut, REG_PENDING) == 0x1E
    assert int(dut.irq_s_external.value) == 1
    assert int(dut.irq_m_external.value) == 0

    # Expected claim order: 2 (prio 5, lower ID than 3) -> 3 (prio 5) -> 4 (prio 3) -> 1 (prio 2) -> 0.
    assert await plic_read32(dut, REG_CLAIM_S) == 2
    assert await plic_read32(dut, REG_PENDING) == 0b11010
    assert int(dut.irq_s_external.value) == 1

    assert await plic_read32(dut, REG_CLAIM_S) == 3
    assert await plic_read32(dut, REG_PENDING) == 0b10010
    assert int(dut.irq_s_external.value) == 1

    assert await plic_read32(dut, REG_CLAIM_S) == 4
    assert await plic_read32(dut, REG_PENDING) == 0b00010
    assert int(dut.irq_s_external.value) == 1

    assert await plic_read32(dut, REG_CLAIM_S) == 1
    assert await plic_read32(dut, REG_PENDING) == 0b00000
    assert int(dut.irq_s_external.value) == 0

    assert await plic_read32(dut, REG_CLAIM_S) == 0

    # Complete all 4 after lowering irq_in; then verify prio=0 disables a source.
    dut.irq_in.value = 0
    for src_id in (1, 2, 3, 4):
        await plic_write32(dut, REG_CLAIM_S, src_id)

    await plic_write32(dut, REG_PRIO_1, 0)
    dut.irq_in.value = 0b0001
    await Timer(1, unit="ns")
    assert await plic_read32(dut, REG_PENDING) == (1 << 1)
    assert int(dut.irq_s_external.value) == 0
    assert await plic_read32(dut, REG_CLAIM_S) == 0


@cocotb.test()
async def threshold_masking(dut):
    await reset_dut(dut)

    await plic_write32(dut, REG_PRIO_1, 2)
    await plic_write32(dut, REG_PRIO_2, 5)
    await plic_write32(dut, REG_PRIO_4, 7)
    await plic_write32(dut, REG_ENABLE_M, (1 << 1) | (1 << 2) | (1 << 4))

    dut.irq_in.value = 0b1011  # Sources 1 (p=2), 2 (p=5), 4 (p=7)
    await Timer(1, unit="ns")

    # Threshold 7 masks even max priority 7.
    await plic_write32(dut, REG_THRESH_M, 7)
    assert int(dut.irq_m_external.value) == 0
    assert await plic_read32(dut, REG_CLAIM_M) == 0

    # Threshold 6 allows only Source 4 (p=7 > 6).
    await plic_write32(dut, REG_THRESH_M, 6)
    assert int(dut.irq_m_external.value) == 1
    assert await plic_read32(dut, REG_CLAIM_M) == 4
    assert int(dut.irq_m_external.value) == 0
    assert await plic_read32(dut, REG_CLAIM_M) == 0

    # Threshold 5 still masks Source 2 (p=5 is NOT > 5).
    await plic_write32(dut, REG_THRESH_M, 5)
    assert int(dut.irq_m_external.value) == 0
    assert await plic_read32(dut, REG_CLAIM_M) == 0

    # Threshold 4 admits Source 2 (p=5 > 4), keeps Source 1 (p=2 <= 4) masked.
    await plic_write32(dut, REG_THRESH_M, 4)
    assert int(dut.irq_m_external.value) == 1
    assert await plic_read32(dut, REG_CLAIM_M) == 2
    assert int(dut.irq_m_external.value) == 0

    # Threshold 1 admits Source 1 (p=2 > 1).
    await plic_write32(dut, REG_THRESH_M, 1)
    assert int(dut.irq_m_external.value) == 1
    assert await plic_read32(dut, REG_CLAIM_M) == 1
    assert int(dut.irq_m_external.value) == 0


@cocotb.test()
async def context_isolation_cross_complete_rejection_and_shared_gateway(dut):
    await reset_dut(dut)

    await plic_write32(dut, REG_PRIO_1, 4)
    await plic_write32(dut, REG_PRIO_2, 4)
    await plic_write32(dut, REG_PRIO_3, 4)
    # Source 1 -> Context 0 only; Source 2 -> Context 1 only; Source 3 -> both.
    await plic_write32(dut, REG_ENABLE_M, (1 << 1) | (1 << 3))
    await plic_write32(dut, REG_ENABLE_S, (1 << 2) | (1 << 3))

    # Source 1 triggers M-mode only.
    dut.irq_in.value = 0b0001
    await Timer(1, unit="ns")
    assert int(dut.irq_m_external.value) == 1
    assert int(dut.irq_s_external.value) == 0
    assert await plic_read32(dut, REG_CLAIM_S) == 0
    assert await plic_read32(dut, REG_CLAIM_M) == 1
    assert int(dut.irq_m_external.value) == 0

    # Context 1 does NOT have Source 1 enabled, so COMPLETE(1) on Context 1 must be ignored.
    await plic_write32(dut, REG_CLAIM_S, 1)
    assert await plic_read32(dut, REG_PENDING) == 0
    assert int(dut.irq_m_external.value) == 0

    # Invalid/out-of-range complete IDs (0, 5, 0x101) on Context 0 are ignored.
    for bad_id in (0, 5, 0x101):
        await plic_write32(dut, REG_CLAIM_M, bad_id)
        assert await plic_read32(dut, REG_PENDING) == 0

    # Valid COMPLETE(1) on Context 0 re-arms Source 1 (irq_in[0] still high -> re-asserts).
    await plic_write32(dut, REG_CLAIM_M, 1)
    assert await plic_read32(dut, REG_PENDING) == (1 << 1)
    assert int(dut.irq_m_external.value) == 1

    # Lower Source 1, raise Source 2 -> triggers S-mode only.
    dut.irq_in.value = 0b0010
    await Timer(1, unit="ns")
    assert int(dut.irq_m_external.value) == 0
    assert int(dut.irq_s_external.value) == 1
    assert await plic_read32(dut, REG_CLAIM_M) == 0
    assert await plic_read32(dut, REG_CLAIM_S) == 2
    assert int(dut.irq_s_external.value) == 0
    dut.irq_in.value = 0
    await plic_write32(dut, REG_CLAIM_S, 2)

    # Source 3 enabled in BOTH contexts: claiming in S-mode suppresses M-mode too.
    dut.irq_in.value = 0b0100
    await Timer(1, unit="ns")
    assert int(dut.irq_m_external.value) == 1
    assert int(dut.irq_s_external.value) == 1
    assert await plic_read32(dut, REG_CLAIM_S) == 3
    assert int(dut.irq_m_external.value) == 0
    assert int(dut.irq_s_external.value) == 0
    assert await plic_read32(dut, REG_CLAIM_M) == 0


@cocotb.test()
async def level_triggered_claim_complete_reassertion(dut):
    await reset_dut(dut)

    await plic_write32(dut, REG_PRIO_2, 3)
    await plic_write32(dut, REG_ENABLE_S, 1 << 2)
    await plic_write32(dut, REG_THRESH_S, 0)

    # Spurious/brief level before claim drops cleanly without locking up.
    dut.irq_in.value = 0b0010
    await Timer(1, unit="ns")
    assert int(dut.irq_s_external.value) == 1
    assert await plic_read32(dut, REG_PENDING) == (1 << 2)
    dut.irq_in.value = 0b0000
    await Timer(1, unit="ns")
    assert int(dut.irq_s_external.value) == 0
    assert await plic_read32(dut, REG_PENDING) == 0

    # Sustained level-triggered IRQ: claim suppresses pending & IRQ even while high.
    dut.irq_in.value = 0b0010
    await Timer(1, unit="ns")
    assert int(dut.irq_s_external.value) == 1
    assert await plic_read32(dut, REG_CLAIM_S) == 2
    assert int(dut.irq_s_external.value) == 0
    assert await plic_read32(dut, REG_PENDING) == 0
    assert await plic_read32(dut, REG_CLAIM_S) == 0

    # Complete while irq_in[1] is STILL high -> immediate re-assertion!
    await plic_write32(dut, REG_CLAIM_S, 2)
    assert await plic_read32(dut, REG_PENDING) == (1 << 2)
    assert int(dut.irq_s_external.value) == 1

    # Second service cycle: ISR clears device level before COMPLETE -> stays quiet.
    assert await plic_read32(dut, REG_CLAIM_S) == 2
    assert int(dut.irq_s_external.value) == 0
    dut.irq_in.value = 0b0000
    await plic_write32(dut, REG_CLAIM_S, 2)
    assert await plic_read32(dut, REG_PENDING) == 0
    assert int(dut.irq_s_external.value) == 0


@cocotb.test()
async def soft_rst_synchronously_clears_all_state(dut):
    await reset_dut(dut)

    await plic_write32(dut, REG_PRIO_1, 6)
    await plic_write32(dut, REG_PRIO_2, 5)
    await plic_write32(dut, REG_ENABLE_M, (1 << 1) | (1 << 2))
    await plic_write32(dut, REG_ENABLE_S, (1 << 1) | (1 << 2))
    await plic_write32(dut, REG_THRESH_M, 1)
    await plic_write32(dut, REG_THRESH_S, 2)

    dut.irq_in.value = 0b0011  # Sources 1 and 2 asserted.
    await Timer(1, unit="ns")
    assert int(dut.irq_m_external.value) == 1
    assert int(dut.irq_s_external.value) == 1

    # Claim Source 1 so claimed[0] == 1 while Source 2 remains pending & driving IRQs.
    assert await plic_read32(dut, REG_CLAIM_M) == 1
    assert await plic_read32(dut, REG_PENDING) == (1 << 2)
    assert int(dut.irq_m_external.value) == 1
    assert int(dut.irq_s_external.value) == 1

    # Assert soft_rst: stalls bus commands, suppresses readdatavalid, deasserts IRQs.
    dut.soft_rst.value = 1
    dut.s_address.value = REG_PRIO_3 & ~0x7
    dut.s_write.value = 1
    dut.s_read.value = 0
    dut.s_writedata.value = 7 << 32
    dut.s_byteenable.value = 0xF0
    await Timer(1, unit="ns")
    assert int(dut.s_waitrequest.value) == 1
    assert int(dut.s_readdatavalid.value) == 0
    assert int(dut.irq_m_external.value) == 0
    assert int(dut.irq_s_external.value) == 0

    await step(dut, 1)
    dut.s_write.value = 0
    dut.s_byteenable.value = 0
    dut.soft_rst.value = 0
    await Timer(1, unit="ns")
    assert int(dut.s_waitrequest.value) == 0

    # All priorities, enables, thresholds cleared to 0; claimed cleared so
    # PENDING immediately reflects live irq_in (0b0011 -> bits [2:1] = 0x6).
    for off in (REG_PRIO_1, REG_PRIO_2, REG_PRIO_3, REG_PRIO_4, REG_ENABLE_M, REG_ENABLE_S, REG_THRESH_M, REG_THRESH_S):
        assert await plic_read32(dut, off) == 0
    assert await plic_read32(dut, REG_PENDING) == 0b00110
    assert int(dut.irq_m_external.value) == 0
    assert int(dut.irq_s_external.value) == 0
