"""Typed register / memory-map model.

pybuild provides the schema (:class:`RegisterSpec`, :class:`MemoryRegionSpec`,
:class:`MapsConfig`) and the validation rules; the project's actual map
values are declared in the root ``build.py`` and consumed through
``ProjectConfig.maps``.  The smoke AXI-Lite window is local to the
peripheral space on purpose: its base is local to the peripheral window;
the Platform Designer/HPS base remains unresolved until QSys revision one
is agreed.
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


@dataclass(frozen=True)
class MapsConfig:
    """The declarative map views generated into SystemVerilog + C."""

    region: MemoryRegionSpec
    registers: tuple[RegisterSpec, ...]

    def __post_init__(self) -> None:
        validate_map(self.region, self.registers)


def validate_map(
    region: MemoryRegionSpec, registers: tuple[RegisterSpec, ...]
) -> None:
    names = [register.name for register in registers]
    offsets = [register.offset for register in registers]
    if len(set(names)) != len(names):
        raise ValueError("register names must be unique")
    if len(set(offsets)) != len(offsets):
        raise ValueError("register offsets must be unique")
    if region.size_bytes != 1 << region.address_width:
        raise ValueError("region size must match its address width")
    for register in registers:
        if register.access not in {"ro", "rw"}:
            raise ValueError(f"unsupported access mode for {register.name}: {register.access}")
        if register.offset < region.base:
            raise ValueError(f"{register.name} is below its local region base")
        if register.offset + 4 > region.base + region.size_bytes:
            raise ValueError(f"{register.name} extends past its local region")
        if register.offset % 4:
            raise ValueError(f"{register.name} offset must be 4-byte aligned")
