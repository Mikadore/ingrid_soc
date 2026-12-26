"""Host tests for the migrated Zig soft-core firmware configuration and audit."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pybuild.config.project import load_project
from sw.tools.check_rv64i import UnsupportedInstruction, audit_elf, decode_instruction

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestZigFirmwareConfig:
    def test_rv64_images_target_only_rv64i_base_policies(self) -> None:
        project = load_project(REPO_ROOT)
        for cfg in (project.rv64_bringup, project.bootloader, project.payload, project.uart_payload):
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
            *cfg.library_sources, *cfg.generated_inputs,
        ):
            assert (REPO_ROOT / str(path)).is_file(), path
        assert project.hello.source == Path("sw/hello/hello.zig")
        assert (REPO_ROOT / str(project.hello.source)).is_file()
        assert "test_ingrid_boot_slice_zig_uart" in {
            name for name, _ in project.sim.spade_tests
        }
        assert (
            REPO_ROOT / "sim/test/test_ingrid_boot_slice_zig_uart.py"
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
