#!/usr/bin/env python3
"""On-board DE10-Nano benchmark driver (runs locally on ARM Linux HPS).

Uses `ingrid-hps` for DDR-safe warm reboot/staging and status checks, and
Linux UIO (`ghrd-bram`, `ingrid-mbox`, `ingrid-ddr`) discovered by sysfs name
for fast zero-SSH-jitter telemetry readback, clock-frequency calibration, and
HPS/mailbox round-trip latency measurements.

Never flashes an SD card or reprograms the FPGA.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import mmap
import os
import select
import struct
import subprocess
import sys
import time
from pathlib import Path

# Platform constants (mirrored from build/generated/ingrid_platform.json)
BRAM_PHYS_BASE = 0xFF220000
BRAM_SIZE = 0x8000
MBOX_PHYS_BASE = 0xFF208000
MBOX_SIZE = 0x1000
DDR_PHYS_BASE = 0x30000000
DDR_SIZE = 0x04000000

BRAM_RESULT_OFF = 0x4040
BRAM_INTERACTIVE_OFF = 0x4680
BRAM_M2S_USB_TX_BUF_OFF = 0x4C80
BRAM_M2S_USB_TX_BUF_SIZE = 896

DDR_RESULTS_OFF = 0x00100000

RESULT_MAGIC_OK = 0x494E475249444F4B  # "INGRIDOK"
HEADER_MAGIC_OK = 0x3146524550474E49  # "INGPERF1"
FAIL_MAGIC = 0x4652455044414221       # "!BADPERF"
INTERACTIVE_MAGIC = 0x3154524950474E49  # "INGPIRT1"

MBOX_ENTRY_PC = 0x10
MBOX_IMG_BASE = 0x18
MBOX_IMG_LEN = 0x20
MBOX_REQ_META = 0x28
MBOX_DOORBELL = 0x30
MBOX_IRQ_STATUS = 0x38
MBOX_DOORBELL_COUNT = 0x50
MBOX_HPS_NOTIFY = 0x58

MBOX_CMD_EVENT = 3
M2S_EVENT_USB_TX_DATA = 2

HEADER_FMT = "<16Q"
HEADER_SIZE = struct.calcsize(HEADER_FMT)  # 128 B
RECORD_FMT = "<II7Q"
RECORD_SIZE = struct.calcsize(RECORD_FMT)  # 64 B
INTERACTIVE_FMT = "<3QII12Q"
INTERACTIVE_SIZE = struct.calcsize(INTERACTIVE_FMT)  # 128 B

assert HEADER_SIZE == 128
assert RECORD_SIZE == 64
assert INTERACTIVE_SIZE == 128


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


def discover_uio(name: str, expected_addr: int, expected_size: int) -> tuple[Path, int]:
    class_dir = Path("/sys/class/uio")
    matches = []
    for entry in sorted(class_dir.iterdir()):
        if not entry.name.startswith("uio"):
            continue
        dev_name = (entry / "name").read_text().strip()
        if dev_name == name:
            addr = int((entry / "maps/map0/addr").read_text().strip(), 16)
            size = int((entry / "maps/map0/size").read_text().strip(), 16)
            offset = int((entry / "maps/map0/offset").read_text().strip(), 16)
            if addr != expected_addr or size != expected_size or offset != 0:
                raise RuntimeError(
                    f"UIO {name} map0 mismatch: got addr={addr:#x} size={size:#x} offset={offset:#x}, "
                    f"expected addr={expected_addr:#x} size={expected_size:#x} offset=0x0"
                )
            matches.append((Path("/dev") / entry.name, size))
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly 1 UIO device named {name!r}, found {len(matches)}")
    return matches[0]


class UioWindow:
    """Strictly 32-bit aligned MMIO access over ARMv7 non-cached UIO mmap.

    Never invokes glibc memcpy/memmove on Device/Strongly-Ordered mappings
    (which could emit unaligned LDRD/NEON instructions and raise SIGBUS).
    """

    def __init__(self, dev_path: Path, size: int, nonblock_irq: bool = False):
        flags = os.O_RDWR | os.O_SYNC
        if nonblock_irq:
            flags |= os.O_NONBLOCK
        self.fd = os.open(str(dev_path), flags)
        self.size = size
        self.mm = mmap.mmap(self.fd, size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=0)
        self._u32 = (ctypes.c_uint32 * (size // 4)).from_buffer(self.mm)

    def close(self) -> None:
        self._u32 = None
        self.mm.close()
        os.close(self.fd)

    def read32(self, off: int) -> int:
        if off & 3:
            raise ValueError(f"Unaligned 32-bit read offset {off:#x}")
        return int(self._u32[off >> 2])

    def write32(self, off: int, val: int) -> None:
        if off & 3:
            raise ValueError(f"Unaligned 32-bit write offset {off:#x}")
        self._u32[off >> 2] = val & 0xFFFFFFFF

    def read64(self, off: int) -> int:
        lo = self.read32(off)
        hi = self.read32(off + 4)
        return lo | (hi << 32)

    def write64(self, off: int, val: int) -> None:
        self.write32(off, val & 0xFFFFFFFF)
        self.write32(off + 4, (val >> 32) & 0xFFFFFFFF)

    def read_bytes(self, off: int, length: int) -> bytes:
        if (off & 3) or (length & 3):
            raise ValueError(f"read_bytes requires 4-byte aligned off={off:#x} len={length}")
        n = length // 4
        base = off >> 2
        u32 = self._u32
        words = [int(u32[base + i]) for i in range(n)]
        return struct.pack(f"<{n}I", *words)

    def write_bytes(self, off: int, data: bytes) -> None:
        if (off & 3) or (len(data) & 3):
            raise ValueError(f"write_bytes requires 4-byte aligned off={off:#x} len={len(data)}")
        n = len(data) // 4
        base = off >> 2
        u32 = self._u32
        words = struct.unpack(f"<{n}I", data)
        for i, w in enumerate(words):
            u32[base + i] = w

    def enable_irq(self) -> None:
        os.write(self.fd, struct.pack("=I", 1))

    def drain_irq_fd(self) -> None:
        while True:
            r, _, _ = select.select([self.fd], [], [], 0.0)
            if not r:
                return
            try:
                os.read(self.fd, 4)
            except BlockingIOError:
                return

    def wait_irq(self, timeout_s: float) -> int:
        deadline = time.monotonic() + timeout_s
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Timed out waiting for UIO interrupt")
            r, _, _ = select.select([self.fd], [], [], rem)
            if not r:
                raise TimeoutError("Timed out waiting for UIO interrupt")
            try:
                raw = os.read(self.fd, 4)
                if len(raw) == 4:
                    return struct.unpack("=I", raw)[0]
            except BlockingIOError:
                continue


def ack_hps_notify(mbox: UioWindow) -> bool:
    mbox.write32(MBOX_HPS_NOTIFY, 1)
    return (mbox.read32(MBOX_HPS_NOTIFY) & 1) != 0


def arm_hps_notify_irq(mbox: UioWindow) -> None:
    """Clear any pending HPS_NOTIFY, drain stale UIO fd counts, and arm GIC IRQ."""
    ack_hps_notify(mbox)
    mbox.drain_irq_fd()
    mbox.enable_irq()


def wait_armed_hps_notify_irq(mbox: UioWindow, timeout_s: float) -> tuple[int, int]:
    """Wait on an ALREADY-ARMED UIO IRQ for HPS_NOTIFY, returning (monotonic_raw_ns, count)."""
    deadline = time.monotonic() + timeout_s
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("Timed out waiting for armed HPS_NOTIFY IRQ")
        mbox.wait_irq(rem)
        ts = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        raw = mbox.read64(MBOX_HPS_NOTIFY)
        ack_hps_notify(mbox)
        if raw & 1:
            return ts, raw >> 32
        mbox.enable_irq()


def send_usb_tx_event(mbox: UioWindow, bram: UioWindow, data: bytes, cookie: int, seq: int) -> None:
    if len(data) < 1 or len(data) > BRAM_M2S_USB_TX_BUF_SIZE:
        raise ValueError(f"Invalid USB_TX payload length {len(data)}")
    # Ensure doorbell is idle
    deadline = time.monotonic() + 2.0
    while True:
        st = mbox.read64(MBOX_IRQ_STATUS)
        if st & 0x6:
            raise RuntimeError(f"Mailbox sticky error IRQ_STATUS={st:#x}")
        if (st & 1) == 0:
            break
        if time.monotonic() > deadline:
            raise TimeoutError("Mailbox doorbell did not clear")
    # Write USB_TX_BUF bytes (32-bit aligned bulk slice write through noncached UIO)
    bram.write_bytes(BRAM_M2S_USB_TX_BUF_OFF, data)
    # Readback final word as lightweight-bridge ordering barrier
    _ = bram.read32(BRAM_M2S_USB_TX_BUF_OFF)
    req_meta = ((seq & 0xFFFFFFFF) << 32) | ((M2S_EVENT_USB_TX_DATA & 0xFFFFFF) << 8) | MBOX_CMD_EVENT
    mbox.write64(MBOX_ENTRY_PC, cookie)
    mbox.write64(MBOX_IMG_BASE, 0)
    mbox.write64(MBOX_IMG_LEN, len(data))
    mbox.write64(MBOX_REQ_META, req_meta)
    mbox.write32(MBOX_DOORBELL, 1)


def read_interactive_reply(bram: UioWindow) -> dict:
    raw = bram.read_bytes(BRAM_INTERACTIVE_OFF, INTERACTIVE_SIZE)
    vals = struct.unpack(INTERACTIVE_FMT, raw)
    return {
        "magic": vals[0],
        "seq": vals[1],
        "cookie": vals[2],
        "event_seq": vals[3],
        "mbox_seq": vals[4],
        "len": vals[5],
        "checksum": vals[6],
        "m_timestamp": vals[7],
        "t_wake": vals[8],
        "c_wake": vals[9],
        "i_wake": vals[10],
        "t_done": vals[11],
        "c_done": vals[12],
        "i_done": vals[13],
        "aux0": vals[14],
        "aux1": vals[15],
        "aux2": vals[16],
    }


def run_cmd(argv: list[str]) -> str:
    proc = subprocess.run(argv, text=True, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(argv)}\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout


def run_suite_payload(
    ingrid_hps: Path,
    payload: Path,
    mode: str,
    bram: UioWindow,
    mbox: UioWindow,
    ddr: UioWindow,
    timeout_s: float = 120.0,
) -> dict:
    # Do NOT write DDR before `core reboot` parks the core in reset; the
    # bootloader clears BRAM RESULT and the payload clears DDR header magic.
    t_boot_start = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
    reboot_out = run_cmd([
        str(ingrid_hps), "core", "reboot",
        "--payload", str(payload),
        "--mode", mode,
        "--timeout-ms", "10000",
    ])
    # Wait for core completion (`RESULT.MAGIC == INGRIDOK` or `FAIL_MAGIC`).
    deadline = time.monotonic() + timeout_s
    while True:
        magic = bram.read64(BRAM_RESULT_OFF)
        if magic in (RESULT_MAGIC_OK, FAIL_MAGIC):
            break
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Timed out waiting for {payload.name} ({mode}-mode) completion; "
                f"RESULT.MAGIC={magic:#018x}, COUNTER={bram.read64(BRAM_RESULT_OFF + 8)}"
            )
        time.sleep(0.01)
    t_suite_done = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)

    # Acknowledge the completion HPS_NOTIFY pulse so interactive phase starts clean.
    ack_hps_notify(mbox)
    mbox.drain_irq_fd()

    # Read BRAM RESULT block
    res_words = [bram.read64(BRAM_RESULT_OFF + 8 * i) for i in range(8)]
    if res_words[0] != RESULT_MAGIC_OK:
        raise RuntimeError(
            f"Benchmark payload reported failure: RESULT words={[hex(w) for w in res_words]}"
        )

    # Read DDR Header (128 B)
    hdr_bytes = ddr.read_bytes(DDR_RESULTS_OFF, HEADER_SIZE)
    hdr_vals = struct.unpack(HEADER_FMT, hdr_bytes)
    header = {
        "magic": hdr_vals[0],
        "version": hdr_vals[1],
        "mode": hdr_vals[2],
        "warmup_reps": hdr_vals[3],
        "timed_reps": hdr_vals[4],
        "record_count": hdr_vals[5],
        "suite_start_cycle": hdr_vals[6],
        "suite_end_cycle": hdr_vals[7],
        "suite_start_time": hdr_vals[8],
        "suite_end_time": hdr_vals[9],
        "suite_start_instret": hdr_vals[10],
        "suite_end_instret": hdr_vals[11],
        "integrity_flags": hdr_vals[12],
        "records_fnv1a": hdr_vals[13],
        "error_code": hdr_vals[14],
        "error_detail": hdr_vals[15],
    }
    if header["magic"] != HEADER_MAGIC_OK:
        raise RuntimeError(f"Bad DDR telemetry magic: {header}")
    if header["error_code"] != 0 or header["integrity_flags"] != 0x7F:
        raise RuntimeError(f"Telemetry integrity check failed: {header}")

    rec_count = header["record_count"]
    raw_recs = ddr.read_bytes(DDR_RESULTS_OFF + HEADER_SIZE, rec_count * RECORD_SIZE)
    obs_fnv = fnv1a_64(raw_recs)
    if obs_fnv != header["records_fnv1a"]:
        raise RuntimeError(
            f"DDR telemetry FNV-1a mismatch: observed {obs_fnv:#018x} != expected {header['records_fnv1a']:#018x}"
        )

    records = []
    for i in range(rec_count):
        vals = struct.unpack_from(RECORD_FMT, raw_recs, i * RECORD_SIZE)
        records.append({
            "case_id": vals[0],
            "rep_idx": vals[1],
            "cycles": vals[2],
            "instret": vals[3],
            "time_ticks": vals[4],
            "checksum": vals[5],
            "ops": vals[6],
            "bytes": vals[7],
            "aux": vals[8],
        })

    cache_status = run_cmd([str(ingrid_hps), "cache", "status"])
    core_status = run_cmd([str(ingrid_hps), "core", "status"])

    return {
        "mode": mode,
        "payload_name": payload.name,
        "payload_size_bytes": payload.stat().st_size,
        "payload_sha256": sha256_file(payload),
        "reboot_stdout": reboot_out.strip(),
        "wall_elapsed_ns": t_suite_done - t_boot_start,
        "bram_result_words": [hex(w) for w in res_words],
        "header": header,
        "records": records,
        "cache_status": cache_status.strip(),
        "core_status": core_status.strip(),
    }


def wait_interactive_ready(bram: UioWindow, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if bram.read64(BRAM_INTERACTIVE_OFF) == INTERACTIVE_MAGIC:
            return
        time.sleep(0.001)
    raise TimeoutError("S-mode interactive server did not publish INGPIRT1 ready sentinel")


def run_clock_calibration(
    bram: UioWindow,
    mbox: UioWindow,
    warmup: int = 2,
    reps: int = 10,
    wait_ticks: int = 25_000_000,
) -> list[dict]:
    """Measure physical core_pll frequency against ARM CLOCK_MONOTONIC_RAW."""
    wait_interactive_ready(bram)
    seq = mbox.read64(MBOX_DOORBELL_COUNT)
    expected_reply_seq = bram.read64(BRAM_INTERACTIVE_OFF + 8)
    out = []
    payload = struct.pack("<Q", wait_ticks)
    for r in range(warmup + reps):
        seq += 1
        expected_reply_seq += 1
        cookie = 0xCA110000 | (r + 1)
        # Pre-arm GIC IRQ BEFORE ringing doorbell so pulse #1 and pulse #2
        # both take the identical hardware IRQ -> select -> read wake path.
        arm_hps_notify_irq(mbox)
        send_usb_tx_event(mbox, bram, payload, cookie, seq)
        # First HPS_NOTIFY = start of exact wait_ticks interval (after 1 ms settle)
        t0_ns, _ = wait_armed_hps_notify_irq(mbox, 5.0)
        # Re-arm immediately for second HPS_NOTIFY (0.5 s later)
        mbox.drain_irq_fd()
        mbox.enable_irq()
        t1_ns, _ = wait_armed_hps_notify_irq(mbox, 5.0)
        # Core writes InteractiveReply right after pulse #2; wait briefly for seq.
        dl = time.monotonic() + 1.0
        while bram.read64(BRAM_INTERACTIVE_OFF + 8) != expected_reply_seq:
            if time.monotonic() > dl:
                raise TimeoutError("Clock calibration reply seq did not advance")
        rep = read_interactive_reply(bram)
        if rep["magic"] != INTERACTIVE_MAGIC or rep["cookie"] != cookie:
            raise RuntimeError(f"Clock calibration reply mismatch: {rep}")
        if r >= warmup:
            elapsed_ns = t1_ns - t0_ns
            d_cycle = rep["aux0"]
            d_time = rep["aux1"]
            d_instret = rep["aux2"]
            hz_from_time = (d_time * 1_000_000_000.0) / elapsed_ns
            hz_from_cycle = (d_cycle * 1_000_000_000.0) / elapsed_ns
            out.append({
                "rep_idx": r - warmup,
                "target_ticks": wait_ticks,
                "d_cycle": d_cycle,
                "d_time": d_time,
                "d_instret": d_instret,
                "hps_elapsed_ns": elapsed_ns,
                "observed_hz_time": hz_from_time,
                "observed_hz_cycle": hz_from_cycle,
            })
    return out


def run_mailbox_rtt(
    bram: UioWindow,
    mbox: UioWindow,
    payload_sizes: tuple[int, ...] = (64, 512),
    warmup: int = 5,
    reps: int = 30,
) -> list[dict]:
    """Measure HPS <-> M-monitor <-> S-mode mailbox event round-trip latency."""
    wait_interactive_ready(bram)
    seq = mbox.read64(MBOX_DOORBELL_COUNT)
    out = []
    for sz in payload_sizes:
        data = bytes(((i * 37 + sz) & 0xFF) for i in range(sz))
        expected_fnv = fnv1a_64(data)
        for r in range(warmup + reps):
            seq += 1
            cookie = 0xE0000000 | (sz << 12) | (r + 1)
            # Arm GIC IRQ BEFORE starting timer so syscall overhead is excluded
            # and every repetition takes the exact UIO IRQ wake path.
            arm_hps_notify_irq(mbox)

            t0_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            send_usb_tx_event(mbox, bram, data, cookie, seq)
            t_irq_ns, _ = wait_armed_hps_notify_irq(mbox, 5.0)
            rep = read_interactive_reply(bram)
            t1_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)

            if rep["magic"] != INTERACTIVE_MAGIC or rep["cookie"] != cookie:
                raise RuntimeError(f"Mailbox RTT reply mismatch: {rep}")
            if rep["checksum"] != expected_fnv or rep["len"] != sz:
                raise RuntimeError(
                    f"Mailbox RTT checksum/len mismatch: got len={rep['len']} csum={rep['checksum']:#x}, "
                    f"expected len={sz} csum={expected_fnv:#x}"
                )
            if r >= warmup:
                out.append({
                    "payload_bytes": sz,
                    "rep_idx": r - warmup,
                    "hps_total_ns": t1_ns - t0_ns,
                    "hps_to_irq_ns": t_irq_ns - t0_ns,
                    "m_to_s_wake_ticks": (rep["t_wake"] - rep["m_timestamp"]) & 0xFFFFFFFFFFFFFFFF,
                    "core_service_cycles": (rep["c_done"] - rep["c_wake"]) & 0xFFFFFFFFFFFFFFFF,
                    "core_service_instret": (rep["i_done"] - rep["i_wake"]) & 0xFFFFFFFFFFFFFFFF,
                    "core_service_time_ticks": (rep["t_done"] - rep["t_wake"]) & 0xFFFFFFFFFFFFFFFF,
                    "checksum": rep["checksum"],
                })
    return out


def read_ingrid_interrupts() -> str:
    lines = Path("/proc/interrupts").read_text(encoding="utf-8", errors="replace").splitlines()
    matched = [ln for ln in lines if ("ingrid" in ln.lower() or "uio" in ln.lower())]
    return "\n".join(matched)


def main() -> int:
    ap = argparse.ArgumentParser(description="Run Ingrid SoC physical-board performance baseline on DE10-Nano.")
    ap.add_argument("--ingrid-hps", type=Path, required=True)
    ap.add_argument("--smode-payload", type=Path, required=True)
    ap.add_argument("--mmode-payload", type=Path, required=True)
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
            "interrupts_before": read_ingrid_interrupts(),
        }

        sys.stderr.write("[1/4] Running S-mode full benchmark suite...\n")
        smode_run = run_suite_payload(args.ingrid_hps, args.smode_payload, "s", bram, mbox, ddr)

        sys.stderr.write("[2/4] Running physical core clock calibration (10 x 0.5s)...\n")
        clock_cal = run_clock_calibration(bram, mbox, warmup=2, reps=10, wait_ticks=25_000_000)

        sys.stderr.write("[3/4] Running HPS/mailbox round-trip benchmarks (64B & 512B, 30 reps each)...\n")
        mailbox_rtt = run_mailbox_rtt(bram, mbox, payload_sizes=(64, 512), warmup=5, reps=30)

        sys.stderr.write("[4/4] Running M-mode comparison benchmark suite...\n")
        mmode_run = run_suite_payload(args.ingrid_hps, args.mmode_payload, "m", bram, mbox, ddr)

        board_meta["interrupts_after"] = read_ingrid_interrupts()

        bundle = {
            "board": board_meta,
            "smode": smode_run,
            "mmode": mmode_run,
            "clock_calibration": clock_cal,
            "mailbox_rtt": mailbox_rtt,
        }
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
        sys.stderr.write(
            f"DONE: S-mode={len(smode_run['records'])} records, "
            f"M-mode={len(mmode_run['records'])} records, "
            f"clock_cal={len(clock_cal)}, mailbox_rtt={len(mailbox_rtt)} -> {args.out_json}\n"
        )
        return 0
    finally:
        ddr.close()
        mbox.close()
        bram.close()


if __name__ == "__main__":
    raise SystemExit(main())
