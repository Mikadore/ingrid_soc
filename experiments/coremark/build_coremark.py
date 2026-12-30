#!/usr/bin/env python3
"""Fetch/verify official EEMBC CoreMark v1.02 and build audited Ingrid payloads.

Builds both `coremark-smode` (S-mode, audited with `--privilege s`) and
`coremark-mmode` (M-mode, audited with `--privilege m`) using the repository's
pinned Zig 0.17.1 Clang C compiler (`zig cc`), keeping all official EEMBC
CoreMark core sources completely unmodified under `build/src/coremark`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXP_DIR = Path(__file__).resolve().parent
PORT_DIR = EXP_DIR / "port"
COREMARK_SRC = ROOT / "build" / "src" / "coremark"
OUT_DIR = ROOT / "build" / "coremark"

COREMARK_REPO = "https://github.com/eembc/coremark.git"
COREMARK_TAG = "v1.02"
COREMARK_COMMIT = "96a71e474305e2ba177bcc5427a46f5429582bc8"

COREMARK_UPSTREAM_SOURCES = (
    "core_list_join.c",
    "core_main.c",
    "core_matrix.c",
    "core_state.c",
    "core_util.c",
)

ZIG_CPU = "baseline_rv64+a+c+m+zaamo+zalrsc+zbb+zca+zicntr+zicsr-f-d"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd: list[str], cwd: Path = ROOT) -> str:
    proc = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)
    if proc.returncode != 0:
        sys.stderr.write(f"FAILED: {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}\n")
        raise SystemExit(proc.returncode)
    return proc.stdout


def ensure_coremark_source() -> dict[str, str]:
    if not (COREMARK_SRC / ".git").exists():
        COREMARK_SRC.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--depth", "1", "--branch", COREMARK_TAG, COREMARK_REPO, str(COREMARK_SRC)])

    head = run(["git", "-C", str(COREMARK_SRC), "rev-parse", "HEAD"]).strip()
    if head != COREMARK_COMMIT:
        raise RuntimeError(
            f"Upstream CoreMark commit mismatch at {COREMARK_SRC}: got {head}, expected {COREMARK_COMMIT}"
        )
    status = run(["git", "-C", str(COREMARK_SRC), "status", "--porcelain"]).strip()
    if status:
        raise RuntimeError(
            f"Upstream CoreMark source tree at {COREMARK_SRC} is modified (forbidden by EEMBC rules):\n{status}"
        )
    return {
        "repo": COREMARK_REPO,
        "tag": COREMARK_TAG,
        "commit": head,
        "source_hashes": {
            fn: sha256_file(COREMARK_SRC / fn)
            for fn in (*COREMARK_UPSTREAM_SOURCES, "coremark.h")
        },
    }


def parse_histogram(audit_text: str) -> dict[str, int]:
    for line in audit_text.splitlines():
        if line.startswith("instruction histogram: "):
            body = line.split("instruction histogram: ", 1)[1]
            out: dict[str, int] = {}
            for item in body.split(", "):
                k, v = item.split("=")
                out[k.strip()] = int(v.strip())
            return out
    raise RuntimeError("instruction histogram not found in check_rv64i output")


def build_variant(
    zig: Path,
    py: Path,
    name: str,
    privilege: str,
    opt_level: str,
    iterations: int,
    compiler_ver: str,
) -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    elf = OUT_DIR / f"{name}.elf"
    raw_bin = OUT_DIR / f"{name}.bin"
    dis = OUT_DIR / f"{name}.dis"
    map_file = OUT_DIR / f"{name}.map"
    audit = OUT_DIR / f"{name}.audit.txt"

    platform_inc = ROOT / "build" / "generated"
    platform_json = platform_inc / "ingrid_platform.json"
    linker_script = PORT_DIR / "link.ld"

    flags_str = f"{opt_level} -mcmodel=medany -fno-builtin -ffunction-sections -fdata-sections -mcpu={ZIG_CPU}"
    if iterations > 0:
        flags_str += f" -DITERATIONS={iterations}"

    cflags = [
        "-target", "riscv64-freestanding",
        f"-mcpu={ZIG_CPU}",
        "-mcmodel=medany",
        opt_level,
        "-ffreestanding",
        "-fno-builtin",
        "-fno-stack-protector",
        "-fno-asynchronous-unwind-tables",
        "-fno-unwind-tables",
        "-ffunction-sections",
        "-fdata-sections",
        "-Wall",
        "-Wextra",
        "-I", str(PORT_DIR),
        "-I", str(COREMARK_SRC),
        "-I", str(platform_inc),
        f"-DINGRID_PRIVILEGE_SMODE={1 if privilege == 's' else 0}",
        f"-DITERATIONS={iterations}",
        "-DPERFORMANCE_RUN=1",
        "-DTOTAL_DATA_SIZE=2000",
        f'-DCOMPILER_VERSION="{compiler_ver}"',
        f'-DCOMPILER_FLAGS="{flags_str}"',
        '-DMEM_LOCATION="STATIC (DDR3)"',
    ]

    sources = [
        str(PORT_DIR / "start.S"),
        str(PORT_DIR / "core_portme.c"),
        *[str(COREMARK_SRC / fn) for fn in COREMARK_UPSTREAM_SOURCES],
    ]

    cmd = [
        str(zig), "cc",
        *cflags,
        "-nostdlib",
        "-Wl,--gc-sections",
        f"-Wl,-T,{linker_script}",
        "-o", str(elf),
        *sources,
    ]
    run(cmd)
    run([str(zig), "objcopy", "-O", "binary", str(elf), str(raw_bin)])
    run([
        str(py), str(ROOT / "sw/tools/elf_views.py"),
        "--elf", str(elf),
        "--dis", str(dis),
        "--map", str(map_file),
        "--region-name", "payload",
        "--region-base", "0x80000000",
        "--region-size", "0x4000000",
        "--end-symbol", "_payload_end",
        "--isa", "rv64imac_zbb",
    ])
    audit_out = run([
        str(py), str(ROOT / "sw/tools/check_rv64i.py"),
        "--elf", str(elf),
        "--bin", str(raw_bin),
        "--platform-json", str(platform_json),
        "--kind", "payload",
        "--isa", "rv64imac_zbb",
        "--privilege", privilege,
    ])
    audit.write_text(audit_out, encoding="utf-8")
    hist = parse_histogram(audit_out)

    llvm_objdump = shutil.which("llvm-objdump")
    objdump_path = OUT_DIR / f"{name}.objdump.txt"
    if llvm_objdump:
        od_out = run([
            llvm_objdump, "-d", "--mattr=+m,+a,+c,+zbb,+zicsr,+zicntr", str(elf),
        ])
        objdump_path.write_text(od_out, encoding="utf-8")

    return {
        "name": name,
        "privilege": privilege,
        "opt_level": opt_level,
        "iterations_cfg": iterations,
        "compiler_version": compiler_ver,
        "compiler_flags": flags_str,
        "elf": str(elf.relative_to(ROOT)),
        "bin": str(raw_bin.relative_to(ROOT)),
        "bin_size_bytes": raw_bin.stat().st_size,
        "bin_sha256": sha256_file(raw_bin),
        "elf_sha256": sha256_file(elf),
        "dis": str(dis.relative_to(ROOT)),
        "audit": str(audit.relative_to(ROOT)),
        "objdump": str(objdump_path.relative_to(ROOT)) if objdump_path.is_file() else None,
        "instruction_histogram": hist,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Build & audit EEMBC CoreMark v1.02 payloads for Ingrid SoC.")
    ap.add_argument("--opt", default="-O3", help="Compiler optimization flag (default: -O3)")
    ap.add_argument("--iterations", type=int, default=0, help="CoreMark iterations (0 = official auto-tune >=10s)")
    args = ap.parse_args()

    zig = ROOT / "toolchain" / "zig-0.17.1" / "zig"
    if not zig.is_file():
        raise SystemExit(f"Pinned zig not found at {zig}")
    py = Path(sys.executable)
    zig_ver = run([str(zig), "version"]).strip()
    cc_ver_first = run([str(zig), "cc", "--version"]).splitlines()[0].strip()
    compiler_ver = f"zig {zig_ver} ({cc_ver_first})"

    upstream = ensure_coremark_source()
    smode = build_variant(zig, py, "coremark-smode", "s", args.opt, args.iterations, compiler_ver)
    mmode = build_variant(zig, py, "coremark-mmode", "m", args.opt, args.iterations, compiler_ver)

    manifest = {
        "upstream": upstream,
        "zig_version": zig_ver,
        "zig_cc_version": cc_ver_first,
        "zig_cpu": ZIG_CPU,
        "payloads": {
            "smode": smode,
            "mmode": mmode,
        },
    }
    manifest_path = OUT_DIR / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Built & verified EEMBC CoreMark {COREMARK_TAG} payloads ({compiler_ver}):")
    for info in manifest["payloads"].values():
        print(
            f"  {info['name']} ({info['privilege']}-mode): "
            f"{info['bin_size_bytes']} B, sha256={info['bin_sha256']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
