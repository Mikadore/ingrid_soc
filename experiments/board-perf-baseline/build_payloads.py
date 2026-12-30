#!/usr/bin/env python3
"""Build, ISA-audit, and disassembly-verify the physical-board benchmark payloads.

Builds both `bench-smode` (full suite + interactive HPS/clock server, audited
with `--privilege s`) and `bench-mmode` (representative M-mode comparison,
audited with `--privilege m`) using the repository's pinned Zig 0.17.1
toolchain, generated platform map (`build/generated/ingrid_platform.*`),
`sw/tools/elf_views.py`, and `sw/tools/check_rv64i.py`.

Outputs are placed under `build/bench/` (gitignored) and a machine-readable
manifest with SHA-256 hashes, sizes, and verified instruction mnemonics is
printed and written to `build/bench/manifest.json`.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXP_DIR = Path(__file__).resolve().parent
OUT_DIR = ROOT / "build" / "bench"

ZIG_CPU = "baseline_rv64+a+c+m+zaamo+zalrsc+zbb+zca+zicntr+zicsr-f-d"

# Every instruction mnemonic below MUST be present in the linked disassembly of
# `bench-smode.elf` (proving the compiler did not fold away intended ops).
REQUIRED_SMODE_MNEMONICS = (
    # RV64I ALU & branch
    "add", "sub", "xor", "or", "and", "slli", "srli", "addw",
    "sll", "srl", "sra", "slt", "sltu",
    "beq", "bne", "blt", "bge",
    # RV64M multiply & divide
    "mul", "mulw", "mulh", "mulhu", "mulhsu",
    "div", "divu", "rem", "remu", "divw", "divuw", "remw", "remuw",
    # RV64 Zbb
    "clz", "ctz", "cpop", "rev8", "orc.b", "clzw", "ctzw", "cpopw",
    "rol", "ror", "rori", "andn", "orn", "xnor", "min", "maxu", "sext.b", "zext.h",
    # Memory & ordering
    "ld", "sd", "fence",
    # RV64A atomics (including ordering qualifiers checked via raw encoding below)
    "lr.d", "sc.d", "amoadd.d", "amoswap.d", "amoxor.d", "amoor.d", "amominu.w",
    # System / Zicntr
    "csrrs", "wfi", "ecall", "sret",
)

# Exact 32-bit atomic encodings to verify aq/rl bits in the linked ELF binary:
#   bit 26 = aq, bit 25 = rl
REQUIRED_SMODE_ATOMIC_QUALIFIERS = {
    "lr.d (relaxed)": (0x02, 3, 0, 0),
    "lr.d.aq":        (0x02, 3, 1, 0),
    "lr.d.aqrl":      (0x02, 3, 1, 1),
    "sc.d (relaxed)": (0x03, 3, 0, 0),
    "sc.d.rl":        (0x03, 3, 0, 1),
    "sc.d.aqrl":      (0x03, 3, 1, 1),
    "amoadd.d (relaxed)": (0x00, 3, 0, 0),
    "amoadd.d.aq":        (0x00, 3, 1, 0),
    "amoadd.d.rl":        (0x00, 3, 0, 1),
    "amoadd.d.aqrl":      (0x00, 3, 1, 1),
}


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


def scan_atomic_qualifiers(bin_path: Path, elf_dis: Path) -> dict[str, int]:
    """Scan executable instructions in `.dis` for exact AMO opcode + aq/rl bits."""
    counts = {k: 0 for k in REQUIRED_SMODE_ATOMIC_QUALIFIERS}
    # Disassembly lines from elf_views.py have format: "  80000124:  100532af  lr.d ..."
    word_re = re.compile(r"^\s*(?:0x)?[0-9a-fA-F]+:\s+([0-9a-fA-F]{8})\s+")
    for line in elf_dis.read_text(encoding="utf-8").splitlines():
        m = word_re.match(line)
        if not m:
            continue
        word = int(m.group(1), 16)
        if (word & 0x7F) != 0x2F:
            continue
        funct3 = (word >> 12) & 0x7
        rl = (word >> 25) & 1
        aq = (word >> 26) & 1
        funct5 = (word >> 27) & 0x1F
        for label, (e_f5, e_f3, e_aq, e_rl) in REQUIRED_SMODE_ATOMIC_QUALIFIERS.items():
            if (funct5, funct3, aq, rl) == (e_f5, e_f3, e_aq, e_rl):
                counts[label] += 1
    return counts


def build_variant(
    zig: Path,
    py: Path,
    name: str,
    source: Path,
    privilege: str,
    check_required: bool,
) -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    elf = OUT_DIR / f"{name}.elf"
    raw_bin = OUT_DIR / f"{name}.bin"
    dis = OUT_DIR / f"{name}.dis"
    map_file = OUT_DIR / f"{name}.map"
    audit = OUT_DIR / f"{name}.audit.txt"

    platform_zig = ROOT / "build" / "generated" / "ingrid_platform.zig"
    platform_json = ROOT / "build" / "generated" / "ingrid_platform.json"
    linker_script = EXP_DIR / "link.ld"

    per_module = [
        "-target", "riscv64-freestanding",
        "-mcpu", ZIG_CPU,
        "-O", "ReleaseSmall",
        "-mcmodel=medium",
    ]
    cmd = [
        str(zig), "build-exe",
        "-fno-entry",
        "-fno-compiler-rt",
        "-fno-unwind-tables",
        "-fno-strip",
        "-ffunction-sections",
        "-T", str(linker_script),
        f"-femit-bin={elf}",
        *per_module,
        "--dep", "platform",
        f"-Mroot={source}",
        *per_module,
        f"-Mplatform={platform_zig}",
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
    amo_quals = scan_atomic_qualifiers(raw_bin, dis)

    if check_required:
        missing = [m for m in REQUIRED_SMODE_MNEMONICS if hist.get(m, 0) == 0]
        if missing:
            raise RuntimeError(f"{name}: missing required mnemonics in disassembly: {missing}")
        missing_q = [k for k, v in amo_quals.items() if v == 0]
        if missing_q:
            raise RuntimeError(f"{name}: missing required atomic aq/rl encodings: {missing_q}")

    # Also produce an llvm-objdump view (if installed) for human-readable verification.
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
        "elf": str(elf.relative_to(ROOT)),
        "bin": str(raw_bin.relative_to(ROOT)),
        "bin_size_bytes": raw_bin.stat().st_size,
        "bin_sha256": sha256_file(raw_bin),
        "elf_sha256": sha256_file(elf),
        "dis": str(dis.relative_to(ROOT)),
        "audit": str(audit.relative_to(ROOT)),
        "objdump": str(objdump_path.relative_to(ROOT)) if objdump_path.is_file() else None,
        "instruction_histogram": hist,
        "atomic_qualifiers": amo_quals,
    }


def main() -> int:
    zig = ROOT / "toolchain" / "zig-0.17.1" / "zig"
    if not zig.is_file():
        raise SystemExit(f"Pinned zig not found at {zig}")
    py = Path(sys.executable)
    zig_ver = run([str(zig), "version"]).strip()

    smode = build_variant(
        zig, py, "bench-smode", EXP_DIR / "src" / "main_smode.zig", "s", check_required=True,
    )
    mmode = build_variant(
        zig, py, "bench-mmode", EXP_DIR / "src" / "main_mmode.zig", "m", check_required=False,
    )

    manifest = {
        "zig_version": zig_ver,
        "zig_cpu": ZIG_CPU,
        "payloads": {
            "smode": smode,
            "mmode": mmode,
        },
    }
    manifest_path = OUT_DIR / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Built & verified benchmark payloads (zig {zig_ver}):")
    for key, info in manifest["payloads"].items():
        print(
            f"  {info['name']} ({info['privilege']}-mode): "
            f"{info['bin_size_bytes']} B, sha256={info['bin_sha256']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
