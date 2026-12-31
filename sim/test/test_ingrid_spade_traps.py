"""Whole-core synchronous trap, CSR, MRET and precise-fault coverage.

Covers docs/18 §5/§7/§8/§9/§10.2 on ``ingrid_spade_core``. Every terminating
program ends through a mailbox store (handler or continued main program);
EBREAK/ECALL/faults always enter a handler. The defensive FetchRequest
misalignment, adapter fetch_fault, and misaligned MRET-target paths are
architecturally unreachable and are not fabricated here (docs/18 §10.2).
"""

from __future__ import annotations

import cocotb

from sim.ref.reference import (
    CAUSE_BREAKPOINT,
    CAUSE_ECALL,
    CAUSE_ILLEGAL,
    CAUSE_INSN_ACCESS,
    CAUSE_LOAD_ACCESS,
    CAUSE_LOAD_MISALIGNED,
    CAUSE_STORE_ACCESS,
    CAUSE_STORE_MISALIGNED,
    CSR_MARCHID,
    CSR_MCAUSE,
    CSR_MCONFIGPTR,
    CSR_MEPC,
    CSR_MHARTID,
    CSR_MIE,
    CSR_MIMPID,
    CSR_MIP,
    CSR_MISA,
    CSR_MSCRATCH,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_MVENDORID,
    MARCHID_VALUE,
    MASK64,
    MCONFIGPTR_VALUE,
    MHARTID_VALUE,
    MIMPID_VALUE,
    MISA_VALUE,
    MSTATUS_MIE_BIT,
    MSTATUS_XL_FIXED,
    MVENDORID_VALUE,
    csr_mepc_warl,
)
from sim.test.spade_core_harness import (
    DEFAULT_MAILBOX,
    TRAP_LOG_BASE,
    CoreBench,
    addi,
    b_type,
    csrrc,
    csrrci,
    csrrs,
    csrrsi,
    csrrw,
    csrrwi,
    ecall,
    ebreak,
    fence,
    fence_i,
    i_type,
    jal,
    jalr,
    li_words,
    mailbox_store,
    mtvec_setup_words,
    r_type,
    read_trap_log,
    run_core,
    s_type,
    seed_word,
    slli,
    sret,
    srli,
    trap_log_handler_words,
    trap_return_handler_words,
)

TRAP_HANDLER_ADDR = 0x400
RETURN_HANDLER_ADDR = 0x500
LOG_BASE = TRAP_LOG_BASE
LOG_OFFSETS = (0, 8, 16, 24, 32, 40, 48)
LOAD = 0x03
STORE = 0x23
OPIMM = 0x13


def _u64(value: int) -> int:
    return value & MASK64


def _handler_extra(
    extra: dict[int, int] | None,
    handler_addr: int,
    handler_words: list[int] | None,
) -> dict[int, int]:
    out = dict(extra or {})
    words = (
        trap_log_handler_words()
        if handler_words is None
        else handler_words
    )
    for index, word in enumerate(words):
        address = handler_addr + 4 * index
        assert address not in out, f"handler overlaps extra word at {address:#x}"
        out[address] = word
    return out


async def run_trap_case(
    dut,
    main_words: list[int],
    *,
    handler_addr: int = TRAP_HANDLER_ADDR,
    handler_words: list[int] | None = None,
    extra_words: dict[int, int] | None = None,
    seed_memory: dict[int, int] | None = None,
    **kwargs,
):
    extra = _handler_extra(extra_words, handler_addr, handler_words)
    return await run_core(
        dut, main_words, extra_words=extra, seed_memory=seed_memory, **kwargs
    )


def check_trap(
    result,
    *,
    cause: int,
    mepc: int,
    tval: int,
    handler_addr: int = TRAP_HANDLER_ADDR,
    log_base: int = LOG_BASE,
) -> dict[str, int]:
    result.assert_completed()
    log = read_trap_log(result, log_base)
    assert log["mcause"] == _u64(cause), (
        f"mcause {log['mcause']:#x} != {_u64(cause):#x}"
    )
    assert log["mepc"] == _u64(mepc), (
        f"mepc {log['mepc']:#x} != {_u64(mepc):#x}"
    )
    assert log["mtval"] == _u64(tval), (
        f"mtval {log['mtval']:#x} != {_u64(tval):#x}"
    )
    assert log["handler_pc"] == handler_addr + 4, (
        f"handler redirected to {log['handler_pc']:#x}, expected {handler_addr + 4:#x}"
    )
    return log


def allowed_log_addresses(
    log_base: int = LOG_BASE, *, mailbox: bool = True, extra: tuple[int, ...] = ()
) -> set[int]:
    allowed = {log_base + offset for offset in LOG_OFFSETS}
    if mailbox:
        allowed.add(DEFAULT_MAILBOX)
    allowed.update(extra)
    return allowed


def assert_writes_subset(result, allowed: set[int], note: str = "") -> None:
    for _, address, _, _ in result.writes:
        assert address in allowed, (
            f"{note}unexpected write at {address:#x}; writes={result.writes}"
        )


@cocotb.test()
async def reset_clears_csrs_and_legacy_status_through_core(dut):
    program = [
        csrrs(1, CSR_MSTATUS, 0),
        csrrs(2, CSR_MIE, 0),
        csrrs(3, CSR_MTVEC, 0),
        csrrs(4, CSR_MSCRATCH, 0),
        csrrs(5, CSR_MEPC, 0),
        csrrs(6, CSR_MCAUSE, 0),
        csrrs(7, CSR_MTVAL, 0),
        csrrs(8, CSR_MIP, 0),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    assert result.first_command_address == 0
    assert result.reg(1) == (MSTATUS_XL_FIXED | 0x1800)
    for index in range(2, 9):
        assert result.reg(index) == 0, f"CSR reset x{index}={result.reg(index):#x}"


@cocotb.test()
async def ecall_and_ebreak_enter_handler_never_halt(dut):
    for fault_word, cause in ((ecall(), CAUSE_ECALL), (ebreak(), CAUSE_BREAKPOINT)):
        words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [addi(123, 0, 5)]
        fault_pc = len(words) * 4
        words += [fault_word, addi(99, 0,6)]
        result = await run_trap_case(dut, words)
        log = check_trap(result, cause=cause, mepc=fault_pc, tval=0)
        assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1800)
        assert result.reg(5) == 123
        assert result.reg(6) == 0
        assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def illegal_encodings_trap_with_zero_extended_instruction_mtval(dut):
    # WFI (0x10500073), SRET (0x10200073), FENCE.I (0x0000100F), Zicbom
    # cbo.{inval,clean,flush,zero} (funct3=2, imm12={0,1,2,4}, rd=0), Zicond
    # czero.{eqz,nez}, and RV64M are implemented; reserved funct7/funct3
    # patterns in OP, OP-32, and MISC-MEM remain illegal alongside reserved CBO
    # encodings and SINVAL.VMA.
    illegal_words = [
        0x8000000B,                                  # custom-0 (bit 31 set)
        0x0000007B,                                  # custom-3
        0x04A00033,                                  # OP with reserved funct7=0000010
        0x0E006033,                                  # Zicond reserved funct3=6
        0x023312BB,                                  # OP-32 M-space reserved funct3=001
        i_type(0, 0, 3, 0, 0x0F),                    # MISC-MEM reserved funct3=3
        i_type(3, 0, 2, 0, 0x0F),                    # CBO reserved imm12=3
        i_type(4, 0, 2, 1, 0x0F),                    # cbo.zero with rd!=0
        0x120000F3,                                  # SFENCE.VMA with rd!=0
        0x16000073,                                  # SINVAL.VMA (Svinval unsupported)
        0x40000033 | (1 << 12),                      # sub with funct3=1
        i_type(0x401, 0, 1, 5, OPIMM),               # invalid slli funct6
        i_type(1, 0, 7, 5, LOAD),                    # load funct3=7
        s_type(0, 1, 0, 4),                          # store funct3=4
        b_type(8, 1, 2, 2),                          # branch funct3=2
        b_type(8, 1, 2, 3),                          # branch funct3=3
        0xFFFFFFFF,                                  # all-ones illegal word
        0x00000000,                                  # zero illegal word
    ]
    for index, word in enumerate(illegal_words):
        words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
            addi(1000 + index, 0, 5)
        ]
        fault_pc = len(words) * 4
        words += [word, addi(99, 0, 6)]
        result = await run_trap_case(dut, words)
        check_trap(
            result,
            cause=CAUSE_ILLEGAL,
            mepc=fault_pc,
            tval=word & 0xFFFFFFFF,
        )
        assert result.reg(5) == 1000 + index
        assert result.reg(6) == 0
        assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def unsupported_csr_addresses_and_zero_forms_trap_illegal(dut):
    addresses = (0x000, 0x181, 0x321, 0x345, 0xB01, 0xB20, 0xC20, 0xC80, 0xF10, 0xF16, 0xFFF)

    def forms(csr: int) -> list[tuple[int, str]]:
        return [
            (csrrw(0, csr, 0), "csrrw rd=x0 rs1=x0"),
            (csrrs(0, csr, 0), "csrrs rd=x0 rs1=x0"),
            (csrrc(0, csr, 0), "csrrc rd=x0 rs1=x0"),
            (csrrwi(0, csr, 0), "csrrwi rd=x0 zimm=0"),
            (csrrsi(0, csr, 0), "csrrsi rd=x0 zimm=0"),
            (csrrci(0, csr, 0), "csrrci rd=x0 zimm=0"),
            (csrrw(10, csr, 5), "csrrw rd=x10 rs1=x5"),
            (csrrs(10, csr, 0), "csrrs rd=x10 rs1=x0"),
            (csrrsi(10, csr, 0), "csrrsi rd=x10 zimm=0"),
        ]

    for address in addresses:
        for word, label in forms(address):
            words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
                addi(0x5A, 0, 5),
                csrrw(0, CSR_MSCRATCH, 5),
                addi(0x77, 0, 10),
            ]
            fault_pc = len(words) * 4
            words += [word, addi(99, 0, 11)]
            result = await run_trap_case(dut, words)
            log = check_trap(
                result,
                cause=CAUSE_ILLEGAL,
                mepc=fault_pc,
                tval=word,
            )
            assert log["mscratch"] == 0x5A, (
                f"{label} address {address:#x}: illegal CSR changed mscratch"
            )
            assert result.reg(5) == 0x5A
            assert result.reg(10) == 0x77, (
                f"{label} address {address:#x}: illegal CSR wrote rd"
            )
            assert result.reg(11) == 0
            assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def csr_illegal_overrides_next_pc_fault(dut):
    top_word = csrrs(10, 0xB01, 0)          # unsupported CSR address (reserved 0xB01)
    words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
        addi(0x5A, 0, 5),
        csrrw(0, CSR_MSCRATCH, 5),
        addi(0x77, 0, 10),
        addi(-4, 0, 1),
        srli(1, 1, 32),
        addi(-3, 1, 1),
        jalr(0, 1, 0),
    ]
    result = await run_trap_case(
        dut, words, extra_words={0xFFFFFFFC: top_word}
    )
    log = check_trap(
        result,
        cause=CAUSE_ILLEGAL,
        mepc=0xFFFFFFFC,
        tval=top_word,
    )
    assert log["mscratch"] == 0x5A
    assert result.reg(10) == 0x77
    assert result.reg(1) == 0xFFFFFFFC
    assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def csr_instructions_and_masks_through_core(dut):
    seed: dict[int, int] = {}
    full = 0xFEDCBA9876543210
    seed_word(seed, 0x200, full)
    seed_word(seed, 0x208, MASK64)
    seed_word(seed, 0x210, 0x123456789ABCDEF3)
    seed_word(seed, 0x218, 0x123456789ABCDEF1)
    seed_word(seed, 0x220, 0x123456789ABCDEF7)
    program = [
        i_type(0x200, 0, 3, 1, LOAD),          # x1 = full
        csrrw(0, CSR_MSCRATCH, 1),             # rd=x0 still writes
        csrrs(2, CSR_MSCRATCH, 0),             # x2 = full
        csrrw(3, CSR_MSCRATCH, 0),             # x3 = full, mscratch=0
        csrrs(4, CSR_MSCRATCH, 0),             # x4 = 0
        csrrs(5, CSR_MSCRATCH, 1),             # x5 = 0, mscratch=full
        csrrs(6, CSR_MSCRATCH, 0),             # x6 = full
        csrrc(7, CSR_MSCRATCH, 1),             # x7 = full, mscratch=0
        csrrsi(8, CSR_MSCRATCH, 0),            # x8 = 0, no write
        csrrwi(9, CSR_MSCRATCH, 0x15),         # x9 = 0, mscratch=0x15
        csrrs(10, CSR_MSCRATCH, 0),            # x10 = 0x15
        csrrci(11, CSR_MSCRATCH, 5),           # x11 = 0x15, mscratch=0x10
        csrrs(12, CSR_MSCRATCH, 0),            # x12 = 0x10
        csrrwi(13, CSR_MSCRATCH, 0),           # x13 = 0x10, mscratch=0
        csrrs(14, CSR_MSCRATCH, 0),            # x14 = 0
        i_type(0x208, 0, 3, 15, LOAD),         # x15 = MASK64
        csrrw(0, CSR_MSTATUS, 15),
        csrrs(16, CSR_MSTATUS, 0),             # 0x1888 (MPP fixed, RW bits)
        csrrw(0, CSR_MIE, 15),
        csrrs(17, CSR_MIE, 0),                 # 0x888
        i_type(0x210, 0, 3, 18, LOAD),         # mtvec mode 3 value
        csrrw(0, CSR_MTVEC, 18),
        csrrs(19, CSR_MTVEC, 0),               # mode 2/3 coerced to 0
        i_type(0x218, 0, 3, 20, LOAD),         # mtvec mode 1 value
        csrrw(0, CSR_MTVEC, 20),
        csrrs(21, CSR_MTVEC, 0),               # mode 1 retained
        i_type(0x220, 0, 3, 22, LOAD),         # mepc low bits set
        csrrw(0, CSR_MEPC, 22),
        csrrs(23, CSR_MEPC, 0),                # low 2 bits read zero
        csrrw(0, CSR_MCAUSE, 1),
        csrrs(24, CSR_MCAUSE, 0),
        csrrw(0, CSR_MTVAL, 1),
        csrrs(25, CSR_MTVAL, 0),
        mailbox_store(),
    ]
    result = await run_core(dut, program, seed_memory=seed)
    result.assert_completed()
    assert result.first_command_address == 0
    expected = {
        1: full,
        2: full,
        3: full,
        4: 0,
        5: 0,
        6: full,
        7: full,
        8: 0,
        9: 0,
        10: 0x15,
        11: 0x15,
        12: 0x10,
        13: 0x10,
        14: 0,
        16: MSTATUS_XL_FIXED | 0x007E_19AA,
        17: 0xAAA,
        19: 0x123456789ABCDEF0,
        21: 0x123456789ABCDEF1,
        23: 0x123456789ABCDEF6,
        24: full,
        25: full,
    }
    for index, value in expected.items():
        assert result.reg(index) == value, (
            f"x{index}={result.reg(index):#x}, expected {value:#x}"
        )
    assert result.reg(0) == 0


@cocotb.test()
async def mip_live_and_ignored_write_through_core(dut):
    seed: dict[int, int] = {}
    seed_word(seed, 0x200, MASK64)
    program = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
        i_type(0x200, 0, 3, 2, LOAD),
        csrrs(1, CSR_MIP, 0),
        csrrw(0, CSR_MIP, 2),
        csrrs(3, CSR_MIP, 0),
        mailbox_store(),
    ]
    result = await run_trap_case(
        dut,
        program,
        seed_memory=seed,
        irq_software=1,
        irq_timer=1,
        irq_external=1,
    )
    result.assert_completed()
    assert result.reg(1) == 0x888
    assert result.reg(3) == 0xAAA  # live M pins (0x888) | M-writable S pending (0x222)
    assert read_trap_log(result)["handler_pc"] == 0


@cocotb.test()
async def mtvec_direct_and_vectored_sync_exceptions_use_base(dut):
    for mode in (0, 1):
        handler_addr = RETURN_HANDLER_ADDR
        words = mtvec_setup_words(handler_addr, mode=mode) + [addi(123, 0, 5)]
        fault_pc = len(words) * 4
        words += [ecall(), addi(99, 0, 6)]
        result = await run_trap_case(
            dut,
            words,
            handler_addr=handler_addr,
            handler_words=trap_log_handler_words(),
        )
        log = check_trap(
            result,
            cause=CAUSE_ECALL,
            mepc=fault_pc,
            tval=0,
            handler_addr=handler_addr,
        )
        assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1800)
        assert result.reg(5) == 123
        assert result.reg(6) == 0
        assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def mret_returns_to_continued_program_and_restores_mstatus(dut):
    handler_addr = RETURN_HANDLER_ADDR
    words = mtvec_setup_words(handler_addr)
    words += li_words(1, MSTATUS_MIE_BIT)       # x1 = 8
    words += [csrrs(0, CSR_MSTATUS, 1)]         # MIE=1 (mstatus 0x1808)
    fault_pc = len(words) * 4
    words += [
        ecall(),
        addi(77, 0, 5),
        csrrs(6, CSR_MSTATUS, 0),
        mailbox_store(),
    ]
    result = await run_trap_case(
        dut,
        words,
        handler_addr=handler_addr,
        handler_words=trap_return_handler_words(mepc_delta=4),
    )
    log = check_trap(
        result,
        cause=CAUSE_ECALL,
        mepc=fault_pc,
        tval=0,
        handler_addr=handler_addr,
    )
    assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880), "trap entry must set MPIE=old MIE, MIE=0"
    assert result.reg(5) == 77, "MRET must return to mepc+4 and continue"
    assert result.reg(6) == (MSTATUS_XL_FIXED | 0x0088), (
        "MRET must restore MIE, set MPIE=1, and set MPP=U (0)"
    )
    assert_writes_subset(result, allowed_log_addresses(mailbox=True))


@cocotb.test()
async def mret_out_of_range_target_traps_cause1_without_mret_update(dut):
    words = mtvec_setup_words(TRAP_HANDLER_ADDR)
    words += li_words(1, 0x1880)                # MPIE=1, MIE=0
    words += [csrrw(0, CSR_MSTATUS, 1)]
    words += [addi(1, 0, 2), slli(2, 2, 32)]    # x2 = 0x1_0000_0000
    words += [csrrw(0, CSR_MEPC, 2)]
    mret_pc = len(words) * 4
    words += [0x30200073, addi(99, 0, 6)]       # MRET
    result = await run_trap_case(dut, words)
    log = check_trap(
        result,
        cause=CAUSE_INSN_ACCESS,
        mepc=mret_pc,
        tval=0x100000000,
    )
    assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1800), (
        "trap at MRET must use trap-entry updates, not the MRET mstatus update"
    )
    assert result.reg(6) == 0
    assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def mtvec_invalid_fetch_range_trap_loop_bounded(dut):
    words = [
        addi(1, 0, 1),
        slli(1, 1, 32),                         # x1 = 0x1_0000_0000
        csrrw(0, CSR_MTVEC, 1),                 # invalid direct mtvec base
        ecall(),
        addi(0, 0, 0),
    ]
    bench = CoreBench(dut)
    await bench.reset()
    bench.load_program(words)
    for _ in range(60):
        await bench.step()
        assert int(dut.halt.value) == 0
        assert int(dut.halt_reason.value) == 0
        assert int(dut.halt_pc.value) == 0
        assert int(dut.avm_write.value) == 0
    assert bench.command_log, "core did not fetch its setup program"
    assert all(c[1] == "read" for c in bench.command_log)
    assert [c[2] for c in bench.command_log] == [0, 0, 8, 8], (
        f"unexpected fetch commands after invalid-mtvec trap: {bench.command_log}"
    )
    assert bench.writes == []
    assert bench.completion_write is None


@cocotb.test()
async def branch_and_jump_target_misaligned_cause0_no_link(dut):
    """Under RV64C (IALIGN=16), 2-byte targets are valid; out-of-range targets trap cause 1."""
    # JAL target at +2 (halfword-aligned) succeeds and executes compressed c.addi + mailbox!
    # Put c.addi x5, 5 (0x0295) at offset +2, then jal to mailbox helper at 0x80.
    c_addi_x5_5 = 0x0295
    c_nop = 0x0001
    # Place: [0x00] jal x5, +6 (jumps to 0x06), [0x04] c.nop, [0x06] c.addi x6, 9 (0x0325), [0x08] mailbox_store
    prog_bytes = bytearray()
    prog_bytes += jal(6, 5).to_bytes(4, "little")       # 0x00..0x03: x5 = 4, pc -> 0x06
    prog_bytes += c_nop.to_bytes(2, "little")           # 0x04..0x05: skipped
    prog_bytes += (0x0325).to_bytes(2, "little")        # 0x06..0x07: c.addi x6, 9
    prog_bytes += mailbox_store().to_bytes(4, "little") # 0x08..0x0b
    result = await run_core(dut, [], program_bytes=bytes(prog_bytes))
    result.assert_completed()
    assert result.reg(5) == 4 and result.reg(6) == 9

    # JALR clears bit 0 (0x17 -> 0x16, halfword-aligned) and lands cleanly!
    prog2 = bytearray()
    prog2 += addi(0x17, 0, 1).to_bytes(4, "little")      # 0x00
    prog2 += jalr(0, 1, 5).to_bytes(4, "little")         # 0x04: x5=8, pc -> 0x16
    while len(prog2) < 0x16:
        prog2 += c_nop.to_bytes(2, "little")
    prog2 += (0x0331).to_bytes(2, "little")              # 0x16: c.addi x6, 12
    prog2 += mailbox_store().to_bytes(4, "little")       # 0x18
    result = await run_core(dut, [], program_bytes=bytes(prog2))
    result.assert_completed()
    assert result.reg(5) == 8 and result.reg(6) == 12

    # JALR to out-of-range 0x8000_0000_0000_0003 clears bit 0 -> 0x8000_0000_0000_0002
    # (halfword-aligned, out of 32-bit physical space) -> traps cause 1 with link preserved.
    words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
        addi(77, 0, 5),
        addi(1, 0, 1),
        slli(1, 1, 63),
        addi(3, 1, 1),                          # 0x8000000000000003
    ]
    fault_pc = len(words) * 4
    words.append(jalr(0, 1, 5))                 # clears bit 0 -> 0x8000000000000002
    result = await run_trap_case(dut, words)
    check_trap(
        result,
        cause=CAUSE_INSN_ACCESS,
        mepc=fault_pc,
        tval=0x8000000000000002,
    )
    assert result.reg(5) == 77


@cocotb.test()
async def branch_and_jump_target_out_of_range_cause1_no_link(dut):
    # JAL with negative offset wraps outside the 32-bit physical space.
    words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [addi(77, 0, 5)]
    fault_pc = len(words) * 4
    words.append(jal(-16, 5))
    result = await run_trap_case(dut, words)
    check_trap(
        result,
        cause=CAUSE_INSN_ACCESS,
        mepc=fault_pc,
        tval=(fault_pc - 16) & MASK64,
    )
    assert result.reg(5) == 77

    # Taken branch negative offset wraps out of range.
    words = mtvec_setup_words(TRAP_HANDLER_ADDR)
    fault_pc = len(words) * 4
    words.append(b_type(-4096, 0, 0, 0))        # beq x0, x0, -4096
    result = await run_trap_case(dut, words)
    check_trap(
        result,
        cause=CAUSE_INSN_ACCESS,
        mepc=fault_pc,
        tval=(fault_pc - 4096) & MASK64,
    )

    # JALR target out of range after clearing bit 0; mtval is the cleared target.
    words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
        addi(77, 0, 5),
        addi(1, 0, 1),
        slli(1, 1, 63),
        addi(1, 1, 1),                          # 0x8000000000000001
    ]
    fault_pc = len(words) * 4
    words.append(jalr(0, 1, 5))
    result = await run_trap_case(dut, words)
    check_trap(
        result,
        cause=CAUSE_INSN_ACCESS,
        mepc=fault_pc,
        tval=0x8000000000000000,
    )
    assert result.reg(5) == 77


@cocotb.test()
async def next_pc_overflow_traps_cause1_before_commit(dut):
    seed: dict[int, int] = {}
    seed_word(seed, 0x300, 0x1122334455667788)
    seed_word(seed, 0x308, 0x99AABBCCDDEEFF00)
    prefix = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
        addi(90, 0, 8),                         # x8 sentinel
        addi(77, 0, 10),                        # x10 sentinel
        addi(66, 0, 5),                         # x5 store source sentinel
        addi(-4, 0, 1),
        srli(1, 1, 32),
        addi(-3, 1, 1),                         # x1 = 0xFFFFFFFC
        jalr(0, 1, 0),
    ]
    cases = [
        ("alu", addi(55, 0, 8)),
        ("mul", r_type(1, 5, 5, 0, 8, 0x33)),
        ("div", r_type(1, 5, 5, 4, 8, 0x33)),
        ("mulw", r_type(1, 5, 5, 0, 8, 0x3B)),
        ("divw", r_type(1, 5, 5, 4, 8, 0x3B)),
        ("fence", fence()),
        ("fence.i", fence_i()),
        ("load", i_type(0x300, 0, 3, 10, LOAD)),
        ("store", s_type(0x300, 5, 0, 3)),
        ("untaken-branch", b_type(8, 0, 0, 1)),  # bne x0, x0, +8
        ("csr", csrrw(10, CSR_MSCRATCH, 5)),
    ]
    for name, top_word in cases:
        result = await run_trap_case(
            dut,
            prefix,
            extra_words={0xFFFFFFFC: top_word},
            seed_memory=dict(seed),
        )
        log = check_trap(
            result,
            cause=CAUSE_INSN_ACCESS,
            mepc=0xFFFFFFFC,
            tval=0x100000000,
        )
        assert result.reg(1) == 0xFFFFFFFC
        assert result.reg(5) == 66
        assert result.reg(8) == 90, f"{name}: ALU destination changed"
        assert result.reg(10) == 77, f"{name}: destination changed"
        assert log["mscratch"] == 0, f"{name}: CSR commit happened at PC overflow"
        assert result.memory.word(0x300, 8) == 0x1122334455667788, (
            f"{name}: unexpected data write"
        )
        assert result.memory.word(0x308, 8) == 0x99AABBCCDDEEFF00
        assert not any(c[2] == 0x300 for c in result.command_log), (
            f"{name}: forbidden data bus command at 0x300: {result.command_log}"
        )
        assert not any(address == 0x300 for _, address, _, _ in result.writes)
        assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def misaligned_loads_and_stores_cause4_and_cause6_no_bus_command(dut):
    seed: dict[int, int] = {}
    seed_word(seed, 0x300, 0x1122334455667788)
    seed_word(seed, 0x308, 0x99AABBCCDDEEFF00)
    load_cases = [
        (0x301, 1, "lh"),
        (0x302, 2, "lw"),
        (0x304, 3, "ld"),
    ]
    for address, funct3, name in load_cases:
        words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
            addi(address, 0, 2),
            addi(77, 0, 10),
        ]
        fault_pc = len(words) * 4
        words.append(i_type(0, 2, funct3, 10, LOAD))
        result = await run_trap_case(
            dut, words, seed_memory=dict(seed)
        )
        check_trap(
            result,
            cause=CAUSE_LOAD_MISALIGNED,
            mepc=fault_pc,
            tval=address,
        )
        assert result.reg(2) == address
        assert result.reg(10) == 77, f"{name}: faulting load wrote rd"
        assert not any(c[2] == 0x300 for c in result.command_log), (
            f"{name}: misaligned load issued a bus command: {result.command_log}"
        )
        assert result.memory.word(0x300, 8) == 0x1122334455667788
        assert result.memory.word(0x308, 8) == 0x99AABBCCDDEEFF00
        assert_writes_subset(result, allowed_log_addresses())

    store_cases = [
        (0x301, 1, "sh"),
        (0x302, 2, "sw"),
        (0x304, 3, "sd"),
    ]
    for address, funct3, name in store_cases:
        words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
            addi(address, 0, 2),
            addi(66, 0, 5),
        ]
        fault_pc = len(words) * 4
        words.append(s_type(0, 5, 2, funct3))
        result = await run_trap_case(
            dut, words, seed_memory=dict(seed)
        )
        check_trap(
            result,
            cause=CAUSE_STORE_MISALIGNED,
            mepc=fault_pc,
            tval=address,
        )
        assert result.reg(2) == address
        assert result.reg(5) == 66
        assert not any(c[2] == 0x300 for c in result.command_log), (
            f"{name}: misaligned store issued a bus command: {result.command_log}"
        )
        assert result.memory.word(0x300, 8) == 0x1122334455667788
        assert result.memory.word(0x308, 8) == 0x99AABBCCDDEEFF00
        assert not any(address == 0x300 for _, address, _, _ in result.writes)
        assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def out_of_range_loads_and_stores_cause5_and_cause7_no_bus_command(dut):
    for address, extra_addr in ((0x100000000, False), (0x100000003, True)):
        for is_load in (True, False):
            words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
                addi(1, 0, 2),
                slli(2, 2, 32),
            ]
            if extra_addr:
                words.append(addi(3, 2, 2))
            words += [addi(77, 0, 10), addi(66, 0, 5)]
            fault_pc = len(words) * 4
            if is_load:
                words.append(i_type(0, 2, 3, 10, LOAD))
                cause = CAUSE_LOAD_ACCESS
            else:
                words.append(s_type(0, 5, 2, 3))
                cause = CAUSE_STORE_ACCESS
            result = await run_trap_case(dut, words)
            check_trap(
                result,
                cause=cause,
                mepc=fault_pc,
                tval=address,
            )
            assert result.reg(2) == address
            assert result.reg(10) == 77
            assert result.reg(5) == 66
            # The truncated low-32-bit word address is 0; only the two fetches
            # from instruction word 0 may read it, and nothing may write it.
            read_zero = [
                c for c in result.command_log if c[1] == "read" and c[2] == 0
            ]
            assert len(read_zero) == 2, (
                f"out-of-range access issued a data bus command: {result.command_log}"
            )
            assert not any(
                direction == "write" and addr == 0
                for _, direction, addr, _, _ in result.command_log
            )
            assert not any(addr == 0 for _, addr, _, _ in result.writes)
            assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def trap_entry_csrs_and_mstatus_observable(dut):
    seed: dict[int, int] = {}
    sentinel = 0x1122334455667788
    seed_word(seed, 0x200, sentinel)
    words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
        i_type(0x200, 0, 3, 1, LOAD),           # x1 = mscratch sentinel
        csrrw(0, CSR_MSCRATCH, 1),
    ]
    words += li_words(2, 0x888)
    words += [csrrw(0, CSR_MIE, 2)]
    words += li_words(3, MSTATUS_MIE_BIT)
    words += [csrrs(0, CSR_MSTATUS, 3)]         # MIE=1
    fault_pc = len(words) * 4
    words += [ecall(), addi(99, 0, 6)]
    result = await run_trap_case(dut, words, seed_memory=seed)
    log = check_trap(
        result,
        cause=CAUSE_ECALL,
        mepc=fault_pc,
        tval=0,
    )
    assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880), "trap entry must clear MIE and set MPIE"
    assert log["mie"] == 0x888, "trap entry must preserve mie"
    assert log["mscratch"] == sentinel, "trap entry must preserve mscratch"
    assert result.reg(6) == 0
    assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def handler_fixes_misaligned_load_and_returns(dut):
    handler_addr = RETURN_HANDLER_ADDR
    seed: dict[int, int] = {}
    seed_word(seed, 0x300, 0x1122334455667788)
    words = mtvec_setup_words(handler_addr) + [
        addi(0x301, 0, 2),
        addi(77, 0, 10),
    ]
    fault_pc = len(words) * 4
    words += [
        i_type(0, 2, 1, 10, LOAD),              # lh x10, 0(x2), misaligned
        addi(99, 0, 11),                        # resumed after mepc+4
        csrrs(12, CSR_MSTATUS, 0),
        mailbox_store(),
    ]
    result = await run_trap_case(
        dut,
        words,
        handler_addr=handler_addr,
        handler_words=trap_return_handler_words(mepc_delta=4),
        seed_memory=seed,
    )
    log = check_trap(
        result,
        cause=CAUSE_LOAD_MISALIGNED,
        mepc=fault_pc,
        tval=0x301,
        handler_addr=handler_addr,
    )
    assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1800)
    assert result.reg(10) == 77, "faulting load must not write rd"
    assert result.reg(11) == 99, "handler must return to mepc+4"
    assert result.reg(12) == (MSTATUS_XL_FIXED | 0x0080), (
        "MRET must set MPIE=1, restore MIE, and set MPP=U (0)"
    )
    assert not any(c[2] == 0x300 for c in result.command_log)
    assert result.memory.word(0x300, 8) == 0x1122334455667788
    assert_writes_subset(result, allowed_log_addresses())


@cocotb.test()
async def legacy_status_inactive_through_trap_handler_cycles(dut):
    words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [ecall()]
    extra = _handler_extra(None, TRAP_HANDLER_ADDR, None)
    bench = CoreBench(dut)
    await bench.reset()
    bench.load_program(words)
    for address, word in extra.items():
        bench.load_program([word], base=address)
    completed = False
    for _ in range(2000):
        completed = await bench.step()
        assert int(dut.halt.value) == 0
        assert int(dut.halt_reason.value) == 0
        assert int(dut.halt_pc.value) == 0
        if completed:
            break
    assert completed, "expected trap handler to write mailbox"
    assert bench.memory.word(LOG_BASE, 8) == CAUSE_ECALL
    assert bench.memory.word(LOG_BASE + 8, 8) == (len(words) - 1) * 4


@cocotb.test()
async def machine_info_csrs_misa_and_readonly_write_traps(dut):
    """Whole-core M-mode reads of 0xF11..0xF15 + misa, misa ignored writes, and RO write traps."""
    # Part 1: M-mode reads of all five Machine Information CSRs + misa, plus
    # legal (ignored) writes to misa using all six Zicsr operations.
    words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
        csrrs(1, CSR_MVENDORID, 0),    # x1 = mvendorid (0)
        csrrs(2, CSR_MARCHID, 0),      # x2 = marchid (0)
        csrrs(3, CSR_MIMPID, 0),       # x3 = mimpid (0x0001_0000)
        csrrs(4, CSR_MHARTID, 0),      # x4 = mhartid (0)
        csrrs(5, CSR_MCONFIGPTR, 0),   # x5 = mconfigptr (0)
        csrrs(6, CSR_MISA, 0),         # x6 = misa (0x8000_0000_0010_1100)
        csrrc(7, CSR_MIMPID, 0),       # csrrc with rs1=x0 is pure read
        csrrsi(8, CSR_MIMPID, 0),      # csrrsi with zimm=0 is pure read
        csrrci(9, CSR_MIMPID, 0),      # csrrci with zimm=0 is pure read
        # Attempt writes to misa (MRW): must not trap, must leave misa intact.
        addi(-1, 0, 15),               # x15 = -1
        csrrw(10, CSR_MISA, 0),        # clear all bits attempt; x10 = old misa
        csrrs(11, CSR_MISA, 15),       # set all bits attempt; x11 = misa
        csrrc(12, CSR_MISA, 15),       # clear all bits attempt; x12 = misa
        csrrwi(0, CSR_MISA, 0),        # rd=x0 write 0 attempt
        csrrsi(13, CSR_MISA, 31),      # set imm attempt; x13 = misa
        csrrci(14, CSR_MISA, 31),      # clear imm attempt; x14 = misa
        csrrs(16, CSR_MISA, 0),        # final read of misa
        mailbox_store(),
    ]
    result = await run_trap_case(dut, words)
    log = read_trap_log(result, LOG_BASE)
    assert log["handler_pc"] == 0, f"unexpected trap on legal info/misa CSR ops: {log}"
    assert result.reg(1) == MVENDORID_VALUE
    assert result.reg(2) == MARCHID_VALUE
    assert result.reg(3) == MIMPID_VALUE == 0x0000_0000_0001_0000
    assert result.reg(4) == MHARTID_VALUE
    assert result.reg(5) == MCONFIGPTR_VALUE
    assert result.reg(6) == MISA_VALUE == 0x8000_0000_0014_1105
    assert result.reg(7) == MIMPID_VALUE
    assert result.reg(8) == MIMPID_VALUE
    assert result.reg(9) == MIMPID_VALUE
    for reg_idx in (10, 11, 12, 13, 14, 16):
        assert result.reg(reg_idx) == MISA_VALUE, (
            f"x{reg_idx}={result.reg(reg_idx):#x} != misa {MISA_VALUE:#x}"
        )

    # Part 2: Every write attempt to a read-only CSR (csr[11:10] == 2'b11) must
    # trap Illegal Instruction (cause 2, mtval=instr, mepc=fault_pc) without
    # modifying rd — including csrrs/csrrc with rs1=t0 when runtime t0 == 0!
    ro_cases = [
        (csrrs(10, CSR_MHARTID, 5), "csrrs x10, mhartid, t0 (t0==0)"),
        (csrrc(10, CSR_MIMPID, 5), "csrrc x10, mimpid, t0 (t0==0)"),
        (csrrs(10, CSR_MCONFIGPTR, 5), "csrrs x10, mconfigptr, t0 (t0==0)"),
        (csrrw(0, CSR_MHARTID, 0), "csrrw x0, mhartid, x0"),
        (csrrw(10, CSR_MIMPID, 0), "csrrw x10, mimpid, x0"),
        (csrrwi(0, CSR_MHARTID, 0), "csrrwi x0, mhartid, 0"),
        (csrrwi(10, CSR_MVENDORID, 0), "csrrwi x10, mvendorid, 0"),
        (csrrsi(10, CSR_MHARTID, 1), "csrrsi x10, mhartid, 1"),
        (csrrci(10, CSR_MARCHID, 1), "csrrci x10, marchid, 1"),
    ]
    for word, label in ro_cases:
        words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
            addi(0, 0, 5),       # t0 (x5) = 0 at runtime!
            addi(0x77, 0, 10),   # sentinel in rd (x10)
        ]
        fault_pc = len(words) * 4
        words += [word, addi(99, 0, 11)]
        result = await run_trap_case(dut, words)
        check_trap(
            result,
            cause=CAUSE_ILLEGAL,
            mepc=fault_pc,
            tval=word,
        )
        assert result.reg(10) == 0x77, f"{label}: illegal RO CSR write modified rd"
        assert result.reg(11) == 0, f"{label}: executed past faulting RO CSR write"
        assert_writes_subset(result, allowed_log_addresses())
