"""Host-side tests for the split BRAM + DDR3 platform map and its rendered views.

These tests pin the declarative PlatformMapConfig contract: split BRAM/DDR3
validation, strict core<->HPS DDR address translation, pairwise overlap
rejection across core and HPS lightweight windows, ingrid_cache_ctrl and
4-bit ingrid_bringup definitions, rendered C/ld/Rust/Zig/SystemVerilog/JSON/
Markdown views, Intel HEX conversion, and QSys/IP wiring checks.
"""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath

import pytest

from pybuild.config.platform_map import (
    BringupBitfield,
    BringupEnum,
    BringupField,
    BringupRegister,
    CacheCtrlBitfield,
    CacheCtrlField,
    CacheCtrlRegister,
    ClintBitfield,
    ClintRegister,
    MboxRegister,
    PlatformMapConfig,
    ReasonCode,
    Region,
    UartBitfield,
    UartRegister,
)
from pybuild.config.project import load_project
from sw.tools.bin2hex import render_intel_hex, render_readmemh

REPO_ROOT = Path(__file__).resolve().parents[1]


def _base_config(**overrides) -> dict:
    cfg = dict(
        bram=Region("bram", 0x00000, 0x8000),
        bram_hps_page=0x20000,
        boot=Region("boot", 0x00000, 0x4000),
        reserved=Region("reserved", 0x4000, 0x4000),
        ddr_core=Region("ddr", 0x80000000, 0x04000000),
        ddr_hps_phys_base=0x30000000,
        payload=Region("payload", 0x80000000, 0x04000000),
        handoff=Region("handoff", 0x4000, 0x40),
        result=Region("result", 0x4040, 0x40),
        ipc=Region("ipc", 0x5000, 0x3000),
        mailbox_core_base=0x20000,
        mailbox_core_span=0x100,
        mailbox_hps_page=0x8000,
        mailbox_hps_span=0x1000,
        mailbox_hps_window_base=0xFF200000,
        mailbox_regs=(MboxRegister("ID", 0x00),),
        mailbox_version=1,
        mailbox_id=0x1234,
        handoff_magic=0x100000000,
        result_magic=0x100000001,
        reasons=(ReasonCode("NONE", 0),),
        core_clock_hz=50_000_000,
        uart_core_base=0x20100,
        uart_core_span=0x100,
        uart_regs=(UartRegister("DATA", 0x00), UartRegister("STATUS", 0x08, "ro")),
        uart_bitfields=(UartBitfield("STATUS", "RX_READY", 0),),
        clint_core_base=0x20200,
        clint_core_span=0x100,
        clint_regs=(
            ClintRegister("MSIP", 0x00, "rw"),
            ClintRegister("MTIME", 0x08, "rw"),
            ClintRegister("MTIMECMP", 0x10, "rw"),
        ),
        clint_bitfields=(ClintBitfield("MSIP", "PENDING", 0),),
    )
    cfg.update(overrides)
    return cfg


class TestPlatformMapValidation:
    def test_base_config_is_valid(self) -> None:
        pm = PlatformMapConfig(**_base_config())
        assert pm.ram == pm.bram
        assert pm.bram_hps_phys_base == 0xFF22_0000
        assert pm.bram_hps_phys_end == 0xFF22_8000
        assert pm.ddr_size == 0x0400_0000
        assert pm.ddr_window_log2 == 26
        assert pm.ddr_hps_phys_end == 0x3400_0000
        assert pm.ddr_f2sdram_word_base == 0x0180_0000
        assert pm.ddr_f2sdram_word_prefix == 0x0C
        assert pm.cache_ctrl_caps == 0x1A00_0000_050E_0001
        assert pm.barrier_addr_cache_ctrl == 0x0002_0300

    def test_bram_regions_must_be_contiguous_and_cover_bram(self) -> None:
        # Non-power-of-two BRAM size or misaligned base.
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    bram=Region("bram", 0x00000, 0x6000),
                    reserved=Region("reserved", 0x4000, 0x2000),
                    ipc=Region("ipc", 0x5000, 0x1000),
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(bram=Region("bram", 0x4, 0x8000)))
        # Boot must start at BRAM base; reserved must follow boot and end at BRAM end.
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(boot=Region("boot", 0x8, 0x3FF8)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(reserved=Region("reserved", 0x5000, 0x3000)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(reserved=Region("reserved", 0x4000, 0x4008)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(reserved=Region("reserved", 0x4000, 0x3FF8)))

    def test_ddr_window_alignment_bounds_and_payload_containment(self) -> None:
        # DDR size must be a power of two and at least one cache line.
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    ddr_core=Region("ddr", 0x80000000, 0x03000000),
                    payload=Region("payload", 0x80000000, 0x03000000),
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    ddr_core=Region("ddr", 0x80000000, 0x10),
                    payload=Region("payload", 0x80000000, 0x10),
                )
            )
        # Both core alias and HPS physical carveout must be naturally aligned.
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    ddr_core=Region("ddr", 0x82000000, 0x04000000),
                    payload=Region("payload", 0x82000000, 0x04000000),
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(ddr_hps_phys_base=0x32000000))
        # Must stay inside 32-bit physical space.
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    ddr_core=Region("ddr", 0xFC000000, 0x08000000),
                    payload=Region("payload", 0xFC000000, 0x04000000),
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    ddr_core=Region("ddr", 0x80000000, 0x08000000),
                    ddr_hps_phys_base=0xFC000000,
                    payload=Region("payload", 0x80000000, 0x04000000),
                )
            )
        # Payload must lie inside DDR (reject legacy BRAM payload and overflow).
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(payload=Region("payload", 0x8000, 0x18000)))
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(payload=Region("payload", 0x80000000, 0x04000008))
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(payload=Region("payload", 0x80000004, 0x1000)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(payload=Region("payload", 0x80000000, 0)))
        # DDR must not overlap BRAM.
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    ddr_core=Region("ddr", 0x00000000, 0x04000000),
                    payload=Region("payload", 0x00000000, 0x04000000),
                )
            )

    def test_ddr_translation_helpers(self) -> None:
        pm = PlatformMapConfig(**_base_config())
        assert pm.core_to_hps_ddr(0x8000_0000) == 0x3000_0000
        assert pm.core_to_hps_ddr(0x8123_4560, 0x100) == 0x3123_4560
        assert pm.core_to_hps_ddr(0x83FF_FFFF, 1) == 0x33FF_FFFF
        assert pm.core_to_hps_ddr(0x8000_0000, 0x0400_0000) == 0x3000_0000
        assert pm.core_to_hps_ddr(0x8000_0000, 0) == 0x3000_0000
        assert pm.core_to_hps_ddr(0x8400_0000, 0) == 0x3400_0000

        assert pm.hps_to_core_ddr(0x3000_0000) == 0x8000_0000
        assert pm.hps_to_core_ddr(0x3123_4560, 0x100) == 0x8123_4560
        assert pm.hps_to_core_ddr(0x33FF_FFFF, 1) == 0x83FF_FFFF
        assert pm.hps_to_core_ddr(0x3000_0000, 0x0400_0000) == 0x8000_0000
        assert pm.hps_to_core_ddr(0x3000_0000, 0) == 0x8000_0000
        assert pm.hps_to_core_ddr(0x3400_0000, 0) == 0x8400_0000

        # Out-of-window, crossing-end, negative-length, and sign-extended addresses fail.
        for bad_addr, bad_len in (
            (0x0000_0000, 1),
            (0x7FFF_FFFF, 1),
            (0x8400_0000, 1),
            (0x83FF_FF00, 0x101),
            (0x8400_0001, 0),
            (0x8000_0000, -1),
            (0xFFFF_FFFF_8000_0000, 1),
        ):
            with pytest.raises(ValueError):
                pm.core_to_hps_ddr(bad_addr, bad_len)

        for bad_phys, bad_len in (
            (0x2FFF_FFFF, 1),
            (0x3400_0000, 1),
            (0x33FF_FF00, 0x101),
            (0x3400_0001, 0),
            (0x3000_0000, -1),
        ):
            with pytest.raises(ValueError):
                pm.hps_to_core_ddr(bad_phys, bad_len)

    def test_handoff_and_result_must_not_overlap(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(result=Region("result", 0x4020, 0x40)))

    def test_ipc_must_lie_in_reserved_and_not_overlap_result(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(ipc=Region("ipc", 0x4060, 0x1000)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(ipc=Region("ipc", 0x7000, 0x2000)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(ipc=Region("ipc", 0x5004, 0x1000)))

    def test_m2s_events_region_geometry_and_overlap_validation(self) -> None:
        pm = PlatformMapConfig(**_base_config())
        assert pm.m2s_events == Region("m2s_events", 0x4800, 0x800)
        assert pm.m2s_events_slots_offset == 0x80
        assert pm.m2s_usb_tx_buf_offset == 0x480
        assert pm.m2s_usb_tx_buf_base == 0x4C80
        assert pm.m2s_usb_tx_buf_size == 896
        assert pm.mailbox_cmd_event == 3
        assert pm.boot_flag_smode == 1

        # Overlapping IPC or result or outside reserved must fail.
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(m2s_events=Region("m2s_events", 0x4040, 0x800)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(m2s_events=Region("m2s_events", 0x4900, 0x800)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(m2s_events=Region("m2s_events", 0x3800, 0x800)))
        # Too small to hold header + 16*64 slots + at least 64 B USB_TX_BUF.
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(m2s_events=Region("m2s_events", 0x4800, 0x480)))
        # Non-power-of-two slot count rejected.
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(m2s_events_slot_count=12))

    def test_core_mmio_windows_must_not_overlap_bram_ddr_or_each_other(self) -> None:
        # Mailbox vs BRAM / DDR.
        for bad_base in (0x4000, 0x80000000):
            with pytest.raises(ValueError):
                PlatformMapConfig(**_base_config(mailbox_core_base=bad_base))
        # UART vs BRAM / DDR / mailbox.
        for bad_base in (0x4000, 0x80000000, 0x20080):
            with pytest.raises(ValueError):
                PlatformMapConfig(**_base_config(uart_core_base=bad_base))
        # CLINT vs BRAM / DDR / mailbox / UART.
        for bad_base in (0x4000, 0x80000000, 0x20080, 0x20180):
            with pytest.raises(ValueError):
                PlatformMapConfig(**_base_config(clint_core_base=bad_base))
        # cache_ctrl vs BRAM / DDR / mailbox / UART / CLINT.
        for bad_base in (0x4000, 0x80000000, 0x20080, 0x20180, 0x20280):
            with pytest.raises(ValueError):
                PlatformMapConfig(**_base_config(cache_ctrl_core_base=bad_base))

    def test_hps_lw_windows_must_be_aligned_bounded_and_non_overlapping(self) -> None:
        # BRAM LW page alignment, bounds, and overlap with bringup/mailbox/cache_ctrl.
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(bram_hps_page=0x20010))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(bram_hps_page=0xFC000))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(bram_hps_page=0x8000))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(bram_hps_page=0x4000))
        # Mailbox HPS page alignment and overlap with cache_ctrl / BRAM.
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(mailbox_hps_page=0x810))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(mailbox_hps_page=0x9000))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(mailbox_hps_page=0x20000))
        # cache_ctrl HPS page alignment, span, bounds, and overlap.
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_hps_page=0x9010))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_hps_span=0))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_hps_span=0x2000))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_hps_page=0x100000))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_hps_page=0x7000))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_hps_page=0x8000))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_hps_page=0x20000))

    def test_register_offsets_must_fit_the_core_span(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(mailbox_regs=(MboxRegister("ID", 0x100),))
            )

    def test_reason_codes_are_unique_and_byte_sized(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(reasons=(ReasonCode("NONE", 0), ReasonCode("DUP", 0)))
            )

    def test_uart_registers_and_bitfields_are_validated(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(uart_core_base=0x20101))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(uart_core_span=0x30))
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(uart_regs=(UartRegister("DATA", 0x04),))
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(uart_regs=(UartRegister("DATA", 0x00, "exec"),))
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    uart_bitfields=(UartBitfield("NOPE", "READY", 0),)
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    uart_bitfields=(UartBitfield("STATUS", "RX_READY", 64),)
                )
            )

    def test_clint_view_and_registers_are_validated(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(clint_core_base=0x20201))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(clint_core_span=0x30))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(core_clock_hz=0))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(uart_target_baud=0))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(uart_oversample=0))
        # Baud error exceeds 3% tolerance at 2 MHz / 115200 baud (divisor 1 -> 125000 baud, 8.5% error).
        with pytest.raises(ValueError, match="exceeds tolerance"):
            PlatformMapConfig(**_base_config(core_clock_hz=2_000_000))
        # Verify derived clock/divisor values at both 40 MHz and 50 MHz.
        pm40 = PlatformMapConfig(**_base_config(core_clock_hz=40_000_000))
        assert pm40.clint_tick_hz == 40_000_000
        assert pm40.core_pll_mhz_str == "40.0"
        assert pm40.uart_baud_divisor == 22
        pm50 = PlatformMapConfig(**_base_config(core_clock_hz=50_000_000))
        assert pm50.clint_tick_hz == 50_000_000
        assert pm50.core_pll_mhz_str == "50.0"
        assert pm50.uart_baud_divisor == 27
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(clint_regs=(ClintRegister("MSIP", 0x04),))
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(clint_regs=(ClintRegister("MSIP", 0x00, "exec"),))
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    clint_bitfields=(ClintBitfield("NOPE", "PENDING", 0),)
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    clint_bitfields=(ClintBitfield("MSIP", "PENDING", 64),)
                )
            )

    def test_cache_ctrl_registers_bitfields_fields_and_honesty_are_validated(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_core_base=0x20301))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_core_span=0x30))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_version=0))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_id=0x1234))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_line_log2=2))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_line_log2=13))
        # Bypass honesty: has_cache_storage=False forbids claiming size/ways/writeback.
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_size_kib=16))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_ways=2))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(cache_ctrl_has_writeback=True))
        # Real future cache storage is accepted and reflected in CAPS.
        cached = PlatformMapConfig(
            **_base_config(
                cache_ctrl_has_cache_storage=True,
                cache_ctrl_has_writeback=True,
                cache_ctrl_size_kib=16,
                cache_ctrl_ways=2,
            )
        )
        assert cached.cache_ctrl_caps == 0x1A02_0010_051F_0001
        # Register, bitfield, and field validation.
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(cache_ctrl_regs=(CacheCtrlRegister("ID", 0x04, "ro"),))
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(cache_ctrl_regs=(CacheCtrlRegister("ID", 0x100, "ro"),))
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(cache_ctrl_regs=(CacheCtrlRegister("ID", 0x00, "exec"),))
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    cache_ctrl_regs=(CacheCtrlRegister("CAPS", 0x08, "ro"),),
                    cache_ctrl_bitfields=(),
                    cache_ctrl_fields=(),
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    cache_ctrl_bitfields=(CacheCtrlBitfield("NOPE", "BUSY", 0),)
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    cache_ctrl_bitfields=(CacheCtrlBitfield("STATUS", "BUSY", 64),)
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    cache_ctrl_fields=(CacheCtrlField("NOPE", "VERSION", 0, 0xFFFF),)
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    cache_ctrl_fields=(CacheCtrlField("STATUS", "OVERFLOW", 60, 0xFF),)
                )
            )

    def test_mailbox_hps_irq_and_bringup_map_are_validated(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(mailbox_hps_f2h_irq0_slot=-1))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(mailbox_hps_f2h_irq0_slot=32))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(mailbox_hps_irq_trigger=99))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(bringup_hps_page=0x7002))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(bringup_hps_span=0x30))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(bringup_hps_page=0x8000))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(bringup_default_timeout_cycles=0))
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(bringup_regs=(BringupRegister("CONTROL", 0x02),))
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(bringup_regs=(BringupRegister("CONTROL", 0x40),))
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    bringup_regs=(BringupRegister("CONTROL", 0x00),),
                    bringup_bitfields=(BringupBitfield("NOPE", "CORE_RELEASE", 0),),
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    bringup_regs=(BringupRegister("CONTROL", 0x00),),
                    bringup_fields=(BringupField("CONTROL", "BAD", 30, 0x7),),
                )
            )
        # 4-bit DRAIN_STAGE accepts 0..15 and rejects 16; 3-bit FSM_STATE rejects 8.
        PlatformMapConfig(
            **_base_config(
                bringup_enums=(BringupEnum("DRAIN_STAGE", "MAX_VALID", 15),),
            )
        )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    bringup_enums=(BringupEnum("DRAIN_STAGE", "OOB", 16),),
                )
            )
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(
                    bringup_enums=(BringupEnum("FSM_STATE", "OOB", 8),),
                )
            )


@pytest.fixture(scope="module")
def project():
    return load_project(REPO_ROOT)


class TestRealProjectMap:
    def test_regions_are_ordered_and_8_byte_aligned(self, project) -> None:
        pm = project.platform_map
        # Split BRAM (32 KiB: boot + reserved).
        assert pm.bram == pm.ram == Region("bram", 0x0000_0000, 0x8000)
        assert pm.bram_hps_page == 0x20000
        assert pm.bram_hps_phys_base == 0xFF22_0000
        assert pm.bram_hps_phys_end == 0xFF22_8000
        assert pm.boot.base == pm.bram.base == 0
        assert pm.boot.end == pm.reserved.base == 0x4000
        assert pm.reserved.end == pm.bram.end == 0x8000
        assert pm.handoff == Region("handoff", 0x4000, 0x40)
        assert pm.result == Region("result", 0x4040, 0x40)
        assert pm.m2s_events == Region("m2s_events", 0x4800, 0x800)
        assert pm.m2s_usb_tx_buf_base == 0x4C80
        assert pm.m2s_usb_tx_buf_size == 896
        assert pm.ipc == Region("ipc", 0x5000, 0x3000)
        # Split DDR3 main memory (64 MiB core alias <-> HPS physical carveout).
        assert pm.ddr_core == Region("ddr", 0x8000_0000, 0x0400_0000)
        assert pm.payload == Region("payload", 0x8000_0000, 0x0400_0000)
        assert pm.ddr_hps_phys_base == 0x3000_0000
        assert pm.ddr_hps_phys_end == 0x3400_0000
        assert pm.ddr_window_log2 == 26
        assert pm.ddr_f2sdram_word_base == 0x0180_0000
        assert pm.ddr_f2sdram_word_prefix == 0x0C
        assert pm.core_to_hps_ddr(pm.payload.base, pm.payload.size) == 0x3000_0000
        assert pm.hps_to_core_ddr(0x3000_1230, 0x10) == 0x8000_1230
        for region in (
            pm.bram, pm.boot, pm.reserved, pm.handoff, pm.result, pm.ipc,
            pm.ddr_core, pm.payload,
        ):
            assert region.base % 8 == 0
            assert region.size % 8 == 0

    def test_mailbox_matches_the_staged_qsys_system(self, project) -> None:
        """The Qsys memory size and connection bases must equal the map."""
        pm = project.platform_map
        qsys = (REPO_ROOT / "platform/ghrd/soc_system.qsys").read_text()

        memory_size = re.search(
            r'<parameter name="memorySize" value="(\d+)" />', qsys
        )
        assert memory_size is not None, "onchip_memory2_0 memorySize not found"
        assert int(memory_size.group(1)) == pm.bram.size

        assert '<parameter name="initMemContent" value="true" />' in qsys
        assert (
            f'<parameter name="baseAddress" value="0x{pm.mailbox_core_base:08X}" />'
            in qsys
        )
        assert (
            f'<parameter name="baseAddress" value="0x{pm.mailbox_hps_page:08X}" />'
            in qsys
        )
        assert (
            f'<parameter name="baseAddress" value="0x{pm.uart_core_base:08X}" />'
            in qsys
        )
        assert 'kind="ingrid_uart"' in qsys
        assert '<module name="ingrid_uart"' in qsys or (
            '<module\n   name="ingrid_uart"' in qsys
        )
        assert (
            f'<parameter name="baseAddress" value="0x{pm.clint_core_base:08X}" />'
            in qsys
        )
        assert 'kind="ingrid_clint"' in qsys
        assert '<module name="ingrid_clint"' in qsys or (
            '<module\n   name="ingrid_clint"' in qsys
        )

    def test_mailbox_register_offsets_match_the_hw_contract(self, project) -> None:
        pm = project.platform_map
        expected = {
            "ID": 0x00, "CAPS": 0x08, "ENTRY_PC": 0x10, "IMG_BASE": 0x18,
            "IMG_LEN": 0x20, "REQ_META": 0x28, "DOORBELL": 0x30,
            "IRQ_STATUS": 0x38, "ACK": 0x40, "CORE_STATUS": 0x48,
            "DOORBELL_COUNT": 0x50, "HPS_NOTIFY": 0x58,
        }
        assert {r.name: r.offset for r in pm.mailbox_regs} == expected
        assert pm.mailbox_caps & (1 << 21) != 0
        assert pm.mailbox_hps_f2h_irq0_slot == 3
        assert pm.mailbox_hps_gic_spi == 43
        assert pm.mailbox_hps_gic_id == 75
        assert pm.mailbox_hps_irq_trigger == 4

    def test_cache_ctrl_register_and_field_map(self, project) -> None:
        pm = project.platform_map
        assert pm.cache_ctrl_core_base == 0x20300
        assert pm.cache_ctrl_core_span == 0x100
        assert pm.cache_ctrl_end == 0x20400
        assert pm.cache_ctrl_hps_page == 0x9000
        assert pm.cache_ctrl_hps_phys_base == 0xFF20_9000
        assert pm.cache_ctrl_hps_span == 0x1000
        assert pm.cache_ctrl_id == 0x494E4752_43414348
        assert pm.cache_ctrl_caps == 0x1A01_0010_050F_0001
        assert pm.cache_ctrl_line_log2 == 5
        assert pm.cache_ctrl_line_bytes == 32
        assert pm.cache_ctrl_has_cache_storage is True
        assert pm.cache_ctrl_size_kib == 16
        assert pm.cache_ctrl_ways == 1
        assert pm.cache_ctrl_has_writeback is False
        assert {r.name: (r.offset, r.access) for r in pm.cache_ctrl_regs} == {
            "ID": (0x00, "ro"),
            "CAPS": (0x08, "ro"),
            "CMD": (0x10, "wo"),
            "STATUS": (0x18, "ro"),
            "ERR_CLEAR": (0x20, "w1c"),
            "DDR_CORE_BASE": (0x28, "ro"),
            "DDR_SPAN": (0x30, "ro"),
            "DDR_HPS_PHYS_BASE": (0x38, "ro"),
        }
        bits = {(f.register, f.name): f.bit for f in pm.cache_ctrl_bitfields}
        assert bits == {
            ("CAPS", "HAS_CACHE_STORAGE"): 16,
            ("CAPS", "UNIFIED_I_D"): 17,
            ("CAPS", "HAS_DRAIN"): 18,
            ("CAPS", "HAS_INVAL_ALL"): 19,
            ("CAPS", "HAS_WRITEBACK"): 20,
            ("CMD", "DRAIN"): 0,
            ("CMD", "INVAL_ALL"): 1,
            ("CMD", "DRAIN_FORCE"): 2,
            ("STATUS", "BUSY"): 0,
            ("STATUS", "DRAIN_DONE"): 1,
            ("STATUS", "INVAL_DONE"): 2,
            ("STATUS", "DDR_DIRTY"): 3,
            ("STATUS", "ERR_OVERLAP"): 4,
            ("STATUS", "ERR_TIMEOUT"): 5,
            ("STATUS", "ERR_PROTOCOL"): 6,
            ("STATUS", "ERR_UNMAPPED"): 7,
            ("ERR_CLEAR", "ERR_OVERLAP"): 4,
            ("ERR_CLEAR", "ERR_TIMEOUT"): 5,
            ("ERR_CLEAR", "ERR_PROTOCOL"): 6,
            ("ERR_CLEAR", "ERR_UNMAPPED"): 7,
        }
        fields = {(f.register, f.name): (f.shift, f.mask) for f in pm.cache_ctrl_fields}
        assert fields == {
            ("CAPS", "VERSION"): (0, 0xFFFF),
            ("CAPS", "LINE_LOG2"): (24, 0xFF),
            ("CAPS", "SIZE_KIB"): (32, 0xFFFF),
            ("CAPS", "WAYS"): (48, 0xFF),
            ("CAPS", "DDR_WINDOW_LOG2"): (56, 0xFF),
            ("STATUS", "DIRTY_BANK_MASK"): (8, 0xFF),
            ("STATUS", "MAINT_EPOCH"): (32, 0xFFFF_FFFF),
        }

    def test_bringup_register_stage_and_barrier_map(self, project) -> None:
        pm = project.platform_map
        assert pm.bringup_hps_page == 0x7000
        assert pm.bringup_hps_phys_base == 0xFF207000
        assert pm.bringup_hps_span == 0x40
        assert pm.bringup_default_timeout_cycles == 5_000_000
        assert pm.barrier_addr_bram == 0x0000_0000
        assert pm.barrier_addr_mbox == 0x0002_0000
        assert pm.barrier_addr_uart == 0x0002_0108
        assert pm.barrier_addr_clint == 0x0002_0200
        assert pm.barrier_addr_cache_ctrl == 0x0002_0300
        assert {r.name: (r.offset, r.access) for r in pm.bringup_regs} == {
            "CONTROL": (0x00, "rw"),
            "STATUS": (0x04, "ro"),
            "HALT_REASON": (0x08, "ro"),
            "HALT_PC_LO": (0x0C, "ro"),
            "HALT_PC_HI": (0x10, "ro"),
            "RESTART_CTRL": (0x14, "wo"),
            "RESTART_STATUS": (0x18, "rw1c"),
            "RESTART_TIMEOUT": (0x1C, "rw"),
            "RESTART_EPOCH": (0x20, "ro"),
        }
        bits = {(f.register, f.name): f.bit for f in pm.bringup_bitfields}
        assert bits[("CONTROL", "CORE_RELEASE")] == 0
        assert bits[("STATUS", "RESTART_CAPABLE")] == 2
        assert bits[("STATUS", "CORE_HELD")] == 8
        assert bits[("RESTART_CTRL", "RESTART_REQ")] == 0
        assert bits[("RESTART_CTRL", "AUTO_RESUME")] == 1
        assert bits[("RESTART_STATUS", "ERR_TIMEOUT")] == 2
        assert bits[("RESTART_STATUS", "STALL_ACTIVE")] == 4
        fields = {(f.register, f.name): (f.shift, f.mask) for f in pm.bringup_fields}
        assert fields == {
            ("STATUS", "FSM_STATE"): (9, 0x7),
            ("STATUS", "DRAIN_STAGE"): (12, 0xF),
            ("RESTART_STATUS", "FAULT_STAGE"): (8, 0xF),
            ("RESTART_STATUS", "LIVE_STAGE"): (12, 0xF),
        }
        enums = {(e.group, e.name): e.value for e in pm.bringup_enums}
        assert enums[("DRAIN_STAGE", "IDLE")] == 0
        assert enums[("DRAIN_STAGE", "BARRIER_CLINT")] == 6
        assert enums[("DRAIN_STAGE", "BARRIER_CACHE_CTRL")] == 7
        assert enums[("DRAIN_STAGE", "DRAIN_DDR")] == 8
        assert enums[("DRAIN_STAGE", "INVAL_CACHE")] == 9
        assert enums[("DRAIN_STAGE", "HOLD_RESET")] == 10
        assert enums[("DRAIN_STAGE", "BARRIER_PLIC")] == 11
        assert enums[("DRAIN_STAGE", "BARRIER_HDMI")] == 12
        assert enums[("FSM_STATE", "IDLE")] == 0
        assert enums[("FSM_STATE", "TIMEOUT")] == 6
        assert enums[("FSM_STATE", "PARKED")] == 7

        staged = {(str(src), str(dest)) for src, dest in project.platform.extra_staged}
        assert (
            "build/generated/ingrid_bringup_map_pkg.sv",
            "ip/ingrid_bringup/ingrid_bringup_map_pkg.sv",
        ) in staged
        assert (
            "build/generated/ingrid_bringup_map_pkg.sv",
            "ip/ingrid_spade_core/ingrid_bringup_map_pkg.sv",
        ) in staged
        assert (
            "build/generated/ingrid_cache_ctrl_map_pkg.sv",
            "ip/ingrid_cache_ctrl/ingrid_cache_ctrl_map_pkg.sv",
        ) in staged
        assert (
            "build/generated/ingrid_cache_ctrl_map_pkg.sv",
            "ip/ingrid_spade_core/ingrid_cache_ctrl_map_pkg.sv",
        ) in staged

    def test_mbox_irq_dt_patch_matches_platform_map(self, project) -> None:
        pm = project.platform_map
        patch = (REPO_ROOT / str(project.linux.kernel_uio_mbox_irq_patch)).read_text()
        added = "\n".join(
            ln for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++")
        )
        assert "interrupt-parent = <&intc>;" in added
        assert f"interrupts = <0 {pm.mailbox_hps_gic_spi} IRQ_TYPE_LEVEL_HIGH>;" in added

    def test_uart_register_and_bitfield_map(self, project) -> None:
        pm = project.platform_map
        assert pm.uart_core_base == 0x20100
        assert pm.uart_core_span == 0x100
        assert {r.name: (r.offset, r.access) for r in pm.uart_regs} == {
            "DATA": (0x00, "rw"),
            "STATUS": (0x08, "ro"),
            "IRQ_ENABLE": (0x10, "rw"),
            "IRQ_PENDING": (0x18, "ro"),
            "IRQ_CLEAR": (0x20, "w1c"),
        }
        bits = {(f.register, f.name): f.bit for f in pm.uart_bitfields}
        assert bits[("STATUS", "RX_READY")] == 0
        assert bits[("STATUS", "TX_SPACE")] == 1
        assert bits[("STATUS", "TX_IDLE")] == 2
        assert bits[("STATUS", "RX_OVERRUN")] == 3
        assert bits[("STATUS", "FRAME_ERROR")] == 4
        assert bits[("IRQ_ENABLE", "RX_READY")] == 0
        assert bits[("IRQ_ENABLE", "RX_OVERRUN")] == 1
        assert bits[("IRQ_ENABLE", "FRAME_ERROR")] == 2
        assert bits[("IRQ_PENDING", "RX_READY")] == 0
        assert bits[("IRQ_PENDING", "RX_OVERRUN")] == 1
        assert bits[("IRQ_PENDING", "FRAME_ERROR")] == 2
        assert bits[("IRQ_CLEAR", "RX_OVERRUN")] == 1
        assert bits[("IRQ_CLEAR", "FRAME_ERROR")] == 2
        assert pm.mailbox_core_base + pm.mailbox_core_span == pm.uart_core_base
        assert pm.uart_end == pm.clint_core_base
        assert pm.clint_end == pm.cache_ctrl_core_base
        assert pm.cache_ctrl_end <= pm.ddr_core.base

    def test_bootloader_and_payload_configs_use_the_generated_fragment(
        self, project
    ) -> None:
        pm = project.platform_map
        for image in (project.bootloader, project.payload):
            assert image.linker_fragment is not None
            assert image.linker_fragment in image.generated_inputs
            assert image.march == "rv64i_zicsr"
            assert image.hex_format == "intel-hex"
            assert image.hex_word_bytes == 8
            assert image.hex_max_bytes is not None
        assert project.bootloader.hex_pad_words == pm.bram.size // 8 == 4096
        assert project.bootloader.code_model == "default"
        assert project.payload.hex_base == "0x80000000"
        assert project.payload.hex_pad_words is None
        for ddr_img in (
            project.payload,
            project.uart_payload,
            project.umode_payload,
            project.uart_rx_probe,
        ):
            assert ddr_img is not None
            assert ddr_img.region_name == "payload"
            assert ddr_img.region_base == 0x8000_0000
            assert ddr_img.region_size == 0x0400_0000
            assert ddr_img.code_model == "medium"
        assert project.kernel is not None
        assert project.kernel.region_base == 0x8000_0000
        assert project.kernel.region_size == 0x0400_0000
        assert project.rv64_bringup.region_name == "bram"
        assert project.rv64_bringup.region_size == pm.bram.size == 0x8000
        assert project.linux.kernel_ddr_cache_patch == PurePosixPath(
            "image/kernel-de10-nano-ddr-cache.patch"
        )
        assert project.image.boot.fpga_rbf_file == "soc_system.rbf"
        assert project.image.boot.fpga_load_addr == "0x02200000"
        assert project.image.boot.enable_fpga_bridges is True

    def test_rendered_views_agree_with_the_map(self, project) -> None:
        """Rendering is pure; verify every generated view against the map."""
        from pybuild.mapgen import (
            render_bringup_pkg,
            render_cache_ctrl_pkg,
            render_clint_pkg,
            render_linker_fragment,
            render_mbox_pkg,
            render_platform_header,
            render_platform_json,
            render_platform_markdown,
            render_platform_rust,
            render_platform_zig,
            render_uart_pkg,
        )

        pm = project.platform_map
        header = render_platform_header(pm)
        assert f"#define INGRID_CORE_CLOCK_HZ {pm.core_clock_hz}ULL" in header
        assert "#define INGRID_BRAM_BASE 0x00000000" in header
        assert "#define INGRID_BRAM_SIZE 0x00008000" in header
        assert "#define INGRID_BRAM_HPS_PHYS_BASE 0xFF220000" in header
        assert "#define INGRID_DDR_CORE_BASE 0x80000000ULL" in header
        assert "#define INGRID_DDR_SIZE 0x04000000ULL" in header
        assert "#define INGRID_DDR_CORE_END 0x84000000ULL" in header
        assert "#define INGRID_DDR_WINDOW_LOG2 26U" in header
        assert "#define INGRID_DDR_HPS_PHYS_BASE 0x30000000ULL" in header
        assert "#define INGRID_DDR_HPS_PHYS_END 0x34000000ULL" in header
        assert "#define INGRID_DDR_F2SDRAM_WORD_BASE 0x01800000U" in header
        assert "#define INGRID_DDR_F2SDRAM_WORD_PREFIX 0x0CU" in header
        assert "#define INGRID_PAYLOAD_BASE 0x80000000ULL" in header
        assert f"#define INGRID_MAILBOX_BASE 0x{pm.mailbox_core_base:08X}" in header
        assert (
            f"#define INGRID_MAILBOX_HPS_PHYS_BASE 0x{pm.mailbox_hps_phys_base:08X}"
            in header
        )
        assert "#define INGRID_BOOT_REASON_BAD_COMMAND 1" in header
        assert "#define INGRID_BOOT_REASON_PAYLOAD_ACTIVE 6" in header
        assert "#define INGRID_UART_BASE 0x00020100" in header
        assert "#define INGRID_UART_CORE_SPAN 0x00000100" in header
        assert f"#define INGRID_UART_TARGET_BAUD {pm.uart_target_baud}U" in header
        assert f"#define INGRID_UART_BAUD_DIVISOR {pm.uart_baud_divisor}U" in header
        assert "#define INGRID_UART_STATUS 0x00000008" in header
        assert "#define INGRID_UART_IRQ_CLEAR 0x00000020" in header
        assert "#define INGRID_UART_STATUS_FRAME_ERROR_MASK 0x00000010" in header
        assert "#define INGRID_UART_IRQ_PENDING_RX_OVERRUN_BIT 1" in header
        assert "#define INGRID_MBOX_HPS_NOTIFY 0x00000058" in header
        assert "#define INGRID_MBOX_CMD_BOOT 1" in header
        assert "#define INGRID_MBOX_CMD_IPC 2" in header
        assert "#define INGRID_MBOX_CMD_EVENT 3" in header
        assert "#define INGRID_BOOT_FLAG_SMODE 1" in header
        assert "#define INGRID_M2S_EVENTS_BASE 0x00004800" in header
        assert "#define INGRID_M2S_USB_TX_BUF_BASE 0x00004C80" in header
        assert "#define INGRID_M2S_USB_TX_BUF_SIZE 896U" in header
        assert "#define INGRID_M2S_EVENTS_MAGIC 0x3153324D52474E49ULL" in header
        assert "#define INGRID_SBI_FID_GET_MONITOR_STATS 4ULL" in header
        assert "#define INGRID_MBOX_CAPS_HPS_NOTIFY_BIT 21" in header
        assert "#define INGRID_MAILBOX_HPS_GIC_SPI 43U" in header
        assert "#define INGRID_BRINGUP_HPS_PHYS_BASE 0xFF207000" in header
        assert "#define INGRID_BRINGUP_RESTART_EPOCH 0x00000020" in header
        assert "#define INGRID_BARRIER_ADDR_UART 0x00020108" in header
        assert "#define INGRID_BARRIER_ADDR_CACHE_CTRL 0x00020300" in header
        assert "#define INGRID_BRINGUP_DRAIN_STAGE_HOLD_RESET 10U" in header
        assert "#define INGRID_CACHE_CTRL_BASE 0x00020300" in header
        assert "#define INGRID_CACHE_CTRL_END 0x00020400" in header
        assert "#define INGRID_CACHE_CTRL_HPS_PHYS_BASE 0xFF209000" in header
        assert "#define INGRID_CACHE_CTRL_ID_VALUE 0x494E475243414348ULL" in header
        assert "#define INGRID_CACHE_CTRL_CAPS_VALUE 0x1A010010050F0001ULL" in header
        assert "#define INGRID_CACHE_CTRL_CMD_DRAIN_FORCE_BIT 2" in header
        assert "#define INGRID_CACHE_CTRL_STATUS_ERR_UNMAPPED_BIT 7" in header
        assert "#define INGRID_CACHE_CTRL_STATUS_MAINT_EPOCH_SHIFT 32" in header

        ld = render_linker_fragment(pm)
        assert "INGRID_BRAM_BASE = 0x00000000;" in ld
        assert "INGRID_BRAM_SIZE = 0x00008000;" in ld
        assert "INGRID_BOOT_STACK_TOP = 0x00004000;" in ld
        assert "INGRID_M2S_EVENTS_BASE = 0x00004800;" in ld
        assert "INGRID_M2S_EVENTS_SIZE = 0x00000800;" in ld
        assert "INGRID_M2S_USB_TX_BUF_BASE = 0x00004C80;" in ld
        assert "INGRID_DDR_CORE_BASE = 0x80000000;" in ld
        assert "INGRID_DDR_SIZE = 0x04000000;" in ld
        assert "INGRID_DDR_CORE_END = 0x84000000;" in ld
        assert "INGRID_PAYLOAD_BASE = 0x80000000;" in ld
        assert "INGRID_UART_BASE = 0x00020100;" in ld
        assert "INGRID_CACHE_CTRL_BASE = 0x00020300;" in ld
        assert "_bram_base = INGRID_BRAM_BASE;" in ld
        assert "_bram_end = INGRID_BRAM_END;" in ld
        assert "_ddr_base = INGRID_DDR_CORE_BASE;" in ld
        assert "_ddr_end = INGRID_DDR_CORE_END;" in ld
        assert "_payload_base = INGRID_PAYLOAD_BASE;" in ld
        assert "PROVIDE(_payload_end = INGRID_PAYLOAD_END);" in ld
        assert "MEMORY {" not in ld

        rust = render_platform_rust(pm)
        assert f"pub const CORE_CLOCK_HZ: u64 = {pm.core_clock_hz};" in rust
        assert "pub const BRAM_SIZE: u64 = 0x8000;" in rust
        assert "pub const BRAM_HPS_PHYS_BASE: u64 = 0x00000000ff220000;" in rust
        assert "pub const BOOT_STACK_TOP: u64 = 0x4000;" in rust
        assert "pub const DDR_CORE_BASE: u64 = 0x80000000;" in rust
        assert "pub const DDR_SIZE: u64 = 0x4000000;" in rust
        assert "pub const DDR_HPS_PHYS_BASE: u64 = 0x30000000;" in rust
        assert "pub const DDR_HPS_PHYS_END: u64 = 0x34000000;" in rust
        assert "pub const DDR_F2SDRAM_WORD_BASE: u32 = 0x1800000;" in rust
        assert "pub const DDR_F2SDRAM_WORD_PREFIX: u8 = 0xc;" in rust
        assert "pub const PAYLOAD_BASE: u64 = 0x80000000;" in rust
        assert "pub const PAYLOAD_SIZE: u64 = 0x4000000;" in rust
        assert "pub const RESULT_MAGIC: u64 = 0x494e475249444f4b;" in rust
        assert "pub const HANDOFF_MAGIC_OFFSET: u64 = 0x0;" in rust
        assert "pub const RESULT_COUNTER_OFFSET: u64 = 0x8;" in rust
        assert "pub const MBOX_ID_VALUE: u64 = 0x494e47524d424f58;" in rust
        assert "pub const MBOX_CMD_BOOT: u64 = 1;" in rust
        assert "pub const MBOX_CMD_IPC: u64 = 2;" in rust
        assert "pub const MBOX_CMD_EVENT: u64 = 3;" in rust
        assert "pub const BOOT_FLAG_SMODE: u64 = 1;" in rust
        assert "pub const MBOX_REQ_META_FLAGS_SHIFT: u32 = 8;" in rust
        assert "pub const MBOX_REQ_META_FLAGS_MASK: u64 = 0x00FF_FFFF;" in rust
        assert "pub const M2S_EVENTS_BASE: u64 = 0x4800;" in rust
        assert "pub const M2S_EVENTS_SIZE: u64 = 0x800;" in rust
        assert "pub const M2S_EVENTS_MAGIC: u64 = 0x3153324d52474e49;" in rust
        assert "pub const M2S_USB_TX_BUF_BASE: u64 = 0x4c80;" in rust
        assert "pub const M2S_USB_TX_BUF_SIZE: u64 = 896;" in rust
        assert "pub const M2S_EVENT_USB_TX_DATA: u16 = 2;" in rust
        assert "pub const M2S_EVENT_UART_RX: u16 = 3;" in rust
        assert "pub const SBI_FID_NOTIFY_HPS: u64 = 3;" in rust
        assert "pub const BOOT_REASON_NONE: u64 = 0;" in rust
        assert "pub const BOOT_REASON_PAYLOAD_ACTIVE: u64 = 6;" in rust
        assert "pub const UART_BASE: u64 = 0x20100;" in rust
        assert "pub const UART_CORE_SPAN: u64 = 0x100;" in rust
        assert f"pub const UART_TARGET_BAUD: u32 = {pm.uart_target_baud};" in rust
        assert f"pub const UART_BAUD_DIVISOR: u16 = {pm.uart_baud_divisor};" in rust
        assert "pub const UART_STATUS: u64 = 0x8;" in rust
        assert "pub const UART_IRQ_CLEAR: u64 = 0x20;" in rust
        assert "pub const UART_STATUS_FRAME_ERROR_MASK: u64 = 0x10;" in rust
        assert "pub const UART_IRQ_PENDING_RX_OVERRUN_BIT: u32 = 1;" in rust
        assert "pub const CLINT_BASE: u64 = 0x20200;" in rust
        assert "pub const CLINT_CORE_SPAN: u64 = 0x100;" in rust
        assert f"pub const CLINT_TICK_HZ: u64 = {pm.core_clock_hz};" in rust
        assert "pub const CLINT_MSIP: u64 = 0x0;" in rust
        assert "pub const CLINT_MTIME: u64 = 0x8;" in rust
        assert "pub const CLINT_MTIMECMP: u64 = 0x10;" in rust
        assert "pub const CLINT_MSIP_PENDING_MASK: u64 = 0x1;" in rust
        assert "pub const CACHE_CTRL_BASE: u64 = 0x20300;" in rust
        assert "pub const CACHE_CTRL_END: u64 = 0x20400;" in rust
        assert "pub const CACHE_CTRL_HPS_PHYS_BASE: u64 = 0x00000000ff209000;" in rust
        assert "pub const CACHE_CTRL_ID_VALUE: u64 = 0x494e475243414348;" in rust
        assert "pub const CACHE_CTRL_CAPS_VALUE: u64 = 0x1a010010050f0001;" in rust
        assert "pub const CACHE_CTRL_DDR_HPS_PHYS_BASE: u64 = 0x38;" in rust
        assert "pub const CACHE_CTRL_CMD_DRAIN_FORCE_BIT: u32 = 2;" in rust
        assert "pub const CACHE_CTRL_STATUS_DIRTY_BANK_MASK_SHIFT: u32 = 8;" in rust
        assert "pub const MBOX_HPS_NOTIFY: u64 = 0x58;" in rust
        assert "pub const MBOX_CAPS_HPS_NOTIFY_BIT: u32 = 21;" in rust
        assert "pub const MAILBOX_HPS_F2H_IRQ0_SLOT: u32 = 3;" in rust
        assert "pub const MAILBOX_HPS_GIC_SPI: u32 = 43;" in rust
        assert "pub const MAILBOX_HPS_GIC_ID: u32 = 75;" in rust
        assert "pub const BRINGUP_HPS_PHYS_BASE: u64 = 0x00000000ff207000;" in rust
        assert "pub const BRINGUP_DEFAULT_TIMEOUT_CYCLES: u32 = 5000000;" in rust
        assert "pub const BRINGUP_RESTART_CTRL: u64 = 0x14;" in rust
        assert "pub const BRINGUP_STATUS_RESTART_CAPABLE_BIT: u32 = 2;" in rust
        assert "pub const BRINGUP_RESTART_STATUS_FAULT_STAGE_SHIFT: u32 = 8;" in rust
        assert "pub const BRINGUP_RESTART_STATUS_FAULT_STAGE_MASK: u32 = 0xf;" in rust
        assert "pub const BRINGUP_DRAIN_STAGE_BARRIER_CACHE_CTRL: u32 = 7;" in rust
        assert "pub const BRINGUP_DRAIN_STAGE_DRAIN_DDR: u32 = 8;" in rust
        assert "pub const BRINGUP_DRAIN_STAGE_INVAL_CACHE: u32 = 9;" in rust
        assert "pub const BRINGUP_DRAIN_STAGE_HOLD_RESET: u32 = 10;" in rust
        assert "pub const BRINGUP_DRAIN_STAGE_BARRIER_PLIC: u32 = 11;" in rust
        assert "pub const BRINGUP_DRAIN_STAGE_BARRIER_HDMI: u32 = 12;" in rust
        assert "pub const BARRIER_ADDR_CLINT: u32 = 0x20200;" in rust
        assert "pub const BARRIER_ADDR_CACHE_CTRL: u32 = 0x20300;" in rust

        zig = render_platform_zig(pm)
        assert f"pub const core_clock_hz: u64 = {pm.core_clock_hz};" in zig
        assert "pub const bram_size: u64 = 0x8000;" in zig
        assert "pub const ddr_core_base: u64 = 0x80000000;" in zig
        assert "pub const payload_base: u64 = 0x80000000;" in zig
        assert "pub const ddr = struct {" in zig
        assert "pub const hps_phys_base: u64 = 0x30000000;" in zig
        assert "pub const base: u64 = 0x20000;" in zig
        assert "pub const bad_command: u32 = 1;" in zig
        assert "pub const payload_active: u32 = 6;" in zig
        assert "pub const magic_offset: u64 = 0x0;" in zig
        assert "pub const base: u64 = 0x20100;" in zig
        assert f"pub const baud_divisor: u16 = {pm.uart_baud_divisor};" in zig
        assert "pub const base: u64 = 0x20200;" in zig
        assert f"pub const tick_hz: u64 = {pm.core_clock_hz};" in zig
        assert "pub const mtimecmp: u64 = 0x10;" in zig
        assert "pub const msip_pending_mask: u64 = 0x1;" in zig
        assert "pub const cache_ctrl = struct {" in zig
        assert "pub const base: u64 = 0x20300;" in zig
        assert "pub const end: u64 = 0x20400;" in zig
        assert "pub const caps_value: u64 = 0x1a010010050f0001;" in zig
        assert "pub const status_rx_ready_bit: u6 = 0;" in zig
        assert "pub const irq_clear_frame_error_mask: u64 = 0x4;" in zig
        assert "pub const hps_notify: u64 = 0x58;" in zig
        assert "pub const caps_hps_notify_bit: u6 = 21;" in zig
        assert "pub const hps_gic_spi: u32 = 43;" in zig
        assert "pub const m2s_events = struct {" in zig
        assert "pub const usb_tx_buf_base: u64 = 0x4c80;" in zig
        assert "pub const usb_tx_buf_size: u64 = 896;" in zig
        assert "pub const sbi = struct {" in zig
        assert "pub const cmd_event: u64 = 3;" in zig
        assert "pub const boot_flag_smode: u64 = 1;" in zig
        assert "pub const bringup = struct {" in zig
        assert "pub const barrier_addr_mbox: u32 = 0x20000;" in zig
        assert "pub const barrier_addr_cache_ctrl: u32 = 0x20300;" in zig
        assert "pub const restart_epoch: u64 = 0x20;" in zig

        pkg = render_mbox_pkg(pm)
        assert "INGRID_MBOX_DOORBELL_OFFSET = 8'h30;" in pkg
        assert "INGRID_MBOX_HPS_NOTIFY_OFFSET = 8'h58;" in pkg
        assert "INGRID_MBOX_CAPS_HPS_NOTIFY_BIT = 6'd21;" in pkg
        assert "INGRID_MBOX_HPS_NOTIFY_COUNT_SHIFT = 6'd32;" in pkg
        assert "INGRID_MBOX_ID_VALUE = 64'h494e47524d424f58;" in pkg

        bringup_pkg = render_bringup_pkg(pm)
        assert "package ingrid_bringup_map_pkg;" in bringup_pkg
        assert "INGRID_BRINGUP_HPS_PHYS_BASE = 32'hff207000;" in bringup_pkg
        assert "INGRID_BRINGUP_HPS_SPAN = 32'h00000040;" in bringup_pkg
        assert "INGRID_BRINGUP_DEFAULT_TIMEOUT_CYCLES = 32'd5000000;" in bringup_pkg
        assert "INGRID_BARRIER_ADDR_BRAM = 32'h00000000;" in bringup_pkg
        assert "INGRID_BARRIER_ADDR_MBOX = 32'h00020000;" in bringup_pkg
        assert "INGRID_BARRIER_ADDR_UART = 32'h00020108;" in bringup_pkg
        assert "INGRID_BARRIER_ADDR_CLINT = 32'h00020200;" in bringup_pkg
        assert "INGRID_BARRIER_ADDR_CACHE_CTRL = 32'h00020300;" in bringup_pkg
        assert "INGRID_BRINGUP_RESTART_CTRL_OFFSET = 6'h14;" in bringup_pkg
        assert "INGRID_BRINGUP_RESTART_STATUS_OFFSET = 6'h18;" in bringup_pkg
        assert "INGRID_BRINGUP_RESTART_TIMEOUT_OFFSET = 6'h1c;" in bringup_pkg
        assert "INGRID_BRINGUP_RESTART_EPOCH_OFFSET = 6'h20;" in bringup_pkg
        assert "INGRID_BRINGUP_STATUS_DRAIN_STAGE_MASK = 32'h0000000f;" in bringup_pkg
        assert "INGRID_BRINGUP_DRAIN_STAGE_BARRIER_CACHE_CTRL = 4'd7;" in bringup_pkg
        assert "INGRID_BRINGUP_DRAIN_STAGE_DRAIN_DDR = 4'd8;" in bringup_pkg
        assert "INGRID_BRINGUP_DRAIN_STAGE_INVAL_CACHE = 4'd9;" in bringup_pkg
        assert "INGRID_BRINGUP_DRAIN_STAGE_HOLD_RESET = 4'd10;" in bringup_pkg
        assert "INGRID_BRINGUP_DRAIN_STAGE_BARRIER_PLIC = 4'd11;" in bringup_pkg
        assert "INGRID_BRINGUP_DRAIN_STAGE_BARRIER_HDMI = 4'd12;" in bringup_pkg
        assert "INGRID_BRINGUP_FSM_STATE_TIMEOUT = 3'd6;" in bringup_pkg

        cache_ctrl_pkg = render_cache_ctrl_pkg(pm)
        assert "package ingrid_cache_ctrl_map_pkg;" in cache_ctrl_pkg
        assert "INGRID_BRAM_SIZE = 32'h00008000;" in cache_ctrl_pkg
        assert "INGRID_CORE_MBOX_BASE = 32'h00020000;" in cache_ctrl_pkg
        assert "INGRID_CORE_UART_BASE = 32'h00020100;" in cache_ctrl_pkg
        assert "INGRID_CORE_CLINT_BASE = 32'h00020200;" in cache_ctrl_pkg
        assert "INGRID_CACHE_CTRL_BASE = 32'h00020300;" in cache_ctrl_pkg
        assert "INGRID_CACHE_CTRL_END = 32'h00020400;" in cache_ctrl_pkg
        assert "INGRID_CACHE_CTRL_HPS_PHYS_BASE = 32'hff209000;" in cache_ctrl_pkg
        assert "INGRID_CACHE_CTRL_ID_VALUE = 64'h494e475243414348;" in cache_ctrl_pkg
        assert "INGRID_CACHE_CTRL_CAPS_VALUE = 64'h1a010010050f0001;" in cache_ctrl_pkg
        assert "INGRID_DDR_CORE_BASE = 64'h0000000080000000;" in cache_ctrl_pkg
        assert "INGRID_DDR_SIZE = 64'h0000000004000000;" in cache_ctrl_pkg
        assert "INGRID_DDR_HPS_PHYS_BASE = 64'h0000000030000000;" in cache_ctrl_pkg
        assert "INGRID_DDR_WINDOW_LOG2 = 8'd26;" in cache_ctrl_pkg
        assert "INGRID_DDR_F2SDRAM_WORD_BASE = 27'h1800000;" in cache_ctrl_pkg
        assert "INGRID_DDR_F2SDRAM_WORD_PREFIX = 6'h0c;" in cache_ctrl_pkg
        assert "INGRID_CACHE_CTRL_CMD_OFFSET = 8'h10;" in cache_ctrl_pkg
        assert "INGRID_CACHE_CTRL_DDR_HPS_PHYS_BASE_OFFSET = 8'h38;" in cache_ctrl_pkg
        assert "INGRID_CACHE_CTRL_STATUS_ERR_UNMAPPED_BIT = 6'd7;" in cache_ctrl_pkg
        assert "INGRID_CACHE_CTRL_STATUS_MAINT_EPOCH_SHIFT = 6'd32;" in cache_ctrl_pkg

        md = render_platform_markdown(pm)
        assert "GIC SPI `43`" in md
        assert "## Shared BRAM Regions (Core Byte Addresses)" in md
        assert "## DDR3 Main Memory (Core Alias & HPS Physical Carveout)" in md
        assert "## Cache & DDR Control (`ingrid_cache_ctrl`)" in md
        assert "## Core Bring-Up & Warm Restart (`ingrid_bringup`)" in md
        assert "`RESTART_EPOCH`" in md
        assert "`0x30000000`" in md

        uart_pkg = render_uart_pkg(pm)
        assert "package ingrid_uart_map_pkg;" in uart_pkg
        assert "INGRID_UART_BASE = 32'h00020100;" in uart_pkg
        assert f"INGRID_UART_CLOCK_HZ = {pm.core_clock_hz};" in uart_pkg
        assert f"INGRID_UART_BAUD_DIVISOR = 16'd{pm.uart_baud_divisor};" in uart_pkg
        assert "INGRID_UART_IRQ_CLEAR_OFFSET = 8'h20;" in uart_pkg
        assert "INGRID_UART_STATUS_FRAME_ERROR_BIT = 6'd4;" in uart_pkg
        assert "INGRID_UART_STATUS_FRAME_ERROR_MASK = 64'h0000000000000010;" in uart_pkg

        clint_pkg = render_clint_pkg(pm)
        assert "package ingrid_clint_map_pkg;" in clint_pkg
        assert "INGRID_CLINT_BASE = 32'h00020200;" in clint_pkg
        assert f"INGRID_CLINT_TICK_HZ = {pm.core_clock_hz};" in clint_pkg
        assert "INGRID_CLINT_MSIP_OFFSET = 8'h00;" in clint_pkg
        assert "INGRID_CLINT_MTIME_OFFSET = 8'h08;" in clint_pkg
        assert "INGRID_CLINT_MTIMECMP_OFFSET = 8'h10;" in clint_pkg
        assert "INGRID_CLINT_MSIP_PENDING_BIT = 6'd0;" in clint_pkg

        data = json.loads(render_platform_json(pm))
        assert data["core_clock_hz"] == pm.core_clock_hz
        assert data["core_pll_mhz"] == pm.core_pll_mhz_str
        assert data["bram"] == {
            "base": 0x0,
            "size": 0x8000,
            "end": 0x8000,
            "hps_page": 0x20000,
            "hps_phys_base": 0xFF22_0000,
            "hps_phys_end": 0xFF22_8000,
            "hps_span": 0x8000,
        }
        assert data["ddr"] == {
            "core_base": 0x8000_0000,
            "size": 0x0400_0000,
            "core_end": 0x8400_0000,
            "window_log2": 26,
            "hps_phys_base": 0x3000_0000,
            "hps_phys_end": 0x3400_0000,
            "f2sdram_word_base": 0x0180_0000,
            "f2sdram_word_prefix": 0x0C,
        }
        assert data["payload"] == {
            "base": 0x8000_0000,
            "size": 0x0400_0000,
            "end": 0x8400_0000,
        }
        assert data["mailbox"]["core_base"] == pm.mailbox_core_base
        assert data["mailbox"]["hps_f2h_irq0_slot"] == 3
        assert data["mailbox"]["hps_gic_spi"] == 43
        assert data["mailbox"]["hps_gic_id"] == 75
        assert data["mailbox"]["registers"]["HPS_NOTIFY"] == 0x58
        assert data["bringup"]["hps_phys_base"] == 0xFF207000
        assert data["bringup"]["hps_span"] == 0x40
        assert data["bringup"]["default_timeout_cycles"] == 5_000_000
        assert data["bringup"]["barrier_addrs"] == {
            "BRAM": 0x0000_0000,
            "MBOX": 0x0002_0000,
            "UART": 0x0002_0108,
            "CLINT": 0x0002_0200,
            "CACHE_CTRL": 0x0002_0300,
            "PLIC": 0x0C00_1000,
            "HDMI": 0x0002_0400,
        }
        assert data["bringup"]["registers"]["RESTART_EPOCH"] == 0x20
        assert data["bringup"]["enums"]["DRAIN_STAGE"]["HOLD_RESET"] == 10
        assert data["bringup"]["enums"]["DRAIN_STAGE"]["BARRIER_PLIC"] == 11
        assert data["bringup"]["enums"]["DRAIN_STAGE"]["BARRIER_HDMI"] == 12
        assert data["handoff"]["magic"] == pm.handoff_magic
        assert data["m2s_events"]["base"] == 0x4800
        assert data["m2s_events"]["size"] == 0x800
        assert data["m2s_events"]["usb_tx_buf_base"] == 0x4C80
        assert data["m2s_events"]["usb_tx_buf_size"] == 896
        assert data["m2s_events"]["magic"] == 0x3153324D52474E49
        assert data["mailbox"]["commands"]["EVENT"] == 3
        assert data["mailbox"]["boot_flag_smode"] == 1
        assert data["uart"]["core_base"] == pm.uart_core_base
        expected_div = round(pm.core_clock_hz / (pm.uart_oversample * pm.uart_target_baud))
        assert data["uart"]["baud_divisor"] == pm.uart_baud_divisor == expected_div
        assert data["uart"]["oversample"] == pm.uart_oversample == 16
        assert data["uart"]["registers"]["DATA"] == 0x00
        assert data["uart"]["access"]["IRQ_CLEAR"] == "w1c"
        assert data["uart"]["bitfields"]["IRQ_PENDING"]["FRAME_ERROR"] == 2
        assert data["clint"]["core_base"] == pm.clint_core_base
        assert data["clint"]["tick_hz"] == pm.core_clock_hz
        assert data["clint"]["registers"] == {
            "MSIP": 0x00, "MTIME": 0x08, "MTIMECMP": 0x10,
        }
        assert data["clint"]["bitfields"]["MSIP"]["PENDING"] == 0
        assert data["cache_ctrl"]["core_base"] == 0x20300
        assert data["cache_ctrl"]["core_end"] == 0x20400
        assert data["cache_ctrl"]["hps_phys_base"] == 0xFF20_9000
        assert data["cache_ctrl"]["id"] == 0x494E4752_43414348
        assert data["cache_ctrl"]["caps"] == 0x1A01_0010_050F_0001
        assert data["cache_ctrl"]["has_cache_storage"] is True
        assert data["cache_ctrl"]["registers"]["DDR_HPS_PHYS_BASE"] == 0x38
        assert data["cache_ctrl"]["bitfields"]["STATUS"]["ERR_UNMAPPED"] == 7
        assert data["cache_ctrl"]["fields"]["STATUS"]["MAINT_EPOCH"] == {
            "shift": 32,
            "mask": 0xFFFF_FFFF,
        }

    def test_rust_out_renders_the_authoritative_module_without_build_writes(
        self, project, tmp_path: Path
    ) -> None:
        from pybuild.mapgen import main, render_platform_rust

        out = tmp_path / "nested" / "ingrid_platform.rs"
        assert main(["--root", str(REPO_ROOT), "--rust-out", str(out)]) == 0
        text = out.read_text()
        assert text == render_platform_rust(project.platform_map)
        assert "pub const PAYLOAD_BASE: u64 = 0x80000000;" in text
        assert "pub const DDR_HPS_PHYS_BASE: u64 = 0x30000000;" in text
        assert "pub const CACHE_CTRL_CAPS_VALUE: u64 = 0x1a010010050f0001;" in text
        assert "#![allow(dead_code)]" not in text

    def test_generated_files_match_the_renderers_when_present(self, project) -> None:
        from pybuild.mapgen import (
            render_bringup_pkg,
            render_cache_ctrl_pkg,
            render_clint_pkg,
            render_linker_fragment,
            render_mbox_pkg,
            render_platform_header,
            render_platform_json,
            render_platform_rust,
            render_platform_zig,
            render_uart_pkg,
        )

        generated = REPO_ROOT / "build/generated"
        if not (generated / "ingrid_platform.zig").is_file():
            pytest.skip("run the register-map target to render build/generated/")
        pm = project.platform_map
        expected = {
            "ingrid_platform.h": render_platform_header(pm),
            "ingrid_platform.ld": render_linker_fragment(pm),
            "ingrid_platform.rs": render_platform_rust(pm),
            "ingrid_platform.zig": render_platform_zig(pm),
            "ingrid_platform.json": render_platform_json(pm),
            "ingrid_mbox_map_pkg.sv": render_mbox_pkg(pm),
            "ingrid_bringup_map_pkg.sv": render_bringup_pkg(pm),
            "ingrid_uart_map_pkg.sv": render_uart_pkg(pm),
            "ingrid_clint_map_pkg.sv": render_clint_pkg(pm),
            "ingrid_cache_ctrl_map_pkg.sv": render_cache_ctrl_pkg(pm),
        }
        for name, text in expected.items():
            assert (generated / name).read_text() == text, name


class TestIntelHex:
    def test_word_index_records_and_checksums(self) -> None:
        # 12 bytes -> two 8-byte words, data bytes most-significant first,
        # word-index addresses; verified against the vendor altsyncram model.
        text = render_intel_hex(bytes(range(12)), 8)
        lines = text.strip().splitlines()
        assert lines == [
            ":080000000706050403020100DC",
            ":08000100000000000B0A0908D1",
            ":00000001FF",
        ]

    def test_record_data_is_big_endian_word_order(self) -> None:
        # The first bootloader word is 0x0000029700004137 (little-endian
        # bytes 37 41 00 00 97 02 00 00); altsyncram expects the record data
        # most-significant byte first, so the record bytes are reversed.
        raw_word = bytes.fromhex("3741000097020000")
        text = render_intel_hex(raw_word, 8)
        record = bytes.fromhex(text.splitlines()[0][1:])
        assert record[4:12] == raw_word[::-1]
        assert int.from_bytes(record[4:12], "big") == int.from_bytes(raw_word, "little")

    def test_extended_linear_address_records(self) -> None:
        data = b"\x11" * (8 * 0x10001)
        text = render_intel_hex(data, 8)
        assert ":020000040001F9" in text.splitlines()

    def test_pad_words_extends_to_the_full_depth(self) -> None:
        text = render_intel_hex(b"\x6f\x00\x00\x00", 8, pad_words=4)
        lines = text.splitlines()
        assert lines[0] == ":08000000000000000000006F89"
        assert lines[1] == ":080001000000000000000000F7"
        assert lines[2] == ":080002000000000000000000F6"
        assert lines[3] == ":080003000000000000000000F5"
        assert lines[4] == ":00000001FF"
        with pytest.raises(ValueError):
            render_intel_hex(b"\x6f" * 16, 8, pad_words=1)

    def test_readmemh_output_is_unchanged(self) -> None:
        text = render_readmemh(b"\x01\x02\x03\x04", 4, 0x80000000)
        assert text == "@80000000\n04030201\n"


class TestBin2HexCli:
    def test_converter_cli_outputs_intel_hex(self, tmp_path: Path) -> None:
        import subprocess
        import sys

        src = tmp_path / "image.bin"
        out = tmp_path / "image.hex"
        src.write_bytes(b"\x6f\x00\x00\x00")
        subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "sw/tools/bin2hex.py"),
                str(src),
                str(out),
                "--word-bytes",
                "8",
                "--format",
                "intel-hex",
            ],
            check=True,
        )
        assert out.read_text().splitlines() == [
            ":08000000000000000000006F89",
            ":00000001FF",
        ]


class TestQsysAndIpWiring:
    def test_soc_system_qsys_wires_hps_irq_and_soft_resets(self) -> None:
        import xml.etree.ElementTree as ET

        qsys = REPO_ROOT / "platform/ghrd/soc_system.qsys"
        root = ET.parse(qsys).getroot()
        conns = root.findall("connection")

        # Goal 1: hps_0.f2h_irq0 slot 3 -> ingrid_mailbox.irq_hps.
        irq_matches = [
            [
                p.attrib["value"]
                for p in c.findall("parameter")
                if p.attrib.get("name") == "irqNumber"
            ]
            for c in conns
            if c.attrib.get("kind") == "interrupt"
            and c.attrib.get("start") == "hps_0.f2h_irq0"
            and c.attrib.get("end") == "ingrid_mailbox.irq_hps"
        ]
        assert irq_matches == [["3"]], f"expected f2h_irq0[3] -> ingrid_mailbox.irq_hps, got {irq_matches}"

        # Goal 2: synchronous soft-reset conduits for mailbox, UART, and CLINT.
        conduits = {
            (c.attrib.get("start"), c.attrib.get("end"))
            for c in conns
            if c.attrib.get("kind") == "conduit"
        }
        assert ("ingrid_bringup.mbox_soft_reset", "ingrid_mailbox.soft_reset") in conduits
        assert ("ingrid_spade_core.uart_soft_reset", "ingrid_uart.soft_reset") in conduits
        assert ("ingrid_spade_core.clint_soft_reset", "ingrid_clint.soft_reset") in conduits
        assert ("ingrid_spade_core.hdmi_soft_reset", "ingrid_hdmi.soft_reset") in conduits
        assert ("hdmi_pll.locked", "hdmi_pll_reset_from_locked_signal.locked") in conduits
        assert ("hdmi_pll_reconfig.reconfig_to_pll", "hdmi_pll.reconfig_to_pll") in conduits
        assert ("hdmi_pll_reconfig.reconfig_from_pll", "hdmi_pll.reconfig_from_pll") in conduits

        # HDMI PLIC IRQ (Source 3 -> QSys irqNumber 2) and Avalon base addresses.
        hdmi_irqs = [
            [
                p.attrib["value"]
                for p in c.findall("parameter")
                if p.attrib.get("name") == "irqNumber"
            ]
            for c in conns
            if c.attrib.get("kind") == "interrupt"
            and c.attrib.get("start") == "ingrid_plic.irq_receiver"
            and c.attrib.get("end") == "ingrid_hdmi.irq_sender"
        ]
        assert hdmi_irqs == [["2"]]

        hdmi_avmm = {
            c.attrib.get("end"): next(
                p.attrib["value"]
                for p in c.findall("parameter")
                if p.attrib.get("name") == "baseAddress"
            )
            for c in conns
            if c.attrib.get("kind") == "avalon"
            and c.attrib.get("start") == "ingrid_spade_core.avm"
            and (
                str(c.attrib.get("end", "")).startswith("ingrid_hdmi.")
                or c.attrib.get("end") == "hdmi_pll_reconfig.mgmt_avalon_slave"
            )
        }
        assert hdmi_avmm == {
            "ingrid_hdmi.s_ctrl": "0x00020400",
            "hdmi_pll_reconfig.mgmt_avalon_slave": "0x00020600",
            "ingrid_hdmi.s_font": "0x00024000",
            "ingrid_hdmi.s_fb": "0x00028000",
        }

        hdmi_pll_mod = next(
            m for m in root.findall("module") if m.attrib.get("name") == "hdmi_pll"
        )
        hdmi_pll_params = {
            p.attrib["name"]: p.attrib.get("value")
            for p in hdmi_pll_mod.findall("parameter")
        }
        assert hdmi_pll_params["gui_en_reconf"] == "true"
        assert hdmi_pll_params["gui_pll_mode"] == "Fractional-N PLL"

    def test_hw_tcl_files_declare_new_interfaces_and_packages(self) -> None:
        mbox_tcl = (REPO_ROOT / "platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox_hw.tcl").read_text()
        assert "add_interface irq_hps interrupt end" in mbox_tcl
        assert "add_interface soft_reset conduit end" in mbox_tcl

        bu_tcl = (REPO_ROOT / "platform/ghrd/ip/ingrid_bringup/ingrid_bringup_hw.tcl").read_text()
        assert "add_interface_port s0 s0_address address Input 6" in bu_tcl
        assert "add_interface mbox_soft_reset conduit end" in bu_tcl
        assert "ingrid_bringup_map_pkg.sv" in bu_tcl

        core_tcl = (REPO_ROOT / "platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_hw.tcl").read_text()
        assert "add_interface uart_soft_reset conduit end" in core_tcl
        assert "add_interface clint_soft_reset conduit end" in core_tcl
        assert "ingrid_bringup_map_pkg.sv" in core_tcl

        uart_tcl = (REPO_ROOT / "platform/ghrd/ip/ingrid_uart/ingrid_uart_hw.tcl").read_text()
        assert "add_interface soft_reset conduit end" in uart_tcl

        clint_tcl = (REPO_ROOT / "platform/ghrd/ip/ingrid_clint/ingrid_clint_hw.tcl").read_text()
        assert "add_interface soft_reset conduit end" in clint_tcl

        hdmi_tcl = (REPO_ROOT / "platform/ghrd/ip/ingrid_hdmi/ingrid_hdmi_hw.tcl").read_text()
        assert "add_interface s_ctrl avalon end" in hdmi_tcl
        assert "explicitAddressSpan 512" in hdmi_tcl
        assert "add_interface_port s_ctrl s_ctrl_address address Input 9" in hdmi_tcl
        assert "add_interface s_font avalon end" in hdmi_tcl
        assert "add_interface s_fb avalon end" in hdmi_tcl
        assert "add_interface irq_sender interrupt end" in hdmi_tcl
        assert "add_interface soft_reset conduit end" in hdmi_tcl
        assert "ingrid_hdmi_font.mif" in hdmi_tcl
        assert "ingrid_hdmi_map_pkg.sv" in hdmi_tcl

    def test_hdmi_font_table_and_mapgen_views(self) -> None:
        from pybuild.hdmi_font import (
            DEFAULT_FONT_BYTES,
            FONT_BYTES,
            FONT_WORDS_U64,
            default_font_words_u64,
            glyph_rows,
            render_font_mif,
        )

        assert len(DEFAULT_FONT_BYTES) == FONT_BYTES == 4096
        words = default_font_words_u64()
        assert len(words) == FONT_WORDS_U64 == 512

        # Control codes 0x00..0x1F and 0x7F are blank; printable 0x21..0x7E are non-blank.
        for ctrl in (*range(0x00, 0x20), 0x7F):
            assert glyph_rows(ctrl) == (0,) * 16
        assert glyph_rows(ord(" ")) == (0,) * 16
        for ch in range(0x21, 0x7F):
            rows = glyph_rows(ch)
            assert any(rows), f"printable ASCII {ch:#x} ({chr(ch)!r}) should be non-blank"
            assert rows[14] == 0 and rows[15] == 0, f"ASCII {ch:#x} should leave cursor rows 14..15 clear"

        # CP437 box-drawing & block-element glyphs (0xB0..0xDF) are populated.
        for ch in range(0xB0, 0xE0):
            assert any(glyph_rows(ch)), f"CP437 box/block glyph {ch:#x} should be non-blank"
        assert glyph_rows(0xDB) == (0xFF,) * 16

        # Quartus MIF view matches 512 x 64-bit depth/width and word encoding.
        mif = render_font_mif(words)
        assert "WIDTH=64;" in mif
        assert "DEPTH=512;" in mif
        assert f"082 : {words[ord('A') * 2]:016X};" in mif

        # PlatformMapConfig + mapgen expose 0x24000 (4 KiB) Font RAM, 0x20600 PLL reconfig,
        # and combined CAPS (HAS_FONT_RAM | HAS_VAR_MODES | HAS_PLL_RECONFIG).
        cfg = load_project(REPO_ROOT).platform_map
        assert cfg.hdmi_font_core_base == 0x24000
        assert cfg.hdmi_font_core_span == 0x1000
        assert (cfg.hdmi_caps & (1 << 20)) != 0
        assert (cfg.hdmi_caps & (1 << 21)) != 0
        assert (cfg.hdmi_caps & (1 << 22)) != 0
        assert cfg.hdmi_caps == 0x0000_0000_007D_0001

        from pybuild.mapgen import render_hdmi_pkg, render_platform_dts

        hdmi_pkg = render_hdmi_pkg(cfg)
        assert "INGRID_HDMI_FONT_BASE = 32'h00024000;" in hdmi_pkg
        assert "INGRID_HDMI_FONT_SPAN = 32'h00001000;" in hdmi_pkg
        assert "INGRID_HDMI_PLL_BASE = 32'h00020600;" in hdmi_pkg
        assert "INGRID_HDMI_CAPS_HAS_FONT_RAM_BIT = 6'd20;" in hdmi_pkg
        assert "INGRID_HDMI_CAPS_HAS_VAR_MODES_BIT = 6'd21;" in hdmi_pkg
        assert "INGRID_HDMI_CAPS_HAS_PLL_RECONFIG_BIT = 6'd22;" in hdmi_pkg
        assert "INGRID_HDMI_DEFAULT_FONT [0:511]" in hdmi_pkg

        dts = render_platform_dts(cfg)
        assert 'reg-names = "ctrl", "cells", "font", "pll";' in dts
        assert "<0x0 0x00024000 0x0 0x00001000>," in dts
        assert "<0x0 0x00020600 0x0 0x00000100>;" in dts

    def test_converter_cli_rejects_oversized_images(self, tmp_path: Path) -> None:
        import subprocess
        import sys

        src = tmp_path / "image.bin"
        out = tmp_path / "image.hex"
        src.write_bytes(b"\x00" * 9)
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "sw/tools/bin2hex.py"),
                str(src),
                str(out),
                "--word-bytes",
                "8",
                "--format",
                "intel-hex",
                "--max-bytes",
                "8",
            ],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 1
        assert "exceeding" in proc.stderr
        assert not out.exists()
