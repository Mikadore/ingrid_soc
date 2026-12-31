#!/usr/bin/env python3
"""Stage and build pinned upstream OpenSBI (platform/generic) with Ingrid FDT drivers.

Keeps the pinned upstream checkout (``build/src/opensbi``) completely pristine by
staging into ``<build_dir>/src``, overlaying ``platform/opensbi/`` drivers and
``ingrid_defconfig``, applying ``opensbi-ingrid-kbuild.patch``, and running an
out-of-tree Make build into ``<build_dir>/out``.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

DRIVER_DESTS: tuple[tuple[str, str], ...] = (
    ("drivers/fdt_serial_ingrid.c", "lib/utils/serial/fdt_serial_ingrid.c"),
    ("drivers/fdt_timer_ingrid.c", "lib/utils/timer/fdt_timer_ingrid.c"),
    ("drivers/fdt_ipi_ingrid.c", "lib/utils/ipi/fdt_ipi_ingrid.c"),
    ("drivers/fdt_reset_ingrid.c", "lib/utils/reset/fdt_reset_ingrid.c"),
    ("configs/ingrid_defconfig", "platform/generic/configs/ingrid_defconfig"),
)


def _sync_tree(src: Path, dst: Path) -> None:
    """Copy pristine upstream tree into ``dst`` without copying ``.git``."""
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns(".git", "build"),
        symlinks=True,
    )


def _apply_patch(patch_file: Path, cwd: Path) -> None:
    env = dict(os.environ)
    env["GIT_CEILING_DIRECTORIES"] = str(cwd.parent.resolve())
    proc = subprocess.run(
        ["git", "apply", "--whitespace=nowarn", str(patch_file)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"failed to apply {patch_file}:\n{proc.stdout}\n{proc.stderr}"
        )


def _write_lld_shim(shim_dir: Path, zig_exe: Path) -> Path:
    """Create a tiny ``ld.lld`` shim delegating to ``zig ld.lld``.

    xPack ``riscv-none-elf-ld.bfd`` omits ``-pie`` emulation, whereas OpenSBI
    v1.6 requires static-PIE linking (``FW_PIC=y``). Delegating ``ld.lld`` to
    the repo's pinned Zig toolchain's bundled LLD enables PIE linking with
    GCC 15.2.0 without any extra host dependencies.
    """
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim = shim_dir / "ld.lld"
    shim.write_text(f'#!/bin/sh\nexec "{zig_exe}" ld.lld "$@"\n')
    shim.chmod(0o755)
    return shim


def build_opensbi(
    upstream_src: Path,
    overlay_dir: Path,
    build_dir: Path,
    cross_compile: str,
    zig_exe: Path,
    out_elf: Path,
    out_bin: Path,
    fw_text_start: int,
    fw_jump_addr: int,
    fw_jump_fdt_addr: int,
    platform_isa: str,
    jobs: int,
) -> None:
    staged_src = build_dir / "src"
    out_dir = build_dir / "out"
    shim_dir = build_dir / "bin"

    if not (upstream_src / "Makefile").is_file():
        raise FileNotFoundError(
            f"pinned OpenSBI checkout not found at {upstream_src}; "
            "run: uv run ingrid sources fetch --source opensbi"
        )

    build_dir.mkdir(parents=True, exist_ok=True)
    lld_shim = _write_lld_shim(shim_dir, zig_exe.resolve())
    _sync_tree(upstream_src, staged_src)

    for rel_src, rel_dst in DRIVER_DESTS:
        src_file = overlay_dir / rel_src
        dst_file = staged_src / rel_dst
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)

    _apply_patch(overlay_dir / "opensbi-ingrid-kbuild.patch", staged_src)

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["PATH"] = f"{shim_dir.resolve()}{os.pathsep}{env.get('PATH', '')}"

    make_cmd = [
        "make",
        "-C",
        str(staged_src),
        f"-j{jobs}",
        f"O={out_dir.resolve()}",
        "PLATFORM=generic",
        "PLATFORM_DEFCONFIG=ingrid_defconfig",
        f"CROSS_COMPILE={cross_compile}",
        f"LD={lld_shim.resolve()}",
        "PLATFORM_RISCV_XLEN=64",
        "PLATFORM_RISCV_ABI=lp64",
        f"PLATFORM_RISCV_ISA={platform_isa}",
        "PLATFORM_RISCV_CODE_MODEL=medany",
        f"FW_TEXT_START=0x{fw_text_start:x}",
        f"FW_JUMP_ADDR=0x{fw_jump_addr:x}",
        f"FW_JUMP_FDT_ADDR=0x{fw_jump_fdt_addr:x}",
        "FW_PIC=y",
        "FW_DYNAMIC=n",
        "FW_PAYLOAD=n",
        "FW_JUMP=y",
    ]
    proc = subprocess.run(make_cmd, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"OpenSBI make failed (rc={proc.returncode})")

    fw_dir = out_dir / "platform" / "generic" / "firmware"
    built_elf = fw_dir / "fw_jump.elf"
    built_bin = fw_dir / "fw_jump.bin"
    if not built_elf.is_file() or not built_bin.is_file():
        raise FileNotFoundError(
            f"expected OpenSBI outputs missing in {fw_dir}"
        )

    out_elf.parent.mkdir(parents=True, exist_ok=True)
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built_elf, out_elf)
    shutil.copy2(built_bin, out_bin)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Build pinned OpenSBI fw_jump for Ingrid SoC."
    )
    ap.add_argument("--upstream-src", type=Path, required=True)
    ap.add_argument("--overlay-dir", type=Path, required=True)
    ap.add_argument("--build-dir", type=Path, required=True)
    ap.add_argument("--cross-compile", required=True)
    ap.add_argument("--zig", type=Path, required=True)
    ap.add_argument("--out-elf", type=Path, required=True)
    ap.add_argument("--out-bin", type=Path, required=True)
    ap.add_argument("--fw-text-start", default="0x80000000")
    ap.add_argument("--fw-jump-addr", default="0x80200000")
    ap.add_argument("--fw-jump-fdt-addr", default="0x801F0000")
    ap.add_argument("--platform-isa", default="rv64imac_zicsr_zifencei")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    args = ap.parse_args(argv)

    build_opensbi(
        upstream_src=args.upstream_src.resolve(),
        overlay_dir=args.overlay_dir.resolve(),
        build_dir=args.build_dir.resolve(),
        cross_compile=args.cross_compile,
        zig_exe=args.zig.resolve(),
        out_elf=args.out_elf.resolve(),
        out_bin=args.out_bin.resolve(),
        fw_text_start=int(args.fw_text_start, 0),
        fw_jump_addr=int(args.fw_jump_addr, 0),
        fw_jump_fdt_addr=int(args.fw_jump_fdt_addr, 0),
        platform_isa=args.platform_isa,
        jobs=max(1, args.jobs),
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
