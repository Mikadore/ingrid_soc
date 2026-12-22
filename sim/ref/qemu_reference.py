"""QEMU user-mode RISC-V as the independent RV64I execution reference.

The reference model of record for the differential tests is QEMU's
user-mode ``qemu-riscv64`` emulator:

* **Pinned version**: the tests assert the first line of
  ``qemu-riscv64 --version`` matches ``QEMU_PINNED_VERSIONS`` (the
  verified reference builds; see the constant's comment). A missing or
  different emulator makes the reference tests skip themselves with a
  logged reason instead of failing; re-pinning is a one-line change
  here plus a re-run.
* **Configuration**: static freestanding RV64I ELF (built below, no
  toolchain needed at test time), text mapped at address 0 with R+X,
  a zeroed 4 KiB RW data segment at 0x2000. The program ends with
  ``a7=93 (exit); a0=0; ecall``, which terminates QEMU cleanly.
* **Observation**: run with ``-d cpu,nochain`` and
  ``QEMU_ONE_INSN_PER_TB=on``. QEMU then logs one full architectural
  register dump before *every* executed instruction. The dump whose PC
  equals the program's first dump-store address is the state after the
  program body (the dump stores themselves do not change registers).

Everything here is independent of the Spade RTL and of the cocotb bench.
"""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

QEMU = "qemu-riscv64"
#: Verified reference builds. Two exist on the development machine (Fedora
#: /usr/bin 11.1.3 and Homebrew 11.2.0, which shadows it in simulator
#: subprocesses because the cocotb runner prepends the Verilator prefix to
#: PATH); both produce identical RV64I architectural behavior for these
#: programs and were run against the RTL. Re-pin by updating this tuple
#: after checking a new build against the suite.
QEMU_PINNED_VERSIONS = ("11.1.3", "11.2.0")

_TEXT_VADDR = 0
_DATA_VADDR = 0x2000
_PAGE = 0x1000

_EHDR = "<16sHHIQQQIHHHHHH"
_PHDR = "<IIQQQQQQ"


def qemu_version() -> str | None:
    """The emulator's version string, or None when it is not installed."""
    exe = shutil.which(QEMU)
    if exe is None:
        return None
    try:
        out = subprocess.run([QEMU, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.splitlines()[0].strip() if out.stdout else None


def qemu_available() -> tuple[bool, str]:
    """(usable?, reason when not). Pinned by exact version string."""
    version = qemu_version()
    if version is None:
        return False, f"{QEMU} not found on PATH"
    for pinned in QEMU_PINNED_VERSIONS:
        if pinned in version:
            return True, version
    return False, (
        f"{QEMU} is {version!r}; the pinned reference builds are "
        f"{QEMU_PINNED_VERSIONS} (sim/ref/qemu_reference.py)"
    )


def _phdr(ptype: int, flags: int, off: int, vaddr: int, size: int, align: int) -> bytes:
    return struct.pack(_PHDR, ptype, flags, off, vaddr, vaddr, size, size, align)


def build_elf(words: list[int], data_size: int = 0x1000) -> bytes:
    """A minimal static RV64 ELF64: R+X text at 0, RW data at 0x2000.

    File offsets are page-aligned to their vaddrs as the loader requires.
    Text at vaddr 0 keeps the core's reset PC (0) and the ELF entry point
    identical, so both executors start at the same instruction.
    """
    text = b"".join(w.to_bytes(4, "little") for w in words)
    phnum = 2
    text_off = _PAGE  # first page holds headers only
    data_off = 2 * _PAGE
    ehdr = struct.pack(
        _EHDR,
        b"\x7fELF\x02\x01\x01" + b"\0" * 9,
        2, 243, 1,          # ET_EXEC, EM_RISCV, EV_CURRENT
        _TEXT_VADDR,        # entry
        64, 0, 0,           # phoff, shoff, flags
        64, 56, phnum, 0, 0, 0,
    )
    phdrs = _phdr(1, 0b101, text_off, _TEXT_VADDR, len(text), 4) + \
        _phdr(1, 0b110, data_off, _DATA_VADDR, data_size, 8)
    padding1 = b"\0" * (text_off - len(ehdr) - len(phdrs))
    padding2 = b"\0" * (data_off - text_off - len(text))
    return ehdr + phdrs + padding1 + text + padding2 + b"\0" * data_size


_REG_RE = re.compile(r"x(\d+)/\S+\s+([0-9a-f]{16})")
_PC_RE = re.compile(r"^\s*pc\s+([0-9a-f]{16})", re.MULTILINE)


def _parse_dumps(log_text: str) -> list[tuple[int, list[int]]]:
    """(pc, [x0..x31]) for every CPU-state dump in a QEMU `-d cpu` log."""
    dumps: list[tuple[int, list[int]]] = []
    blocks = re.split(r"(?=^\s*pc\s+[0-9a-f]{16})", log_text, flags=re.MULTILINE)
    for block in blocks:
        pc_match = _PC_RE.match(block)
        if not pc_match:
            continue
        pc = int(pc_match.group(1), 16)
        regs = [-1] * 32
        for match in _REG_RE.finditer(block):
            index = int(match.group(1))
            if 0 <= index < 32:
                regs[index] = int(match.group(2), 16)
        if any(v == -1 for v in regs):
            raise RuntimeError(f"incomplete register dump at pc {pc:#x}:\n{block}")
        dumps.append((pc, regs))
    return dumps


def run_reference(words: list[int], first_dump_pc: int) -> list[int]:
    """Execute `words` under QEMU and return x0..x31 after the program body.

    The state after the body is the CPU dump logged immediately before the
    first epilogue dump-store executes (see the module docstring).
    """
    usable, reason = qemu_available()
    if not usable:
        raise RuntimeError(f"QEMU reference unavailable: {reason}")

    with tempfile.TemporaryDirectory(prefix="spade-ref-") as tmp:
        image = Path(tmp) / "program"
        image.write_bytes(build_elf(words))
        image.chmod(0o755)
        log = Path(tmp) / "cpu.log"
        env = dict(os.environ, QEMU_ONE_INSN_PER_TB="on")
        proc = subprocess.run(
            [QEMU, "-d", "cpu,nochain", "-D", str(log), str(image)],
            capture_output=True, text=True, timeout=120, env=env,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"QEMU reference exited {proc.returncode} (expected 0): "
                f"{proc.stderr.strip()[:400]}"
            )
        dumps = _parse_dumps(log.read_text())
        for pc, regs in dumps:
            if pc == first_dump_pc:
                return regs
        last = f", last at {dumps[-1][0]:#x}" if dumps else ""
        raise RuntimeError(
            f"no CPU dump at pc {first_dump_pc:#x} ({len(dumps)} dumps logged{last})"
        )
