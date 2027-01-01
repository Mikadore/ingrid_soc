#!/usr/bin/env python3
"""check_rv64i.py -- audit a linked Ingrid firmware ELF against the core ISA.

The Ingrid core implements RV64I + Zifencei (`FENCE.I`) with 32-bit
instruction encodings plus the documented Zicsr/Zicntr/MRET/SRET/WFI/SFENCE.VMA
subset, and in the full `rv64imac_zbb` profile also RV64M, RV64A (`Zaamo`+`Zalrsc`),
RV64C (`Zca`+`Zcb`), and RV64 `Zbb`. It does not implement F, D, or V.
RV32 smoke firmware must stay in the 32-bit base subset (no
compressed instructions).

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

# CSRs implemented by src/csr.spade:
#   - Supervisor (Bare/Sv39 + Svpbmt + Sstc): sstatus, sie, stvec, scounteren,
#     senvcfg, sscratch, sepc, scause, stval, sip, stimecmp (0x14D), satp
#   - Machine trap/ISA/delegation/counter-ctrl/envcfg: mstatus, misa, medeleg,
#     mideleg, mie, mtvec, mcounteren, menvcfg, mcountinhibit, mscratch, mepc,
#     mcause, mtval, mip
#   - PMP (entries 0..7): pmpcfg0, pmpaddr0..pmpaddr7
#   - Zicntr base counters (NO RV32 *h):
#     mcycle, minstret (MRW); cycle, time, instret (URO)
#   - Zihpm hardwired-zero v0 HPM counters/events (NO RV32 *h):
#     mhpmevent3..31 (0x323..0x33F, MRW), mhpmcounter3..31 (0xB03..0xB1F, MRW),
#     hpmcounter3..31 (0xC03..0xC1F, URO)
#   - Machine Information (MRO): mvendorid, marchid, mimpid, mhartid, mconfigptr
SUPPORTED_CSRS = frozenset(
    {
        # Supervisor CSRs (includes Sstc stimecmp=0x14D; RV32 stimecmph=0x15D stays illegal)
        0x100, 0x104, 0x105, 0x106, 0x10A, 0x140, 0x141, 0x142, 0x143, 0x144, 0x14D, 0x180,
        # Machine trap/ISA/delegation/counter-ctrl/envcfg CSRs
        0x300, 0x301, 0x302, 0x303, 0x304, 0x305, 0x306, 0x30A, 0x320,
        0x340, 0x341, 0x342, 0x343, 0x344,
        # PMP CSRs
        0x3A0,
        # Zicntr base counters (MRW + URO)
        0xB00, 0xB02,
        0xC00, 0xC01, 0xC02,
        # Machine Information CSRs (MRO)
        0xF11, 0xF12, 0xF13, 0xF14, 0xF15,
    }
    | {0x3B0 + i for i in range(8)}
    | {0x320 + i for i in range(3, 32)}
    | {0xB00 + i for i in range(3, 32)}
    | {0xC00 + i for i in range(3, 32)}
)

# Rust lld emitted explicit `$xrv64i...` mapping symbols; Zig emits plain `$x`.
# Accept plain `$x` and the documented ISA-profile mapping symbol names only.
RV64I_MAPPING_SYMBOL = re.compile(
    r"^\$xrv(?:32|64)i[0-9]+p[0-9]+(?:_(?:zicsr|zifencei|zicbom|zicbop|zicboz|zicond|zihintntl|zihintpause|sstc|svpbmt|svvptc)[0-9]+p[0-9]+)*$"
)
RV64IM_MAPPING_SYMBOL = re.compile(
    r"^\$xrv64i[0-9]+p[0-9]+(?:_(?:m|zicsr|zicntr|zihpm|zifencei|zicbom|zicboz|zicond|zihintntl|zicbop|zihintpause|zimop|sstc|svpbmt|svvptc)[0-9]+p[0-9]+)*$"
)
RV64IMAC_ZBB_MAPPING_SYMBOL = re.compile(
    r"^\$xrv64i[0-9]+p[0-9]+(?:_(?:m|a|c|zicsr|zicntr|zihpm|zifencei|zicbom|zicboz|zicond|zaamo|zalrsc|zca|zcb|zbb|zmmul|zihintntl|zicbop|zihintpause|zimop|zcmop|sstc|svpbmt|svvptc)[0-9]+p[0-9]+)*$"
)
RV64IMAC_ZBA_ZBB_ZBS_MAPPING_SYMBOL = re.compile(
    r"^\$xrv64i[0-9]+p[0-9]+(?:_(?:m|a|c|b|zicsr|zicntr|zihpm|zifencei|zicbom|zicboz|zicond|zaamo|zalrsc|zca|zcb|zba|zbb|zbs|zmmul|zihintntl|zicbop|zihintpause|zimop|zcmop|sstc|svpbmt|svvptc)[0-9]+p[0-9]+)*$"
)

HELLO_BASE = 0x80000000
HELLO_RAM_SIZE = 0x4000000
HELLO_STACK_TOP = 0x84000000


class UnsupportedInstruction(ValueError):
    """The instruction is outside the Ingrid core's implemented subset."""


def decode_compressed_instruction(half: int) -> str:
    """Return the mnemonic for an Ingrid-supported 16-bit RV64C (`Zca`+`Zcb`) instruction.

    Accepts RV64 integer compressed instructions (`Zca`) plus RV64 `Zcb`
    additional compressed instructions (`c.lbu`, `c.lhu`, `c.lh`, `c.sb`,
    `c.sh`, `c.mul`, `c.zext.b`, `c.sext.b`, `c.zext.h`, `c.sext.h`,
    `c.zext.w`, `c.not`) and standard architectural HINTs; rejects `0x0000`,
    `C.FLD*`/`C.FSD*` (no F/D), and all reserved encodings.
    """
    half &= 0xFFFF
    op = half & 0x3
    if op == 0x3:
        raise UnsupportedInstruction(f"not a 16-bit compressed encoding ({half:#06x})")
    if half == 0:
        raise UnsupportedInstruction("illegal all-zero compressed encoding 0x0000")

    funct3 = (half >> 13) & 0x7
    if op == 0:
        if funct3 == 0:
            if ((half >> 5) & 0xFF) == 0:
                raise UnsupportedInstruction(f"reserved C.ADDI4SPN nzuimm=0 ({half:#06x})")
            return "c.addi4spn"
        if funct3 == 2:
            return "c.lw"
        if funct3 == 3:
            return "c.ld"
        if funct3 == 4:
            sub = (half >> 10) & 0x7
            b6 = (half >> 6) & 1
            if sub == 0:
                return "c.lbu"
            if sub == 1:
                return "c.lh" if b6 else "c.lhu"
            if sub == 2:
                return "c.sb"
            if sub == 3:
                if b6 == 0:
                    return "c.sh"
                raise UnsupportedInstruction(f"reserved Q0 Zcb encoding {half:#06x}")
            raise UnsupportedInstruction(f"reserved Q0 Zcb encoding {half:#06x}")
        if funct3 == 6:
            return "c.sw"
        if funct3 == 7:
            return "c.sd"
        raise UnsupportedInstruction(f"unsupported Q0 compressed encoding {half:#06x} (funct3={funct3})")

    if op == 1:
        rd = (half >> 7) & 0x1F
        if funct3 == 0:
            return "c.nop" if rd == 0 else "c.addi"
        if funct3 == 1:
            if rd == 0:
                raise UnsupportedInstruction(f"reserved C.ADDIW rd=0 ({half:#06x})")
            return "c.addiw"
        if funct3 == 2:
            return "c.li"
        if funct3 == 3:
            nzimm = (((half >> 12) & 1) << 5) | ((half >> 2) & 0x1F)
            if nzimm == 0:
                if (rd & 0x11) == 0x01:
                    return f"c.mop.{rd}"
                raise UnsupportedInstruction(f"reserved C.LUI/C.ADDI16SP nzimm=0 ({half:#06x})")
            return "c.addi16sp" if rd == 2 else "c.lui"
        if funct3 == 4:
            subop = (half >> 10) & 0x3
            if subop == 0:
                return "c.srli"
            if subop == 1:
                return "c.srai"
            if subop == 2:
                return "c.andi"
            bit12 = (half >> 12) & 1
            funct2 = (half >> 5) & 0x3
            alu_map = {
                (0, 0): "c.sub",
                (0, 1): "c.xor",
                (0, 2): "c.or",
                (0, 3): "c.and",
                (1, 0): "c.subw",
                (1, 1): "c.addw",
            }
            if (bit12, funct2) in alu_map:
                return alu_map[(bit12, funct2)]
            if bit12 == 1 and funct2 == 2:
                return "c.mul"
            if bit12 == 1 and funct2 == 3:
                unary_map = {
                    0: "c.zext.b",
                    1: "c.sext.b",
                    2: "c.zext.h",
                    3: "c.sext.h",
                    4: "c.zext.w",
                    5: "c.not",
                }
                sub3 = (half >> 2) & 0x7
                if sub3 in unary_map:
                    return unary_map[sub3]
            raise UnsupportedInstruction(f"reserved Q1 ALU compressed encoding {half:#06x}")
        if funct3 == 5:
            return "c.j"
        if funct3 == 6:
            return "c.beqz"
        if funct3 == 7:
            return "c.bnez"

    # op == 2
    rd = (half >> 7) & 0x1F
    rs2 = (half >> 2) & 0x1F
    if funct3 == 0:
        return "c.slli"
    if funct3 == 2:
        if rd == 0:
            raise UnsupportedInstruction(f"reserved C.LWSP rd=0 ({half:#06x})")
        return "c.lwsp"
    if funct3 == 3:
        if rd == 0:
            raise UnsupportedInstruction(f"reserved C.LDSP rd=0 ({half:#06x})")
        return "c.ldsp"
    if funct3 == 4:
        bit12 = (half >> 12) & 1
        if bit12 == 0:
            if rs2 == 0:
                if rd == 0:
                    raise UnsupportedInstruction(f"reserved C.JR rd=0 ({half:#06x})")
                return "c.jr"
            return "c.mv"
        if rd == 0 and rs2 == 0:
            return "c.ebreak"
        if rs2 == 0:
            return "c.jalr"
        if rd == 0:
            c_ntl = {
                2: "c.ntl.p1",
                3: "c.ntl.pall",
                4: "c.ntl.s1",
                5: "c.ntl.all",
            }
            if rs2 in c_ntl:
                return c_ntl[rs2]
        return "c.add"
    if funct3 == 6:
        return "c.swsp"
    if funct3 == 7:
        return "c.sdsp"
    raise UnsupportedInstruction(f"unsupported Q2 compressed encoding {half:#06x} (funct3={funct3})")


def _op(
    word: int,
    *,
    allow_m: bool = False,
    allow_a: bool = False,
    allow_zbb: bool = False,
    allow_zba: bool = False,
    allow_zbs: bool = False,
) -> str:
    opcode = word & 0x7F
    rd = (word >> 7) & 0x1F
    funct3 = (word >> 12) & 0x7
    rs1 = (word >> 15) & 0x1F
    funct7 = (word >> 25) & 0x7F
    funct6 = (word >> 26) & 0x3F
    imm12 = (word >> 20) & 0xFFF
    rs2 = (word >> 20) & 0x1F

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
        if funct3 == 6 and rd == 0:
            zicbop = {0: "prefetch.i", 1: "prefetch.r", 3: "prefetch.w"}
            subop = imm12 & 0x1F
            if subop in zicbop:
                return zicbop[subop]
        names = {0: "addi", 2: "slti", 3: "sltiu", 4: "xori", 6: "ori", 7: "andi"}
        if funct3 in names:
            return names[funct3]
        if funct3 == 1:
            if funct6 == 0b000000:
                return "slli"
            if allow_zbs:
                zbs_imm = {
                    0b001010: "bseti",
                    0b010010: "bclri",
                    0b011010: "binvi",
                }
                if funct6 in zbs_imm:
                    return zbs_imm[funct6]
            if allow_zbb:
                zbb_unary = {
                    0x600: "clz",
                    0x601: "ctz",
                    0x602: "cpop",
                    0x604: "sext.b",
                    0x605: "sext.h",
                }
                if imm12 in zbb_unary:
                    return zbb_unary[imm12]
            raise UnsupportedInstruction(f"OP-IMM shift/unary imm12={imm12:#x}")
        if funct3 == 5:
            if funct6 == 0b000000:
                return "srli"
            if funct6 == 0b010000:
                return "srai"
            if allow_zbs and funct6 == 0b010010:
                return "bexti"
            if allow_zbb:
                if funct6 == 0b011000:
                    return "rori"
                if imm12 == 0x287:
                    return "orc.b"
                if imm12 == 0x6B8:
                    return "rev8"
            raise UnsupportedInstruction(f"OP-IMM right shift/unary imm12={imm12:#x}")
        raise UnsupportedInstruction(f"OP-IMM funct3={funct3}")
    if opcode == 0x1B:
        if funct3 == 0:
            return "addiw"
        if funct3 == 1:
            if funct7 == 0:
                return "slliw"
            if allow_zba and funct6 == 0b000010:
                return "slli.uw"
            if allow_zbb:
                zbb_unary_w = {0x600: "clzw", 0x601: "ctzw", 0x602: "cpopw"}
                if imm12 in zbb_unary_w:
                    return zbb_unary_w[imm12]
        if funct3 == 5:
            if funct7 == 0:
                return "srliw"
            if funct7 == 0x20:
                return "sraiw"
            if allow_zbb and funct7 == 0x30:
                return "roriw"
        raise UnsupportedInstruction(
            f"OP-IMM-32 funct3={funct3} funct7={funct7:#x} imm12={imm12:#x}"
        )
    if opcode == 0x33:
        if funct7 == 0x00 and funct3 == 0 and rd == 0 and rs1 == 0:
            ntl = {2: "ntl.p1", 3: "ntl.pall", 4: "ntl.s1", 5: "ntl.all"}
            if rs2 in ntl:
                return ntl[rs2]
        names = {
            (0x00, 0): "add", (0x20, 0): "sub",
            (0x00, 1): "sll", (0x00, 2): "slt",
            (0x00, 3): "sltu", (0x00, 4): "xor",
            (0x00, 5): "srl", (0x20, 5): "sra",
            (0x00, 6): "or", (0x00, 7): "and",
            # Zicond v1.0
            (0x07, 5): "czero.eqz", (0x07, 7): "czero.nez",
        }
        if allow_m:
            names.update({
                (0x01, 0): "mul", (0x01, 1): "mulh",
                (0x01, 2): "mulhsu", (0x01, 3): "mulhu",
                (0x01, 4): "div", (0x01, 5): "divu",
                (0x01, 6): "rem", (0x01, 7): "remu",
            })
        if allow_zba:
            names.update({
                (0x10, 2): "sh1add", (0x10, 4): "sh2add", (0x10, 6): "sh3add",
            })
        if allow_zbb:
            names.update({
                (0x20, 7): "andn", (0x20, 6): "orn", (0x20, 4): "xnor",
                (0x05, 4): "min", (0x05, 5): "minu",
                (0x05, 6): "max", (0x05, 7): "maxu",
                (0x30, 1): "rol", (0x30, 5): "ror",
            })
        if allow_zbs:
            names.update({
                (0x24, 1): "bclr", (0x24, 5): "bext",
                (0x34, 1): "binv", (0x14, 1): "bset",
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
        if allow_zba:
            names.update({
                (0x04, 0): "add.uw",
                (0x10, 2): "sh1add.uw", (0x10, 4): "sh2add.uw", (0x10, 6): "sh3add.uw",
            })
        if allow_zbb:
            names.update({
                (0x30, 1): "rolw", (0x30, 5): "rorw",
            })
            if funct7 == 0x04 and funct3 == 4:
                if rs2 == 0:
                    return "zext.h"
                raise UnsupportedInstruction(f"ZEXT.H requires rs2=0 (got rs2={rs2})")
        if (funct7, funct3) in names:
            return names[(funct7, funct3)]
        raise UnsupportedInstruction(
            f"OP-32 funct7={funct7:#x} funct3={funct3}"
        )
    if opcode == 0x2F and allow_a:
        if funct3 not in (2, 3):
            raise UnsupportedInstruction(f"AMO unsupported width funct3={funct3} (only .w/.d supported)")
        suffix = "w" if funct3 == 2 else "d"
        funct5 = (word >> 27) & 0x1F
        if funct5 == 0x02:
            if rs2 != 0:
                raise UnsupportedInstruction(f"LR.{suffix} requires rs2=0 (got rs2={rs2})")
            return f"lr.{suffix}"
        amo_ops = {
            0x03: "sc",
            0x01: "amoswap",
            0x00: "amoadd",
            0x04: "amoxor",
            0x0C: "amoand",
            0x08: "amoor",
            0x10: "amomin",
            0x14: "amomax",
            0x18: "amominu",
            0x1C: "amomaxu",
        }
        if funct5 in amo_ops:
            return f"{amo_ops[funct5]}.{suffix}"
        raise UnsupportedInstruction(f"unsupported AMO funct5={funct5:#x}")
    if opcode == 0x0F:
        if word == 0x0100000F:
            return "pause"
        if funct3 == 0:
            return "fence"
        if funct3 == 1:
            return "fence.i"
        if funct3 == 2:
            rd = (word >> 7) & 0x1F
            if rd != 0:
                raise UnsupportedInstruction(f"CBO requires rd=0 (got rd={rd})")
            cbo_ops = {0x000: "cbo.inval", 0x001: "cbo.clean", 0x002: "cbo.flush", 0x004: "cbo.zero"}
            if imm12 in cbo_ops:
                return cbo_ops[imm12]
            raise UnsupportedInstruction(f"unsupported CBO imm12={imm12:#x}")
        raise UnsupportedInstruction(f"FENCE funct3={funct3}")
    if opcode == 0x73:
        if funct3 == 0:
            if funct7 == 0b0001001 and rd == 0:
                return "sfence.vma"
            system = {
                0x00000073: "ecall",
                0x00100073: "ebreak",
                0x10200073: "sret",
                0x30200073: "mret",
                0x10500073: "wfi",
            }
            if word in system:
                return system[word]
            raise UnsupportedInstruction(f"SYSTEM encoding {word:#010x}")
        if funct3 == 4:
            if (imm12 & 0xB3C) == 0x81C:
                n = (((imm12 >> 10) & 1) << 4) | (((imm12 >> 6) & 3) << 2) | (imm12 & 3)
                return f"mop.r.{n}"
            if (funct7 & 0x59) == 0x41:
                n = (((imm12 >> 10) & 1) << 2) | ((imm12 >> 6) & 3)
                return f"mop.rr.{n}"
            raise UnsupportedInstruction(f"unsupported SYSTEM funct3=4 encoding {word:#010x}")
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
    allow_a: bool = False,
    allow_zbb: bool = False,
    allow_zba: bool = False,
    allow_zbs: bool = False,
) -> str:
    """Return the mnemonic for an Ingrid-supported 32-bit instruction."""
    del ignored
    return _op(
        word,
        allow_m=allow_m,
        allow_a=allow_a,
        allow_zbb=allow_zbb,
        allow_zba=allow_zba,
        allow_zbs=allow_zbs,
    )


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
    if kind == "kernel-opensbi":
        ddr_end = int(platform["payload"]["base"]) + int(platform["payload"]["size"])
        base = int(platform["opensbi"]["jump_addr"])
        size = ddr_end - base
        return base, size, "payload"
    if kind == "bootloader":
        base = int(platform["boot"]["base"])
        size = int(platform["boot"]["size"])
        return base, size, "boot"
    if kind == "bringup":
        bram = platform.get("bram", platform["ram"])
        base = int(bram["base"])
        size = int(bram["size"])
        return base, size, "bram"
    if kind == "hello":
        return HELLO_BASE, HELLO_RAM_SIZE, "qemu-ram"
    raise ValueError(f"unknown audit kind '{kind}'")


def _check_ddr_sign_extension(
    elf: _Elf,
    exec_sections: list[dict],
    alloc_sections: list[dict],
    base: int,
    limit_end: int,
    *,
    allow_c: bool = False,
) -> list[str]:
    """Catch accidental RV64 medlow / sign-extended DDR pointers (0xFFFF_FFFF_8xxx_xxxx).

    The Ingrid core traps any physical address with nonzero upper 32 bits.
    For RV64 images linked at >= 0x8000_0000, `-mcmodel=medium` (`medany`)
    must be used so symbols materialize via PC-relative `auipc` rather than
    sign-extending `lui`.
    """
    if elf.elf_class != ELFCLASS64 or base < 0x8000_0000:
        return []

    errors: list[str] = []
    ddr_lo_imm20 = (base >> 12) & 0xFFFFF
    # Include +1 page for negative 12-bit addi offsets (e.g. lui 0x84000; addi -N).
    ddr_hi_imm20 = min(0xFFFFF, ((limit_end + 0xFFF) >> 12) & 0xFFFFF)
    sext_lo = 0xFFFF_FFFF_0000_0000 | base
    sext_hi = 0xFFFF_FFFF_0000_0000 | (limit_end - 1)

    # 1. Scan non-executable PROGBITS data/rodata for sign-extended 64-bit DDR pointers.
    for sec in alloc_sections:
        if sec["type"] != SHT_PROGBITS or (sec["flags"] & SHF_EXECINSTR):
            continue
        blob = elf.bytes_of(sec)
        for off in range(0, len(blob) - (len(blob) % 8), 8):
            val = struct.unpack_from("<Q", blob, off)[0]
            if sext_lo <= val <= sext_hi:
                errors.append(
                    f"section {sec['name']}+{off:#x} contains sign-extended "
                    f"64-bit DDR pointer {val:#018x} (missing -mcmodel=medium?)"
                )

    # 2. Scan executable sections for `lui rd, 0x80000..0x84000` used directly as
    #    a base address register in load/store/amo/jalr (or addi-into-base) without
    #    an intervening shift/mask clearing the upper 32 bits.
    for sec in exec_sections:
        blob = elf.bytes_of(sec)
        # Map reg -> (pc, imm20) for registers currently holding a sign-extended
        # DDR lui value. Cleared on any branch/jump or non-addi overwrite.
        sext_regs: dict[int, tuple[int, int]] = {}
        off = 0
        while off + 2 <= len(blob):
            half = struct.unpack_from("<H", blob, off)[0]
            pc = sec["addr"] + off
            if allow_c and (half & 0x3) != 0x3:
                op = half & 0x3
                funct3 = (half >> 13) & 0x7
                if op == 0 and funct3 in (2, 3, 6, 7):  # c.lw/ld/sw/sd
                    rs1_c = 8 + ((half >> 7) & 0x7)
                    rd_c = 8 + ((half >> 2) & 0x7)
                    if rs1_c in sext_regs:
                        lui_pc, imm20 = sext_regs[rs1_c]
                        errors.append(
                            f"instruction at {pc:#x} uses sign-extended DDR base "
                            f"x{rs1_c} from `lui x{rs1_c}, {imm20:#x}` at {lui_pc:#x} "
                            "(compile with -mcmodel=medium)"
                        )
                    if funct3 in (2, 3):
                        sext_regs.pop(rd_c, None)
                elif op == 0 and funct3 == 4:  # Zcb c.lbu/lhu/lh/sb/sh
                    rs1_c = 8 + ((half >> 7) & 0x7)
                    rd_c = 8 + ((half >> 2) & 0x7)
                    if rs1_c in sext_regs:
                        lui_pc, imm20 = sext_regs[rs1_c]
                        errors.append(
                            f"instruction at {pc:#x} uses sign-extended DDR base "
                            f"x{rs1_c} from `lui x{rs1_c}, {imm20:#x}` at {lui_pc:#x} "
                            "(compile with -mcmodel=medium)"
                        )
                    if ((half >> 10) & 0x7) in (0, 1):
                        sext_regs.pop(rd_c, None)
                elif op == 0 and funct3 == 0:  # c.addi4spn
                    sext_regs.pop(8 + ((half >> 2) & 0x7), None)
                elif op == 1:
                    if funct3 in (5, 6, 7):  # c.j/c.beqz/c.bnez
                        sext_regs.clear()
                    elif funct3 in (1, 2, 3):  # c.addiw/c.li/c.lui/c.addi16sp (c.mop.n is pure NOP)
                        nzimm = (((half >> 12) & 1) << 5) | ((half >> 2) & 0x1F)
                        if not (funct3 == 3 and nzimm == 0):
                            sext_regs.pop((half >> 7) & 0x1F, None)
                    elif funct3 == 4:  # c.srli/c.srai/c.andi/c.sub/xor/or/and/subw/addw
                        sext_regs.pop(8 + ((half >> 7) & 0x7), None)
                elif op == 2:
                    rd_c = (half >> 7) & 0x1F
                    rs2_c = (half >> 2) & 0x1F
                    if funct3 == 4 and rs2_c == 0:  # c.jr/c.jalr/c.ebreak
                        if rd_c in sext_regs and rd_c != 0:
                            lui_pc, imm20 = sext_regs[rd_c]
                            errors.append(
                                f"instruction at {pc:#x} uses sign-extended DDR base "
                                f"x{rd_c} from `lui x{rd_c}, {imm20:#x}` at {lui_pc:#x} "
                                "(compile with -mcmodel=medium)"
                            )
                        sext_regs.clear()
                    elif funct3 in (0, 2, 3):  # c.slli/c.lwsp/c.ldsp
                        sext_regs.pop(rd_c, None)
                    elif funct3 == 4 and rs2_c != 0:  # c.mv / c.add
                        if ((half >> 12) & 1) == 0:  # c.mv
                            if rs2_c in sext_regs and rd_c != 0:
                                sext_regs[rd_c] = sext_regs[rs2_c]
                            else:
                                sext_regs.pop(rd_c, None)
                        else:
                            sext_regs.pop(rd_c, None)
                off += 2
                continue

            if off + 4 > len(blob):
                break
            word = struct.unpack_from("<I", blob, off)[0]
            off += 4
            opcode = word & 0x7F
            rd = (word >> 7) & 0x1F
            funct3 = (word >> 12) & 0x7
            rs1 = (word >> 15) & 0x1F

            if opcode == 0x37:  # LUI
                imm20 = (word >> 12) & 0xFFFFF
                if rd != 0 and ddr_lo_imm20 <= imm20 <= ddr_hi_imm20:
                    sext_regs[rd] = (pc, imm20)
                else:
                    sext_regs.pop(rd, None)
            elif opcode in (0x03, 0x23, 0x2F, 0x67) or (opcode == 0x0F and funct3 == 2):  # LOAD, STORE, AMO, JALR, CBO
                if rs1 in sext_regs:
                    lui_pc, imm20 = sext_regs[rs1]
                    errors.append(
                        f"instruction at {pc:#x} uses sign-extended DDR base "
                        f"x{rs1} from `lui x{rs1}, {imm20:#x}` at {lui_pc:#x} "
                        "(compile with -mcmodel=medium)"
                    )
                if opcode in (0x03, 0x2F, 0x67):
                    sext_regs.pop(rd, None)
                if opcode == 0x67:
                    sext_regs.clear()
            elif opcode == 0x13 and funct3 == 0:  # ADDI
                if rs1 in sext_regs and rd != 0:
                    # `addi rd, rs1, imm12` keeps bits [63:32] all 1s.
                    sext_regs[rd] = sext_regs[rs1]
                else:
                    sext_regs.pop(rd, None)
            elif opcode == 0x73 and funct3 == 4:  # Zimop (writes 0 to rd)
                sext_regs.pop(rd, None)
            elif opcode in (0x63, 0x6F, 0x73):  # BRANCH, JAL, SYSTEM
                sext_regs.clear()
            else:
                # Any other instruction writing rd (shift, mask, auipc, op, etc.)
                # clears the taint on rd.
                if opcode in (0x17, 0x13, 0x1B, 0x33, 0x3B):
                    sext_regs.pop(rd, None)

    return errors


def audit_elf(
    elf_path: Path,
    platform: dict,
    bin_path: Path | None = None,
    kind: str = "payload",
    isa: str = "rv64i",
    privilege: str | None = None,
) -> str:
    if isa not in ("rv64i", "rv64im", "rv64imac_zbb", "rv64imac_zba_zbb_zbs"):
        raise ValueError(f"unknown ISA profile '{isa}'")
    if privilege is None:
        privilege = "s" if kind in ("kernel", "kernel-opensbi") else "m"
    if privilege not in ("m", "s", "any"):
        raise ValueError(f"unknown privilege audit mode '{privilege}'")
    allow_m = isa in ("rv64im", "rv64imac_zbb", "rv64imac_zba_zbb_zbs")
    allow_a = isa in ("rv64imac_zbb", "rv64imac_zba_zbb_zbs")
    allow_c = isa in ("rv64imac_zbb", "rv64imac_zba_zbb_zbs")
    allow_zbb = isa in ("rv64imac_zbb", "rv64imac_zba_zbb_zbs")
    allow_zba = isa == "rv64imac_zba_zbb_zbs"
    allow_zbs = isa == "rv64imac_zba_zbb_zbs"
    data = elf_path.read_bytes()
    elf = _Elf(data)
    base, size, region_name = _audit_regions(platform, kind)
    limit_end = base + size

    errors: list[str] = []
    if (elf.entry >> 32) != 0:
        errors.append(
            f"ELF entry {elf.entry:#018x} has nonzero upper 32 bits"
        )
    if elf.entry != base:
        errors.append(
            f"ELF entry {elf.entry:#x} != expected base {base:#x}"
        )

    # Executable sections: decode every instruction (variable-length 16/32-bit
    # when allow_c=True; fixed 32-bit otherwise).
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
        align_req = 2 if allow_c else 4
        if len(bytes_text) % align_req != 0:
            errors.append(
                f"executable section {sec['name']} length {len(bytes_text)} "
                f"is not a multiple of {align_req} (compressed/misaligned stream)"
            )
        if sec["name"] == ".text.smode_neg_test" and len(bytes_text) > 64:
            errors.append(
                f"negative privilege test section {sec['name']} is {len(bytes_text)} bytes (> 64 B limit)"
            )
        off = 0
        while off + align_req <= len(bytes_text):
            addr = sec["addr"] + off
            if allow_c:
                half = struct.unpack_from("<H", bytes_text, off)[0]
                if (half & 0x3) != 0x3:
                    try:
                        mnemonic = decode_compressed_instruction(half)
                    except UnsupportedInstruction as exc:
                        errors.append(
                            f"unsupported compressed instruction at {addr:#x}: "
                            f"{half:#06x} ({exc})"
                        )
                    else:
                        instruction_count += 1
                        mnemonics[mnemonic] = mnemonics.get(mnemonic, 0) + 1
                    off += 2
                    continue
                if off + 4 > len(bytes_text):
                    errors.append(
                        f"truncated 32-bit instruction at {addr:#x} in {sec['name']}"
                    )
                    break

            word = struct.unpack_from("<I", bytes_text, off)[0]
            off += 4
            try:
                mnemonic = decode_instruction(
                    word,
                    allow_m=allow_m,
                    allow_a=allow_a,
                    allow_zbb=allow_zbb,
                    allow_zba=allow_zba,
                    allow_zbs=allow_zbs,
                )
            except UnsupportedInstruction as exc:
                errors.append(
                    f"unsupported instruction at {addr:#x}: "
                    f"{word:#010x} ({exc})"
                )
                continue
            if privilege == "s":
                if mnemonic == "mret":
                    errors.append(
                        f"S-mode privilege violation at {addr:#x} ({sec['name']}): "
                        "mret is forbidden in S-mode image"
                    )
                elif (word & 0x7F) == 0x73 and ((word >> 12) & 0x7) in (1, 2, 3, 5, 6, 7):
                    csr_addr = (word >> 20) & 0xFFF
                    funct3 = (word >> 12) & 0x7
                    rs1_or_zimm = (word >> 15) & 0x1F
                    if ((csr_addr >> 8) & 0x3) == 3 and sec["name"] != ".text.smode_neg_test":
                        errors.append(
                            f"S-mode privilege violation at {addr:#x} ({sec['name']}): "
                            f"M-mode CSR {csr_addr:#x} is forbidden outside .text.smode_neg_test"
                        )
                    write_en = funct3 in (1, 5) or rs1_or_zimm != 0
                    if ((csr_addr >> 10) & 0x3) == 3 and write_en and sec["name"] != ".text.smode_neg_test":
                        errors.append(
                            f"S-mode privilege violation at {addr:#x} ({sec['name']}): "
                            f"write to read-only CSR {csr_addr:#x} is forbidden"
                        )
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
        if (start >> 32) != 0 or ((end - 1) >> 32) != 0:
            errors.append(
                f"section {sec['name']} [{start:#018x}, {end:#018x}) has nonzero upper 32 bits"
            )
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

    errors.extend(
        _check_ddr_sign_extension(
            elf, exec_sections, alloc_sections, base, limit_end, allow_c=allow_c
        )
    )

    symbols, undefined = elf.symbols()
    for name, _value in undefined:
        errors.append(f"undefined symbol: {name}")
    alloc_indices = {sec["index"] for sec in alloc_sections}
    for name, sym in sorted(symbols.items()):
        if sym["shndx"] in alloc_indices and (sym["value"] >> 32) != 0:
            errors.append(
                f"symbol {name} address {sym['value']:#018x} has nonzero upper 32 bits"
            )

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
        else:
            sv = stack_sym["value"]
            in_ddr_stack = (base < sv <= limit_end) and (sv % 16 == 0)
            if (sv >> 32) != 0 or (sv != boot_stack_top and not in_ddr_stack):
                errors.append(
                    f"_stack_top {sv:#x} must equal boot stack top "
                    f"{boot_stack_top:#x} or be a 16-byte-aligned DDR address "
                    f"in ({base:#x}, {limit_end:#x}]"
                )
        payload_end_sym = symbols.get("_payload_end")
        if payload_end_sym is None:
            errors.append("missing _payload_end symbol")
        elif not (base <= payload_end_sym["value"] <= limit_end):
            errors.append(
                f"_payload_end {payload_end_sym['value']:#x} outside "
                f"payload region [{base:#x}, {limit_end:#x}]"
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
    elif kind in ("kernel", "kernel-opensbi"):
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

        heap_start_sym = symbols.get("_kernel_heap_start")
        heap_end_sym = symbols.get("_kernel_heap_end")
        guard_bot_sym = symbols.get("_kernel_stack_guard_bottom")
        guard_top_sym = symbols.get("_kernel_stack_guard_top")
        if (
            heap_start_sym is not None
            and heap_end_sym is not None
            and guard_bot_sym is not None
            and guard_top_sym is not None
            and stack_bot_sym is not None
        ):
            hs = heap_start_sym["value"]
            he = heap_end_sym["value"]
            gb = guard_bot_sym["value"]
            gt = guard_top_sym["value"]
            sb = stack_bot_sym["value"]
            if hs % 16 != 0 or he % 16 != 0 or gb % 16 != 0 or gt % 16 != 0:
                errors.append("kernel heap/guard bounds must be 16-byte aligned")
            if not (base <= hs < he <= gb < gt == sb):
                errors.append(
                    f"kernel DDR partitions misordered: heap=[{hs:#x}, {he:#x}) "
                    f"guard=[{gb:#x}, {gt:#x}) stack_bottom={sb:#x}"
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
    if isa == "rv64imac_zba_zbb_zbs":
        mapping_re = RV64IMAC_ZBA_ZBB_ZBS_MAPPING_SYMBOL
    elif isa == "rv64imac_zbb":
        mapping_re = RV64IMAC_ZBB_MAPPING_SYMBOL
    elif allow_m:
        mapping_re = RV64IM_MAPPING_SYMBOL
    else:
        mapping_re = RV64I_MAPPING_SYMBOL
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
        if expected_len < 0:
            errors.append(
                f"file-backed sections end at {max_end:#x}, below image base {base:#x}"
            )
            expected_len = 0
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
        f"privilege: {'S-mode' if privilege == 's' else privilege}",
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
    elif kind in ("kernel", "kernel-opensbi"):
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
    if isa == "rv64imac_zba_zbb_zbs":
        isa_label = (
            "RV64IMAC + Zba + Zbb + Zbs + Zicntr + Zihpm (0-mapped) + Zifencei + "
            "Zcb + Zicbom + Zicboz + Zicond + Zihintntl + Zicbop + Zihintpause + "
            "Zimop + Zcmop + documented Zicsr/MRET/SRET/WFI subset"
        )
    elif isa == "rv64imac_zbb":
        isa_label = (
            "RV64IMAC + Zbb + Zicntr + Zihpm (0-mapped) + Zifencei + Zcb + "
            "Zicbom + Zicboz + Zicond + Zihintntl + Zicbop + Zihintpause + "
            "Zimop + Zcmop + documented Zicsr/MRET/SRET/WFI subset"
        )
    elif allow_m:
        isa_label = (
            "RV64IM + Zifencei + Zicbom + Zicboz + Zicond + Zihintntl + Zicbop + "
            "Zihintpause + Zimop + Zihpm (0-mapped) + documented Zicsr/MRET/SRET/WFI subset"
        )
    else:
        isa_label = (
            "RV32/RV64 base + Zifencei + Zicbom + Zicboz + Zicond + Zihintntl + "
            "Zicbop + Zihintpause + Zimop + documented Zicsr/MRET/SRET/WFI subset"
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
        choices=("payload", "kernel", "kernel-opensbi", "bootloader", "bringup", "hello"),
    )
    ap.add_argument(
        "--isa",
        default="rv64i",
        choices=("rv64i", "rv64im", "rv64imac_zbb", "rv64imac_zba_zbb_zbs"),
    )
    ap.add_argument(
        "--privilege",
        default=None,
        choices=("m", "s", "any"),
        help="Privilege audit mode ('s' rejects M-mode CSRs/mret; default 's' for kernel).",
    )
    args = ap.parse_args(argv)
    platform = json.loads(args.platform_json.read_text())
    try:
        report = audit_elf(
            args.elf,
            platform,
            args.bin,
            kind=args.kind,
            isa=args.isa,
            privilege=args.privilege,
        )
    except (OSError, ValueError) as exc:
        print(f"{args.elf}: ISA audit FAILED:\n{exc}", file=sys.stderr)
        return 1
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
