"""Standalone Cocotb bench for the Spade PMP matcher (`ingrid_spade_pmp_dut`).

Covers OFF/TOR/NA4/NAPOT matching, lowest-entry-wins priority, R/W/X
permission checks, M-mode bypass vs locked-entry enforcement, reserved
R=0/W=1 handling, full multi-byte span checks across 4-byte PMP boundaries,
and a randomized cross-check against the independent Python reference model.
"""

from __future__ import annotations

import random

import cocotb
from cocotb.triggers import Timer

from sim.ref.reference import MASK64, pmp_access_allowed

OFF = 0
TOR = 1
NA4 = 2
NAPOT = 3
ACCESS_FETCH = 0
ACCESS_LOAD = 1
ACCESS_STORE = 2
ACCESS_NAMES = ("fetch", "load", "store")


def pmp_byte(
    mode: int = OFF,
    *,
    r: int = 0,
    w: int = 0,
    x: int = 0,
    lock: int = 0,
) -> int:
    return (
        ((mode & 3) << 3)
        | ((x & 1) << 2)
        | ((w & 1) << 1)
        | (r & 1)
        | ((lock & 1) << 7)
    )


def pack_cfg(entries: dict[int, int]) -> int:
    cfg = 0
    for index, byte in entries.items():
        cfg |= (byte & 0xFF) << (8 * index)
    return cfg & MASK64


def encode_addr(pmpaddr: int) -> int:
    return pmpaddr & 0x3FFFFFFF


class PmpBench:
    def __init__(self, dut):
        self.dut = dut

    def drive(
        self,
        cfg0: int = 0,
        addrs: list[int] | None = None,
        addr: int = 0,
        size: int = 4,
        is_m_mode: int = 0,
        access: int = ACCESS_LOAD,
    ) -> None:
        d = self.dut
        d.cfg0.value = cfg0 & MASK64
        values = list(addrs or [0] * 8)
        assert len(values) == 8
        for i, value in enumerate(values):
            getattr(d, f"pmpaddr{i}").value = value & MASK64
        d.addr.value = addr & MASK64
        d.access_size.value = size & 0xF
        d.is_m_mode.value = int(bool(is_m_mode))
        d.access_kind.value = access & 0x3

    async def query(
        self,
        cfg0: int = 0,
        addrs: list[int] | None = None,
        *,
        addr: int = 0,
        size: int = 4,
        is_m_mode: bool = False,
        access: int = ACCESS_LOAD,
    ) -> bool:
        self.drive(cfg0, addrs, addr, size, int(is_m_mode), access)
        await Timer(1, unit="ns")
        result = bool(int(self.dut.allowed.value))
        expected = pmp_access_allowed(
            cfg0 & MASK64,
            tuple((a & MASK64) for a in (addrs or [0] * 8)),
            addr & MASK64,
            size,
            is_m_mode,
            ACCESS_NAMES[access],
        )
        assert result == expected, (
            f"matcher mismatch: cfg0={cfg0:#x} addrs={addrs} addr={addr:#x} "
            f"size={size} M={is_m_mode} access={ACCESS_NAMES[access]} "
            f"dut={result} ref={expected}"
        )
        return result


@cocotb.test()
async def off_and_default_privilege_policy(dut):
    bench = PmpBench(dut)
    # All entries OFF: no match allows M-mode and denies U-mode.
    for access in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
        assert await bench.query(addr=0x1000, size=4, is_m_mode=True, access=access)
        assert not await bench.query(addr=0x1000, size=1, is_m_mode=False, access=access)


@cocotb.test()
async def na4_permissions_and_reserved_r0w1(dut):
    bench = PmpBench(dut)
    addrs = [encode_addr(0x1000 >> 2), 0, 0, 0, 0, 0, 0, 0]
    # NA4 [0x1000, 0x1004).
    for r, w, x in (
        (0, 0, 0),
        (1, 0, 0),
        (0, 1, 0),  # reserved R=0,W=1: W forced to 0
        (1, 1, 0),
        (0, 0, 1),
        (1, 1, 1),
    ):
        cfg0 = pack_cfg({0: pmp_byte(NA4, r=r, w=w, x=x)})
        for access, expected in (
            (ACCESS_FETCH, bool(x)),
            (ACCESS_LOAD, bool(r)),
            (ACCESS_STORE, bool(w and r)),
        ):
            # U-mode enforces permissions.
            assert await bench.query(
                cfg0, addrs, addr=0x1000, size=4, is_m_mode=False, access=access
            ) == expected
            # M-mode bypasses unlocked entry permissions.
            assert await bench.query(
                cfg0, addrs, addr=0x1000, size=4, is_m_mode=True, access=access
            )
    # Out of the NA4 region: U denied, M allowed.
    cfg0 = pack_cfg({0: pmp_byte(NA4, r=1, w=1, x=1)})
    for addr in (0x0FFC, 0x1004, 0x1008):
        assert not await bench.query(
            cfg0, addrs, addr=addr, size=4, is_m_mode=False, access=ACCESS_LOAD
        )
        assert await bench.query(
            cfg0, addrs, addr=addr, size=4, is_m_mode=True, access=ACCESS_LOAD
        )


@cocotb.test()
async def tor_boundaries_and_entry_zero_lower_bound(dut):
    bench = PmpBench(dut)
    # Entry 0 TOR covers [0, pmpaddr0<<2) = [0, 0x1000); entry 1 TOR covers
    # [pmpaddr0<<2, pmpaddr1<<2) = [0x1000, 0x2000).
    addrs = [
        encode_addr(0x1000 >> 2),
        encode_addr(0x2000 >> 2),
        0, 0, 0, 0, 0, 0,
    ]
    cfg0 = pack_cfg({
        0: pmp_byte(TOR, r=1, x=1),
        1: pmp_byte(TOR, r=0, w=0, x=0),
    })
    # Entry 0 (lowest wins) allows load/fetch in [0, 0x1000) in U-mode.
    assert await bench.query(
        cfg0, addrs, addr=0x0, size=4, is_m_mode=False, access=ACCESS_LOAD
    )
    assert await bench.query(
        cfg0, addrs, addr=0x0FFC, size=4, is_m_mode=False, access=ACCESS_FETCH
    )
    # Entry 1 denies [0x1000, 0x2000).
    for access in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
        assert not await bench.query(
            cfg0, addrs, addr=0x1000, size=4, is_m_mode=False, access=access
        )
    # No match at >= 0x2000: U denied, M allowed.
    assert not await bench.query(
        cfg0, addrs, addr=0x2000, size=4, is_m_mode=False, access=ACCESS_LOAD
    )
    assert await bench.query(
        cfg0, addrs, addr=0x2000, size=4, is_m_mode=True, access=ACCESS_LOAD
    )
    # Inverted upper <= lower TOR range never matches.
    bad_addrs = [encode_addr(0x2000 >> 2), encode_addr(0x1000 >> 2), 0, 0, 0, 0, 0, 0]
    bad_cfg = pack_cfg({0: pmp_byte(OFF), 1: pmp_byte(TOR, r=1, w=1, x=1)})
    assert not await bench.query(
        bad_cfg, bad_addrs, addr=0x1800, size=4, is_m_mode=False, access=ACCESS_LOAD
    )


@cocotb.test()
async def napot_sizes_and_priority(dut):
    bench = PmpBench(dut)
    # NAPOT 8-byte at 0x1000: pmpaddr = 0x400 (0 trailing ones -> 2^3 bytes).
    addrs_8 = [encode_addr(0x1000 >> 2), 0, 0, 0, 0, 0, 0, 0]
    cfg_allow = pack_cfg({0: pmp_byte(NAPOT, r=1, w=1, x=1)})
    for addr in (0x1000, 0x1004):
        assert await bench.query(
            cfg_allow, addrs_8, addr=addr, size=4, is_m_mode=False, access=ACCESS_STORE
        )
    for addr in (0x0FFC, 0x1008):
        assert not await bench.query(
            cfg_allow, addrs_8, addr=addr, size=4, is_m_mode=False, access=ACCESS_STORE
        )
    # NAPOT 16-byte at 0x1000: pmpaddr = 0x401 (one trailing one -> 2^4).
    addrs_16 = [encode_addr(0x401), 0, 0, 0, 0, 0, 0, 0]
    for addr in (0x1000, 0x1008, 0x100C):
        assert await bench.query(
            cfg_allow, addrs_16, addr=addr, size=4, is_m_mode=False, access=ACCESS_LOAD
        )
    assert not await bench.query(
        cfg_allow, addrs_16, addr=0x1010, size=4, is_m_mode=False, access=ACCESS_LOAD
    )
    # NAPOT 64 KiB at 0x10000: pmpaddr = 0x4000 | ((0x10000>>3)-1) = 0x5FFF.
    addrs_64k = [encode_addr(0x5FFF), 0, 0, 0, 0, 0, 0, 0]
    for addr in (0x10000, 0x1FFFC):
        assert await bench.query(
            cfg_allow, addrs_64k, addr=addr, size=4, is_m_mode=False, access=ACCESS_LOAD
        )
    for addr in (0x0FFFC, 0x20000):
        assert not await bench.query(
            cfg_allow, addrs_64k, addr=addr, size=4, is_m_mode=False, access=ACCESS_LOAD
        )
    # All-ones 30-bit pmpaddr covers the whole 32-bit physical space.
    addrs_all = [0x3FFFFFFF, 0, 0, 0, 0, 0, 0, 0]
    for addr in (0, 0x1000, 0xFFFFFFFC):
        assert await bench.query(
            cfg_allow, addrs_all, addr=addr, size=4, is_m_mode=False, access=ACCESS_LOAD
        )
    # Lowest-numbered matching entry wins, both deny-over-allow and allow-over-deny.
    addrs_prio = [
        encode_addr(0x1000 >> 2),  # entry 0 NA4 [0x1000, 0x1004)
        encode_addr(0x401),        # entry 1 NAPOT 16 bytes [0x1000, 0x1010)
        0, 0, 0, 0, 0, 0,
    ]
    deny_low = pack_cfg({
        0: pmp_byte(NA4, r=0, w=0, x=0),
        1: pmp_byte(NAPOT, r=1, w=1, x=1),
    })
    assert not await bench.query(
        deny_low, addrs_prio, addr=0x1000, size=4, is_m_mode=False, access=ACCESS_LOAD
    )
    assert await bench.query(
        deny_low, addrs_prio, addr=0x1004, size=4, is_m_mode=False, access=ACCESS_LOAD
    )
    allow_low = pack_cfg({
        0: pmp_byte(NA4, r=1, w=1, x=1),
        1: pmp_byte(NAPOT, r=0, w=0, x=0),
    })
    assert await bench.query(
        allow_low, addrs_prio, addr=0x1000, size=4, is_m_mode=False, access=ACCESS_LOAD
    )
    assert not await bench.query(
        allow_low, addrs_prio, addr=0x1004, size=4, is_m_mode=False, access=ACCESS_LOAD
    )


@cocotb.test()
async def locked_entries_enforce_m_mode(dut):
    bench = PmpBench(dut)
    addrs = [encode_addr(0x1000 >> 2), 0, 0, 0, 0, 0, 0, 0]
    # Locked NAPOT region [0x1000,0x1008) with R=1,W=0,X=0.
    cfg_locked = pack_cfg({0: pmp_byte(NAPOT, r=1, w=0, x=0, lock=1)})
    assert await bench.query(
        cfg_locked, addrs, addr=0x1000, size=4, is_m_mode=True, access=ACCESS_LOAD
    )
    assert not await bench.query(
        cfg_locked, addrs, addr=0x1000, size=4, is_m_mode=True, access=ACCESS_STORE
    )
    assert not await bench.query(
        cfg_locked, addrs, addr=0x1000, size=4, is_m_mode=True, access=ACCESS_FETCH
    )
    assert not await bench.query(
        cfg_locked, addrs, addr=0x1000, size=4, is_m_mode=False, access=ACCESS_STORE
    )
    # Unlocked region of the same shape is bypassed in M-mode.
    cfg_unlocked = pack_cfg({0: pmp_byte(NAPOT, r=1, w=0, x=0, lock=0)})
    assert await bench.query(
        cfg_unlocked, addrs, addr=0x1000, size=4, is_m_mode=True, access=ACCESS_STORE
    )
    assert not await bench.query(
        cfg_unlocked, addrs, addr=0x1000, size=4, is_m_mode=False, access=ACCESS_STORE
    )


@cocotb.test()
async def multi_byte_span_straddles_pmp_boundaries(dut):
    bench = PmpBench(dut)
    # Two adjacent 4-byte TOR entries: entry 0 [0x1000,0x1004), entry 1
    # [0x1004,0x1008). The lower bound of entry 1 reuses pmpaddr0 via a third
    # TOR entry? Use entry 0 OFF at pmpaddr0=0x1000>>2 as lower bound for
    # entry 1 TOR [0x1000,0x1004), and entry 2 TOR [0x1004,0x1008).
    addrs = [
        encode_addr(0x1000 >> 2),
        encode_addr(0x1004 >> 2),
        encode_addr(0x1008 >> 2),
        0, 0, 0, 0, 0,
    ]
    both_allow = pack_cfg({
        0: pmp_byte(OFF),
        1: pmp_byte(TOR, r=1, w=1, x=1),
        2: pmp_byte(TOR, r=1, w=1, x=1),
    })
    for access in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
        assert await bench.query(
            both_allow, addrs, addr=0x1000, size=8, is_m_mode=False, access=access
        )
        assert await bench.query(
            both_allow, addrs, addr=0x1004, size=4, is_m_mode=False, access=access
        )
        assert await bench.query(
            both_allow, addrs, addr=0x1000, size=4, is_m_mode=False, access=access
        )
    # Second granule denies load/fetch/store: an 8-byte access starting at
    # 0x1000 must fault even though its first 4 bytes are allowed.
    second_deny = pack_cfg({
        0: pmp_byte(OFF),
        1: pmp_byte(TOR, r=1, w=1, x=1),
        2: pmp_byte(TOR, r=0, w=0, x=0),
    })
    assert await bench.query(
        second_deny, addrs, addr=0x1000, size=4, is_m_mode=False, access=ACCESS_LOAD
    )
    for access in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
        assert not await bench.query(
            second_deny, addrs, addr=0x1000, size=8, is_m_mode=False, access=access
        )
    # Misaligned 8-byte span crossing three granules: deny the middle granule
    # [0x1004,0x1008) but allow the first and last so the full-span check is
    # exercised.
    addrs_three = [
        encode_addr(0x1000 >> 2),
        encode_addr(0x1004 >> 2),
        encode_addr(0x1008 >> 2),
        encode_addr(0x100C >> 2),
        0, 0, 0, 0,
    ]
    cfg_mid_deny = pack_cfg({
        0: pmp_byte(OFF),
        1: pmp_byte(TOR, r=1, w=1, x=1),   # [0x1000,0x1004)
        2: pmp_byte(TOR, r=0, w=0, x=0),   # [0x1004,0x1008) middle deny
        3: pmp_byte(TOR, r=1, w=1, x=1),   # [0x1008,0x100C)
    })
    assert await bench.query(
        cfg_mid_deny, addrs_three, addr=0x1001, size=8, is_m_mode=False, access=ACCESS_LOAD
    ) is False
    assert await bench.query(
        cfg_mid_deny, addrs_three, addr=0x1000, size=4, is_m_mode=False, access=ACCESS_LOAD
    )
    assert await bench.query(
        cfg_mid_deny, addrs_three, addr=0x1008, size=4, is_m_mode=False, access=ACCESS_LOAD
    )


@cocotb.test()
async def randomized_matcher_cross_check(dut):
    bench = PmpBench(dut)
    rng = random.Random(0x504D50)
    for _ in range(400):
        cfg0 = 0
        addrs = []
        for i in range(8):
            mode = rng.randrange(4)
            cfg0 |= pmp_byte(
                mode,
                r=rng.randrange(2),
                w=rng.randrange(2),
                x=rng.randrange(2),
                lock=rng.randrange(2),
            ) << (8 * i)
            addrs.append(
                rng.getrandbits(30) if rng.random() < 0.7 else rng.choice(
                    (0x100, 0x400, 0x401, 0x402, 0x7FF, 0x3FFFFFFF)
                )
            )
        addr = rng.choice(
            (
                rng.randrange(0, 0x4000, 4),
                rng.getrandbits(32),
                rng.getrandbits(31) & ~3,
            )
        )
        size = rng.choice((1, 2, 4, 8))
        is_m = bool(rng.randrange(2))
        access = rng.randrange(3)
        await bench.query(
            cfg0, addrs, addr=addr, size=size, is_m_mode=is_m, access=access
        )
