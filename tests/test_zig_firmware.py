"""Host tests for the migrated Zig soft-core firmware configuration and audit."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from pybuild.config.project import load_project
from pybuild.mapgen import (
    render_linker_fragment,
    render_platform_json,
    render_platform_zig,
)
from sw.tools.check_rv64i import (
    ELFCLASS64,
    ELFDATA2LSB,
    ELF_MAGIC,
    EM_RISCV,
    SHF_ALLOC,
    SHF_EXECINSTR,
    SHF_WRITE,
    SHT_NOBITS,
    SHT_PROGBITS,
    SHT_SYMTAB,
    UnsupportedInstruction,
    _Elf,
    audit_elf,
    decode_compressed_instruction,
    decode_instruction,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestZigFirmwareConfig:
    def test_rv64_images_target_only_rv64i_base_policies(self) -> None:
        project = load_project(REPO_ROOT)
        for cfg in (
            project.rv64_bringup,
            project.bootloader,
            project.payload,
            project.uart_payload,
            project.umode_payload,
            project.uart_rx_probe,
        ):
            assert cfg is not None
            assert cfg.target == "riscv64-freestanding"
            assert cfg.cpu == "baseline_rv64-c-m-a-f-d-zaamo-zalrsc-zca-zmmul"
            assert cfg.optimize == "ReleaseSmall"
        assert project.bootloader.code_model == "default"
        assert project.bootloader.region_base == 0x0
        assert project.bootloader.region_size == 0x4000
        assert project.bootloader.hex_pad_words == 4096
        for cfg in (
            project.payload,
            project.uart_payload,
            project.umode_payload,
            project.uart_rx_probe,
        ):
            assert cfg is not None
            assert cfg.code_model == "medium"
            assert cfg.region_base == 0x8000_0000
            assert cfg.region_size == 0x0400_0000

    def test_firmware_toolchain_policy(self) -> None:
        installer = (REPO_ROOT / "toolchain/install-zig.sh").read_text()
        assert "0.17.1" in installer
        rust_installer = (REPO_ROOT / "toolchain/install-rust.sh").read_text()
        assert "armv7-unknown-linux-musleabihf" in rust_installer

    def test_zig_project_and_sim_test_inputs_exist(self) -> None:
        project = load_project(REPO_ROOT)
        cfg = project.uart_payload
        for path in (
            cfg.source, cfg.linker_script, cfg.bin2hex, cfg.library_root,
            *cfg.library_sources,
        ):
            assert (REPO_ROOT / str(path)).is_file(), path
        # Generated views under build/generated/ are produced by the Ninja
        # `register-map` edge rather than checked into a fresh checkout.
        assert tuple(str(p) for p in cfg.generated_inputs) == (
            "build/generated/ingrid_platform.zig",
            "build/generated/ingrid_platform.ld",
            "build/generated/ingrid_platform.json",
        )
        assert project.hello.source == Path("sw/hello/hello.zig")
        assert (REPO_ROOT / str(project.hello.source)).is_file()
        assert "test_ingrid_boot_slice_zig_uart" in {
            name for name, _ in project.sim.spade_tests
        }
        assert (
            REPO_ROOT / "sim/test/test_ingrid_boot_slice_zig_uart.py"
        ).is_file()
        umode = project.umode_payload
        for path in (
            umode.source, umode.linker_script, umode.bin2hex,
            umode.library_root, *umode.library_sources,
        ):
            assert (REPO_ROOT / str(path)).is_file(), path
        assert tuple(str(p) for p in umode.generated_inputs) == (
            "build/generated/ingrid_platform.zig",
            "build/generated/ingrid_platform.ld",
            "build/generated/ingrid_platform.json",
        )
        assert "test_ingrid_boot_slice_umode" in {
            name for name, _ in project.sim.spade_tests
        }
        assert (
            REPO_ROOT / "sim/test/test_ingrid_boot_slice_umode.py"
        ).is_file()


class TestIngridIsaWhitelist:
    @pytest.mark.parametrize(
        ("word", "mnemonic"),
        [
            (0x00000013, "addi"),
            (0x00A50533, "add"),
            (0x40A50533, "sub"),
            (0x0000006F, "jal"),
            (0x00008067, "jalr"),
            (0x00000073, "ecall"),
            (0x00100073, "ebreak"),
            (0x30200073, "mret"),
            (0x10200073, "sret"),
            (0x10500073, "wfi"),
            (0x0000000F, "fence"),
            (0x0000100F, "fence.i"),
            (0xFFF1908F, "fence.i"),
            # Zicbom + Zicboz v1.0 (`cbo.inval`, `cbo.clean`, `cbo.flush`, `cbo.zero`, rd=0).
            (0x0005200F, "cbo.inval"),
            (0x0015200F, "cbo.clean"),
            (0x0025200F, "cbo.flush"),
            (0x0045200F, "cbo.zero"),
            # Zicond v1.0 (`czero.eqz`, `czero.nez`).
            (0x0EC5D533, "czero.eqz"),
            (0x0EC5F533, "czero.nez"),
            (0x30001573, "csrrw"),
            (0x30002573, "csrrs"),
            # S-mode CSRs (`sstatus=0x100`, `stvec=0x105`, `senvcfg=0x10A`, `stimecmp=0x14D`, `satp=0x180`).
            (0x10002573, "csrrs"),
            (0x10501573, "csrrw"),
            (0x10A02573, "csrrs"),
            (0x14D01573, "csrrw"),
            (0x14D02573, "csrrs"),
            (0x18002573, "csrrs"),
            # Delegation, envcfg & machine ID CSRs (`medeleg=0x302`, `mideleg=0x303`, `menvcfg=0x30A`, `mhartid=0xF14`).
            (0x30201573, "csrrw"),
            (0x30301573, "csrrw"),
            (0x30A01573, "csrrw"),
            (0xF1402573, "csrrs"),
            # Zicntr CSRs (`mcounteren=0x306`, `scounteren=0x106`, `mcountinhibit=0x320`,
            # `mcycle=0xB00`, `minstret=0xB02`, `cycle=0xC00`, `time=0xC01`, `instret=0xC02`).
            (0x30601573, "csrrw"),
            (0x10601573, "csrrw"),
            (0x32001573, "csrrw"),
            (0xB0002573, "csrrs"),
            (0xB0202573, "csrrs"),
            (0xC0002573, "csrrs"),
            (0xC0102573, "csrrs"),
            (0xC0202573, "csrrs"),
            # Zihpm hardwired-zero CSRs (`mhpmevent3/31`, `mhpmcounter3/31`, `hpmcounter3/31`).
            (0x32302573, "csrrs"),
            (0x33F02573, "csrrs"),
            (0xB0302573, "csrrs"),
            (0xB1F02573, "csrrs"),
            (0xC0302573, "csrrs"),
            (0xC1F02573, "csrrs"),
            # Zimop (`mop.r.0`, `mop.r.31`, `mop.rr.0`, `mop.rr.7`).
            (0x81C342F3, "mop.r.0"),
            (0xCDF342F3, "mop.r.31"),
            (0x827342F3, "mop.rr.0"),
            (0xCE7342F3, "mop.rr.7"),
            # Sv39 TLB invalidation (`sfence.vma` with rd=0).
            (0x12000073, "sfence.vma"),
            (0x12208073, "sfence.vma"),
        ],
    )
    def test_supported_rv64i_and_documented_system_ops(
        self, word: int, mnemonic: str
    ) -> None:
        assert decode_instruction(word) == mnemonic

    @pytest.mark.parametrize(
        "word",
        [
            # The core has no compressed-instruction support.
            0x00000001,
            # M-extension multiply (funct7=1 on OP).
            (1 << 25) | (1 << 7) | (2 << 15) | (3 << 20) | 0x33,
            # A-extension atomic opcode.
            0x0000002F,
            # F/D floating-point opcode.
            0x00000053,
            # Reserved MISC-MEM funct3=3 (only FENCE=0, FENCE.I=1, and Zicbom/Zicboz CBO=2 are supported).
            0x0000300F,
            # Reserved CBO imm12 and rd!=0 CBO (including cbo.zero rd!=0) are rejected.
            0x0035200F,
            0x0055200F,
            0x0005208F,
            0x0015208F,
            0x0025208F,
            0x0045208F,
            # Zicond reserved funct3 under OP funct7=0x07 and OP-32 funct7=0x07 are rejected.
            0x0EC58533,
            0x0EC5E533,
            0x0EC5D53B,
            0x0EC5F53B,
            # SFENCE.VMA requires rd=0; rd!=0 and SINVAL.VMA stay rejected.
            0x120000F3,
            0x16000073,
            # Non-Zimop SYSTEM funct3=100 encodings stay rejected.
            0x01C342F3,
            0x818342F3,
            0xA1C342F3,
            # Adjacent HPM gaps & RV32 *h high-half counters are rejected.
            (0x321 << 20) | (2 << 12) | (10 << 7) | 0x73,
            (0x322 << 20) | (2 << 12) | (10 << 7) | 0x73,
            (0xB01 << 20) | (2 << 12) | (10 << 7) | 0x73,
            (0xB20 << 20) | (2 << 12) | (10 << 7) | 0x73,
            (0xC20 << 20) | (2 << 12) | (10 << 7) | 0x73,
            (0xB80 << 20) | (2 << 12) | (10 << 7) | 0x73,
            (0xB83 << 20) | (2 << 12) | (10 << 7) | 0x73,
            (0xC80 << 20) | (2 << 12) | (10 << 7) | 0x73,
            (0xC83 << 20) | (2 << 12) | (10 << 7) | 0x73,
            # RV32 Sstc stimecmph (0x15D) stays unsupported on RV64.
            (0x15D << 20) | (2 << 12) | (10 << 7) | 0x73,
            # CSR address outside the implemented machine/supervisor CSRs.
            (0x7C0 << 20) | (2 << 12) | (1 << 7) | 0x73,
        ],
    )
    def test_unsupported_extensions_and_encodings_rejected(self, word: int) -> None:
        with pytest.raises(UnsupportedInstruction):
            decode_instruction(word)

    def test_built_payload_passes_full_elf_audit_if_present(self) -> None:
        project = load_project(REPO_ROOT)
        cfg = project.uart_payload
        elf = REPO_ROOT / str(cfg.elf)
        if not elf.is_file():
            pytest.skip("run `uv run ingrid build firmware` first")
        platform = json.loads(
            (REPO_ROOT / "build/generated/ingrid_platform.json").read_text()
        )
        report = audit_elf(elf, platform, REPO_ROOT / str(cfg.bin), kind="payload")
        assert "ISA audit: PASS" in report
        assert "_start" in report

    def test_built_umode_payload_passes_full_elf_audit_if_present(self) -> None:
        project = load_project(REPO_ROOT)
        cfg = project.umode_payload
        elf = REPO_ROOT / str(cfg.elf)
        if not elf.is_file():
            pytest.skip("run `uv run ingrid build firmware` first")
        platform = json.loads(
            (REPO_ROOT / "build/generated/ingrid_platform.json").read_text()
        )
        report = audit_elf(elf, platform, REPO_ROOT / str(cfg.bin), kind="payload")
        assert "ISA audit: PASS" in report
        assert "_start" in report

    def test_built_bootloader_passes_full_elf_audit_if_present(self) -> None:
        project = load_project(REPO_ROOT)
        cfg = project.bootloader
        elf = REPO_ROOT / str(cfg.elf)
        if not elf.is_file():
            pytest.skip("run `uv run ingrid build firmware` first")
        platform = json.loads(
            (REPO_ROOT / "build/generated/ingrid_platform.json").read_text()
        )
        bin_path = REPO_ROOT / str(cfg.bin)
        report = audit_elf(elf, platform, bin_path, kind="bootloader")
        assert "ISA audit: PASS" in report
        assert "__bss_start" in report
        assert "__bss_end" in report
        # Resident bootloader + M-mode monitor must leave >= 2 KiB M-stack
        # inside the 16 KiB boot slice (`0x0000..0x3800`, 14 KiB max).
        assert bin_path.stat().st_size <= (14 * 1024)

    @pytest.mark.parametrize("payload_name", ["payload", "uart_rx_probe"])
    def test_built_ddr_payloads_pass_full_elf_audit_if_present(
        self, payload_name: str
    ) -> None:
        project = load_project(REPO_ROOT)
        cfg = getattr(project, payload_name)
        assert cfg is not None
        elf = REPO_ROOT / str(cfg.elf)
        if not elf.is_file():
            pytest.skip("run `uv run ingrid build firmware` first")
        platform = json.loads(
            (REPO_ROOT / "build/generated/ingrid_platform.json").read_text()
        )
        report = audit_elf(elf, platform, REPO_ROOT / str(cfg.bin), kind="payload")
        assert "ISA audit: PASS" in report
        assert "entry: 0x80000000" in report


def _build_synthetic_bootloader_elf(
    *,
    writable_sec_name: str | None = None,
    writable_sec_bytes: bytes = b"",
    bss_size: int = 0,
) -> bytes:
    """Build a minimal valid 64-bit little-endian RISC-V ELF for audit tests."""
    # Single legal RV64I NOP (addi x0, x0, 0) in .text.entry at address 0x0.
    text_bytes = struct.pack("<I", 0x00000013)

    shstrtab = bytearray(b"\x00")
    strtab = bytearray(b"\x00")

    def add_str(buf: bytearray, text: str) -> int:
        off = len(buf)
        buf.extend(text.encode("ascii") + b"\x00")
        return off

    # Build section payloads and descriptors (section 0 is SHT_NULL).
    sections: list[dict] = [
        {
            "name_off": 0, "type": 0, "flags": 0, "addr": 0,
            "data": b"", "size": 0, "link": 0, "info": 0,
            "align": 0, "entsize": 0,
        }
    ]
    next_addr = 0
    sections.append(
        {
            "name_off": add_str(shstrtab, ".text.entry"),
            "type": SHT_PROGBITS,
            "flags": SHF_ALLOC | SHF_EXECINSTR,
            "addr": next_addr,
            "data": text_bytes,
            "size": len(text_bytes),
            "link": 0,
            "info": 0,
            "align": 4,
            "entsize": 0,
        }
    )
    next_addr += len(text_bytes)

    if writable_sec_name is not None:
        next_addr = (next_addr + 7) & ~7
        sections.append(
            {
                "name_off": add_str(shstrtab, writable_sec_name),
                "type": SHT_PROGBITS,
                "flags": SHF_ALLOC | SHF_WRITE,
                "addr": next_addr,
                "data": writable_sec_bytes,
                "size": len(writable_sec_bytes),
                "link": 0,
                "info": 0,
                "align": 8,
                "entsize": 0,
            }
        )
        next_addr += len(writable_sec_bytes)

    bss_start = (next_addr + 7) & ~7
    bss_end = bss_start + bss_size
    if bss_size > 0:
        sections.append(
            {
                "name_off": add_str(shstrtab, ".bss"),
                "type": SHT_NOBITS,
                "flags": SHF_ALLOC | SHF_WRITE,
                "addr": bss_start,
                "data": b"",
                "size": bss_size,
                "link": 0,
                "info": 0,
                "align": 8,
                "entsize": 0,
            }
        )
    bootloader_end = bss_end

    # Symbols: STN_UNDEF + _start, __bss_start, __bss_end, _bootloader_end.
    sym_entries = [struct.pack("<IBBHQQ", 0, 0, 0, 0, 0, 0)]
    for sym_name, sym_val in (
        ("_start", 0),
        ("__bss_start", bss_start),
        ("__bss_end", bss_end),
        ("_bootloader_end", bootloader_end),
    ):
        sym_entries.append(
            struct.pack("<IBBHQQ", add_str(strtab, sym_name), 0x12, 0, 1, sym_val, 0)
        )
    symtab_bytes = b"".join(sym_entries)

    strtab_idx = len(sections) + 1
    shstrtab_idx = len(sections) + 2
    sections.append(
        {
            "name_off": add_str(shstrtab, ".symtab"),
            "type": SHT_SYMTAB,
            "flags": 0,
            "addr": 0,
            "data": symtab_bytes,
            "size": len(symtab_bytes),
            "link": strtab_idx,
            "info": 1,
            "align": 8,
            "entsize": 24,
        }
    )
    sections.append(
        {
            "name_off": add_str(shstrtab, ".strtab"),
            "type": 3,  # SHT_STRTAB
            "flags": 0,
            "addr": 0,
            "data": bytes(strtab),
            "size": len(strtab),
            "link": 0,
            "info": 0,
            "align": 1,
            "entsize": 0,
        }
    )
    shstrtab_name_off = add_str(shstrtab, ".shstrtab")
    sections.append(
        {
            "name_off": shstrtab_name_off,
            "type": 3,  # SHT_STRTAB
            "flags": 0,
            "addr": 0,
            "data": bytes(shstrtab),
            "size": len(shstrtab),
            "link": 0,
            "info": 0,
            "align": 1,
            "entsize": 0,
        }
    )

    body = bytearray(64)  # Reserve 64-byte ELF64 header
    shdrs = bytearray()
    for sec in sections:
        if sec["type"] in (0, SHT_NOBITS):
            sec_off = 0
        else:
            sec_off = len(body)
            body.extend(sec["data"])
        shdrs.extend(
            struct.pack(
                "<IIQQQQIIQQ",
                sec["name_off"],
                sec["type"],
                sec["flags"],
                sec["addr"],
                sec_off,
                sec["size"],
                sec["link"],
                sec["info"],
                sec["align"],
                sec["entsize"],
            )
        )
    e_shoff = len(body)
    body.extend(shdrs)

    e_ident = ELF_MAGIC + bytes([ELFCLASS64, ELFDATA2LSB, 1]) + bytes(9)
    header = struct.pack(
        "<16sHHIQQQIHHHHHH",
        e_ident,
        2,  # ET_EXEC
        EM_RISCV,
        1,  # EV_CURRENT
        0,  # e_entry
        0,  # e_phoff
        e_shoff,
        0,  # e_flags
        64,  # e_ehsize
        0,  # e_phentsize
        0,  # e_phnum
        64,  # e_shentsize
        len(sections),
        shstrtab_idx,
    )
    body[0:64] = header
    return bytes(body)


class TestBootloaderWarmRestartAudit:
    _PLATFORM = {
        "bram": {"base": 0x0, "size": 0x8000},
        "boot": {"base": 0x0, "size": 0x4000},
        "ram": {"base": 0x0, "size": 0x8000},
    }

    def test_bootloader_without_writable_progbits_passes(self, tmp_path: Path) -> None:
        elf_path = tmp_path / "clean_boot.elf"
        elf_path.write_bytes(_build_synthetic_bootloader_elf(bss_size=16))
        report = audit_elf(elf_path, self._PLATFORM, kind="bootloader")
        assert "ISA audit: PASS" in report
        assert "__bss_start: 0x8" in report
        assert "__bss_end: 0x18" in report

    @pytest.mark.parametrize("sec_name", [".data", ".sdata"])
    def test_bootloader_with_nonempty_writable_progbits_is_rejected(
        self, tmp_path: Path, sec_name: str
    ) -> None:
        elf_path = tmp_path / "dirty_boot.elf"
        elf_path.write_bytes(
            _build_synthetic_bootloader_elf(
                writable_sec_name=sec_name,
                writable_sec_bytes=b"\x01\x02\x03\x04\x05\x06\x07\x08",
            )
        )
        with pytest.raises(ValueError, match="writable PROGBITS"):
            audit_elf(elf_path, self._PLATFORM, kind="bootloader")


def _build_synthetic_ddr_payload_elf(
    *,
    base: int = 0x8000_0000,
    entry: int | None = None,
    insns: tuple[int, ...] = (0x00000013,),
    rodata_bytes: bytes = b"",
    stack_top: int = 0x4000,
    extra_symbols: tuple[tuple[str, int, int], ...] = (),
) -> bytes:
    """Build a minimal 64-bit little-endian RISC-V ELF for DDR audit tests."""
    entry_addr = base if entry is None else entry
    text_bytes = b"".join(struct.pack("<I", w) for w in insns)

    shstrtab = bytearray(b"\x00")
    strtab = bytearray(b"\x00")

    def add_str(buf: bytearray, text: str) -> int:
        off = len(buf)
        buf.extend(text.encode("ascii") + b"\x00")
        return off

    sections: list[dict] = [
        {
            "name_off": 0, "type": 0, "flags": 0, "addr": 0,
            "data": b"", "size": 0, "link": 0, "info": 0,
            "align": 0, "entsize": 0,
        }
    ]
    next_addr = base
    sections.append(
        {
            "name_off": add_str(shstrtab, ".text.entry"),
            "type": SHT_PROGBITS,
            "flags": SHF_ALLOC | SHF_EXECINSTR,
            "addr": next_addr,
            "data": text_bytes,
            "size": len(text_bytes),
            "link": 0,
            "info": 0,
            "align": 4,
            "entsize": 0,
        }
    )
    next_addr += len(text_bytes)

    if rodata_bytes:
        next_addr = (next_addr + 7) & ~7
        sections.append(
            {
                "name_off": add_str(shstrtab, ".rodata"),
                "type": SHT_PROGBITS,
                "flags": SHF_ALLOC,
                "addr": next_addr,
                "data": rodata_bytes,
                "size": len(rodata_bytes),
                "link": 0,
                "info": 0,
                "align": 8,
                "entsize": 0,
            }
        )
        next_addr += len(rodata_bytes)

    bss_start = (next_addr + 7) & ~7
    bss_end = bss_start
    payload_end = bss_end

    sym_entries = [struct.pack("<IBBHQQ", 0, 0, 0, 0, 0, 0)]
    for sym_name, sym_val, shndx in (
        ("_start", entry_addr, 1),
        ("_stack_top", stack_top, 0xFFF1),  # SHN_ABS
        ("__bss_start", bss_start, 1),
        ("__bss_end", bss_end, 1),
        ("_payload_end", payload_end, 1),
        *extra_symbols,
    ):
        sym_entries.append(
            struct.pack("<IBBHQQ", add_str(strtab, sym_name), 0x12, 0, shndx, sym_val, 0)
        )
    symtab_bytes = b"".join(sym_entries)

    strtab_idx = len(sections) + 1
    shstrtab_idx = len(sections) + 2
    sections.append(
        {
            "name_off": add_str(shstrtab, ".symtab"),
            "type": SHT_SYMTAB,
            "flags": 0,
            "addr": 0,
            "data": symtab_bytes,
            "size": len(symtab_bytes),
            "link": strtab_idx,
            "info": 1,
            "align": 8,
            "entsize": 24,
        }
    )
    sections.append(
        {
            "name_off": add_str(shstrtab, ".strtab"),
            "type": 3,
            "flags": 0,
            "addr": 0,
            "data": bytes(strtab),
            "size": len(strtab),
            "link": 0,
            "info": 0,
            "align": 1,
            "entsize": 0,
        }
    )
    shstrtab_name_off = add_str(shstrtab, ".shstrtab")
    sections.append(
        {
            "name_off": shstrtab_name_off,
            "type": 3,
            "flags": 0,
            "addr": 0,
            "data": bytes(shstrtab),
            "size": len(shstrtab),
            "link": 0,
            "info": 0,
            "align": 1,
            "entsize": 0,
        }
    )

    body = bytearray(64)
    shdrs = bytearray()
    for sec in sections:
        if sec["type"] in (0, SHT_NOBITS):
            sec_off = 0
        else:
            sec_off = len(body)
            body.extend(sec["data"])
        shdrs.extend(
            struct.pack(
                "<IIQQQQIIQQ",
                sec["name_off"],
                sec["type"],
                sec["flags"],
                sec["addr"],
                sec_off,
                sec["size"],
                sec["link"],
                sec["info"],
                sec["align"],
                sec["entsize"],
            )
        )
    e_shoff = len(body)
    body.extend(shdrs)

    e_ident = ELF_MAGIC + bytes([ELFCLASS64, ELFDATA2LSB, 1]) + bytes(9)
    header = struct.pack(
        "<16sHHIQQQIHHHHHH",
        e_ident,
        2,
        EM_RISCV,
        1,
        entry_addr,
        0,
        e_shoff,
        0,
        64,
        0,
        0,
        64,
        len(sections),
        shstrtab_idx,
    )
    body[0:64] = header
    return bytes(body)


class TestDdrSignExtensionAudit:
    _DDR_PLATFORM = {
        "bram": {"base": 0x0, "size": 0x8000},
        "ram": {"base": 0x0, "size": 0x8000},
        "boot": {"base": 0x0, "size": 0x4000},
        "boot_stack_top": 0x4000,
        "payload": {"base": 0x8000_0000, "size": 0x0400_0000},
        "result": {"base": 0x4040, "magic": 0x494E475249444F4B},
    }

    def test_accepts_clean_ddr_payload_with_bram_or_ddr_stack(self, tmp_path: Path) -> None:
        for stack_top in (0x4000, 0x8003_0000):
            elf_path = tmp_path / f"clean_{stack_top:x}.elf"
            elf_path.write_bytes(_build_synthetic_ddr_payload_elf(stack_top=stack_top))
            report = audit_elf(elf_path, self._DDR_PLATFORM, kind="payload")
            assert "ISA audit: PASS" in report

    def test_rejects_bad_stack_top_and_stale_bram_linked_payload(self, tmp_path: Path) -> None:
        for bad_sp in (0x8003_0008, 0x10000, 0xFFFF_FFFF_8003_0000):
            elf_path = tmp_path / f"bad_sp_{bad_sp:x}.elf"
            elf_path.write_bytes(_build_synthetic_ddr_payload_elf(stack_top=bad_sp))
            with pytest.raises(ValueError, match="_stack_top"):
                audit_elf(elf_path, self._DDR_PLATFORM, kind="payload")

        # Stale 0x8000-linked ELF must fail cleanly (never negative bytearray crash).
        stale_elf = tmp_path / "stale_bram.elf"
        stale_elf.write_bytes(_build_synthetic_ddr_payload_elf(base=0x8000))
        with pytest.raises(ValueError, match="outside payload region"):
            audit_elf(stale_elf, self._DDR_PLATFORM, kind="payload")

    def test_rejects_medlow_sign_extended_lui_base_register(self, tmp_path: Path) -> None:
        # lui t0 (x5), 0x80000 -> 0x800002B7
        # ld  a0 (x10), 0(t0)  -> 0x0002B503
        lui_t0_80000 = (0x80000 << 12) | (5 << 7) | 0x37
        ld_a0_0_t0 = (0 << 20) | (5 << 15) | (3 << 12) | (10 << 7) | 0x03
        elf_path = tmp_path / "medlow_load.elf"
        elf_path.write_bytes(
            _build_synthetic_ddr_payload_elf(insns=(lui_t0_80000, ld_a0_0_t0))
        )
        with pytest.raises(ValueError, match="sign-extended DDR base"):
            audit_elf(elf_path, self._DDR_PLATFORM, kind="payload")

        # lui t0, 0x80001; addi t0, t0, 16; sd a0, 0(t0) also caught.
        lui_t0_80001 = (0x80001 << 12) | (5 << 7) | 0x37
        addi_t0_16 = (16 << 20) | (5 << 15) | (0 << 12) | (5 << 7) | 0x13
        sd_a0_0_t0 = (10 << 20) | (5 << 15) | (3 << 12) | 0x23
        elf_path2 = tmp_path / "medlow_store.elf"
        elf_path2.write_bytes(
            _build_synthetic_ddr_payload_elf(
                insns=(lui_t0_80001, addi_t0_16, sd_a0_0_t0)
            )
        )
        with pytest.raises(ValueError, match="sign-extended DDR base"):
            audit_elf(elf_path2, self._DDR_PLATFORM, kind="payload")

        # Shifting clears upper-32-bit taint (legitimate 64-bit constant build).
        srli_t0_1 = (1 << 20) | (5 << 15) | (5 << 12) | (5 << 7) | 0x13
        elf_ok = tmp_path / "shifted_const.elf"
        elf_ok.write_bytes(
            _build_synthetic_ddr_payload_elf(insns=(lui_t0_80000, srli_t0_1, ld_a0_0_t0))
        )
        report = audit_elf(elf_ok, self._DDR_PLATFORM, kind="payload")
        assert "ISA audit: PASS" in report

    def test_rejects_sign_extended_ddr_pointer_in_rodata_and_upper32_symbols(
        self, tmp_path: Path
    ) -> None:
        bad_rodata = tmp_path / "bad_rodata.elf"
        bad_rodata.write_bytes(
            _build_synthetic_ddr_payload_elf(
                rodata_bytes=struct.pack("<Q", 0xFFFF_FFFF_8000_1234)
            )
        )
        with pytest.raises(ValueError, match="sign-extended 64-bit DDR pointer"):
            audit_elf(bad_rodata, self._DDR_PLATFORM, kind="payload")

        bad_sym = tmp_path / "bad_sym.elf"
        bad_sym.write_bytes(
            _build_synthetic_ddr_payload_elf(
                extra_symbols=(("bad_hi_ptr", 0xFFFF_FFFF_8000_0000, 1),)
            )
        )
        with pytest.raises(ValueError, match="nonzero upper 32 bits"):
            audit_elf(bad_sym, self._DDR_PLATFORM, kind="payload")


class TestDdrProofLargePayload:
    def test_ddr_proof_compiles_past_128kib_and_passes_rv64i_audit(
        self, tmp_path: Path
    ) -> None:
        import subprocess

        zig = REPO_ROOT / "toolchain/zig-0.17.1/zig"
        if not zig.is_file():
            pytest.skip("pinned Zig 0.17.1 toolchain not installed")

        src = REPO_ROOT / "sw/ddr-proof/ddr-proof.zig"
        link_ld = REPO_ROOT / "sw/ddr-proof/link.ld"
        assert src.is_file() and link_ld.is_file()

        project = load_project(REPO_ROOT)
        pm = project.platform_map
        plat_zig = tmp_path / "ingrid_platform.zig"
        plat_zig.write_text(render_platform_zig(pm))
        plat_json = json.loads(render_platform_json(pm))

        # Ensure build/generated/ingrid_platform.ld exists for link.ld INCLUDE.
        gen_ld = REPO_ROOT / "build/generated/ingrid_platform.ld"
        if not gen_ld.is_file():
            gen_ld.parent.mkdir(parents=True, exist_ok=True)
            gen_ld.write_text(render_linker_fragment(pm))

        elf = tmp_path / "ddr-proof.elf"
        raw_bin = tmp_path / "ddr-proof.bin"
        per_mod = [
            "-target", "riscv64-freestanding",
            "-mcpu", "baseline_rv64-c-m-a-f-d-zaamo-zalrsc-zca-zmmul",
            "-O", "ReleaseSmall",
            "-mcmodel=medium",
        ]
        subprocess.run(
            [
                str(zig), "build-exe",
                "-fno-strip", "-fno-compiler-rt", "-fno-unwind-tables",
                "-fsingle-threaded",
                "-T", str(link_ld),
                f"-femit-bin={elf}",
                *per_mod, "--dep", "firmware", f"-Mroot={src}",
                *per_mod, "--dep", "platform", f"-Mfirmware={REPO_ROOT / 'sw/zig/firmware.zig'}",
                *per_mod, f"-Mplatform={plat_zig}",
            ],
            cwd=str(REPO_ROOT),
            check=True,
        )
        subprocess.run(
            [str(zig), "objcopy", "-O", "binary", str(elf), str(raw_bin)],
            check=True,
        )

        # Must exceed both the former 96 KiB payload limit and 128 KiB total BRAM.
        bin_size = raw_bin.stat().st_size
        assert bin_size > 128 * 1024, f"ddr-proof.bin too small ({bin_size} bytes)"

        report = audit_elf(elf, plat_json, raw_bin, kind="payload", isa="rv64i")
        assert "ISA audit: PASS" in report
        assert "entry: 0x80000000" in report
        assert ".ddr_high_text" in report

        parsed = _Elf(elf.read_bytes())
        syms, _ = parsed.symbols()
        assert syms["_ddr_high_text_start"]["value"] >= 0x8002_2000
        assert 0x8002_B000 <= syms["_stack_top"]["value"] <= 0x8400_0000
        assert syms["_stack_top"]["value"] % 16 == 0


class TestStandaloneZigKernel:
    @pytest.mark.parametrize(
        ("word", "mnemonic"),
        [
            ((1 << 25) | (1 << 7) | (2 << 15) | (3 << 20) | 0x33, "mul"),
            ((1 << 25) | (5 << 12) | (1 << 7) | (2 << 15) | (3 << 20) | 0x33, "divu"),
            ((1 << 25) | (7 << 12) | (1 << 7) | (2 << 15) | (3 << 20) | 0x33, "remu"),
            ((1 << 25) | (0 << 12) | (1 << 7) | (2 << 15) | (3 << 20) | 0x3B, "mulw"),
            ((1 << 25) | (4 << 12) | (1 << 7) | (2 << 15) | (3 << 20) | 0x3B, "divw"),
            ((1 << 25) | (7 << 12) | (1 << 7) | (2 << 15) | (3 << 20) | 0x3B, "remuw"),
        ],
    )
    def test_rv64im_profile_accepts_m_extension(
        self, word: int, mnemonic: str
    ) -> None:
        assert decode_instruction(word, allow_m=True) == mnemonic
        with pytest.raises(UnsupportedInstruction):
            decode_instruction(word, allow_m=False)

    def test_rv64im_profile_accepts_fence_i_and_cbo_and_rejects_a_c_f_d_and_reserved_misc_mem(self) -> None:
        assert decode_instruction(0x0000100F, allow_m=True) == "fence.i"
        assert decode_instruction(0x0000200F, allow_m=True) == "cbo.inval"
        assert decode_instruction(0x0010200F, allow_m=True) == "cbo.clean"
        assert decode_instruction(0x0020200F, allow_m=True) == "cbo.flush"
        assert decode_instruction(0x0040200F, allow_m=True) == "cbo.zero"
        assert decode_instruction(0x0EC5D533, allow_m=True) == "czero.eqz"
        assert decode_instruction(0x0EC5F533, allow_m=True) == "czero.nez"
        for word in (0x00000001, 0x0000002F, 0x00000053, 0x0030200F, 0x0040208F, 0x0000300F):
            with pytest.raises(UnsupportedInstruction):
                decode_instruction(word, allow_m=True)

    def test_kernel_config_and_sources_exist(self) -> None:
        project = load_project(REPO_ROOT)
        assert project.kernel is not None
        kcfg = project.kernel
        assert kcfg.isa == "rv64imac_zbb"
        assert kcfg.region_name == "payload"
        assert kcfg.region_base == 0x8000_0000
        assert kcfg.region_size == 0x0400_0000
        assert ".code_model = .medium" in (REPO_ROOT / str(kcfg.build_zig)).read_text()
        for path in (kcfg.build_zig, kcfg.build_zon, kcfg.linker_script, *kcfg.sources):
            assert (REPO_ROOT / str(path)).is_file(), path
        assert "test_ingrid_kernel_boot" in {
            name for name, _ in project.sim.spade_tests
        }
        assert (REPO_ROOT / "sim/test/test_ingrid_kernel_boot.py").is_file()

    def test_kernel_ninja_edges_and_aliases(self, fake_repo: Path, tool_env) -> None:
        from pybuild.ninja import graph as graph_gen
        from pybuild.tools.resolve import ToolInventory

        project = load_project(fake_repo)
        inv = ToolInventory(root=fake_repo, env=dict(tool_env))
        result = graph_gen.generate(project, inv)
        content = result.content
        assert "build build/kernel/kernel.elf build/kernel/kernel-opensbi.elf: ZIG_KERNEL" in content
        assert "build build/kernel/kernel.bin: ZIG_OBJCOPY build/kernel/kernel.elf" in content
        assert "build build/kernel/kernel-opensbi.bin: ZIG_OBJCOPY build/kernel/kernel-opensbi.elf" in content
        assert "--kind kernel --isa rv64imac_zbb" in content
        assert "--kind kernel-opensbi --isa rv64imac_zbb" in content
        assert "build ingrid-kernel: phony" in content
        assert "build test-kernel-host: phony" in content
        assert result.targets["ingrid-kernel"].ready
        assert result.targets["test-kernel-host"].ready
        fw_line = next(
            ln for ln in content.splitlines() if ln.startswith("build firmware: phony")
        )
        assert "build/kernel/kernel.bin" in fw_line
        assert "build/kernel/kernel.audit.txt" in fw_line
        assert "build/kernel/kernel-opensbi.bin" in fw_line
        assert "build/kernel/kernel-opensbi.audit.txt" in fw_line

    def test_built_kernel_passes_rv64im_audit_if_present(self) -> None:
        project = load_project(REPO_ROOT)
        assert project.kernel is not None
        elf = REPO_ROOT / str(project.kernel.elf)
        if not elf.is_file():
            pytest.skip("run `uv run ingrid build firmware` first")
        platform = json.loads(
            (REPO_ROOT / "build/generated/ingrid_platform.json").read_text()
        )
        report = audit_elf(
            elf,
            platform,
            REPO_ROOT / str(project.kernel.bin),
            kind="kernel",
            isa="rv64imac_zbb",
        )
        assert "ISA audit: PASS" in report
        assert "RV64IMAC + Zbb + Zicntr" in report
        assert "entry: 0x80000000" in report
        assert "_kernel_stack_bottom: 0x83ffe000" in report
        assert "_kernel_stack_top: 0x84000000" in report
        assert "privilege: S-mode" in report

    def test_smode_privilege_audit_rejects_mret_and_m_csrs_outside_neg_test(
        self, tmp_path: Path
    ) -> None:
        platform = {
            "bram": {"base": 0x0, "size": 0x8000},
            "ram": {"base": 0x0, "size": 0x8000},
            "boot": {"base": 0x0, "size": 0x4000},
            "boot_stack_top": 0x4000,
            "payload": {"base": 0x8000_0000, "size": 0x0400_0000},
            "result": {"base": 0x4040, "magic": 0x494E475249444F4B},
        }
        kernel_syms = (
            ("_kernel_stack_bottom", 0x83FF_E000, 0xFFF1),
            ("_kernel_stack_top", 0x8400_0000, 0xFFF1),
            ("_kernel_end", 0x8400_0000, 0xFFF1),
        )
        # Clean S-mode kernel (`csrr a0, sstatus; sret`) passes.
        clean = tmp_path / "smode_clean.elf"
        clean.write_bytes(
            _build_synthetic_ddr_payload_elf(
                insns=(0x10002573, 0x10200073),
                extra_symbols=kernel_syms,
            )
        )
        report = audit_elf(clean, platform, kind="kernel", isa="rv64im")
        assert "ISA audit: PASS" in report
        assert "privilege: S-mode" in report

        # `mret` in an S-mode kernel is strictly rejected.
        bad_mret = tmp_path / "smode_bad_mret.elf"
        bad_mret.write_bytes(
            _build_synthetic_ddr_payload_elf(
                insns=(0x30200073,),
                extra_symbols=kernel_syms,
            )
        )
        with pytest.raises(ValueError, match="mret"):
            audit_elf(bad_mret, platform, kind="kernel", isa="rv64im")

        # M-mode CSR (`csrr a0, mstatus`), M-only `menvcfg` (`0x30A`), and M-only
        # Zicntr/Zihpm CSRs (`mcycle`, `mcounteren`, `mcountinhibit`, `minstret`,
        # `mhpmevent3`, `mhpmcounter3`) in regular `.text.entry` are rejected.
        for bad_csr in (0x300, 0x306, 0x30A, 0x320, 0x323, 0xB00, 0xB02, 0xB03):
            bad_mcsr = tmp_path / f"smode_bad_mcsr_{bad_csr:x}.elf"
            bad_mcsr.write_bytes(
                _build_synthetic_ddr_payload_elf(
                    insns=((bad_csr << 20) | (2 << 12) | (10 << 7) | 0x73,),
                    extra_symbols=kernel_syms,
                )
            )
            with pytest.raises(ValueError, match="M-mode CSR"):
                audit_elf(bad_mcsr, platform, kind="kernel", isa="rv64im")

        # Writing read-only URO `cycle` (`0xC00`) or `hpmcounter3` (`0xC03`) in S-mode is rejected.
        for bad_ro_csr in (0xC00, 0xC03):
            bad_ro = tmp_path / f"smode_bad_ro_{bad_ro_csr:x}.elf"
            bad_ro.write_bytes(
                _build_synthetic_ddr_payload_elf(
                    insns=((bad_ro_csr << 20) | (10 << 15) | (1 << 12) | (10 << 7) | 0x73,),
                    extra_symbols=kernel_syms,
                )
            )
            with pytest.raises(ValueError, match="read-only CSR"):
                audit_elf(bad_ro, platform, kind="kernel", isa="rv64im")

        # Reading URO `cycle`/`time`/`instret` and SRW `scounteren`/`senvcfg`/`stimecmp` + `cbo.*` passes in S-mode.
        ok_zicntr = tmp_path / "smode_ok_zicntr.elf"
        ok_zicntr.write_bytes(
            _build_synthetic_ddr_payload_elf(
                insns=(
                    (0xC00 << 20) | (2 << 12) | (10 << 7) | 0x73,
                    (0xC01 << 20) | (2 << 12) | (10 << 7) | 0x73,
                    (0xC02 << 20) | (2 << 12) | (10 << 7) | 0x73,
                    (0x106 << 20) | (2 << 12) | (10 << 7) | 0x73,
                    (0x10A << 20) | (2 << 12) | (10 << 7) | 0x73,
                    (0x14D << 20) | (10 << 15) | (1 << 12) | (0 << 7) | 0x73,  # csrw stimecmp, a0
                    0x0005200F,  # cbo.inval (a0)
                    0x0015200F,  # cbo.clean (a0)
                    0x0025200F,  # cbo.flush (a0)
                    0x0045200F,  # cbo.zero (a0)
                    0x0EC5D533,  # czero.eqz a0, a1, a2
                    0x0EC5F533,  # czero.nez a0, a1, a2
                ),
                extra_symbols=kernel_syms,
            )
        )
        assert "ISA audit: PASS" in audit_elf(ok_zicntr, platform, kind="kernel", isa="rv64im")


class TestStep2IsaExtensionsAudit:
    @pytest.mark.parametrize(
        ("word", "mnemonic"),
        [
            # All 24 RV64 Zbb instructions
            (0x60051513, "clz"),
            (0x60151513, "ctz"),
            (0x60251513, "cpop"),
            (0x60451513, "sext.b"),
            (0x60551513, "sext.h"),
            (0x60555513, "rori"),
            (0x28755513, "orc.b"),
            (0x6B855513, "rev8"),
            (0x6005151B, "clzw"),
            (0x6015151B, "ctzw"),
            (0x6025151B, "cpopw"),
            (0x6055551B, "roriw"),
            (0x40B57533, "andn"),
            (0x40B56533, "orn"),
            (0x40B54533, "xnor"),
            (0x0AB54533, "min"),
            (0x0AB55533, "minu"),
            (0x0AB56533, "max"),
            (0x0AB57533, "maxu"),
            (0x60B51533, "rol"),
            (0x60B55533, "ror"),
            (0x60B5153B, "rolw"),
            (0x60B5553B, "rorw"),
            (0x0805453B, "zext.h"),
        ],
    )
    def test_all_24_rv64_zbb_instructions_accepted_when_enabled(
        self, word: int, mnemonic: str
    ) -> None:
        assert decode_instruction(word, allow_zbb=True) == mnemonic
        with pytest.raises(UnsupportedInstruction):
            decode_instruction(word, allow_zbb=False)

    @pytest.mark.parametrize(
        "bad_word",
        [
            0x69855513,  # RV32 rev8 (forbidden on RV64)
            0x08054533,  # RV32 zext.h on OP 0x33 (forbidden on RV64)
            0x0815453B,  # RV64 zext.h with rs2=1 != 0
        ],
    )
    def test_invalid_zbb_encodings_rejected(self, bad_word: int) -> None:
        with pytest.raises(UnsupportedInstruction):
            decode_instruction(bad_word, allow_zbb=True)

    @pytest.mark.parametrize(
        ("word", "mnemonic"),
        [
            # LR/SC + representative AMOs (.w and .d, with aq/rl)
            (0x1005252F, "lr.w"),
            (0x1405352F, "lr.d"),
            (0x18B5252F, "sc.w"),
            (0x1EB5352F, "sc.d"),
            (0x08B5252F, "amoswap.w"),
            (0x08B5352F, "amoswap.d"),
            (0x00B5252F, "amoadd.w"),
            (0x06B5352F, "amoadd.d"),
            (0x20B5352F, "amoxor.d"),
            (0x60B5352F, "amoand.d"),
            (0x40B5352F, "amoor.d"),
            (0x80B5252F, "amomin.w"),
            (0xA0B5352F, "amomax.d"),
            (0xC0B5252F, "amominu.w"),
            (0xE0B5352F, "amomaxu.d"),
        ],
    )
    def test_rv64a_zaamo_zalrsc_accepted_when_enabled(
        self, word: int, mnemonic: str
    ) -> None:
        assert decode_instruction(word, allow_a=True) == mnemonic
        with pytest.raises(UnsupportedInstruction):
            decode_instruction(word, allow_a=False)

    @pytest.mark.parametrize(
        "bad_word",
        [
            0x1015252F,  # LR.W with rs2=1 != 0
            0x1015352F,  # LR.D with rs2=1 != 0
            0x00B5052F,  # Zabha .b (funct3=0) rejected
            0x00B5152F,  # Zabha .h (funct3=1) rejected
            0x28B5352F,  # Zacas AMOCAS (funct5=5) rejected
        ],
    )
    def test_invalid_rv64a_encodings_rejected(self, bad_word: int) -> None:
        with pytest.raises(UnsupportedInstruction):
            decode_instruction(bad_word, allow_a=True)

    @pytest.mark.parametrize(
        ("half", "mnemonic"),
        [
            (0x0001, "c.nop"),
            (0x051D, "c.addi"),
            (0x251D, "c.addiw"),
            (0x4505, "c.li"),
            (0x6505, "c.lui"),
            (0x6141, "c.addi16sp"),
            (0x6081, "c.mop.1"),
            (0x6181, "c.mop.3"),
            (0x6281, "c.mop.5"),
            (0x6381, "c.mop.7"),
            (0x6481, "c.mop.9"),
            (0x6581, "c.mop.11"),
            (0x6681, "c.mop.13"),
            (0x6781, "c.mop.15"),
            (0x0048, "c.addi4spn"),
            (0x4108, "c.lw"),
            (0x6108, "c.ld"),
            (0xC108, "c.sw"),
            (0xE108, "c.sd"),
            (0x8085, "c.srli"),
            (0x8485, "c.srai"),
            (0x8885, "c.andi"),
            (0x8C05, "c.sub"),
            (0x8C25, "c.xor"),
            (0x8C45, "c.or"),
            (0x8C65, "c.and"),
            (0x9C05, "c.subw"),
            (0x9C25, "c.addw"),
            (0xA001, "c.j"),
            (0xC001, "c.beqz"),
            (0xE001, "c.bnez"),
            (0x0506, "c.slli"),
            (0x4502, "c.lwsp"),
            (0x6502, "c.ldsp"),
            (0x8082, "c.jr"),
            (0x852E, "c.mv"),
            (0x9002, "c.ebreak"),
            (0x9502, "c.jalr"),
            (0x952E, "c.add"),
            (0xC006, "c.swsp"),
            (0xE006, "c.sdsp"),
            # RV64 Zcb (all 12 instructions)
            (0x8004, "c.lbu"),
            (0x8488, "c.lhu"),
            (0x84C8, "c.lh"),
            (0x896C, "c.sb"),
            (0x8D0C, "c.sh"),
            (0x9C45, "c.mul"),
            (0x9C61, "c.zext.b"),
            (0x9C65, "c.sext.b"),
            (0x9C69, "c.zext.h"),
            (0x9C6D, "c.sext.h"),
            (0x9C71, "c.zext.w"),
            (0x9C75, "c.not"),
        ],
    )
    def test_rv64c_zca_compressed_instructions_accepted(
        self, half: int, mnemonic: str
    ) -> None:
        assert decode_compressed_instruction(half) == mnemonic

    @pytest.mark.parametrize(
        "bad_half",
        [
            0x0000,  # Illegal all-zero
            0x0008,  # Reserved C.ADDI4SPN nzuimm=0
            0x2108,  # C.FLD (FP rejected)
            0xA108,  # C.FSD (FP rejected)
            0x2005,  # Reserved C.ADDIW rd=0
            0x6001,  # Reserved C.LUI x0, nzimm=0
            0x6501,  # Reserved C.LUI even rd=10, nzimm=0
            0x6101,  # Reserved C.ADDI16SP nzimm=0
            0x6881,  # Reserved rd=17 >= 16, nzimm=0 (not Zcmop)
            0x6F81,  # Reserved rd=31 >= 16, nzimm=0 (not Zcmop)
            0x8C40,  # Reserved Zcb Q0 f3=4 sub=3 b6=1
            0x9000,  # Reserved Zcb Q0 f3=4 sub=4
            0x9C79,  # Reserved Zcb Q1 unary sub3=6
            0x9C7D,  # Reserved Zcb Q1 unary sub3=7
            0x2502,  # C.FLDSP (FP rejected)
            0xA502,  # C.FSDSP (FP rejected)
            0x4002,  # Reserved C.LWSP rd=0
            0x6002,  # Reserved C.LDSP rd=0
            0x8002,  # Reserved C.JR rd=0
            0x0003,  # Not a 16-bit compressed encoding (op=3)
        ],
    )
    def test_invalid_rv64c_encodings_rejected(self, bad_half: int) -> None:
        with pytest.raises(UnsupportedInstruction):
            decode_compressed_instruction(bad_half)

    def test_mixed_16bit_and_32bit_stream_audits_cleanly_under_rv64imac_zbb(
        self, tmp_path: Path
    ) -> None:
        platform = {
            "bram": {"base": 0x0, "size": 0x8000},
            "ram": {"base": 0x0, "size": 0x8000},
            "boot": {"base": 0x0, "size": 0x4000},
            "boot_stack_top": 0x4000,
            "payload": {"base": 0x8000_0000, "size": 0x0400_0000},
            "result": {"base": 0x4040, "magic": 0x494E475249444F4B},
        }
        kernel_syms = (
            ("_kernel_stack_bottom", 0x83FF_E000, 0xFFF1),
            ("_kernel_stack_top", 0x8400_0000, 0xFFF1),
            ("_kernel_end", 0x8400_0000, 0xFFF1),
        )
        # Stream: c.addi (2 B) + rev8 (4 B at PC+2!) + amoadd.d (4 B) + c.nop (2 B) = 12 B
        # Pack as three 32-bit LE words into the synthetic ELF helper:
        raw = struct.pack("<HIIH", 0x051D, 0x6B855513, 0x00B5352F, 0x0001)
        words = struct.unpack("<III", raw)
        elf = tmp_path / "mixed_czbba.elf"
        elf.write_bytes(
            _build_synthetic_ddr_payload_elf(insns=words, extra_symbols=kernel_syms)
        )
        report = audit_elf(elf, platform, kind="kernel", isa="rv64imac_zbb")
        assert "ISA audit: PASS" in report
        assert "c.addi=1" in report
        assert "rev8=1" in report
        assert "amoadd.d=1" in report
        assert "c.nop=1" in report
        assert "RV64IMAC + Zbb + Zicntr" in report
        # Same stream MUST be rejected under strict rv64im!
        with pytest.raises(ValueError, match="unsupported instruction"):
            audit_elf(elf, platform, kind="kernel", isa="rv64im")

    @pytest.mark.parametrize(
        ("word", "mnemonic"),
        [
            # All 8 RV64 Zba instructions (rd=x1, rs1=x2, rs2=x3 or shamt)
            (0x083100BB, "add.uw"),
            (0x080100BB, "add.uw"),   # zext.w
            (0x203120B3, "sh1add"),
            (0x203140B3, "sh2add"),
            (0x203160B3, "sh3add"),
            (0x203120BB, "sh1add.uw"),
            (0x203140BB, "sh2add.uw"),
            (0x203160BB, "sh3add.uw"),
            (0x0801109B, "slli.uw"),  # shamt=0
            (0x0A01109B, "slli.uw"),  # shamt=32 (6-bit shamt)
            (0x0BF1109B, "slli.uw"),  # shamt=63
        ],
    )
    def test_all_8_rv64_zba_instructions_accepted_when_enabled(
        self, word: int, mnemonic: str
    ) -> None:
        assert decode_instruction(word, allow_zba=True) == mnemonic
        with pytest.raises(UnsupportedInstruction):
            decode_instruction(word, allow_zba=False)

    @pytest.mark.parametrize(
        ("word", "mnemonic"),
        [
            # All 8 RV64 Zbs instructions (rd=x1, rs1=x2, rs2=x3 or shamt)
            (0x483110B3, "bclr"),
            (0x48011093, "bclri"),
            (0x4BF11093, "bclri"),
            (0x483150B3, "bext"),
            (0x48015093, "bexti"),
            (0x4BF15093, "bexti"),
            (0x683110B3, "binv"),
            (0x68011093, "binvi"),
            (0x6BF11093, "binvi"),
            (0x283110B3, "bset"),
            (0x28011093, "bseti"),
            (0x2BF11093, "bseti"),
        ],
    )
    def test_all_8_rv64_zbs_instructions_accepted_when_enabled(
        self, word: int, mnemonic: str
    ) -> None:
        assert decode_instruction(word, allow_zbs=True) == mnemonic
        with pytest.raises(UnsupportedInstruction):
            decode_instruction(word, allow_zbs=False)

    @pytest.mark.parametrize(
        "bad_word",
        [
            0x0A3110B3,  # Zbc clmul
            0x0A3120B3,  # Zbc clmulr
            0x0A3130B3,  # Zbc clmulh
            0x203100B3,  # OP f7=0x10 f3=0 (not sh*add)
            0x203110B3,  # OP f7=0x10 f3=1
            0x203130B3,  # OP f7=0x10 f3=3
            0x083110BB,  # OP-32 f7=0x04 f3=1
            0x203100BB,  # OP-32 f7=0x10 f3=0
            0x0851509B,  # OP-IMM-32 f6=0x02 f3=5
            0x283150B3,  # OP f7=0x14 f3=5 (bset has f3=1)
            0x683150B3,  # OP f7=0x34 f3=5 (binv has f3=1)
            0x28015093,  # OP-IMM f6=0x0A f3=5 shamt=0 (not orc.b)
            0x68015093,  # OP-IMM f6=0x1A f3=5 shamt=0 (not rev8)
        ],
    )
    def test_invalid_zba_zbs_and_zbc_encodings_rejected(self, bad_word: int) -> None:
        with pytest.raises(UnsupportedInstruction):
            decode_instruction(bad_word, allow_zba=True, allow_zbb=True, allow_zbs=True)

    def test_mixed_zba_zbb_zbs_stream_audits_and_disassembles_cleanly(
        self, tmp_path: Path
    ) -> None:
        from sw.tools.elf_views import _format_instruction

        platform = {
            "bram": {"base": 0x0, "size": 0x8000},
            "ram": {"base": 0x0, "size": 0x8000},
            "boot": {"base": 0x0, "size": 0x4000},
            "boot_stack_top": 0x4000,
            "payload": {"base": 0x8000_0000, "size": 0x0400_0000},
            "result": {"base": 0x4040, "magic": 0x494E475249444F4B},
        }
        kernel_syms = (
            ("_kernel_stack_bottom", 0x83FF_E000, 0xFFF1),
            ("_kernel_stack_top", 0x8400_0000, 0xFFF1),
            ("_kernel_end", 0x8400_0000, 0xFFF1),
        )
        # c.addi (2 B) + add.uw + slli.uw shamt=32 + bseti shamt=63 + bext + c.nop (2 B) = 20 B
        raw = struct.pack(
            "<HIIIIH",
            0x051D,
            0x083100BB,
            0x0A01109B,
            0x2BF11093,
            0x483150B3,
            0x0001,
        )
        words = struct.unpack("<IIIII", raw)
        elf = tmp_path / "mixed_zbabs.elf"
        elf.write_bytes(
            _build_synthetic_ddr_payload_elf(insns=words, extra_symbols=kernel_syms)
        )
        report = audit_elf(elf, platform, kind="kernel", isa="rv64imac_zba_zbb_zbs")
        assert "ISA audit: PASS" in report
        assert "add.uw=1" in report
        assert "slli.uw=1" in report
        assert "bseti=1" in report
        assert "bext=1" in report
        assert "RV64IMAC + Zba + Zbb + Zbs + Zicntr" in report
        # Same stream MUST be rejected under strict rv64imac_zbb!
        with pytest.raises(ValueError, match="unsupported instruction"):
            audit_elf(elf, platform, kind="kernel", isa="rv64imac_zbb")
        # Disassembler formats 6-bit immediate shamt accurately for slli.uw and bseti.
        assert _format_instruction(0x0A01109B, 0, allow_zba=True) == "slli.uw\tra, sp, 32"
        assert _format_instruction(0x2BF11093, 0, allow_zbs=True) == "bseti\tra, sp, 63"
        assert _format_instruction(0x083100BB, 0, allow_zba=True) == "add.uw\tra, sp, gp"
        assert _format_instruction(0x483150B3, 0, allow_zbs=True) == "bext\tra, sp, gp"

    @pytest.mark.parametrize(
        ("word", "mnemonic"),
        [
            # Zihintntl 32-bit encodings (ADD x0, x0, x2..x5)
            (0x00200033, "ntl.p1"),
            (0x00300033, "ntl.pall"),
            (0x00400033, "ntl.s1"),
            (0x00500033, "ntl.all"),
            # Zicbop prefetch.{i,r,w} with zero, positive, and negative 32B offsets
            (0x0002E013, "prefetch.i"),  # prefetch.i 0(x5)
            (0x0212E013, "prefetch.r"),  # prefetch.r 32(x5)
            (0xFE32E013, "prefetch.w"),  # prefetch.w -32(x5)
            (0x80006013, "prefetch.i"),  # prefetch.i -2048(x0)
            (0x7E3FE013, "prefetch.w"),  # prefetch.w 2016(x31)
            # Zihintpause exact PAUSE encoding vs ordinary FENCE encodings
            (0x0100000F, "pause"),
            (0x0000000F, "fence"),
            (0x0330000F, "fence"),
            (0x8330000F, "fence"),
            (0x0110000F, "fence"),
        ],
    )
    def test_zihintntl_zicbop_zihintpause_32bit_accepted(
        self, word: int, mnemonic: str
    ) -> None:
        assert decode_instruction(word) == mnemonic

    @pytest.mark.parametrize(
        ("half", "mnemonic"),
        [
            (0x900A, "c.ntl.p1"),
            (0x900E, "c.ntl.pall"),
            (0x9012, "c.ntl.s1"),
            (0x9016, "c.ntl.all"),
            (0x9002, "c.ebreak"),
            (0x9502, "c.jalr"),
            (0x952E, "c.add"),
            (0x9006, "c.add"),  # non-NTL c.add x0, x1 HINT still legal
        ],
    )
    def test_zihintntl_16bit_compressed_accepted(
        self, half: int, mnemonic: str
    ) -> None:
        assert decode_compressed_instruction(half) == mnemonic

    def test_hint_extensions_and_mapping_symbols_audit_cleanly(
        self, tmp_path: Path
    ) -> None:
        platform = {
            "bram": {"base": 0x0, "size": 0x8000},
            "ram": {"base": 0x0, "size": 0x8000},
            "boot": {"base": 0x0, "size": 0x4000},
            "boot_stack_top": 0x4000,
            "payload": {"base": 0x8000_0000, "size": 0x0400_0000},
            "result": {"base": 0x4040, "magic": 0x494E475249444F4B},
        }
        kernel_syms = (
            ("_kernel_stack_bottom", 0x83FF_E000, 0xFFF1),
            ("_kernel_stack_top", 0x8400_0000, 0xFFF1),
            ("_kernel_end", 0x8400_0000, 0xFFF1),
            (
                "$xrv64i2p1_m2p0_a2p1_c2p0_zicsr2p0_zicntr2p0_zihintntl1p0_zicbop1p0_zihintpause2p0_zbb1p0_zca1p0",
                0x8000_0000,
                1,
            ),
        )
        # Mixed stream: ntl.p1 (4B) + c.ntl.all (2B) + c.ntl.p1 (2B) + prefetch.r (4B) + pause (4B)
        raw = struct.pack("<IHHII", 0x00200033, 0x9016, 0x900A, 0x0212E013, 0x0100000F)
        words = struct.unpack("<IIII", raw)
        elf = tmp_path / "hints_kernel.elf"
        elf.write_bytes(
            _build_synthetic_ddr_payload_elf(insns=words, extra_symbols=kernel_syms)
        )
        report = audit_elf(elf, platform, kind="kernel", isa="rv64imac_zbb")
        assert "ISA audit: PASS" in report
        assert "ntl.p1=1" in report
        assert "c.ntl.all=1" in report
        assert "c.ntl.p1=1" in report
        assert "prefetch.r=1" in report
        assert "pause=1" in report
        assert "Zihintntl + Zicbop + Zihintpause" in report


class TestZicbozZicondAuditAndDisassembly:
    def test_zicboz_and_zicond_mapping_symbols_audit_and_disassembly(
        self, tmp_path: Path
    ) -> None:
        from sw.tools.elf_views import _format_instruction

        platform = {
            "bram": {"base": 0x0, "size": 0x8000},
            "ram": {"base": 0x0, "size": 0x8000},
            "boot": {"base": 0x0, "size": 0x4000},
            "boot_stack_top": 0x4000,
            "payload": {"base": 0x8000_0000, "size": 0x0400_0000},
            "result": {"base": 0x4040, "magic": 0x494E475249444F4B},
        }
        kernel_syms = (
            ("_kernel_stack_bottom", 0x83FF_E000, 0xFFF1),
            ("_kernel_stack_top", 0x8400_0000, 0xFFF1),
            ("_kernel_end", 0x8400_0000, 0xFFF1),
            (
                "$xrv64i2p1_m2p0_a2p1_c2p0_zicsr2p0_zicntr2p0_zicbom1p0_zicboz1p0_zicond1p0_zbb1p0_zca1p0",
                0x8000_0000,
                1,
            ),
        )
        words = (
            0x0045200F,  # cbo.zero 0(a0)
            0x0EC5D533,  # czero.eqz a0, a1, a2
            0x0EC5F533,  # czero.nez a0, a1, a2
            0x10A52573,  # csrrs a0, senvcfg, a0
            0x0000006F,  # jal zero, 0
        )
        elf = tmp_path / "zicboz_zicond.elf"
        elf.write_bytes(
            _build_synthetic_ddr_payload_elf(insns=words, extra_symbols=kernel_syms)
        )
        report = audit_elf(elf, platform, kind="kernel", isa="rv64imac_zba_zbb_zbs")
        assert "ISA audit: PASS" in report
        assert "cbo.zero=1" in report
        assert "czero.eqz=1" in report
        assert "czero.nez=1" in report
        assert "Zicboz + Zicond" in report
        assert _format_instruction(0x0045200F, 0) == "cbo.zero\t0(a0)"
        assert _format_instruction(0x0EC5D533, 0) == "czero.eqz\ta0, a1, a2"
        assert _format_instruction(0x0EC5F533, 0) == "czero.nez\ta0, a1, a2"
        assert _format_instruction(0x30A51073, 0) == "csrrw\tzero, menvcfg, a0"
        assert _format_instruction(0x10A52573, 0) == "csrrs\ta0, senvcfg, a0"
        assert _format_instruction(0x14D51073, 0) == "csrrw\tzero, stimecmp, a0"
