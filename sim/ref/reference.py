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
_RV_ZIFENCEI = _parse_extension("rv_zifencei")

#: The decoder's implemented set: RV64I base (rv_i + rv64_i), the six Zicsr
#: instructions, and MRET (WFI from rv_system is *not* implemented).
SUPPORTED: dict[str, Instruction] = {
    **_RV_I, **_RV64_I, **_RV_ZICSR, "mret": _RV_SYSTEM["mret"],
}

#: Reference-backed instructions the decoder deliberately does not support
#: (project policy: whitelist decode; these are ISA-valid but unimplemented).
UNSUPPORTED: dict[str, Instruction] = {
    **_RV_M, "wfi": _RV_SYSTEM["wfi"], "fence.i": _RV_ZIFENCEI["fence.i"],
}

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
}

ALU_OP = {
    "ADD": 0, "SUB": 1, "SLL": 2, "SLT": 3, "SLTU": 4, "XOR": 5, "SRL": 6,
    "SRA": 7, "OR": 8, "AND": 9, "ADDW": 10, "SUBW": 11, "SLLW": 12,
    "SRLW": 13, "SRAW": 14,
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
    "CsrReadSetImmediate": 8, "CsrReadClearImmediate": 9,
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


def E(kind: str, *, u1: bool, u2: bool, wr: bool, imm: object,
      op: str | None = None, a: str | None = None, b: str | None = None,
      mem: str = "None", br: str = "None", sys: str = "None") -> Expected:
    """Build an :class:`Expected` row (short keyword names for the table)."""
    return Expected(kind, u1, u2, wr, imm, op, a, b, mem, br, sys)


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
    # OP-32 (RV64 word operations)
    "addw":  E("Alu", **_RTYPE, op="ADDW"),
    "subw":  E("Alu", **_RTYPE, op="SUBW"),
    "sllw":  E("Alu", **_RTYPE, op="SLLW"),
    "srlw":  E("Alu", **_RTYPE, op="SRLW"),
    "sraw":  E("Alu", **_RTYPE, op="SRAW"),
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
