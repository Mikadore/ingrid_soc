"""Test fixtures: a minimal fake repo + deterministic tool environment.

The fake environment makes every test independent of the host machine:
tool resolution sees only fake executables on a fake PATH, a fake $HOME
(vendor-default install patterns), and a fake repo checkout with the
same layout the real one has.
"""

from __future__ import annotations

import os
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# Fake version lines printed by the fake executables for any invocation.
FAKE_TOOLS: dict[str, str] = {
    "uv": "uv 0.12.13",
    "ninja": "1.13.2",
    "git": "git version 2.56.0",
    "gcc": "gcc (GCC) 16.2.1",
    "g++": "g++ (GCC) 16.2.1",
    "cmake": "cmake version 4.3.0",
    "conan": "Conan version 2.36.0",
    "clang-tidy": "Homebrew LLVM version 23.1.8",
    "clang-format": "Homebrew clang-format version 23.1.8",
    "bender": "Bender 0.31.0",
    "swim": "swim v0.21.0",
    "cargo": "cargo 1.103.0-nightly (fake)",
    "verilator": "Verilator 5.054 2026-11-01",
    "qemu-system-riscv32": "QEMU emulator version 10.2.2",
    "dtc": "Version: DTC 1.7.3-dirty",
    "sgdisk": "GPT fdisk (sgdisk) version 1.0.10",
    "parted": "parted (GNU parted) 3.6",
    "mkfs.ext4": "mke2fs 1.47.3 (8-Jul-2025)",
    "dd": "dd (coreutils) 9.10",
    "mcopy": "mcopy (GNU mtools) 4.0.49",
    "mkfs.vfat": "mkfs.fat 4.2 (no version probe configured)",
    "mkimage": "mkimage version 2026.07",
    "arm-none-eabi-gcc": "arm-none-eabi-gcc (GCC) 13.2.0",
    "arm-linux-gnueabihf-gcc": "arm-linux-gnueabihf-gcc (Linaro GCC 7.5.0)",
}


def _fake_exe(path: Path, version_line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho '{version_line}'\n")
    path.chmod(0o755)


def _touch(path: Path, content: str = "// placeholder\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    """Minimal repo checkout with the layout the configuration expects."""
    root = tmp_path / "repo"
    for name in (
        "smoke_blinky",
        "smoke_axil_periph",
        "smoke_axi_mem",
        "avalon_mm_fixture",
        "de10_nano_blinky",
    ):
        _touch(root / "rtl" / f"{name}.sv")
    for name in (
        "ingrid_pkg",
        "ingrid_alu",
        "ingrid_regfile",
        "ingrid_fetch",
        "ingrid_branch",
        "ingrid_decode",
        "ingrid_dpram",
        "ingrid_memory",
        "ingrid_core",
        "ingrid_core_slot",
    ):
        _touch(root / "rtl" / "ingrid" / f"{name}.sv")
    for name in (
        "test_smoke_blinky",
        "test_smoke_axil",
        "test_smoke_axi_mem",
        "test_avalon_mm_fixture",
        "test_rv64_alu",
        "test_rv64_decode",
        "test_ingrid_dpram",
        "test_ingrid_dpram_collision",
        "test_ingrid_core_slot",
        "test_ingrid_boot_slice",
        "test_ingrid_boot_slice_zig_uart",
        "test_ingrid_boot_slice_umode",
        "test_ingrid_spade_umode_pmp",
        "test_ingrid_spade_smode",
        "test_ingrid_spade_sv39",
        "test_ingrid_spade_zicntr",
        "test_ingrid_spade_zimop_zcmop_zihpm",
        "test_ingrid_spade_czbb",
        "test_ingrid_spade_zba_zbs",
        "test_ingrid_spade_atomics",
        "test_ingrid_spade_zicbom",
        "test_ingrid_spade_zicboz",
        "test_ingrid_spade_zicond",
        "test_ingrid_spade_hints",
        "test_spade_decompress",
        "test_spade_bitmanip",
        "test_spade_pmp",
        "test_spade_mmu",
        "test_ingrid_uart_irq",
        "test_spade_clint",
        "test_spade_plic",
        "test_spade_hdmi_timing",
        "test_spade_hdmi_ctrl",
        "test_spade_hdmi_pixel_gen",
        "test_spade_adv7513_i2c",
        "test_ingrid_hdmi",
        "test_ingrid_clint_irq",
        "test_ingrid_kernel_boot",
        "test_ingrid_uart_rx_probe",
        "test_ingrid_cache_ctrl",
        "test_spade_cache_l1_v0",
        "test_ingrid_ddr_wrapper",
        "test_ingrid_spade_svpbmt",
    ):
        _touch(root / "sim" / "test" / f"{name}.py", "# cocotb test module placeholder\n")
    for name in ("hello.zig", "link.ld"):
        _touch(root / "sw" / "hello" / name)
    for name in ("bringup.zig", "link.ld"):
        _touch(root / "sw" / "rv64-bringup" / name)
    for name in ("bootloader.zig", "link.ld"):
        _touch(root / "sw" / "bootloader" / name)
    for name in ("payload.zig", "link.ld"):
        _touch(root / "sw" / "payload" / name)
    for name in ("uart-payload.zig", "link.ld"):
        _touch(root / "sw" / "uart-payload" / name)
    for name in ("umode-payload.zig", "link.ld"):
        _touch(root / "sw" / "umode-payload" / name)
    for name in ("uart-rx-probe.zig", "link.ld"):
        _touch(root / "sw" / "uart-rx-probe" / name)
    for name in ("ddr-proof.zig", "link.ld"):
        _touch(root / "sw" / "ddr-proof" / name)
    for name in (
        "firmware.zig", "arch.zig", "mmio.zig", "clint.zig",
        "mailbox.zig", "uart.zig", "evidence.zig", "pmp.zig",
    ):
        _touch(root / "sw" / "zig" / name)
    for path in (
        "kernel/build.zig",
        "kernel/build.zig.zon",
        "kernel/link.ld",
        "kernel/link_opensbi.ld",
        "kernel/src/main.zig",
        "kernel/src/main_opensbi.zig",
        "kernel/src/lib.zig",
        "kernel/src/arch.zig",
        "kernel/src/sbi.zig",
        "kernel/src/opensbi.zig",
        "kernel/src/fdt.zig",
        "kernel/src/plic.zig",
        "kernel/src/m2s_events.zig",
        "kernel/src/clint.zig",
        "kernel/src/mmio.zig",
        "kernel/src/uart.zig",
        "kernel/src/handoff.zig",
        "kernel/src/mem.zig",
        "kernel/src/frame_alloc.zig",
        "kernel/src/frame_alloc_test.zig",
        "kernel/src/mmu.zig",
        "kernel/src/mmu_test.zig",
        "kernel/src/fmt.zig",
        "kernel/src/log.zig",
        "kernel/src/panic.zig",
        "kernel/src/trap.zig",
        "kernel/src/timer.zig",
        "kernel/src/mailbox.zig",
        "kernel/src/ipc.zig",
        "kernel/src/ipc_v2.zig",
    ):
        _touch(root / path)
    _touch(root / "sw" / "tools" / "bin2hex.py", "#!/usr/bin/env python3\n")
    _touch(root / "sw" / "tools" / "check_rv64i.py", "#!/usr/bin/env python3\n")
    _touch(root / "sw" / "tools" / "elf_views.py", "#!/usr/bin/env python3\n")
    # Rust HPS workspace (root manifest/lock + explicit library/CLI sources).
    for path in (
        "Cargo.toml",
        "Cargo.lock",
        ".cargo/config.toml",
        "hps/ingrid-hps/Cargo.toml",
        "hps/ingrid-hps/build.rs",
        "hps/ingrid-hps/src/async_ipc.rs",
        "hps/ingrid-hps/src/backend.rs",
        "hps/ingrid-hps/src/config.rs",
        "hps/ingrid-hps/src/error.rs",
        "hps/ingrid-hps/src/ghrd.rs",
        "hps/ingrid-hps/src/hps.rs",
        "hps/ingrid-hps/src/irq.rs",
        "hps/ingrid-hps/src/lib.rs",
        "hps/ingrid-hps/src/linux/dev_mem.rs",
        "hps/ingrid-hps/src/linux/fpga_manager.rs",
        "hps/ingrid-hps/src/linux/mod.rs",
        "hps/ingrid-hps/src/linux/uio.rs",
        "hps/ingrid-hps/src/mapping.rs",
        "hps/ingrid-hps/src/mmio.rs",
        "hps/ingrid-hps/src/protocol/boot.rs",
        "hps/ingrid-hps/src/protocol/bram.rs",
        "hps/ingrid-hps/src/protocol/cache_ctrl.rs",
        "hps/ingrid-hps/src/protocol/ddr.rs",
        "hps/ingrid-hps/src/protocol/ipc.rs",
        "hps/ingrid-hps/src/protocol/m2s.rs",
        "hps/ingrid-hps/src/protocol/mailbox.rs",
        "hps/ingrid-hps/src/protocol/mod.rs",
        "hps/ingrid-hps/src/sim/backend.rs",
        "hps/ingrid-hps/src/sim/mod.rs",
        "hps/ingrid-hps/src/sim/protocol.rs",
        "hps/ingrid-hps/src/tests.rs",
        "hps/ingrid-hps/tests/verilator_e2e.rs",
        "hps/cli/Cargo.toml",
        "hps/cli/src/main.rs",
        "hps/cli/tests/verilator_cli_e2e.rs",
    ):
        _touch(root / path)
    # Platform Designer IP wrappers + standalone Verilator HPS fabric harness.
    for path in (
        "platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv",
        "platform/ghrd/ip/ingrid_bringup/ingrid_bringup.sv",
        "platform/ghrd/ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv",
        "platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv",
        "platform/ghrd/ip/ingrid_uart/ingrid_uart_wrapper.sv",
        "platform/ghrd/ip/ingrid_clint/ingrid_clint_wrapper.sv",
        "platform/ghrd/ip/ingrid_plic/ingrid_plic_wrapper.sv",
        "platform/ghrd/ip/ingrid_hdmi/ingrid_hdmi_wrapper.sv",
        "sim/verilator/ingrid_fabric_sim_top.sv",
        "sim/verilator/ingrid_fabric_sim.cpp",
        "sim/verilator/sim_protocol.hpp",
        "sim/verilator/spike_cosim.cpp",
        "sim/verilator/spike_cosim.hpp",
        "sim/verilator/CMakeLists.txt",
        "sim/verilator/conanfile.txt",
        "sim/verilator/conan.lock",
        ".clang-tidy",
        ".clang-format",
    ):
        _touch(root / path)
    # pybuild sources the map/render/C++ edges list as explicit inputs; the
    # fixture mirrors the layout so Ninja can resolve them.
    _touch(root / "pybuild" / "mapgen.py", "# fixture\n")
    _touch(root / "pybuild" / "hdmi_font.py", "# fixture\n")
    _touch(root / "pybuild" / "cpp_ops.py", "# fixture\n")
    _touch(root / "pybuild" / "config" / "platform_map.py", "# fixture\n")
    _touch(root / "quartus" / "scripts" / "create_project.tcl")
    _touch(root / "quartus" / "de10_nano_pins.tcl")
    _touch(root / "quartus" / "de10_nano.sdc")
    _touch(root / "platform" / "hps_minimal.tcl")
    (root / "build" / "src" / "opensbi").mkdir(parents=True, exist_ok=True)
    for path in (
        "platform/opensbi/build_opensbi.py",
        "platform/opensbi/audit_opensbi.py",
        "platform/opensbi/opensbi-ingrid-kbuild.patch",
        "platform/opensbi/configs/ingrid_defconfig",
        "platform/opensbi/drivers/fdt_serial_ingrid.c",
        "platform/opensbi/drivers/fdt_timer_ingrid.c",
        "platform/opensbi/drivers/fdt_ipi_ingrid.c",
        "platform/opensbi/drivers/fdt_reset_ingrid.c",
    ):
        _touch(root / path)
    _touch(root / "Bender.yml", "package:\n  name: fake-ingrid\n")
    _touch(root / "Bender.lock", "packages: {}\n")
    _touch(root / "swim.toml", 'name = "ingrid_spade"\n')
    _touch(root / "swim.lock", '[spade]\ncommit = "fixture"\n')
    for name in (
        "main", "adv7513_i2c", "alu", "avalon_mm", "bitmanip", "cache_l1_v0",
        "clint", "common", "csr", "decode", "decompress", "divider",
        "hdmi_ctrl", "hdmi_font", "hdmi_pixel_gen", "hdmi_timing",
        "memory_unit", "mmu", "multiplier", "plic", "pmp", "regfile",
        "timer", "uart", "util",
    ):
        _touch(root / "src" / f"{name}.spade", "// fixture\n")
    _touch(root / "pyproject.toml", '[project]\nname = "ingrid-soc"\n')
    # The fixture repo mirrors the real repository layout; reuse the real
    # project description (single source of truth) rather than duplicating it.
    _touch(
        root / "build.py",
        textwrap.dedent(f"""\
            import importlib.util
            from pathlib import Path

            _real = Path({str(REPO_ROOT)!r}) / "build.py"
            _spec = importlib.util.spec_from_file_location("ingrid_real_build", _real)
            _mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)

            project = _mod.project
            """),
    )

    # repo-local toolchains (xPack + Zig, matching the real layout)
    tc = root / "toolchain" / "riscv-none-elf-gcc-15.2.0-1" / "bin"
    _fake_exe(tc / "riscv-none-elf-gcc", "riscv-none-elf-gcc (xPack) 15.2.0")
    _fake_exe(tc / "riscv-none-elf-objcopy", "GNU objcopy 2.44")
    _fake_exe(tc / "riscv-none-elf-objdump", "GNU objdump 2.44")
    _fake_exe(root / "toolchain" / "zig-0.17.1" / "zig", "0.17.1")
    # Optional pinned Spike drop (riscv-isa-sim / libriscv) for hps-sim-cosim.
    spike = root / "toolchain" / "spike-7d673bdd2582"
    _fake_exe(spike / "bin" / "spike", "Usage: spike [host options] <target program>")
    _touch(spike / "include" / "riscv" / "processor.h", "// fixture\n")
    _touch(spike / "include" / "riscv" / "config.h", "// fixture\n")
    for archive in ("libriscv.a", "libdisasm.a", "libsoftfloat.a", "libfdt.a"):
        _touch(spike / "lib" / archive, "!<arch>\n")
    _touch(root / "toolchain" / "install-spike.sh", "#!/usr/bin/env bash\n")
    return root


@pytest.fixture
def fake_home(tmp_path: Path) -> Path:
    """Fake $HOME with vendor-default install locations."""
    home = tmp_path / "home"
    quartus_bin = home / "altera_lite" / "25.1std" / "quartus" / "bin"
    _fake_exe(quartus_bin / "quartus_sh", "Version 25.1std.0 Build 1129 SC Lite Edition")
    _fake_exe(quartus_bin / "quartus_cpf", "ignored")
    _fake_exe(quartus_bin / "quartus_pgm", "ignored")
    sopc = home / "altera_lite" / "25.1std" / "quartus" / "sopc_builder" / "bin"
    _fake_exe(sopc / "qsys-script", "ignored")
    _fake_exe(sopc / "qsys-generate", "ignored")
    _fake_exe(
        home / "altera_lite" / "25.1std" / "questa_fse" / "bin" / "vsim",
        "Questa Altera Starter FPGA Edition-64 vsim 2025.2 Simulator",
    )
    eds = home / "intelFPGA" / "20.1" / "embedded"
    (eds / "host_tools" / "altera").mkdir(parents=True)
    # The SoC EDS on the real host is missing host_tools/altera/mkimage; we
    # place a (policy-forbidden) one to prove the resolver refuses it.
    _fake_exe(eds / "host_tools" / "altera" / "mkimage", "mkimage version 20.1")
    _touch(eds / "version.txt", "Version: 20.1, Build: 711\n")
    return home


@pytest.fixture
def fake_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(parents=True)
    for exe, line in FAKE_TOOLS.items():
        _fake_exe(bin_dir / exe, line)
    return bin_dir


def _write_fake_podman(bin_dir: Path) -> None:
    """A podman fake sufficient for graph generation:
    - `image inspect` succeeds (container present),
    - `run ... sh -c <probe>` emits canned tool-inventory lines,
    - anything else succeeds (commands never execute in graph tests).
    """
    script = bin_dir / "podman"
    script.write_text(textwrap.dedent("""\
        #!/bin/sh
        if [ "$1" = "image" ]; then
          if [ "$2" = "inspect" ]; then
            echo "sha256:fakecontainerdigest"; exit 0
          fi
          exit 0
        fi
        if [ "$1" = "run" ]; then
          last="$#"
          eval "arg=\\$$last"
          case "$arg" in
            *mkimage*)
              echo "mkimage:mkimage|fake-mkimage 1.0"
              echo "dtc:dtc|Version: fake 1.2.3"
              echo "sfdisk:sfdisk|sfdisk from util-linux 9.9"
              echo "sgdisk:sgdisk|GPT fdisk (sgdisk) version 9.9"
              echo "parted:parted|parted (GNU parted) 9.9"
              echo "dd:dd|(coreutils) 9.9"
              echo "mkfs.vfat:mkfs.vfat|mkfs.fat 9.9"
              echo "mkfs.ext4:mkfs.ext4|mke2fs 9.9"
              echo "mtools:mcopy|mcopy (GNU mtools) 9.9"
              echo "fakeroot:fakeroot|fakeroot version 9.9"
              echo "mmdebstrap:mmdebstrap|mmdebstrap 9.9"
              echo "arm-linux-gnueabihf-gcc:arm-linux-gnueabihf-gcc|gcc (fake) 9.9.0"
              ;;
          esac
          exit 0
        fi
        exit 0
    """))
    script.chmod(0o755)


@pytest.fixture
def podman_bin(fake_bin: Path) -> Path:
    """fake_bin + a graph-capable podman fake (container 'present')."""
    _write_fake_podman(fake_bin)
    return fake_bin


@pytest.fixture
def tool_env(fake_bin: Path, fake_home: Path) -> dict[str, str]:
    """Environment with only fake tools visible (no host leakage)."""
    return {
        "PATH": str(fake_bin),
        "HOME": str(fake_home),
    }


@pytest.fixture
def full_env(fake_bin: Path, fake_home: Path) -> dict[str, str]:
    """Fake tools shadowing, but real PATH preserved (for real ninja runs)."""
    return {
        "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
        "HOME": str(fake_home),
    }


@pytest.fixture
def podman_full_env(fake_bin: Path, fake_home: Path) -> dict[str, str]:
    """full_env plus a hermetic fake podman.

    The doctor's all-targets check requires podman, the ingrid-image container,
    and the container-provided tool probe to succeed. Leaving those to the real
    host leaks host state into the test: on hosts whose podman is reachable
    through distrobox-host-exec and happen to have the container, the check
    passes, elsewhere it fails. The fake supplies all three instead.
    """
    _write_fake_podman(fake_bin)
    return {
        "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
        "HOME": str(fake_home),
    }


@pytest.fixture
def inventory_factory(fake_repo: Path):
    from pybuild.tools.resolve import ToolInventory

    def make(env: dict[str, str], cli: dict | None = None, file_ov: dict | None = None) -> ToolInventory:
        return ToolInventory(
            root=fake_repo,
            env=dict(env),
            cli_overrides=cli or {},
            file_overrides=file_ov or {},
        )

    return make
