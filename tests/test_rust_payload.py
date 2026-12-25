"""Host tests for the greenfield Rust RV64I payload configuration and audit."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from pybuild.config.project import load_project
from sw.tools.check_rv64i import UnsupportedInstruction, audit_elf, decode_instruction

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestRustTargetConfig:
    def test_custom_target_is_rv64i_only(self) -> None:
        project = load_project(REPO_ROOT)
        spec = json.loads(
            (REPO_ROOT / str(project.rust_payload.target_spec)).read_text()
        )
        assert spec["llvm-target"] == "riscv64"
        assert spec["llvm-abiname"] == "lp64"
        assert spec["arch"] == "riscv64"
        assert spec["features"] == ""
        assert spec["atomic-cas"] is False
        assert spec["max-atomic-width"] == 0
        assert spec["relocation-model"] == "static"
        assert spec["panic-strategy"] == "abort"
        assert spec["target-pointer-width"] == 64

    def test_toolchain_pin_is_consistent(self) -> None:
        project = load_project(REPO_ROOT)
        cfg = project.rust_payload
        toolchain = tomllib.loads(
            (REPO_ROOT / str(cfg.toolchain_file)).read_text()
        )["toolchain"]
        assert toolchain["channel"] == cfg.toolchain
        assert "rust-src" in toolchain["components"]
        assert cfg.toolchain in (REPO_ROOT / "toolchain/install-rust.sh").read_text()
        # The lockfile keeps the no-external-crate build reproducible/offline.
        assert (REPO_ROOT / str(cfg.lockfile)).is_file()

    def test_rust_project_and_sim_test_inputs_exist(self) -> None:
        project = load_project(REPO_ROOT)
        cfg = project.rust_payload
        for path in (
            cfg.manifest, cfg.linker_script, cfg.target_spec,
            cfg.checker, *cfg.sources,
        ):
            assert (REPO_ROOT / str(path)).is_file(), path
        assert "test_ingrid_boot_slice_rust" in {
            name for name, _ in project.sim.spade_tests
        }
        rust_console = project.rust_console
        assert rust_console.crate_dir == cfg.crate_dir
        assert rust_console.features == ("uart-console",)
        assert rust_console.artifact_stem == "ingrid-console"
        assert rust_console.bin == Path("build/sw/rust-console/ingrid-console.bin")
        assert (
            REPO_ROOT / "sw/rust-payload/src/console.rs"
        ).is_file()
        assert "UART_BASE" in (REPO_ROOT / "sw/rust-payload/src/console.rs").read_text()
        generated_rs = REPO_ROOT / "build/generated/ingrid_platform.rs"
        if generated_rs.is_file():
            assert "UART_BASE" in generated_rs.read_text()
        # The panic park must not use core::hint::spin_loop(), which emits the
        # unsupported Zihintpause `pause` instruction on RV64.
        panic_src = (REPO_ROOT / "sw/rust-payload/src/panic.rs").read_text()
        assert "spin_loop" not in panic_src
        assert "ingrid_panic_park" in panic_src
        assert "ingrid_panic_park" in (
            REPO_ROOT / "sw/rust-payload/src/startup.rs"
        ).read_text()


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
        platform = json.loads(
            (REPO_ROOT / str(project.rust_payload.platform_json)).read_text()
        )
        for cfg in (project.rust_payload, project.rust_console):
            elf = REPO_ROOT / str(cfg.elf)
            if not elf.is_file():
                if cfg is project.rust_payload:
                    pytest.skip("run `ninja -f build/build.ninja rust-payload` first")
                continue
            report = audit_elf(elf, platform, REPO_ROOT / str(cfg.bin))
            assert "ISA audit: PASS" in report, cfg.elf
            assert "_start" in report
