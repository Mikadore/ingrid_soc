#!/usr/bin/env python3
"""Build minimal Buildroot RV64IMAC Linux 6.12 LTS + embedded BusyBox initramfs.

Runs an out-of-tree Buildroot build against the pinned upstream checkout
(``build/src/buildroot``) and external tree (``platform/linux-rv64``), keeping
the upstream checkout completely pristine.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

_SCRUB_ENV_VARS = (
    "LD_LIBRARY_PATH",
    "LIBRARY_PATH",
    "C_INCLUDE_PATH",
    "CPLUS_INCLUDE_PATH",
    "CPATH",
    "PKG_CONFIG_PATH",
    "CFLAGS",
    "CXXFLAGS",
    "CPPFLAGS",
    "LDFLAGS",
    "CROSS_COMPILE",
    "ARCH",
    "PERL_MM_OPT",
    "MAKEFLAGS",
    "MFLAGS",
)


def _find_complete_perl(path_dirs: list[str]) -> Path | None:
    """Return the first ``perl`` on PATH carrying Buildroot's required core modules."""
    probe = (
        "use English; use ExtUtils::MakeMaker; use Thread::Queue; "
        "use FindBin; use IPC::Cmd;"
    )
    first_perl: Path | None = None
    for d in path_dirs:
        cand = Path(d) / "perl"
        if not (cand.is_file() and os.access(cand, os.X_OK)):
            continue
        if first_perl is None:
            first_perl = cand
        proc = subprocess.run(
            [str(cand), "-e", probe],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.returncode == 0:
            return None if cand == first_perl else cand
    return None


def _sanitized_env(dl_dir: Path, shim_dir: Path) -> dict[str, str]:
    """Return a clean environment satisfying Buildroot's strict host checks."""
    env = dict(os.environ)
    for key in _SCRUB_ENV_VARS:
        env.pop(key, None)

    # Buildroot refuses empty, relative ('.'), or space-containing PATH entries.
    raw_path = env.get("PATH", "/usr/bin:/bin")
    clean_parts: list[str] = []
    seen: set[str] = set()
    for part in raw_path.split(os.pathsep):
        if not part or part == "." or not os.path.isabs(part) or " " in part:
            continue
        if part not in seen:
            seen.add(part)
            clean_parts.append(part)

    # If the first perl on PATH is a minimal distro interpreter lacking core
    # modules (e.g. Fedora/Silverblue /usr/bin/perl) while a full perl exists
    # later on PATH (e.g. Homebrew perl), expose the complete perl via a shim.
    better_perl = _find_complete_perl(clean_parts)
    if better_perl is not None:
        shim_dir.mkdir(parents=True, exist_ok=True)
        shim = shim_dir / "perl"
        shim.write_text(f'#!/bin/sh\nexec "{better_perl}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
        clean_parts.insert(0, str(shim_dir.resolve()))

    env["PATH"] = os.pathsep.join(clean_parts)
    env["LC_ALL"] = "C"
    env["BR2_DL_DIR"] = str(dl_dir.resolve())
    return env


def _find_single(parent: Path, pattern: str) -> Path:
    matches = sorted(parent.glob(pattern))
    if not matches:
        raise FileNotFoundError(f"no match for '{pattern}' under {parent}")
    return matches[-1]


def compute_kernel_patch_hash(external_dir: Path) -> str:
    """Return a deterministic SHA-256 digest of all Linux kernel patches."""
    patch_dir = external_dir / "board" / "ingrid" / "patches" / "linux"
    h = hashlib.sha256()
    if patch_dir.is_dir():
        for p in sorted(patch_dir.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(patch_dir).as_posix()
            h.update(rel.encode("utf-8"))
            h.update(b"\x00")
            h.update(p.read_bytes())
            h.update(b"\x00")
    return h.hexdigest()


def build_linux_rv64(
    buildroot_src: Path,
    external_dir: Path,
    build_dir: Path,
    dl_dir: Path,
    defconfig: str,
    out_image: Path,
    out_vmlinux: Path,
    out_busybox: Path,
    jobs: int,
) -> None:
    if not (buildroot_src / "Makefile").is_file():
        raise FileNotFoundError(
            f"pinned Buildroot checkout not found at {buildroot_src}; "
            "run: uv run ingrid sources fetch --source buildroot"
        )

    out_dir = build_dir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    dl_dir.mkdir(parents=True, exist_ok=True)

    # Ensure overlay /init is executable before Buildroot copies it into target/.
    init_script = external_dir / "board" / "ingrid" / "rootfs_overlay" / "init"
    if init_script.is_file():
        init_script.chmod(0o755)

    os.umask(0o022)
    env = _sanitized_env(dl_dir, build_dir / "bin")

    base_make = [
        "make",
        "-C",
        str(buildroot_src.resolve()),
        f"O={out_dir.resolve()}",
        f"BR2_EXTERNAL={external_dir.resolve()}",
        f"BR2_DL_DIR={dl_dir.resolve()}",
        f"BR2_JLEVEL={jobs}",
    ]

    # Prefer mold for host-side linking when installed on PATH (note: Linux
    # vmlinux still links with Buildroot's RISC-V GNU ld.bfd).
    if shutil.which("mold", path=env["PATH"]):
        env["HOST_LDFLAGS"] = "-fuse-ld=mold"

    # Configure (safe on both cold and incremental builds; preserves built toolchain).
    proc = subprocess.run([*base_make, defconfig], env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"Buildroot defconfig '{defconfig}' failed (rc={proc.returncode})")

    # Track Linux kernel patch directory content hash so edits to
    # board/ingrid/patches/linux/* force a clean kernel re-extract + re-patch
    # (`linux-dirclean`) without touching the cross-compiler toolchain or
    # userspace packages.
    patch_hash_file = build_dir / "linux-patches.sha256"
    current_patch_hash = compute_kernel_patch_hash(external_dir)
    prev_patch_hash = (
        patch_hash_file.read_text(encoding="utf-8").strip()
        if patch_hash_file.is_file()
        else None
    )

    linux_build_dirs = sorted((out_dir / "build").glob("linux-[0-9]*"))
    if linux_build_dirs and prev_patch_hash != current_patch_hash:
        proc = subprocess.run([*base_make, "linux-dirclean"], env=env)
        if proc.returncode != 0:
            raise RuntimeError(f"Buildroot linux-dirclean failed (rc={proc.returncode})")
        linux_build_dirs = []

    # If a previous kernel build exists, drop its configure/build stamps so any
    # changes to linux-6.12.config or rootfs_overlay are guaranteed to be picked up
    # without invalidating the cross-compiler toolchain.
    for ldir in linux_build_dirs:
        for stamp in (
            ".stamp_configured",
            ".stamp_kconfig_fixup_done",
            ".stamp_built",
            ".stamp_images_installed",
            ".stamp_initramfs_rebuilt",
        ):
            (ldir / stamp).unlink(missing_ok=True)

    # Buildroot builds sequentially at top level and parallelizes each package
    # via BR2_JLEVEL.
    proc = subprocess.run(base_make, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"Buildroot build failed (rc={proc.returncode})")

    patch_hash_file.write_text(f"{current_patch_hash}\n", encoding="utf-8")

    built_image = out_dir / "images" / "Image"
    if not built_image.is_file():
        raise FileNotFoundError(f"expected Linux Image missing at {built_image}")

    built_vmlinux = _find_single(out_dir / "build", "linux-[0-9]*/vmlinux")
    built_busybox = out_dir / "target" / "bin" / "busybox"
    if not built_busybox.is_file():
        raise FileNotFoundError(f"expected BusyBox binary missing at {built_busybox}")

    for src, dst in (
        (built_image, out_image),
        (built_vmlinux, out_vmlinux),
        (built_busybox, out_busybox),
    ):
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Build Buildroot RV64IMAC Linux 6.12 LTS + embedded initramfs."
    )
    ap.add_argument("--buildroot-src", type=Path, required=True)
    ap.add_argument("--external-dir", type=Path, required=True)
    ap.add_argument("--build-dir", type=Path, required=True)
    ap.add_argument("--dl-dir", type=Path, default=None)
    ap.add_argument("--defconfig", default="ingrid_rv64imac_defconfig")
    ap.add_argument("--out-image", type=Path, required=True)
    ap.add_argument("--out-vmlinux", type=Path, required=True)
    ap.add_argument("--out-busybox", type=Path, required=True)
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    args = ap.parse_args(argv)

    env_dl = os.environ.get("INGRID_BR2_DL_DIR") or os.environ.get("BR2_DL_DIR")
    if args.dl_dir is not None:
        dl_dir = args.dl_dir
    elif env_dl:
        dl_dir = Path(env_dl).expanduser()
    else:
        dl_dir = args.build_dir / "dl"

    build_linux_rv64(
        buildroot_src=args.buildroot_src.resolve(),
        external_dir=args.external_dir.resolve(),
        build_dir=args.build_dir.resolve(),
        dl_dir=dl_dir.resolve(),
        defconfig=args.defconfig,
        out_image=args.out_image.resolve(),
        out_vmlinux=args.out_vmlinux.resolve(),
        out_busybox=args.out_busybox.resolve(),
        jobs=max(1, args.jobs),
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
