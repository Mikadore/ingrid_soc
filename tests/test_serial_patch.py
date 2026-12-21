"""The serial migration must work for both existing and fresh source trees."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


_REL = Path("arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dts")
_PATCH = Path(__file__).resolve().parents[1] / "image/kernel-serial-console.patch"
_HEADLESS = '''/ {
\tmodel = "Terasic DE10-Nano";
\tcompatible = "terasic,de10-nano", "altr,socfpga-cyclone5", "altr,socfpga";


\tmemory@0 {
\t\t/* 1 GiB */
\t};
};

&uart0 {
\t/*
\t * no handshaking lines
\t */
\tclock-frequency = <100000000>;
\tstatus = "disabled";
};

&fpga_bridge0 {
};
'''


def test_serial_patch_migrates_headless_and_recognizes_serial_tree(tmp_path: Path) -> None:
    patch = shutil.which("patch")
    if patch is None:
        pytest.skip("patch is not installed")
    source = tmp_path / _REL
    source.parent.mkdir(parents=True)
    source.write_text(_HEADLESS)
    args = [patch, "--batch", "-p1", "-d", str(tmp_path), "-i", str(_PATCH)]
    subprocess.run(args, check=True, capture_output=True, text=True)
    result = source.read_text()
    assert 'stdout-path = "serial0:115200n8";' in result
    assert 'status = "disabled";' not in result
    subprocess.run([*args, "--dry-run", "--reverse"], check=True, capture_output=True, text=True)
