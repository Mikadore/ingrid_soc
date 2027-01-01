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
#: (rv_m + rv64_m), the six Zicsr instructions, Zifencei (FENCE.I), MRET,
#: SRET, and WFI.
_SRET_INSN = Instruction(
    "sret",
    (),
    ((11, 7, 0), (19, 15, 0), (31, 20, 0x102), (14, 12, 0), (6, 2, 0x1C), (1, 0, 3)),
    "rv_s",
)
_SFENCE_VMA_INSN = Instruction(
    "sfence.vma",
    ("rs1", "rs2"),
    ((31, 25, 9), (14, 12, 0), (11, 7, 0), (6, 2, 0x1C), (1, 0, 3)),
    "rv_s",
)
_SINVAL_VMA_INSN = Instruction(
    "sinval.vma",
    ("rs1", "rs2"),
    ((31, 25, 11), (14, 12, 0), (11, 7, 0), (6, 2, 0x1C), (1, 0, 3)),
    "rv_svinval",
)

SUPPORTED: dict[str, Instruction] = {
    **_RV_I, **_RV64_I, **_RV_M, **_RV64_M, **_RV_ZICSR, **_RV_ZIFENCEI,
    "mret": _RV_SYSTEM["mret"], "sret": _SRET_INSN, "wfi": _RV_SYSTEM["wfi"],
    "sfence.vma": _SFENCE_VMA_INSN,
}

#: Reference-backed instructions the decoder deliberately does not support
#: (project policy: whitelist decode; these are ISA-valid but unimplemented).
UNSUPPORTED: dict[str, Instruction] = {
    "sinval.vma": _SINVAL_VMA_INSN,
}

# --- No-op hint extensions (Zihintntl, Zicbop, Zihintpause) -----------------
#
# All three extensions occupy standard RISC-V HINT encodings:
#   - Zihintntl: 32-bit ADD x0, x0, x2..x5 and 16-bit C.ADD x0, x2..x5 (Zca).
#   - Zicbop:    ORI x0, rs1, (offset[11:5] << 5) | {0, 1, 3} (32-byte aligned).
#   - Zihintpause: exact 32-bit FENCE W, 0 (`0x0100000F`), decoded by Ingrid as
#     a non-ordering ALU NOP (does not assert `order_req`).

ZIHINTNTL_32: dict[str, int] = {
    "ntl.p1":   0x00200033,  # add x0, x0, x2
    "ntl.pall": 0x00300033,  # add x0, x0, x3
    "ntl.s1":   0x00400033,  # add x0, x0, x4
    "ntl.all":  0x00500033,  # add x0, x0, x5
}

ZIHINTNTL_16: dict[str, int] = {
    "c.ntl.p1":   0x900A,  # c.add x0, x2
    "c.ntl.pall": 0x900E,  # c.add x0, x3
    "c.ntl.s1":   0x9012,  # c.add x0, x4
    "c.ntl.all":  0x9016,  # c.add x0, x5
}

ZICBOP_SUBOPS: dict[str, int] = {
    "prefetch.i": 0b00000,
    "prefetch.r": 0b00001,
    "prefetch.w": 0b00011,
}

ZIHINTPAUSE_ENCODING: int = 0x0100000F

PAUSE_INSN = Instruction(
    "pause",
    (),
    (
        (31, 28, 0),
        (27, 24, 1),
        (23, 20, 0),
        (19, 15, 0),
        (14, 12, 0),
        (11, 7, 0),
        (6, 2, 0x03),
        (1, 0, 3),
    ),
    "rv_zihintpause",
)


def encode_zicbop(mnemonic: str, rs1: int, offset: int = 0) -> int:
    """Encode a 32-bit Zicbop prefetch.{i,r,w} instruction (ORI x0, rs1, imm)."""
    if mnemonic not in ZICBOP_SUBOPS:
        raise ValueError(f"unknown Zicbop mnemonic {mnemonic!r}")
    if not (0 <= rs1 < 32):
        raise ValueError(f"rs1 out of range: {rs1}")
    if offset % 32 != 0 or not (-2048 <= offset <= 2016):
        raise ValueError(f"Zicbop offset must be 32-byte aligned in [-2048, 2016], got {offset}")
    imm12 = (offset & 0xFE0) | ZICBOP_SUBOPS[mnemonic]
    return (imm12 << 20) | (rs1 << 15) | (0b110 << 12) | 0b0010011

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
    "BitManip": 12,
    "Atomic": 13,
    "Cbo": 14,
    "FenceI": 15,
}

CBO_OP = {
    "None": 0,
    "Inval": 1,
    "Clean": 2,
    "Flush": 3,
    "Zero": 4,
}

BITMANIP_OP = {
    "None": 0, "ANDN": 1, "ORN": 2, "XNOR": 3,
    "CLZ": 4, "CLZW": 5, "CTZ": 6, "CTZW": 7, "CPOP": 8, "CPOPW": 9,
    "MAX": 10, "MAXU": 11, "MIN": 12, "MINU": 13,
    "SEXTB": 14, "SEXTH": 15, "ZEXTH": 16,
    "ROL": 17, "ROLW": 18, "ROR": 19, "RORW": 20, "RORI": 21, "RORIW": 22,
    "ORCB": 23, "REV8": 24,
    # RV64 Zba (8 ops)
    "ADDUW": 25, "SH1ADD": 26, "SH2ADD": 27, "SH3ADD": 28,
    "SH1ADDUW": 29, "SH2ADDUW": 30, "SH3ADDUW": 31, "SLLIUW": 32,
    # RV64 Zbs (8 ops)
    "BCLR": 33, "BCLRI": 34, "BEXT": 35, "BEXTI": 36,
    "BINV": 37, "BINVI": 38, "BSET": 39, "BSETI": 40,
}

ATOMIC_OP = {
    "None": 0,
    "LrW": 1, "LrD": 2, "ScW": 3, "ScD": 4,
    "AmoSwapW": 5, "AmoSwapD": 6, "AmoAddW": 7, "AmoAddD": 8,
    "AmoXorW": 9, "AmoXorD": 10, "AmoAndW": 11, "AmoAndD": 12,
    "AmoOrW": 13, "AmoOrD": 14, "AmoMinW": 15, "AmoMinD": 16,
    "AmoMaxW": 17, "AmoMaxD": 18, "AmoMinuW": 19, "AmoMinuD": 20,
    "AmoMaxuW": 21, "AmoMaxuD": 22,
}

ALU_OP = {
    "ADD": 0, "SUB": 1, "SLL": 2, "SLT": 3, "SLTU": 4, "XOR": 5, "SRL": 6,
    "SRA": 7, "OR": 8, "AND": 9, "ADDW": 10, "SUBW": 11, "SLLW": 12,
    "SRLW": 13, "SRAW": 14, "CZERO_EQZ": 15, "CZERO_NEZ": 16,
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
    "Sret": 11, "SfenceVma": 12,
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
    # fence & fence.i (ALU signals are neutral; not asserted)
    "fence":   E("Fence", u1=False, u2=False, wr=False, imm=zero_immediate),
    "fence.i": E("FenceI", u1=False, u2=False, wr=False, imm=zero_immediate),
    # Zihintpause pause (0x0100000F): decoded as a non-ordering ALU NOP
    # (0 + 0 -> x0, rd=0, writes_rd=False) so spinlocks do not assert order_req.
    "pause": E("Alu", op="ADD", a="RS1", b="IMM", u1=False, u2=False, wr=False,
               imm=zero_immediate),
    # system without CSR operands
    "ecall":  E("System", u1=False, u2=False, wr=False, imm=zero_immediate,
                sys="Ecall"),
    "ebreak": E("System", u1=False, u2=False, wr=False, imm=zero_immediate,
                sys="Ebreak"),
    "mret":   E("System", u1=False, u2=False, wr=False, imm=zero_immediate,
                sys="Mret"),
    "sret":   E("System", u1=False, u2=False, wr=False, imm=zero_immediate,
                sys="Sret"),
    # WFI (docs/19 section 5): no operands, no rd write; the core waits and
    # wakes on a locally enabled pending interrupt.
    "wfi":    E("System", u1=False, u2=False, wr=False, imm=zero_immediate,
                sys="Wfi"),
    # SFENCE.VMA (Sv39): rs1=vaddr, rs2=asid/global selector, rd=0.
    "sfence.vma": E("System", u1=True, u2=True, wr=False, imm=zero_immediate,
                    sys="SfenceVma"),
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


# --- Zimop / Zcmop encoding helpers (v1.0, verified against riscv-none-elf-as) -

ZIMOP_MOP_R_COUNT = 32
ZIMOP_MOP_RR_COUNT = 8
ZCMOP_INDICES = (1, 3, 5, 7, 9, 11, 13, 15)


def encode_mop_r(n: int, rd: int, rs1: int) -> int:
    """Assemble a 32-bit Zimop MOP.R.n (n in 0..31) instruction word."""
    assert 0 <= n < ZIMOP_MOP_R_COUNT
    imm12 = (
        0x81C
        | (((n >> 4) & 0x1) << 10)
        | (((n >> 2) & 0x3) << 6)
        | (n & 0x3)
    )
    return (
        (imm12 << 20)
        | ((rs1 & 0x1F) << 15)
        | (0b100 << 12)
        | ((rd & 0x1F) << 7)
        | 0x73
    )


def encode_mop_rr(n: int, rd: int, rs1: int, rs2: int) -> int:
    """Assemble a 32-bit Zimop MOP.RR.n (n in 0..7) instruction word."""
    assert 0 <= n < ZIMOP_MOP_RR_COUNT
    funct7 = 0x41 | (((n >> 2) & 0x1) << 5) | ((n & 0x3) << 1)
    return (
        (funct7 << 25)
        | ((rs2 & 0x1F) << 20)
        | ((rs1 & 0x1F) << 15)
        | (0b100 << 12)
        | ((rd & 0x1F) << 7)
        | 0x73
    )


def encode_c_mop(n: int) -> int:
    """Assemble a 16-bit Zcmop C.MOP.n (odd n in 1..15) halfword."""
    assert n in ZCMOP_INDICES
    return (0b011 << 13) | ((n & 0x1F) << 7) | 0b01


# --- M-mode trap/CSR contract reference (docs/18) ---------------------------
#
# This is an independent Python model of the CSR/exception semantics in
# docs/18-m-mode-trap-mvp.md §3.1/§5/§6/§7/§8. It is written from the contract
# tables, not from the Spade implementation, and is used to generate expected
# state for the standalone CSR DUT and whole-core trap/interrupt benches.

CSR_SSTATUS = 0x100
CSR_SIE = 0x104
CSR_STVEC = 0x105
CSR_SCOUNTEREN = 0x106
CSR_SENVCFG = 0x10A
CSR_SSCRATCH = 0x140
CSR_SEPC = 0x141
CSR_SCAUSE = 0x142
CSR_STVAL = 0x143
CSR_SIP = 0x144
CSR_STIMECMP = 0x14D
CSR_SATP = 0x180
CSR_MSTATUS = 0x300
CSR_MISA = 0x301
CSR_MEDELEG = 0x302
CSR_MIDELEG = 0x303
CSR_MIE = 0x304
CSR_MTVEC = 0x305
CSR_MCOUNTEREN = 0x306
CSR_MENVCFG = 0x30A
CSR_MCOUNTINHIBIT = 0x320
CSR_MHPMEVENT3 = 0x323
CSR_MHPMEVENT31 = 0x33F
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
CSR_MCYCLE = 0xB00
CSR_MINSTRET = 0xB02
CSR_MHPMCOUNTER3 = 0xB03
CSR_MHPMCOUNTER31 = 0xB1F
CSR_CYCLE = 0xC00
CSR_TIME = 0xC01
CSR_INSTRET = 0xC02
CSR_HPMCOUNTER3 = 0xC03
CSR_HPMCOUNTER31 = 0xC1F
CSR_MVENDORID = 0xF11
CSR_MARCHID = 0xF12
CSR_MIMPID = 0xF13
CSR_MHARTID = 0xF14
CSR_MCONFIGPTR = 0xF15

MVENDORID_VALUE = 0
MARCHID_VALUE = 0
MIMPID_VALUE = 0x0000_0000_0001_0000
MHARTID_VALUE = 0
MCONFIGPTR_VALUE = 0
# MXL=2 (RV64, bits [63:62]) | A (0) | C (2) | I (8) | M (12) | S (18) | U (20).
MISA_VALUE = (
    (2 << 62) | (1 << 0) | (1 << 2) | (1 << 8) | (1 << 12) | (1 << 18) | (1 << 20)
)
MCOUNTEREN_MASK = 0x7
SCOUNTEREN_MASK = 0x7
MCOUNTINHIBIT_MASK = 0x5

MSTATUS_XL_FIXED = 0x0000_000A_0000_0000  # SXL=2 [35:34] | UXL=2 [33:32]
SSTATUS_UXL_FIXED = 0x0000_0002_0000_0000  # UXL=2 [33:32]

CSR_NAMES = {
    CSR_SSTATUS: "sstatus",
    CSR_SIE: "sie",
    CSR_STVEC: "stvec",
    CSR_SCOUNTEREN: "scounteren",
    CSR_SENVCFG: "senvcfg",
    CSR_SSCRATCH: "sscratch",
    CSR_SEPC: "sepc",
    CSR_SCAUSE: "scause",
    CSR_STVAL: "stval",
    CSR_SIP: "sip",
    CSR_STIMECMP: "stimecmp",
    CSR_SATP: "satp",
    CSR_MSTATUS: "mstatus",
    CSR_MISA: "misa",
    CSR_MEDELEG: "medeleg",
    CSR_MIDELEG: "mideleg",
    CSR_MIE: "mie",
    CSR_MTVEC: "mtvec",
    CSR_MCOUNTEREN: "mcounteren",
    CSR_MENVCFG: "menvcfg",
    CSR_MCOUNTINHIBIT: "mcountinhibit",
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
    CSR_MCYCLE: "mcycle",
    CSR_MINSTRET: "minstret",
    CSR_CYCLE: "cycle",
    CSR_TIME: "time",
    CSR_INSTRET: "instret",
    CSR_MVENDORID: "mvendorid",
    CSR_MARCHID: "marchid",
    CSR_MIMPID: "mimpid",
    CSR_MHARTID: "mhartid",
    CSR_MCONFIGPTR: "mconfigptr",
    **{0x320 + i: f"mhpmevent{i}" for i in range(3, 32)},
    **{0xB00 + i: f"mhpmcounter{i}" for i in range(3, 32)},
    **{0xC00 + i: f"hpmcounter{i}" for i in range(3, 32)},
}
MHPMEVENT_CSRS = tuple(0x320 + i for i in range(3, 32))
MHPMCOUNTER_CSRS = tuple(0xB00 + i for i in range(3, 32))
HPMCOUNTER_CSRS = tuple(0xC00 + i for i in range(3, 32))
ZIHPM_CSRS = MHPMEVENT_CSRS + MHPMCOUNTER_CSRS + HPMCOUNTER_CSRS
PMP_CSRS = tuple(CSR_PMPADDR0 + i for i in range(8))
PMP_CSR_ADDRESSES = (CSR_PMPCFG0,) + PMP_CSRS
SUPERVISOR_CSRS = (
    CSR_SSTATUS,
    CSR_SIE,
    CSR_STVEC,
    CSR_SCOUNTEREN,
    CSR_SENVCFG,
    CSR_SSCRATCH,
    CSR_SEPC,
    CSR_SCAUSE,
    CSR_STVAL,
    CSR_SIP,
    CSR_STIMECMP,
    CSR_SATP,
)
ENVCFG_CSRS = (CSR_MENVCFG, CSR_SENVCFG)
ZICNTR_CSRS = (
    CSR_MCYCLE,
    CSR_MINSTRET,
    CSR_MCOUNTEREN,
    CSR_SCOUNTEREN,
    CSR_MCOUNTINHIBIT,
    CSR_CYCLE,
    CSR_TIME,
    CSR_INSTRET,
)
DELEG_CSRS = (CSR_MEDELEG, CSR_MIDELEG)
MACHINE_INFO_CSRS = (
    CSR_MVENDORID,
    CSR_MARCHID,
    CSR_MIMPID,
    CSR_MHARTID,
    CSR_MCONFIGPTR,
)
CSR_ADDRESSES = {name: addr for addr, name in CSR_NAMES.items()}

CSR_RESETS = {
    CSR_SSTATUS: SSTATUS_UXL_FIXED,
    CSR_SIE: 0,
    CSR_STVEC: 0,
    CSR_SCOUNTEREN: 0,
    CSR_SENVCFG: 0,
    CSR_SSCRATCH: 0,
    CSR_SEPC: 0,
    CSR_SCAUSE: 0,
    CSR_STVAL: 0,
    CSR_SIP: 0,
    CSR_STIMECMP: MASK64,
    CSR_SATP: 0,
    CSR_MSTATUS: MSTATUS_XL_FIXED | 0x0000000000001800,
    CSR_MISA: MISA_VALUE,
    CSR_MEDELEG: 0,
    CSR_MIDELEG: 0,
    CSR_MIE: 0,
    CSR_MTVEC: 0,
    CSR_MCOUNTEREN: 0,
    CSR_MENVCFG: 0,
    CSR_MCOUNTINHIBIT: 0,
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
    CSR_MCYCLE: 0,
    CSR_MINSTRET: 0,
    CSR_CYCLE: 0,
    CSR_TIME: 0,
    CSR_INSTRET: 0,
    CSR_MVENDORID: MVENDORID_VALUE,
    CSR_MARCHID: MARCHID_VALUE,
    CSR_MIMPID: MIMPID_VALUE,
    CSR_MHARTID: MHARTID_VALUE,
    CSR_MCONFIGPTR: MCONFIGPTR_VALUE,
    **{addr: 0 for addr in ZIHPM_CSRS},
}

MSTATUS_MPP_FIXED = MSTATUS_XL_FIXED | 0x1800  # reset mstatus: SXL=2, UXL=2, MPP=M
MSTATUS_MPP_M = 3
MSTATUS_MPP_S = 1
MSTATUS_MPP_U = 0
MSTATUS_MPP_MASK = 0x1800
MSTATUS_SIE_BIT = 1 << 1
MSTATUS_MIE_BIT = 1 << 3
MSTATUS_SPIE_BIT = 1 << 5
MSTATUS_MPIE_BIT = 1 << 7
MSTATUS_SPP_BIT = 1 << 8
MSTATUS_MPRV_BIT = 1 << 17
MSTATUS_SUM_BIT = 1 << 18
MSTATUS_MXR_BIT = 1 << 19
MSTATUS_TVM_BIT = 1 << 20
MSTATUS_TW_BIT = 1 << 21
MSTATUS_TSR_BIT = 1 << 22
SSTATUS_RW_MASK = (
    MSTATUS_MXR_BIT | MSTATUS_SUM_BIT | MSTATUS_SPP_BIT | MSTATUS_SPIE_BIT | MSTATUS_SIE_BIT
)  # 0x000C_0122
MSTATUS_RW_MASK = (
    MSTATUS_TSR_BIT | MSTATUS_TW_BIT | MSTATUS_TVM_BIT
    | MSTATUS_MXR_BIT | MSTATUS_SUM_BIT | MSTATUS_MPRV_BIT
    | MSTATUS_SPP_BIT | MSTATUS_MPIE_BIT | MSTATUS_SPIE_BIT | MSTATUS_MIE_BIT | MSTATUS_SIE_BIT
)  # 0x007E_01AA
MEDELEG_MASK = 0xB3FF
MIDELEG_MASK = 0x0222
MIE_MASK = 0x0AAA
SATP_MODE_BARE = 0
SATP_MODE_SV39 = 8
SATP_PPN_MASK = (1 << 44) - 1
SATP_WARL_MASK = (0xF << 60) | SATP_PPN_MASK
PRV_U = 0
PRV_S = 1
PRV_M = 3

MIE_SSIE = 1 << 1
MIE_MSIE = 1 << 3
MIE_STIE = 1 << 5
MIE_MTIE = 1 << 7
MIE_SEIE = 1 << 9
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
CAUSE_ECALL_S = 9
CAUSE_ECALL = 11
CAUSE_INSN_PAGE_FAULT = 12
CAUSE_LOAD_PAGE_FAULT = 13
CAUSE_STORE_PAGE_FAULT = 15

IRQ_CODE_S_SOFTWARE = 1
IRQ_CODE_SOFTWARE = 3
IRQ_CODE_S_TIMER = 5
IRQ_CODE_TIMER = 7
IRQ_CODE_S_EXTERNAL = 9
IRQ_CODE_EXTERNAL = 11
IRQ_CAUSE_BIT = 1 << 63

SYSTEM_OP_CSR = (4, 5, 6, 7, 8, 9)
CSRRW = 4
CSRRS = 5
CSRRC = 6
CSRRWI = 7
CSRRSI = 8
CSRRCI = 9


def csr_mstatus_read(
    mie: bool,
    mpie: bool,
    mpp: int = MSTATUS_MPP_M,
    *,
    sie: bool = False,
    spie: bool = False,
    spp: int = 0,
    mprv: bool = False,
    sum_bit: bool = False,
    mxr: bool = False,
    tvm: bool = False,
    tw: bool = False,
    tsr: bool = False,
) -> int:
    return (
        MSTATUS_XL_FIXED
        | (MSTATUS_TSR_BIT if tsr else 0)
        | (MSTATUS_TW_BIT if tw else 0)
        | (MSTATUS_TVM_BIT if tvm else 0)
        | (MSTATUS_MXR_BIT if mxr else 0)
        | (MSTATUS_SUM_BIT if sum_bit else 0)
        | (MSTATUS_MPRV_BIT if mprv else 0)
        | (mpp << 11)
        | (MSTATUS_SPP_BIT if spp else 0)
        | (MSTATUS_MPIE_BIT if mpie else 0)
        | (MSTATUS_SPIE_BIT if spie else 0)
        | (MSTATUS_MIE_BIT if mie else 0)
        | (MSTATUS_SIE_BIT if sie else 0)
    )


def csr_sstatus_read(
    sie: bool,
    spie: bool,
    spp: int,
    *,
    sum_bit: bool = False,
    mxr: bool = False,
) -> int:
    return (
        SSTATUS_UXL_FIXED
        | (MSTATUS_MXR_BIT if mxr else 0)
        | (MSTATUS_SUM_BIT if sum_bit else 0)
        | (MSTATUS_SPP_BIT if spp else 0)
        | (MSTATUS_SPIE_BIT if spie else 0)
        | (MSTATUS_SIE_BIT if sie else 0)
    )


def csr_satp_warl(old: int, value: int) -> int:
    mode = (value >> 60) & 0xF
    if mode in (SATP_MODE_BARE, SATP_MODE_SV39):
        return value & SATP_WARL_MASK
    return old


def csr_mstatus_mpp_warl(value: int) -> int:
    """MPP WARL: M (3), S (1), and U (0) are legal; reserved 2 normalizes to U (0)."""
    raw = value & MSTATUS_MPP_MASK
    if raw == 0x1800:
        return MSTATUS_MPP_M
    if raw == 0x0800:
        return MSTATUS_MPP_S
    return MSTATUS_MPP_U


def csr_mtvec_warl(value: int) -> int:
    value &= MASK64
    base = value & ~3
    mode = 1 if (value & 3) == 1 else 0
    return base | mode


def csr_mepc_warl(value: int) -> int:
    # IALIGN=16 (RV64C): mepc/sepc clear bit 0 only (& ~1).
    return value & ~1 & MASK64


def csr_mie_warl(value: int) -> int:
    return value & MIE_MASK


MENVCFG_PBMTE_BIT = 1 << 62
MENVCFG_STCE_BIT = 1 << 63


def csr_envcfg_warl(value: int) -> int:
    """Zicbom + Zicboz senvcfg WARL: CBIE[5:4] in {00,01,11} (10->00), CBCFE[6] RW, CBZE[7] RW, rest 0."""
    cbie = value & 0x30
    if cbie == 0x20:
        cbie = 0
    return cbie | (value & 0xC0)


def csr_menvcfg_warl(value: int) -> int:
    """Zicbom + Zicboz + Svpbmt + Sstc menvcfg WARL: [7:4] plus PBMTE[62] and STCE[63], rest 0."""
    return csr_envcfg_warl(value) | (value & (MENVCFG_PBMTE_BIT | MENVCFG_STCE_BIT))


def csr_mip_read(
    irq_software: bool,
    irq_timer: bool,
    irq_external: bool,
    *,
    ssip: bool = False,
    stip: bool = False,
    seip: bool = False,
) -> int:
    value = 0
    if ssip:
        value |= MIE_SSIE
    if irq_software:
        value |= MIE_MSIE
    if stip:
        value |= MIE_STIE
    if irq_timer:
        value |= MIE_MTIE
    if seip:
        value |= MIE_SEIE
    if irq_external:
        value |= MIE_MEIE
    return value


def _pick_m_cause(m_pending: int) -> int:
    for bit, code in (
        (MIE_MEIE, IRQ_CODE_EXTERNAL),
        (MIE_MSIE, IRQ_CODE_SOFTWARE),
        (MIE_MTIE, IRQ_CODE_TIMER),
        (MIE_SEIE, IRQ_CODE_S_EXTERNAL),
        (MIE_SSIE, IRQ_CODE_S_SOFTWARE),
        (MIE_STIE, IRQ_CODE_S_TIMER),
    ):
        if m_pending & bit:
            return IRQ_CAUSE_BIT | code
    return 0


def _pick_s_cause(s_pending: int) -> int:
    for bit, code in (
        (MIE_SEIE, IRQ_CODE_S_EXTERNAL),
        (MIE_SSIE, IRQ_CODE_S_SOFTWARE),
        (MIE_STIE, IRQ_CODE_S_TIMER),
    ):
        if s_pending & bit:
            return IRQ_CAUSE_BIT | code
    return 0


def csr_interrupt_cause(
    mie: int,
    mip: int,
    mideleg: int = 0,
    mstatus: int = MSTATUS_MPP_FIXED,
    privilege: int = PRV_M,
) -> int:
    pending = mie & mip
    m_pending = pending & ~mideleg
    s_pending = pending & mideleg
    m_active = (privilege != PRV_M or bool(mstatus & MSTATUS_MIE_BIT)) and bool(m_pending)
    s_active = (
        privilege == PRV_U or (privilege == PRV_S and bool(mstatus & MSTATUS_SIE_BIT))
    ) and bool(s_pending)
    if m_active:
        return _pick_m_cause(m_pending)
    if s_active:
        return _pick_s_cause(s_pending)
    if m_pending:
        return _pick_m_cause(m_pending)
    return _pick_s_cause(s_pending)


def csr_interrupt_pending(
    mstatus: int,
    mie: int,
    mip: int,
    privilege: int = PRV_M,
    mideleg: int = 0,
) -> bool:
    pending = mie & mip
    m_pending = pending & ~mideleg
    s_pending = pending & mideleg
    m_active = (privilege != PRV_M or bool(mstatus & MSTATUS_MIE_BIT)) and bool(m_pending)
    s_active = (
        privilege == PRV_U or (privilege == PRV_S and bool(mstatus & MSTATUS_SIE_BIT))
    ) and bool(s_pending)
    return bool(m_active or s_active)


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
    """Contract-derived M/S-mode CSR/trap state model (RV64IMACSU + Zicntr)."""

    def __init__(self) -> None:
        self.irq_software = False
        self.irq_timer = False
        self.irq_external = False
        self.mtime_value = 0
        self.reset()

    def reset(self) -> None:
        self._mie_enabled = False
        self._mpie = False
        self._mpp = MSTATUS_MPP_M
        self._sie_enabled = False
        self._spie = False
        self._spp = 0
        self._mprv = False
        self._sum = False
        self._mxr = False
        self._tvm = False
        self._tw = False
        self._tsr = False
        self.privilege = PRV_M
        self._satp = 0
        self.mie = 0
        self.mtvec = 0
        self.mscratch = 0
        self.mepc = 0
        self.mcause = 0
        self.mtval = 0
        self.medeleg = 0
        self.mideleg = 0
        self.mcounteren = 0
        self.mcountinhibit = 0
        self.menvcfg = 0
        self.mcycle = 0
        self.minstret = 0
        self.stvec = 0
        self.scounteren = 0
        self.senvcfg = 0
        self.sscratch = 0
        self.sepc = 0
        self.scause = 0
        self.stval = 0
        self.ssip = False
        self.stip = False
        self.seip = False
        self.stimecmp = MASK64
        self.sstc_stip = False
        self.pmpcfg0 = 0
        self.pmpaddrs = [0] * 8

    # -- live views ---------------------------------------------------------

    @property
    def mstatus(self) -> int:
        return csr_mstatus_read(
            self._mie_enabled,
            self._mpie,
            self._mpp,
            sie=self._sie_enabled,
            spie=self._spie,
            spp=self._spp,
            mprv=self._mprv,
            sum_bit=self._sum,
            mxr=self._mxr,
            tvm=self._tvm,
            tw=self._tw,
            tsr=self._tsr,
        )

    @property
    def sstatus(self) -> int:
        return csr_sstatus_read(
            self._sie_enabled,
            self._spie,
            self._spp,
            sum_bit=self._sum,
            mxr=self._mxr,
        )

    @property
    def is_m_mode(self) -> bool:
        return self.privilege == PRV_M

    @property
    def is_s_mode(self) -> bool:
        return self.privilege == PRV_S

    @property
    def is_user_mode(self) -> bool:
        return self.privilege == PRV_U

    @property
    def menvcfg_stce(self) -> bool:
        return bool(self.menvcfg & MENVCFG_STCE_BIT)

    @property
    def mip(self) -> int:
        return csr_mip_read(
            self.irq_software,
            self.irq_timer,
            self.irq_external,
            ssip=self.ssip,
            stip=self.sstc_stip if self.menvcfg_stce else self.stip,
            seip=self.seip,
        )

    @property
    def sip(self) -> int:
        return self.mip & self.mideleg

    @property
    def sie(self) -> int:
        return self.mie & self.mideleg

    @property
    def satp(self) -> int:
        return self._satp

    @property
    def interrupt_pending(self) -> bool:
        return csr_interrupt_pending(
            self.mstatus, self.mie, self.mip, self.privilege, self.mideleg
        )

    @property
    def interrupt_cause(self) -> int:
        return csr_interrupt_cause(
            self.mie, self.mip, self.mideleg, self.mstatus, self.privilege
        )

    @property
    def mret_target(self) -> int:
        return self.mepc

    @property
    def sret_target(self) -> int:
        return self.sepc

    def trap_to_s(self, cause: int) -> bool:
        if self.privilege == PRV_M:
            return False
        cause &= MASK64
        is_irq = bool(cause & IRQ_CAUSE_BIT)
        code = cause & ~IRQ_CAUSE_BIT
        if is_irq:
            return code in (1, 5, 9) and bool(self.mideleg & (1 << code))
        return (code < 10 or code in (12, 13, 15)) and bool(self.medeleg & (1 << code))

    def trap_target(self, cause: int) -> int:
        vec = self.stvec if self.trap_to_s(cause) else self.mtvec
        return csr_trap_target(vec, cause)

    def read_csr(self, address: int) -> tuple[int, bool]:
        if address == CSR_SSTATUS:
            return self.sstatus, False
        if address == CSR_SIE:
            return self.sie, False
        if address == CSR_STVEC:
            return self.stvec, False
        if address == CSR_SCOUNTEREN:
            return self.scounteren, False
        if address == CSR_SENVCFG:
            return self.senvcfg, False
        if address == CSR_SSCRATCH:
            return self.sscratch, False
        if address == CSR_SEPC:
            return self.sepc, False
        if address == CSR_SCAUSE:
            return self.scause, False
        if address == CSR_STVAL:
            return self.stval, False
        if address == CSR_SIP:
            return self.sip, False
        if address == CSR_STIMECMP:
            return self.stimecmp, False
        if address == CSR_SATP:
            return self._satp, False
        if address == CSR_MSTATUS:
            return self.mstatus, False
        if address == CSR_MISA:
            return MISA_VALUE, False
        if address == CSR_MEDELEG:
            return self.medeleg, False
        if address == CSR_MIDELEG:
            return self.mideleg, False
        if address == CSR_MIE:
            return self.mie, False
        if address == CSR_MTVEC:
            return self.mtvec, False
        if address == CSR_MCOUNTEREN:
            return self.mcounteren, False
        if address == CSR_MENVCFG:
            return self.menvcfg, False
        if address == CSR_MCOUNTINHIBIT:
            return self.mcountinhibit, False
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
        if address == CSR_MCYCLE or address == CSR_CYCLE:
            return self.mcycle, False
        if address == CSR_TIME:
            return self.mtime_value & MASK64, False
        if address == CSR_MINSTRET or address == CSR_INSTRET:
            return self.minstret, False
        if address == CSR_MVENDORID:
            return MVENDORID_VALUE, False
        if address == CSR_MARCHID:
            return MARCHID_VALUE, False
        if address == CSR_MIMPID:
            return MIMPID_VALUE, False
        if address == CSR_MHARTID:
            return MHARTID_VALUE, False
        if address == CSR_MCONFIGPTR:
            return MCONFIGPTR_VALUE, False
        if (
            CSR_MHPMEVENT3 <= address <= CSR_MHPMEVENT31
            or CSR_MHPMCOUNTER3 <= address <= CSR_MHPMCOUNTER31
            or CSR_HPMCOUNTER3 <= address <= CSR_HPMCOUNTER31
        ):
            return 0, False
        return 0, True

    # -- CSR operations -----------------------------------------------------

    @staticmethod
    def _source(op: int, source: int, source_field: int) -> int:
        if op in (CSRRWI, CSRRSI, CSRRCI):
            return source_field & 0x1F
        return source & MASK64

    @staticmethod
    def _write_enabled(op: int, source_field: int) -> bool:
        if op in (CSRRW, CSRRWI):
            return True
        if op in (CSRRS, CSRRC, CSRRSI, CSRRCI):
            return (source_field & 0x1F) != 0
        return False

    def _uro_counter_allowed(self, address: int) -> bool:
        if CSR_HPMCOUNTER3 <= address <= CSR_HPMCOUNTER31:
            # mcounteren[31:3] and scounteren[31:3] are WARL-0 for hardwired-zero Zihpm.
            return self.privilege == PRV_M
        bit = {CSR_CYCLE: 0x1, CSR_TIME: 0x2, CSR_INSTRET: 0x4}.get(address, 0)
        if not bit:
            return True
        if self.privilege == PRV_M:
            return True
        if self.privilege == PRV_S:
            return bool(self.mcounteren & bit)
        return bool((self.mcounteren & self.scounteren) & bit)

    def _stimecmp_allowed(self, address: int) -> bool:
        if address != CSR_STIMECMP:
            return True
        if self.privilege == PRV_S:
            return self.menvcfg_stce and bool(self.mcounteren & 0x2)
        return True

    def tick_counters(
        self,
        *,
        instret_retire: bool = False,
        wrote_mcycle: bool = False,
        wrote_minstret: bool = False,
        mcountinhibit: int | None = None,
    ) -> None:
        inhibit = self.mcountinhibit if mcountinhibit is None else mcountinhibit
        if not wrote_mcycle and not (inhibit & 0x1):
            self.mcycle = (self.mcycle + 1) & MASK64
        if not wrote_minstret and instret_retire and not (inhibit & 0x4):
            self.minstret = (self.minstret + 1) & MASK64
        self.sstc_stip = (self.mtime_value & MASK64) >= self.stimecmp

    def csr_query(
        self, op: int, address: int, rd: int, source: int, source_field: int
    ) -> tuple[int, bool]:
        """Return (csr_read_value, csr_illegal) for a csr_check query."""
        if op not in SYSTEM_OP_CSR or address not in CSR_NAMES:
            return 0, True
        if self.privilege < ((address >> 8) & 0x3):
            return 0, True
        if ((address >> 10) & 0x3) == 0x3 and self._write_enabled(op, source_field):
            return 0, True
        if not self._uro_counter_allowed(address):
            return 0, True
        if self.privilege == PRV_S and self._tvm and address == CSR_SATP:
            return 0, True
        if not self._stimecmp_allowed(address):
            return 0, True
        old, illegal = self.read_csr(address)
        assert not illegal
        if op in (CSRRW, CSRRWI) and rd == 0:
            return 0, False
        return old, False

    def csr_commit(
        self,
        op: int,
        address: int,
        rd: int,
        source: int,
        source_field: int,
        *,
        instret_retire: bool = False,
        advance_counters: bool = False,
    ) -> None:
        """Apply a legal CSR write on a rising edge."""
        pre_mcountinhibit = self.mcountinhibit
        wrote_mcycle = False
        wrote_minstret = False
        if (
            op in SYSTEM_OP_CSR
            and address in CSR_NAMES
            and self.privilege >= ((address >> 8) & 0x3)
            and not (((address >> 10) & 0x3) == 0x3 and self._write_enabled(op, source_field))
            and self._uro_counter_allowed(address)
            and not (self.privilege == PRV_S and self._tvm and address == CSR_SATP)
            and self._stimecmp_allowed(address)
            and self._write_enabled(op, source_field)
        ):
            old, _ = self.read_csr(address)
            src = self._source(op, source, source_field)
            if op in (CSRRW, CSRRWI):
                new = src
            elif op in (CSRRS, CSRRSI):
                new = (old | src) & MASK64
            else:
                new = old & ~src & MASK64
            if address == CSR_MSTATUS:
                self._sie_enabled = bool(new & MSTATUS_SIE_BIT)
                self._mie_enabled = bool(new & MSTATUS_MIE_BIT)
                self._spie = bool(new & MSTATUS_SPIE_BIT)
                self._mpie = bool(new & MSTATUS_MPIE_BIT)
                self._spp = 1 if (new & MSTATUS_SPP_BIT) else 0
                self._mpp = csr_mstatus_mpp_warl(new)
                self._mprv = bool(new & MSTATUS_MPRV_BIT)
                self._sum = bool(new & MSTATUS_SUM_BIT)
                self._mxr = bool(new & MSTATUS_MXR_BIT)
                self._tvm = bool(new & MSTATUS_TVM_BIT)
                self._tw = bool(new & MSTATUS_TW_BIT)
                self._tsr = bool(new & MSTATUS_TSR_BIT)
            elif address == CSR_SSTATUS:
                self._sie_enabled = bool(new & MSTATUS_SIE_BIT)
                self._spie = bool(new & MSTATUS_SPIE_BIT)
                self._spp = 1 if (new & MSTATUS_SPP_BIT) else 0
                self._sum = bool(new & MSTATUS_SUM_BIT)
                self._mxr = bool(new & MSTATUS_MXR_BIT)
            elif address == CSR_MISA:
                pass
            elif address == CSR_MEDELEG:
                self.medeleg = new & MEDELEG_MASK
            elif address == CSR_MIDELEG:
                self.mideleg = new & MIDELEG_MASK
            elif address == CSR_MIE:
                self.mie = csr_mie_warl(new)
            elif address == CSR_SIE:
                self.mie = (self.mie & ~self.mideleg) | (new & self.mideleg)
            elif address == CSR_MTVEC:
                self.mtvec = csr_mtvec_warl(new)
            elif address == CSR_STVEC:
                self.stvec = csr_mtvec_warl(new)
            elif address == CSR_MCOUNTEREN:
                self.mcounteren = new & MCOUNTEREN_MASK
            elif address == CSR_SCOUNTEREN:
                self.scounteren = new & SCOUNTEREN_MASK
            elif address == CSR_MENVCFG:
                self.menvcfg = csr_menvcfg_warl(new)
            elif address == CSR_SENVCFG:
                self.senvcfg = csr_envcfg_warl(new)
            elif address == CSR_MCOUNTINHIBIT:
                self.mcountinhibit = new & MCOUNTINHIBIT_MASK
            elif address == CSR_MCYCLE:
                self.mcycle = new & MASK64
                wrote_mcycle = True
            elif address == CSR_MINSTRET:
                self.minstret = new & MASK64
                wrote_minstret = True
            elif address == CSR_MSCRATCH:
                self.mscratch = new
            elif address == CSR_SSCRATCH:
                self.sscratch = new
            elif address == CSR_MEPC:
                self.mepc = csr_mepc_warl(new)
            elif address == CSR_SEPC:
                self.sepc = csr_mepc_warl(new)
            elif address == CSR_MCAUSE:
                self.mcause = new
            elif address == CSR_SCAUSE:
                self.scause = new
            elif address == CSR_MTVAL:
                self.mtval = new
            elif address == CSR_STVAL:
                self.stval = new
            elif address == CSR_MIP:
                self.ssip = bool(new & MIE_SSIE)
                if not self.menvcfg_stce:
                    self.stip = bool(new & MIE_STIE)
                self.seip = bool(new & MIE_SEIE)
            elif address == CSR_SIP:
                if self.mideleg & MIE_SSIE:
                    self.ssip = bool(new & MIE_SSIE)
            elif address == CSR_STIMECMP:
                self.stimecmp = new & MASK64
            elif address == CSR_SATP:
                self._satp = csr_satp_warl(self._satp, new)
            elif address == CSR_PMPCFG0:
                self.pmpcfg0 = pmp_cfg_apply_write(self.pmpcfg0, new)
            elif CSR_PMPADDR0 <= address <= CSR_PMPADDR7:
                idx = address - CSR_PMPADDR0
                self.pmpaddrs[idx] = pmp_addr_apply_write(
                    self.pmpcfg0, idx, self.pmpaddrs[idx], new
                )
        if advance_counters:
            self.tick_counters(
                instret_retire=instret_retire,
                wrote_mcycle=wrote_mcycle,
                wrote_minstret=wrote_minstret,
                mcountinhibit=pre_mcountinhibit,
            )
        else:
            self.sstc_stip = (self.mtime_value & MASK64) >= self.stimecmp

    def trap(self, cause: int, pc: int, tval: int) -> None:
        if self.trap_to_s(cause):
            old_sie = self._sie_enabled
            self._spp = 1 if self.privilege == PRV_S else 0
            self.privilege = PRV_S
            self._sie_enabled = False
            self._spie = old_sie
            self.sepc = csr_mepc_warl(pc)
            self.scause = cause & MASK64
            self.stval = tval & MASK64
        else:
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
        if self._mpp == MSTATUS_MPP_M:
            self.privilege = PRV_M
        elif self._mpp == MSTATUS_MPP_S:
            self.privilege = PRV_S
            self._mprv = False
        else:
            self.privilege = PRV_U
            self._mprv = False
        self._mpp = MSTATUS_MPP_U
        self._mie_enabled = old_mpie
        self._mpie = True

    def sret(self) -> None:
        old_spie = self._spie
        self.privilege = PRV_S if self._spp else PRV_U
        self._mprv = False
        self._spp = 0
        self._sie_enabled = old_spie
        self._spie = True
