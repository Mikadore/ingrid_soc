"""Host-side tests for the HPS boot platform map and its rendered views.

These tests pin the contract in docs/19-hps-boot-handoff.md: the platform
map validation rules, the rendered firmware/Zig/SystemVerilog views, the
Intel HEX conversion format the Quartus on-chip RAM consumes, and the
cross-checks against the staged Platform Designer system.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from pybuild.config.platform_map import (
    BringupBitfield,
    BringupEnum,
    BringupField,
    BringupRegister,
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
        ram=Region("ram", 0x00000, 0x20000),
        boot=Region("boot", 0x00000, 0x4000),
        reserved=Region("reserved", 0x4000, 0x4000),
        payload=Region("payload", 0x8000, 0x18000),
        handoff=Region("handoff", 0x4000, 0x40),
        result=Region("result", 0x4040, 0x40),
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
        PlatformMapConfig(**_base_config())

    def test_regions_must_be_contiguous_and_cover_the_ram(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(payload=Region("payload", 0x8000, 0x18001)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(reserved=Region("reserved", 0x5000, 0x3000)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(payload=Region("payload", 0x9000, 0x17000)))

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

    def test_mailbox_core_view_must_not_overlap_ram(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(mailbox_core_base=0x10000))

    def test_mailbox_hps_page_must_be_page_aligned(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(mailbox_hps_page=0x810))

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

    def test_uart_view_must_not_overlap_ram_or_mailbox(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(uart_core_base=0x10000))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(uart_core_base=0x20080))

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
        # Must not overlap RAM, mailbox, or UART windows.
        for bad_base in (0x10000, 0x20080, 0x20180):
            with pytest.raises(ValueError):
                PlatformMapConfig(**_base_config(clint_core_base=bad_base))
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
        assert pm.boot.base == pm.ram.base == 0
        assert pm.boot.end == pm.reserved.base
        assert pm.reserved.end == pm.payload.base
        assert pm.payload.end == pm.ram.end
        for region in (pm.boot, pm.reserved, pm.payload, pm.handoff, pm.result):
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
        assert int(memory_size.group(1)) == pm.ram.size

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
            ("STATUS", "DRAIN_STAGE"): (12, 0x7),
            ("RESTART_STATUS", "FAULT_STAGE"): (8, 0x7),
            ("RESTART_STATUS", "LIVE_STAGE"): (12, 0x7),
        }
        enums = {(e.group, e.name): e.value for e in pm.bringup_enums}
        assert enums[("DRAIN_STAGE", "IDLE")] == 0
        assert enums[("DRAIN_STAGE", "BARRIER_CLINT")] == 6
        assert enums[("DRAIN_STAGE", "HOLD_RESET")] == 7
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
        assert 0x20000 + pm.mailbox_core_span == pm.uart_core_base
        assert pm.uart_end <= pm.ram.end + 0x10000

    def test_bootloader_and_payload_configs_use_the_generated_fragment(
        self, project
    ) -> None:
        for image in (project.bootloader, project.payload):
            assert image.linker_fragment is not None
            assert image.linker_fragment in image.generated_inputs
            assert image.march == "rv64i_zicsr"
            assert image.hex_format == "intel-hex"
            assert image.hex_word_bytes == 8
            assert image.hex_max_bytes is not None

    def test_rendered_views_agree_with_the_map(self, project) -> None:
        """Rendering is pure; compare against the checked-in generated files."""
        from pybuild.mapgen import (
            render_bringup_pkg,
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
        assert "#define INGRID_MBOX_CAPS_HPS_NOTIFY_BIT 21" in header
        assert "#define INGRID_MAILBOX_HPS_GIC_SPI 43U" in header
        assert "#define INGRID_BRINGUP_HPS_PHYS_BASE 0xFF207000" in header
        assert "#define INGRID_BRINGUP_RESTART_EPOCH 0x00000020" in header
        assert "#define INGRID_BARRIER_ADDR_UART 0x00020108" in header

        ld = render_linker_fragment(pm)
        assert "INGRID_BOOT_STACK_TOP = 0x00004000;" in ld
        assert "INGRID_PAYLOAD_BASE = 0x00008000;" in ld
        assert "INGRID_UART_BASE = 0x00020100;" in ld

        rust = render_platform_rust(pm)
        assert f"pub const CORE_CLOCK_HZ: u64 = {pm.core_clock_hz};" in rust
        assert "pub const BOOT_STACK_TOP: u64 = 0x4000;" in rust
        assert "pub const PAYLOAD_BASE: u64 = 0x8000;" in rust
        assert "pub const RESULT_MAGIC: u64 = 0x494e475249444f4b;" in rust
        assert "pub const HANDOFF_MAGIC_OFFSET: u64 = 0x0;" in rust
        assert "pub const RESULT_COUNTER_OFFSET: u64 = 0x8;" in rust
        assert "pub const MBOX_ID_VALUE: u64 = 0x494e47524d424f58;" in rust
        assert "pub const MBOX_CMD_BOOT: u64 = 1;" in rust
        assert "pub const MBOX_CMD_IPC: u64 = 2;" in rust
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
        assert "pub const BRINGUP_DRAIN_STAGE_BARRIER_CLINT: u32 = 6;" in rust
        assert "pub const BARRIER_ADDR_CLINT: u32 = 0x20200;" in rust

        zig = render_platform_zig(pm)
        assert f"pub const core_clock_hz: u64 = {pm.core_clock_hz};" in zig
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
        assert "pub const status_rx_ready_bit: u6 = 0;" in zig
        assert "pub const irq_clear_frame_error_mask: u64 = 0x4;" in zig
        assert "pub const hps_notify: u64 = 0x58;" in zig
        assert "pub const caps_hps_notify_bit: u6 = 21;" in zig
        assert "pub const hps_gic_spi: u32 = 43;" in zig
        assert "pub const bringup = struct {" in zig
        assert "pub const barrier_addr_mbox: u32 = 0x20000;" in zig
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
        assert "INGRID_BRINGUP_RESTART_CTRL_OFFSET = 6'h14;" in bringup_pkg
        assert "INGRID_BRINGUP_RESTART_STATUS_OFFSET = 6'h18;" in bringup_pkg
        assert "INGRID_BRINGUP_RESTART_TIMEOUT_OFFSET = 6'h1c;" in bringup_pkg
        assert "INGRID_BRINGUP_RESTART_EPOCH_OFFSET = 6'h20;" in bringup_pkg
        assert "INGRID_BRINGUP_DRAIN_STAGE_HOLD_RESET = 3'd7;" in bringup_pkg
        assert "INGRID_BRINGUP_FSM_STATE_TIMEOUT = 3'd6;" in bringup_pkg

        md = render_platform_markdown(pm)
        assert "GIC SPI `43`" in md
        assert "## Core Bring-Up & Warm Restart (`ingrid_bringup`)" in md
        assert "`RESTART_EPOCH`" in md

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
        assert data["core_clock_hz"] == pm.core_clock_hz == 50_000_000
        assert data["core_pll_mhz"] == pm.core_pll_mhz_str == "50.0"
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
        }
        assert data["bringup"]["registers"]["RESTART_EPOCH"] == 0x20
        assert data["bringup"]["enums"]["DRAIN_STAGE"]["HOLD_RESET"] == 7
        assert data["handoff"]["magic"] == pm.handoff_magic
        assert data["payload"]["base"] == pm.payload.base
        assert data["uart"]["core_base"] == pm.uart_core_base
        assert data["uart"]["baud_divisor"] == pm.uart_baud_divisor == 27
        assert data["uart"]["oversample"] == pm.uart_oversample == 16
        assert data["uart"]["registers"]["DATA"] == 0x00
        assert data["uart"]["access"]["IRQ_CLEAR"] == "w1c"
        assert data["uart"]["bitfields"]["IRQ_PENDING"]["FRAME_ERROR"] == 2
        assert data["clint"]["core_base"] == pm.clint_core_base
        assert data["clint"]["tick_hz"] == pm.core_clock_hz == 50_000_000
        assert data["clint"]["registers"] == {
            "MSIP": 0x00, "MTIME": 0x08, "MTIMECMP": 0x10,
        }
        assert data["clint"]["bitfields"]["MSIP"]["PENDING"] == 0

    def test_rust_out_renders_the_authoritative_module_without_build_writes(
        self, project, tmp_path: Path
    ) -> None:
        from pybuild.mapgen import main, render_platform_rust

        out = tmp_path / "nested" / "ingrid_platform.rs"
        assert main(["--root", str(REPO_ROOT), "--rust-out", str(out)]) == 0
        assert out.read_text() == render_platform_rust(project.platform_map)
        assert "pub const PAYLOAD_BASE: u64 = 0x8000;" in out.read_text()
        assert "#![allow(dead_code)]" not in out.read_text()

    def test_generated_files_match_the_renderers_when_present(self, project) -> None:
        from pybuild.mapgen import (
            render_bringup_pkg,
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
