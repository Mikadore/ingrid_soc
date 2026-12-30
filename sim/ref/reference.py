"""Independent encoding and control reference for the Spade RV64 decoder.

Two oracles live here, both independent of ``src/decode.spade``:

1. ``SUPPORTED``/``UNSUPPORTED`` -- the machine-readable encodings parsed
   from the vendored, pinned ``riscv-opcodes`` excerpt
   (``sim/ref/riscv_opcodes/``; provenance and license in
   ``sim/ref/README.md``).  The Cocotb bench builds every test instruction
   from this data, so a mis-encoded test instruction or a decoder
   recognition gap is a reference disagreement, not an implementation
   restatement.

2. ``EXPECTED_CONTROL`` -- the Ingrid-specific control signals each
   instruction must decode to, written from the ISA semantics plus the
   decoder's documented struct contract (``src/decode.spade``:
   encoded-operand flags, CSR zimm placement, format-level x0 handling),
   *not* from the decoder's implementation structure.

The vendored reference uses the pinned ``a97ddb2`` field-assignment format:
``<mnemonic> <operands...> MSB..LSB=<value> ...``; operand bit ranges come
from the vendored ``arg_lut.csv``.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

REF_DIR = Path(__file__).resolve().parent
OPCODES_DIR = REF_DIR / "riscv_opcodes"

# --- vendored data (offline; see sim/ref/README.md for the pinned revision) --


def _parse_arg_lut() -> dict[str, tuple[int, int]]:
    """Operand name -> (msb, lsb), from the vendored arg_lut.csv."""
    out: dict[str, tuple[int, int]] = {}
    with (OPCODES_DIR / "arg_lut.csv").open() as fh:
        for row in csv.reader(fh):
            if len(row) != 3:
                continue
            out[row[0].strip('"')] = (int(row[1]), int(row[2]))
    return out


ARG_LUT = _parse_arg_lut()


@dataclass(frozen=True)
class Instruction:
    """One instruction encoding from the vendored reference."""

    name: str
    #: named operands, e.g. ("rd", "rs1", "imm12")
    operands: tuple[str, ...]
    #: fixed (msb, lsb, value) fields, opcode fields included
    fields: tuple[tuple[int, int, int], ...]
    #: which vendored extension file it came from
    source: str

    @property
    def opcode(self) -> int:
        """The instruction's 7-bit opcode, assembled from the fixed fields."""
        raw = 0
        for msb, lsb, value in self.fields:
            raw |= value << lsb
        return raw & 0x7F

    def encoding(self, operand_values: dict[str, int]) -> int:
        """Assemble a concrete 32-bit instruction word.

        Fixed fields come from the reference; operands are placed at their
        ``arg_lut`` ranges.  The caller supplies exactly the packed values
        the format needs (the bench builds those per format).
        """
        raw = 0
        for msb, lsb, value in self.fields:
            raw |= value << lsb
        for name in self.operands:
            msb, lsb = ARG_LUT[name]
            raw |= (operand_values[name] & ((1 << (msb - lsb + 1)) - 1)) << lsb
        return raw & 0xFFFFFFFF


def _parse_extension(stem: str) -> dict[str, Instruction]:
    """Parse one vendored extension file (non-pseudo instructions only)."""
    out: dict[str, Instruction] = {}
    for line in (OPCODES_DIR / stem).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("$pseudo_op"):
            continue
        tokens = line.split()
        name, rest = tokens[0], tokens[1:]
        operands: list[str] = []
        fields: list[tuple[int, int, int]] = []
        for token in rest:
            if ".." in token and "=" in token:
                range_part, value = token.split("=", 1)
                msb, lsb = (int(part) for part in range_part.split(".."))
                fields.append((msb, lsb, int(value, 0)))
            else:
                assert token in ARG_LUT, f"unknown operand {token!r} in {stem}: {line}"
                operands.append(token)
        out[name] = Instruction(name, tuple(operands), tuple(fields), stem)
    return out


_RV_I = _parse_extension("rv_i")
_RV64_I = _parse_extension("rv64_i")
_RV_ZICSR = _parse_extension("rv_zicsr")
_RV_SYSTEM = _parse_extension("rv_system")
_RV_M = _parse_extension("rv_m")
_RV64_M = _parse_extension("rv64_m")
_RV_ZIFENCEI = _parse_extension("rv_zifencei")

#: The decoder's implemented set: RV64I base (rv_i + rv64_i), RV64M
#: (rv_m + rv64_m), the six Zicsr instructions, MRET, and WFI
#: (docs/19 section 5, docs/27-rv64-m-extension.md).
SUPPORTED: dict[str, Instruction] = {
    **_RV_I, **_RV64_I, **_RV_M, **_RV64_M, **_RV_ZICSR,
    "mret": _RV_SYSTEM["mret"], "wfi": _RV_SYSTEM["wfi"],
}

#: Reference-backed instructions the decoder deliberately does not support
#: (project policy: whitelist decode; these are ISA-valid but unimplemented).
UNSUPPORTED: dict[str, Instruction] = {"fence.i": _RV_ZIFENCEI["fence.i"]}

# --- Ingrid control-signal encodings ---------------------------------------
#
# Variant indices follow declaration order in src/common.spade and
# src/decode.spade; the generated HDL ports carry exactly these indices
# (checked against the emitted module after `swim build`; a reorder fails
# the bench loudly).  InstructionKind variant 0 ("InstructionKind") is
# declared but never produced by the decoder.

KIND = {
    "dead": 0,
    "Illegal": 1,
    "Alu": 2,
    "Load": 3,
    "Store": 4,
    "Branch": 5,
    "Jump": 6,
    "JumpRegister": 7,
    "Fence": 8,
    "System": 9,
    "Multiply": 10,
    "Divide": 11,
}

ALU_OP = {
    "ADD": 0, "SUB": 1, "SLL": 2, "SLT": 3, "SLTU": 4, "XOR": 5, "SRL": 6,
    "SRA": 7, "OR": 8, "AND": 9, "ADDW": 10, "SUBW": 11, "SLLW": 12,
    "SRLW": 13, "SRAW": 14,
}

MUL_OP = {
    "None": 0, "MUL": 1, "MULH": 2, "MULHU": 3, "MULHSU": 4, "MULW": 5,
}
DIV_OP = {
    "None": 0, "DIV": 1, "DIVU": 2, "REM": 3, "REMU": 4,
    "DIVW": 5, "DIVUW": 6, "REMW": 7, "REMUW": 8,
}

ALU_A = {"RS1": 0, "PC": 1}
ALU_B = {"RS2": 0, "IMM": 1}

MEMORY_OP = {
    "None": 0, "LB": 1, "LBU": 2, "LH": 3, "LHU": 4, "LW": 5, "LWU": 6,
    "LD": 7, "SB": 8, "SH": 9, "SW": 10, "SD": 11,
}

BRANCH_OP = {
    "None": 0, "Equal": 1, "NotEqual": 2, "LessThanSigned": 3,
    "GreaterOrEqualSigned": 4, "LessThanUnsigned": 5,
    "GreaterOrEqualUnsigned": 6,
}

SYSTEM_OP = {
    "None": 0, "Ecall": 1, "Ebreak": 2, "Mret": 3, "CsrReadWrite": 4,
    "CsrReadSet": 5, "CsrReadClear": 6, "CsrReadWriteImmediate": 7,
    "CsrReadSetImmediate": 8, "CsrReadClearImmediate": 9, "Wfi": 10,
}

# --- immediate formats (per the unprivileged spec) --------------------------
#
# The scatter layouts below are the standard RISC-V immediate encodings
# (Unprivileged spec, "Immediate Encoding Variants" figures); the vendored
# reference data only decides *which* format an instruction uses, via its
# operand names.  Immediate values are always carried in bit 0 (or 64) of
# the returned value as a plain two's-complement integer.

MASK64 = (1 << 64) - 1


def _sext(value: int, width: int) -> int:
    value &= (1 << width) - 1
    if value & (1 << (width - 1)):
        value -= 1 << width
    return value & MASK64


def i_immediate(semantic: dict) -> int:
    """I-type: 12-bit signed immediate, sign-extended to 64 bits."""
    return _sext(semantic["imm"], 12)


def s_immediate(semantic: dict) -> int:
    """S-type: 12-bit signed immediate, sign-extended to 64 bits."""
    return _sext(semantic["imm"], 12)


def b_immediate(semantic: dict) -> int:
    """B-type: 13-bit signed offset (bit 0 always 0), sign-extended."""
    offset = semantic["imm"]
    assert offset % 2 == 0, "B-type offsets are even (bit 0 is not encoded)"
    return _sext(offset, 13)


def u_immediate(semantic: dict) -> int:
    """U-type: imm20 in bits 31..12, low 12 bits zero; 32-bit sign-extended."""
    return _sext((semantic["imm20"] & 0xFFFFF) << 12, 32)


def j_immediate(semantic: dict) -> int:
    """J-type: 21-bit signed offset (bit 0 always 0), sign-extended."""
    offset = semantic["imm"]
    assert offset % 2 == 0, "J-type offsets are even (bit 0 is not encoded)"
    return _sext(offset, 21)


def shamt6(semantic: dict) -> int:
    """RV64 OP-IMM shift amount: 6 bits, zero-extended."""
    value = semantic["imm"]
    assert 0 <= value < 64
    return value


def shamt5(semantic: dict) -> int:
    """OP-IMM-32 shift amount: 5 bits, zero-extended."""
    value = semantic["imm"]
    assert 0 <= value < 32
    return value


def zimm(semantic: dict) -> int:
    """CSR immediate form: the 5-bit zimm, zero-extended (struct comment)."""
    value = semantic["zimm"]
    assert 0 <= value < 32
    return value


def zero_immediate(semantic: dict) -> int:
    """Instructions without an encoded immediate produce 0 (struct contract)."""
    return 0


# --- operand encoders (scatter layouts per the spec figures) ----------------


def encode_i(imm: int) -> dict[str, int]:
    return {"imm12": imm & 0xFFF}


def encode_s(imm: int) -> dict[str, int]:
    imm &= 0xFFF
    return {"imm12hi": imm >> 5, "imm12lo": imm & 0x1F}


def encode_b(offset: int) -> dict[str, int]:
    imm = _sext(offset, 13)
    # The B-immediate is scattered across the word: bit 31 = imm[12];
    # bits 30..25 = imm[10:5]; bits 11..8 = imm[4:1]; bit 7 = imm[11];
    # imm[0] = 0 is not encoded.  arg_lut names two little-endian fields:
    #   bimm12hi (instr[31:25]) = imm[10:5] | imm[12] << 6
    #   bimm12lo (instr[11:7])  = imm[4:1]  << 1 | imm[11]
    return {
        "bimm12hi": ((imm >> 5) & 0x3F) | ((imm >> 12) & 0x1) << 6,
        "bimm12lo": (((imm >> 1) & 0xF) << 1) | ((imm >> 11) & 0x1),
    }


def encode_u(imm20: int) -> dict[str, int]:
    return {"imm20": imm20 & 0xFFFFF}


def encode_j(offset: int) -> dict[str, int]:
    imm = _sext(offset, 21)
    # bit 31 = imm[20]; bits 30..21 = imm[10:1]; bit 20 = imm[11];
    # bits 19..12 = imm[19:12]; imm[0] = 0 is not encoded.  jimm20 is the
    # scattered 20-bit value occupying bits 31..12.
    value = 0
    value |= ((imm >> 20) & 0x1) << 31
    value |= ((imm >> 1) & 0x3FF) << 21
    value |= ((imm >> 11) & 0x1) << 20
    value |= ((imm >> 12) & 0xFF) << 12
    return {"jimm20": (value >> 12) & 0xFFFFF}


def encode_csr(csr_address: int) -> dict[str, int]:
    assert 0 <= csr_address < 0x1000
    return {"csr": csr_address & 0xFFF}


def encode_shamtd(shamt: int) -> dict[str, int]:
    assert 0 <= shamt < 64
    return {"shamtd": shamt & 0x3F}


def encode_shamtw(shamt: int) -> dict[str, int]:
    assert 0 <= shamt < 32
    return {"shamtw": shamt & 0x1F}


# --- expected control signals -----------------------------------------------


@dataclass(frozen=True)
class Expected:
    """The control signals one supported mnemonic must decode to.

    ``alu_op``/``alu_a``/``alu_b`` are asserted only where the ALU is the
    instruction's datapath (compute result/address/target); for Fence and
    System instructions they stay ``None`` (not asserted) because the
    decoder pins them to neutral values but its contract gives them no
    meaning there.  ``rs1``/``rs2``/``rd`` port values are checked by the
    bench where the reference defines them as operands (plus the decoder's
    documented LUI zeroing), not here.
    """

    kind: str
    uses_rs1: bool
    uses_rs2: bool
    writes_rd: bool
    #: immediate builder: takes the bench's semantic operand dict
    imm: object
    alu_op: str | None = None
    alu_a: str | None = None
    alu_b: str | None = None
    memory_op: str = "None"
    branch_op: str = "None"
    system_op: str = "None"
    mul_op: str = "None"
    div_op: str = "None"


def E(kind: str, *, u1: bool, u2: bool, wr: bool, imm: object,
      op: str | None = None, a: str | None = None, b: str | None = None,
      mem: str = "None", br: str = "None", sys: str = "None",
      mul: str = "None", div: str = "None") -> Expected:
    """Build an :class:`Expected` row (short keyword names for the table)."""
    return Expected(kind, u1, u2, wr, imm, op, a, b, mem, br, sys, mul, div)


# Class templates (format-level flags; merged with per-mnemonic specifics).
_RTYPE = dict(a="RS1", b="RS2", u1=True, u2=True, wr=True,
              imm=zero_immediate)
_ITYPE = dict(a="RS1", b="IMM", u1=True, u2=False, wr=True, imm=i_immediate)
_LOAD = dict(kind="Load", op="ADD", a="RS1", b="IMM", u1=True, u2=False,
             wr=True, imm=i_immediate)
_STORE = dict(kind="Store", op="ADD", a="RS1", b="IMM", u1=True, u2=True,
              wr=False, imm=s_immediate)
_BRANCH = dict(kind="Branch", op="ADD", a="PC", b="IMM", u1=True, u2=True,
               wr=False, imm=b_immediate)

#: mnemonic -> the control signals the decoder contract requires
EXPECTED_CONTROL: dict[str, Expected] = {
    # OP (register-register)
    "add":   E("Alu", **_RTYPE, op="ADD"),
    "sub":   E("Alu", **_RTYPE, op="SUB"),
    "sll":   E("Alu", **_RTYPE, op="SLL"),
    "slt":   E("Alu", **_RTYPE, op="SLT"),
    "sltu":  E("Alu", **_RTYPE, op="SLTU"),
    "xor":   E("Alu", **_RTYPE, op="XOR"),
    "srl":   E("Alu", **_RTYPE, op="SRL"),
    "sra":   E("Alu", **_RTYPE, op="SRA"),
    "or":    E("Alu", **_RTYPE, op="OR"),
    "and":   E("Alu", **_RTYPE, op="AND"),
    # RV64 M-extension (OP with funct7=0000001).
    "mul":   E("Multiply", **_RTYPE, mul="MUL"),
    "mulh":  E("Multiply", **_RTYPE, mul="MULH"),
    "mulhsu": E("Multiply", **_RTYPE, mul="MULHSU"),
    "mulhu": E("Multiply", **_RTYPE, mul="MULHU"),
    "div":   E("Divide", **_RTYPE, div="DIV"),
    "divu":  E("Divide", **_RTYPE, div="DIVU"),
    "rem":   E("Divide", **_RTYPE, div="REM"),
    "remu":  E("Divide", **_RTYPE, div="REMU"),
    # OP-32 (RV64 word operations)
    "addw":  E("Alu", **_RTYPE, op="ADDW"),
    "subw":  E("Alu", **_RTYPE, op="SUBW"),
    "sllw":  E("Alu", **_RTYPE, op="SLLW"),
    "srlw":  E("Alu", **_RTYPE, op="SRLW"),
    "sraw":  E("Alu", **_RTYPE, op="SRAW"),
    # RV64M word operations (OP-32 with funct7=0000001).
    "mulw":  E("Multiply", **_RTYPE, mul="MULW"),
    "divw":  E("Divide", **_RTYPE, div="DIVW"),
    "divuw": E("Divide", **_RTYPE, div="DIVUW"),
    "remw":  E("Divide", **_RTYPE, div="REMW"),
    "remuw": E("Divide", **_RTYPE, div="REMUW"),
    # OP-IMM
    "addi":  E("Alu", **_ITYPE, op="ADD"),
    "slti":  E("Alu", **_ITYPE, op="SLT"),
    "sltiu": E("Alu", **_ITYPE, op="SLTU"),
    "xori":  E("Alu", **_ITYPE, op="XOR"),
    "ori":   E("Alu", **_ITYPE, op="OR"),
    "andi":  E("Alu", **_ITYPE, op="AND"),
    "slli":  E("Alu", op="SLL", a="RS1", b="IMM", u1=True, u2=False, wr=True,
              imm=shamt6),
    "srli":  E("Alu", op="SRL", a="RS1", b="IMM", u1=True, u2=False, wr=True,
              imm=shamt6),
    "srai":  E("Alu", op="SRA", a="RS1", b="IMM", u1=True, u2=False, wr=True,
              imm=shamt6),
    # OP-IMM-32 (RV64 word operations)
    "addiw": E("Alu", **_ITYPE, op="ADDW"),
    "slliw": E("Alu", op="SLLW", a="RS1", b="IMM", u1=True, u2=False,
              wr=True, imm=shamt5),
    "srliw": E("Alu", op="SRLW", a="RS1", b="IMM", u1=True, u2=False,
              wr=True, imm=shamt5),
    "sraiw": E("Alu", op="SRAW", a="RS1", b="IMM", u1=True, u2=False,
              wr=True, imm=shamt5),
    # loads
    "lb":    E(**_LOAD, mem="LB"),
    "lh":    E(**_LOAD, mem="LH"),
    "lw":    E(**_LOAD, mem="LW"),
    "ld":    E(**_LOAD, mem="LD"),
    "lbu":   E(**_LOAD, mem="LBU"),
    "lhu":   E(**_LOAD, mem="LHU"),
    "lwu":   E(**_LOAD, mem="LWU"),
    # stores
    "sb":    E(**_STORE, mem="SB"),
    "sh":    E(**_STORE, mem="SH"),
    "sw":    E(**_STORE, mem="SW"),
    "sd":    E(**_STORE, mem="SD"),
    # branches
    "beq":   E(**_BRANCH, br="Equal"),
    "bne":   E(**_BRANCH, br="NotEqual"),
    "blt":   E(**_BRANCH, br="LessThanSigned"),
    "bge":   E(**_BRANCH, br="GreaterOrEqualSigned"),
    "bltu":  E(**_BRANCH, br="LessThanUnsigned"),
    "bgeu":  E(**_BRANCH, br="GreaterOrEqualUnsigned"),
    # jumps
    "jal":   E("Jump", op="ADD", a="PC", b="IMM", u1=False, u2=False, wr=True,
               imm=j_immediate),
    "jalr":  E("JumpRegister", op="ADD", a="RS1", b="IMM", u1=True, u2=False,
               wr=True, imm=i_immediate),
    # upper immediates (the ALU computes rd = a + imm; LUI's rs1 is zeroed)
    "lui":   E("Alu", op="ADD", a="RS1", b="IMM", u1=False, u2=False, wr=True,
               imm=u_immediate),
    "auipc": E("Alu", op="ADD", a="PC", b="IMM", u1=False, u2=False, wr=True,
               imm=u_immediate),
    # fence (ALU signals are neutral; not asserted)
    "fence": E("Fence", u1=False, u2=False, wr=False, imm=zero_immediate),
    # system without CSR operands
    "ecall":  E("System", u1=False, u2=False, wr=False, imm=zero_immediate,
                sys="Ecall"),
    "ebreak": E("System", u1=False, u2=False, wr=False, imm=zero_immediate,
                sys="Ebreak"),
    "mret":   E("System", u1=False, u2=False, wr=False, imm=zero_immediate,
                sys="Mret"),
    # WFI (docs/19 section 5): no operands, no rd write; the core waits and
    # wakes on a locally enabled pending interrupt.
    "wfi":    E("System", u1=False, u2=False, wr=False, imm=zero_immediate,
                sys="Wfi"),
    # CSR register forms: the flags describe the encoding (an rs1 operand is
    # present and a destination is written even when the field is x0); the
    # struct comment's x0 read/write suppression happens downstream.
    "csrrw":  E("System", u1=True, u2=False, wr=True, imm=zero_immediate,
                sys="CsrReadWrite"),
    "csrrs":  E("System", u1=True, u2=False, wr=True, imm=zero_immediate,
                sys="CsrReadSet"),
    "csrrc":  E("System", u1=True, u2=False, wr=True, imm=zero_immediate,
                sys="CsrReadClear"),
    # CSR immediate forms: zimm is zero-extended into `immediate`, no rs1.
    "csrrwi": E("System", u1=False, u2=False, wr=True, imm=zimm,
                sys="CsrReadWriteImmediate"),
    "csrrsi": E("System", u1=False, u2=False, wr=True, imm=zimm,
                sys="CsrReadSetImmediate"),
    "csrrci": E("System", u1=False, u2=False, wr=True, imm=zimm,
                sys="CsrReadClearImmediate"),
}


# --- M-mode trap/CSR contract reference (docs/18) ---------------------------
#
# This is an independent Python model of the CSR/exception semantics in
# docs/18-m-mode-trap-mvp.md §3.1/§5/§6/§7/§8. It is written from the contract
# tables, not from the Spade implementation, and is used to generate expected
# state for the standalone CSR DUT and whole-core trap/interrupt benches.

CSR_MSTATUS = 0x300
CSR_MIE = 0x304
CSR_MTVEC = 0x305
CSR_MSCRATCH = 0x340
CSR_MEPC = 0x341
CSR_MCAUSE = 0x342
CSR_MTVAL = 0x343
CSR_MIP = 0x344
CSR_PMPCFG0 = 0x3A0
CSR_PMPADDR0 = 0x3B0
CSR_PMPADDR1 = 0x3B1
CSR_PMPADDR2 = 0x3B2
CSR_PMPADDR3 = 0x3B3
CSR_PMPADDR4 = 0x3B4
CSR_PMPADDR5 = 0x3B5
CSR_PMPADDR6 = 0x3B6
CSR_PMPADDR7 = 0x3B7

CSR_NAMES = {
    CSR_MSTATUS: "mstatus",
    CSR_MIE: "mie",
    CSR_MTVEC: "mtvec",
    CSR_MSCRATCH: "mscratch",
    CSR_MEPC: "mepc",
    CSR_MCAUSE: "mcause",
    CSR_MTVAL: "mtval",
    CSR_MIP: "mip",
    CSR_PMPCFG0: "pmpcfg0",
    CSR_PMPADDR0: "pmpaddr0",
    CSR_PMPADDR1: "pmpaddr1",
    CSR_PMPADDR2: "pmpaddr2",
    CSR_PMPADDR3: "pmpaddr3",
    CSR_PMPADDR4: "pmpaddr4",
    CSR_PMPADDR5: "pmpaddr5",
    CSR_PMPADDR6: "pmpaddr6",
    CSR_PMPADDR7: "pmpaddr7",
}
PMP_CSRS = tuple(CSR_PMPADDR0 + i for i in range(8))
PMP_CSR_ADDRESSES = (CSR_PMPCFG0,) + PMP_CSRS
CSR_ADDRESSES = {name: addr for addr, name in CSR_NAMES.items()}

CSR_RESETS = {
    CSR_MSTATUS: 0x0000000000001800,
    CSR_MIE: 0,
    CSR_MTVEC: 0,
    CSR_MSCRATCH: 0,
    CSR_MEPC: 0,
    CSR_MCAUSE: 0,
    CSR_MTVAL: 0,
    CSR_MIP: 0,
    CSR_PMPCFG0: 0,
    CSR_PMPADDR0: 0,
    CSR_PMPADDR1: 0,
    CSR_PMPADDR2: 0,
    CSR_PMPADDR3: 0,
    CSR_PMPADDR4: 0,
    CSR_PMPADDR5: 0,
    CSR_PMPADDR6: 0,
    CSR_PMPADDR7: 0,
}

MSTATUS_MPP_FIXED = 0x1800  # legacy alias: MPP = M (3)
MSTATUS_MPP_M = 3
MSTATUS_MPP_U = 0
MSTATUS_MPP_MASK = 0x1800
MSTATUS_MIE_BIT = 1 << 3
MSTATUS_MPIE_BIT = 1 << 7
MIE_MASK = 0x888
PRV_U = 0
PRV_M = 3

MIE_MSIE = 1 << 3
MIE_MTIE = 1 << 7
MIE_MEIE = 1 << 11

CAUSE_INSN_MISALIGNED = 0
CAUSE_INSN_ACCESS = 1
CAUSE_ILLEGAL = 2
CAUSE_BREAKPOINT = 3
CAUSE_LOAD_MISALIGNED = 4
CAUSE_LOAD_ACCESS = 5
CAUSE_STORE_MISALIGNED = 6
CAUSE_STORE_ACCESS = 7
CAUSE_ECALL_U = 8
CAUSE_ECALL = 11

IRQ_CODE_SOFTWARE = 3
IRQ_CODE_TIMER = 7
IRQ_CODE_EXTERNAL = 11
IRQ_CAUSE_BIT = 1 << 63

SYSTEM_OP_CSR = (4, 5, 6, 7, 8, 9)
CSRRW = 4
CSRRS = 5
CSRRC = 6
CSRRWI = 7
CSRRSI = 8
CSRRCI = 9


def csr_mstatus_read(mie: bool, mpie: bool, mpp: int = MSTATUS_MPP_M) -> int:
    return (mpp << 11) | (MSTATUS_MPIE_BIT if mpie else 0) | (
        MSTATUS_MIE_BIT if mie else 0
    )


def csr_mstatus_mpp_warl(value: int) -> int:
    """MPP WARL: M (3) is kept; U (0) and illegal 1/2 normalize to U (0)."""
    return MSTATUS_MPP_M if (value & MSTATUS_MPP_MASK) == MSTATUS_MPP_MASK else MSTATUS_MPP_U


def csr_mtvec_warl(value: int) -> int:
    value &= MASK64
    base = value & ~3
    mode = 1 if (value & 3) == 1 else 0
    return base | mode


def csr_mepc_warl(value: int) -> int:
    return value & ~3 & MASK64


def csr_mie_warl(value: int) -> int:
    return value & MIE_MASK


def csr_mip_read(irq_software: bool, irq_timer: bool, irq_external: bool) -> int:
    value = 0
    if irq_software:
        value |= MIE_MSIE
    if irq_timer:
        value |= MIE_MTIE
    if irq_external:
        value |= MIE_MEIE
    return value


def csr_interrupt_cause(mie: int, mip: int) -> int:
    pending = mie & mip
    if pending & MIE_MEIE:
        return IRQ_CAUSE_BIT | IRQ_CODE_EXTERNAL
    if pending & MIE_MSIE:
        return IRQ_CAUSE_BIT | IRQ_CODE_SOFTWARE
    if pending & MIE_MTIE:
        return IRQ_CAUSE_BIT | IRQ_CODE_TIMER
    return 0


def csr_interrupt_pending(
    mstatus: int, mie: int, mip: int, privilege: int = PRV_M
) -> bool:
    global_enable = privilege != PRV_M or bool(mstatus & MSTATUS_MIE_BIT)
    return bool(global_enable and (mie & mip))


def csr_trap_target(mtvec: int, cause: int) -> int:
    base = mtvec & ~3 & MASK64
    mode = mtvec & 3
    if mode == 1 and (cause & IRQ_CAUSE_BIT):
        code = cause & ~IRQ_CAUSE_BIT & MASK64
        return (base + 4 * code) & MASK64
    return base


# --- PMP CSR WARL/lock and matcher reference --------------------------------

PMP_L_BIT = 0x80
PMP_A_SHIFT = 3
PMP_X_BIT = 0x04
PMP_W_BIT = 0x02
PMP_R_BIT = 0x01
PMP_ADDR_MASK = 0x3FFFFFFF
PMP_CFG_MASK = 0x9F


def pmp_cfg_warl_byte(raw: int) -> int:
    masked = raw & PMP_CFG_MASK
    if (masked & PMP_R_BIT) == 0:
        masked &= ~PMP_W_BIT
    return masked


def pmp_cfg_locked(byte: int) -> bool:
    return bool(byte & PMP_L_BIT)


def pmp_cfg_mode(byte: int) -> int:
    return (byte >> PMP_A_SHIFT) & 0x3


def pmp_cfg_byte(cfg0: int, index: int) -> int:
    return (cfg0 >> (8 * index)) & 0xFF


def pmp_cfg_apply_write(cfg0: int, value: int) -> int:
    out = 0
    for i in range(8):
        old = pmp_cfg_byte(cfg0, i)
        new = old if pmp_cfg_locked(old) else pmp_cfg_warl_byte(
            (value >> (8 * i)) & 0xFF
        )
        out |= new << (8 * i)
    return out & MASK64


def pmp_addr_locked(cfg0: int, index: int) -> bool:
    own = pmp_cfg_byte(cfg0, index)
    if pmp_cfg_locked(own):
        return True
    if index < 7:
        nxt = pmp_cfg_byte(cfg0, index + 1)
        if pmp_cfg_locked(nxt) and pmp_cfg_mode(nxt) == 1:
            return True
    return False


def pmp_addr_apply_write(cfg0: int, index: int, old: int, value: int) -> int:
    if pmp_addr_locked(cfg0, index):
        return old
    return value & PMP_ADDR_MASK


def pmp_entry_match(cfg: int, addr: int, entry_addr: int, prev_addr: int) -> bool:
    mode = pmp_cfg_mode(cfg)
    if mode == 0:
        return False
    if mode == 1:
        lower = (prev_addr << 2) & MASK64
        upper = (entry_addr << 2) & MASK64
        return lower <= addr < upper
    if mode == 2:
        base = entry_addr << 2
        return base <= addr < base + 4
    # NAPOT: count trailing ones in pmpaddr (30-bit physical address field).
    a = entry_addr & PMP_ADDR_MASK
    k = 0
    while k < 30 and (a >> k) & 1:
        k += 1
    t = k + 1
    unit = addr >> 2
    return ((unit ^ a) >> t) == 0


def pmp_byte_allowed(
    cfg0: int,
    addresses: tuple[int, ...],
    addr: int,
    is_m_mode: bool,
    access: str,
) -> bool:
    prev = 0
    for i in range(8):
        cfg = pmp_cfg_byte(cfg0, i)
        entry_addr = addresses[i] & MASK64
        if pmp_entry_match(cfg, addr, entry_addr, prev):
            r = bool(cfg & PMP_R_BIT)
            w = bool(cfg & PMP_W_BIT) and r
            x = bool(cfg & PMP_X_BIT)
            perm = {"fetch": x, "load": r, "store": w}[access]
            if is_m_mode and not pmp_cfg_locked(cfg):
                return True
            return perm
        prev = entry_addr
    return is_m_mode


def pmp_access_allowed(
    cfg0: int,
    addresses: tuple[int, ...],
    addr: int,
    size: int,
    is_m_mode: bool,
    access: str,
) -> bool:
    if size <= 0 or size > 8:
        return False
    return all(
        pmp_byte_allowed(cfg0, addresses, addr + offset, is_m_mode, access)
        for offset in range(size)
    )


class MachineCsrModel:
    """Contract-derived M-mode CSR/trap state model (docs/18)."""

    def __init__(self) -> None:
        self.irq_software = False
        self.irq_timer = False
        self.irq_external = False
        self.reset()

    def reset(self) -> None:
        self._mie_enabled = False
        self._mpie = False
        self._mpp = MSTATUS_MPP_M
        self.privilege = PRV_M
        self.mie = 0
        self.mtvec = 0
        self.mscratch = 0
        self.mepc = 0
        self.mcause = 0
        self.mtval = 0
        self.pmpcfg0 = 0
        self.pmpaddrs = [0] * 8

    # -- live views ---------------------------------------------------------

    @property
    def mstatus(self) -> int:
        return csr_mstatus_read(self._mie_enabled, self._mpie, self._mpp)

    @property
    def is_user_mode(self) -> bool:
        return self.privilege != PRV_M

    @property
    def mip(self) -> int:
        return csr_mip_read(self.irq_software, self.irq_timer, self.irq_external)

    @property
    def interrupt_pending(self) -> bool:
        return csr_interrupt_pending(
            self.mstatus, self.mie, self.mip, self.privilege
        )

    @property
    def interrupt_cause(self) -> int:
        return csr_interrupt_cause(self.mie, self.mip)

    @property
    def mret_target(self) -> int:
        return self.mepc

    def trap_target(self, cause: int) -> int:
        return csr_trap_target(self.mtvec, cause)

    def read_csr(self, address: int) -> tuple[int, bool]:
        if address == CSR_MSTATUS:
            return self.mstatus, False
        if address == CSR_MIE:
            return self.mie, False
        if address == CSR_MTVEC:
            return self.mtvec, False
        if address == CSR_MSCRATCH:
            return self.mscratch, False
        if address == CSR_MEPC:
            return self.mepc, False
        if address == CSR_MCAUSE:
            return self.mcause, False
        if address == CSR_MTVAL:
            return self.mtval, False
        if address == CSR_MIP:
            return self.mip, False
        if address == CSR_PMPCFG0:
            return self.pmpcfg0, False
        if CSR_PMPADDR0 <= address <= CSR_PMPADDR7:
            return self.pmpaddrs[address - CSR_PMPADDR0], False
        return 0, True

    # -- CSR operations -----------------------------------------------------

    @staticmethod
    def _source(op: int, source: int, source_field: int) -> int:
        if op in (CSRRWI, CSRRSI, CSRRCI):
            return source_field & 0x1F
        return source & MASK64

    def csr_query(
        self, op: int, address: int, rd: int, source: int, source_field: int
    ) -> tuple[int, bool]:
        """Return (csr_read_value, csr_illegal) for a csr_check query."""
        if op not in SYSTEM_OP_CSR or address not in CSR_NAMES:
            return 0, True
        if self.privilege != PRV_M and ((address >> 8) & 0x3) == 0x3:
            return 0, True
        old, illegal = self.read_csr(address)
        assert not illegal
        if op in (CSRRW, CSRRWI) and rd == 0:
            return 0, False
        return old, False

    def csr_commit(
        self, op: int, address: int, rd: int, source: int, source_field: int
    ) -> None:
        """Apply a legal CSR write on a rising edge."""
        if op not in SYSTEM_OP_CSR or address not in CSR_NAMES:
            return
        if self.privilege != PRV_M and ((address >> 8) & 0x3) == 0x3:
            return
        old, _ = self.read_csr(address)
        src = self._source(op, source, source_field)
        if op in (CSRRW, CSRRWI):
            new = src
        elif op in (CSRRS, CSRRSI):
            if source_field == 0:
                return
            new = (old | src) & MASK64
        else:
            if source_field == 0:
                return
            new = old & ~src & MASK64
        if address == CSR_MSTATUS:
            self._mie_enabled = bool(new & MSTATUS_MIE_BIT)
            self._mpie = bool(new & MSTATUS_MPIE_BIT)
            self._mpp = csr_mstatus_mpp_warl(new)
        elif address == CSR_MIE:
            self.mie = csr_mie_warl(new)
        elif address == CSR_MTVEC:
            self.mtvec = csr_mtvec_warl(new)
        elif address == CSR_MSCRATCH:
            self.mscratch = new
        elif address == CSR_MEPC:
            self.mepc = csr_mepc_warl(new)
        elif address == CSR_MCAUSE:
            self.mcause = new
        elif address == CSR_MTVAL:
            self.mtval = new
        elif address == CSR_MIP:
            pass
        elif address == CSR_PMPCFG0:
            self.pmpcfg0 = pmp_cfg_apply_write(self.pmpcfg0, new)
        elif CSR_PMPADDR0 <= address <= CSR_PMPADDR7:
            idx = address - CSR_PMPADDR0
            self.pmpaddrs[idx] = pmp_addr_apply_write(
                self.pmpcfg0, idx, self.pmpaddrs[idx], new
            )

    def trap(self, cause: int, pc: int, tval: int) -> None:
        old_mie = self._mie_enabled
        self._mpp = self.privilege
        self.privilege = PRV_M
        self._mie_enabled = False
        self._mpie = old_mie
        self.mepc = csr_mepc_warl(pc)
        self.mcause = cause & MASK64
        self.mtval = tval & MASK64

    def mret(self) -> None:
        old_mpie = self._mpie
        self.privilege = self._mpp if self._mpp == MSTATUS_MPP_M else PRV_U
        self._mpp = MSTATUS_MPP_U
        self._mie_enabled = old_mpie
        self._mpie = True
