"""Typed platform-map model: BRAM layout, mailbox map, boot protocol.

pybuild provides the schema and its validation; the actual values live in the
root ``build.py`` (``ProjectConfig.platform_map``) and are rendered by
``pybuild.mapgen`` into the firmware C header, the linker-script fragment,
the HPS Rust constants module, the Zig firmware constants module, the
mailbox SystemVerilog package, and a JSON view.  This is
the single authoritative description; see docs/19-hps-boot-handoff.md.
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
    """One named 3-bit enumeration constant for ingrid_bringup stages/states."""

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
    """The declarative platform map for the HPS boot milestone."""

    ram: Region
    boot: Region
    reserved: Region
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
    #: Verified Cyclone V HPS f2h_irq0 assignment for ingrid_mailbox.irq_hps.
    mailbox_hps_f2h_irq0_slot: int = 3
    mailbox_hps_irq_trigger: int = 4  # IRQ_TYPE_LEVEL_HIGH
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
    #: Mailbox doorbell command IDs stored in ``REQ_META[7:0]``.
    mailbox_cmd_boot: int = 1
    mailbox_cmd_ipc: int = 2

    def __post_init__(self) -> None:
        validate_platform_map(self)

    @property
    def boot_stack_top(self) -> int:
        """Initial bootloader SP (top of the boot region)."""
        return self.boot.end

    @property
    def payload_default_base(self) -> int:
        """Default HPS staging base for a raw payload image."""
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
        return self.ram.base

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

    def bringup_register(self, name: str) -> BringupRegister:
        for register in self.bringup_regs:
            if register.name == name:
                return register
        raise KeyError(name)


def _aligned(value: int, alignment: int) -> bool:
    return value % alignment == 0


def validate_platform_map(cfg: PlatformMapConfig) -> None:
    ram, boot, reserved, payload = cfg.ram, cfg.boot, cfg.reserved, cfg.payload

    if ram.size <= 0 or ram.size & (ram.size - 1):
        raise ValueError("RAM size must be a positive power of two")
    if ram.base % 8:
        raise ValueError("RAM base must be 8-byte aligned")
    if boot.base != ram.base:
        raise ValueError("boot region must start at the RAM base (core reset address)")
    if reserved.base != boot.end:
        raise ValueError("reserved region must start where the boot region ends")
    if payload.base != reserved.end:
        raise ValueError("payload region must start where the reserved region ends")
    if payload.end != ram.end:
        raise ValueError("payload region must end at the RAM end")
    for region in (boot, reserved, payload):
        if region.size <= 0:
            raise ValueError(f"{region.name} region must be non-empty")

    for region in (cfg.handoff, cfg.result, cfg.ipc):
        if region.size <= 0:
            raise ValueError(f"{region.name} region must be non-empty")
        if region.base < reserved.base or region.end > reserved.end:
            raise ValueError(f"{region.name} must lie inside the reserved region")
        if not _aligned(region.base, 8) or not _aligned(region.size, 8):
            raise ValueError(f"{region.name} must be 8-byte aligned")
    if cfg.handoff.end > cfg.result.base:
        raise ValueError("handoff and result areas must not overlap")
    if cfg.result.end > cfg.ipc.base:
        raise ValueError("result and ipc areas must not overlap")
    for region, fields in ((cfg.handoff, cfg.handoff_fields), (cfg.result, cfg.result_fields)):
        for field in fields:
            if not _aligned(field.offset, 8) or field.offset + 8 > region.size:
                raise ValueError(
                    f"{region.name} field {field.name} must be an 8-byte field inside the region"
                )

    if cfg.mailbox_core_base < ram.end:
        raise ValueError("mailbox core view must not overlap the RAM window")
    if not _aligned(cfg.mailbox_core_base, 8):
        raise ValueError("mailbox core view must be 8-byte aligned")
    if cfg.mailbox_core_span <= 0 or cfg.mailbox_core_span & (cfg.mailbox_core_span - 1):
        raise ValueError("mailbox core span must be a positive power of two")

    window_size = 1 << 20  # lightweight HPS-to-FPGA window (1 MiB)
    if not _aligned(cfg.mailbox_hps_page, 0x1000):
        raise ValueError("mailbox HPS page must be 4 KiB aligned for uio mmap")
    if cfg.mailbox_hps_span <= 0 or cfg.mailbox_hps_span > 0x1000:
        raise ValueError("mailbox HPS span must be non-zero and at most one page")
    if cfg.mailbox_hps_page < 0 or cfg.mailbox_hps_page + cfg.mailbox_hps_span > window_size:
        raise ValueError("mailbox HPS window must fit inside the 1 MiB bridge window")
    if not _aligned(cfg.mailbox_hps_window_base, 0x1000):
        raise ValueError("HPS lightweight window base must be 4 KiB aligned")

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

    if not _aligned(cfg.uart_core_base, 8):
        raise ValueError("UART core view must be 8-byte aligned")
    if cfg.uart_core_span <= 0 or cfg.uart_core_span & (cfg.uart_core_span - 1):
        raise ValueError("UART core span must be a positive power of two")
    for other_name, other_base, other_span in (
        ("RAM", cfg.ram.base, cfg.ram.size),
        ("mailbox", cfg.mailbox_core_base, cfg.mailbox_core_span),
    ):
        other_range = range(other_base, other_base + other_span)
        if cfg.uart_core_base < other_base + other_span and other_base < cfg.uart_end:
            raise ValueError(f"UART core view must not overlap the {other_name} window")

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

    if not _aligned(cfg.clint_core_base, 8):
        raise ValueError("CLINT core view must be 8-byte aligned")
    if cfg.clint_core_span <= 0 or cfg.clint_core_span & (cfg.clint_core_span - 1):
        raise ValueError("CLINT core span must be a positive power of two")
    for other_name, other_base, other_span in (
        ("RAM", cfg.ram.base, cfg.ram.size),
        ("mailbox", cfg.mailbox_core_base, cfg.mailbox_core_span),
        ("UART", cfg.uart_core_base, cfg.uart_core_span),
    ):
        if cfg.clint_core_base < other_base + other_span and other_base < cfg.clint_end:
            raise ValueError(f"CLINT core view must not overlap the {other_name} window")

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

    if not 0 <= cfg.mailbox_hps_f2h_irq0_slot < 32:
        raise ValueError("mailbox HPS f2h_irq0 slot must be in 0..31")
    if cfg.mailbox_hps_irq_trigger not in {1, 2, 3, 4, 8}:
        raise ValueError(
            f"mailbox HPS IRQ trigger {cfg.mailbox_hps_irq_trigger} is not a valid Linux IRQ_TYPE_* value"
        )

    if not _aligned(cfg.bringup_hps_page, 4):
        raise ValueError("bringup HPS offset must be 4-byte aligned")
    if cfg.bringup_hps_span <= 0 or cfg.bringup_hps_span & (cfg.bringup_hps_span - 1):
        raise ValueError("bringup HPS span must be a positive power of two")
    if cfg.bringup_hps_span > 0x1000:
        raise ValueError("bringup HPS span must be at most one page")
    if cfg.bringup_hps_page < 0 or cfg.bringup_hps_page + cfg.bringup_hps_span > window_size:
        raise ValueError("bringup HPS window must fit inside the 1 MiB bridge window")
    if (
        cfg.bringup_hps_page < cfg.mailbox_hps_page + cfg.mailbox_hps_span
        and cfg.mailbox_hps_page < cfg.bringup_hps_page + cfg.bringup_hps_span
    ):
        raise ValueError("bringup HPS window must not overlap the mailbox HPS window")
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
        if not 0 <= entry.value < 8:
            raise ValueError(f"bringup enum {entry.group}.{entry.name} outside 3-bit range 0..7")
        name_key = (entry.group, entry.name)
        val_key = (entry.group, entry.value)
        if name_key in seen_enum_names:
            raise ValueError(f"duplicate bringup enum {entry.group}.{entry.name}")
        if val_key in seen_enum_values:
            raise ValueError(f"duplicate bringup enum value {entry.group}={entry.value}")
        seen_enum_names.add(name_key)
        seen_enum_values.add(val_key)

    for reg_name in ("ID",):
        if reg_name not in names:
            raise ValueError(f"mailbox register map must define {reg_name} for barrier reads")
    if "STATUS" not in uart_reg_by_name:
        raise ValueError("UART register map must define STATUS for barrier reads")
    if "MSIP" not in clint_reg_by_name:
        raise ValueError("CLINT register map must define MSIP for barrier reads")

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
