"""Host-side tests for the HPS boot platform map and its rendered views.

These tests pin the contract in docs/19-hps-boot-handoff.md: the platform
map validation rules, the rendered firmware/Zig/SystemVerilog views, the
Intel HEX conversion format the Quartus on-chip RAM consumes, and the
cross-checks against the staged Platform Designer system.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from pybuild.config.platform_map import (
    MboxRegister,
    PlatformMapConfig,
    ReasonCode,
    Region,
)
from pybuild.config.project import load_project
from sw.tools.bin2hex import render_intel_hex, render_readmemh

REPO_ROOT = Path(__file__).resolve().parents[1]


def _base_config(**overrides) -> dict:
    cfg = dict(
        ram=Region("ram", 0x00000, 0x20000),
        boot=Region("boot", 0x00000, 0x4000),
        reserved=Region("reserved", 0x4000, 0x4000),
        payload=Region("payload", 0x8000, 0x18000),
        handoff=Region("handoff", 0x4000, 0x40),
        result=Region("result", 0x4040, 0x40),
        mailbox_core_base=0x20000,
        mailbox_core_span=0x100,
        mailbox_hps_page=0x8000,
        mailbox_hps_span=0x1000,
        mailbox_hps_window_base=0xFF200000,
        mailbox_regs=(MboxRegister("ID", 0x00),),
        mailbox_version=1,
        mailbox_id=0x1234,
        handoff_magic=0x100000000,
        result_magic=0x100000001,
        reasons=(ReasonCode("NONE", 0),),
    )
    cfg.update(overrides)
    return cfg


class TestPlatformMapValidation:
    def test_base_config_is_valid(self) -> None:
        PlatformMapConfig(**_base_config())

    def test_regions_must_be_contiguous_and_cover_the_ram(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(payload=Region("payload", 0x8000, 0x18001)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(reserved=Region("reserved", 0x5000, 0x3000)))
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(payload=Region("payload", 0x9000, 0x17000)))

    def test_handoff_and_result_must_not_overlap(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(result=Region("result", 0x4020, 0x40)))

    def test_mailbox_core_view_must_not_overlap_ram(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(mailbox_core_base=0x10000))

    def test_mailbox_hps_page_must_be_page_aligned(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(mailbox_hps_page=0x810))

    def test_register_offsets_must_fit_the_core_span(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(mailbox_regs=(MboxRegister("ID", 0x100),))
            )

    def test_uart_core_view_must_be_paired_and_non_overlapping(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(**_base_config(uart_core_base=0x20100))
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(uart_core_base=0x20080, uart_core_span=0x100)
            )
        PlatformMapConfig(
            **_base_config(uart_core_base=0x20100, uart_core_span=0x100)
        )

    def test_reason_codes_are_unique_and_byte_sized(self) -> None:
        with pytest.raises(ValueError):
            PlatformMapConfig(
                **_base_config(reasons=(ReasonCode("NONE", 0), ReasonCode("DUP", 0)))
            )


@pytest.fixture(scope="module")
def project():
    return load_project(REPO_ROOT)


class TestRealProjectMap:
    def test_regions_are_ordered_and_8_byte_aligned(self, project) -> None:
        pm = project.platform_map
        assert pm.boot.base == pm.ram.base == 0
        assert pm.boot.end == pm.reserved.base
        assert pm.reserved.end == pm.payload.base
        assert pm.payload.end == pm.ram.end
        for region in (pm.boot, pm.reserved, pm.payload, pm.handoff, pm.result):
            assert region.base % 8 == 0
            assert region.size % 8 == 0

    def test_mailbox_matches_the_staged_qsys_system(self, project) -> None:
        """The Qsys memory size and connection bases must equal the map."""
        pm = project.platform_map
        qsys = (REPO_ROOT / "platform/ghrd/soc_system.qsys").read_text()

        memory_size = re.search(
            r'<parameter name="memorySize" value="(\d+)" />', qsys
        )
        assert memory_size is not None, "onchip_memory2_0 memorySize not found"
        assert int(memory_size.group(1)) == pm.ram.size

        assert '<parameter name="initMemContent" value="true" />' in qsys
        assert (
            f'<parameter name="baseAddress" value="0x{pm.mailbox_core_base:08X}" />'
            in qsys
        )
        assert (
            f'<parameter name="baseAddress" value="0x{pm.mailbox_hps_page:08X}" />'
            in qsys
        )

    def test_mailbox_register_offsets_match_the_hw_contract(self, project) -> None:
        pm = project.platform_map
        expected = {
            "ID": 0x00, "CAPS": 0x08, "ENTRY_PC": 0x10, "IMG_BASE": 0x18,
            "IMG_LEN": 0x20, "REQ_META": 0x28, "DOORBELL": 0x30,
            "IRQ_STATUS": 0x38, "ACK": 0x40, "CORE_STATUS": 0x48,
            "DOORBELL_COUNT": 0x50,
        }
        assert {r.name: r.offset for r in pm.mailbox_regs} == expected

    def test_bootloader_and_payload_configs_use_the_generated_fragment(
        self, project
    ) -> None:
        for image in (project.bootloader, project.payload):
            assert image.linker_fragment is not None
            assert image.linker_fragment in image.generated_inputs
            assert image.march == "rv64i_zicsr"
            assert image.hex_format == "intel-hex"
            assert image.hex_word_bytes == 8
            assert image.hex_max_bytes is not None

    def test_rendered_views_agree_with_the_map(self, project) -> None:
        """Rendering is pure; compare against the checked-in generated files."""
        from pybuild.mapgen import (
            render_linker_fragment,
            render_mbox_pkg,
            render_platform_header,
            render_platform_json,
            render_platform_rust,
            render_platform_zig,
        )

        pm = project.platform_map
        header = render_platform_header(pm)
        assert f"#define INGRID_MAILBOX_BASE 0x{pm.mailbox_core_base:08X}" in header
        assert (
            f"#define INGRID_MAILBOX_HPS_PHYS_BASE 0x{pm.mailbox_hps_phys_base:08X}"
            in header
        )
        assert "#define INGRID_BOOT_REASON_BAD_COMMAND 1" in header

        ld = render_linker_fragment(pm)
        assert "INGRID_BOOT_STACK_TOP = 0x00004000;" in ld
        assert "INGRID_PAYLOAD_BASE = 0x00008000;" in ld

        rust = render_platform_rust(pm)
        assert "pub const BOOT_STACK_TOP: u64 = 0x4000;" in rust
        assert "pub const PAYLOAD_BASE: u64 = 0x8000;" in rust
        assert "pub const RESULT_MAGIC: u64 = 0x494e475249444f4b;" in rust
        assert "pub const HANDOFF_MAGIC_OFFSET: u64 = 0x0;" in rust
        assert "pub const RESULT_COUNTER_OFFSET: u64 = 0x8;" in rust
        assert "pub const MBOX_ID_VALUE: u64 = 0x494e47524d424f58;" in rust
        assert "pub const UART_BASE: u64 = 0x20100;" in rust
        assert "pub const UART_SPAN: u64 = 0x100;" in rust
        assert "pub const BOOT_REASON_NONE: u64 = 0;" in rust

        zig = render_platform_zig(pm)
        assert "pub const base: u64 = 0x20000;" in zig
        assert "pub const bad_command: u32 = 1;" in zig
        assert "pub const magic_offset: u64 = 0x0;" in zig

        pkg = render_mbox_pkg(pm)
        assert "INGRID_MBOX_DOORBELL_OFFSET = 8'h30;" in pkg
        assert "INGRID_MBOX_ID_VALUE = 64'h494e47524d424f58;" in pkg

        data = json.loads(render_platform_json(pm))
        assert data["mailbox"]["core_base"] == pm.mailbox_core_base
        assert data["handoff"]["magic"] == pm.handoff_magic
        assert data["payload"]["base"] == pm.payload.base
        assert data["uart"]["core_base"] == pm.uart_core_base
        assert data["uart"]["core_span"] == pm.uart_core_span

    def test_generated_files_match_the_renderers_when_present(self, project) -> None:
        from pybuild.mapgen import (
            render_linker_fragment,
            render_platform_header,
            render_platform_json,
            render_platform_rust,
            render_platform_zig,
        )

        generated = REPO_ROOT / "build/generated"
        if not (generated / "ingrid_platform.zig").is_file():
            pytest.skip("run the register-map target to render build/generated/")
        pm = project.platform_map
        expected = {
            "ingrid_platform.h": render_platform_header(pm),
            "ingrid_platform.ld": render_linker_fragment(pm),
            "ingrid_platform.rs": render_platform_rust(pm),
            "ingrid_platform.zig": render_platform_zig(pm),
            "ingrid_platform.json": render_platform_json(pm),
        }
        for name, text in expected.items():
            assert (generated / name).read_text() == text, name


class TestIntelHex:
    def test_word_index_records_and_checksums(self) -> None:
        # 12 bytes -> two 8-byte words, data bytes most-significant first,
        # word-index addresses; verified against the vendor altsyncram model.
        text = render_intel_hex(bytes(range(12)), 8)
        lines = text.strip().splitlines()
        assert lines == [
            ":080000000706050403020100DC",
            ":08000100000000000B0A0908D1",
            ":00000001FF",
        ]

    def test_record_data_is_big_endian_word_order(self) -> None:
        # The first bootloader word is 0x0000029700004137 (little-endian
        # bytes 37 41 00 00 97 02 00 00); altsyncram expects the record data
        # most-significant byte first, so the record bytes are reversed.
        raw_word = bytes.fromhex("3741000097020000")
        text = render_intel_hex(raw_word, 8)
        record = bytes.fromhex(text.splitlines()[0][1:])
        assert record[4:12] == raw_word[::-1]
        assert int.from_bytes(record[4:12], "big") == int.from_bytes(raw_word, "little")

    def test_extended_linear_address_records(self) -> None:
        data = b"\x11" * (8 * 0x10001)
        text = render_intel_hex(data, 8)
        assert ":020000040001F9" in text.splitlines()

    def test_pad_words_extends_to_the_full_depth(self) -> None:
        text = render_intel_hex(b"\x6f\x00\x00\x00", 8, pad_words=4)
        lines = text.splitlines()
        assert lines[0] == ":08000000000000000000006F89"
        assert lines[1] == ":080001000000000000000000F7"
        assert lines[2] == ":080002000000000000000000F6"
        assert lines[3] == ":080003000000000000000000F5"
        assert lines[4] == ":00000001FF"
        with pytest.raises(ValueError):
            render_intel_hex(b"\x6f" * 16, 8, pad_words=1)

    def test_readmemh_output_is_unchanged(self) -> None:
        text = render_readmemh(b"\x01\x02\x03\x04", 4, 0x80000000)
        assert text == "@80000000\n04030201\n"


class TestBin2HexCli:
    def test_converter_cli_outputs_intel_hex(self, tmp_path: Path) -> None:
        import subprocess
        import sys

        src = tmp_path / "image.bin"
        out = tmp_path / "image.hex"
        src.write_bytes(b"\x6f\x00\x00\x00")
        subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "sw/tools/bin2hex.py"),
                str(src),
                str(out),
                "--word-bytes",
                "8",
                "--format",
                "intel-hex",
            ],
            check=True,
        )
        assert out.read_text().splitlines() == [
            ":08000000000000000000006F89",
            ":00000001FF",
        ]

    def test_converter_cli_rejects_oversized_images(self, tmp_path: Path) -> None:
        import subprocess
        import sys

        src = tmp_path / "image.bin"
        out = tmp_path / "image.hex"
        src.write_bytes(b"\x00" * 9)
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "sw/tools/bin2hex.py"),
                str(src),
                str(out),
                "--word-bytes",
                "8",
                "--format",
                "intel-hex",
                "--max-bytes",
                "8",
            ],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 1
        assert "exceeding" in proc.stderr
        assert not out.exists()
