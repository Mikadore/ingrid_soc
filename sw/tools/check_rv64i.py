#!/usr/bin/env python3
"""check_rv64i.py -- audit a linked Ingrid firmware ELF against the core ISA.

The Ingrid core implements RV64I with 32-bit instruction encodings plus the
documented M-mode Zicsr/MRET/WFI subset (docs/18, docs/19 section 5). It does
not implement M, A, F, D, C or FENCE.I. RV32 smoke firmware must likewise stay
in the 32-bit base subset (no compressed instructions).

This checker decodes every 4-byte instruction word in every executable ELF
section with the same opcode/funct rules as src/decode.spade, rejects
compressed/unknown/unsupported encodings, undefined symbols and region
violations, verifies the raw objcopy binary matches the ELF's file-backed
allocatable sections, and checks startup/linker-symbol placement. Kinds:
  * payload    -- linked at PAYLOAD_BASE with stack top/bss/payload end;
  * bootloader -- linked at BOOT_BASE within the boot region (_bootloader_end);
  * bringup    -- linked at RAM base within RAM, RV64I Zicsr subset;
  * hello      -- RV32I QEMU smoke image at 0x80000000 (no compressed C).

Usage:
    check_rv64i.py --elf FILE.elf --platform-json ingrid_platform.json
                   [--bin FILE.bin] [--kind payload|bootloader|bringup|hello]

Exit status 0 means every linked instruction is supported by the core; a
report is printed to stdout. On failure diagnostics go to stderr and exit 1.
"""

from __future__ import annotations

import argparse
import json
import re
import struct
import sys
from pathlib import Path

ELF_MAGIC = b"\x7fELF"
ELFCLASS32 = 1
ELFCLASS64 = 2
ELFDATA2LSB = 1
EM_RISCV = 243
SHT_PROGBITS = 1
SHT_SYMTAB = 2
SHT_NOBITS = 8
SHF_ALLOC = 0x2
SHF_EXECINSTR = 0x4
SHF_WRITE = 0x1
SHN_UNDEF = 0

# The machine CSRs implemented by src/csr.spade: the original eight plus
# pmpcfg0 and pmpaddr0..pmpaddr7 (entries 0..7).
SUPPORTED_CSRS = frozenset(
    {0x300, 0x304, 0x305, 0x340, 0x341, 0x342, 0x343, 0x344, 0x3A0}
    | {0x3B0 + i for i in range(8)}
)

# Rust lld emitted explicit `$xrv64i...` mapping symbols; Zig emits plain `$x`.
# Accept plain `$x` and the documented RV64I/RV32I mapping symbol names only.
RV64I_MAPPING_SYMBOL = re.compile(r"^\$xrv(?:32|64)i[0-9]+p[0-9]+$")
RV64IM_MAPPING_SYMBOL = re.compile(
    r"^\$xrv64i[0-9]+p[0-9]+(?:_m[0-9]+p[0-9]+)?(?:_zicsr[0-9]+p[0-9]+)?$"
)

HELLO_BASE = 0x80000000
HELLO_RAM_SIZE = 0x4000000
HELLO_STACK_TOP = 0x84000000


class UnsupportedInstruction(ValueError):
    """The instruction is outside the Ingrid core's implemented subset."""


def _op(word: int, *, allow_m: bool = False) -> str:
    opcode = word & 0x7F
    funct3 = (word >> 12) & 0x7
    funct7 = (word >> 25) & 0x7F
    funct6 = (word >> 26) & 0x3F

    if opcode == 0x37:
        return "lui"
    if opcode == 0x17:
        return "auipc"
    if opcode == 0x6F:
        return "jal"
    if opcode == 0x67:
        if funct3 == 0:
            return "jalr"
        raise UnsupportedInstruction(f"JALR funct3={funct3}")
    if opcode == 0x63:
        names = {0: "beq", 1: "bne", 4: "blt", 5: "bge", 6: "bltu", 7: "bgeu"}
        if funct3 in names:
            return names[funct3]
        raise UnsupportedInstruction(f"branch funct3={funct3}")
    if opcode == 0x03:
        names = {
            0: "lb", 1: "lh", 2: "lw", 3: "ld",
            4: "lbu", 5: "lhu", 6: "lwu",
        }
        if funct3 in names:
            return names[funct3]
        raise UnsupportedInstruction(f"load funct3={funct3}")
    if opcode == 0x23:
        names = {0: "sb", 1: "sh", 2: "sw", 3: "sd"}
        if funct3 in names:
            return names[funct3]
        raise UnsupportedInstruction(f"store funct3={funct3}")
    if opcode == 0x13:
        names = {0: "addi", 2: "slti", 3: "sltiu", 4: "xori", 6: "ori", 7: "andi"}
        if funct3 in names:
            return names[funct3]
        if funct3 == 1:
            if funct6 == 0b000000:
                return "slli"
            raise UnsupportedInstruction(f"OP-IMM shift funct6={funct6:#x}")
        if funct3 == 5:
            if funct6 == 0b000000:
                return "srli"
            if funct6 == 0b010000:
                return "srai"
            raise UnsupportedInstruction(f"OP-IMM right shift funct6={funct6:#x}")
        raise UnsupportedInstruction(f"OP-IMM funct3={funct3}")
    if opcode == 0x1B:
        if funct3 == 0:
            return "addiw"
        if funct3 == 1 and funct7 == 0:
            return "slliw"
        if funct3 == 5 and funct7 == 0:
            return "srliw"
        if funct3 == 5 and funct7 == 0x20:
            return "sraw"
        raise UnsupportedInstruction(
            f"OP-IMM-32 funct3={funct3} funct7={funct7:#x}"
        )
    if opcode == 0x33:
        names = {
            (0x00, 0): "add", (0x20, 0): "sub",
            (0x00, 1): "sll", (0x00, 2): "slt",
            (0x00, 3): "sltu", (0x00, 4): "xor",
            (0x00, 5): "srl", (0x20, 5): "sra",
            (0x00, 6): "or", (0x00, 7): "and",
        }
        if allow_m:
            names.update({
                (0x01, 0): "mul", (0x01, 1): "mulh",
                (0x01, 2): "mulhsu", (0x01, 3): "mulhu",
                (0x01, 4): "div", (0x01, 5): "divu",
                (0x01, 6): "rem", (0x01, 7): "remu",
            })
        if (funct7, funct3) in names:
            return names[(funct7, funct3)]
        raise UnsupportedInstruction(
            f"OP funct7={funct7:#x} funct3={funct3}"
        )
    if opcode == 0x3B:
        names = {
            (0x00, 0): "addw", (0x20, 0): "subw",
            (0x00, 1): "sllw", (0x00, 5): "srlw",
            (0x20, 5): "sraw",
        }
        if allow_m:
            names.update({
                (0x01, 0): "mulw",
                (0x01, 4): "divw", (0x01, 5): "divuw",
                (0x01, 6): "remw", (0x01, 7): "remuw",
            })
        if (funct7, funct3) in names:
            return names[(funct7, funct3)]
        raise UnsupportedInstruction(
            f"OP-32 funct7={funct7:#x} funct3={funct3}"
        )
    if opcode == 0x0F:
        if funct3 == 0:
            return "fence"
        if funct3 == 1:
            raise UnsupportedInstruction("FENCE.I is not implemented")
        raise UnsupportedInstruction(f"FENCE funct3={funct3}")
    if opcode == 0x73:
        if funct3 == 0:
            system = {
                0x00000073: "ecall",
                0x00100073: "ebreak",
                0x30200073: "mret",
                0x10500073: "wfi",
            }
            if word in system:
                return system[word]
            raise UnsupportedInstruction(f"SYSTEM encoding {word:#010x}")
        csr_names = {
            1: "csrrw", 2: "csrrs", 3: "csrrc",
            5: "csrrwi", 6: "csrrsi", 7: "csrrci",
        }
        if funct3 in csr_names:
            csr = (word >> 20) & 0xFFF
            if csr not in SUPPORTED_CSRS:
                raise UnsupportedInstruction(f"unsupported CSR address {csr:#x}")
            return csr_names[funct3]
        raise UnsupportedInstruction(f"SYSTEM funct3={funct3}")
    raise UnsupportedInstruction(f"unsupported opcode {opcode:#x}")


def decode_instruction(
    word: int,
    ignored: str = "instruction",
    *,
    allow_m: bool = False,
) -> str:
    """Return the mnemonic for an Ingrid-supported 32-bit instruction."""
    del ignored
    return _op(word, allow_m=allow_m)


class _Elf:
    """Minimal ELF32/ELF64 little-endian RISC-V parser for auditing/views."""

    def __init__(self, data: bytes):
        if len(data) < 64 or data[:4] != ELF_MAGIC:
            raise ValueError("not an ELF file (bad magic)")
        self.data = data
        self.elf_class = data[4]
        if self.elf_class not in (ELFCLASS32, ELFCLASS64) or data[5] != ELFDATA2LSB:
            raise ValueError("expected little-endian 32/64-bit ELF")
        machine = struct.unpack_from("<H", data, 18)[0]
        if machine != EM_RISCV:
            raise ValueError(f"expected e_machine=EM_RISCV, got {machine}")
        if self.elf_class == ELFCLASS64:
            self.entry = struct.unpack_from("<Q", data, 24)[0]
            e_shoff = struct.unpack_from("<Q", data, 40)[0]
            e_shentsize = struct.unpack_from("<H", data, 58)[0]
            e_shnum = struct.unpack_from("<H", data, 60)[0]
            e_shstrndx = struct.unpack_from("<H", data, 62)[0]
            min_shdr = 64
        else:
            self.entry = struct.unpack_from("<I", data, 24)[0]
            e_shoff = struct.unpack_from("<I", data, 32)[0]
            e_shentsize = struct.unpack_from("<H", data, 46)[0]
            e_shnum = struct.unpack_from("<H", data, 48)[0]
            e_shstrndx = struct.unpack_from("<H", data, 50)[0]
            min_shdr = 40
        if e_shoff == 0 or e_shentsize < min_shdr or e_shnum == 0:
            raise ValueError("ELF has no usable section table")
        self.raw_sections = []
        for i in range(e_shnum):
            off = e_shoff + i * e_shentsize
            if off + min_shdr > len(data):
                raise ValueError("truncated section header table")
            if self.elf_class == ELFCLASS64:
                (
                    sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size,
                    sh_link, sh_info, sh_addralign, sh_entsize,
                ) = struct.unpack_from("<IIQQQQIIQQ", data, off)
            else:
                (
                    sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size,
                    sh_link, sh_info, sh_addralign, sh_entsize,
                ) = struct.unpack_from("<IIIIIIIIII", data, off)
            self.raw_sections.append({
                "index": i, "name_off": sh_name, "type": sh_type,
                "flags": sh_flags, "addr": sh_addr, "offset": sh_offset,
                "size": sh_size, "link": sh_link, "info": sh_info,
                "align": sh_addralign, "entsize": sh_entsize,
            })
        if e_shstrndx >= len(self.raw_sections):
            raise ValueError("bad e_shstrndx")
        strsec = self.raw_sections[e_shstrndx]
        strtab = data[strsec["offset"]:strsec["offset"] + strsec["size"]]
        self.sections = {}
        for sec in self.raw_sections:
            name_off = sec["name_off"]
            end = strtab.find(b"\x00", name_off)
            if end < 0:
                end = len(strtab)
            sec["name"] = strtab[name_off:end].decode("ascii", "replace")
            # Preserve first occurrence for section lookups; keep raw list too.
            self.sections.setdefault(sec["name"], sec)
        self.raw_section_list = self.raw_sections

    def bytes_of(self, sec: dict) -> bytes:
        if sec["type"] == SHT_NOBITS:
            return b""
        return self.data[sec["offset"]:sec["offset"] + sec["size"]]

    def symbols(self) -> tuple[dict[str, dict], list[tuple[str, int]]]:
        symtab = next(
            (s for s in self.raw_section_list if s["type"] == SHT_SYMTAB),
            None,
        )
        if symtab is None:
            raise ValueError("ELF has no .symtab (build with -fno-strip)")
        strsec = self.raw_sections[symtab["link"]]
        strtab = self.data[strsec["offset"]:strsec["offset"] + strsec["size"]]
        entsize = symtab["entsize"] or (24 if self.elf_class == ELFCLASS64 else 16)
        named: dict[str, dict] = {}
        undefined: list[tuple[str, int]] = []
        for off in range(
            symtab["offset"], symtab["offset"] + symtab["size"], entsize
        ):
            if off + entsize > len(self.data):
                raise ValueError("truncated symbol table")
            if self.elf_class == ELFCLASS64:
                st_name, st_info, st_other, st_shndx, st_value, st_size = (
                    struct.unpack_from("<IBBHQQ", self.data, off)
                )
            else:
                st_name, st_value, st_size, st_info, st_other, st_shndx = (
                    struct.unpack_from("<IIIBBH", self.data, off)
                )
            end = strtab.find(b"\x00", st_name)
            if end < 0:
                end = len(strtab)
            name = strtab[st_name:end].decode("ascii", "replace")
            if st_shndx == SHN_UNDEF and name:
                undefined.append((name, st_value))
            if name:
                named[name] = {
                    "value": st_value,
                    "size": st_size,
                    "shndx": st_shndx,
                    "info": st_info,
                }
        return named, undefined


class _ElfParser:
    def __init__(self, data: bytes):
        self.data = data

    def bytes_of(self, sec: dict) -> bytes:
        if sec["type"] == SHT_NOBITS:
            return b""
        return self.data[sec["offset"]:sec["offset"] + sec["size"]]


def _audit_regions(platform: dict, kind: str) -> tuple[int, int, str]:
    if kind in ("payload", "kernel"):
        base = int(platform["payload"]["base"])
        size = int(platform["payload"]["size"])
        return base, size, "payload"
    if kind == "bootloader":
        base = int(platform["boot"]["base"])
        size = int(platform["boot"]["size"])
        return base, size, "boot"
    if kind == "bringup":
        base = int(platform["ram"]["base"])
        size = int(platform["ram"]["size"])
        return base, size, "ram"
    if kind == "hello":
        return HELLO_BASE, HELLO_RAM_SIZE, "qemu-ram"
    raise ValueError(f"unknown audit kind '{kind}'")


def audit_elf(
    elf_path: Path,
    platform: dict,
    bin_path: Path | None = None,
    kind: str = "payload",
    isa: str = "rv64i",
) -> str:
    if isa not in ("rv64i", "rv64im"):
        raise ValueError(f"unknown ISA profile '{isa}'")
    allow_m = isa == "rv64im"
    data = elf_path.read_bytes()
    elf = _Elf(data)
    base, size, region_name = _audit_regions(platform, kind)
    limit_end = base + size

    errors: list[str] = []
    if elf.entry != base:
        errors.append(
            f"ELF entry {elf.entry:#x} != expected base {base:#x}"
        )

    # Executable sections: decode every instruction word (32-bit encodings).
    exec_sections = sorted(
        (
            s for s in elf.raw_section_list
            if (s["flags"] & SHF_ALLOC)
            and (s["flags"] & SHF_EXECINSTR)
            and s["type"] == SHT_PROGBITS
        ),
        key=lambda s: s["addr"],
    )
    mnemonics: dict[str, int] = {}
    instruction_count = 0
    exec_summaries = []
    for sec in exec_sections:
        bytes_text = elf.bytes_of(sec)
        if len(bytes_text) % 4 != 0:
            errors.append(
                f"executable section {sec['name']} length {len(bytes_text)} "
                "is not a multiple of 4 (compressed/misaligned stream)"
            )
        for off in range(0, len(bytes_text) - (len(bytes_text) % 4), 4):
            word = struct.unpack_from("<I", bytes_text, off)[0]
            addr = sec["addr"] + off
            try:
                mnemonic = decode_instruction(word, allow_m=allow_m)
            except UnsupportedInstruction as exc:
                errors.append(
                    f"unsupported instruction at {addr:#x}: "
                    f"{word:#010x} ({exc})"
                )
                continue
            instruction_count += 1
            mnemonics[mnemonic] = mnemonics.get(mnemonic, 0) + 1
        exec_summaries.append(f"{sec['name']} [{sec['addr']:#x}, "
                              f"{sec['addr'] + sec['size']:#x})")

    # Allocatable sections must stay inside the image region and not overlap.
    alloc_sections = sorted(
        (s for s in elf.raw_section_list if s["flags"] & SHF_ALLOC),
        key=lambda s: s["addr"],
    )
    spans = []
    for sec in alloc_sections:
        start, end = sec["addr"], sec["addr"] + sec["size"]
        if sec["size"] == 0:
            continue
        if not (base <= start and end <= limit_end):
            errors.append(
                f"section {sec['name']} [{start:#x}, {end:#x}) is outside "
                f"{region_name} region [{base:#x}, {limit_end:#x})"
            )
        for prev_name, prev_start, prev_end in spans:
            if start < prev_end:
                errors.append(
                    f"section {sec['name']} overlaps {prev_name}"
                )
        spans.append((sec["name"], start, end))

    symbols, undefined = elf.symbols()
    for name, _value in undefined:
        errors.append(f"undefined symbol: {name}")

    start_sym = symbols.get("_start")
    if start_sym is None:
        errors.append("missing _start symbol")
    elif start_sym["value"] != base:
        errors.append(
            f"_start at {start_sym['value']:#x} != image base {base:#x}"
        )

    # Startup/linker symbols by image kind.
    if kind == "payload":
        boot_stack_top = int(platform["boot_stack_top"])
        stack_sym = symbols.get("_stack_top")
        if stack_sym is None:
            errors.append("missing _stack_top symbol")
        elif stack_sym["value"] != boot_stack_top:
            errors.append(
                f"_stack_top {stack_sym['value']:#x} != boot stack top "
                f"{boot_stack_top:#x}"
            )
        payload_end_sym = symbols.get("_payload_end")
        if payload_end_sym is None:
            errors.append("missing _payload_end symbol")
        elif payload_end_sym["value"] > limit_end:
            errors.append(
                f"_payload_end {payload_end_sym['value']:#x} exceeds "
                f"payload end {limit_end:#x}"
            )

        bss_start_sym = symbols.get("__bss_start")
        bss_end_sym = symbols.get("__bss_end")
        if bss_start_sym is None or bss_end_sym is None:
            errors.append("missing __bss_start/__bss_end symbols")
        else:
            bss_start = bss_start_sym["value"]
            bss_end = bss_end_sym["value"]
            if bss_start % 8 != 0 or bss_end % 8 != 0:
                errors.append("__bss_start/__bss_end are not 8-byte aligned")
            if bss_start > bss_end:
                errors.append("__bss_start is after __bss_end")
            if not (base <= bss_start <= bss_end <= limit_end):
                errors.append(
                    f".bss [{bss_start:#x}, {bss_end:#x}) outside payload region"
                )
            bss = elf.sections.get(".bss")
            if bss is not None:
                if bss["addr"] != bss_start:
                    errors.append(
                        f".bss address {bss['addr']:#x} != __bss_start {bss_start:#x}"
                    )
                if bss["addr"] + bss["size"] != bss_end:
                    errors.append(
                        f".bss end {bss['addr'] + bss['size']:#x} "
                        f"!= __bss_end {bss_end:#x}"
                    )
    elif kind == "kernel":
        kernel_end_sym = symbols.get("_kernel_end")
        if kernel_end_sym is None:
            errors.append("missing _kernel_end symbol")
        elif not (base <= kernel_end_sym["value"] <= limit_end):
            errors.append(
                f"_kernel_end {kernel_end_sym['value']:#x} outside payload "
                f"region [{base:#x}, {limit_end:#x})"
            )

        stack_bot_sym = symbols.get("_kernel_stack_bottom")
        stack_top_sym = symbols.get("_kernel_stack_top")
        if stack_bot_sym is None or stack_top_sym is None:
            errors.append(
                "missing _kernel_stack_bottom/_kernel_stack_top symbols"
            )
        else:
            stack_bot = stack_bot_sym["value"]
            stack_top = stack_top_sym["value"]
            if stack_bot % 16 != 0 or stack_top % 16 != 0:
                errors.append(
                    "kernel stack bounds must be 16-byte aligned "
                    f"[{stack_bot:#x}, {stack_top:#x})"
                )
            if not (base <= stack_bot < stack_top <= limit_end):
                errors.append(
                    f"kernel stack [{stack_bot:#x}, {stack_top:#x}) must lie "
                    f"strictly inside payload region [{base:#x}, {limit_end:#x})"
                )

        bss_start_sym = symbols.get("__bss_start")
        bss_end_sym = symbols.get("__bss_end")
        if bss_start_sym is None or bss_end_sym is None:
            errors.append("missing __bss_start/__bss_end symbols")
        else:
            bss_start = bss_start_sym["value"]
            bss_end = bss_end_sym["value"]
            if bss_start % 8 != 0 or bss_end % 8 != 0:
                errors.append("__bss_start/__bss_end are not 8-byte aligned")
            if bss_start > bss_end:
                errors.append("__bss_start is after __bss_end")
            if not (base <= bss_start <= bss_end <= limit_end):
                errors.append(
                    f".bss [{bss_start:#x}, {bss_end:#x}) outside payload region"
                )
            bss = elf.sections.get(".bss")
            if bss is not None and bss["size"] > 0:
                if bss["addr"] != bss_start:
                    errors.append(
                        f".bss address {bss['addr']:#x} != __bss_start {bss_start:#x}"
                    )
                if bss["addr"] + bss["size"] != bss_end:
                    errors.append(
                        f".bss end {bss['addr'] + bss['size']:#x} "
                        f"!= __bss_end {bss_end:#x}"
                    )
    elif kind == "bootloader":
        end_sym = symbols.get("_bootloader_end")
        if end_sym is None:
            errors.append("missing _bootloader_end symbol")
        elif not (base <= end_sym["value"] <= limit_end):
            errors.append(
                f"_bootloader_end {end_sym['value']:#x} outside boot region "
                f"[{base:#x}, {limit_end:#x})"
            )

        # Warm restart retains shared BRAM without reloading from ROM, so the
        # bootloader cannot carry initialized writable data (.data/.sdata).
        for sec in alloc_sections:
            if (
                sec["type"] == SHT_PROGBITS
                and (sec["flags"] & SHF_WRITE)
                and sec["size"] > 0
            ):
                errors.append(
                    f"bootloader section {sec['name']} ({sec['size']} bytes) "
                    "is writable PROGBITS; warm restart requires empty "
                    ".data/.sdata (no ROM backing store)"
                )

        bss_start_sym = symbols.get("__bss_start")
        bss_end_sym = symbols.get("__bss_end")
        if bss_start_sym is None or bss_end_sym is None:
            errors.append("missing __bss_start/__bss_end symbols")
        else:
            bss_start = bss_start_sym["value"]
            bss_end = bss_end_sym["value"]
            if bss_start % 8 != 0 or bss_end % 8 != 0:
                errors.append("__bss_start/__bss_end are not 8-byte aligned")
            if bss_start > bss_end:
                errors.append("__bss_start is after __bss_end")
            if not (base <= bss_start <= bss_end <= limit_end):
                errors.append(
                    f".bss [{bss_start:#x}, {bss_end:#x}) outside boot region"
                )
            bss = elf.sections.get(".bss")
            if bss is not None and bss["size"] > 0:
                if bss["addr"] != bss_start:
                    errors.append(
                        f".bss address {bss['addr']:#x} != __bss_start {bss_start:#x}"
                    )
                if bss["addr"] + bss["size"] != bss_end:
                    errors.append(
                        f".bss end {bss['addr'] + bss['size']:#x} "
                        f"!= __bss_end {bss_end:#x}"
                    )
    elif kind == "bringup":
        if not (base <= elf.entry <= limit_end):
            errors.append(f"bringup entry outside ram region")
    elif kind == "hello":
        stack_sym = symbols.get("_stack_top")
        if stack_sym is None:
            errors.append("missing _stack_top symbol")
        elif stack_sym["value"] != HELLO_STACK_TOP:
            errors.append(
                f"_stack_top {stack_sym['value']:#x} != QEMU stack top "
                f"{HELLO_STACK_TOP:#x}"
            )

    mapping_errors = []
    mapping_re = RV64IM_MAPPING_SYMBOL if allow_m else RV64I_MAPPING_SYMBOL
    for name in sorted(symbols):
        if not name.startswith("$x"):
            continue
        if name == "$x":
            continue  # Zig default x mapping symbol (no extension suffix)
        if not mapping_re.match(name):
            mapping_errors.append(
                f"mapping symbol {name} indicates a non-base ISA region"
            )
    errors.extend(mapping_errors)

    # Raw objcopy binary must match ELF file-backed alloc sections exactly.
    expected_bin = bytearray()
    file_backed = sorted(
        (
            s for s in alloc_sections
            if s["type"] == SHT_PROGBITS and s["size"] > 0
        ),
        key=lambda s: s["addr"],
    )
    if file_backed:
        max_end = max(s["addr"] + s["size"] for s in file_backed)
        expected_len = max_end - base
        expected_bin = bytearray(expected_len)
        for sec in file_backed:
            off = sec["addr"] - base
            if off < 0:
                errors.append(f"section {sec['name']} below image base")
                continue
            content = elf.bytes_of(sec)
            if off + len(content) > len(expected_bin):
                # alloc region error already recorded; preserve diagnostics.
                expected_bin.extend(b"\x00" * (off + len(content) - len(expected_bin)))
            expected_bin[off:off + len(content)] = content
    if len(expected_bin) > size:
        errors.append(
            f"raw image {len(expected_bin)} bytes exceeds region size {size} bytes"
        )
    if bin_path is not None:
        bin_bytes = bin_path.read_bytes()
        if len(bin_bytes) > size:
            errors.append(
                f"{bin_path} is {len(bin_bytes)} bytes, exceeding region "
                f"size {size} bytes"
            )
        if bin_bytes != bytes(expected_bin):
            errors.append(
                f"{bin_path} does not match the ELF's file-backed alloc sections "
                f"(bin {len(bin_bytes)} bytes, expected {len(expected_bin)} bytes)"
            )

    if errors:
        raise ValueError("\n".join(errors))

    def _section_summary(name: str) -> str:
        sec = elf.sections.get(name)
        if sec is None:
            return f"{name}: absent (0 bytes)"
        return f"{name}: {sec['addr']:#x} ({sec['size']} bytes)"

    lines = [
        f"ELF: {elf_path}",
        f"kind: {kind} ({region_name} region [{base:#x}, {limit_end:#x}))",
        f"entry: {elf.entry:#x}",
        "executable sections: " + ", ".join(exec_summaries),
        f"instructions audited: {instruction_count}",
        f"_start: {start_sym['value']:#x}" if start_sym else "_start: missing",
    ]
    if kind == "payload":
        lines += [
            _section_summary(".text"),
            _section_summary(".rodata"),
            _section_summary(".data"),
            _section_summary(".bss"),
            f"_stack_top: {symbols.get('_stack_top', {}).get('value', 0):#x}",
            f"__bss_start: {symbols.get('__bss_start', {}).get('value', 0):#x}",
            f"__bss_end: {symbols.get('__bss_end', {}).get('value', 0):#x}",
            f"_payload_end: {symbols.get('_payload_end', {}).get('value', 0):#x}",
            f"result area: magic {int(platform['result']['magic']):#018x} "
            f"at {int(platform['result']['base']):#x}",
            f"raw image: {len(expected_bin)} bytes (region limit {size} bytes, "
            f"end {limit_end:#x})",
        ]
    elif kind == "kernel":
        lines += [
            _section_summary(".text.entry"),
            _section_summary(".text"),
            _section_summary(".rodata"),
            _section_summary(".data"),
            _section_summary(".bss"),
            _section_summary(".stack"),
            f"__bss_start: {symbols.get('__bss_start', {}).get('value', 0):#x}",
            f"__bss_end: {symbols.get('__bss_end', {}).get('value', 0):#x}",
            f"_kernel_stack_bottom: {symbols.get('_kernel_stack_bottom', {}).get('value', 0):#x}",
            f"_kernel_stack_top: {symbols.get('_kernel_stack_top', {}).get('value', 0):#x}",
            f"_kernel_end: {symbols.get('_kernel_end', {}).get('value', 0):#x}",
            f"raw image: {len(expected_bin)} bytes (region limit {size} bytes, "
            f"end {limit_end:#x})",
        ]
    elif kind == "bootloader":
        lines += [
            _section_summary(".text.entry"),
            _section_summary(".text.handler"),
            _section_summary(".text"),
            _section_summary(".rodata"),
            _section_summary(".data"),
            _section_summary(".sdata"),
            _section_summary(".bss"),
            f"__bss_start: {symbols.get('__bss_start', {}).get('value', 0):#x}",
            f"__bss_end: {symbols.get('__bss_end', {}).get('value', 0):#x}",
            f"_bootloader_end: {symbols.get('_bootloader_end', {}).get('value', 0):#x}",
            f"raw image: {len(expected_bin)} bytes (region limit {size} bytes, "
            f"end {limit_end:#x})",
        ]
    elif kind == "bringup":
        lines += [
            _section_summary(".text.entry"),
            _section_summary(".text"),
            f"raw image: {len(expected_bin)} bytes (region limit {size} bytes, "
            f"end {limit_end:#x})",
        ]
    elif kind == "hello":
        lines += [
            _section_summary(".text.entry"),
            _section_summary(".text"),
            _section_summary(".rodata"),
            f"_stack_top: {symbols.get('_stack_top', {}).get('value', 0):#x}",
            f"raw image: {len(expected_bin)} bytes (region limit {size} bytes, "
            f"end {limit_end:#x})",
        ]
    isa_label = (
        "RV64IM + documented Zicsr/MRET/WFI subset"
        if allow_m
        else "RV32/RV64 base + documented Zicsr/MRET/WFI subset"
    )
    lines += [
        "instruction histogram: "
        + ", ".join(f"{k}={v}" for k, v in sorted(mnemonics.items())),
        f"ISA audit: PASS (all instructions in the {isa_label})",
    ]
    helper_names = [
        name for name in sorted(symbols)
        if symbols[name]["shndx"] != SHN_UNDEF
        and not name.startswith("$")
        and not name.startswith(".")
        and symbols[name]["info"] & 0xF == 2  # STT_FUNC
        and symbols[name]["value"] >= base
    ]
    if helper_names:
        lines.append(
            "linked functions/symbols in image: " + ", ".join(helper_names)
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="check_rv64i.py",
        description="Audit a linked Ingrid firmware ELF against the core ISA.",
    )
    ap.add_argument("--elf", required=True, type=Path)
    ap.add_argument("--platform-json", required=True, type=Path)
    ap.add_argument("--bin", type=Path, default=None)
    ap.add_argument(
        "--kind",
        default="payload",
        choices=("payload", "kernel", "bootloader", "bringup", "hello"),
    )
    ap.add_argument(
        "--isa",
        default="rv64i",
        choices=("rv64i", "rv64im"),
    )
    args = ap.parse_args(argv)
    platform = json.loads(args.platform_json.read_text())
    try:
        report = audit_elf(
            args.elf, platform, args.bin, kind=args.kind, isa=args.isa
        )
    except (OSError, ValueError) as exc:
        print(f"{args.elf}: ISA audit FAILED:\n{exc}", file=sys.stderr)
        return 1
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
