#!/usr/bin/env python3
"""Physical-board EEMBC CoreMark runner executed on the DE10-Nano HPS Linux.

Runs audited CoreMark S-mode and/or M-mode payloads serially on the live
DE10-Nano via `ingrid-hps core reboot`, waits for HPS_NOTIFY (GIC SPI 43 UIO
IRQ) + BRAM RESULT `INGRIDOK`, reads back DDR3 `CoreMarkTelemetry` (`INGCMRK1`)
and the full CoreMark text report, verifies FNV-1a integrity, parses the EEMBC
CRCs and validation line, and writes raw per-run JSON.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import mmap
import os
import re
import select
import struct
import subprocess
import sys
import time
from pathlib import Path

BRAM_PHYS_BASE = 0xFF220000
BRAM_SIZE = 0x8000
MBOX_PHYS_BASE = 0xFF208000
MBOX_SIZE = 0x1000
DDR_PHYS_BASE = 0x30000000
DDR_SIZE = 0x04000000

BRAM_RESULT_OFF = 0x4040
MBOX_HPS_NOTIFY = 0x0058

DDR_TELEMETRY_OFF = 0x00100000
DDR_LOG_OFF = 0x00100100

RESULT_MAGIC = 0x494E475249444F4B  # "INGRIDOK"
TELEMETRY_MAGIC = 0x314B524D43474E49  # "INGCMRK1"
EXPECTED_FLAGS = 0x1F

TELEMETRY_FMT = "<16Q"
TELEMETRY_SIZE = struct.calcsize(TELEMETRY_FMT)


def fnv1a_64(data: bytes) -> int:
    h = 0xCBF29CE484222325
    for b in data:
        h ^= b
        h = (h * 0x00000100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def discover_uio(expected_name: str, expected_addr: int, min_size: int) -> tuple[str, int]:
    root = Path("/sys/class/uio")
    for entry in sorted(root.iterdir()):
        name_p = entry / "name"
        if not name_p.is_file():
            continue
        name = name_p.read_text(encoding="utf-8").strip()
        if name != expected_name:
            continue
        addr = int((entry / "maps/map0/addr").read_text().strip(), 16)
        size = int((entry / "maps/map0/size").read_text().strip(), 16)
        off_p = entry / "maps/map0/offset"
        map_off = int(off_p.read_text().strip(), 16) if off_p.is_file() else 0
        if map_off != 0:
            raise RuntimeError(f"{entry.name}: non-zero map0/offset {map_off:#x}")
        if addr != expected_addr or size < min_size:
            raise RuntimeError(
                f"{entry.name} ({name}): addr={addr:#x} size={size:#x}, "
                f"expected addr={expected_addr:#x} size>={min_size:#x}"
            )
        return f"/dev/{entry.name}", size
    raise RuntimeError(f"UIO device {expected_name!r} not found")


class UioWindow:
    """Strictly 32-bit aligned MMIO window (ARMv7 Device memory safe)."""

    def __init__(self, dev: str, size: int, nonblock_irq: bool = False):
        flags = os.O_RDWR | os.O_SYNC
        if nonblock_irq:
            flags |= os.O_NONBLOCK
        self.fd = os.open(dev, flags)
        self.size = size
        self.mm = mmap.mmap(
            self.fd,
            size,
            flags=mmap.MAP_SHARED,
            prot=mmap.PROT_READ | mmap.PROT_WRITE,
            offset=0,
        )
        self._u32 = (ctypes.c_uint32 * (size // 4)).from_buffer(self.mm)

    def close(self) -> None:
        del self._u32
        self.mm.close()
        os.close(self.fd)

    def read32(self, off: int) -> int:
        return int(self._u32[off >> 2])

    def write32(self, off: int, val: int) -> None:
        self._u32[off >> 2] = val & 0xFFFFFFFF

    def read64(self, off: int) -> int:
        lo = self.read32(off)
        hi = self.read32(off + 4)
        return lo | (hi << 32)

    def write64(self, off: int, val: int) -> None:
        self.write32(off, val & 0xFFFFFFFF)
        self.write32(off + 4, (val >> 32) & 0xFFFFFFFF)

    def read_bytes(self, off: int, length: int) -> bytes:
        assert (off & 3) == 0
        words = (length + 3) // 4
        base = off >> 2
        arr = (ctypes.c_uint32 * words)()
        for i in range(words):
            arr[i] = self._u32[base + i]
        return bytes(arr)[:length]

    def drain_irq_fd(self) -> None:
        while True:
            try:
                os.read(self.fd, 4)
            except BlockingIOError:
                break

    def enable_irq(self) -> None:
        os.write(self.fd, struct.pack("<I", 1))

    def wait_irq(self, timeout_s: float) -> tuple[int, int]:
        rlist, _, _ = select.select([self.fd], [], [], timeout_s)
        if not rlist:
            raise TimeoutError(f"UIO IRQ wait timed out after {timeout_s}s")
        t_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        data = os.read(self.fd, 4)
        cnt = struct.unpack("<I", data)[0] if len(data) == 4 else 0
        return t_ns, cnt


def run_cmd(cmd: list[str]) -> str:
    p = subprocess.run(cmd, text=True, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"Command failed ({p.returncode}): {' '.join(cmd)}\n{p.stdout}\n{p.stderr}")
    return p.stdout


def parse_coremark_log(text: str) -> dict:
    def find_int(pat: str) -> int | None:
        m = re.search(pat, text)
        return int(m.group(1)) if m else None

    def find_hex(pat: str) -> str | None:
        m = re.search(pat, text)
        return m.group(1).lower() if m else None

    def find_str(pat: str) -> str | None:
        m = re.search(pat, text)
        return m.group(1).strip() if m else None

    return {
        "coremark_size": find_int(r"CoreMark Size\s*:\s*(\d+)"),
        "total_ticks": find_int(r"Total ticks\s*:\s*(\d+)"),
        "total_time_secs_int": find_int(r"Total time \(secs\)\s*:\s*(\d+)"),
        "iterations_per_sec_int": find_int(r"Iterations/Sec\s*:\s*(\d+)"),
        "iterations": find_int(r"Iterations\s*:\s*(\d+)"),
        "compiler_version": find_str(r"Compiler version\s*:\s*(.+)"),
        "compiler_flags": find_str(r"Compiler flags\s*:\s*(.+)"),
        "memory_location": find_str(r"Memory location\s*:\s*(.+)"),
        "seedcrc": find_hex(r"seedcrc\s*:\s*(0x[0-9a-fA-F]+)"),
        "crclist": find_hex(r"\[0\]crclist\s*:\s*(0x[0-9a-fA-F]+)"),
        "crcmatrix": find_hex(r"\[0\]crcmatrix\s*:\s*(0x[0-9a-fA-F]+)"),
        "crcstate": find_hex(r"\[0\]crcstate\s*:\s*(0x[0-9a-fA-F]+)"),
        "crcfinal": find_hex(r"\[0\]crcfinal\s*:\s*(0x[0-9a-fA-F]+)"),
        "validated": ("Correct operation validated." in text),
        "errors_detected": ("Errors detected" in text) or ("ERROR!" in text),
    }


def run_one_coremark(
    ingrid_hps: Path,
    payload: Path,
    mode: str,
    rep_idx: int,
    bram: UioWindow,
    mbox: UioWindow,
    ddr: UioWindow,
    timeout_s: float,
) -> dict:
    # Arm UIO IRQ BEFORE reboot so we catch HPS_NOTIFY cleanly (fallback polls BRAM).
    mbox.write64(MBOX_HPS_NOTIFY, 1)
    mbox.drain_irq_fd()
    mbox.enable_irq()

    t_start_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
    reboot_out = run_cmd([
        str(ingrid_hps), "core", "reboot",
        "--payload", str(payload),
        "--mode", mode,
    ])

    # CoreMark executes >= 10 seconds + auto-tune (~1-3 seconds).
    deadline = time.monotonic() + timeout_s
    t_done_ns = 0
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            res_magic = bram.read64(BRAM_RESULT_OFF)
            raise TimeoutError(
                f"CoreMark ({mode}-mode rep {rep_idx}) timed out after {timeout_s}s; BRAM RESULT={res_magic:#x}"
            )
        rlist, _, _ = select.select([mbox.fd], [], [], min(0.25, rem))
        if rlist:
            t_done_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            try:
                os.read(mbox.fd, 4)
            except BlockingIOError:
                pass
            mbox.write64(MBOX_HPS_NOTIFY, 1)
        res_magic = bram.read64(BRAM_RESULT_OFF)
        if res_magic == RESULT_MAGIC:
            if t_done_ns == 0:
                t_done_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            break
        if res_magic not in (0, RESULT_MAGIC):
            raise RuntimeError(f"CoreMark ({mode}-mode rep {rep_idx}) failed: BRAM RESULT={res_magic:#x}")
        if rlist:
            mbox.enable_irq()

    res_words = [bram.read64(BRAM_RESULT_OFF + i * 8) for i in range(8)]
    tel_bytes = ddr.read_bytes(DDR_TELEMETRY_OFF, TELEMETRY_SIZE)
    vals = struct.unpack(TELEMETRY_FMT, tel_bytes)
    tel = {
        "magic": vals[0],
        "version": vals[1],
        "mode": vals[2],
        "integrity_flags": vals[3],
        "ticks_per_sec_cfg": vals[4],
        "start_cycle": vals[5],
        "stop_cycle": vals[6],
        "start_instret": vals[7],
        "stop_instret": vals[8],
        "start_time": vals[9],
        "stop_time": vals[10],
        "log_len": vals[11],
        "log_fnv1a": vals[12],
        "start_stop_calls": vals[13],
    }
    if tel["magic"] != TELEMETRY_MAGIC:
        raise RuntimeError(f"Bad CoreMark telemetry magic: {tel['magic']:#x} (flags={tel['integrity_flags']:#x})")
    if tel["integrity_flags"] != EXPECTED_FLAGS:
        raise RuntimeError(f"CoreMark integrity_flags={tel['integrity_flags']:#x} != {EXPECTED_FLAGS:#x}")

    raw_log = ddr.read_bytes(DDR_LOG_OFF, tel["log_len"])
    obs_fnv = fnv1a_64(raw_log)
    if obs_fnv != tel["log_fnv1a"]:
        raise RuntimeError(f"CoreMark log FNV-1a mismatch: {obs_fnv:#x} != {tel['log_fnv1a']:#x}")

    log_text = raw_log.decode("utf-8", errors="replace")
    parsed = parse_coremark_log(log_text)
    if not parsed["validated"] or parsed["errors_detected"]:
        raise RuntimeError(f"CoreMark validation failed!\n{log_text}")

    d_cycle = (tel["stop_cycle"] - tel["start_cycle"]) & 0xFFFFFFFFFFFFFFFF
    d_instret = (tel["stop_instret"] - tel["start_instret"]) & 0xFFFFFFFFFFFFFFFF
    d_time = (tel["stop_time"] - tel["start_time"]) & 0xFFFFFFFFFFFFFFFF

    cache_status = run_cmd([str(ingrid_hps), "cache", "status"]).strip()
    core_status = run_cmd([str(ingrid_hps), "core", "status"]).strip()

    return {
        "mode": mode,
        "rep_idx": rep_idx,
        "payload_name": payload.name,
        "payload_size_bytes": payload.stat().st_size,
        "payload_sha256": sha256_file(payload),
        "wall_elapsed_ns": t_done_ns - t_start_ns,
        "d_cycle": d_cycle,
        "d_instret": d_instret,
        "d_time": d_time,
        "cycle_minus_time": d_cycle - d_time,
        "telemetry": tel,
        "parsed": parsed,
        "log_text": log_text,
        "bram_result_words": [hex(w) for w in res_words],
        "cache_status": cache_status,
        "core_status": core_status,
        "reboot_stdout": reboot_out.strip(),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Run EEMBC CoreMark v1.02 on physical DE10-Nano.")
    ap.add_argument("--ingrid-hps", type=Path, required=True)
    ap.add_argument("--smode-payload", type=Path, required=True)
    ap.add_argument("--mmode-payload", type=Path, default=None)
    ap.add_argument("--reps", type=int, default=3, help="Official >=10s repetitions per mode (default: 3)")
    ap.add_argument("--timeout", type=float, default=120.0, help="Per-run timeout in seconds")
    ap.add_argument("--out-json", type=Path, required=True)
    args = ap.parse_args()

    bram_dev, bram_sz = discover_uio("ghrd-bram", BRAM_PHYS_BASE, BRAM_SIZE)
    mbox_dev, mbox_sz = discover_uio("ingrid-mbox", MBOX_PHYS_BASE, MBOX_SIZE)
    ddr_dev, ddr_sz = discover_uio("ingrid-ddr", DDR_PHYS_BASE, DDR_SIZE)

    bram = UioWindow(bram_dev, bram_sz)
    mbox = UioWindow(mbox_dev, mbox_sz, nonblock_irq=True)
    ddr = UioWindow(ddr_dev, ddr_sz)
    try:
        board_meta = {
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "uname": run_cmd(["uname", "-a"]).strip(),
            "fpga0_state": Path("/sys/class/fpga_manager/fpga0/state").read_text().strip(),
            "boot_rbf_sha256": sha256_file(Path("/boot/soc_system.rbf")),
            "boot_dtb_sha256": sha256_file(Path("/boot/socfpga_cyclone5_de10nano.dtb")),
            "boot_scr_sha256": sha256_file(Path("/boot/boot.scr")),
            "ghrd_status": run_cmd([str(args.ingrid_hps), "ghrd", "status"]).strip(),
            "cache_info": run_cmd([str(args.ingrid_hps), "cache", "info"]).strip(),
        }

        runs: list[dict] = []
        plan: list[tuple[str, Path]] = [("s", args.smode_payload)]
        if args.mmode_payload is not None:
            plan.append(("m", args.mmode_payload))

        for mode, payload in plan:
            for r in range(args.reps):
                sys.stderr.write(f"[CoreMark] Running {mode}-mode rep {r + 1}/{args.reps} ({payload.name})...\n")
                res = run_one_coremark(
                    args.ingrid_hps, payload, mode, r, bram, mbox, ddr, args.timeout,
                )
                iters = res["parsed"]["iterations"]
                cfg_hz = float(res["telemetry"]["ticks_per_sec_cfg"])
                secs = res["d_cycle"] / cfg_hz
                score = iters / secs
                cpi = res["d_cycle"] / float(res["d_instret"])
                sys.stderr.write(
                    f"  -> VALID: iters={iters}, d_cycle={res['d_cycle']}, "
                    f"time={secs:.3f}s, CoreMark={score:.4f} ({score / (cfg_hz / 1e6):.5f} CM/MHz), "
                    f"CPI={cpi:.3f}, c-t={res['cycle_minus_time']}\n"
                )
                runs.append(res)

        out = {
            "board": board_meta,
            "runs": runs,
        }
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
        sys.stderr.write(f"DONE: {len(runs)} validated CoreMark runs -> {args.out_json}\n")
        return 0
    finally:
        ddr.close()
        mbox.close()
        bram.close()


if __name__ == "__main__":
    raise SystemExit(main())
