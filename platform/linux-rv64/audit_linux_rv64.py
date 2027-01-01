#!/usr/bin/env python3
"""Static binary, ABI, ISA, and DTB audit for Ingrid RV64IMAC Linux.

Verifies before silicon execution that:
1. ``Image`` has a valid RISC-V Linux header (``RSC\\x05`` at +0x30) and fits
   comfortably inside the 64 MiB DDR3 payload budget above ``0x8020_0000``.
2. Both ``vmlinux`` and ``busybox`` are little-endian ELF64 RISC-V binaries
   compiled with strict soft-float ABI (``EF_RISCV_FLOAT_ABI == 0``).
3. Executable sections in BOTH ``vmlinux`` and ``busybox`` contain:
   - ZERO floating-point (F/D) or vector (V) instructions (32-bit or RV64C),
   - Supported Ingrid extensions (``Zba``, ``Zbb``, ``Zbs``, ``Zicbom``,
     ``Zicboz``, ``Zicond``, and ``Sstc`` ``stimecmp`` CSR ``0x14D`` accesses)
     are permitted and counted.
4. ``ingrid-linux.dtb`` is a valid FDT (< 64 KiB) advertising Sv39 +
   ``earlycon`` + ``console=ttyING0`` (or ``earlycon=sbi`` + ``console=hvc0``) +
   ``rdinit=/init`` + canonical ``riscv,isa-base`` / ``riscv,isa-extensions``
   including ``zba``, ``zbb``, ``zbs``, ``zicbom``, ``zicboz``, ``zicond``,
   ``sstc``, ``svpbmt``, ``riscv,cbom-block-size``, and ``riscv,cboz-block-size``.
"""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

ELF_MAGIC = b"\x7fELF"
ELFCLASS64 = 2
ELFDATA2LSB = 1
EM_RISCV = 243
EF_RISCV_FLOAT_ABI_MASK = 0x0006
EF_RISCV_FLOAT_ABI_SOFT = 0x0000

SHT_PROGBITS = 1
SHF_EXECINSTR = 0x4

# RISC-V 32-bit major opcodes for F/D/V extensions (forbidden on Ingrid).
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

# RV64C 16-bit compressed floating-point instructions (C.FLD/FSD/FLDSP/FSDSP).
_COMPRESSED_FP_KEYS = frozenset({
    (0b00, 0b001),  # C.FLD
    (0b00, 0b101),  # C.FSD
    (0b10, 0b001),  # C.FLDSP
    (0b10, 0b101),  # C.FSDSP
})

# Default soft cap: 16 MiB leaves >= 46 MiB free RAM inside 64 MiB DDR3.
DEFAULT_MAX_IMAGE_BYTES = 16 * 1024 * 1024
FDT_MAGIC = 0xD00D_FEED
MAX_DTB_BYTES = 64 * 1024


def _read_elf64_exec_sections(elf_bytes: bytes) -> tuple[dict, list[tuple[str, int, bytes]]]:
    if len(elf_bytes) < 64 or elf_bytes[:4] != ELF_MAGIC:
        raise ValueError("not an ELF file")
    e_class = elf_bytes[4]
    e_data = elf_bytes[5]
    (
        _e_type,
        e_machine,
        _e_version,
        e_entry,
        _e_phoff,
        e_shoff,
        e_flags,
        _e_ehsize,
        _e_phentsize,
        _e_phnum,
        e_shentsize,
        e_shnum,
        e_shstrndx,
    ) = struct.unpack_from("<HHIQQQIHHHHHH", elf_bytes, 16)

    meta = {
        "class": e_class,
        "data": e_data,
        "machine": e_machine,
        "entry": e_entry,
        "flags": e_flags,
    }
    if e_class != ELFCLASS64 or e_data != ELFDATA2LSB or e_machine != EM_RISCV:
        return meta, []

    raw_secs = []
    for i in range(e_shnum):
        off = e_shoff + i * e_shentsize
        sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size = struct.unpack_from(
            "<IIQQQQ", elf_bytes, off
        )
        raw_secs.append((sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size))

    strtab = b""
    if 0 <= e_shstrndx < len(raw_secs):
        _, _, _, _, st_off, st_sz = raw_secs[e_shstrndx]
        strtab = elf_bytes[st_off : st_off + st_sz]

    def _sec_name(idx: int) -> str:
        end = strtab.find(b"\x00", idx)
        if end < 0:
            return ""
        return strtab[idx:end].decode("ascii", errors="replace")

    exec_secs: list[tuple[int, str, int, bytes]] = []
    symtab_sec = None
    for idx, (sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size) in enumerate(raw_secs):
        if sh_type == SHT_PROGBITS and (sh_flags & SHF_EXECINSTR) and sh_size > 0:
            exec_secs.append(
                (idx, _sec_name(sh_name), sh_addr, elf_bytes[sh_offset : sh_offset + sh_size])
            )
        elif sh_type == 2:  # SHT_SYMTAB
            symtab_sec = (idx, sh_offset, sh_size)

    # Parse RISC-V ELF mapping symbols ($x* = code, $d = data) and STT_FUNC
    # spans per section so embedded data literals inside WAX sections (such as
    # Linux's `.init.pi`, which packs PI code + rodata/strings into one section)
    # are not misclassified as instructions.
    mapping_by_sec: dict[int, list[tuple[int, bool]]] = {}
    funcs_by_sec: dict[int, list[tuple[int, int]]] = {}
    if symtab_sec is not None:
        sym_idx, sym_off, sym_sz = symtab_sec
        sym_hdr_off = e_shoff + sym_idx * e_shentsize
        sym_link = struct.unpack_from("<I", elf_bytes, sym_hdr_off + 40)[0]
        sym_entsize = struct.unpack_from("<Q", elf_bytes, sym_hdr_off + 56)[0] or 24
        if 0 <= sym_link < len(raw_secs):
            _, _, _, _, symstr_off, symstr_sz = raw_secs[sym_link]
            symstr = elf_bytes[symstr_off : symstr_off + symstr_sz]
            for pos in range(sym_off, sym_off + sym_sz, sym_entsize):
                st_name, st_info, _st_other, st_shndx, st_value, st_size = struct.unpack_from(
                    "<IBBHQQ", elf_bytes, pos
                )
                if st_name == 0 or st_shndx == 0:
                    continue
                if (st_info & 0x0F) == 2 and st_size > 0:  # STT_FUNC
                    funcs_by_sec.setdefault(st_shndx, []).append((st_value, st_value + st_size))
                end = symstr.find(b"\x00", st_name)
                if end < 0:
                    continue
                name = symstr[st_name:end].decode("ascii", errors="ignore")
                if name == "$d" or name.endswith(".$d") or name == "__pi_$d":
                    mapping_by_sec.setdefault(st_shndx, []).append((st_value, False))
                elif name == "$x" or name.startswith("$x") or "__pi_$x" in name:
                    mapping_by_sec.setdefault(st_shndx, []).append((st_value, True))

    meta["mapping_by_sec"] = mapping_by_sec
    meta["funcs_by_sec"] = funcs_by_sec
    meta["sec_flags"] = {idx: sh_flags for idx, (_, _, sh_flags, _, _, _) in enumerate(raw_secs)}
    return meta, exec_secs


def scan_elf_isa(elf_path: Path, label: str, max_reported: int = 20) -> tuple[list[str], dict]:
    """Audit an RV64 ELF for soft-float ABI and forbidden instructions."""
    elf_bytes = elf_path.read_bytes()
    meta, exec_secs = _read_elf64_exec_sections(elf_bytes)
    issues: list[str] = []

    if meta["class"] != ELFCLASS64:
        issues.append(f"{label}: expected ELFCLASS64, got {meta['class']}")
    if meta["data"] != ELFDATA2LSB:
        issues.append(f"{label}: expected little-endian ELF, got {meta['data']}")
    if meta["machine"] != EM_RISCV:
        issues.append(f"{label}: expected EM_RISCV (243), got {meta['machine']}")
    float_abi = meta["flags"] & EF_RISCV_FLOAT_ABI_MASK
    if float_abi != EF_RISCV_FLOAT_ABI_SOFT:
        issues.append(
            f"{label}: non-soft-float EF_RISCV_FLOAT_ABI={float_abi:#x} "
            f"(e_flags={meta['flags']:#x}); Ingrid has no FPU"
        )
    if not exec_secs:
        issues.append(f"{label}: no executable PROGBITS sections found")

    counts = {
        "exec_bytes": 0,
        "insn_16": 0,
        "insn_32": 0,
        "fp_vec": 0,
        "zba": 0,
        "zbb": 0,
        "zbs": 0,
        "zicboz": 0,
        "zicond": 0,
        "zicbom": 0,
        "sstc": 0,
    }
    examples: list[str] = []

    mapping_by_sec: dict[int, list[tuple[int, bool]]] = meta.get("mapping_by_sec", {})
    funcs_by_sec: dict[int, list[tuple[int, int]]] = meta.get("funcs_by_sec", {})
    sec_flags_map: dict[int, int] = meta.get("sec_flags", {})

    for sec_idx, sec_name, sec_addr, blob in exec_secs:
        n = len(blob)
        is_writable = bool(sec_flags_map.get(sec_idx, 0) & 0x1)  # SHF_WRITE
        # Build code-only byte ranges within this executable section:
        # - For mixed WAX sections (e.g. Linux `.init.pi` combining PI code + rodata/bss),
        #   scan every STT_FUNC span so embedded strings/buffers are excluded cleanly.
        # - For pure AX sections with ELF mapping symbols ($x* / $d), scan only $x spans.
        # - `.head.text` embeds the 56-byte RISC-V Linux Image data header at [0x08..0x40).
        spans: list[tuple[int, int]] = []
        sec_funcs = sorted(funcs_by_sec.get(sec_idx, ()))
        sec_maps = sorted(mapping_by_sec.get(sec_idx, ()))
        if is_writable and sec_funcs:
            for f_start, f_end in sec_funcs:
                s_off = max(0, f_start - sec_addr)
                e_off = min(n, max(s_off, f_end - sec_addr))
                if e_off > s_off:
                    spans.append((s_off, e_off))
        elif sec_maps:
            for i, (addr, is_code) in enumerate(sec_maps):
                if not is_code:
                    continue
                start_off = max(0, addr - sec_addr)
                end_addr = sec_maps[i + 1][0] if i + 1 < len(sec_maps) else sec_addr + n
                end_off = min(n, max(start_off, end_addr - sec_addr))
                if end_off > start_off:
                    spans.append((start_off, end_off))
        else:
            spans = [(0, n)]

        if sec_name == ".head.text":
            trimmed: list[tuple[int, int]] = []
            for s, e in spans:
                if e <= 0x08 or s >= 0x40:
                    trimmed.append((s, e))
                else:
                    if s < 0x08:
                        trimmed.append((s, 0x08))
                    if e > 0x40:
                        trimmed.append((0x40, e))
            spans = trimmed

        for span_start, span_end in spans:
            counts["exec_bytes"] += span_end - span_start
            off = span_start
            while off + 2 <= span_end:
                half = struct.unpack_from("<H", blob, off)[0]
                pc = sec_addr + off
                if (half & 0x3) != 0x3:
                    counts["insn_16"] += 1
                    key = (half & 0x3, (half >> 13) & 0x7)
                    if key in _COMPRESSED_FP_KEYS:
                        counts["fp_vec"] += 1
                        if len(examples) < max_reported:
                            examples.append(
                                f"{label} {sec_name} @ {pc:#x}: forbidden compressed FP 0x{half:04x}"
                            )
                    off += 2
                else:
                    if off + 4 > span_end:
                        break
                    word = struct.unpack_from("<I", blob, off)[0]
                    counts["insn_32"] += 1
                    opcode = word & 0x7F
                    if opcode in _FP_VEC_OPCODES:
                        counts["fp_vec"] += 1
                        if len(examples) < max_reported:
                            examples.append(
                                f"{label} {sec_name} @ {pc:#x}: forbidden FP/V opcode "
                                f"0x{opcode:02x} (0x{word:08x})"
                            )
                    elif opcode == 0x0F:
                        # MISC-MEM: Zicbom/Zicboz have funct3 == 0b010 and rd == 0.
                        funct3 = (word >> 12) & 0x7
                        rd = (word >> 7) & 0x1F
                        imm12 = (word >> 20) & 0xFFF
                        if funct3 == 0b010 and rd == 0:
                            if imm12 == 0x004:
                                counts["zicboz"] += 1
                            elif imm12 in (0x000, 0x001, 0x002):
                                counts["zicbom"] += 1
                    elif opcode == 0x13:
                        # OP-IMM: Zbb (clz/ctz/cpop/sext.{b,h}/rori/orc.b/rev8) and Zbs (bseti/bclri/binvi/bexti).
                        funct3 = (word >> 12) & 0x7
                        imm12 = (word >> 20) & 0xFFF
                        top6 = (word >> 26) & 0x3F
                        if funct3 == 1:
                            if imm12 in (0x600, 0x601, 0x602, 0x604, 0x605):
                                counts["zbb"] += 1
                            elif top6 in (0x0A, 0x12, 0x1A):
                                counts["zbs"] += 1
                        elif funct3 == 5:
                            if top6 == 0x18 or imm12 in (0x287, 0x6B8):
                                counts["zbb"] += 1
                            elif top6 == 0x12:
                                counts["zbs"] += 1
                    elif opcode == 0x1B:
                        # OP-IMM-32: Zba (slli.uw) and Zbb (clzw/ctzw/cpopw/roriw).
                        funct3 = (word >> 12) & 0x7
                        imm12 = (word >> 20) & 0xFFF
                        funct7 = (word >> 25) & 0x7F
                        top6 = (word >> 26) & 0x3F
                        if funct3 == 1:
                            if top6 == 0x02:
                                counts["zba"] += 1
                            elif imm12 in (0x600, 0x601, 0x602):
                                counts["zbb"] += 1
                        elif funct3 == 5 and funct7 == 0x30:
                            counts["zbb"] += 1
                    elif opcode == 0x33:
                        # OP: Zicond, Zba (sh{1,2,3}add), Zbb (andn/orn/xnor/min*/max*/rol/ror), Zbs (bset/bclr/binv/bext).
                        funct3 = (word >> 12) & 0x7
                        funct7 = (word >> 25) & 0x7F
                        if funct7 == 0x07 and funct3 in (5, 7):
                            counts["zicond"] += 1
                        elif funct7 == 0x10 and funct3 in (2, 4, 6):
                            counts["zba"] += 1
                        elif (
                            (funct7 == 0x20 and funct3 in (4, 6, 7))
                            or (funct7 == 0x05 and funct3 in (4, 5, 6, 7))
                            or (funct7 == 0x30 and funct3 in (1, 5))
                        ):
                            counts["zbb"] += 1
                        elif (
                            (funct7 in (0x14, 0x24, 0x34) and funct3 == 1)
                            or (funct7 == 0x24 and funct3 == 5)
                        ):
                            counts["zbs"] += 1
                    elif opcode == 0x3B:
                        # OP-32: Zba (add.uw/sh{1,2,3}add.uw) and Zbb (zext.h/rolw/rorw).
                        funct3 = (word >> 12) & 0x7
                        rs2 = (word >> 20) & 0x1F
                        funct7 = (word >> 25) & 0x7F
                        if (funct7 == 0x04 and funct3 == 0) or (
                            funct7 == 0x10 and funct3 in (2, 4, 6)
                        ):
                            counts["zba"] += 1
                        elif (funct7 == 0x04 and funct3 == 4 and rs2 == 0) or (
                            funct7 == 0x30 and funct3 in (1, 5)
                        ):
                            counts["zbb"] += 1
                    elif opcode == 0x73:
                        # SYSTEM Zicsr: count Sstc stimecmp (0x14D) accesses (allowed).
                        funct3 = (word >> 12) & 0x7
                        csr = (word >> 20) & 0xFFF
                        if funct3 in (1, 2, 3, 5, 6, 7) and csr == 0x14D:
                            counts["sstc"] += 1
                    off += 4

    issues.extend(examples)
    if counts["fp_vec"] > 0:
        issues.append(f"{label}: found {counts['fp_vec']} forbidden FP/V instructions")

    return issues, {**meta, **counts}


def audit_dtb(dtb_path: Path, expected_console: str = "ttyING0") -> tuple[list[str], int]:
    dtb_bytes = dtb_path.read_bytes()
    issues: list[str] = []
    if len(dtb_bytes) < 40:
        return [f"dtb: file too small ({len(dtb_bytes)} B)"], len(dtb_bytes)

    magic, totalsize, _off_struct, _off_strings, _off_rsv, version = struct.unpack_from(
        ">IIIIII", dtb_bytes, 0
    )
    if magic != FDT_MAGIC:
        issues.append(f"dtb: bad FDT magic {magic:#x} (expected {FDT_MAGIC:#x})")
    if totalsize != len(dtb_bytes):
        issues.append(f"dtb: totalsize {totalsize} != file size {len(dtb_bytes)}")
    if totalsize >= MAX_DTB_BYTES:
        issues.append(f"dtb: size {totalsize} B exceeds 64 KiB slot @ 0x801F_0000")
    if version < 17:
        issues.append(f"dtb: unexpected FDT version {version}")

    console_tokens = (
        (b"earlycon=sbi", b"console=hvc0")
        if expected_console == "hvc0"
        else (b"earlycon", b"console=ttyING0")
    )

    for required in (
        *console_tokens,
        b"rdinit=/init",
        b"ingrid,uart-v1",
        b"riscv,sv39",
        b"riscv,isa-base",
        b"riscv,isa-extensions",
        b"zba",
        b"zbb",
        b"zbs",
        b"zicbom",
        b"zicboz",
        b"zicond",
        b"sstc",
        b"svpbmt",
        b"svvptc",
        b"riscv,cbom-block-size",
        b"riscv,cboz-block-size",
    ):
        if required not in dtb_bytes:
            issues.append(f"dtb: missing required string {required.decode()!r}")
    return issues, len(dtb_bytes)


def scan_target_dir_elfs(target_dir: Path) -> tuple[list[str], dict]:
    """Scan every regular ELF binary and shared library in a Buildroot target/ tree."""
    issues: list[str] = []
    totals = {
        "files": 0,
        "exec_bytes": 0,
        "insn_16": 0,
        "insn_32": 0,
        "fp_vec": 0,
        "zba": 0,
        "zbb": 0,
        "zbs": 0,
        "zicboz": 0,
        "zicond": 0,
        "zicbom": 0,
        "sstc": 0,
        "has_python3": False,
    }
    if not target_dir.is_dir():
        return [f"target_dir: directory not found: {target_dir}"], totals

    seen_inodes: set[tuple[int, int]] = set()
    for p in sorted(target_dir.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        st = p.stat()
        key = (st.st_dev, st.st_ino)
        if key in seen_inodes or st.st_size < 64:
            continue
        with p.open("rb") as f:
            hdr = f.read(4)
        if hdr != ELF_MAGIC:
            continue
        seen_inodes.add(key)
        rel = str(p.relative_to(target_dir))
        if rel in ("usr/bin/python3",) or rel.startswith("usr/bin/python3."):
            totals["has_python3"] = True
        elf_issues, stats = scan_elf_isa(p, f"target/{rel}")
        issues.extend(elf_issues)
        totals["files"] += 1
        for k in (
            "exec_bytes",
            "insn_16",
            "insn_32",
            "fp_vec",
            "zba",
            "zbb",
            "zbs",
            "zicboz",
            "zicond",
            "zicbom",
            "sstc",
        ):
            totals[k] += stats[k]

    if totals["files"] == 0:
        issues.append(f"target_dir: no ELF files found under {target_dir}")
    return issues, totals


def audit_linux_rv64(
    image_path: Path,
    vmlinux_path: Path,
    busybox_path: Path,
    dtb_path: Path,
    target_dir: Path | None = None,
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
    ddr_end: int = 0x8400_0000,
    jump_addr: int = 0x8020_0000,
) -> tuple[bool, list[str], str]:
    issues: list[str] = []

    image_bytes = image_path.read_bytes()
    image_size = len(image_bytes)
    ddr_avail = ddr_end - jump_addr
    if image_size < 64:
        issues.append(f"Image too small ({image_size} B)")
        text_offset = 0
        runtime_image_size = 0
        magic2 = b""
    else:
        text_offset, runtime_image_size = struct.unpack_from("<QQ", image_bytes, 8)
        magic = image_bytes[0x30:0x38]
        magic2 = image_bytes[0x38:0x3C]
        if magic != b"RISCV\x00\x00\x00" or magic2 != b"RSC\x05":
            issues.append(
                f"Image header magic={magic!r} magic2={magic2!r} "
                "(expected b'RISCV\\x00\\x00\\x00' and b'RSC\\x05')"
            )
        if image_size > max_image_bytes:
            issues.append(
                f"Image size {image_size} B ({image_size / (1024 * 1024):.2f} MiB) exceeds "
                f"budget {max_image_bytes} B"
            )
        if runtime_image_size > ddr_avail:
            issues.append(
                f"Image runtime footprint {runtime_image_size} B exceeds DDR3 space "
                f"{ddr_avail} B above {jump_addr:#x}"
            )

    vm_issues, vm_stats = scan_elf_isa(vmlinux_path, "vmlinux")
    bb_issues, bb_stats = scan_elf_isa(busybox_path, "busybox")
    dtb_issues, dtb_size = audit_dtb(dtb_path)

    issues.extend(vm_issues)
    issues.extend(bb_issues)
    issues.extend(dtb_issues)

    tgt_stats: dict | None = None
    if target_dir is not None:
        tgt_issues, tgt_stats = scan_target_dir_elfs(target_dir)
        issues.extend(tgt_issues)

    lines = [
        f"Linux RV64IMAC audit: {'PASS' if not issues else 'FAIL'}",
        f"image: {image_path} ({image_size} bytes / {image_size / (1024 * 1024):.2f} MiB)",
        f"image_header: magic2={magic2!r} text_offset={text_offset:#x} "
        f"runtime_size={runtime_image_size} bytes ({runtime_image_size / (1024 * 1024):.2f} MiB)",
        f"ddr_window: {jump_addr:#x}..{ddr_end:#x} (avail={ddr_avail // (1024 * 1024)} MiB, "
        f"free_after_image={(ddr_avail - runtime_image_size) / (1024 * 1024):.2f} MiB)",
        f"dtb: {dtb_path} ({dtb_size} bytes)",
        f"vmlinux: {vmlinux_path} (e_flags={vm_stats['flags']:#x}, "
        f"exec={vm_stats['exec_bytes']} B, insns={vm_stats['insn_16']}+{vm_stats['insn_32']}, "
        f"fp_vec={vm_stats['fp_vec']}, zba={vm_stats['zba']}, zbb={vm_stats['zbb']}, "
        f"zbs={vm_stats['zbs']}, zicboz={vm_stats['zicboz']}, "
        f"zicond={vm_stats['zicond']}, zicbom={vm_stats['zicbom']}, "
        f"sstc={vm_stats['sstc']})",
        f"busybox: {busybox_path} (e_flags={bb_stats['flags']:#x}, "
        f"exec={bb_stats['exec_bytes']} B, insns={bb_stats['insn_16']}+{bb_stats['insn_32']}, "
        f"fp_vec={bb_stats['fp_vec']}, zba={bb_stats['zba']}, zbb={bb_stats['zbb']}, "
        f"zbs={bb_stats['zbs']}, zicboz={bb_stats['zicboz']}, "
        f"zicond={bb_stats['zicond']}, zicbom={bb_stats['zicbom']}, "
        f"sstc={bb_stats['sstc']})",
    ]
    if tgt_stats is not None:
        lines.append(
            f"target_elfs: {target_dir} (files={tgt_stats['files']}, "
            f"python3={tgt_stats['has_python3']}, exec={tgt_stats['exec_bytes']} B, "
            f"insns={tgt_stats['insn_16']}+{tgt_stats['insn_32']}, "
            f"fp_vec={tgt_stats['fp_vec']}, zba={tgt_stats['zba']}, zbb={tgt_stats['zbb']}, "
            f"zbs={tgt_stats['zbs']}, zicboz={tgt_stats['zicboz']}, "
            f"zicond={tgt_stats['zicond']}, zicbom={tgt_stats['zicbom']}, "
            f"sstc={tgt_stats['sstc']})"
        )
    for issue in issues:
        lines.append(f"ERROR: {issue}")
    return (not issues), issues, "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Audit Ingrid RV64IMAC Linux Image, vmlinux, BusyBox, target ELFs, and DTB."
    )
    ap.add_argument("--image", type=Path, required=True)
    ap.add_argument("--vmlinux", type=Path, required=True)
    ap.add_argument("--busybox", type=Path, required=True)
    ap.add_argument("--dtb", type=Path, required=True)
    ap.add_argument("--target-dir", type=Path, default=None)
    ap.add_argument("--max-image-bytes", type=int, default=DEFAULT_MAX_IMAGE_BYTES)
    ap.add_argument("--jump-addr", default="0x80200000")
    ap.add_argument("--ddr-end", default="0x84000000")
    args = ap.parse_args(argv)

    ok, _issues, report = audit_linux_rv64(
        image_path=args.image.resolve(),
        vmlinux_path=args.vmlinux.resolve(),
        busybox_path=args.busybox.resolve(),
        dtb_path=args.dtb.resolve(),
        target_dir=args.target_dir.resolve() if args.target_dir is not None else None,
        max_image_bytes=args.max_image_bytes,
        ddr_end=int(args.ddr_end, 0),
        jump_addr=int(args.jump_addr, 0),
    )
    sys.stdout.write(report)
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
