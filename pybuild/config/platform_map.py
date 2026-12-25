"""Typed platform-map model: BRAM layout, mailbox map, boot protocol.

pybuild provides the schema and its validation; the actual values live in the
root ``build.py`` (``ProjectConfig.platform_map``) and are rendered by
``pybuild.mapgen`` into the firmware C header, the linker-script fragment, the
HPS Zig module, the mailbox SystemVerilog package, and a JSON view.  This is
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
class ReasonCode:
    """A bootloader reject/diagnostic reason shared across all views."""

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
    #: little-endian u64 field offsets inside the handoff record / result area.
    handoff_fields: tuple[MboxRegister, ...] = ()
    result_fields: tuple[MboxRegister, ...] = ()
    #: optional core-facing UART Avalon window (byte base + span).
    uart_core_base: int | None = None
    uart_core_span: int | None = None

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
    def mailbox_caps(self) -> int:
        """CAPS read value: version plus the implemented feature bits."""
        return (
            (self.mailbox_version & 0xFFFF)
            | (1 << 16)  # staging registers are shadow-latched at doorbell
            | (1 << 17)  # ACK is sequence-checked
            | (1 << 18)  # sticky OVERRUN diagnostic
            | (1 << 19)  # sticky ACK_ERROR diagnostic
            | (1 << 20)  # DOORBELL_COUNT present
        )

    def register(self, name: str) -> MboxRegister:
        for register in self.mailbox_regs:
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

    for region in (cfg.handoff, cfg.result):
        if region.base < reserved.base or region.end > reserved.end:
            raise ValueError(f"{region.name} must lie inside the reserved region")
        if not _aligned(region.base, 8) or not _aligned(region.size, 8):
            raise ValueError(f"{region.name} must be 8-byte aligned")
    if cfg.handoff.end > cfg.result.base:
        raise ValueError("handoff and result areas must not overlap")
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
    if (cfg.uart_core_base is None) != (cfg.uart_core_span is None):
        raise ValueError("uart core base and span must be set together")
    if cfg.uart_core_base is not None and cfg.uart_core_span is not None:
        if cfg.uart_core_base < ram.end:
            raise ValueError("uart core view must not overlap the RAM window")
        if not _aligned(cfg.uart_core_base, 8):
            raise ValueError("uart core view must be 8-byte aligned")
        if (
            cfg.uart_core_span <= 0
            or cfg.uart_core_span & (cfg.uart_core_span - 1)
        ):
            raise ValueError("uart core span must be a positive power of two")
        mbox_end = cfg.mailbox_core_base + cfg.mailbox_core_span
        uart_end = cfg.uart_core_base + cfg.uart_core_span
        if not (uart_end <= cfg.mailbox_core_base or cfg.uart_core_base >= mbox_end):
            raise ValueError("uart core view must not overlap the mailbox core view")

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
