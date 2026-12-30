"""Cocotb bench for the SV RV64 instruction decoder.

DUT: ``ingrid_svc_decode_dut`` (the flattened test top appended to
``src/decode.spade``; the decoder itself is
``DecodedInstruction::decode``).  The top exposes the decoded struct's
fields as scalar ports, so the bench never depends on the compiler's
struct-field packing; enum ports carry the declaration-order variant
indices of ``src/common.spade``/``src/decode.spade``, documented in
``sim/ref/reference.py`` and checked against the emitted module.

Oracles (both independent of the decoder implementation):

- encodings come from the vendored, pinned riscv-opcodes excerpt
  (``sim/ref/riscv_opcodes/``, provenance in ``sim/ref/README.md``);
- expected control signals come from ``sim/ref/reference.py``'s explicit
  mnemonic table, written from the ISA semantics plus the decoder's
  documented struct contract.

Assertion policy (documented per the task, since the struct carries both
contract-defined and passthrough fields):

- asserted everywhere they are contract-defined: ``kind``, the three
  encoded-operand flags, ``immediate``, the specific operation field
  (memory/branch/system), ``csr_address``, and -- where the ALU is the
  instruction's datapath (compute result/address/target) -- ``alu_op``,
  ``alu_a``, ``alu_b``;
- asserted where the reference defines them as operands (or the decoder's
  contract zeroes them): ``rs1``/``rs2``/``rd``, including the decoder's
  documented LUI rs1 zeroing;
- NOT asserted: fields the decoder passes through from raw bits that are
  really immediate or reserved slices (fence rs1/rd, system rs1/rs2/rd --
  note the exact ecall/ebreak/mret words carry bit 20 as part of their
  immediates, so e.g. ebreak's rs2 port reads 1 --, OP-IMM-family rs2,
  JAL/LUI-imm rs1, AUIPC rs1), and the neutral alu_op/alu_a/alu_b of
  Fence/System and of illegal decodes.  Passthrough fields on *illegal*
  decodes (rs1/rs2/rd) are likewise not asserted; the neutral fields
  (flags, immediate, operation fields, csr) are.
- x0 semantics: the flags are format-level ("encoded operand present") per
  the struct comment; x0 read/write suppression is downstream and is not
  reflected in ``uses_rs1``/``writes_rd``.  The CSR x0/zimm cases below
  pin that contract explicitly.
"""

from __future__ import annotations

import random

import cocotb
from cocotb.triggers import Timer

from sim.ref import reference as ref

MASK32 = (1 << 32) - 1
MASK64 = (1 << 64) - 1


def _ports(dut) -> dict[str, int]:
    """Read every decoded port once, as ints."""
    return {
        "kind": int(dut.kind.value),
        "rs1": int(dut.rs1.value),
        "rs2": int(dut.rs2.value),
        "rd": int(dut.rd.value),
        "uses_rs1": int(dut.uses_rs1.value),
        "uses_rs2": int(dut.uses_rs2.value),
        "writes_rd": int(dut.writes_rd.value),
        "immediate": int(dut.immediate.value) & MASK64,
        "alu_op": int(dut.alu_op.value),
        "alu_a": int(dut.alu_a.value),
        "alu_b": int(dut.alu_b.value),
        "mem_op": int(dut.mem_op.value),
        "branch_op": int(dut.branch_op.value),
        "sys_op": int(dut.sys_op.value),
        "mul_op": int(dut.mul_op.value),
        "div_op": int(dut.div_op.value),
        "csr_address": int(dut.csr_address.value),
    }


async def _check(dut, name: str, instr: int, expected: dict[str, int]) -> None:
    dut.instr.value = instr
    await Timer(1, unit="ns")
    actual = _ports(dut)
    for field, want in expected.items():
        got = actual[field]
        assert got == want, (
            f"{name} ({instr:#010x}): {field} is {got}, expected {want}"
        )


# --- building instructions from the reference -------------------------------

#: operand -> reference bit-range; the bench packs semantic values per the
#: instruction's format (encoded from the vendored reference's operand names)
def _packed_operands(name: str, semantic: dict) -> dict[str, int]:
    ins = ref.SUPPORTED[name]
    ops = ins.operands
    packed: dict[str, int] = {}
    if "imm12" in ops:
        packed |= ref.encode_i(semantic["imm"])
    if "imm12hi" in ops:
        packed |= ref.encode_s(semantic["imm"])
    if "bimm12hi" in ops:
        packed |= ref.encode_b(semantic["imm"])
    if "imm20" in ops:
        packed |= ref.encode_u(semantic["imm20"])
    if "jimm20" in ops:
        packed |= ref.encode_j(semantic["imm"])
    if "shamtd" in ops:
        packed |= ref.encode_shamtd(semantic["imm"])
    if "shamtw" in ops:
        packed |= ref.encode_shamtw(semantic["imm"])
    if "csr" in ops:
        packed |= ref.encode_csr(semantic["csr"])
    if "zimm5" in ops:
        packed |= {"zimm5": semantic["zimm"]}
    if "fm" in ops:  # FENCE: canonical fm/pred/succ = 0, rs1/rd = 0
        packed |= {"fm": 0, "pred": 0, "succ": 0, "rs1": 0, "rd": 0}
    for reg in ("rd", "rs1", "rs2"):
        if reg in ops:
            packed[reg] = semantic.get(reg, 0)
    return packed


def _build(name: str, semantic: dict) -> int:
    return ref.SUPPORTED[name].encoding(_packed_operands(name, semantic))


def _expected_signals(name: str, semantic: dict) -> dict[str, int]:
    """Contract-defined control signals for one case."""
    e = ref.EXPECTED_CONTROL[name]
    out = {
        "kind": ref.KIND[e.kind],
        "uses_rs1": int(e.uses_rs1),
        "uses_rs2": int(e.uses_rs2),
        "writes_rd": int(e.writes_rd),
        "immediate": e.imm(semantic),
        "mem_op": ref.MEMORY_OP[e.memory_op],
        "branch_op": ref.BRANCH_OP[e.branch_op],
        "sys_op": ref.SYSTEM_OP[e.system_op],
        "mul_op": ref.MUL_OP[e.mul_op],
        "div_op": ref.DIV_OP[e.div_op],
    }
    is_csr = e.system_op.startswith("Csr")
    out["csr_address"] = semantic["csr"] if is_csr else 0
    if e.alu_op is not None:  # ALU is the datapath for this class
        out["alu_op"] = ref.ALU_OP[e.alu_op]
        out["alu_a"] = ref.ALU_A[e.alu_a]
        out["alu_b"] = ref.ALU_B[e.alu_b]
    return out


def _expected_regs(name: str, semantic: dict) -> dict[str, int]:
    """Register-field assertions, only where the contract defines them."""
    e = ref.EXPECTED_CONTROL[name]
    out: dict[str, int] = {}
    if "rd" in ref.SUPPORTED[name].operands and e.writes_rd:
        out["rd"] = semantic.get("rd", 0)
    if "rs1" in ref.SUPPORTED[name].operands and e.uses_rs1:
        out["rs1"] = semantic["rs1"]
    if "rs2" in ref.SUPPORTED[name].operands and e.uses_rs2:
        out["rs2"] = semantic["rs2"]
    # Documented decoder policy: LUI zeroes the (unused) rs1 field.
    if name == "lui":
        out["rs1"] = 0
    # CSR immediate forms carry the zimm in the rs1 field.
    if "zimm5" in ref.SUPPORTED[name].operands:
        out["rs1"] = semantic["zimm"]
    return out


async def _check_case(dut, name: str, semantic: dict) -> None:
    instr = _build(name, semantic)
    await _check(dut, name, instr, {**_expected_signals(name, semantic),
                                    **_expected_regs(name, semantic)})


def _illegal_expected() -> dict[str, int]:
    """The neutral decode of an unsupported/reserved encoding."""
    return {
        "kind": ref.KIND["Illegal"],
        "uses_rs1": 0,
        "uses_rs2": 0,
        "writes_rd": 0,
        "immediate": 0,
        "mem_op": ref.MEMORY_OP["None"],
        "branch_op": ref.BRANCH_OP["None"],
        "sys_op": ref.SYSTEM_OP["None"],
        "mul_op": ref.MUL_OP["None"],
        "div_op": ref.DIV_OP["None"],
        "csr_address": 0,
    }


# --- operand value tables ---------------------------------------------------

REGS = (0, 1, 5, 31)
I_IMMS = (0, 1, -1, 2047, -2048)          # I/S 12-bit boundaries
S_IMMS = (0, 1, -1, 2047, -2048)
B_OFFS = (0, 2, -2, 4094, -4096)          # B: 13-bit even boundaries
J_OFFS = (0, 2, -2, 1048574, -1048576)    # J: 21-bit even boundaries
U_IMM20S = (0, 1, 0x3FF, 0x80000, 0xFFFFF)  # includes both 32-bit sign edges
SHAMT6 = (0, 1, 31, 32, 63)
SHAMT5 = (0, 1, 15, 31)
CSRS = (0x000, 0x300, 0xFFF)
ZIMMS = (0, 1, 31)

#: per immediate format: list of semantic dicts for the directed cases
_BOUNDARIES = {
    "I": [{"imm": v} for v in I_IMMS],
    "S": [{"imm": v} for v in S_IMMS],
    "B": [{"imm": v} for v in B_OFFS],
    "J": [{"imm": v} for v in J_OFFS],
    "U": [{"imm20": v} for v in U_IMM20S],
    "SHAMT6": [{"imm": v} for v in SHAMT6],
    "SHAMT5": [{"imm": v} for v in SHAMT5],
    "ZERO": [{}],
    "ZIMM": [{"zimm": v} for v in ZIMMS],
}


def _format_of(name: str) -> str:
    ops = ref.SUPPORTED[name].operands
    if "shamtd" in ops:
        return "SHAMT6"
    if "shamtw" in ops:
        return "SHAMT5"
    if "bimm12hi" in ops:
        return "B"
    if "jimm20" in ops:
        return "J"
    if "imm20" in ops:
        return "U"
    if "imm12hi" in ops:
        return "S"
    if "zimm5" in ops:
        return "ZIMM"
    if "imm12" in ops:
        return "I"
    return "ZERO"


def _base_semantic(name: str) -> dict:
    return {"rd": 1, "rs1": 2, "rs2": 3, "imm": 0, "imm20": 1,
            "csr": 0x300, "zimm": 1}


@cocotb.test()
async def reference_encodings_are_canonical(dut):
    """Sanity anchors for the reference builder itself (independent of the
    DUT): a handful of well-known instruction words must come out of the
    vendored encodings."""
    anchors = [
        ("addi", {"rd": 1, "rs1": 0, "imm": 1}, 0x00100093),
        ("ecall", {}, 0x00000073),
        ("ebreak", {}, 0x00100073),
        ("mret", {}, 0x30200073),
        ("jal", {"rd": 0, "imm": 0}, 0x0000006F),
        ("beq", {"rs1": 0, "rs2": 0, "imm": 8}, 0x00000463),
        ("beq", {"rs1": 1, "rs2": 2, "imm": -4}, 0xFE208EE3),
        ("bltu", {"rs1": 3, "rs2": 4, "imm": 4094}, 0x7E41EFE3),
        ("lw", {"rd": 1, "rs1": 2, "imm": 0}, 0x00012083),
        ("csrrw", {"rd": 1, "rs1": 0, "csr": 0x300}, 0x300010F3),
        ("srai", {"rd": 1, "rs1": 2, "imm": 63}, 0x43F15093),
        ("sd", {"rs1": 2, "rs2": 3, "imm": -8}, 0xFE313C23),
        ("lui", {"rd": 1, "imm20": 0x80000}, 0x800000B7),
        ("sraiw", {"rd": 1, "rs1": 2, "imm": 31}, 0x41F1509B),
    ]
    for name, semantic, want in anchors:
        got = _build(name, semantic)
        assert got == want, f"{name} {semantic}: {got:#010x} != {want:#010x}"


@cocotb.test()
async def supported_instructions_decode_to_contract(dut):
    """Every supported mnemonic, with format-boundary immediates and varied
    register operands, must decode to the oracle's control signals."""
    for name in sorted(ref.SUPPORTED):
        fmt = _format_of(name)
        for boundary in _BOUNDARIES[fmt]:
            semantic = _base_semantic(name) | boundary
            await _check_case(dut, name, semantic)
        # varied register operands with the format's mid immediate
        for rd, rs1, rs2 in ((0, 0, 0), (31, 5, 1), (1, 31, 2)):
            semantic = _base_semantic(name) | {"rd": rd, "rs1": rs1, "rs2": rs2}
            if fmt == "B":
                semantic["imm"] = -8
            elif fmt == "J":
                semantic["imm"] = 16
            await _check_case(dut, name, semantic)


@cocotb.test()
async def seeded_cases_match_the_oracle(dut):
    """Seeded random operand sets for every supported mnemonic."""
    rng = random.Random(0x5ADE_C0DE & 0xFFFF_FFFF)
    for name in sorted(ref.SUPPORTED):
        fmt = _format_of(name)
        for _ in range(6):
            semantic = {
                "rd": rng.randrange(32),
                "rs1": rng.randrange(32),
                "rs2": rng.randrange(32),
                "csr": rng.choice(CSRS),
                "zimm": rng.randrange(32),
            }
            if fmt == "I":
                semantic["imm"] = rng.choice((rng.randrange(-2048, 2048),
                                              rng.randrange(-16, 16)))
            elif fmt == "S":
                semantic["imm"] = rng.randrange(-2048, 2048)
            elif fmt == "B":
                semantic["imm"] = 2 * rng.randrange(-2048, 2048)
            elif fmt == "J":
                semantic["imm"] = 2 * rng.randrange(-2 ** 19, 2 ** 19)
            elif fmt == "U":
                semantic["imm20"] = rng.getrandbits(20)
            elif fmt == "SHAMT6":
                semantic["imm"] = rng.getrandbits(6)
            elif fmt == "SHAMT5":
                semantic["imm"] = rng.getrandbits(5)
            elif fmt == "ZIMM":
                semantic["zimm"] = rng.randrange(32)
            await _check_case(dut, name, semantic)


@cocotb.test()
async def shift_amount_widths_follow_rv64(dut):
    """RV64 OP-IMM shifts carry a 6-bit shamt; OP-IMM-32 shifts 5 bits.
    Reserved funct patterns in those spaces are illegal (decoder policy:
    whitelist; the ISA marks the same encodings reserved)."""
    for name in ("slli", "srli", "srai"):
        for shamt in SHAMT6:
            await _check_case(dut, name, _base_semantic(name) | {"imm": shamt})
    for name in ("slliw", "srliw", "sraiw"):
        for shamt in SHAMT5:
            await _check_case(dut, name, _base_semantic(name) | {"imm": shamt})

    # reserved: slli-like with funct6 = 000001 (imm[11:6] != 0)
    await _check(dut, "slli funct6=000001", 0b000001_000000_00010_001_00001_0010011,
                 _illegal_expected())
    # reserved: sraiw-like with funct7 = 0100001
    await _check(dut, "sraiw funct7=0100001", 0b0100001_11111_00010_101_00001_0011011,
                 _illegal_expected())
    # SRAI's funct6 with funct3=001 is not SLLI
    await _check(dut, "slli funct6=010000", 0b010000_000001_00010_001_00001_0010011,
                 _illegal_expected())


@cocotb.test()
async def csr_forms_follow_the_documented_contract(dut):
    """Register and immediate CSR forms, including x0/zimm-zero.

    Contract (struct comment): the flags describe the *encoding*; x0 read
    and x0-write suppression is downstream.  CSRRW[I] with rd=x0 still
    reports writes_rd=1; CSRRS/CSRRC with rs1=x0 still report uses_rs1=1;
    immediate forms zero-extend the zimm into `immediate` and clear
    uses_rs1.
    """
    for name in ("csrrw", "csrrs", "csrrc"):
        for rd in (0, 1, 31):
            for rs1 in (0, 1, 31):
                for csr in CSRS:
                    semantic = _base_semantic(name) | {"rd": rd, "rs1": rs1,
                                                       "csr": csr}
                    await _check_case(dut, name, semantic)
    for name in ("csrrwi", "csrrsi", "csrrci"):
        for zimm in ZIMMS:
            for csr in CSRS:
                semantic = _base_semantic(name) | {"zimm": zimm, "csr": csr}
                await _check_case(dut, name, semantic)

    # SYSTEM funct3=100 is reserved (no CSR op maps to it).
    await _check(dut, "system funct3=100",
                 0b000000000000_00001_100_00001_1110011, _illegal_expected())
    # SYSTEM funct3=000 with a non-matching pattern (WFI has its own
    # implementation test below; here a modified ecall: rd != 0).  The ISA
    # calls this a HINT space; the decoder's whitelist policy rejects it.
    await _check(dut, "ecall with rd!=0",
                 0b000000000000_00000_000_00001_1110011, _illegal_expected())
    # modified mret (imm12 != 0x302) is reserved and rejected.
    await _check(dut, "mret with rd!=0",
                 0b001100000010_00000_000_00001_1110011, _illegal_expected())


@cocotb.test()
async def wfi_decodes_as_system_wfi(dut):
    """WFI (0x10500073) is implemented: System kind, SystemOp::Wfi (index 10).

    The word comes from the vendored rv_system encoding (an independent
    oracle); the expected signals are the WFI contract: no rs1/rs2 use, no rd
    write, and neutral immediate/CSR/memory/branch fields.  The 32-bit match is
    exact, so a single-bit change must stay illegal.
    """
    raw = ref.SUPPORTED["wfi"].encoding({})
    assert raw == 0x10500073, f"reference wfi word {raw:#010x}"
    expected = {
        "kind": ref.KIND["System"],
        "uses_rs1": 0,
        "uses_rs2": 0,
        "writes_rd": 0,
        "immediate": 0,
        "mem_op": ref.MEMORY_OP["None"],
        "branch_op": ref.BRANCH_OP["None"],
        "sys_op": 10,          # SystemOp::Wfi, appended after indices 0..9
        "mul_op": ref.MUL_OP["None"],
        "div_op": ref.DIV_OP["None"],
        "csr_address": 0,
    }
    await _check(dut, "wfi", raw, expected)
    await _check(dut, "wfi rs1!=0", raw | (1 << 15), _illegal_expected())
    await _check(dut, "wfi rd!=0", raw | (1 << 7), _illegal_expected())
    await _check(dut, "wfi imm12 changed", raw ^ (1 << 22),
                 _illegal_expected())


@cocotb.test()
async def unsupported_extensions_and_reserved_encodings_are_illegal(dut):
    """Reference-backed unimplemented extensions decode Illegal (project
    policy: whitelist decode; this is a project decision, not an ISA claim
    -- the ISA calls these instructions valid).  Extension opcode families
    with no implemented member are also Illegal for any funct pattern.

    Neutral fields of illegal decodes are asserted; rs1/rs2/rd are raw
    passthroughs on illegal decodes and are not asserted (see module
    docstring).
    """
    neutral = _illegal_expected()

    # reference-backed, ISA-valid, not implemented. WFI is implemented since
    # the WFI workstream (System/Wfi, index 10; see
    # ``wfi_decodes_as_system_wfi``) and lives in ref.SUPPORTED now.
    for name in sorted(ref.UNSUPPORTED):
        ins = ref.UNSUPPORTED[name]
        raw = ins.encoding({op: 0 for op in ins.operands})
        await _check(dut, name, raw, neutral)

    # M-extension operations are supported only at funct7=0000001. Other
    # funct7 values in the OP space remain illegal unless they are one of the
    # explicitly decoded RV64I base operations.
    for funct3 in range(8):
        raw = (0b0000010 << 25) | (7 << 20) | (6 << 15) | (funct3 << 12) | (5 << 7) | 0b0110011
        await _check(dut, f"reserved M-like funct7 f3={funct3}", raw, neutral)

    # extension opcode families: any funct pattern is unsupported here
    families = {
        "AMO": 0b0101111, "FP-load": 0b0000111, "FP-store": 0b0100111,
        "FP-op": 0b1010011, "custom-0": 0b0001011, "custom-1": 0b1010111,
        "48b-1": 0b1110111, "48b-2": 0b1111111, "80b": 0b1111011,
    }
    rng = random.Random(0x1E9A1)
    for label, opcode in families.items():
        for funct3 in range(8):
            raw = opcode | (funct3 << 12) | (rng.getrandbits(20) << 10)
            await _check(dut, f"{label} f3={funct3}", raw & MASK32, neutral)

    # ISA-reserved funct patterns inside implemented opcodes
    for funct3 in (0b010, 0b011):  # branch funct3 reserved
        await _check(dut, f"branch f3={funct3}",
                     0b0000000_00001_00010_000_00001_1100011 | (funct3 << 12),
                     neutral)
    await _check(dut, "load f3=111",
                 0b000000000000_00001_111_00001_0000011, neutral)
    for funct3 in (0b100, 0b101, 0b110, 0b111):  # store funct3 reserved
        await _check(dut, f"store f3={funct3}",
                     0b0000000_00010_00001_000_00001_0100011 | (funct3 << 12),
                     neutral)
    for funct3 in range(1, 8):  # JALR requires funct3=0
        await _check(dut, f"jalr f3={funct3}",
                     0b000000000000_00001_000_00001_1100111 | (funct3 << 12),
                     neutral)
    for funct7 in (0b1111111, 0b0000010):  # OP funct7 space outside RV64I/M
        for funct3 in range(8):
            await _check(dut, f"op f7={funct7:07b} f3={funct3}",
                         (funct7 << 25) | (6 << 15) | (7 << 20) | (1 << 7)
                         | (funct3 << 12) | 0b0110011, neutral)
    # OP-32 reserved funct7s (funct7=0000001 is RV64M for funct3 in
    # {0, 4, 5, 6, 7}; funct3 in {1, 2, 3} remain reserved/illegal).
    for funct3 in (0b001, 0b010, 0b011):
        await _check(dut, f"op-32 m-space reserved f3={funct3}",
                     (0b0000001 << 25) | (6 << 15) | (7 << 20) | (1 << 7)
                     | (funct3 << 12) | 0b0111011, neutral)
    for funct7 in (0b0000010, 0b1111111):
        for funct3 in range(8):
            await _check(dut, f"op-32 f7={funct7:07b} f3={funct3}",
                         (funct7 << 25) | (6 << 15) | (7 << 20) | (1 << 7)
                         | (funct3 << 12) | 0b0111011, neutral)

    # FENCE with funct3 != 0 (FENCE.I is a separate extension; the decoder
    # only accepts funct3=0 of this opcode)
    for funct3 in range(1, 8):
        await _check(dut, f"fence-op f3={funct3}",
                     0b000000000000_00000_000_00000_0001111 | (funct3 << 12),
                     neutral)


@cocotb.test()
async def x0_semantics_are_format_level(dut):
    """x0/zimm-zero cases beyond the CSR suite: the flags report the
    encoding; suppression is downstream (struct comment).  nop (addi x0,x0,0)
    decodes as a normal ALU instruction with writes_rd=1 and rd=0."""
    semantic = _base_semantic("addi") | {"rd": 0, "rs1": 0, "imm": 0}
    instr = _build("addi", semantic)
    expected = _expected_signals("addi", semantic) | _expected_regs("addi", semantic)
    assert expected["writes_rd"] == 1 and expected["rd"] == 0
    await _check(dut, "nop", instr, expected)

    # mv (the pseudo-op for addi rd, rs1, 0) keeps its encoded operand
    # flags; the reference carries only the real instruction, so this is
    # checked under addi.
    semantic = _base_semantic("addi") | {"rd": 6, "rs1": 7, "imm": 0}
    await _check_case(dut, "addi", semantic)


# --- 100k random raw-word oracle fallback ----------------------------------
# Build fixed-field encoding patterns from the vendored riscv-opcodes table.
# Operand bits are wildcards; fixed bits uniquely identify a supported
# mnemonic or an unsupported/reserved word. Expected control then comes from
# the explicit EXPECTED_CONTROL table (not from the decoder implementation).

def _fixed_patterns():
    from sim.ref import reference as _ref
    patterns = []
    for name, ins in _ref.SUPPORTED.items():
        fixed_mask = 0
        fixed_value = 0
        for msb, lsb, value in ins.fields:
            width = msb - lsb + 1
            fm = ((1 << width) - 1) << lsb
            fixed_mask |= fm
            fixed_value |= (value & ((1 << width) - 1)) << lsb
        patterns.append((name, fixed_mask, fixed_value))
    return patterns


def _semantic_from_raw(name: str, raw: int) -> dict:
    from sim.ref import reference as _ref
    ins = _ref.SUPPORTED[name]
    semantic = {
        "rd": (raw >> 7) & 0x1F,
        "rs1": (raw >> 15) & 0x1F,
        "rs2": (raw >> 20) & 0x1F,
        "csr": (raw >> 20) & 0xFFF,
        "zimm": (raw >> 15) & 0x1F,
    }
    ops = ins.operands
    if "imm12" in ops:
        semantic["imm"] = (raw >> 20) & 0xFFF
    elif "imm12hi" in ops:
        semantic["imm"] = ((raw >> 25) & 0x7F) << 5 | ((raw >> 7) & 0x1F)
    elif "bimm12hi" in ops:
        semantic["imm"] = (
            (((raw >> 31) & 1) << 12)
            | (((raw >> 25) & 0x3F) << 5)
            | (((raw >> 8) & 0xF) << 1)
            | (((raw >> 7) & 1) << 11)
        )
    elif "imm20" in ops:
        semantic["imm20"] = (raw >> 12) & 0xFFFFF
    elif "jimm20" in ops:
        semantic["imm"] = (
            (((raw >> 31) & 1) << 20)
            | (((raw >> 21) & 0x3FF) << 1)
            | (((raw >> 20) & 1) << 11)
            | (((raw >> 12) & 0xFF) << 12)
        )
    elif "shamtd" in ops:
        semantic["imm"] = (raw >> 20) & 0x3F
    elif "shamtw" in ops:
        semantic["imm"] = (raw >> 20) & 0x1F
    return semantic


@cocotb.test()
async def random_words_match_independent_encoding_oracle(dut):
    from sim.ref import reference as _ref
    patterns = _fixed_patterns()
    rng = random.Random(0x100B_1A5_F00D)
    for index in range(100_005):
        raw = rng.getrandbits(32) & MASK32
        matches = [
            name for name, fm, fv in patterns
            if (raw & fm) == fv
        ]
        assert len(matches) <= 1, f"ambiguous oracle pattern for {raw:#010x}: {matches}"
        if matches:
            name = matches[0]
            semantic = _semantic_from_raw(name, raw)
            expected = {
                **_expected_signals(name, semantic),
                **_expected_regs(name, semantic),
            }
        else:
            expected = _illegal_expected()
        dut.instr.value = raw
        await Timer(1, unit="ns")
        actual = _ports(dut)
        for field, want in expected.items():
            got = actual[field]
            assert got == want, (
                f"random word {raw:#010x} ({matches}): {field} is {got}, expected {want}"
            )


if __name__ == "__main__":
    pass
