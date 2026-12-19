"""Declarative register and local memory-map definitions.

The smoke AXI-Lite block exercises map generation without inventing a global
HPS address. Its base is local to the peripheral window; the Platform
Designer/HPS base remains unresolved until QSys revision one is agreed.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RegisterSpec:
    name: str
    offset: int
    access: str
    reset_value: int = 0


@dataclass(frozen=True)
class MemoryRegionSpec:
    name: str
    base: int
    size_bytes: int
    address_width: int


SMOKE_AXIL_REGION = MemoryRegionSpec(
    name="SMOKE_AXIL",
    base=0x0,  # local peripheral offset; not an HPS/global address
    size_bytes=0x10,
    address_width=4,
)

SMOKE_AXIL_REGISTERS: tuple[RegisterSpec, ...] = (
    RegisterSpec("ID", 0x00, "ro", 0x4E675244),
    RegisterSpec("SCRATCH", 0x04, "rw"),
    RegisterSpec("COUNT", 0x08, "ro"),
    RegisterSpec("CTRL", 0x0C, "rw"),
)


def validate_smoke_axil_map() -> None:
    names = [register.name for register in SMOKE_AXIL_REGISTERS]
    offsets = [register.offset for register in SMOKE_AXIL_REGISTERS]
    if len(set(names)) != len(names):
        raise ValueError("smoke AXI-Lite register names must be unique")
    if len(set(offsets)) != len(offsets):
        raise ValueError("smoke AXI-Lite register offsets must be unique")
    if SMOKE_AXIL_REGION.size_bytes != 1 << SMOKE_AXIL_REGION.address_width:
        raise ValueError("smoke AXI-Lite region size must match its address width")
    for register in SMOKE_AXIL_REGISTERS:
        if register.access not in {"ro", "rw"}:
            raise ValueError(f"unsupported access mode for {register.name}: {register.access}")
        if register.offset < SMOKE_AXIL_REGION.base:
            raise ValueError(f"{register.name} is below its local region base")
        if register.offset + 4 > SMOKE_AXIL_REGION.base + SMOKE_AXIL_REGION.size_bytes:
            raise ValueError(f"{register.name} extends past its local region")
        if register.offset % 4:
            raise ValueError(f"{register.name} is not naturally aligned")
        if not 0 <= register.reset_value < (1 << 32):
            raise ValueError(f"{register.name} value does not fit the 32-bit bus")


validate_smoke_axil_map()
