"""Host tests for the migrated Zig soft-core firmware configuration and audit."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from pybuild.config.project import load_project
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
    audit_elf,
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
        ):
            assert cfg.target == "riscv64-freestanding"
            assert cfg.cpu == "baseline_rv64-c-m-a-f-d-zaamo-zalrsc-zca-zmmul"
            assert cfg.optimize == "ReleaseSmall"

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
            (0x10500073, "wfi"),
            (0x0000000F, "fence"),
            (0x30001573, "csrrw"),
            (0x30002573, "csrrs"),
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
            # FENCE.I (funct3=1 on MISC-MEM) is explicitly not implemented.
            0x0000100F,
            # CSR address outside the eight implemented machine CSRs.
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
        report = audit_elf(elf, platform, REPO_ROOT / str(cfg.bin), kind="bootloader")
        assert "ISA audit: PASS" in report
        assert "__bss_start" in report
        assert "__bss_end" in report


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
        "boot": {"base": 0x0, "size": 0x4000},
        "ram": {"base": 0x0, "size": 0x20000},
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

    def test_rv64im_profile_still_rejects_a_c_f_d_and_fence_i(self) -> None:
        for word in (0x00000001, 0x0000002F, 0x00000053, 0x0000100F):
            with pytest.raises(UnsupportedInstruction):
                decode_instruction(word, allow_m=True)

    def test_kernel_config_and_sources_exist(self) -> None:
        project = load_project(REPO_ROOT)
        assert project.kernel is not None
        kcfg = project.kernel
        assert kcfg.isa == "rv64im"
        assert kcfg.region_name == "payload"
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
        assert "build build/kernel/kernel.elf: ZIG_KERNEL" in content
        assert "build build/kernel/kernel.bin: ZIG_OBJCOPY build/kernel/kernel.elf" in content
        assert "--kind kernel --isa rv64im" in content
        assert "build ingrid-kernel: phony" in content
        assert "build test-kernel-host: phony" in content
        assert result.targets["ingrid-kernel"].ready
        assert result.targets["test-kernel-host"].ready
        fw_line = next(
            ln for ln in content.splitlines() if ln.startswith("build firmware: phony")
        )
        assert "build/kernel/kernel.bin" in fw_line
        assert "build/kernel/kernel.audit.txt" in fw_line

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
            isa="rv64im",
        )
        assert "ISA audit: PASS" in report
        assert "RV64IM" in report
        assert "_kernel_stack_bottom:" in report
        assert "_kernel_stack_top:" in report
