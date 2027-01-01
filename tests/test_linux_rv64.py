"""Host tests for Buildroot RV64IMAC Linux DTB generation, Ninja graph, and ELF audit."""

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
from pybuild.ninja import graph as graph_gen
from pybuild.ninja.model import BlockerKind
from pybuild.tools.resolve import ToolInventory

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module(rel_path: str, mod_name: str):
    script = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(mod_name, script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_minimal_rv64_elf(code_bytes: bytes, e_flags: int = 0x1) -> bytes:
    """Build a tiny valid little-endian ELF64 EM_RISCV binary with one .text section."""
    shstrtab = b"\x00.text\x00.shstrtab\x00"
    ehdr_size = 64
    text_off = ehdr_size
    shstr_off = text_off + len(code_bytes)
    shoff = (shstr_off + len(shstrtab) + 7) & ~7
    pad = b"\x00" * (shoff - (shstr_off + len(shstrtab)))

    e_ident = bytes([
        0x7F, ord("E"), ord("L"), ord("F"),
        2,  # ELFCLASS64
        1,  # ELFDATA2LSB
        1,  # EV_CURRENT
        0, 0, 0, 0, 0, 0, 0, 0, 0,
    ])
    ehdr = e_ident + struct.pack(
        "<HHIQQQIHHHHHH",
        2,          # ET_EXEC
        243,        # EM_RISCV
        1,          # EV_CURRENT
        0x80200000, # e_entry
        0,          # e_phoff
        shoff,      # e_shoff
        e_flags,    # e_flags (soft-float = 0)
        64,         # e_ehsize
        0,          # e_phentsize
        0,          # e_phnum
        64,         # e_shentsize
        3,          # e_shnum
        2,          # e_shstrndx
    )
    sh_null = struct.pack("<IIQQQQIIQQ", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    sh_text = struct.pack(
        "<IIQQQQIIQQ",
        1,          # ".text"
        1,          # SHT_PROGBITS
        0x6,        # SHF_ALLOC | SHF_EXECINSTR
        0x80200000,
        text_off,
        len(code_bytes),
        0, 0, 4, 0,
    )
    sh_shstr = struct.pack(
        "<IIQQQQIIQQ",
        7,          # ".shstrtab"
        3,          # SHT_STRTAB
        0,
        0,
        shstr_off,
        len(shstrtab),
        0, 0, 1, 0,
    )
    return ehdr + code_bytes + shstrtab + pad + sh_null + sh_text + sh_shstr


class TestLinuxRv64Dts:
    def test_render_linux_dts_matches_platform_map_and_consoles(self) -> None:
        mod = _load_module("platform/linux-rv64/gen_linux_dts.py", "ingrid_gen_linux_dts")
        project = load_project(REPO_ROOT)
        pm = project.platform_map
        dts = mod.render_linux_dts(pm)

        assert 'bootargs = "earlycon console=ttyING0 loglevel=7 rdinit=/init";' in dts
        assert 'stdout-path = "/soc/uart@20100";' in dts
        assert 'compatible = "ingrid,uart-v1";' in dts
        assert 'mmu-type = "riscv,sv39";' in dts
        assert f'riscv,isa = "{pm.cpu_isa_string}";' in dts
        assert f'riscv,isa-base = "{pm.cpu_isa_base}";' in dts
        assert '"zba"' in dts
        assert '"zbb"' in dts
        assert '"zbs"' in dts
        assert '"zicbom"' in dts
        assert '"zicboz"' in dts
        assert '"zicond"' in dts
        assert '"sstc", "svpbmt", "svvptc"' in dts
        assert "riscv,cbom-block-size = <32>;" in dts
        assert "riscv,cboz-block-size = <32>;" in dts
        assert "reg = <0x0 0x80000000 0x0 0x04000000>;" in dts
        assert 'compatible = "sifive,plic-1.0.0", "riscv,plic0";' in dts

        # Alternate BRAM/SBI console preset (--console hvc0) stays selectable without rebuilding Image.
        dts_hvc0 = mod.render_linux_dts(pm, console="hvc0")
        assert 'bootargs = "earlycon=sbi console=hvc0 loglevel=7 rdinit=/init";' in dts_hvc0
        assert 'stdout-path = "/soc/uart@20100";' in dts_hvc0

    def test_linux_kernel_config_syncs_isa_uart_and_keeps_softfloat_up(self) -> None:
        cfg_text = (
            REPO_ROOT / "platform" / "linux-rv64" / "board" / "ingrid" / "linux-6.12.config"
        ).read_text(encoding="utf-8")
        for sym in (
            "CONFIG_RISCV_ISA_C=y",
            "CONFIG_RISCV_ISA_ZBA=y",
            "CONFIG_RISCV_ISA_ZBB=y",
            "CONFIG_RISCV_ISA_ZICBOM=y",
            "CONFIG_RISCV_ISA_ZICBOZ=y",
            "CONFIG_RISCV_ISA_SVPBMT=y",
            "CONFIG_RISCV_DMA_NONCOHERENT=y",
            "CONFIG_RISCV_TIMER=y",
            "CONFIG_SERIAL_INGRID_UART=y",
            "CONFIG_SERIAL_INGRID_UART_CONSOLE=y",
            "CONFIG_HVC_RISCV_SBI=y",
            "CONFIG_SERIAL_EARLYCON_RISCV_SBI=y",
            "# CONFIG_FPU is not set",
            "# CONFIG_VECTOR is not set",
            "# CONFIG_SMP is not set",
            "# CONFIG_RISCV_ISA_ZBC is not set",
            "# CONFIG_RISCV_ISA_SVNAPOT is not set",
            "# CONFIG_RISCV_ISA_ZAWRS is not set",
            "# CONFIG_RISCV_ISA_VENDOR_EXT_ANDES is not set",
        ):
            assert sym in cfg_text, f"missing {sym!r} in linux-6.12.config"

    def test_buildroot_defconfig_bundles_softfloat_python3_and_kernel_patch(self) -> None:
        defcfg = (
            REPO_ROOT / "platform" / "linux-rv64" / "configs" / "ingrid_rv64imac_defconfig"
        ).read_text(encoding="utf-8")
        assert "BR2_RISCV_ABI_LP64=y" in defcfg
        assert "# BR2_RISCV_ISA_RVF is not set" in defcfg
        assert "# BR2_RISCV_ISA_RVD is not set" in defcfg
        assert "# BR2_RISCV_ISA_RVV is not set" in defcfg
        assert "BR2_SHARED_LIBS=y" in defcfg
        assert "BR2_PACKAGE_PYTHON3=y" in defcfg
        assert "BR2_PACKAGE_PYTHON3_PYC_ONLY=y" in defcfg
        assert (
            'BR2_LINUX_KERNEL_PATCH="$(BR2_EXTERNAL_INGRID_RV64_PATH)/board/ingrid/patches/linux"'
            in defcfg
        )
        patch_path = (
            REPO_ROOT
            / "platform"
            / "linux-rv64"
            / "board"
            / "ingrid"
            / "patches"
            / "linux"
            / "0001-tty-serial-add-ingrid-uart.patch"
        )
        assert patch_path.is_file()
        patch_text = patch_path.read_text(encoding="utf-8")
        assert "drivers/tty/serial/ingrid_uart.c" in patch_text
        assert "OF_EARLYCON_DECLARE(ingrid_uart," in patch_text
        assert "EARLYCON_DECLARE(ingrid_uart," in patch_text

    def test_dtc_compiles_linux_dts_with_zero_warnings(self, tmp_path: Path) -> None:
        dtc = shutil.which("dtc")
        if dtc is None:
            pytest.skip("host dtc not installed")

        dts_mod = _load_module("platform/linux-rv64/gen_linux_dts.py", "ingrid_gen_linux_dts")
        audit_mod = _load_module("platform/linux-rv64/audit_linux_rv64.py", "ingrid_audit_linux_rv64")
        project = load_project(REPO_ROOT)

        for console in ("ttyING0", "hvc0"):
            dts_path = tmp_path / f"ingrid-linux-{console}.dts"
            dtb_path = tmp_path / f"ingrid-linux-{console}.dtb"
            dts_path.write_text(dts_mod.render_linux_dts(project.platform_map, console=console))

            proc = subprocess.run(
                [dtc, "-I", "dts", "-O", "dtb", "-o", str(dtb_path), str(dts_path)],
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, proc.stderr
            assert proc.stderr.strip() == "", f"unexpected dtc warnings:\n{proc.stderr}"

            issues, dtb_size = audit_mod.audit_dtb(dtb_path, expected_console=console)
            assert issues == []
            assert 0 < dtb_size < 64 * 1024

    def test_kernel_patch_hash_detects_patch_edits(self, tmp_path: Path) -> None:
        mod = _load_module("platform/linux-rv64/build_linux_rv64.py", "ingrid_build_linux_rv64")
        pdir = tmp_path / "board" / "ingrid" / "patches" / "linux"
        pdir.mkdir(parents=True)
        h0 = mod.compute_kernel_patch_hash(tmp_path)
        (pdir / "0001-test.patch").write_text("--- a\n+++ b\n", encoding="utf-8")
        h1 = mod.compute_kernel_patch_hash(tmp_path)
        (pdir / "0001-test.patch").write_text("--- a\n+++ b\n+changed\n", encoding="utf-8")
        h2 = mod.compute_kernel_patch_hash(tmp_path)
        assert len({h0, h1, h2}) == 3


class TestLinuxRv64NinjaGraph:
    def test_buildroot_source_is_pinned(self) -> None:
        src = load_project(REPO_ROOT).source("buildroot")
        assert src.repo == "https://github.com/buildroot/buildroot.git"
        assert src.ref is not None and src.ref.kind is RefKind.COMMIT
        assert src.ref.value == "679b9ead7620bbf193620d1ebf56f53c1764d37a"
        assert src.tag == "2026.02.3"

    def test_linux_rv64_blockers_and_ready_edges(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        inv = ToolInventory(root=fake_repo, env=dict(tool_env))
        r1 = graph_gen.generate(project, inv)

        # Without build/src/buildroot fetched, linux-rv64 reports SOURCE_NOT_FETCHED
        # and never blocks the `firmware` group alias.
        target = r1.targets["linux-rv64"]
        assert not target.ready
        assert not target.in_group_alias
        assert any(b.kind is BlockerKind.SOURCE_NOT_FETCHED for b in target.blockers)
        assert "firmware" in r1.aliases

        # Once build/src/buildroot exists, DTS + DTB + Buildroot + Audit edges emit cleanly.
        (fake_repo / "build" / "src" / "buildroot").mkdir(parents=True, exist_ok=True)
        for rel in (
            "platform/linux-rv64/build_linux_rv64.py",
            "platform/linux-rv64/gen_linux_dts.py",
            "platform/linux-rv64/audit_linux_rv64.py",
            "platform/linux-rv64/external.desc",
            "platform/linux-rv64/external.mk",
            "platform/linux-rv64/Config.in",
            "platform/linux-rv64/configs/ingrid_rv64imac_defconfig",
            "platform/linux-rv64/board/ingrid/linux-6.12.config",
            "platform/linux-rv64/board/ingrid/patches/linux/0001-tty-serial-add-ingrid-uart.patch",
            "platform/linux-rv64/board/ingrid/rootfs_overlay/init",
            "platform/linux-rv64/board/ingrid/rootfs_overlay/etc/profile",
        ):
            p = fake_repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# fixture\n")

        r2 = graph_gen.generate(project, inv)
        assert r2.targets["linux-rv64"].ready
        assert "build build/linux-rv64/ingrid-linux.dts: LINUX_RV64_DTS" in r2.content
        assert "build build/linux-rv64/ingrid-linux.dtb: DTC_COMPILE build/linux-rv64/ingrid-linux.dts" in r2.content
        assert "build build/linux-rv64/Image build/linux-rv64/vmlinux build/linux-rv64/busybox: LINUX_RV64_BUILD" in r2.content
        assert "build build/linux-rv64/linux-rv64.audit.txt: LINUX_RV64_AUDIT" in r2.content


class TestLinuxRv64Audit:
    def test_audit_catches_fp_and_hardfloat_abi_and_allows_master_extensions(
        self, tmp_path: Path
    ) -> None:
        audit_mod = _load_module("platform/linux-rv64/audit_linux_rv64.py", "ingrid_audit_linux_rv64")

        # Clean RV64I NOP (addi x0, x0, 0 = 0x00000013) passes.
        clean_elf = tmp_path / "clean.elf"
        clean_elf.write_bytes(_make_minimal_rv64_elf(struct.pack("<I", 0x00000013)))
        issues, stats = audit_mod.scan_elf_isa(clean_elf, "clean")
        assert issues == []
        assert stats["fp_vec"] == 0 and stats["zicboz"] == 0 and stats["zicond"] == 0 and stats["sstc"] == 0

        # Hard-float ABI flag (EF_RISCV_FLOAT_ABI_DOUBLE = 0x4) is rejected.
        hf_elf = tmp_path / "hf.elf"
        hf_elf.write_bytes(_make_minimal_rv64_elf(struct.pack("<I", 0x00000013), e_flags=0x5))
        issues, _ = audit_mod.scan_elf_isa(hf_elf, "hf")
        assert any("non-soft-float" in m for m in issues)

        # Supported master extensions (sh1add, clz, bseti, cbo.zero, czero.eqz, csrw stimecmp) are accepted and counted.
        # sh1add x1,x2,x3 = 0x203120B3; clz x1,x2 = 0x60011093; bseti x1,x2,1 = 0x28111093
        ext_code = struct.pack(
            "<IIIIII",
            0x203120B3,
            0x60011093,
            0x28111093,
            0x0040200F,
            0x0E20D0B3,
            0x14D51073,
        )
        ext_elf = tmp_path / "ext.elf"
        ext_elf.write_bytes(_make_minimal_rv64_elf(ext_code))
        issues, stats = audit_mod.scan_elf_isa(ext_elf, "ext")
        assert issues == []
        assert stats["fp_vec"] == 0
        assert stats["zba"] == 1
        assert stats["zbb"] == 1
        assert stats["zbs"] == 1
        assert stats["zicboz"] == 1
        assert stats["zicond"] == 1
        assert stats["sstc"] == 1

        # Injected FLW (opcode 0x07) is still strictly rejected.
        bad_elf = tmp_path / "bad.elf"
        bad_elf.write_bytes(_make_minimal_rv64_elf(struct.pack("<I", 0x00002007)))
        issues, stats = audit_mod.scan_elf_isa(bad_elf, "bad")
        assert stats["fp_vec"] == 1
        assert any("FP/V" in m for m in issues)

    def test_target_dir_audit_scans_python3_and_shared_libs(self, tmp_path: Path) -> None:
        audit_mod = _load_module("platform/linux-rv64/audit_linux_rv64.py", "ingrid_audit_linux_rv64")
        tdir = tmp_path / "target"
        (tdir / "usr" / "bin").mkdir(parents=True)
        (tdir / "usr" / "lib").mkdir(parents=True)

        clean_bytes = _make_minimal_rv64_elf(struct.pack("<I", 0x00000013))
        (tdir / "usr" / "bin" / "python3.14").write_bytes(clean_bytes)
        (tdir / "usr" / "lib" / "libpython3.14.so").write_bytes(clean_bytes)
        (tdir / "usr" / "bin" / "python3").symlink_to("python3.14")

        issues, totals = audit_mod.scan_target_dir_elfs(tdir)
        assert issues == []
        assert totals["files"] == 2
        assert totals["has_python3"] is True
        assert totals["fp_vec"] == 0

        # A hard-float/FP shared library inside target/ must fail the audit.
        (tdir / "usr" / "lib" / "bad_ext.so").write_bytes(
            _make_minimal_rv64_elf(struct.pack("<I", 0x00002007))
        )
        bad_issues, bad_totals = audit_mod.scan_target_dir_elfs(tdir)
        assert bad_totals["files"] == 3
        assert bad_totals["fp_vec"] == 1
        assert any("bad_ext.so" in m for m in bad_issues)

    def test_real_built_linux_rv64_passes_audit(self) -> None:
        base = REPO_ROOT / "build" / "linux-rv64"
        paths = [base / n for n in ("Image", "vmlinux", "busybox", "ingrid-linux.dtb")]
        if not all(p.is_file() for p in paths):
            pytest.skip("run `uv run ingrid build linux-rv64` to generate Linux RV64 artifacts")

        audit_mod = _load_module("platform/linux-rv64/audit_linux_rv64.py", "ingrid_audit_linux_rv64")
        target_dir = base / "out" / "target"
        ok, issues, report = audit_mod.audit_linux_rv64(
            image_path=paths[0],
            vmlinux_path=paths[1],
            busybox_path=paths[2],
            dtb_path=paths[3],
            target_dir=target_dir if target_dir.is_dir() else None,
        )
        assert ok, f"Linux RV64 audit failed:\n{report}"
        assert issues == []
        assert "fp_vec=0" in report
        if target_dir.is_dir():
            assert "python3=True" in report


class TestHpsBramConsole:
    def test_bram_console_ring_abi_and_wraparound(self) -> None:
        mod = _load_module(
            "platform/linux-rv64/hps_bram_console.py", "ingrid_hps_bram_console"
        )
        driver_src = (
            REPO_ROOT / "platform" / "opensbi" / "drivers" / "fdt_serial_ingrid.c"
        ).read_text(encoding="utf-8")

        # Verify shared-BRAM ABI constants stay aligned with OpenSBI driver and PlatformMapConfig.
        pm = load_project(REPO_ROOT).platform_map
        assert f"0x{mod.CON_MAGIC:08X}U" in driver_src
        assert f"INGRID_BRAM_CON_TX_SIZE\t\t{mod.TX_SIZE}U" in driver_src
        assert f"INGRID_BRAM_CON_RX_SLOTS\t{mod.RX_SLOTS}U" in driver_src
        assert "INGRID_BRAM_CON_HDR_BOOT_EPOCH\t0x28UL" in driver_src
        assert mod.HDR_BOOT_EPOCH == mod.CON_BASE + 0x28
        assert mod.CON_BASE == 0x4400
        assert mod.CON_BASE >= pm.result.end
        assert mod.CON_BASE + 0x400 <= pm.m2s_events.base
        assert mod.RX_BUF_OFF + mod.RX_SLOTS * 4 <= mod.CON_BASE + 0x400

        # Exercise 32-bit aligned BramWindow helpers against an in-memory buffer.
        buf = bytearray(mod.BRAM_SIZE)

        class _MemBram(mod.BramWindow):
            def __init__(self) -> None:
                self._buf = buf

            def read32(self, off: int) -> int:
                assert (off & 3) == 0
                return struct.unpack_from("<I", self._buf, off)[0]

            def write32(self, off: int, val: int) -> None:
                assert (off & 3) == 0
                struct.pack_into("<I", self._buf, off, val & 0xFFFFFFFF)

        bram = _MemBram()
        tx_tail, rx_head, boot_epoch = mod.init_console_ring(
            bram, mod.FLAG_ATTACHED | mod.FLAG_NO_UART_WAIT, reset_ptrs=True
        )
        assert (tx_tail, rx_head, boot_epoch) == (0, 0, 0)
        assert bram.read32(mod.HDR_MAGIC) == mod.CON_MAGIC
        assert bram.read32(mod.HDR_VERSION) == mod.CON_VERSION
        assert bram.read32(mod.HDR_FLAGS) == (mod.FLAG_ATTACHED | mod.FLAG_NO_UART_WAIT)

        # Simulate OpenSBI incrementing BOOT_EPOCH on reboot and re-attaching.
        bram.write32(mod.HDR_BOOT_EPOCH, 3)
        bram.write32(mod.HDR_TX_TAIL, 12)
        bram.write32(mod.HDR_RX_HEAD, 5)
        assert mod.init_console_ring(bram, mod.FLAG_ATTACHED, reset_ptrs=False) == (12, 5, 3)
        assert mod.init_console_ring(bram, mod.FLAG_ATTACHED, reset_ptrs=True) == (0, 0, 3)

        # Write payload across the 512-byte ring wrap boundary at an unaligned start.
        payload = b"OpenSBI-80MHz-wrap-check!"
        start = mod.TX_SIZE - 7
        for i, byte_val in enumerate(payload):
            buf[mod.TX_BUF_OFF + ((start + i) & mod.TX_MASK)] = byte_val
        assert bram.read_tx_bytes(start, len(payload)) == payload

        # Write RX bytes across slot wrap boundary and confirm 32-bit slot encoding.
        for slot_idx, byte_val in enumerate(b"ls\r", start=mod.RX_SLOTS - 1):
            bram.write_rx_byte(slot_idx, byte_val)
            word = bram.read32(mod.RX_BUF_OFF + ((slot_idx & mod.RX_MASK) * 4))
            assert word == byte_val
