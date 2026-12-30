"""Device-tree/boot-config and Platform Designer checks for GHRD BRAM UIO."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from pybuild.config.project import load_project

REPO_ROOT = Path(__file__).resolve().parents[1]
UIO_PATCH = REPO_ROOT / "image/kernel-de10-nano-uio-bram.patch"
MBOX_PATCH = REPO_ROOT / "image/kernel-de10-nano-uio-mbox.patch"
MBOX_IRQ_PATCH = REPO_ROOT / "image/kernel-de10-nano-uio-mbox-irq.patch"
QSYS = REPO_ROOT / "platform/ghrd/soc_system.qsys"
EXPECTED_PHYSICAL_START = 0xFF220000
EXPECTED_PHYSICAL_END = 0xFF23FFFF
EXPECTED_SPAN = 0x20000
LWHPS2FPGA_PHYSICAL_BASE = 0xFF200000


def _qsys_connections(text: str) -> list[dict[str, str]]:
    connections = []
    for match in re.finditer(r"<connection\b([^>]*)>(.*?)</connection>", text, re.S):
        attrs = match.group(1)
        body = match.group(2)
        start = re.search(r'start="([^"]+)"', attrs)
        end = re.search(r'end="([^"]+)"', attrs)
        base = re.search(r'<parameter name="baseAddress" value="([^"]+)"', body)
        if start and end and base:
            connections.append({
                "start": start.group(1),
                "end": end.group(1),
                "baseAddress": base.group(1),
            })
    return connections


class TestGhrdBramDeviceTree:
    def test_patch_adds_bram_node_with_stable_name_and_no_irq(self) -> None:
        text = UIO_PATCH.read_text()
        assert "arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dts" in text
        added = "\n".join(ln for ln in text.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        assert "bram@20000 {" in added
        assert 'compatible = "uio_pdrv_genirq";' in added
        assert 'linux,uio-name = "ghrd-bram";' in added
        assert "reg = <0x00020000 0x00020000>;" in added
        assert "interrupts" not in added

    def test_patch_applies_to_clean_bus_snippet_and_reverses(self, tmp_path: Path) -> None:
        git = shutil.which("git")
        if git is None:
            pytest.skip("git is not installed")
        rel = Path("arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dts")
        target = tmp_path / rel
        target.parent.mkdir(parents=True)
        # Minimal clean-tree context for the UIO hunk (lines 28-40 upstream).
        target.write_text(
            "// SPDX-License-Identifier: GPL-2.0+\n"
            "/ {\n"
            "\tsoc {\n"
            "\t\tfpga: bus@ff200000 {\n"
            '\t\t\tcompatible = "simple-bus";\n'
            "\t\t\treg = <0xff200000 0x00200000>;\n"
            "\t\t\tranges = <0x00000000 0xff200000 0x00200000>;\n"
            "\t\t\t#address-cells = <1>;\n"
            "\t\t\t#size-cells = <1>;\n"
            "\n"
            "\t\t\t/*\n"
            "\t\t\t * Here the devices will appear if an FPGA image is\n"
            "\t\t\t */\n"
            "\t\t};\n"
            "\t};\n"
            "};\n"
        )
        subprocess.run(
            [git, "apply", "--check", str(UIO_PATCH)],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [git, "apply", str(UIO_PATCH)],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        applied = target.read_text()
        assert 'compatible = "uio_pdrv_genirq";' in applied
        assert 'linux,uio-name = "ghrd-bram";' in applied
        assert "reg = <0x00020000 0x00020000>;" in applied
        subprocess.run(
            [git, "apply", "--reverse", "--check", str(UIO_PATCH)],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_mbox_patch_adds_mbox_node_with_stable_name_and_no_irq(self) -> None:
        text = MBOX_PATCH.read_text()
        assert "arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dts" in text
        added = "\n".join(ln for ln in text.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        assert "mbox@8000 {" in added
        assert 'compatible = "uio_pdrv_genirq";' in added
        assert 'linux,uio-name = "ingrid-mbox";' in added
        assert "reg = <0x00008000 0x00001000>;" in added
        assert "interrupts" not in added

    def test_mbox_patch_applies_to_bram_node_and_reverses(self, tmp_path: Path) -> None:
        git = shutil.which("git")
        if git is None:
            pytest.skip("git is not installed")
        rel = Path("arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dts")
        target = tmp_path / rel
        target.parent.mkdir(parents=True)
        # Existing tree with the earlier BRAM-only patch already applied: the
        # mailbox patch must add only the mailbox node (no duplicate BRAM).
        target.write_text(
            "// SPDX-License-Identifier: GPL-2.0+\n"
            "/ {\n"
            "\tsoc {\n"
            "\t\tfpga: bus@ff200000 {\n"
            '\t\t\tcompatible = "simple-bus";\n'
            "\t\t\treg = <0xff200000 0x00200000>;\n"
            "\t\t\tranges = <0x00000000 0xff200000 0x00200000>;\n"
            "\t\t\t#address-cells = <1>;\n"
            "\t\t\t#size-cells = <1>;\n"
            "\n"
            "\t\t\tbram@20000 {\n"
            '\t\t\t\tcompatible = "uio_pdrv_genirq";\n'
            '\t\t\t\tlinux,uio-name = "ghrd-bram";\n'
            "\t\t\t\treg = <0x00020000 0x00020000>;\n"
            "\t\t\t};\n"
            "\t\t\t/*\n"
            "\t\t\t * Here the devices will appear if an FPGA image is\n"
            "\t\t\t * loaded. Their description is expected to be added\n"
            "\t\t\t */\n"
            "\t\t};\n"
            "\t};\n"
            "};\n"
        )
        subprocess.run(
            [git, "apply", "--check", str(MBOX_PATCH)],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [git, "apply", str(MBOX_PATCH)],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        applied = target.read_text()
        assert applied.count("bram@20000 {") == 1
        assert applied.count("mbox@8000 {") == 1
        assert 'linux,uio-name = "ingrid-mbox";' in applied
        assert "reg = <0x00008000 0x00001000>;" in applied
        subprocess.run(
            [git, "apply", "--reverse", "--check", str(MBOX_PATCH)],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_mbox_irq_patch_adds_gic_spi_43_level_high_and_reverses(self, tmp_path: Path) -> None:
        git = shutil.which("git")
        if git is None:
            pytest.skip("git is not installed")
        text = MBOX_IRQ_PATCH.read_text()
        assert "arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dts" in text
        added = "\n".join(ln for ln in text.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        assert "interrupt-parent = <&intc>;" in added
        assert "interrupts = <0 43 IRQ_TYPE_LEVEL_HIGH>;" in added

        rel = Path("arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dts")
        target = tmp_path / rel
        target.parent.mkdir(parents=True)
        # Existing tree with BRAM + MBOX patches already applied: the IRQ patch
        # must add only interrupt-parent and interrupts to mbox@8000.
        target.write_text(
            "// SPDX-License-Identifier: GPL-2.0+\n"
            "/ {\n"
            "\tsoc {\n"
            "\t\tfpga: bus@ff200000 {\n"
            '\t\t\tcompatible = "simple-bus";\n'
            "\t\t\treg = <0xff200000 0x00200000>;\n"
            "\t\t\tranges = <0x00000000 0xff200000 0x00200000>;\n"
            "\t\t\t#address-cells = <1>;\n"
            "\t\t\t#size-cells = <1>;\n"
            "\n"
            "\t\t\tbram@20000 {\n"
            '\t\t\t\tcompatible = "uio_pdrv_genirq";\n'
            '\t\t\t\tlinux,uio-name = "ghrd-bram";\n'
            "\t\t\t\treg = <0x00020000 0x00020000>;\n"
            "\t\t\t};\n"
            "\t\t\t/*\n"
            "\t\t\t * Here the devices will appear if an FPGA image is\n"
            "\t\t\t * loaded. Their description is expected to be added\n"
            "\t\t\t */\n"
            "\t\t};\n"
            "\t};\n"
            "};\n"
        )
        for patch_file in (MBOX_PATCH, MBOX_IRQ_PATCH):
            subprocess.run(
                [git, "apply", "--check", str(patch_file)],
                cwd=tmp_path,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [git, "apply", str(patch_file)],
                cwd=tmp_path,
                check=True,
                capture_output=True,
                text=True,
            )
        applied = target.read_text()
        assert applied.count("mbox@8000 {") == 1
        assert "interrupt-parent = <&intc>;" in applied
        assert "interrupts = <0 43 IRQ_TYPE_LEVEL_HIGH>;" in applied
        subprocess.run(
            [git, "apply", "--reverse", "--check", str(MBOX_IRQ_PATCH)],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_bootargs_set_built_in_driver_of_id(self) -> None:
        project = load_project(REPO_ROOT)
        args = project.image.boot.extra_bootargs.split()
        assert "uio_pdrv_genirq.of_id=uio_pdrv_genirq" in args
        assert str(project.linux.kernel_uio_patch) == "image/kernel-de10-nano-uio-bram.patch"
        assert str(project.linux.kernel_uio_mbox_patch) == "image/kernel-de10-nano-uio-mbox.patch"
        assert str(project.linux.kernel_uio_mbox_irq_patch) == "image/kernel-de10-nano-uio-mbox-irq.patch"
        assert (REPO_ROOT / str(project.linux.kernel_uio_patch)).is_file()
        assert (REPO_ROOT / str(project.linux.kernel_uio_mbox_patch)).is_file()
        assert (REPO_ROOT / str(project.linux.kernel_uio_mbox_irq_patch)).is_file()

    def test_tracked_qsys_map_matches_expected_physical_window(self) -> None:
        text = QSYS.read_text()
        assert '<parameter name="LWH2F_Enable" value="true" />' in text
        ram_module = re.search(
            r'<module\s+name="onchip_memory2_0".*?</module>',
            text,
            re.S,
        )
        assert ram_module is not None, "onchip_memory2_0 module not found in qsys"
        memory_size = re.search(
            r'<parameter name="memorySize" value="([0-9]+)" />',
            ram_module.group(0),
        )
        assert memory_size is not None
        assert int(memory_size.group(1)) == EXPECTED_SPAN

        connections = _qsys_connections(text)
        hps_to_bridge = next(
            c for c in connections
            if c["start"] == "hps_0.h2f_lw_axi_master" and c["end"] == "mm_bridge_0.s0"
        )
        bridge_to_ram = next(
            c for c in connections
            if c["start"] == "mm_bridge_0.m0" and c["end"] == "onchip_memory2_0.s1"
        )
        assert int(hps_to_bridge["baseAddress"], 0) == 0
        ram_offset = int(bridge_to_ram["baseAddress"], 0)
        assert ram_offset == 0x20000
        assert LWHPS2FPGA_PHYSICAL_BASE + ram_offset == EXPECTED_PHYSICAL_START
        assert LWHPS2FPGA_PHYSICAL_BASE + ram_offset + EXPECTED_SPAN - 1 == EXPECTED_PHYSICAL_END
