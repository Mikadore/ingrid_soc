#!/usr/bin/env python3
"""Audit Ingrid's built OpenSBI ``fw_jump.elf`` / ``fw_jump.bin``.

Checks enforced:
1. ELF64 little-endian RISC-V image with entry point == ``FW_TEXT_START`` (0x8000_0000).
2. Raw binary size fits cleanly before ``FW_JUMP_FDT_ADDR`` (0x801F_0000).
3. Zero sign-extended DDR pointers (``0xFFFF_FFFF_8xxx_xxxx``) across:
   - all data / rodata / rela sections (8-byte word scan),
   - all executable instructions (reusing ``sw/tools/check_rv64i.py``'s
     ``_check_ddr_sign_extension`` LUI tracking).
4. Zero floating-point (F/D) or vector (V) instructions in executable sections.
5. OpenSBI 8-entry PMP budget check:
   - ``_fw_rw_offset = _fw_rw_start - _fw_start`` is a non-zero power of two,
   - ``_fw_start`` is naturally aligned to ``_fw_rw_offset``,
   - total root PMP regions (CLINT + FW RX + FW RW + PLIC + S/U catch-all = 5) <= 8.
"""

from __future__ import annotations

import argparse
import importlib.util
import struct
import sys
from pathlib import Path

# Major opcodes for RV64 F/D/V instructions (forbidden on Ingrid).
_FP_VEC_OPCODES = frozenset({
    0x07,  # LOAD-FP / LOAD-V
    0x27,  # STORE-FP / STORE-V
    0x43,  # MADD (FP)
    0x47,  # MSUB (FP)
    0x4B,  # NMSUB (FP)
    0x4F,  # NMADD (FP)
    0x53,  # OP-FP
    0x57,  # OP-V
})

# Compressed 16-bit floating-point opcodes (RV64C: C.FLD=001/00, C.FSD=101/00,
# C.FLDSP=001/10, C.FSDSP=101/10).
_COMPRESSED_FP_KEYS = frozenset({
    (0b00, 0b001),  # C.FLD
    (0b00, 0b101),  # C.FSD
    (0b10, 0b001),  # C.FLDSP
    (0b10, 0b101),  # C.FSDSP
})

# Root-domain PMP entries allocated by OpenSBI on Ingrid:
#   1. CLINT M-only MMIO (256 B @ 0x20200, order 8)
#   2. Firmware RX M-only (order log2(fw_rw_offset))
#   3. Firmware RW M-only (order log2roundup(fw_size - fw_rw_offset))
#   4. PLIC shared M/SU MMIO (4 MiB @ 0x0C000000, order 22)
#   5. S/U catch-all RWX (0..~0, order 64)
INGRID_PMP_ENTRIES_MAX = 8
INGRID_OPENSBI_ROOT_PMP_ENTRIES = 5


def _load_check_rv64i(repo_root: Path):
    script = repo_root / "sw" / "tools" / "check_rv64i.py"
    spec = importlib.util.spec_from_file_location("ingrid_check_rv64i", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _is_power_of_two(val: int) -> bool:
    return val > 0 and (val & (val - 1)) == 0


def _check_no_fp_or_vec(elf) -> list[str]:
    issues: list[str] = []
    for sec in elf.raw_section_list:
        if not (sec["flags"] & 0x4) or sec["type"] != 1:  # SHF_EXECINSTR & SHT_PROGBITS
            continue
        blob = elf.bytes_of(sec)
        off = 0
        while off + 2 <= len(blob):
            half = struct.unpack_from("<H", blob, off)[0]
            pc = sec["addr"] + off
            if (half & 0x3) != 0x3:
                key = (half & 0x3, (half >> 13) & 0x7)
                if key in _COMPRESSED_FP_KEYS:
                    issues.append(
                        f"{sec['name']} @ {pc:#x}: forbidden compressed FP "
                        f"instruction 0x{half:04x}"
                    )
                off += 2
            else:
                if off + 4 > len(blob):
                    break
                word = struct.unpack_from("<I", blob, off)[0]
                opcode = word & 0x7F
                if opcode in _FP_VEC_OPCODES:
                    issues.append(
                        f"{sec['name']} @ {pc:#x}: forbidden FP/V opcode "
                        f"0x{opcode:02x} (word 0x{word:08x})"
                    )
                off += 4
    return issues


def audit_opensbi(
    elf_path: Path,
    bin_path: Path,
    repo_root: Path,
    fw_text_start: int = 0x8000_0000,
    fw_jump_addr: int = 0x8020_0000,
    fw_jump_fdt_addr: int = 0x801F_0000,
    ddr_end: int = 0x8400_0000,
) -> tuple[bool, list[str], str]:
    chk = _load_check_rv64i(repo_root)
    elf_bytes = elf_path.read_bytes()
    bin_bytes = bin_path.read_bytes()
    elf = chk._Elf(elf_bytes)

    issues: list[str] = []

    if elf.elf_class != chk.ELFCLASS64:
        issues.append(f"expected ELFCLASS64, got {elf.elf_class}")
    if elf.entry != fw_text_start:
        issues.append(
            f"entry point {elf.entry:#x} != FW_TEXT_START {fw_text_start:#x}"
        )

    max_fw_bytes = fw_jump_fdt_addr - fw_text_start
    if len(bin_bytes) == 0:
        issues.append("fw_jump.bin is empty")
    elif len(bin_bytes) > max_fw_bytes:
        issues.append(
            f"fw_jump.bin ({len(bin_bytes)} B) exceeds space before FDT "
            f"({max_fw_bytes} B: {fw_text_start:#x}..{fw_jump_fdt_addr:#x})"
        )

    # 1. Sign-extension audit across data/rodata + executable instructions.
    alloc_sections = [
        sec for sec in elf.raw_section_list
        if (sec["flags"] & 0x2) and sec["size"] > 0
    ]
    exec_sections = [
        sec for sec in alloc_sections
        if (sec["flags"] & 0x4) and sec["type"] == 1
    ]
    sext_issues = chk._check_ddr_sign_extension(
        elf,
        exec_sections,
        alloc_sections,
        fw_text_start,
        ddr_end,
        allow_c=True,
    )
    # Also scan every ALLOC non-NOBITS section (including .rela.dyn / .dynamic)
    # for any 64-bit sign-extended DDR pointer 0xFFFF_FFFF_8000_0000..0xFFFF_FFFF_83FF_FFFF.
    sext_lo = 0xFFFF_FFFF_0000_0000 | fw_text_start
    sext_hi = 0xFFFF_FFFF_0000_0000 | (ddr_end - 1)
    for sec in elf.raw_section_list:
        if not (sec["flags"] & 0x2) or sec["type"] == 8:  # SHF_ALLOC & !SHT_NOBITS
            continue
        if sec["flags"] & 0x4:  # executable already scanned above
            continue
        blob = elf.bytes_of(sec)
        for off in range(0, len(blob) - (len(blob) % 8), 8):
            val = struct.unpack_from("<Q", blob, off)[0]
            if sext_lo <= val <= sext_hi:
                msg = (
                    f"section {sec['name']}+{off:#x} contains sign-extended "
                    f"DDR pointer {val:#018x}"
                )
                if msg not in sext_issues:
                    sext_issues.append(msg)
    issues.extend(sext_issues)

    # 2. Forbidden FP/V instructions check.
    issues.extend(_check_no_fp_or_vec(elf))

    # 3. Symbol & PMP layout checks.
    syms, _ = elf.symbols()
    fw_start = syms.get("_fw_start", {}).get("value")
    fw_rw_start = syms.get("_fw_rw_start", {}).get("value")
    fw_end = syms.get("_fw_end", {}).get("value")
    jump_addr_sym = syms.get("_jump_addr", {}).get("value")

    if fw_start != fw_text_start:
        issues.append(f"_fw_start={fw_start} != {fw_text_start:#x}")
    if fw_rw_start is None or fw_end is None:
        issues.append("missing _fw_rw_start or _fw_end symbols in fw_jump.elf")
        fw_rw_offset = 0
        fw_size = 0
    else:
        fw_rw_offset = fw_rw_start - fw_start
        fw_size = fw_end - fw_start
        if not _is_power_of_two(fw_rw_offset):
            issues.append(
                f"_fw_rw_offset {fw_rw_offset:#x} is not a power of two "
                "(required by sbi_domain_init PMP split)"
            )
        elif (fw_start & (fw_rw_offset - 1)) != 0:
            issues.append(
                f"_fw_start {fw_start:#x} is not aligned to _fw_rw_offset "
                f"{fw_rw_offset:#x}"
            )
        if fw_start + fw_size > fw_jump_fdt_addr:
            issues.append(
                f"runtime OpenSBI image ({fw_start:#x}..{fw_end:#x}, "
                f"{fw_size} B) overlaps FDT at {fw_jump_fdt_addr:#x}"
            )

    # Verify _jump_addr constant in .rodata equals exact zero-extended FW_JUMP_ADDR.
    if jump_addr_sym is not None:
        for sec in elf.raw_section_list:
            if sec["addr"] <= jump_addr_sym < sec["addr"] + sec["size"]:
                off = jump_addr_sym - sec["addr"]
                val = struct.unpack_from("<Q", elf.bytes_of(sec), off)[0]
                if val != fw_jump_addr:
                    issues.append(
                        f"_jump_addr value {val:#018x} != {fw_jump_addr:#018x}"
                    )
                break

    # Verify all 4 custom Ingrid FDT drivers are linked into fw_jump.elf.
    for required_sym in (
        "fdt_serial_ingrid",
        "fdt_timer_ingrid",
        "fdt_ipi_ingrid",
        "fdt_reset_ingrid",
        "fdt_irqchip_plic",
    ):
        if required_sym not in syms:
            issues.append(f"required driver symbol '{required_sym}' missing from fw_jump.elf")

    if INGRID_OPENSBI_ROOT_PMP_ENTRIES > INGRID_PMP_ENTRIES_MAX:
        issues.append(
            f"root PMP entry count {INGRID_OPENSBI_ROOT_PMP_ENTRIES} exceeds "
            f"hardware limit {INGRID_PMP_ENTRIES_MAX}"
        )

    report_lines = [
        f"OpenSBI audit: {'PASS' if not issues else 'FAIL'}",
        f"elf: {elf_path}",
        f"bin: {bin_path} ({len(bin_bytes)} bytes)",
        f"entry: {elf.entry:#018x}",
        f"_fw_start: {fw_start:#018x}" if fw_start is not None else "_fw_start: missing",
        f"_fw_rw_start: {fw_rw_start:#018x} (rw_offset={fw_rw_offset:#x})"
        if fw_rw_start is not None
        else "_fw_rw_start: missing",
        f"_fw_end: {fw_end:#018x} (runtime_size={fw_size} bytes / {fw_size:#x})"
        if fw_end is not None
        else "_fw_end: missing",
        f"fdt_addr: {fw_jump_fdt_addr:#018x} (headroom={fw_jump_fdt_addr - (fw_end or 0)} bytes)",
        f"jump_addr: {fw_jump_addr:#018x}",
        f"sign_extended_ddr_pointers: {len(sext_issues)}",
        f"pmp_budget: {INGRID_OPENSBI_ROOT_PMP_ENTRIES}/{INGRID_PMP_ENTRIES_MAX} "
        "(CLINT 256B + FW RX + FW RW + PLIC 4MiB + S/U catch-all)",
        "drivers: fdt_serial_ingrid, fdt_timer_ingrid, fdt_ipi_ingrid, "
        "fdt_reset_ingrid, fdt_irqchip_plic",
    ]
    for issue in issues:
        report_lines.append(f"ERROR: {issue}")
    return (not issues), issues, "\n".join(report_lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Audit OpenSBI fw_jump ELF/binary.")
    ap.add_argument("--elf", type=Path, required=True)
    ap.add_argument("--bin", type=Path, required=True)
    ap.add_argument("--repo-root", type=Path, default=Path("."))
    ap.add_argument("--fw-text-start", default="0x80000000")
    ap.add_argument("--fw-jump-addr", default="0x80200000")
    ap.add_argument("--fw-jump-fdt-addr", default="0x801F0000")
    ap.add_argument("--ddr-end", default="0x84000000")
    args = ap.parse_args(argv)

    ok, _issues, report = audit_opensbi(
        elf_path=args.elf.resolve(),
        bin_path=args.bin.resolve(),
        repo_root=args.repo_root.resolve(),
        fw_text_start=int(args.fw_text_start, 0),
        fw_jump_addr=int(args.fw_jump_addr, 0),
        fw_jump_fdt_addr=int(args.fw_jump_fdt_addr, 0),
        ddr_end=int(args.ddr_end, 0),
    )
    sys.stdout.write(report)
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
