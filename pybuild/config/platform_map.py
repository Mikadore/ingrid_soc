"""Typed platform-map model: split BRAM + DDR3 layout, cache control, mailbox, boot protocol.

pybuild provides the schema and its validation; the actual values live in the
root ``build.py`` (``ProjectConfig.platform_map``) and are rendered by
``pybuild.mapgen`` into the firmware C header, the linker-script fragment,
the HPS Rust constants module, the Zig firmware constants module, the
SystemVerilog map packages, a JSON view, and Markdown docs.  This is
the single authoritative description.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Region:
    """A named, contiguous byte range with an exclusive end."""

    name: str
    base: int
    size: int

    @property
    def end(self) -> int:
        return self.base + self.size


@dataclass(frozen=True)
class MboxRegister:
    """One 64-bit mailbox register, addressed by its byte offset."""

    name: str
    offset: int


@dataclass(frozen=True)
class UartRegister:
    """One 64-bit UART register, addressed by its 8-byte aligned offset."""

    name: str
    offset: int
    access: str = "rw"


@dataclass(frozen=True)
class UartBitfield:
    """One named bit position inside a UART register."""

    register: str
    name: str
    bit: int


@dataclass(frozen=True)
class ClintRegister:
    """One 64-bit CLINT register, addressed by its 8-byte aligned offset."""

    name: str
    offset: int
    access: str = "rw"


@dataclass(frozen=True)
class ClintBitfield:
    """One named bit position inside a CLINT register."""

    register: str
    name: str
    bit: int


@dataclass(frozen=True)
class PlicRegister:
    """One 32-bit PLIC register, addressed by its 4-byte aligned offset."""

    name: str
    offset: int
    access: str = "rw"


@dataclass(frozen=True)
class HdmiRegister:
    """One 64-bit ingrid_hdmi control register, addressed by its 8-byte aligned offset."""

    name: str
    offset: int
    access: str = "rw"


@dataclass(frozen=True)
class HdmiBitfield:
    """One named single-bit position inside a 64-bit ingrid_hdmi register."""

    register: str
    name: str
    bit: int


@dataclass(frozen=True)
class HdmiPllRegister:
    """One 32-bit altera_pll_reconfig register at a 4-byte aligned offset."""

    name: str
    offset: int
    access: str = "rw"


def encode_cyclonev_pll_counter(div: int, cnt_sel: int = 0) -> int:
    """Encode an N, M, or C counter register word for Cyclone V ``altera_pll_reconfig``."""
    if div < 1 or div > 512:
        raise ValueError(f"Cyclone V PLL counter divider out of range 1..512: {div}")
    if not 0 <= cnt_sel < 18:
        raise ValueError(f"Cyclone V PLL counter select out of range 0..17: {cnt_sel}")
    if div == 1:
        val = (1 << 16) | (1 << 8) | 1  # bypass=1, hi=1, lo=1
    else:
        hi = (div + 1) // 2
        lo = div // 2
        odd = div & 1
        val = (odd << 17) | (hi << 8) | lo
    return val | (cnt_sel << 18)


@dataclass(frozen=True)
class HdmiModePreset:
    """One standard HDMI output mode preset paired with Cyclone V Fractional-N PLL settings."""

    preset_id: int
    name: str
    pixel_clock_hz: int
    h_active: int
    h_fp: int
    h_sync: int
    h_bp: int
    v_active: int
    v_fp: int
    v_sync: int
    v_bp: int
    hsync_neg: bool
    vsync_neg: bool
    aspect_16_9: bool
    avi_vic: int
    pll_n_div: int
    pll_m_div: int
    pll_c_div: int
    pll_dsm_k: int

    @property
    def h_sync_start(self) -> int:
        return self.h_active + self.h_fp

    @property
    def h_sync_end(self) -> int:
        return self.h_sync_start + self.h_sync

    @property
    def h_total(self) -> int:
        return self.h_sync_end + self.h_bp

    @property
    def v_sync_start(self) -> int:
        return self.v_active + self.v_fp

    @property
    def v_sync_end(self) -> int:
        return self.v_sync_start + self.v_sync

    @property
    def v_total(self) -> int:
        return self.v_sync_end + self.v_bp

    @property
    def cols(self) -> int:
        return min(self.h_active // 8, 256)

    @property
    def rows(self) -> int:
        return min(self.v_active // 16, 64)

    @property
    def timing_h_word(self) -> int:
        return (
            (self.h_active & 0xFFF)
            | ((self.h_sync_start & 0xFFF) << 16)
            | ((self.h_sync_end & 0xFFF) << 32)
            | ((self.h_total & 0xFFF) << 48)
        )

    @property
    def timing_v_word(self) -> int:
        return (
            (self.v_active & 0x7FF)
            | ((self.v_sync_start & 0x7FF) << 16)
            | ((self.v_sync_end & 0x7FF) << 32)
            | ((self.v_total & 0x7FF) << 48)
        )

    @property
    def mode_config_word(self) -> int:
        return (
            (1 if self.hsync_neg else 0)
            | ((1 if self.vsync_neg else 0) << 1)
            | ((1 if self.aspect_16_9 else 0) << 2)
            | ((self.avi_vic & 0x7F) << 8)
            | ((self.preset_id & 0x7) << 16)
        )

    @property
    def pll_n_reg(self) -> int:
        return encode_cyclonev_pll_counter(self.pll_n_div)

    @property
    def pll_m_reg(self) -> int:
        return encode_cyclonev_pll_counter(self.pll_m_div)

    @property
    def pll_c_reg(self) -> int:
        return encode_cyclonev_pll_counter(self.pll_c_div, cnt_sel=0)

    def vco_hz(self, ref_hz: int = 50_000_000, vco_div: int = 2) -> float:
        """Physical Cyclone V VCO frequency (Quartus configures hdmi_pll with pll_vco_div=2)."""
        return vco_div * (ref_hz / self.pll_n_div) * (self.pll_m_div + self.pll_dsm_k / (1 << 32))

    def actual_pixel_clock_hz(self, ref_hz: int = 50_000_000) -> float:
        """Output pixel clock frequency (post-vco_div feedback clock divided by C0)."""
        f_post = (ref_hz / self.pll_n_div) * (self.pll_m_div + self.pll_dsm_k / (1 << 32))
        return f_post / self.pll_c_div


@dataclass(frozen=True)
class CacheCtrlRegister:
    """One 64-bit ingrid_cache_ctrl register, addressed by its 8-byte aligned offset."""

    name: str
    offset: int
    access: str = "rw"


@dataclass(frozen=True)
class CacheCtrlBitfield:
    """One named single-bit position inside a 64-bit ingrid_cache_ctrl register."""

    register: str
    name: str
    bit: int


@dataclass(frozen=True)
class CacheCtrlField:
    """One named multi-bit field inside a 64-bit ingrid_cache_ctrl register."""

    register: str
    name: str
    shift: int
    mask: int


@dataclass(frozen=True)
class BringupRegister:
    """One 32-bit ingrid_bringup register, addressed by its 4-byte aligned offset."""

    name: str
    offset: int
    access: str = "rw"


@dataclass(frozen=True)
class BringupBitfield:
    """One named single-bit position inside an ingrid_bringup register."""

    register: str
    name: str
    bit: int


@dataclass(frozen=True)
class BringupField:
    """One named multi-bit field inside an ingrid_bringup register."""

    register: str
    name: str
    shift: int
    mask: int


@dataclass(frozen=True)
class BringupEnum:
    """One named enumeration constant for ingrid_bringup stages/states."""

    group: str
    name: str
    value: int


@dataclass(frozen=True)
class ReasonCode:
    """A boot-request reject/diagnostic reason shared across firmware views."""

    name: str
    value: int


@dataclass(frozen=True)
class PlatformMapConfig:
    """The declarative platform map separating shared BRAM and DDR3 main memory."""

    bram: Region
    boot: Region
    reserved: Region
    ddr_core: Region
    ddr_hps_phys_base: int
    payload: Region
    handoff: Region
    result: Region
    mailbox_core_base: int
    mailbox_core_span: int
    mailbox_hps_page: int  # byte offset within the lightweight HPS window
    mailbox_hps_span: int
    mailbox_hps_window_base: int
    mailbox_regs: tuple[MboxRegister, ...]
    mailbox_version: int
    mailbox_id: int
    handoff_magic: int
    result_magic: int
    reasons: tuple[ReasonCode, ...]
    #: Single source of truth for the core clock domain (`core_pll.outclk0`).
    #: Feeds the staged QSys PLL frequency, CLINT tick rate, and UART baud divisor.
    core_clock_hz: int
    #: Avalon-MM UART peripheral (core 64-bit view, byte-addressed).
    uart_core_base: int
    uart_core_span: int
    uart_regs: tuple[UartRegister, ...]
    uart_bitfields: tuple[UartBitfield, ...]
    #: Avalon-MM CLINT peripheral (core 64-bit view: MSIP, MTIME, MTIMECMP).
    clint_core_base: int
    clint_core_span: int
    clint_regs: tuple[ClintRegister, ...]
    clint_bitfields: tuple[ClintBitfield, ...]
    #: Shared BRAM byte offset within the lightweight HPS-to-FPGA bridge window.
    bram_hps_page: int = 0x20000
    #: Dual-clock DDR/cache control peripheral (core 64-bit view + HPS LW page).
    cache_ctrl_core_base: int = 0x20300
    cache_ctrl_core_span: int = 0x100
    cache_ctrl_hps_page: int = 0x9000
    cache_ctrl_hps_span: int = 0x1000
    cache_ctrl_id: int = 0x494E475243414348  # "INGRCACH"
    cache_ctrl_version: int = 1
    cache_ctrl_line_log2: int = 5  # 32-byte line (256-bit f2h_sdram0 beat)
    cache_ctrl_has_cache_storage: bool = False
    cache_ctrl_unified_i_d: bool = True
    cache_ctrl_has_drain: bool = True
    cache_ctrl_has_inval_all: bool = True
    cache_ctrl_has_writeback: bool = False
    cache_ctrl_size_kib: int = 0
    cache_ctrl_ways: int = 0
    cache_ctrl_regs: tuple[CacheCtrlRegister, ...] = (
        CacheCtrlRegister("ID", 0x00, "ro"),
        CacheCtrlRegister("CAPS", 0x08, "ro"),
        CacheCtrlRegister("CMD", 0x10, "wo"),
        CacheCtrlRegister("STATUS", 0x18, "ro"),
        CacheCtrlRegister("ERR_CLEAR", 0x20, "w1c"),
        CacheCtrlRegister("DDR_CORE_BASE", 0x28, "ro"),
        CacheCtrlRegister("DDR_SPAN", 0x30, "ro"),
        CacheCtrlRegister("DDR_HPS_PHYS_BASE", 0x38, "ro"),
    )
    cache_ctrl_bitfields: tuple[CacheCtrlBitfield, ...] = (
        CacheCtrlBitfield("CAPS", "HAS_CACHE_STORAGE", 16),
        CacheCtrlBitfield("CAPS", "UNIFIED_I_D", 17),
        CacheCtrlBitfield("CAPS", "HAS_DRAIN", 18),
        CacheCtrlBitfield("CAPS", "HAS_INVAL_ALL", 19),
        CacheCtrlBitfield("CAPS", "HAS_WRITEBACK", 20),
        CacheCtrlBitfield("CMD", "DRAIN", 0),
        CacheCtrlBitfield("CMD", "INVAL_ALL", 1),
        CacheCtrlBitfield("CMD", "DRAIN_FORCE", 2),
        CacheCtrlBitfield("STATUS", "BUSY", 0),
        CacheCtrlBitfield("STATUS", "DRAIN_DONE", 1),
        CacheCtrlBitfield("STATUS", "INVAL_DONE", 2),
        CacheCtrlBitfield("STATUS", "DDR_DIRTY", 3),
        CacheCtrlBitfield("STATUS", "ERR_OVERLAP", 4),
        CacheCtrlBitfield("STATUS", "ERR_TIMEOUT", 5),
        CacheCtrlBitfield("STATUS", "ERR_PROTOCOL", 6),
        CacheCtrlBitfield("STATUS", "ERR_UNMAPPED", 7),
        CacheCtrlBitfield("ERR_CLEAR", "ERR_OVERLAP", 4),
        CacheCtrlBitfield("ERR_CLEAR", "ERR_TIMEOUT", 5),
        CacheCtrlBitfield("ERR_CLEAR", "ERR_PROTOCOL", 6),
        CacheCtrlBitfield("ERR_CLEAR", "ERR_UNMAPPED", 7),
    )
    cache_ctrl_fields: tuple[CacheCtrlField, ...] = (
        CacheCtrlField("CAPS", "VERSION", 0, 0xFFFF),
        CacheCtrlField("CAPS", "LINE_LOG2", 24, 0xFF),
        CacheCtrlField("CAPS", "SIZE_KIB", 32, 0xFFFF),
        CacheCtrlField("CAPS", "WAYS", 48, 0xFF),
        CacheCtrlField("CAPS", "DDR_WINDOW_LOG2", 56, 0xFF),
        CacheCtrlField("STATUS", "DIRTY_BANK_MASK", 8, 0xFF),
        CacheCtrlField("STATUS", "MAINT_EPOCH", 32, 0xFFFF_FFFF),
    )
    #: Verified Cyclone V HPS f2h_irq0 assignment for ingrid_mailbox.irq_hps.
    mailbox_hps_f2h_irq0_slot: int = 3
    mailbox_hps_irq_trigger: int = 4  # IRQ_TYPE_LEVEL_HIGH
    #: Standard RISC-V / SiFive PLIC (`sifive,plic-1.0.0` / `riscv,plic0`).
    plic_core_base: int = 0x0C00_0000
    plic_core_span: int = 0x0040_0000
    plic_num_sources: int = 4
    plic_num_contexts: int = 2
    plic_max_priority: int = 7
    plic_irq_mailbox: int = 1
    plic_irq_uart: int = 2
    plic_irq_hdmi: int = 3
    plic_regs: tuple[PlicRegister, ...] = (
        PlicRegister("PRIORITY_BASE", 0x00_0000, "rw"),
        PlicRegister("PENDING", 0x00_1000, "ro"),
        PlicRegister("ENABLE_M", 0x00_2000, "rw"),
        PlicRegister("ENABLE_S", 0x00_2080, "rw"),
        PlicRegister("THRESHOLD_M", 0x20_0000, "rw"),
        PlicRegister("CLAIM_M", 0x20_0004, "rw"),
        PlicRegister("THRESHOLD_S", 0x20_1000, "rw"),
        PlicRegister("CLAIM_S", 0x20_1004, "rw"),
    )
    #: Avalon-MM HDMI variable-mode framebuffer shell (control CSRs + PLL reconfig + dual-clock Font & Cell RAM).
    hdmi_ctrl_core_base: int = 0x20400
    hdmi_ctrl_core_span: int = 0x200
    hdmi_pll_core_base: int = 0x20600
    hdmi_pll_core_span: int = 0x100
    hdmi_font_core_base: int = 0x24000
    hdmi_font_core_span: int = 0x1000
    hdmi_font_glyphs: int = 256
    hdmi_font_height: int = 16
    hdmi_fb_core_base: int = 0x28000
    hdmi_fb_core_span: int = 0x8000
    hdmi_pixel_clock_hz: int = 74_250_000
    hdmi_h_active: int = 1280
    hdmi_v_active: int = 720
    hdmi_cols: int = 160
    hdmi_rows: int = 45
    hdmi_row_stride: int = 256
    hdmi_ring_rows: int = 64
    hdmi_id: int = 0x494E475248444D49  # "INGRHDMI"
    hdmi_version: int = 1
    hdmi_regs: tuple[HdmiRegister, ...] = (
        HdmiRegister("ID", 0x00, "ro"),
        HdmiRegister("CAPS", 0x08, "ro"),
        HdmiRegister("GEOMETRY", 0x10, "ro"),
        HdmiRegister("CTRL", 0x18, "rw"),
        HdmiRegister("SCROLL_ROW", 0x20, "rw"),
        HdmiRegister("CURSOR_POS", 0x28, "rw"),
        HdmiRegister("CURSOR_SHAPE", 0x30, "rw"),
        HdmiRegister("BORDER_RGB", 0x38, "rw"),
        HdmiRegister("COMMIT", 0x40, "wo"),
        HdmiRegister("STATUS", 0x48, "ro"),
        HdmiRegister("FRAME_COUNT", 0x50, "ro"),
        HdmiRegister("IRQ_ENABLE", 0x58, "rw"),
        HdmiRegister("IRQ_PENDING", 0x60, "ro"),
        HdmiRegister("IRQ_CLEAR", 0x68, "w1c"),
        HdmiRegister("FB_NEXT_BASE", 0x70, "ro"),
        HdmiRegister("FB_ACTIVE_BASE", 0x78, "ro"),
        HdmiRegister("PALETTE_BASE", 0x80, "rw"),
        HdmiRegister("MODE_TIMING_H", 0x100, "rw"),
        HdmiRegister("MODE_TIMING_V", 0x108, "rw"),
        HdmiRegister("MODE_CONFIG", 0x110, "rw"),
        HdmiRegister("MODE_PRESET", 0x118, "rw"),
    )
    hdmi_bitfields: tuple[HdmiBitfield, ...] = (
        HdmiBitfield("CAPS", "HAS_CELL_RAM", 16),
        HdmiBitfield("CAPS", "HAS_DDR_FB", 17),
        HdmiBitfield("CAPS", "HAS_I2C_FSM", 18),
        HdmiBitfield("CAPS", "HAS_PALETTE_RW", 19),
        HdmiBitfield("CAPS", "HAS_FONT_RAM", 20),
        HdmiBitfield("CAPS", "HAS_VAR_MODES", 21),
        HdmiBitfield("CAPS", "HAS_PLL_RECONFIG", 22),
        HdmiBitfield("CTRL", "ENABLE", 0),
        HdmiBitfield("CTRL", "BLANK", 1),
        HdmiBitfield("CTRL", "AUTO_COMMIT", 2),
        HdmiBitfield("CTRL", "TEST_PATTERN", 3),
        HdmiBitfield("CTRL", "BLINK_EN", 4),
        HdmiBitfield("CTRL", "HDMI_MODE", 5),
        HdmiBitfield("COMMIT", "LATCH", 0),
        HdmiBitfield("COMMIT", "I2C_REINIT", 1),
        HdmiBitfield("STATUS", "VBLANK", 0),
        HdmiBitfield("STATUS", "COMMIT_PENDING", 1),
        HdmiBitfield("STATUS", "I2C_DONE", 2),
        HdmiBitfield("STATUS", "HPD_DETECTED", 3),
        HdmiBitfield("STATUS", "I2C_NACK_ERR", 4),
        HdmiBitfield("STATUS", "PLL_LOCKED", 5),
        HdmiBitfield("IRQ_ENABLE", "VSYNC", 0),
        HdmiBitfield("IRQ_ENABLE", "COMMIT_DONE", 1),
        HdmiBitfield("IRQ_ENABLE", "HPD_CHANGE", 2),
        HdmiBitfield("IRQ_PENDING", "VSYNC", 0),
        HdmiBitfield("IRQ_PENDING", "COMMIT_DONE", 1),
        HdmiBitfield("IRQ_PENDING", "HPD_CHANGE", 2),
        HdmiBitfield("IRQ_CLEAR", "VSYNC", 0),
        HdmiBitfield("IRQ_CLEAR", "COMMIT_DONE", 1),
        HdmiBitfield("IRQ_CLEAR", "HPD_CHANGE", 2),
        HdmiBitfield("MODE_CONFIG", "HSYNC_NEG", 0),
        HdmiBitfield("MODE_CONFIG", "VSYNC_NEG", 1),
        HdmiBitfield("MODE_CONFIG", "ASPECT_16_9", 2),
    )
    hdmi_pll_regs: tuple[HdmiPllRegister, ...] = (
        HdmiPllRegister("MODE", 0x00, "rw"),
        HdmiPllRegister("STATUS", 0x04, "ro"),
        HdmiPllRegister("START", 0x08, "wo"),
        HdmiPllRegister("N_COUNTER", 0x0C, "rw"),
        HdmiPllRegister("M_COUNTER", 0x10, "rw"),
        HdmiPllRegister("C_COUNTER", 0x14, "rw"),
        HdmiPllRegister("DPS", 0x18, "wo"),
        HdmiPllRegister("DSM_K", 0x1C, "rw"),
        HdmiPllRegister("BWCTRL", 0x20, "rw"),
        HdmiPllRegister("CP_CURRENT", 0x24, "rw"),
        HdmiPllRegister("VCO_DIV", 0x70, "rw"),
    )
    hdmi_mode_presets: tuple[HdmiModePreset, ...] = (
        # All 5 presets match Quartus 25.1std's `soc_system_hdmi_pll.v` physical config:
        #   Cyclone V Fractional-N PLL, refclk=50 MHz, N=1 (bypass), pll_vco_div=2,
        #   even C0 (50% duty cycle), VCO in 891..1188 MHz, K/2^32 in 0.063..0.910.
        # Preset 0 (boot default): CEA-861 VIC 4 1280x720@60 (74.250 MHz, f_post=445.5 MHz, VCO=891.0 MHz, 160x45)
        HdmiModePreset(
            0, "720P60", 74_250_000,
            1280, 110, 40, 220,
            720, 5, 5, 20,
            False, False, True, 4,
            1, 8, 6, 0xE8F5C28F,
        ),
        # Preset 1: CEA-861 VIC 1 640x480@59.94 (25.175 MHz, f_post=453.15 MHz, VCO=906.3 MHz, 80x30)
        HdmiModePreset(
            1, "480P60", 25_175_000,
            640, 16, 96, 48,
            480, 10, 2, 33,
            True, True, False, 1,
            1, 9, 18, 0x1020C49C,
        ),
        # Preset 2: VESA DMT 800x600@60 (40.000 MHz, f_post=480.0 MHz, VCO=960.0 MHz, 100x37)
        HdmiModePreset(
            2, "SVGA60", 40_000_000,
            800, 40, 128, 88,
            600, 1, 4, 23,
            False, False, False, 0,
            1, 9, 12, 0x9999999A,
        ),
        # Preset 3: VESA DMT 1024x768@60 (65.000 MHz, f_post=520.0 MHz, VCO=1040.0 MHz, 128x48)
        HdmiModePreset(
            3, "XGA60", 65_000_000,
            1024, 24, 136, 160,
            768, 3, 6, 29,
            True, True, False, 0,
            1, 10, 8, 0x66666666,
        ),
        # Preset 4: CEA-861 VIC 16 1920x1080@60 (148.500 MHz, f_post=594.0 MHz, VCO=1188.0 MHz, 240x64)
        HdmiModePreset(
            4, "1080P60", 148_500_000,
            1920, 88, 44, 148,
            1080, 4, 5, 36,
            False, False, True, 16,
            1, 11, 4, 0xE147AE14,
        ),
    )
    #: HPS-facing ingrid_bringup register block (core release + warm restart).
    bringup_hps_page: int = 0x7000
    bringup_hps_span: int = 0x40
    bringup_default_timeout_cycles: int = 5_000_000
    bringup_regs: tuple[BringupRegister, ...] = ()
    bringup_bitfields: tuple[BringupBitfield, ...] = ()
    bringup_fields: tuple[BringupField, ...] = ()
    bringup_enums: tuple[BringupEnum, ...] = ()
    #: UART serial timing parameters derived from ``core_clock_hz``.
    uart_target_baud: int = 115_200
    uart_oversample: int = 16
    uart_max_baud_error_ppm: int = 30_000
    #: little-endian u64 field offsets inside the handoff record / result area.
    handoff_fields: tuple[MboxRegister, ...] = ()
    result_fields: tuple[MboxRegister, ...] = ()
    #: Kernel-managed HPS<->core shared IPC window inside ``reserved``.
    ipc: Region = Region("ipc", 0x5000, 0x3000)
    #: Dedicated M-mode monitor -> S-mode kernel SPSC event queue + USB TX buffer inside ``reserved``.
    m2s_events: Region = Region("m2s_events", 0x4800, 0x800)
    m2s_events_magic: int = 0x3153324D52474E49  # "INGRM2S1" little-endian
    m2s_events_version: int = 1
    m2s_events_header_size: int = 0x80
    m2s_events_slot_count: int = 16
    m2s_events_slot_size: int = 64
    #: Mailbox doorbell command IDs stored in ``REQ_META[7:0]``.
    mailbox_cmd_boot: int = 1
    mailbox_cmd_ipc: int = 2
    mailbox_cmd_event: int = 3
    #: Boot mode flag bit inside ``REQ_META[31:8]`` (0 = legacy M-mode, 1 = S-mode).
    boot_flag_smode: int = 1
    #: OpenSBI M-mode firmware + DTB + S-mode kernel DDR3 handoff addresses.
    opensbi_fw_text_start: int = 0x8000_0000
    opensbi_dtb_addr: int = 0x801F_0000
    opensbi_jump_addr: int = 0x8020_0000
    #: Base RISC-V ISA (``riscv,isa-base``) advertised in ``/cpus/cpu@0``.
    cpu_isa_base: str = "rv64i"
    #: Canonical RISC-V ISA extension list (``riscv,isa-extensions``) in
    #: RISC-V Unprivileged Spec / Linux 6.12 DT binding order:
    #: single-letter base/extensions (i,m,a,c), multi-letter Z* grouped by
    #: base letter (Zi*, Zc*, Zb*) alphabetically within each group, then S*
    #: alphabetically (sstc, svpbmt, svvptc).
    cpu_isa_extensions: tuple[str, ...] = (
        "i",
        "m",
        "a",
        "c",
        "zicbom",
        "zicbop",
        "zicboz",
        "zicntr",
        "zicond",
        "zicsr",
        "zifencei",
        "zihintntl",
        "zihintpause",
        "zihpm",
        "zimop",
        "zcb",
        "zcmop",
        "zba",
        "zbb",
        "zbs",
        "sstc",
        "svpbmt",
        "svvptc",
    )
    #: Full canonical RISC-V ISA string (``riscv,isa``) advertised in ``/cpus/cpu@0``.
    cpu_isa_string: str = (
        "rv64imac_zicbom_zicbop_zicboz_zicntr_zicond_zicsr_zifencei_"
        "zihintntl_zihintpause_zihpm_zimop_zcb_zcmop_zba_zbb_zbs_sstc_svpbmt_svvptc"
    )

    def __post_init__(self) -> None:
        validate_platform_map(self)

    @property
    def ram(self) -> Region:
        """Compatibility alias for the shared on-chip BRAM window."""
        return self.bram

    @property
    def bram_hps_phys_base(self) -> int:
        return self.mailbox_hps_window_base + self.bram_hps_page

    @property
    def bram_hps_phys_end(self) -> int:
        return self.bram_hps_phys_base + self.bram.size

    @property
    def bram_hps_span(self) -> int:
        return self.bram.size

    @property
    def ddr_size(self) -> int:
        return self.ddr_core.size

    @property
    def ddr_window_log2(self) -> int:
        return self.ddr_core.size.bit_length() - 1

    @property
    def ddr_hps_phys_end(self) -> int:
        return self.ddr_hps_phys_base + self.ddr_core.size

    @property
    def ddr_f2sdram_word_base(self) -> int:
        """256-bit (32-byte) word base address on Cyclone V ``f2h_sdram0``."""
        return self.ddr_hps_phys_base >> self.cache_ctrl_line_log2

    @property
    def ddr_f2sdram_word_prefix(self) -> int:
        """High address prefix prepended to ``cache_ddr_address[window-1:line_log2]``."""
        return self.ddr_hps_phys_base >> self.ddr_window_log2

    def core_to_hps_ddr(self, core_addr: int, length: int = 1) -> int:
        """Translate a core DDR alias address (and span) to HPS physical DDR."""
        if length < 0:
            raise ValueError(f"DDR span length must be non-negative, got {length}")
        if core_addr < self.ddr_core.base or core_addr > self.ddr_core.end:
            raise ValueError(
                f"core address 0x{core_addr:x} outside DDR window "
                f"[0x{self.ddr_core.base:x}, 0x{self.ddr_core.end:x})"
            )
        if length == 0:
            if core_addr == self.ddr_core.end:
                return self.ddr_hps_phys_end
        elif core_addr + length > self.ddr_core.end:
            raise ValueError(
                f"core range [0x{core_addr:x}, 0x{core_addr + length:x}) exceeds DDR window "
                f"[0x{self.ddr_core.base:x}, 0x{self.ddr_core.end:x})"
            )
        return self.ddr_hps_phys_base + (core_addr - self.ddr_core.base)

    def hps_to_core_ddr(self, hps_phys: int, length: int = 1) -> int:
        """Translate an HPS physical DDR carveout address (and span) to core alias."""
        if length < 0:
            raise ValueError(f"DDR span length must be non-negative, got {length}")
        if hps_phys < self.ddr_hps_phys_base or hps_phys > self.ddr_hps_phys_end:
            raise ValueError(
                f"HPS physical address 0x{hps_phys:x} outside DDR carveout "
                f"[0x{self.ddr_hps_phys_base:x}, 0x{self.ddr_hps_phys_end:x})"
            )
        if length == 0:
            if hps_phys == self.ddr_hps_phys_end:
                return self.ddr_core.end
        elif hps_phys + length > self.ddr_hps_phys_end:
            raise ValueError(
                f"HPS range [0x{hps_phys:x}, 0x{hps_phys + length:x}) exceeds DDR carveout "
                f"[0x{self.ddr_hps_phys_base:x}, 0x{self.ddr_hps_phys_end:x})"
            )
        return self.ddr_core.base + (hps_phys - self.ddr_hps_phys_base)

    @property
    def boot_stack_top(self) -> int:
        """Initial bootloader SP (top of the boot region)."""
        return self.boot.end

    @property
    def m2s_events_slots_offset(self) -> int:
        """Byte offset of the 16-slot M->S SPSC event ring inside ``m2s_events``."""
        return self.m2s_events_header_size

    @property
    def m2s_usb_tx_buf_offset(self) -> int:
        """Byte offset of the uncached BRAM USB TX staging buffer inside ``m2s_events``."""
        return self.m2s_events_header_size + self.m2s_events_slot_count * self.m2s_events_slot_size

    @property
    def m2s_usb_tx_buf_base(self) -> int:
        """Core byte address of the uncached BRAM USB TX staging buffer."""
        return self.m2s_events.base + self.m2s_usb_tx_buf_offset

    @property
    def m2s_usb_tx_buf_size(self) -> int:
        """Capacity in bytes of the uncached BRAM USB TX staging buffer."""
        return self.m2s_events.size - self.m2s_usb_tx_buf_offset

    @property
    def payload_default_base(self) -> int:
        """Default HPS staging base for a raw payload image (core DDR alias)."""
        return self.payload.base

    @property
    def mailbox_hps_phys_base(self) -> int:
        return self.mailbox_hps_window_base + self.mailbox_hps_page

    @property
    def mailbox_hps_offset_in_bridge(self) -> int:
        """Byte offset inside the 1 MiB lightweight HPS-to-FPGA window."""
        return self.mailbox_hps_page

    @property
    def uart_end(self) -> int:
        return self.uart_core_base + self.uart_core_span

    @property
    def core_clock_mhz(self) -> float:
        """Core clock frequency in MHz."""
        return self.core_clock_hz / 1_000_000

    @property
    def core_pll_mhz_str(self) -> str:
        """Formatted MHz string for Platform Designer ``altera_pll``."""
        text = f"{self.core_clock_hz / 1_000_000:.6f}".rstrip("0")
        if text.endswith("."):
            text += "0"
        return text

    @property
    def clint_tick_hz(self) -> int:
        """CLINT ``MTIME`` counter frequency (1 tick per core clock cycle)."""
        return self.core_clock_hz

    @property
    def uart_baud_divisor(self) -> int:
        """Nearest integer 16x-oversampling baud divisor for ``core_clock_hz``."""
        denom = self.uart_oversample * self.uart_target_baud
        return (self.core_clock_hz + denom // 2) // denom

    @property
    def uart_clocks_per_bit(self) -> int:
        """Core clock cycles per UART 8N1 bit period."""
        return self.uart_oversample * self.uart_baud_divisor

    @property
    def uart_actual_baud(self) -> float:
        """Achieved UART baud rate with ``uart_baud_divisor``."""
        return self.core_clock_hz / self.uart_clocks_per_bit

    @property
    def uart_baud_error_ppm(self) -> int:
        """Absolute UART baud-rate error in parts per million."""
        return round(
            abs(self.uart_actual_baud - self.uart_target_baud)
            * 1_000_000
            / self.uart_target_baud
        )

    @property
    def clint_end(self) -> int:
        return self.clint_core_base + self.clint_core_span

    @property
    def plic_end(self) -> int:
        return self.plic_core_base + self.plic_core_span

    @property
    def hdmi_ctrl_end(self) -> int:
        return self.hdmi_ctrl_core_base + self.hdmi_ctrl_core_span

    @property
    def hdmi_pll_end(self) -> int:
        return self.hdmi_pll_core_base + self.hdmi_pll_core_span

    @property
    def hdmi_font_end(self) -> int:
        return self.hdmi_font_core_base + self.hdmi_font_core_span

    @property
    def hdmi_fb_end(self) -> int:
        return self.hdmi_fb_core_base + self.hdmi_fb_core_span

    @property
    def hdmi_caps(self) -> int:
        """CAPS read value for ``ingrid_hdmi``."""
        return (
            (self.hdmi_version & 0xFFFF)
            | (1 << 16)  # HAS_CELL_RAM
            | (0 << 17)  # HAS_DDR_FB (reserved for Phase 2)
            | (1 << 18)  # HAS_I2C_FSM
            | (1 << 19)  # HAS_PALETTE_RW
            | (1 << 20)  # HAS_FONT_RAM
            | (1 << 21)  # HAS_VAR_MODES
            | (1 << 22)  # HAS_PLL_RECONFIG
        )

    @property
    def hdmi_geometry(self) -> int:
        """GEOMETRY read value: {RING_ROWS[15:0], ROW_STRIDE[15:0], ROWS[15:0], COLS[15:0]}."""
        return (
            (self.hdmi_cols & 0xFFFF)
            | ((self.hdmi_rows & 0xFFFF) << 16)
            | ((self.hdmi_row_stride & 0xFFFF) << 32)
            | ((self.hdmi_ring_rows & 0xFFFF) << 48)
        )

    @property
    def hdmi_pixel_pll_mhz_str(self) -> str:
        """Formatted MHz string for Platform Designer ``hdmi_pll``."""
        text = f"{self.hdmi_pixel_clock_hz / 1_000_000:.6f}".rstrip("0")
        if text.endswith("."):
            text += "0"
        return text

    @property
    def cache_ctrl_end(self) -> int:
        return self.cache_ctrl_core_base + self.cache_ctrl_core_span

    @property
    def cache_ctrl_hps_phys_base(self) -> int:
        return self.mailbox_hps_window_base + self.cache_ctrl_hps_page

    @property
    def cache_ctrl_line_bytes(self) -> int:
        return 1 << self.cache_ctrl_line_log2

    @property
    def cache_ctrl_caps(self) -> int:
        """CAPS read value for ``ingrid_cache_ctrl`` (honest bypass reporting)."""
        return (
            (self.cache_ctrl_version & 0xFFFF)
            | ((1 if self.cache_ctrl_has_cache_storage else 0) << 16)
            | ((1 if self.cache_ctrl_unified_i_d else 0) << 17)
            | ((1 if self.cache_ctrl_has_drain else 0) << 18)
            | ((1 if self.cache_ctrl_has_inval_all else 0) << 19)
            | ((1 if self.cache_ctrl_has_writeback else 0) << 20)
            | ((self.cache_ctrl_line_log2 & 0xFF) << 24)
            | ((self.cache_ctrl_size_kib & 0xFFFF) << 32)
            | ((self.cache_ctrl_ways & 0xFF) << 48)
            | ((self.ddr_window_log2 & 0xFF) << 56)
        )

    @property
    def mailbox_hps_gic_spi(self) -> int:
        """ARM GIC SPI index (DT cell 1) for ``hps_0.f2h_irq0[slot]`` (base 40)."""
        return 40 + self.mailbox_hps_f2h_irq0_slot

    @property
    def mailbox_hps_gic_id(self) -> int:
        """Cyclone V GIC interrupt ID for ``hps_0.f2h_irq0[slot]`` (base 72)."""
        return 72 + self.mailbox_hps_f2h_irq0_slot

    @property
    def bringup_hps_phys_base(self) -> int:
        return self.mailbox_hps_window_base + self.bringup_hps_page

    @property
    def barrier_addr_bram(self) -> int:
        """32-bit core address used as the shared-BRAM write-commit barrier read."""
        return self.bram.base

    @property
    def barrier_addr_mbox(self) -> int:
        """32-bit core address used as the mailbox write-commit barrier read."""
        return self.mailbox_core_base + self.register("ID").offset

    @property
    def barrier_addr_uart(self) -> int:
        """32-bit core address used as the UART write-commit barrier read."""
        return self.uart_core_base + self.uart_register("STATUS").offset

    @property
    def barrier_addr_clint(self) -> int:
        """32-bit core address used as the CLINT write-commit barrier read."""
        return self.clint_core_base + self.clint_register("MSIP").offset

    @property
    def barrier_addr_cache_ctrl(self) -> int:
        """32-bit core address used as the cache-control write-commit barrier read."""
        return self.cache_ctrl_core_base + self.cache_ctrl_register("ID").offset

    @property
    def barrier_addr_plic(self) -> int:
        """32-bit core address used as the PLIC write-commit barrier read."""
        return self.plic_core_base + self.plic_register("PENDING").offset

    @property
    def barrier_addr_hdmi(self) -> int:
        """32-bit core address used as the HDMI write-commit barrier read."""
        return self.hdmi_ctrl_core_base + self.hdmi_register("ID").offset

    @property
    def mailbox_caps(self) -> int:
        """CAPS read value: version plus the implemented feature bits."""
        return (
            (self.mailbox_version & 0xFFFF)
            | (1 << 16)  # staging registers are shadow-latched at doorbell
            | (1 << 17)  # ACK is sequence-checked
            | (1 << 18)  # sticky OVERRUN diagnostic
            | (1 << 19)  # sticky ACK_ERROR diagnostic
            | (1 << 20)  # DOORBELL_COUNT present
            | ((1 << 21) if any(r.name == "HPS_NOTIFY" for r in self.mailbox_regs) else 0)
        )

    def register(self, name: str) -> MboxRegister:
        for register in self.mailbox_regs:
            if register.name == name:
                return register
        raise KeyError(name)

    def uart_register(self, name: str) -> UartRegister:
        for register in self.uart_regs:
            if register.name == name:
                return register
        raise KeyError(name)

    def clint_register(self, name: str) -> ClintRegister:
        for register in self.clint_regs:
            if register.name == name:
                return register
        raise KeyError(name)

    def plic_register(self, name: str) -> PlicRegister:
        for register in self.plic_regs:
            if register.name == name:
                return register
        raise KeyError(name)

    def hdmi_register(self, name: str) -> HdmiRegister:
        for register in self.hdmi_regs:
            if register.name == name:
                return register
        raise KeyError(name)

    def cache_ctrl_register(self, name: str) -> CacheCtrlRegister:
        for register in self.cache_ctrl_regs:
            if register.name == name:
                return register
        raise KeyError(name)

    def bringup_register(self, name: str) -> BringupRegister:
        for register in self.bringup_regs:
            if register.name == name:
                return register
        raise KeyError(name)


def _aligned(value: int, alignment: int) -> bool:
    return value % alignment == 0


def _is_power_of_two(value: int) -> bool:
    return value > 0 and (value & (value - 1)) == 0


def _ranges_overlap(base_a: int, size_a: int, base_b: int, size_b: int) -> bool:
    return base_a < base_b + size_b and base_b < base_a + size_a


def validate_platform_map(cfg: PlatformMapConfig) -> None:
    bram, boot, reserved = cfg.bram, cfg.boot, cfg.reserved
    ddr_core, payload = cfg.ddr_core, cfg.payload
    u32_limit = 1 << 32

    # --- Shared BRAM (boot + reserved: handoff, result, ipc) -------------
    if not _is_power_of_two(bram.size):
        raise ValueError("BRAM size must be a positive power of two")
    if bram.base < 0 or bram.end > u32_limit:
        raise ValueError("BRAM window must fit inside the 32-bit core address space")
    if not _aligned(bram.base, 8):
        raise ValueError("BRAM base must be 8-byte aligned")
    if boot.base != bram.base:
        raise ValueError("boot region must start at the BRAM base (core reset address)")
    if reserved.base != boot.end:
        raise ValueError("reserved region must start where the boot region ends")
    if reserved.end != bram.end:
        raise ValueError("reserved region must end at the BRAM end")
    for region in (boot, reserved):
        if region.size <= 0:
            raise ValueError(f"{region.name} region must be non-empty")
        if not _aligned(region.base, 8) or not _aligned(region.size, 8):
            raise ValueError(f"{region.name} region must be 8-byte aligned")

    for region in (cfg.handoff, cfg.result, cfg.m2s_events, cfg.ipc):
        if region.size <= 0:
            raise ValueError(f"{region.name} region must be non-empty")
        if region.base < reserved.base or region.end > reserved.end:
            raise ValueError(f"{region.name} must lie inside the reserved region")
        if not _aligned(region.base, 8) or not _aligned(region.size, 8):
            raise ValueError(f"{region.name} must be 8-byte aligned")
    if cfg.handoff.end > cfg.result.base:
        raise ValueError("handoff and result areas must not overlap")
    if cfg.result.end > cfg.m2s_events.base:
        raise ValueError("result and m2s_events areas must not overlap")
    if cfg.m2s_events.end > cfg.ipc.base:
        raise ValueError("m2s_events and ipc areas must not overlap")
    if not _is_power_of_two(cfg.m2s_events_slot_count):
        raise ValueError("m2s_events slot_count must be a positive power of two")
    if cfg.m2s_events_slot_size < 64 or not _aligned(cfg.m2s_events_slot_size, 8):
        raise ValueError("m2s_events slot_size must be at least 64 bytes and 8-byte aligned")
    if cfg.m2s_events_header_size < 0x70 or not _aligned(cfg.m2s_events_header_size, 8):
        raise ValueError("m2s_events header_size must be at least 0x70 bytes and 8-byte aligned")
    if cfg.m2s_usb_tx_buf_size <= 0:
        raise ValueError("m2s_events region must leave positive space for USB_TX_BUF")
    cmds = (cfg.mailbox_cmd_boot, cfg.mailbox_cmd_ipc, cfg.mailbox_cmd_event)
    if len(set(cmds)) != len(cmds) or any(not (1 <= c <= 0xFF) for c in cmds):
        raise ValueError("mailbox command IDs must be unique values in 1..255")
    for region, fields in ((cfg.handoff, cfg.handoff_fields), (cfg.result, cfg.result_fields)):
        for field in fields:
            if not _aligned(field.offset, 8) or field.offset + 8 > region.size:
                raise ValueError(
                    f"{region.name} field {field.name} must be an 8-byte field inside the region"
                )

    # --- DDR3 main memory (core alias + HPS physical carveout + payload) --
    if not _is_power_of_two(ddr_core.size):
        raise ValueError("DDR size must be a positive power of two")
    if not 3 <= cfg.cache_ctrl_line_log2 <= 12:
        raise ValueError("cache line log2 must be in 3..12 (8 B..4 KiB)")
    line_bytes = 1 << cfg.cache_ctrl_line_log2
    if ddr_core.size < line_bytes:
        raise ValueError("DDR size must be at least one cache/bus line")
    if ddr_core.base < 0 or ddr_core.end > u32_limit:
        raise ValueError("DDR core window must fit inside the 32-bit core physical address space")
    if not _aligned(ddr_core.base, ddr_core.size):
        raise ValueError("DDR core base must be naturally aligned to DDR size")
    if cfg.ddr_hps_phys_base < 0 or cfg.ddr_hps_phys_end > u32_limit:
        raise ValueError("DDR HPS physical carveout must fit inside the 32-bit HPS SDRAM space")
    if not _aligned(cfg.ddr_hps_phys_base, ddr_core.size):
        raise ValueError("DDR HPS physical base must be naturally aligned to DDR size")
    if payload.size <= 0:
        raise ValueError("payload region must be non-empty")
    if not _aligned(payload.base, 8) or not _aligned(payload.size, 8):
        raise ValueError("payload region must be 8-byte aligned")
    if payload.base < ddr_core.base or payload.end > ddr_core.end:
        raise ValueError("payload region must lie inside the DDR core window")
    if _ranges_overlap(bram.base, bram.size, ddr_core.base, ddr_core.size):
        raise ValueError("DDR core window must not overlap the BRAM window")

    # --- Core-side MMIO windows (non-overlapping with BRAM, DDR, each other)
    if not _aligned(cfg.mailbox_core_base, 8):
        raise ValueError("mailbox core view must be 8-byte aligned")
    if not _is_power_of_two(cfg.mailbox_core_span):
        raise ValueError("mailbox core span must be a positive power of two")
    if cfg.mailbox_core_base < 0 or cfg.mailbox_core_base + cfg.mailbox_core_span > u32_limit:
        raise ValueError("mailbox core view must fit in 32-bit physical space")

    if not _aligned(cfg.uart_core_base, 8):
        raise ValueError("UART core view must be 8-byte aligned")
    if not _is_power_of_two(cfg.uart_core_span):
        raise ValueError("UART core span must be a positive power of two")
    if cfg.uart_core_base < 0 or cfg.uart_end > u32_limit:
        raise ValueError("UART core view must fit in 32-bit physical space")

    if not _aligned(cfg.clint_core_base, 8):
        raise ValueError("CLINT core view must be 8-byte aligned")
    if not _is_power_of_two(cfg.clint_core_span):
        raise ValueError("CLINT core span must be a positive power of two")
    if cfg.clint_core_base < 0 or cfg.clint_end > u32_limit:
        raise ValueError("CLINT core view must fit in 32-bit physical space")

    if not _aligned(cfg.cache_ctrl_core_base, 8):
        raise ValueError("cache_ctrl core view must be 8-byte aligned")
    if not _is_power_of_two(cfg.cache_ctrl_core_span):
        raise ValueError("cache_ctrl core span must be a positive power of two")
    if cfg.cache_ctrl_core_base < 0 or cfg.cache_ctrl_end > u32_limit:
        raise ValueError("cache_ctrl core view must fit in 32-bit physical space")

    if not _is_power_of_two(cfg.plic_core_span):
        raise ValueError("PLIC core span must be a positive power of two")
    if not _aligned(cfg.plic_core_base, cfg.plic_core_span):
        raise ValueError("PLIC core base must be naturally aligned to PLIC span (NAPOT)")
    if cfg.plic_core_base < 0 or cfg.plic_end > u32_limit:
        raise ValueError("PLIC core view must fit in 32-bit physical space")

    if not _aligned(cfg.hdmi_ctrl_core_base, 8):
        raise ValueError("HDMI ctrl core view must be 8-byte aligned")
    if not _is_power_of_two(cfg.hdmi_ctrl_core_span):
        raise ValueError("HDMI ctrl core span must be a positive power of two")
    if not _aligned(cfg.hdmi_ctrl_core_base, cfg.hdmi_ctrl_core_span):
        raise ValueError("HDMI ctrl core base must be naturally aligned to its span")
    if cfg.hdmi_ctrl_core_base < 0 or cfg.hdmi_ctrl_end > u32_limit:
        raise ValueError("HDMI ctrl core view must fit in 32-bit physical space")

    if not _is_power_of_two(cfg.hdmi_pll_core_span):
        raise ValueError("HDMI PLL reconfig span must be a positive power of two")
    if not _aligned(cfg.hdmi_pll_core_base, cfg.hdmi_pll_core_span):
        raise ValueError("HDMI PLL reconfig base must be naturally aligned to its span")
    if cfg.hdmi_pll_core_base < 0 or cfg.hdmi_pll_end > u32_limit:
        raise ValueError("HDMI PLL reconfig view must fit in 32-bit physical space")

    if not _is_power_of_two(cfg.hdmi_font_core_span):
        raise ValueError("HDMI font RAM span must be a positive power of two")
    if not _aligned(cfg.hdmi_font_core_base, cfg.hdmi_font_core_span):
        raise ValueError("HDMI font RAM base must be naturally aligned to its span")
    if cfg.hdmi_font_core_base < 0 or cfg.hdmi_font_end > u32_limit:
        raise ValueError("HDMI font RAM view must fit in 32-bit physical space")

    if not _is_power_of_two(cfg.hdmi_fb_core_span):
        raise ValueError("HDMI framebuffer span must be a positive power of two")
    if not _aligned(cfg.hdmi_fb_core_base, cfg.hdmi_fb_core_span):
        raise ValueError("HDMI framebuffer base must be naturally aligned to its span")
    if cfg.hdmi_fb_core_base < 0 or cfg.hdmi_fb_end > u32_limit:
        raise ValueError("HDMI framebuffer view must fit in 32-bit physical space")

    core_windows = (
        ("BRAM", bram.base, bram.size),
        ("DDR", ddr_core.base, ddr_core.size),
        ("mailbox", cfg.mailbox_core_base, cfg.mailbox_core_span),
        ("UART", cfg.uart_core_base, cfg.uart_core_span),
        ("CLINT", cfg.clint_core_base, cfg.clint_core_span),
        ("cache_ctrl", cfg.cache_ctrl_core_base, cfg.cache_ctrl_core_span),
        ("PLIC", cfg.plic_core_base, cfg.plic_core_span),
        ("HDMI_CTRL", cfg.hdmi_ctrl_core_base, cfg.hdmi_ctrl_core_span),
        ("HDMI_PLL", cfg.hdmi_pll_core_base, cfg.hdmi_pll_core_span),
        ("HDMI_FONT", cfg.hdmi_font_core_base, cfg.hdmi_font_core_span),
        ("HDMI_FB", cfg.hdmi_fb_core_base, cfg.hdmi_fb_core_span),
    )
    for idx, (name_a, base_a, span_a) in enumerate(core_windows):
        for name_b, base_b, span_b in core_windows[idx + 1:]:
            if _ranges_overlap(base_a, span_a, base_b, span_b):
                raise ValueError(
                    f"{name_b} core view must not overlap the {name_a} window"
                )

    # --- Lightweight HPS-to-FPGA bridge windows (1 MiB window) -----------
    window_size = 1 << 20  # lightweight HPS-to-FPGA window (1 MiB)
    if not _aligned(cfg.mailbox_hps_window_base, 0x1000):
        raise ValueError("HPS lightweight window base must be 4 KiB aligned")

    if not _aligned(cfg.bram_hps_page, 0x1000):
        raise ValueError("BRAM HPS page must be 4 KiB aligned for uio mmap")
    if cfg.bram_hps_page < 0 or cfg.bram_hps_page + bram.size > window_size:
        raise ValueError("BRAM HPS window must fit inside the 1 MiB bridge window")

    if not _aligned(cfg.mailbox_hps_page, 0x1000):
        raise ValueError("mailbox HPS page must be 4 KiB aligned for uio mmap")
    if cfg.mailbox_hps_span <= 0 or cfg.mailbox_hps_span > 0x1000:
        raise ValueError("mailbox HPS span must be non-zero and at most one page")
    if cfg.mailbox_hps_page < 0 or cfg.mailbox_hps_page + cfg.mailbox_hps_span > window_size:
        raise ValueError("mailbox HPS window must fit inside the 1 MiB bridge window")

    if not _aligned(cfg.cache_ctrl_hps_page, 0x1000):
        raise ValueError("cache_ctrl HPS page must be 4 KiB aligned for uio mmap")
    if cfg.cache_ctrl_hps_span <= 0 or cfg.cache_ctrl_hps_span > 0x1000:
        raise ValueError("cache_ctrl HPS span must be non-zero and at most one page")
    if (
        cfg.cache_ctrl_hps_page < 0
        or cfg.cache_ctrl_hps_page + cfg.cache_ctrl_hps_span > window_size
    ):
        raise ValueError("cache_ctrl HPS window must fit inside the 1 MiB bridge window")

    if not _aligned(cfg.bringup_hps_page, 4):
        raise ValueError("bringup HPS offset must be 4-byte aligned")
    if not _is_power_of_two(cfg.bringup_hps_span):
        raise ValueError("bringup HPS span must be a positive power of two")
    if cfg.bringup_hps_span > 0x1000:
        raise ValueError("bringup HPS span must be at most one page")
    if cfg.bringup_hps_page < 0 or cfg.bringup_hps_page + cfg.bringup_hps_span > window_size:
        raise ValueError("bringup HPS window must fit inside the 1 MiB bridge window")

    hps_lw_windows = (
        ("BRAM", cfg.bram_hps_page, bram.size),
        ("mailbox", cfg.mailbox_hps_page, cfg.mailbox_hps_span),
        ("bringup", cfg.bringup_hps_page, cfg.bringup_hps_span),
        ("cache_ctrl", cfg.cache_ctrl_hps_page, cfg.cache_ctrl_hps_span),
    )
    for idx, (name_a, base_a, span_a) in enumerate(hps_lw_windows):
        for name_b, base_b, span_b in hps_lw_windows[idx + 1:]:
            if _ranges_overlap(base_a, span_a, base_b, span_b):
                raise ValueError(
                    f"{name_b} HPS window must not overlap the {name_a} HPS window"
                )

    # --- Mailbox registers -----------------------------------------------
    names = [register.name for register in cfg.mailbox_regs]
    offsets = [register.offset for register in cfg.mailbox_regs]
    if len(set(names)) != len(names):
        raise ValueError("mailbox register names must be unique")
    if len(set(offsets)) != len(offsets):
        raise ValueError("mailbox register offsets must be unique")
    for register in cfg.mailbox_regs:
        if not _aligned(register.offset, 8):
            raise ValueError(f"mailbox register {register.name} must be 8-byte aligned")
        if register.offset + 8 > cfg.mailbox_core_span:
            raise ValueError(f"mailbox register {register.name} exceeds the core span")

    # --- UART registers & timing -----------------------------------------
    uart_reg_names = [register.name for register in cfg.uart_regs]
    uart_reg_offsets = [register.offset for register in cfg.uart_regs]
    if len(set(uart_reg_names)) != len(uart_reg_names):
        raise ValueError("UART register names must be unique")
    if len(set(uart_reg_offsets)) != len(uart_reg_offsets):
        raise ValueError("UART register offsets must be unique")
    if not cfg.uart_regs:
        raise ValueError("UART register map must be non-empty")
    for register in cfg.uart_regs:
        if not _aligned(register.offset, 8):
            raise ValueError(f"UART register {register.name} must be 8-byte aligned")
        if register.offset + 8 > cfg.uart_core_span:
            raise ValueError(f"UART register {register.name} exceeds the core span")
        if register.access not in {"ro", "rw", "wo", "w1c"}:
            raise ValueError(
                f"UART register {register.name} has unsupported access {register.access!r}"
            )
    uart_reg_by_name = {register.name: register for register in cfg.uart_regs}
    seen_bitfields: set[tuple[str, str]] = set()
    for field in cfg.uart_bitfields:
        if field.register not in uart_reg_by_name:
            raise ValueError(
                f"UART bitfield {field.name} refers to unknown register {field.register}"
            )
        if not 0 <= field.bit < 64:
            raise ValueError(f"UART bitfield {field.register}.{field.name} outside 0..63")
        key = (field.register, field.name)
        if key in seen_bitfields:
            raise ValueError(f"duplicate UART bitfield {field.register}.{field.name}")
        seen_bitfields.add(key)

    if cfg.core_clock_hz <= 0:
        raise ValueError("core clock frequency must be positive")
    if cfg.uart_target_baud <= 0:
        raise ValueError("UART target baud rate must be positive")
    if cfg.uart_oversample <= 0:
        raise ValueError("UART oversampling factor must be positive")
    if cfg.uart_max_baud_error_ppm < 0:
        raise ValueError("UART max baud error tolerance must be non-negative")
    divisor = cfg.uart_baud_divisor
    if not 1 <= divisor <= 0xFFFF:
        raise ValueError(
            f"UART baud divisor {divisor} derived from {cfg.core_clock_hz} Hz / "
            f"({cfg.uart_oversample} * {cfg.uart_target_baud}) does not fit in uint16"
        )
    if cfg.uart_baud_error_ppm > cfg.uart_max_baud_error_ppm:
        raise ValueError(
            f"UART baud error {cfg.uart_baud_error_ppm / 10_000:.2f}% "
            f"(divisor={divisor}, actual={cfg.uart_actual_baud:.1f} baud vs "
            f"target={cfg.uart_target_baud} baud at {cfg.core_clock_hz} Hz) "
            f"exceeds tolerance {cfg.uart_max_baud_error_ppm / 10_000:.2f}%"
        )

    # --- CLINT registers -------------------------------------------------
    clint_reg_names = [register.name for register in cfg.clint_regs]
    clint_reg_offsets = [register.offset for register in cfg.clint_regs]
    if len(set(clint_reg_names)) != len(clint_reg_names):
        raise ValueError("CLINT register names must be unique")
    if len(set(clint_reg_offsets)) != len(clint_reg_offsets):
        raise ValueError("CLINT register offsets must be unique")
    if not cfg.clint_regs:
        raise ValueError("CLINT register map must be non-empty")
    for register in cfg.clint_regs:
        if not _aligned(register.offset, 8):
            raise ValueError(f"CLINT register {register.name} must be 8-byte aligned")
        if register.offset + 8 > cfg.clint_core_span:
            raise ValueError(f"CLINT register {register.name} exceeds the core span")
        if register.access not in {"ro", "rw", "wo", "w1c"}:
            raise ValueError(
                f"CLINT register {register.name} has unsupported access {register.access!r}"
            )
    clint_reg_by_name = {register.name: register for register in cfg.clint_regs}
    seen_clint_bitfields: set[tuple[str, str]] = set()
    for field in cfg.clint_bitfields:
        if field.register not in clint_reg_by_name:
            raise ValueError(
                f"CLINT bitfield {field.name} refers to unknown register {field.register}"
            )
        if not 0 <= field.bit < 64:
            raise ValueError(f"CLINT bitfield {field.register}.{field.name} outside 0..63")
        key = (field.register, field.name)
        if key in seen_clint_bitfields:
            raise ValueError(f"duplicate CLINT bitfield {field.register}.{field.name}")
        seen_clint_bitfields.add(key)

    # --- Cache/DDR control registers -------------------------------------
    if not 1 <= cfg.cache_ctrl_version <= 0xFFFF:
        raise ValueError("cache_ctrl version must fit in 16 bits")
    if not 0x100000000 <= cfg.cache_ctrl_id < (1 << 64):
        raise ValueError("cache_ctrl ID must be a nonzero 64-bit value")
    if not 0 <= cfg.cache_ctrl_size_kib <= 0xFFFF:
        raise ValueError("cache_ctrl size_kib must fit in 16 bits")
    if not 0 <= cfg.cache_ctrl_ways <= 0xFF:
        raise ValueError("cache_ctrl ways must fit in 8 bits")
    if not cfg.cache_ctrl_has_cache_storage:
        if cfg.cache_ctrl_size_kib != 0 or cfg.cache_ctrl_ways != 0 or cfg.cache_ctrl_has_writeback:
            raise ValueError(
                "bypass cache_ctrl (has_cache_storage=False) must report "
                "size_kib=0, ways=0, has_writeback=False"
            )
    cache_reg_names = [register.name for register in cfg.cache_ctrl_regs]
    cache_reg_offsets = [register.offset for register in cfg.cache_ctrl_regs]
    if len(set(cache_reg_names)) != len(cache_reg_names):
        raise ValueError("cache_ctrl register names must be unique")
    if len(set(cache_reg_offsets)) != len(cache_reg_offsets):
        raise ValueError("cache_ctrl register offsets must be unique")
    if not cfg.cache_ctrl_regs:
        raise ValueError("cache_ctrl register map must be non-empty")
    for register in cfg.cache_ctrl_regs:
        if not _aligned(register.offset, 8):
            raise ValueError(f"cache_ctrl register {register.name} must be 8-byte aligned")
        if register.offset + 8 > cfg.cache_ctrl_core_span:
            raise ValueError(f"cache_ctrl register {register.name} exceeds the core span")
        if register.access not in {"ro", "rw", "wo", "w1c", "rw1c"}:
            raise ValueError(
                f"cache_ctrl register {register.name} has unsupported access {register.access!r}"
            )
    cache_reg_by_name = {register.name: register for register in cfg.cache_ctrl_regs}
    seen_cache_bitfields: set[tuple[str, str]] = set()
    for field in cfg.cache_ctrl_bitfields:
        if field.register not in cache_reg_by_name:
            raise ValueError(
                f"cache_ctrl bitfield {field.name} refers to unknown register {field.register}"
            )
        if not 0 <= field.bit < 64:
            raise ValueError(f"cache_ctrl bitfield {field.register}.{field.name} outside 0..63")
        key = (field.register, field.name)
        if key in seen_cache_bitfields:
            raise ValueError(f"duplicate cache_ctrl bitfield {field.register}.{field.name}")
        seen_cache_bitfields.add(key)
    seen_cache_fields: set[tuple[str, str]] = set()
    for field in cfg.cache_ctrl_fields:
        if field.register not in cache_reg_by_name:
            raise ValueError(
                f"cache_ctrl field {field.name} refers to unknown register {field.register}"
            )
        if (
            not 0 <= field.shift < 64
            or field.mask <= 0
            or (field.mask << field.shift) >= (1 << 64)
        ):
            raise ValueError(
                f"cache_ctrl field {field.register}.{field.name} does not fit in 64 bits"
            )
        key = (field.register, field.name)
        if key in seen_cache_fields:
            raise ValueError(f"duplicate cache_ctrl field {field.register}.{field.name}")
        seen_cache_fields.add(key)

    # --- Mailbox HPS IRQ & Bring-up registers ----------------------------
    if not 0 <= cfg.mailbox_hps_f2h_irq0_slot < 32:
        raise ValueError("mailbox HPS f2h_irq0 slot must be in 0..31")
    if cfg.mailbox_hps_irq_trigger not in {1, 2, 3, 4, 8}:
        raise ValueError(
            f"mailbox HPS IRQ trigger {cfg.mailbox_hps_irq_trigger} is not a valid Linux IRQ_TYPE_* value"
        )

    if not 1 <= cfg.bringup_default_timeout_cycles <= 0xFFFF_FFFF:
        raise ValueError("bringup default timeout cycles must fit in uint32 and be positive")

    bringup_reg_names = [register.name for register in cfg.bringup_regs]
    bringup_reg_offsets = [register.offset for register in cfg.bringup_regs]
    if len(set(bringup_reg_names)) != len(bringup_reg_names):
        raise ValueError("bringup register names must be unique")
    if len(set(bringup_reg_offsets)) != len(bringup_reg_offsets):
        raise ValueError("bringup register offsets must be unique")
    for register in cfg.bringup_regs:
        if not _aligned(register.offset, 4):
            raise ValueError(f"bringup register {register.name} must be 4-byte aligned")
        if register.offset + 4 > cfg.bringup_hps_span:
            raise ValueError(f"bringup register {register.name} exceeds the bringup span")
        if register.access not in {"ro", "rw", "wo", "w1c", "rw1c"}:
            raise ValueError(
                f"bringup register {register.name} has unsupported access {register.access!r}"
            )
    bringup_reg_by_name = {register.name: register for register in cfg.bringup_regs}
    seen_bringup_bitfields: set[tuple[str, str]] = set()
    for field in cfg.bringup_bitfields:
        if field.register not in bringup_reg_by_name:
            raise ValueError(
                f"bringup bitfield {field.name} refers to unknown register {field.register}"
            )
        if not 0 <= field.bit < 32:
            raise ValueError(f"bringup bitfield {field.register}.{field.name} outside 0..31")
        key = (field.register, field.name)
        if key in seen_bringup_bitfields:
            raise ValueError(f"duplicate bringup bitfield {field.register}.{field.name}")
        seen_bringup_bitfields.add(key)
    seen_bringup_fields: set[tuple[str, str]] = set()
    for field in cfg.bringup_fields:
        if field.register not in bringup_reg_by_name:
            raise ValueError(
                f"bringup field {field.name} refers to unknown register {field.register}"
            )
        if not 0 <= field.shift < 32 or field.mask <= 0 or (field.mask << field.shift) > 0xFFFF_FFFF:
            raise ValueError(f"bringup field {field.register}.{field.name} does not fit in 32 bits")
        key = (field.register, field.name)
        if key in seen_bringup_fields:
            raise ValueError(f"duplicate bringup field {field.register}.{field.name}")
        seen_bringup_fields.add(key)
    seen_enum_names: set[tuple[str, str]] = set()
    seen_enum_values: set[tuple[str, int]] = set()
    for entry in cfg.bringup_enums:
        max_val = 16 if entry.group == "DRAIN_STAGE" else 8
        if not 0 <= entry.value < max_val:
            raise ValueError(
                f"bringup enum {entry.group}.{entry.name} outside range 0..{max_val - 1}"
            )
        name_key = (entry.group, entry.name)
        val_key = (entry.group, entry.value)
        if name_key in seen_enum_names:
            raise ValueError(f"duplicate bringup enum {entry.group}.{entry.name}")
        if val_key in seen_enum_values:
            raise ValueError(f"duplicate bringup enum value {entry.group}={entry.value}")
        seen_enum_names.add(name_key)
        seen_enum_values.add(val_key)

    # --- PLIC registers & interrupt source assignments -------------------
    if not 2 <= cfg.plic_num_sources <= 31:
        raise ValueError("PLIC num_sources must be in 2..31")
    if cfg.plic_num_contexts < 2:
        raise ValueError("PLIC num_contexts must be at least 2 (M-mode and S-mode)")
    if not 1 <= cfg.plic_max_priority <= 7:
        raise ValueError("PLIC max_priority must be in 1..7 (3-bit priority)")
    if not 1 <= cfg.plic_irq_mailbox <= cfg.plic_num_sources:
        raise ValueError("PLIC mailbox IRQ source ID out of range 1..plic_num_sources")
    if not 1 <= cfg.plic_irq_uart <= cfg.plic_num_sources:
        raise ValueError("PLIC UART IRQ source ID out of range 1..plic_num_sources")
    if not 1 <= cfg.plic_irq_hdmi <= cfg.plic_num_sources:
        raise ValueError("PLIC HDMI IRQ source ID out of range 1..plic_num_sources")
    if len({cfg.plic_irq_mailbox, cfg.plic_irq_uart, cfg.plic_irq_hdmi}) != 3:
        raise ValueError("PLIC mailbox, UART, and HDMI IRQ source IDs must be distinct")

    plic_reg_names = [register.name for register in cfg.plic_regs]
    plic_reg_offsets = [register.offset for register in cfg.plic_regs]
    if len(set(plic_reg_names)) != len(plic_reg_names):
        raise ValueError("PLIC register names must be unique")
    if len(set(plic_reg_offsets)) != len(plic_reg_offsets):
        raise ValueError("PLIC register offsets must be unique")
    if not cfg.plic_regs:
        raise ValueError("PLIC register map must be non-empty")
    for register in cfg.plic_regs:
        if not _aligned(register.offset, 4):
            raise ValueError(f"PLIC register {register.name} must be 4-byte aligned")
        if register.offset + 4 > cfg.plic_core_span:
            raise ValueError(f"PLIC register {register.name} exceeds the core span")
        if register.access not in {"ro", "rw", "wo"}:
            raise ValueError(
                f"PLIC register {register.name} has unsupported access {register.access!r}"
            )
    plic_reg_by_name = {register.name: register for register in cfg.plic_regs}

    # --- HDMI control registers & geometry -------------------------------
    if cfg.hdmi_pixel_clock_hz <= 0:
        raise ValueError("HDMI pixel clock frequency must be positive")
    if cfg.hdmi_row_stride < cfg.hdmi_cols or not _is_power_of_two(cfg.hdmi_row_stride):
        raise ValueError("HDMI row stride must be a power of two >= hdmi_cols")
    if cfg.hdmi_ring_rows < cfg.hdmi_rows or not _is_power_of_two(cfg.hdmi_ring_rows):
        raise ValueError("HDMI ring rows must be a power of two >= hdmi_rows")
    if cfg.hdmi_row_stride * cfg.hdmi_ring_rows * 2 != cfg.hdmi_fb_core_span:
        raise ValueError("HDMI framebuffer span must equal ring_rows * row_stride * 2 bytes")
    if cfg.hdmi_font_glyphs <= 0 or not _is_power_of_two(cfg.hdmi_font_glyphs):
        raise ValueError("HDMI font glyphs must be a positive power of two")
    if cfg.hdmi_font_height <= 0 or not _is_power_of_two(cfg.hdmi_font_height):
        raise ValueError("HDMI font height must be a positive power of two")
    if cfg.hdmi_font_glyphs * cfg.hdmi_font_height != cfg.hdmi_font_core_span:
        raise ValueError("HDMI font RAM span must equal font_glyphs * font_height bytes")
    hdmi_reg_names = [register.name for register in cfg.hdmi_regs]
    hdmi_reg_offsets = [register.offset for register in cfg.hdmi_regs]
    if len(set(hdmi_reg_names)) != len(hdmi_reg_names):
        raise ValueError("HDMI register names must be unique")
    if len(set(hdmi_reg_offsets)) != len(hdmi_reg_offsets):
        raise ValueError("HDMI register offsets must be unique")
    for register in cfg.hdmi_regs:
        if not _aligned(register.offset, 8):
            raise ValueError(f"HDMI register {register.name} must be 8-byte aligned")
        if register.offset + 8 > cfg.hdmi_ctrl_core_span:
            raise ValueError(f"HDMI register {register.name} exceeds the HDMI ctrl span")
        if register.access not in {"ro", "rw", "wo", "w1c"}:
            raise ValueError(
                f"HDMI register {register.name} has unsupported access {register.access!r}"
            )
    hdmi_reg_by_name = {register.name: register for register in cfg.hdmi_regs}
    seen_hdmi_bitfields: set[tuple[str, str]] = set()
    for field in cfg.hdmi_bitfields:
        if field.register not in hdmi_reg_by_name:
            raise ValueError(
                f"HDMI bitfield {field.name} refers to unknown register {field.register}"
            )
        if not 0 <= field.bit < 64:
            raise ValueError(f"HDMI bitfield {field.register}.{field.name} outside 0..63")
        key = (field.register, field.name)
        if key in seen_hdmi_bitfields:
            raise ValueError(f"duplicate HDMI bitfield {field.register}.{field.name}")
        seen_hdmi_bitfields.add(key)

    pll_reg_names = [r.name for r in cfg.hdmi_pll_regs]
    pll_reg_offsets = [r.offset for r in cfg.hdmi_pll_regs]
    if len(set(pll_reg_names)) != len(pll_reg_names):
        raise ValueError("HDMI PLL register names must be unique")
    if len(set(pll_reg_offsets)) != len(pll_reg_offsets):
        raise ValueError("HDMI PLL register offsets must be unique")
    for reg in cfg.hdmi_pll_regs:
        if not _aligned(reg.offset, 4):
            raise ValueError(f"HDMI PLL register {reg.name} must be 4-byte aligned")
        if reg.offset + 4 > cfg.hdmi_pll_core_span:
            raise ValueError(f"HDMI PLL register {reg.name} exceeds HDMI PLL span")
        if reg.access not in {"ro", "rw", "wo"}:
            raise ValueError(f"HDMI PLL register {reg.name} has unsupported access {reg.access!r}")

    seen_preset_ids: set[int] = set()
    seen_preset_names: set[str] = set()
    for preset in cfg.hdmi_mode_presets:
        if preset.preset_id in seen_preset_ids:
            raise ValueError(f"duplicate HDMI mode preset_id {preset.preset_id}")
        if preset.name in seen_preset_names:
            raise ValueError(f"duplicate HDMI mode preset name {preset.name}")
        seen_preset_ids.add(preset.preset_id)
        seen_preset_names.add(preset.name)
        if not (0 < preset.h_active < preset.h_sync_start < preset.h_sync_end < preset.h_total <= 4095):
            raise ValueError(f"HDMI preset {preset.name} has invalid horizontal timing")
        if not (0 < preset.v_active < preset.v_sync_start < preset.v_sync_end < preset.v_total <= 2047):
            raise ValueError(f"HDMI preset {preset.name} has invalid vertical timing")
        if not (0 <= preset.avi_vic <= 127):
            raise ValueError(f"HDMI preset {preset.name} AVI VIC out of range 0..127")
        vco = preset.vco_hz(50_000_000)
        if not (600_000_000.0 <= vco <= 1_300_000_000.0):
            raise ValueError(f"HDMI preset {preset.name} VCO {vco / 1e6:.3f} MHz outside Cyclone V 600..1300 MHz")
        actual = preset.actual_pixel_clock_hz(50_000_000)
        err_ppm = abs(actual - preset.pixel_clock_hz) * 1e6 / preset.pixel_clock_hz
        if err_ppm > 100.0:
            raise ValueError(f"HDMI preset {preset.name} PLL error {err_ppm:.2f} ppm exceeds 100 ppm")

    # --- Barrier target existence checks ---------------------------------
    for reg_name in ("ID",):
        if reg_name not in names:
            raise ValueError(f"mailbox register map must define {reg_name} for barrier reads")
    if "STATUS" not in uart_reg_by_name:
        raise ValueError("UART register map must define STATUS for barrier reads")
    if "MSIP" not in clint_reg_by_name:
        raise ValueError("CLINT register map must define MSIP for barrier reads")
    if "ID" not in cache_reg_by_name:
        raise ValueError("cache_ctrl register map must define ID for barrier reads")
    if "PENDING" not in plic_reg_by_name:
        raise ValueError("PLIC register map must define PENDING for barrier reads")
    if "ID" not in hdmi_reg_by_name:
        raise ValueError("HDMI register map must define ID for barrier reads")

    # --- Protocol identities & reason codes ------------------------------
    if not 1 <= cfg.mailbox_version <= 0xFFFF:
        raise ValueError("mailbox version must fit in 16 bits")
    if cfg.mailbox_id >> 64:
        raise ValueError("mailbox ID must fit in 64 bits")
    for magic, name in ((cfg.handoff_magic, "handoff"), (cfg.result_magic, "result")):
        if not 0x100000000 <= magic < (1 << 64):
            raise ValueError(f"{name} magic must be a nonzero 64-bit value")

    reason_values = [reason.value for reason in cfg.reasons]
    if len(set(reason_values)) != len(reason_values):
        raise ValueError("reason code values must be unique")
    if not cfg.reasons or cfg.reasons[0].value != 0:
        raise ValueError("the first reason code must be the zero 'none' code")
    for reason in cfg.reasons:
        if reason.value < 0 or reason.value > 0xFF:
            raise ValueError(f"reason {reason.name} must fit in one byte")

    # --- CPU ISA DT properties consistency -------------------------------
    if cfg.cpu_isa_base not in {"rv32i", "rv32e", "rv64i", "rv128i"}:
        raise ValueError(f"unsupported cpu_isa_base {cfg.cpu_isa_base!r}")
    if not cfg.cpu_isa_extensions:
        raise ValueError("cpu_isa_extensions must be non-empty")
    if len(set(cfg.cpu_isa_extensions)) != len(cfg.cpu_isa_extensions):
        raise ValueError("cpu_isa_extensions must not contain duplicates")
    single_exts = [ext for ext in cfg.cpu_isa_extensions if len(ext) == 1]
    multi_exts = [ext for ext in cfg.cpu_isa_extensions if len(ext) > 1]
    expected_isa = cfg.cpu_isa_base[:-1] + "".join(single_exts)
    if multi_exts:
        expected_isa += "_" + "_".join(multi_exts)
    if cfg.cpu_isa_string != expected_isa:
        raise ValueError(
            f"cpu_isa_string {cfg.cpu_isa_string!r} does not match "
            f"cpu_isa_base/cpu_isa_extensions ({expected_isa!r})"
        )
