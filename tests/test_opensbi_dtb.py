"""Host tests for Ingrid DTB generation, Ninja graph edges, and OpenSBI ELF audit."""

from __future__ import annotations

import importlib.util
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from pybuild.config.project import load_project
from pybuild.config.sources import RefKind
from pybuild.mapgen import render_platform_dts, render_platform_zig
from pybuild.ninja import graph as graph_gen
from pybuild.ninja.model import BlockerKind
from pybuild.tools.resolve import ToolInventory
from pybuild.tools.spec import ToolId

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_audit_module():
    script = REPO_ROOT / "platform" / "opensbi" / "audit_opensbi.py"
    spec = importlib.util.spec_from_file_location("ingrid_audit_opensbi", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestIngridDtsAndDtb:
    def test_render_platform_dts_matches_platform_map_and_fdt_contract(self) -> None:
        project = load_project(REPO_ROOT)
        pm = project.platform_map
        dts = render_platform_dts(pm)

        assert "/dts-v1/;" in dts
        assert 'stdout-path = "/soc/uart@20100";' in dts
        assert f"timebase-frequency = <{pm.core_clock_hz}>;" in dts
        assert 'compatible = "riscv";' in dts
        assert (
            'riscv,isa = "rv64imac_zicbom_zicbop_zicboz_zicntr_zicond_zicsr_'
            'zifencei_zihintntl_zihintpause_zihpm_zimop_zcb_zcmop_zba_zbb_zbs_'
            'sstc_svpbmt_svvptc";'
        ) in dts
        assert 'riscv,isa-base = "rv64i";' in dts
        assert (
            'riscv,isa-extensions = "i", "m", "a", "c", "zicbom", "zicbop", '
            '"zicboz", "zicntr", "zicond", "zicsr", "zifencei", "zihintntl", '
            '"zihintpause", "zihpm", "zimop", "zcb", "zcmop", "zba", "zbb", '
            '"zbs", "sstc", "svpbmt", "svvptc";'
        ) in dts
        assert (
            pm.cpu_isa_extensions.index("sstc")
            < pm.cpu_isa_extensions.index("svpbmt")
            < pm.cpu_isa_extensions.index("svvptc")
        )
        assert "riscv,cbom-block-size = <32>;" in dts
        assert "riscv,cboz-block-size = <32>;" in dts
        assert 'mmu-type = "riscv,sv39";' in dts
        assert 'compatible = "riscv,cpu-intc";' in dts

        assert "memory@80000000 {" in dts
        assert 'device_type = "memory";' in dts
        assert "reg = <0x0 0x80000000 0x0 0x04000000>;" in dts

        assert "plic: interrupt-controller@c000000 {" in dts
        assert 'compatible = "sifive,plic-1.0.0", "riscv,plic0";' in dts
        assert "reg = <0x0 0x0c000000 0x0 0x00400000>;" in dts
        assert "interrupts-extended = <&cpu0_intc 11 &cpu0_intc 9>;" in dts
        assert "riscv,ndev = <4>;" in dts

        assert "uart0: uart@20100 {" in dts
        assert 'compatible = "ingrid,uart-v1";' in dts
        assert "reg = <0x0 0x00020100 0x0 0x00000100>;" in dts
        assert "interrupts = <2>;" in dts
        assert f"clock-frequency = <{pm.core_clock_hz}>;" in dts

        assert "clint0: clint@20200 {" in dts
        assert 'compatible = "ingrid,clint-v1";' in dts
        assert "reg = <0x0 0x00020200 0x0 0x00000100>;" in dts

        assert "mailbox0: mailbox@20000 {" in dts
        assert 'compatible = "ingrid,mailbox-v1";' in dts
        assert "reg = <0x0 0x00020000 0x0 0x00000100>;" in dts
        assert "interrupts = <1>;" in dts

        assert "cache_ctrl0: cache-ctrl@20300 {" in dts
        assert 'compatible = "ingrid,cache-ctrl-v1";' in dts
        assert "reg = <0x0 0x00020300 0x0 0x00000100>;" in dts

        assert "shared_bram0: shared-bram@4000 {" in dts
        assert 'compatible = "ingrid,shared-bram-v1";' in dts
        assert "reg = <0x0 0x00004000 0x0 0x00004000>;" in dts

        assert "hdmi_text0: display-console@20400 {" in dts
        assert 'compatible = "ingrid,hdmi-text-v1";' in dts
        assert "reg = <0x0 0x00020400 0x0 0x00000200>," in dts
        assert "<0x0 0x00028000 0x0 0x00008000>," in dts
        assert "<0x0 0x00024000 0x0 0x00001000>," in dts
        assert "<0x0 0x00020600 0x0 0x00000100>;" in dts
        assert 'reg-names = "ctrl", "cells", "font", "pll";' in dts
        assert "interrupts = <3>;" in dts
        assert "ingrid,cols = <160>;" in dts
        assert "ingrid,rows = <45>;" in dts

    def test_dtc_compiles_ingrid_dts_with_zero_warnings_and_fdt_zig_parses_it(
        self, tmp_path: Path
    ) -> None:
        dtc = shutil.which("dtc")
        if dtc is None:
            pytest.skip("host dtc not installed")

        project = load_project(REPO_ROOT)
        dts_path = tmp_path / "ingrid.dts"
        dtb_path = tmp_path / "ingrid.dtb"
        dts_path.write_text(render_platform_dts(project.platform_map))

        proc = subprocess.run(
            [dtc, "-I", "dts", "-O", "dtb", "-o", str(dtb_path), str(dts_path)],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stderr.strip() == "", f"unexpected dtc warnings:\n{proc.stderr}"

        dtb_bytes = dtb_path.read_bytes()
        magic, totalsize, _off_struct, _off_strings, _off_rsv, version = struct.unpack_from(
            ">IIIIII", dtb_bytes, 0
        )
        assert magic == 0xD00D_FEED
        assert totalsize == len(dtb_bytes)
        assert totalsize < 0x10000  # must fit well inside 64 KiB DTB slot @ 0x801F_0000
        assert version >= 17

        # Verify kernel/src/fdt.zig parses the real dtc-compiled DTB cleanly.
        inv = ToolInventory(root=REPO_ROOT)
        zig = inv.resolve(ToolId.ZIG)
        if not zig.found or zig.path is None:
            pytest.skip("Zig toolchain not installed for fdt.zig parse verification")

        harness = tmp_path / "check_real_dtb.zig"
        # Copy fdt.zig + frame_alloc.zig into tmp_path so zig test can @embedFile the DTB.
        shutil.copy2(REPO_ROOT / "kernel" / "src" / "fdt.zig", tmp_path / "fdt.zig")
        shutil.copy2(
            REPO_ROOT / "kernel" / "src" / "frame_alloc.zig",
            tmp_path / "frame_alloc.zig",
        )
        platform_zig_path = tmp_path / "ingrid_platform.zig"
        platform_zig_path.write_text(render_platform_zig(project.platform_map))
        expected_hz = project.platform_map.core_clock_hz
        harness.write_text(
            'const std = @import("std");\n'
            'const fdt = @import("fdt.zig");\n'
            'const dtb = @embedFile("ingrid.dtb");\n'
            'test "kernel/src/fdt.zig parses real dtc-compiled ingrid.dtb" {\n'
            "    const cfg = try fdt.parseBootConfig(dtb, 0x801F_0000);\n"
            f"    try std.testing.expectEqual(@as(u32, {expected_hz}), cfg.timebase_hz);\n"
            "    try std.testing.expectEqual(@as(usize, 1), cfg.memoryRegions().len);\n"
            "    try std.testing.expectEqual(@as(u64, 0x8000_0000), cfg.memoryRegions()[0].start);\n"
            "    try std.testing.expectEqual(@as(u64, 0x8400_0000), cfg.memoryRegions()[0].end);\n"
            "    const plic = cfg.plic.?;\n"
            "    try std.testing.expectEqual(@as(u64, 0x0C00_0000), plic.base);\n"
            "    try std.testing.expectEqual(@as(u64, 0x0040_0000), plic.size);\n"
            "    try std.testing.expectEqual(@as(u32, 4), plic.ndev.?);\n"
            "    const uart = cfg.uart.?;\n"
            "    try std.testing.expectEqual(@as(u64, 0x0002_0100), uart.base);\n"
            "    try std.testing.expectEqual(@as(u64, 0x100), uart.size);\n"
            "    try std.testing.expectEqual(@as(u32, 2), uart.irq.?);\n"
            f"    try std.testing.expectEqual(@as(u32, {expected_hz}), uart.clock_hz.?);\n"
            "    const mbox = cfg.mailbox.?;\n"
            "    try std.testing.expectEqual(@as(u64, 0x0002_0000), mbox.base);\n"
            "    try std.testing.expectEqual(@as(u32, 1), mbox.irq.?);\n"
            "    const cc = cfg.cache_ctrl.?;\n"
            "    try std.testing.expectEqual(@as(u64, 0x0002_0300), cc.base);\n"
            "    const sb = cfg.shared_bram.?;\n"
            "    try std.testing.expectEqual(@as(u64, 0x0000_4000), sb.base);\n"
            "    try std.testing.expectEqual(@as(u64, 0x4000), sb.size);\n"
            "}\n"
        )
        zig_proc = subprocess.run(
            [
                str(zig.path),
                "test",
                "--dep",
                "platform",
                f"-Mroot={harness}",
                f"-Mplatform={platform_zig_path}",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert zig_proc.returncode == 0, f"zig test failed:\n{zig_proc.stdout}\n{zig_proc.stderr}"


class TestOpenSbiNinjaGraph:
    def test_opensbi_source_is_pinned(self) -> None:
        src = load_project(REPO_ROOT).source("opensbi")
        assert src.repo == "https://github.com/riscv-software-src/opensbi.git"
        assert src.ref is not None and src.ref.kind is RefKind.COMMIT
        assert src.ref.value == "bd613dd92113f683052acfb23d9dc8ba60029e0a"
        assert src.tag == "v1.6"

    def test_dtb_and_opensbi_edges_and_blockers(
        self, fake_repo: Path, tool_env
    ) -> None:
        shutil.rmtree(fake_repo / "build" / "src" / "opensbi")
        project = load_project(fake_repo)
        inv = ToolInventory(root=fake_repo, env=dict(tool_env))
        result = graph_gen.generate(project, inv)

        # mapgen produces ingrid.dts, and host dtc makes `dtb` ready.
        assert "build/generated/ingrid.dts" in result.content
        assert "build build/generated/ingrid.dtb: DTC_COMPILE build/generated/ingrid.dts" in result.content
        assert result.targets["dtb"].ready
        assert not result.targets["dtb"].in_group_alias

        # Without build/src/opensbi fetched, `opensbi` reports SOURCE_NOT_FETCHED
        # and never blocks the `firmware` group alias.
        osbi = result.targets["opensbi"]
        assert not osbi.ready
        assert not osbi.in_group_alias
        assert any(b.kind is BlockerKind.SOURCE_NOT_FETCHED for b in osbi.blockers)
        assert "firmware" in result.aliases

        # Once build/src/opensbi exists, OPENSBI_BUILD + OPENSBI_AUDIT emit cleanly.
        (fake_repo / "build" / "src" / "opensbi").mkdir(parents=True, exist_ok=True)
        for rel in (
            "platform/opensbi/build_opensbi.py",
            "platform/opensbi/audit_opensbi.py",
            "platform/opensbi/opensbi-ingrid-kbuild.patch",
            "platform/opensbi/configs/ingrid_defconfig",
            "platform/opensbi/drivers/fdt_serial_ingrid.c",
            "platform/opensbi/drivers/fdt_timer_ingrid.c",
            "platform/opensbi/drivers/fdt_ipi_ingrid.c",
            "platform/opensbi/drivers/fdt_reset_ingrid.c",
        ):
            p = fake_repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("// fixture\n")

        r2 = graph_gen.generate(project, inv)
        assert r2.targets["opensbi"].ready
        assert "build build/opensbi/fw_jump.elf build/opensbi/fw_jump.bin: OPENSBI_BUILD" in r2.content
        assert "build build/opensbi/fw_jump.audit.txt: OPENSBI_AUDIT build/opensbi/fw_jump.elf build/opensbi/fw_jump.bin" in r2.content
        assert "rv64imac_zicsr_zifencei" in r2.content


class TestOpenSbiElfAudit:
    def test_real_opensbi_fw_jump_passes_sign_extension_and_pmp_audit(self) -> None:
        elf_path = REPO_ROOT / "build" / "opensbi" / "fw_jump.elf"
        bin_path = REPO_ROOT / "build" / "opensbi" / "fw_jump.bin"
        if not elf_path.is_file() or not bin_path.is_file():
            pytest.skip("run `uv run ingrid build opensbi` to generate fw_jump.elf/.bin")

        mod = _load_audit_module()
        ok, issues, report = mod.audit_opensbi(
            elf_path=elf_path,
            bin_path=bin_path,
            repo_root=REPO_ROOT,
        )
        assert ok, f"OpenSBI audit failed:\n{report}"
        assert issues == []
        assert "sign_extended_ddr_pointers: 0" in report
        assert "pmp_budget: 5/8" in report

    def test_audit_catches_injected_sign_extended_ddr_pointer(
        self, tmp_path: Path
    ) -> None:
        elf_path = REPO_ROOT / "build" / "opensbi" / "fw_jump.elf"
        bin_path = REPO_ROOT / "build" / "opensbi" / "fw_jump.bin"
        if not elf_path.is_file() or not bin_path.is_file():
            pytest.skip("run `uv run ingrid build opensbi` to generate fw_jump.elf/.bin")

        mod = _load_audit_module()
        chk = mod._load_check_rv64i(REPO_ROOT)
        mutated = bytearray(elf_path.read_bytes())
        elf = chk._Elf(bytes(mutated))
        rodata = elf.sections[".rodata"]
        # Inject a sign-extended DDR pointer (0xFFFF_FFFF_8000_1234) into .rodata.
        struct.pack_into("<Q", mutated, rodata["offset"], 0xFFFF_FFFF_8000_1234)
        bad_elf = tmp_path / "bad_fw_jump.elf"
        bad_elf.write_bytes(mutated)

        ok, issues, _report = mod.audit_opensbi(
            elf_path=bad_elf,
            bin_path=bin_path,
            repo_root=REPO_ROOT,
        )
        assert not ok
        assert any("0xffffffff80001234" in issue for issue in issues)
