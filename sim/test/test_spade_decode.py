"""Cocotb bench for the Spade RV64 instruction decoder.

DUT: ``ingrid_spade_decode_dut`` (the flattened test top appended to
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
        "memory_op": int(dut.memory_op.value),
        "branch_op": int(dut.branch_op.value),
        "system_op": int(dut.system_op.value),
        "mul_op": int(dut.mul_op.value),
        "div_op": int(dut.div_op.value),
        "csr_address": int(dut.csr_address.value),
        "bitmanip_op": int(dut.bitmanip_op.value) if hasattr(dut, "bitmanip_op") else 0,
        "atomic_op": int(dut.atomic_op.value) if hasattr(dut, "atomic_op") else 0,
        "cbo_op": int(dut.cbo_op.value) if hasattr(dut, "cbo_op") else 0,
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
        "memory_op": ref.MEMORY_OP[e.memory_op],
        "branch_op": ref.BRANCH_OP[e.branch_op],
        "system_op": ref.SYSTEM_OP[e.system_op],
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
        "memory_op": ref.MEMORY_OP["None"],
        "branch_op": ref.BRANCH_OP["None"],
        "system_op": ref.SYSTEM_OP["None"],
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
        ("sret", {}, 0x10200073),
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
        ("fence.i", {"rd": 0, "rs1": 0, "imm": 0}, 0x0000100F),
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
        "memory_op": ref.MEMORY_OP["None"],
        "branch_op": ref.BRANCH_OP["None"],
        "system_op": 10,          # SystemOp::Wfi, appended after indices 0..9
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
async def sret_and_sfence_vma_decode_to_contract(dut):
    """SRET (0x10200073) decodes to SystemOp::Sret (11); SFENCE.VMA decodes to SystemOp::SfenceVma (12)."""
    raw = ref.SUPPORTED["sret"].encoding({})
    assert raw == 0x10200073, f"reference sret word {raw:#010x}"
    expected = {
        "kind": ref.KIND["System"],
        "uses_rs1": 0,
        "uses_rs2": 0,
        "writes_rd": 0,
        "immediate": 0,
        "memory_op": ref.MEMORY_OP["None"],
        "branch_op": ref.BRANCH_OP["None"],
        "system_op": 11,          # SystemOp::Sret, appended after Wfi (10)
        "mul_op": ref.MUL_OP["None"],
        "div_op": ref.DIV_OP["None"],
        "csr_address": 0,
    }
    await _check(dut, "sret", raw, expected)
    await _check(dut, "sret rs1!=0", raw | (1 << 15), _illegal_expected())
    await _check(dut, "sret rd!=0", raw | (1 << 7), _illegal_expected())
    await _check(dut, "sret imm12 changed", raw ^ (1 << 22), _illegal_expected())

    # SFENCE.VMA (funct7=0b0001001, funct3=0, rd=0) decodes to SystemOp::SfenceVma (12).
    for rs1, rs2 in ((0, 0), (1, 0), (0, 2), (5, 7), (31, 31)):
        word = (0b0001001 << 25) | (rs2 << 20) | (rs1 << 15) | 0b1110011
        await _check(dut, f"sfence.vma x{rs1}, x{rs2}", word, {
            "kind": ref.KIND["System"],
            "rs1": rs1,
            "rs2": rs2,
            "rd": 0,
            "uses_rs1": 1,
            "uses_rs2": 1,
            "writes_rd": 0,
            "immediate": 0,
            "memory_op": ref.MEMORY_OP["None"],
            "branch_op": ref.BRANCH_OP["None"],
            "system_op": 12,
            "mul_op": ref.MUL_OP["None"],
            "div_op": ref.DIV_OP["None"],
            "csr_address": 0,
        })
    # SFENCE.VMA with rd!=0 and SINVAL.VMA remain Illegal.
    await _check(dut, "sfence.vma rd!=0", 0x120000F3, _illegal_expected())
    await _check(dut, "sinval.vma", 0x16000073, _illegal_expected())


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
    # (AMO 0b0101111 is now implemented for RV64A and tested explicitly below.)
    families = {
        "FP-load": 0b0000111, "FP-store": 0b0100111,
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

    # MISC-MEM (0001111) with unsupported funct3 values (FENCE is funct3=000;
    # Zifencei FENCE.I is funct3=001; Zicbom CBO uses funct3=010 on the active
    # Spade decoder; funct3 in 3..7 stay Illegal).
    illegal_misc_mem_f3 = (3, 4, 5, 6, 7) if hasattr(dut, "cbo_op") else range(1, 8)
    for funct3 in illegal_misc_mem_f3:
        await _check(dut, f"fence-op f3={funct3}",
                     0b000000000000_00000_000_00000_0001111 | (funct3 << 12),
                     neutral)


@cocotb.test()
async def fence_i_decodes_ignoring_imm_rs1_rd(dut):
    """Zifencei v2.0: FENCE.I (opcode=0x0F, funct3=1) ignores imm12, rs1, and rd."""
    if not hasattr(dut, "bitmanip_op"):
        return  # archive_spade_sv_decode_dut predates Zifencei
    expected = {
        "kind": ref.KIND["FenceI"],
        "uses_rs1": 0,
        "uses_rs2": 0,
        "writes_rd": 0,
        "immediate": 0,
        "memory_op": ref.MEMORY_OP["None"],
        "branch_op": ref.BRANCH_OP["None"],
        "system_op": ref.SYSTEM_OP["None"],
        "mul_op": ref.MUL_OP["None"],
        "div_op": ref.DIV_OP["None"],
        "csr_address": 0,
    }
    for label, word in (
        ("fence.i canonical", 0x0000100F),
        ("fence.i nonzero imm12/rs1/rd", 0xFFF1908F),
        ("fence.i arbitrary imm12/rs1/rd", 0x5A5F9F8F),
    ):
        await _check(dut, label, word, expected)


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


@cocotb.test()
async def zba_zbb_zbs_and_rv64a_decode_and_reject_reserved(dut):
    """Verify all 40 RV64 Zba/Zbb/Zbs ops, all 22 RV64A ops, and rejection of RV32/Zbc/reserved encodings."""
    if not hasattr(dut, "bitmanip_op") or not hasattr(dut, "atomic_op"):
        return  # archive_spade_sv_decode_dut predates Zba/Zbb/Zbs/A
    neutral = _illegal_expected() | {"bitmanip_op": 0, "atomic_op": 0}

    # All 40 RV64 bitmanip encodings (24 Zbb + 8 Zba + 8 Zbs):
    # (name, raw_word, BitManipOp, uses_rs2, imm, alu_b)
    bitmanip_cases = [
        # RV64 Zbb (24 ops)
        ("andn",   (0b0100000 << 25) | (3 << 20) | (2 << 15) | (0b111 << 12) | (1 << 7) | 0b0110011, "ANDN",  1, 0, "RS2"),
        ("orn",    (0b0100000 << 25) | (3 << 20) | (2 << 15) | (0b110 << 12) | (1 << 7) | 0b0110011, "ORN",   1, 0, "RS2"),
        ("xnor",   (0b0100000 << 25) | (3 << 20) | (2 << 15) | (0b100 << 12) | (1 << 7) | 0b0110011, "XNOR",  1, 0, "RS2"),
        ("min",    (0b0000101 << 25) | (3 << 20) | (2 << 15) | (0b100 << 12) | (1 << 7) | 0b0110011, "MIN",   1, 0, "RS2"),
        ("minu",   (0b0000101 << 25) | (3 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0110011, "MINU",  1, 0, "RS2"),
        ("max",    (0b0000101 << 25) | (3 << 20) | (2 << 15) | (0b110 << 12) | (1 << 7) | 0b0110011, "MAX",   1, 0, "RS2"),
        ("maxu",   (0b0000101 << 25) | (3 << 20) | (2 << 15) | (0b111 << 12) | (1 << 7) | 0b0110011, "MAXU",  1, 0, "RS2"),
        ("rol",    (0b0110000 << 25) | (3 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0110011, "ROL",   1, 0, "RS2"),
        ("ror",    (0b0110000 << 25) | (3 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0110011, "ROR",   1, 0, "RS2"),
        ("rolw",   (0b0110000 << 25) | (3 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0111011, "ROLW",  1, 0, "RS2"),
        ("rorw",   (0b0110000 << 25) | (3 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0111011, "RORW",  1, 0, "RS2"),
        ("zext.h", (0b0000100 << 25) | (0 << 20) | (2 << 15) | (0b100 << 12) | (1 << 7) | 0b0111011, "ZEXTH", 0, 0, "RS2"),
        ("clz",    (0x600 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "CLZ",   0, 0, "IMM"),
        ("ctz",    (0x601 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "CTZ",   0, 0, "IMM"),
        ("cpop",   (0x602 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "CPOP",  0, 0, "IMM"),
        ("sext.b", (0x604 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "SEXTB", 0, 0, "IMM"),
        ("sext.h", (0x605 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "SEXTH", 0, 0, "IMM"),
        ("orc.b",  (0x287 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0010011, "ORCB",  0, 0, "IMM"),
        ("rev8",   (0x6B8 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0010011, "REV8",  0, 0, "IMM"),
        ("rori",   (0b011000 << 26) | (45 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0010011, "RORI",  0, 45, "IMM"),
        ("clzw",   (0x600 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0011011, "CLZW",  0, 0, "IMM"),
        ("ctzw",   (0x601 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0011011, "CTZW",  0, 0, "IMM"),
        ("cpopw",  (0x602 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0011011, "CPOPW", 0, 0, "IMM"),
        ("roriw",  (0b0110000 << 25) | (19 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0011011, "RORIW", 0, 19, "IMM"),
        # RV64 Zba (8 ops, plus zext.w and slli.uw 6-bit shamt boundaries)
        ("add.uw",    (0b0000100 << 25) | (3 << 20) | (2 << 15) | (0b000 << 12) | (1 << 7) | 0b0111011, "ADDUW",    1, 0, "RS2"),
        ("zext.w",    (0b0000100 << 25) | (0 << 20) | (2 << 15) | (0b000 << 12) | (1 << 7) | 0b0111011, "ADDUW",    1, 0, "RS2"),
        ("sh1add",    (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b010 << 12) | (1 << 7) | 0b0110011, "SH1ADD",   1, 0, "RS2"),
        ("sh2add",    (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b100 << 12) | (1 << 7) | 0b0110011, "SH2ADD",   1, 0, "RS2"),
        ("sh3add",    (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b110 << 12) | (1 << 7) | 0b0110011, "SH3ADD",   1, 0, "RS2"),
        ("sh1add.uw", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b010 << 12) | (1 << 7) | 0b0111011, "SH1ADDUW", 1, 0, "RS2"),
        ("sh2add.uw", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b100 << 12) | (1 << 7) | 0b0111011, "SH2ADDUW", 1, 0, "RS2"),
        ("sh3add.uw", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b110 << 12) | (1 << 7) | 0b0111011, "SH3ADDUW", 1, 0, "RS2"),
        ("slli.uw 0",  (0b000010 << 26) | (0 << 20)  | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0011011, "SLLIUW",   0, 0,  "IMM"),
        ("slli.uw 31", (0b000010 << 26) | (31 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0011011, "SLLIUW",   0, 31, "IMM"),
        ("slli.uw 32", (0b000010 << 26) | (32 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0011011, "SLLIUW",   0, 32, "IMM"),
        ("slli.uw 63", (0b000010 << 26) | (63 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0011011, "SLLIUW",   0, 63, "IMM"),
        # RV64 Zbs (8 ops, with 6-bit shamt boundaries for immediate forms)
        ("bclr",      (0b0100100 << 25) | (3 << 20)  | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0110011, "BCLR",  1, 0,  "RS2"),
        ("bext",      (0b0100100 << 25) | (3 << 20)  | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0110011, "BEXT",  1, 0,  "RS2"),
        ("binv",      (0b0110100 << 25) | (3 << 20)  | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0110011, "BINV",  1, 0,  "RS2"),
        ("bset",      (0b0010100 << 25) | (3 << 20)  | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0110011, "BSET",  1, 0,  "RS2"),
        ("bclri 0",   (0b010010 << 26)  | (0 << 20)  | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "BCLRI", 0, 0,  "IMM"),
        ("bclri 63",  (0b010010 << 26)  | (63 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "BCLRI", 0, 63, "IMM"),
        ("bexti 0",   (0b010010 << 26)  | (0 << 20)  | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0010011, "BEXTI", 0, 0,  "IMM"),
        ("bexti 63",  (0b010010 << 26)  | (63 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0010011, "BEXTI", 0, 63, "IMM"),
        ("binvi 31",  (0b011010 << 26)  | (31 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "BINVI", 0, 31, "IMM"),
        ("binvi 32",  (0b011010 << 26)  | (32 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "BINVI", 0, 32, "IMM"),
        ("bseti 0",   (0b001010 << 26)  | (0 << 20)  | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "BSETI", 0, 0,  "IMM"),
        ("bseti 63",  (0b001010 << 26)  | (63 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011, "BSETI", 0, 63, "IMM"),
    ]
    for name, raw, bop, u2, imm, alu_b in bitmanip_cases:
        await _check(dut, name, raw, {
            "kind": ref.KIND["BitManip"],
            "bitmanip_op": ref.BITMANIP_OP[bop],
            "atomic_op": 0,
            "uses_rs1": 1,
            "uses_rs2": u2,
            "writes_rd": 1,
            "immediate": imm,
            "alu_b": ref.ALU_B[alu_b],
        })

    # Rejected RV32-only, Zbc (clmul*), and neighboring illegal Zba/Zbs encodings.
    for label, bad_raw in (
        ("rv32 zext.h on OP", (0b0000100 << 25) | (0 << 20) | (2 << 15) | (0b100 << 12) | (1 << 7) | 0b0110011),
        ("rv64 zext.h rs2!=0", (0b0000100 << 25) | (1 << 20) | (2 << 15) | (0b100 << 12) | (1 << 7) | 0b0111011),
        ("rv32 rev8 shamt=0x18", (0x698 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0010011),
        ("zbc clmul", (0b0000101 << 25) | (3 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0110011),
        ("zbc clmulr", (0b0000101 << 25) | (3 << 20) | (2 << 15) | (0b010 << 12) | (1 << 7) | 0b0110011),
        ("zbc clmulh", (0b0000101 << 25) | (3 << 20) | (2 << 15) | (0b011 << 12) | (1 << 7) | 0b0110011),
        ("op zba f7=0010000 f3=000", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b000 << 12) | (1 << 7) | 0b0110011),
        ("op zba f7=0010000 f3=001", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0110011),
        ("op zba f7=0010000 f3=011", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b011 << 12) | (1 << 7) | 0b0110011),
        ("op zba f7=0010000 f3=101", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0110011),
        ("op zba f7=0010000 f3=111", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b111 << 12) | (1 << 7) | 0b0110011),
        ("op-32 f7=0000100 f3=001", (0b0000100 << 25) | (3 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0111011),
        ("op-32 f7=0000100 f3=010", (0b0000100 << 25) | (3 << 20) | (2 << 15) | (0b010 << 12) | (1 << 7) | 0b0111011),
        ("op-32 f7=0010000 f3=000", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b000 << 12) | (1 << 7) | 0b0111011),
        ("op-32 f7=0010000 f3=001", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0111011),
        ("op-32 f7=0010000 f3=101", (0b0010000 << 25) | (3 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0111011),
        ("op-imm-32 f6=000010 f3=101", (0b000010 << 26) | (5 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0011011),
        ("op-imm-32 f6=000011 f3=001", (0b000011 << 26) | (5 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0011011),
        ("op zbs f7=0010100 f3=101", (0b0010100 << 25) | (3 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0110011),
        ("op zbs f7=0110100 f3=101", (0b0110100 << 25) | (3 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0110011),
        ("op zbs f7=0100100 f3=000", (0b0100100 << 25) | (3 << 20) | (2 << 15) | (0b000 << 12) | (1 << 7) | 0b0110011),
        ("op-imm zbs f6=001010 f3=101 non-orcb", (0b001010 << 26) | (0 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0010011),
        ("op-imm zbs f6=011010 f3=101 non-rev8", (0b011010 << 26) | (0 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0010011),
        ("op-imm zbs f6=010011 f3=001", (0b010011 << 26) | (5 << 20) | (2 << 15) | (0b001 << 12) | (1 << 7) | 0b0010011),
        ("op-imm zbs f6=010011 f3=101", (0b010011 << 26) | (5 << 20) | (2 << 15) | (0b101 << 12) | (1 << 7) | 0b0010011),
    ):
        await _check(dut, label, bad_raw, neutral)

    # All 22 RV64A ops across all 4 aq/rl combinations.
    amo_funct5 = [
        (0b00010, "Lr", True),
        (0b00011, "Sc", False),
        (0b00001, "AmoSwap", False),
        (0b00000, "AmoAdd", False),
        (0b00100, "AmoXor", False),
        (0b01100, "AmoAnd", False),
        (0b01000, "AmoOr", False),
        (0b10000, "AmoMin", False),
        (0b10100, "AmoMax", False),
        (0b11000, "AmoMinu", False),
        (0b11100, "AmoMaxu", False),
    ]
    for f5, prefix, is_lr in amo_funct5:
        for f3, suffix in ((0b010, "W"), (0b011, "D")):
            for aqrl in range(4):
                rs2 = 0 if is_lr else 7
                raw = (f5 << 27) | (aqrl << 25) | (rs2 << 20) | (6 << 15) | (f3 << 12) | (5 << 7) | 0b0101111
                await _check(dut, f"{prefix}{suffix} aqrl={aqrl}", raw, {
                    "kind": ref.KIND["Atomic"],
                    "atomic_op": ref.ATOMIC_OP[f"{prefix}{suffix}"],
                    "bitmanip_op": 0,
                    "uses_rs1": 1,
                    "uses_rs2": 0 if is_lr else 1,
                    "writes_rd": 1,
                    "immediate": 0,
                    "rs1": 6,
                    "rd": 5,
                })
    # Rejected RV64A encodings: LR with rs2!=0, unsupported funct3 (Zabha .B/.H), Zacas AMOCAS (f5=00101).
    for label, bad_raw in (
        ("lr.w rs2!=0", (0b00010 << 27) | (1 << 20) | (6 << 15) | (0b010 << 12) | (5 << 7) | 0b0101111),
        ("lr.d rs2!=0", (0b00010 << 27) | (3 << 20) | (6 << 15) | (0b011 << 12) | (5 << 7) | 0b0101111),
        ("zabha amoadd.b", (0b00000 << 27) | (7 << 20) | (6 << 15) | (0b000 << 12) | (5 << 7) | 0b0101111),
        ("zabha amoadd.h", (0b00000 << 27) | (7 << 20) | (6 << 15) | (0b001 << 12) | (5 << 7) | 0b0101111),
        ("zacas amocas.w", (0b00101 << 27) | (7 << 20) | (6 << 15) | (0b010 << 12) | (5 << 7) | 0b0101111),
        ("amo f3=100", (0b00000 << 27) | (7 << 20) | (6 << 15) | (0b100 << 12) | (5 << 7) | 0b0101111),
    ):
        await _check(dut, label, bad_raw, neutral)


@cocotb.test()
async def zicbom_zicboz_decode_and_reject_reserved(dut):
    """Verify Zicbom + Zicboz v1.0 cbo.{inval,clean,flush,zero} decode and Illegal rejection of rd!=0 / reserved imm."""
    if not hasattr(dut, "cbo_op"):
        return  # archive_spade_sv_decode_dut predates Zicbom/Zicboz
    neutral = _illegal_expected() | {"bitmanip_op": 0, "atomic_op": 0, "cbo_op": 0}

    for name, imm12, op_name in (
        ("cbo.inval", 0x000, "Inval"),
        ("cbo.clean", 0x001, "Clean"),
        ("cbo.flush", 0x002, "Flush"),
        ("cbo.zero",  0x004, "Zero"),
    ):
        for rs1 in (0, 1, 5, 17, 31):
            raw = (imm12 << 20) | (rs1 << 15) | (0b010 << 12) | (0 << 7) | 0b0001111
            await _check(dut, f"{name} (x{rs1})", raw, {
                "kind": ref.KIND["Cbo"],
                "cbo_op": ref.CBO_OP[op_name],
                "bitmanip_op": 0,
                "atomic_op": 0,
                "rs1": rs1,
                "rd": 0,
                "uses_rs1": 1,
                "uses_rs2": 0,
                "writes_rd": 0,
                "immediate": 0,
                "alu_op": ref.ALU_OP["ADD"],
                "alu_a": ref.ALU_A["RS1"],
                "alu_b": ref.ALU_B["IMM"],
                "memory_op": ref.MEMORY_OP["None"],
                "branch_op": ref.BRANCH_OP["None"],
                "system_op": ref.SYSTEM_OP["None"],
                "mul_op": ref.MUL_OP["None"],
                "div_op": ref.DIV_OP["None"],
                "csr_address": 0,
            })

    # Rejected encodings in MISC-MEM funct3=010:
    #   - reserved imm12 values (0x003, 0x005, 0x008, 0x100, 0xFFF)
    #   - rd != 0 for cbo.inval/clean/flush/zero
    for bad_imm in (0x003, 0x005, 0x008, 0x100, 0xFFF):
        raw = (bad_imm << 20) | (5 << 15) | (0b010 << 12) | (0 << 7) | 0b0001111
        await _check(dut, f"cbo bad imm12={bad_imm:#x}", raw, neutral)
    for imm12 in (0x000, 0x001, 0x002, 0x004):
        for rd in (1, 2, 15, 31):
            raw = (imm12 << 20) | (5 << 15) | (0b010 << 12) | (rd << 7) | 0b0001111
            await _check(dut, f"cbo imm12={imm12:#x} rd={rd}", raw, neutral)


@cocotb.test()
async def zicond_decode_and_reject_reserved(dut):
    """Verify Zicond v1.0 czero.{eqz,nez} decode and Illegal rejection of reserved funct3 / OP-32."""
    if not hasattr(dut, "cbo_op"):
        return  # archive_spade_sv_decode_dut predates Zicond
    neutral = _illegal_expected() | {"bitmanip_op": 0, "atomic_op": 0, "cbo_op": 0}

    for name, funct3, alu_name in (
        ("czero.eqz", 0b101, "CZERO_EQZ"),
        ("czero.nez", 0b111, "CZERO_NEZ"),
    ):
        for rd, rs1, rs2 in ((0, 0, 0), (1, 2, 3), (10, 11, 12), (31, 30, 29)):
            raw = (0b0000111 << 25) | (rs2 << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | 0b0110011
            await _check(dut, f"{name} x{rd}, x{rs1}, x{rs2}", raw, {
                "kind": ref.KIND["Alu"],
                "alu_op": ref.ALU_OP[alu_name],
                "alu_a": ref.ALU_A["RS1"],
                "alu_b": ref.ALU_B["RS2"],
                "rs1": rs1,
                "rs2": rs2,
                "rd": rd,
                "uses_rs1": 1,
                "uses_rs2": 1,
                "writes_rd": 1,
                "immediate": 0,
                "memory_op": ref.MEMORY_OP["None"],
                "branch_op": ref.BRANCH_OP["None"],
                "system_op": ref.SYSTEM_OP["None"],
                "mul_op": ref.MUL_OP["None"],
                "div_op": ref.DIV_OP["None"],
                "bitmanip_op": 0,
                "atomic_op": 0,
                "cbo_op": 0,
                "csr_address": 0,
            })

    # Reserved funct3 values under OP (0b0110011) with funct7=0b0000111 must stay Illegal.
    for bad_f3 in (0, 1, 2, 3, 4, 6):
        raw = (0b0000111 << 25) | (3 << 20) | (2 << 15) | (bad_f3 << 12) | (1 << 7) | 0b0110011
        await _check(dut, f"zicond OP reserved f3={bad_f3}", raw, neutral)

    # OP-32 (0b0111011) with funct7=0b0000111 has NO Zicond instructions and must stay Illegal.
    for f3 in range(8):
        raw = (0b0000111 << 25) | (3 << 20) | (2 << 15) | (f3 << 12) | (1 << 7) | 0b0111011
        await _check(dut, f"zicond OP-32 illegal f3={f3}", raw, neutral)


@cocotb.test()
async def zihintntl_zicbop_and_zihintpause_decode_contract(dut):
    """Verify Zihintntl, Zicbop, and exact Zihintpause PAUSE (non-Fence ALU NOP) decoding."""
    if not hasattr(dut, "bitmanip_op") or not hasattr(dut, "atomic_op"):
        return  # archive_spade_sv_decode_dut predates Zihintpause

    # Zihintntl 32-bit encodings (ADD x0, x0, x2..x5): legal ALU NOPs.
    for name, raw in ref.ZIHINTNTL_32.items():
        rs2 = (raw >> 20) & 0x1F
        await _check(dut, name, raw, {
            "kind": ref.KIND["Alu"],
            "alu_op": ref.ALU_OP["ADD"],
            "alu_a": ref.ALU_A["RS1"],
            "alu_b": ref.ALU_B["RS2"],
            "rd": 0,
            "rs1": 0,
            "rs2": rs2,
            "uses_rs1": 1,
            "uses_rs2": 1,
            "writes_rd": 1,
            "immediate": 0,
            "memory_op": ref.MEMORY_OP["None"],
            "branch_op": ref.BRANCH_OP["None"],
            "system_op": ref.SYSTEM_OP["None"],
            "bitmanip_op": 0,
            "atomic_op": 0,
        })

    # Zicbop prefetch.{i,r,w} (ORI x0, rs1, (offset[11:5] << 5) | subop): legal ALU NOPs.
    for name in ("prefetch.i", "prefetch.r", "prefetch.w"):
        for rs1 in (0, 5, 31):
            for offset in (-2048, -32, 0, 32, 2016):
                raw = ref.encode_zicbop(name, rs1, offset)
                imm12 = (raw >> 20) & 0xFFF
                await _check(dut, f"{name} x{rs1}, {offset}", raw, {
                    "kind": ref.KIND["Alu"],
                    "alu_op": ref.ALU_OP["OR"],
                    "alu_a": ref.ALU_A["RS1"],
                    "alu_b": ref.ALU_B["IMM"],
                    "rd": 0,
                    "rs1": rs1,
                    "uses_rs1": 1,
                    "uses_rs2": 0,
                    "writes_rd": 1,
                    "immediate": ref.i_immediate({"imm": imm12}),
                    "memory_op": ref.MEMORY_OP["None"],
                    "branch_op": ref.BRANCH_OP["None"],
                    "system_op": ref.SYSTEM_OP["None"],
                    "bitmanip_op": 0,
                    "atomic_op": 0,
                })

    # Exact Zihintpause `pause` (0x0100000F): non-Fence ALU NOP (does not assert order_req).
    pause_word = ref.PAUSE_INSN.encoding({})
    assert pause_word == ref.ZIHINTPAUSE_ENCODING == 0x0100000F
    await _check(dut, "pause", pause_word, {
        "kind": ref.KIND["Alu"],
        "alu_op": ref.ALU_OP["ADD"],
        "alu_a": ref.ALU_A["RS1"],
        "alu_b": ref.ALU_B["IMM"],
        "rd": 0,
        "rs1": 0,
        "uses_rs1": 0,
        "uses_rs2": 0,
        "writes_rd": 0,
        "immediate": 0,
        "memory_op": ref.MEMORY_OP["None"],
        "branch_op": ref.BRANCH_OP["None"],
        "system_op": ref.SYSTEM_OP["None"],
        "mul_op": ref.MUL_OP["None"],
        "div_op": ref.DIV_OP["None"],
        "csr_address": 0,
        "bitmanip_op": 0,
        "atomic_op": 0,
    })

    # All other MISC-MEM funct3=000 encodings stay ordering FENCE.
    for label, word in (
        ("fence 0,0", 0x0000000F),
        ("fence rw,rw", 0x0330000F),
        ("fence iorw,iorw", 0x0FF0000F),
        ("fence.tso", 0x8330000F),
        ("fence w,w", 0x0110000F),
        ("fence fm=1 pred=1", 0x1100000F),
        ("fence rs1=1 pred=1", 0x0100800F),
        ("fence rd=1 pred=1", 0x0100008F),
    ):
        await _check(dut, label, word, {
            "kind": ref.KIND["Fence"],
            "uses_rs1": 0,
            "uses_rs2": 0,
            "writes_rd": 0,
            "immediate": 0,
            "memory_op": ref.MEMORY_OP["None"],
            "branch_op": ref.BRANCH_OP["None"],
            "system_op": ref.SYSTEM_OP["None"],
        })

    # Unsupported MISC-MEM funct3 values (funct3 >= 3, and invalid CBO imm12
    # with funct3=2) stay Illegal, while funct3=1 decodes as Zifencei FENCE.I.
    neutral = _illegal_expected() | {"bitmanip_op": 0, "atomic_op": 0, "cbo_op": 0}
    await _check(dut, "pause-like funct3=3", 0x0100300F, neutral)
    await _check(dut, "pause-like bad cbo imm12=0x010", 0x0100200F, neutral)
    await _check(dut, "pause-like funct3=1 (fence.i)", 0x0100100F, {
        "kind": ref.KIND["FenceI"],
        "uses_rs1": 0,
        "uses_rs2": 0,
        "writes_rd": 0,
        "immediate": 0,
        "memory_op": ref.MEMORY_OP["None"],
        "branch_op": ref.BRANCH_OP["None"],
        "system_op": ref.SYSTEM_OP["None"],
    })


@cocotb.test()
async def zimop_decodes_all_40_ops_and_rejects_other_system_f3_100(dut):
    """Exhaustively verify all 4096 imm12 patterns in SYSTEM funct3=100 (Zimop v1.0)."""
    if not hasattr(dut, "bitmanip_op") or not hasattr(dut, "atomic_op"):
        return  # archive_spade_sv_decode_dut predates Zimop
    neutral = _illegal_expected() | {"bitmanip_op": 0, "atomic_op": 0}

    # Directed checks for all 32 MOP.R.n across varied (rd, rs1).
    for n in range(ref.ZIMOP_MOP_R_COUNT):
        for rd, rs1 in ((0, 0), (5, 6), (31, 17)):
            raw = ref.encode_mop_r(n, rd, rs1)
            await _check(dut, f"mop.r.{n} x{rd},x{rs1}", raw, {
                "kind": ref.KIND["Alu"],
                "alu_op": ref.ALU_OP["ADD"],
                "alu_a": ref.ALU_A["RS1"],
                "alu_b": ref.ALU_B["IMM"],
                "immediate": 0,
                "uses_rs1": 1,
                "uses_rs2": 0,
                "writes_rd": 1,
                "rd": rd,
                "rs1": rs1,
                "system_op": ref.SYSTEM_OP["None"],
                "csr_address": 0,
                "bitmanip_op": 0,
                "atomic_op": 0,
            })

    # Directed checks for all 8 MOP.RR.n across varied (rd, rs1, rs2).
    for n in range(ref.ZIMOP_MOP_RR_COUNT):
        for rd, rs1, rs2 in ((0, 0, 0), (5, 6, 7), (31, 19, 28)):
            raw = ref.encode_mop_rr(n, rd, rs1, rs2)
            await _check(dut, f"mop.rr.{n} x{rd},x{rs1},x{rs2}", raw, {
                "kind": ref.KIND["Alu"],
                "alu_op": ref.ALU_OP["ADD"],
                "alu_a": ref.ALU_A["RS1"],
                "alu_b": ref.ALU_B["IMM"],
                "immediate": 0,
                "uses_rs1": 1,
                "uses_rs2": 1,
                "writes_rd": 1,
                "rd": rd,
                "rs1": rs1,
                "rs2": rs2,
                "system_op": ref.SYSTEM_OP["None"],
                "csr_address": 0,
                "bitmanip_op": 0,
                "atomic_op": 0,
            })

    # Exhaustive sweep over all 4096 imm12 patterns for SYSTEM funct3=100:
    # exactly 32 MOP.R + 256 MOP.RR = 288 legal, all remaining 3808 Illegal!
    legal_count = 0
    for imm12 in range(4096):
        raw = (imm12 << 20) | (6 << 15) | (0b100 << 12) | (5 << 7) | 0x73
        is_r = (imm12 & 0xB3C) == 0x81C
        is_rr = ((imm12 >> 5) & 0x59) == 0x41
        if is_r or is_rr:
            legal_count += 1
            await _check(dut, f"zimop imm12={imm12:#05x}", raw, {
                "kind": ref.KIND["Alu"],
                "alu_op": ref.ALU_OP["ADD"],
                "alu_a": ref.ALU_A["RS1"],
                "alu_b": ref.ALU_B["IMM"],
                "immediate": 0,
                "uses_rs1": 1,
                "uses_rs2": int(is_rr),
                "writes_rd": 1,
                "system_op": ref.SYSTEM_OP["None"],
                "csr_address": 0,
            })
        else:
            await _check(dut, f"illegal system f3=4 imm12={imm12:#05x}", raw, neutral)
    assert legal_count == 32 + 256
