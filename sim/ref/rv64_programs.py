"""Seeded RV64I program generator for differential testing.

The generator emits the *same* instruction stream to two executors:

1. the Spade core (via the cocotb bench), and
2. an independent reference model -- QEMU user-mode RISC-V
   (``sim/ref/qemu_reference.py``).

Encodings are built exclusively through the vendored, pinned
riscv-opcodes excerpt (``sim/ref/reference.py``), so neither executor's
own encoder is trusted.

Program shape (everything is bounded and fault-free):

* prologue zeroes x2/x3 -- qemu-user pre-sets ``sp`` (x2), the core
  resets all registers to zero; zeroing both in-program makes the two
  starting states agree,
* pointer registers hold fixed 8-byte-aligned data addresses; every
  load/store is naturally aligned and inside the data area,
* value registers (x4..x26) are mixed with random RV64I operations;
  x27 is the dedicated loop counter, x28..x30 the data pointers and
  x31 the call link register,
* control flow is forward branches over side-effect-free filler words,
  bounded countdown loops, and single-level JAL/JALR calls; nothing can
  fault or run away,
* the epilogue stores x1..x31 into a dump region with ``sd``, sets
  a7=93/a0=0, then performs the completion mailbox store ``sd x0, -16(x30)``
  at ``0x27F0`` (x30 = 0x2800) before the Linux exit ECALL. The core stops
  at the mailbox write; QEMU continues to the exit ECALL and exits with
  code 0. The mailbox is a reserved word in the writable data segment,
  disjoint from body data and the dump region, and does not change registers.
  Because the dump stores do not change the register file, the QEMU CPU-state
  log entry taken *before the first dump store* is exactly the architectural
  state after the program body; the core stops after the exit-setup
  ``addi`` pair (a7=93, a0=0), which the bench accounts for explicitly.
"""

from __future__ import annotations

import random

from sim.ref import reference as ref

DATA_BASE = 0x2000
#: byte size of the RW data segment (must cover data + dump region)
DATA_SIZE = 0x1000
DUMP_BASE = 0x2800  # 31 x 8 bytes, inside the data segment, disjoint
MAILBOX_ADDRESS = 0x27F0  # reserved writable word: sd x0, -16(x30), x30=0x2800
POINTER_BASES = (0x2000, 0x2100, 0x2200)
MAX_DATA_OFFSET = 0x500

PROLOGUE_WORDS = 2  # addi x2/x3
DUMP_WORDS = 31
EXIT_WORDS = 4  # li a7,93 ; li a0,0 ; mailbox sd ; ecall

VALUE_REGS = list(range(4, 27))
POINTER_REGS = (28, 29, 30)
LINK_REG = 31
COUNTER_REG = 27

R_OPS = ("add", "sub", "sll", "slt", "sltu", "xor", "srl", "sra", "or", "and",
         "addw", "subw", "sllw", "srlw", "sraw")
I_OPS = ("addi", "slti", "sltiu", "xori", "ori", "andi")
SHIFT_I_OPS = {"slli": 64, "srli": 64, "srai": 64,
               "slliw": 32, "srliw": 32, "sraiw": 32}
BRANCH_OPS = ("beq", "bne", "blt", "bge", "bltu", "bgeu")
LOAD_WIDTHS = ("lb", "lbu", "lh", "lhu", "lw", "lwu", "ld")
STORE_WIDTHS = ("sb", "sh", "sw", "sd")

_WIDTH_BYTES = {"sb": 1, "sh": 2, "sw": 4, "sd": 8,
                "lb": 1, "lbu": 1, "lh": 2, "lhu": 2, "lw": 4, "lwu": 4, "ld": 8}


def _build(name: str, semantic: dict) -> int:
    """Encode one instruction through the vendored riscv-opcodes data."""
    ins = ref.SUPPORTED[name]
    ops = ins.operands
    packed: dict[str, int] = {}
    if "imm12" in ops:
        packed |= ref.encode_i(semantic["imm"])
    if "imm12hi" in ops:
        packed |= ref.encode_s(semantic["imm"])
    if "bimm12hi" in ops:
        packed |= ref.encode_b(semantic["offset"])
    if "imm20" in ops:
        packed |= ref.encode_u(semantic["imm20"])
    if "jimm20" in ops:
        packed |= ref.encode_j(semantic["offset"])
    if "shamtd" in ops:
        packed |= ref.encode_shamtd(semantic["imm"])
    if "shamtw" in ops:
        packed |= ref.encode_shamtw(semantic["imm"])
    if "fm" in ops:  # FENCE: canonical fm/pred/succ = 0, rs1/rd = 0
        packed |= {"fm": 0, "pred": 0, "succ": 0, "rs1": 0, "rd": 0}
    for reg in ("rd", "rs1", "rs2"):
        if reg in ops:
            packed[reg] = semantic.get(reg, 0)
    return ins.encoding(packed)


class ProgramBuilder:
    """Accumulates words; branch/jump offsets are relative to each pc."""

    def __init__(self) -> None:
        self.words: list[int] = []

    def add(self, word: int) -> int:
        self.words.append(word)
        return (len(self.words) - 1) * 4  # pc of the instruction just added

    # -- instructions -----------------------------------------------------

    def r_op(self, name: str, rd: int, rs1: int, rs2: int) -> int:
        return self.add(_build(name, {"rd": rd, "rs1": rs1, "rs2": rs2}))

    def i_op(self, name: str, rd: int, rs1: int, imm: int) -> int:
        return self.add(_build(name, {"rd": rd, "rs1": rs1, "imm": imm}))

    def shift(self, name: str, rd: int, rs1: int, shamt: int) -> int:
        return self.add(_build(name, {"rd": rd, "rs1": rs1, "imm": shamt}))

    def lui(self, rd: int, imm20: int) -> int:
        return self.add(_build("lui", {"rd": rd, "imm20": imm20}))

    def auipc(self, rd: int, imm20: int) -> int:
        return self.add(_build("auipc", {"rd": rd, "imm20": imm20}))

    def load(self, name: str, rd: int, rs1: int, offset: int) -> int:
        return self.add(_build(name, {"rd": rd, "rs1": rs1, "imm": offset}))

    def store(self, name: str, rs2: int, rs1: int, offset: int) -> int:
        return self.add(_build(name, {"rs2": rs2, "rs1": rs1, "imm": offset}))

    def branch(self, name: str, offset: int, rs2: int, rs1: int) -> int:
        return self.add(_build(name, {"rs2": rs2, "rs1": rs1, "offset": offset}))

    def jal(self, offset: int, rd: int) -> int:
        return self.add(_build("jal", {"rd": rd, "offset": offset}))

    def jalr(self, offset: int, rs1: int, rd: int) -> int:
        return self.add(_build("jalr", {"rd": rd, "rs1": rs1, "imm": offset}))

    def fence(self) -> int:
        return self.add(_build("fence", {}))

    def ecall(self) -> int:
        return self.add(_build("ecall", {}))


def generate(seed: int) -> dict:
    """Generate one program.

    Returns a dict with ``words`` (instruction stream), ``first_dump_pc``
    (pc of the first ``sd`` of the epilogue) and ``ecall_pc``.
    """
    rng = random.Random(seed)
    b = ProgramBuilder()

    # Prologue: qemu-user pre-sets sp (x2); make both executors agree.
    b.i_op("addi", 2, 0, 0)
    b.i_op("addi", 3, 0, 0)

    # Pointer registers: fixed, 8-byte-aligned data bases.
    for reg, base in zip(POINTER_REGS, POINTER_BASES):
        b.lui(reg, base >> 12)
        b.i_op("addi", reg, reg, base & 0xFFF)

    # Seed value registers with a spread of constants.
    for reg in VALUE_REGS:
        choice = rng.randrange(3)
        if choice == 0:
            b.i_op("addi", reg, 0, rng.randrange(-2048, 2048))
        elif choice == 1:
            b.lui(reg, rng.randrange(0, 1 << 20))
        else:
            b.shift("slli", reg, reg, rng.randrange(0, 64))
            b.i_op("addi", reg, reg, rng.randrange(-2048, 2048))

    protected = set(POINTER_REGS) | {COUNTER_REG, LINK_REG}

    def random_value_reg() -> int:
        return rng.choice(VALUE_REGS)

    def random_alu_word(allow: set[int]) -> None:
        """One ALU instruction whose destination is in ``allow``."""
        rd = rng.choice(sorted(allow))
        kind = rng.randrange(4)
        if kind == 0:
            b.r_op(rng.choice(R_OPS), rd, random_value_reg(), random_value_reg())
        elif kind == 1:
            b.i_op(rng.choice(I_OPS), rd, random_value_reg(), rng.randrange(-2048, 2048))
        elif kind == 2:
            name = rng.choice(list(SHIFT_I_OPS))
            b.shift(name, rd, random_value_reg(), rng.randrange(0, SHIFT_I_OPS[name]))
        elif kind == 3:
            b.lui(rd, rng.randrange(0, 1 << 20))
        else:
            b.auipc(rd, rng.randrange(0, 1 << 20))

    def random_safe_word() -> None:
        """A filler word: ALU only, no memory, no control flow, and it may
        not disturb the pointers/counter/link (it can be skipped)."""
        random_alu_word(set(VALUE_REGS))

    for _ in range(rng.randrange(12, 22)):
        kind = rng.randrange(6)
        if kind == 0:
            random_alu_word(set(VALUE_REGS))
        elif kind == 1:  # store + readback through the same pointer
            name = rng.choice(STORE_WIDTHS)
            width = _WIDTH_BYTES[name]
            base_reg = rng.choice(POINTER_REGS)
            offset = rng.randrange(0, MAX_DATA_OFFSET // width) * width
            b.store(name, random_value_reg(), base_reg, offset)
            load = rng.choice([n for n in LOAD_WIDTHS if _WIDTH_BYTES[n] == width])
            b.load(load, random_value_reg(), base_reg, offset)
        elif kind == 2:  # load
            name = rng.choice(LOAD_WIDTHS)
            width = _WIDTH_BYTES[name]
            offset = rng.randrange(0, MAX_DATA_OFFSET // width) * width
            b.load(name, random_value_reg(), rng.choice(POINTER_REGS), offset)
        elif kind == 3:  # forward branch over safe fillers
            skip_words = rng.randrange(1, 4)
            b.branch(rng.choice(BRANCH_OPS), (skip_words + 1) * 4,
                     random_value_reg(), random_value_reg())
            for _ in range(skip_words):
                random_safe_word()
        elif kind == 4:  # bounded countdown loop
            trip = rng.randrange(1, 5)
            body_words = rng.randrange(1, 3)
            b.i_op("addi", COUNTER_REG, 0, trip)
            b.i_op("addi", COUNTER_REG, COUNTER_REG, -1)
            for _ in range(body_words):
                random_safe_word()
            # back to the decrement: the loop runs `trip` times
            b.branch("bne", -(body_words + 1) * 4, 0, COUNTER_REG)
        else:
            # Single-level call/return, executed exactly once per word:
            #   jal  x31, callee   (link = jal pc + 4)
            #   <continuation>     (the return point; ends jumping past callee)
            #   <callee body>      (falls through into ...)
            #   jalr x0, 0(x31)    (... the return to the continuation)
            cont_words = rng.randrange(1, 4)
            callee_words = rng.randrange(1, 4)
            b.jal((cont_words + 2) * 4, LINK_REG)      # callee starts after these
            for _ in range(cont_words):
                random_safe_word()
            b.jal((callee_words + 2) * 4, 0)           # skip callee on the return path
            for _ in range(callee_words):
                random_safe_word()
            b.jalr(0, LINK_REG, 0)

    if rng.randrange(3) == 0:
        b.fence()

    # Epilogue: build a fresh dump pointer (0x2800 = 0x3000 - 0x800; the
    # pieces are individually encodable), dump x1..x31, then exit via
    # ECALL (a7=exit, a0=0).
    b.lui(POINTER_REGS[2], 3)
    b.i_op("addi", POINTER_REGS[2], POINTER_REGS[2], -0x800)
    first_dump_pc = len(b.words) * 4  # pc of the first dump store below
    for reg in range(1, 32):
        b.store("sd", reg, POINTER_REGS[2], (reg - 1) * 8)
    b.i_op("addi", 17, 0, 93)   # a7 = exit
    b.i_op("addi", 10, 0, 0)    # a0 = 0
    # Completion mailbox for the Spade core: x30 = 0x2800, so -16(x30) is
    # 0x27F0, a reserved writable word inside the ELF data segment. QEMU
    # still executes the exit ECALL below and exits cleanly.
    b.store("sd", 0, POINTER_REGS[2], -16)
    ecall_pc = b.ecall()

    return {
        "words": b.words,
        "first_dump_pc": first_dump_pc,
        "ecall_pc": ecall_pc,
        "mailbox_address": MAILBOX_ADDRESS,
        "dump_base": DUMP_BASE,
        "seed": seed,
    }
