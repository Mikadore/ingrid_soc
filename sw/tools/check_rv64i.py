#!/usr/bin/env python3
"""check_rv64i.py -- audit a linked Ingrid payload ELF against the core ISA.

The Ingrid core implements RV64I with 32-bit instruction encodings plus the
documented M-mode Zicsr/MRET/WFI subset (docs/18, docs/19 section 5). It does
not implement M, A, F, D, C or FENCE.I. This tool decodes every 32-bit word in
the linked .text section with the same opcode/funct rules as src/decode.spade
and fails on any instruction outside that subset, on compressed/unknown
encodings, on undefined symbols, or on any allocatable section outside the
payload region. It also checks the raw objcopy binary matches the ELF's
file-backed segments and stays inside [PAYLOAD_BASE, PAYLOAD_END).

Usage:
    check_rv64i.py --elf FILE.elf --platform-json ingrid_platform.json
                   [--bin FILE.bin]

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

# ELF constants (ELF64 little-endian RISC-V).
ELF_MAGIC = b"\x7fELF"
ELFCLASS64 = 2
ELFDATA2LSB = 1
EM_RISCV = 243
SHT_NOBITS = 8
SHT_SYMTAB = 2
SHF_ALLOC = 0x2
SHF_EXECINSTR = 0x4
SHF_WRITE = 0x1
SHN_UNDEF = 0

# The eight machine CSRs implemented by src/csr.spade (docs/18 section 5).
SUPPORTED_CSRS = frozenset(
    {0x300, 0x304, 0x305, 0x340, 0x341, 0x342, 0x343, 0x344}
)

# Mapping symbols lld emits for the RV64I-only target feature set.
RV64I_MAPPING_SYMBOL = re.compile(r"^\$xrv64i[0-9]+p[0-9]+$")


class UnsupportedInstruction(ValueError):
    """The instruction is outside the Ingrid core's implemented subset."""


def _op(word: int, name: str) -> str:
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


def decode_instruction(word: int) -> str:
    """Return the mnemonic for an Ingrid-supported 32-bit instruction."""
    return _op(word, "instruction")


class _Elf:
    def __init__(self, data: bytes):
        if len(data) < 64 or data[:4] != ELF_MAGIC:
            raise ValueError("not an ELF file (bad magic)")
        if data[4] != ELFCLASS64 or data[5] != ELFDATA2LSB:
            raise ValueError("expected a 64-bit little-endian ELF")
        machine = struct.unpack_from("<H", data, 18)[0]
        if machine != EM_RISCV:
            raise ValueError(f"expected e_machine=EM_RISCV, got {machine}")
        self.data = data
        self.entry = struct.unpack_from("<Q", data, 24)[0]
        e_shoff = struct.unpack_from("<Q", data, 40)[0]
        e_shentsize = struct.unpack_from("<H", data, 58)[0]
        e_shnum = struct.unpack_from("<H", data, 60)[0]
        e_shstrndx = struct.unpack_from("<H", data, 62)[0]
        if e_shoff == 0 or e_shentsize < 64 or e_shnum == 0:
            raise ValueError("ELF has no usable section table")
        self.raw_sections = []
        for i in range(e_shnum):
            off = e_shoff + i * e_shentsize
            if off + 64 > len(data):
                raise ValueError("truncated section header table")
            (
                sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size,
                sh_link, sh_info, sh_addralign, sh_entsize,
            ) = struct.unpack_from("<IIQQQQIIQQ", data, off)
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
        self.sections: dict[str, dict] = {}
        for sec in self.raw_sections:
            name_off = sec["name_off"]
            end = strtab.find(b"\x00", name_off)
            if end < 0:
                end = len(strtab)
            name = strtab[name_off:end].decode("ascii", "replace")
            sec["name"] = name
            self.sections[name] = sec

    def bytes_of(self, sec: dict) -> bytes:
        if sec["type"] == SHT_NOBITS:
            return b""
        return self.data[sec["offset"]:sec["offset"] + sec["size"]]

    def symbols(self) -> tuple[dict[str, dict], list[tuple[str, int]]]:
        symtab = next(
            (s for s in self.sections.values() if s["type"] == SHT_SYMTAB),
            None,
        )
        if symtab is None:
            raise ValueError("ELF has no .symtab")
        strsec = self.raw_sections[symtab["link"]]
        strtab = self.data[strsec["offset"]:strsec["offset"] + strsec["size"]]
        entsize = symtab["entsize"] or 24
        named: dict[str, dict] = {}
        undefined: list[tuple[str, int]] = []
        for off in range(
            symtab["offset"],
            symtab["offset"] + symtab["size"],
            entsize,
        ):
            if off + 24 > len(self.data):
                raise ValueError("truncated symbol table")
            st_name, st_info, st_other, st_shndx, st_value, st_size = struct.unpack_from(
                "<IBBHQQ", self.data, off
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


def audit_elf(
    elf_path: Path,
    platform: dict,
    bin_path: Path | None = None,
) -> str:
    data = elf_path.read_bytes()
    elf = _Elf(data)
    payload_base = int(platform["payload"]["base"])
    payload_size = int(platform["payload"]["size"])
    payload_end = payload_base + payload_size
    result_magic = int(platform["result"]["magic"])
    result_base = int(platform["result"]["base"])
    boot_stack_top = int(platform["boot_stack_top"])

    errors: list[str] = []

    if elf.entry != payload_base:
        errors.append(
            f"ELF entry {elf.entry:#x} != payload base {payload_base:#x}"
        )

    text = elf.sections.get(".text")
    if text is None:
        errors.append("ELF has no .text section")
        text_bytes = b""
    else:
        text_bytes = elf.bytes_of(text)
        if text["addr"] != payload_base:
            errors.append(
                f".text address {text['addr']:#x} != payload base {payload_base:#x}"
            )
        if not (text["flags"] & SHF_EXECINSTR):
            errors.append(".text is not marked executable")
        if len(text_bytes) % 4 != 0:
            errors.append(
                f".text length {len(text_bytes)} is not a multiple of 4 "
                "(compressed/misaligned instruction stream)"
            )

    # All allocatable sections must be inside the payload region and ordered
    # without overlapping.
    alloc = sorted(
        (s for s in elf.sections.values() if s["flags"] & SHF_ALLOC),
        key=lambda s: s["addr"],
    )
    spans = []
    for sec in alloc:
        start, end = sec["addr"], sec["addr"] + sec["size"]
        if sec["size"] == 0:
            continue
        if not (payload_base <= start and end <= payload_end):
            errors.append(
                f"section {sec['name']} [{start:#x}, {end:#x}) is outside "
                f"payload region [{payload_base:#x}, {payload_end:#x})"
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
    elif start_sym["value"] != payload_base:
        errors.append(
            f"_start at {start_sym['value']:#x} != payload base {payload_base:#x}"
        )

    stack_sym = symbols.get("_stack_top")
    if stack_sym is None:
        errors.append("missing _stack_top symbol")
    elif stack_sym["value"] != boot_stack_top:
        errors.append(
            f"_stack_top {stack_sym['value']:#x} != boot stack top {boot_stack_top:#x}"
        )

    bss = elf.sections.get(".bss")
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
        if not (payload_base <= bss_start <= bss_end <= payload_end):
            errors.append(
                f".bss [{bss_start:#x}, {bss_end:#x}) is outside payload region"
            )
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

    payload_end_sym = symbols.get("_payload_end")
    if payload_end_sym is None:
        errors.append("missing _payload_end symbol")
    elif payload_end_sym["value"] > payload_end:
        errors.append(
            f"_payload_end {payload_end_sym['value']:#x} exceeds "
            f"payload end {payload_end:#x}"
        )

    for name, sym in sorted(symbols.items()):
        if not name.startswith("$x"):
            continue
        if not RV64I_MAPPING_SYMBOL.match(name):
            errors.append(
                f"mapping symbol {name} indicates a non-RV64I ISA region"
            )

    # Decode every instruction in .text against the core-supported subset.
    mnemonics: dict[str, int] = {}
    instruction_count = 0
    if text is not None:
        for off in range(0, len(text_bytes) - (len(text_bytes) % 4), 4):
            word = struct.unpack_from("<I", text_bytes, off)[0]
            addr = text["addr"] + off
            try:
                mnemonic = decode_instruction(word)
            except UnsupportedInstruction as exc:
                errors.append(
                    f"unsupported instruction at {addr:#x}: "
                    f"{word:#010x} ({exc})"
                )
                continue
            instruction_count += 1
            mnemonics[mnemonic] = mnemonics.get(mnemonic, 0) + 1

    expected_bin = bytearray()
    for sec in alloc:
        if sec["type"] == SHT_NOBITS or sec["size"] == 0:
            continue
        start = sec["addr"] - payload_base
        if start < 0:
            continue
        if start > len(expected_bin):
            expected_bin.extend(b"\x00" * (start - len(expected_bin)))
        content = elf.bytes_of(sec)
        if start < len(expected_bin):
            errors.append(f"file-backed section {sec['name']} overlaps another")
            continue
        expected_bin.extend(content)
    if len(expected_bin) > payload_size:
        errors.append(
            f"raw image {len(expected_bin)} bytes exceeds payload size "
            f"{payload_size} bytes"
        )
    if bin_path is not None:
        bin_bytes = bin_path.read_bytes()
        if len(bin_bytes) > payload_size:
            errors.append(
                f"{bin_path} is {len(bin_bytes)} bytes, exceeding payload "
                f"size {payload_size} bytes"
            )
        if bin_bytes != bytes(expected_bin):
            errors.append(
                f"{bin_path} does not match the ELF's file-backed alloc sections "
                f"(bin {len(bin_bytes)} bytes, expected {len(expected_bin)} bytes)"
            )

    if errors:
        raise ValueError("\n".join(errors))

    assert text is not None
    helper_names = [
        name for name in sorted(symbols)
        if symbols[name]["shndx"] == text["index"]
        and not name.startswith("$")
        and not name.startswith(".")
    ]

    def _section_summary(name: str) -> str:
        sec = elf.sections.get(name)
        if sec is None:
            return f"{name}: absent (0 bytes)"
        return f"{name}: {sec['addr']:#x} ({sec['size']} bytes)"

    lines = [
        f"ELF: {elf_path}",
        f"entry: {elf.entry:#x} (_start at payload base)",
        f".text: {text['addr']:#x}..{text['addr'] + text['size']:#x} "
        f"({len(text_bytes)} bytes, {instruction_count} instructions)",
        _section_summary(".rodata"),
        _section_summary(".data"),
        f".bss: {(bss_start_sym['value'] if bss_start_sym else 0):#x}.."
        f"{(bss_end_sym['value'] if bss_end_sym else 0):#x} "
        f"({elf.sections.get('.bss', {}).get('size', 0)} bytes, zeroed by startup)",
        f"_stack_top: {stack_sym['value']:#x}" if stack_sym else "_stack_top: missing",
        f"_payload_end: {payload_end_sym['value']:#x}" if payload_end_sym else "_payload_end: missing",
        f"result area: magic {result_magic:#018x} at {result_base:#x}",
        f"raw image: {len(expected_bin)} bytes "
        f"(limit {payload_size} bytes, payload end {payload_end:#x})",
        "instruction histogram: "
        + ", ".join(f"{k}={v}" for k, v in sorted(mnemonics.items())),
        "ISA audit: PASS (all instructions in the RV64I + documented "
        "Zicsr/MRET/WFI subset)",
    ]
    if helper_names:
        lines.append(
            "linked functions/symbols in .text: " + ", ".join(helper_names)
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="check_rv64i.py",
        description="Audit a linked Ingrid payload ELF against the core ISA.",
    )
    ap.add_argument("--elf", required=True, type=Path)
    ap.add_argument("--platform-json", required=True, type=Path)
    ap.add_argument("--bin", type=Path, default=None)
    args = ap.parse_args(argv)
    platform = json.loads(args.platform_json.read_text())
    try:
        report = audit_elf(args.elf, platform, args.bin)
    except (OSError, ValueError) as exc:
        print(f"{args.elf}: RV64I audit FAILED:\n{exc}", file=sys.stderr)
        return 1
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
