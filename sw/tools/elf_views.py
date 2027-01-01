#!/usr/bin/env python3
"""elf_views.py -- generate .dis/.map views and region checks for Zig firmware.

The Ninja firmware edges invoke this Python tool after Zig produces a linked ELF,
so firmware build views stay independent of Cargo and RISC-V GCC objdump/map.
`--dis` prints a no-alias disassembly of every executable ELF section using the
same RV32/RV64 base decoder audited by check_rv64i.py. `--map` records every
allocatable section, the image end and linker symbols, and fails the build when
the linked image exceeds the declared region limit (for example the 16 KiB boot
region or 96 KiB payload region in docs/19 section 3).

Usage:
    elf_views.py --elf FILE.elf --dis FILE.dis --map FILE.map
                 --region-name boot --region-base 0x0 --region-size 0x4000
                 [--end-symbol _bootloader_end]
"""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sw.tools.check_rv64i import (  # noqa: E402
    SHF_ALLOC,
    SHF_EXECINSTR,
    SHF_WRITE,
    SHT_NOBITS,
    SHT_PROGBITS,
    UnsupportedInstruction,
    _Elf,
    decode_compressed_instruction,
    decode_instruction,
)

REGISTERS = (
    ["zero", "ra", "sp", "gp", "tp", "t0", "t1", "t2", "s0", "s1"]
    + [f"a{i}" for i in range(8)]
    + ["s2", "s3", "s4", "s5", "s6", "s7", "s8", "s9", "s10", "s11"]
    + [f"t{i}" for i in range(3, 7)]
)

CSR_NAMES = {
    0x100: "sstatus",
    0x104: "sie",
    0x105: "stvec",
    0x106: "scounteren",
    0x10A: "senvcfg",
    0x140: "sscratch",
    0x141: "sepc",
    0x142: "scause",
    0x143: "stval",
    0x144: "sip",
    0x14D: "stimecmp",
    0x180: "satp",
    0x300: "mstatus",
    0x301: "misa",
    0x302: "medeleg",
    0x303: "mideleg",
    0x304: "mie",
    0x305: "mtvec",
    0x306: "mcounteren",
    0x30A: "menvcfg",
    0x320: "mcountinhibit",
    0x340: "mscratch",
    0x341: "mepc",
    0x342: "mcause",
    0x343: "mtval",
    0x344: "mip",
    0x3A0: "pmpcfg0",
    0x3B0: "pmpaddr0",
    0x3B1: "pmpaddr1",
    0x3B2: "pmpaddr2",
    0x3B3: "pmpaddr3",
    0x3B4: "pmpaddr4",
    0x3B5: "pmpaddr5",
    0x3B6: "pmpaddr6",
    0x3B7: "pmpaddr7",
    0xB00: "mcycle",
    0xB02: "minstret",
    0xC00: "cycle",
    0xC01: "time",
    0xC02: "instret",
    0xF11: "mvendorid",
    0xF12: "marchid",
    0xF13: "mimpid",
    0xF14: "mhartid",
    0xF15: "mconfigptr",
}


def _reg(rd: int) -> str:
    return REGISTERS[rd]


def _simm(value: int, bits: int) -> int:
    mask = (1 << bits) - 1
    value &= mask
    sign = 1 << (bits - 1)
    return value - ((1 << bits) if value & sign else 0)


def _shamt(word: int) -> int:
    return (word >> 20) & 0x3F


def _target(pc: int, delta: int) -> int:
    return (pc + delta) & ((1 << 64) - 1)


def _format_instruction(
    word: int,
    pc: int,
    *,
    allow_m: bool = False,
    allow_a: bool = False,
    allow_zbb: bool = False,
    allow_zba: bool = False,
    allow_zbs: bool = False,
) -> str:
    mnemonic = decode_instruction(
        word,
        allow_m=allow_m,
        allow_a=allow_a,
        allow_zbb=allow_zbb,
        allow_zba=allow_zba,
        allow_zbs=allow_zbs,
    )
    opcode = word & 0x7F
    funct3 = (word >> 12) & 0x7
    rd = (word >> 7) & 0x1F
    rs1 = (word >> 15) & 0x1F
    rs2 = (word >> 20) & 0x1F

    if opcode in (0x37, 0x17):
        imm20 = (word >> 12) & 0xFFFFF
        return f"{mnemonic}\t{_reg(rd)}, 0x{imm20:x}"
    if opcode == 0x6F:
        imm = _simm(
            (((word >> 31) & 1) << 20)
            | (((word >> 12) & 0xFF) << 12)
            | (((word >> 20) & 1) << 11)
            | (((word >> 21) & 0x3FF) << 1)
            | (((word >> 16) & 0xF) << 2),
            21,
        )
        return f"{mnemonic}\t{_reg(rd)}, {_target(pc, imm):#x}"
    if opcode == 0x67:
        imm = _simm((word >> 20) & 0xFFF, 12)
        return f"{mnemonic}\t{_reg(rd)}, {_reg(rs1)}, {imm}"
    if opcode == 0x63:
        # B immediate: imm[12]=bit31, imm[10:5]=bits30:25, imm[11]=bit7,
        # imm[4:1]=bits11:8.
        imm = _simm(
            (((word >> 31) & 1) << 12)
            | (((word >> 7) & 0x1) << 11)
            | (((word >> 25) & 0x3F) << 5)
            | (((word >> 8) & 0xF) << 1),
            13,
        )
        return f"{mnemonic}\t{_reg(rs1)}, {_reg(rs2)}, {_target(pc, imm):#x}"
    if opcode in (0x03, 0x23, 0x13, 0x1B):
        if opcode == 0x23:
            imm = _simm(
                (((word >> 25) & 0x7F) << 5)
                | ((word >> 7) & 0x1F),
                12,
            )
            return f"{mnemonic}\t{_reg(rs2)}, {imm}({_reg(rs1)})"
        imm = _simm((word >> 20) & 0xFFF, 12)
        if opcode in (0x13, 0x1B) and mnemonic in (
            "slli", "srli", "srai", "slliw", "srliw", "sraiw", "rori", "roriw",
            "slli.uw", "bclri", "bexti", "binvi", "bseti",
        ):
            return f"{mnemonic}\t{_reg(rd)}, {_reg(rs1)}, {_shamt(word)}"
        if opcode in (0x13, 0x1B) and mnemonic in (
            "clz", "ctz", "cpop", "sext.b", "sext.h", "orc.b", "rev8",
            "clzw", "ctzw", "cpopw",
        ):
            return f"{mnemonic}\t{_reg(rd)}, {_reg(rs1)}"
        if opcode == 0x03:
            return f"{mnemonic}\t{_reg(rd)}, {imm}({_reg(rs1)})"
        return f"{mnemonic}\t{_reg(rd)}, {_reg(rs1)}, {imm}"
    if opcode in (0x33, 0x3B):
        if mnemonic == "zext.h":
            return f"{mnemonic}\t{_reg(rd)}, {_reg(rs1)}"
        return f"{mnemonic}\t{_reg(rd)}, {_reg(rs1)}, {_reg(rs2)}"
    if opcode == 0x2F:
        aq = (word >> 26) & 1
        rl = (word >> 25) & 1
        ord_sfx = (".aq" if aq else "") + (".rl" if rl else "")
        if mnemonic.startswith("lr."):
            return f"{mnemonic}{ord_sfx}\t{_reg(rd)}, ({_reg(rs1)})"
        return f"{mnemonic}{ord_sfx}\t{_reg(rd)}, {_reg(rs2)}, ({_reg(rs1)})"
    if opcode == 0x73:
        if funct3 == 0:
            return mnemonic
        csr = (word >> 20) & 0xFFF
        csr_text = CSR_NAMES.get(csr, f"{csr:#x}")
        if funct3 in (1, 2, 3):
            return f"{mnemonic}\t{_reg(rd)}, {csr_text}, {_reg(rs1)}"
        zimm = (word >> 15) & 0x1F
        return f"{mnemonic}\t{_reg(rd)}, {csr_text}, {zimm}"
    if opcode == 0x0F:
        if funct3 == 2:
            return f"{mnemonic}\t0({_reg(rs1)})"
        return mnemonic
    raise UnsupportedInstruction(f"cannot format opcode {opcode:#x}")


def render_disassembly(
    elf: _Elf,
    *,
    allow_m: bool = False,
    allow_a: bool = False,
    allow_c: bool = False,
    allow_zbb: bool = False,
    allow_zba: bool = False,
    allow_zbs: bool = False,
) -> str:
    exec_sections = sorted(
        (
            s for s in elf.raw_section_list
            if (s["flags"] & SHF_ALLOC)
            and (s["flags"] & SHF_EXECINSTR)
            and s["type"] == SHT_PROGBITS
        ),
        key=lambda s: s["addr"],
    )
    lines = []
    for sec in exec_sections:
        lines.append(f"Disassembly of section {sec['name']}:\n")
        bytes_text = elf.bytes_of(sec)
        lines.append(f"{sec['addr']:#010x} <{sec['name']}>:\n")
        off = 0
        align_req = 2 if allow_c else 4
        while off + align_req <= len(bytes_text):
            pc = sec["addr"] + off
            if allow_c:
                half = struct.unpack_from("<H", bytes_text, off)[0]
                if (half & 0x3) != 0x3:
                    try:
                        mnem = decode_compressed_instruction(half)
                        lines.append(f"  {pc:#08x}: {half:04x}    \t{mnem}\n")
                    except UnsupportedInstruction as exc:
                        lines.append(
                            f"  {pc:#08x}: {half:04x}    \t.insn 2, 0x{half:04x} ({exc})\n"
                        )
                    off += 2
                    continue
                if off + 4 > len(bytes_text):
                    break
            word = struct.unpack_from("<I", bytes_text, off)[0]
            off += 4
            try:
                formatted = _format_instruction(
                    word,
                    pc,
                    allow_m=allow_m,
                    allow_a=allow_a,
                    allow_zbb=allow_zbb,
                    allow_zba=allow_zba,
                    allow_zbs=allow_zbs,
                )
                lines.append(f"  {pc:#08x}: {word:08x}\t{formatted}\n")
            except UnsupportedInstruction as exc:
                lines.append(
                    f"  {pc:#08x}: {word:08x}\t.insn 4, 0x{word:08x} ({exc})\n"
                )
        lines.append("\n")
    return "".join(lines)


def render_map(elf: _Elf, region_name: str, region_base: int, region_size: int,
               end_symbol: str | None) -> tuple[str, int]:
    region_end = region_base + region_size
    alloc = sorted(
        (s for s in elf.raw_section_list if s["flags"] & SHF_ALLOC),
        key=lambda s: s["addr"],
    )
    max_end = region_base
    out_of_region: list[str] = []
    for sec in alloc:
        start = sec["addr"]
        end = sec["addr"] + sec["size"]
        if sec["size"] == 0 and not (region_base <= start <= region_end):
            out_of_region.append(f"{sec['name']} starts outside region")
        if sec["size"] and not (region_base <= start and end <= region_end):
            out_of_region.append(
                f"{sec['name']} [{start:#x}, {end:#x}) outside region "
                f"[{region_base:#x}, {region_end:#x})"
            )
        if start >= region_base:
            max_end = max(max_end, end)
    symbols, _undefined = elf.symbols()
    end_value = None
    if end_symbol:
        if end_symbol not in symbols:
            out_of_region.append(f"missing linker end symbol {end_symbol}")
        else:
            end_value = symbols[end_symbol]["value"]
            if not (region_base <= end_value <= region_end):
                out_of_region.append(
                    f"{end_symbol} {end_value:#x} outside region "
                    f"[{region_base:#x}, {region_end:#x})"
                )
    if out_of_region:
        raise ValueError("\n".join(out_of_region))

    lines = [
        "Linker map for ELF (Zig firmware)",
        f"entry: {elf.entry:#x}",
        f"region: {region_name} [{region_base:#x}, {region_end:#x})",
        f"allocated image end: {max_end:#x} ({max_end - region_base} bytes)",
    ]
    if end_value is not None:
        lines.append(f"{end_symbol}: {end_value:#x}")
    lines += ["", "Allocatable sections:"]
    for sec in alloc:
        flags = []
        if sec["flags"] & SHF_EXECINSTR:
            flags.append("exec")
        if sec["flags"] & SHF_WRITE:
            flags.append("write")
        if sec["flags"] & SHF_ALLOC:
            flags.append("alloc")
        type_name = "NOBITS" if sec["type"] == SHT_NOBITS else "PROGBITS"
        lines.append(
            f"  {sec['name']:<20} {sec['addr']:#018x} "
            f"({sec['size']} bytes) {type_name} {','.join(flags)}"
        )
    lines += ["", "Key linker symbols:"]
    for name in sorted(symbols):
        if name.startswith("$"):
            continue
        sym = symbols[name]
        lines.append(
            f"  {name:<32} {sym['value']:#018x} ({sym['size']} bytes)"
        )
    lines += [
        "",
        f"region check: PASS ({max_end - region_base} bytes <= "
        f"{region_size} bytes)",
    ]
    return "\n".join(lines) + "\n", max_end


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="elf_views.py")
    ap.add_argument("--elf", required=True, type=Path)
    ap.add_argument("--dis", type=Path, default=None)
    ap.add_argument("--map", type=Path, default=None)
    ap.add_argument("--region-name", default="image")
    ap.add_argument("--region-base", type=lambda s: int(s, 0), default=None)
    ap.add_argument("--region-size", type=lambda s: int(s, 0), default=None)
    ap.add_argument("--end-symbol", default=None)
    ap.add_argument(
        "--isa",
        default="rv64i",
        choices=("rv64i", "rv64im", "rv64imac_zbb", "rv64imac_zba_zbb_zbs"),
    )
    args = ap.parse_args(argv)
    elf = _Elf(args.elf.read_bytes())
    if args.dis is not None:
        args.dis.parent.mkdir(parents=True, exist_ok=True)
        args.dis.write_text(
            render_disassembly(
                elf,
                allow_m=(args.isa in ("rv64im", "rv64imac_zbb", "rv64imac_zba_zbb_zbs")),
                allow_a=(args.isa in ("rv64imac_zbb", "rv64imac_zba_zbb_zbs")),
                allow_c=(args.isa in ("rv64imac_zbb", "rv64imac_zba_zbb_zbs")),
                allow_zbb=(args.isa in ("rv64imac_zbb", "rv64imac_zba_zbb_zbs")),
                allow_zba=(args.isa == "rv64imac_zba_zbb_zbs"),
                allow_zbs=(args.isa == "rv64imac_zba_zbb_zbs"),
            )
        )
    if args.map is not None:
        if args.region_base is None or args.region_size is None:
            print("--map requires --region-base and --region-size", file=sys.stderr)
            return 1
        try:
            text, _ = render_map(
                elf,
                args.region_name,
                args.region_base,
                args.region_size,
                args.end_symbol,
            )
        except (OSError, ValueError) as exc:
            print(f"{args.elf}: region check FAILED:\n{exc}", file=sys.stderr)
            return 1
        args.map.parent.mkdir(parents=True, exist_ok=True)
        args.map.write_text(text)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
