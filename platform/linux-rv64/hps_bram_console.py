#!/usr/bin/env python3
"""HPS-only interactive serial console over Ingrid's shared BRAM (0x4400..0x47FF).

Bridges the HPS terminal (over SSH) to OpenSBI's shared-BRAM ring buffer in
`fdt_serial_ingrid.c`, so OpenSBI and Linux (`earlycon=sbi console=hvc0`) can
be booted and used interactively using ONLY the DE10-Nano HPS — no external
UART adapter or Pi Zero required.

All BRAM MMIO accesses are strictly 32-bit aligned (ARMv7 Device memory safe).
Exit the interactive console with Ctrl-] (0x1d).
"""

from __future__ import annotations

import argparse
import ctypes
import mmap
import os
import select
import signal
import subprocess
import sys
import termios
import tty
from pathlib import Path

BRAM_PHYS_BASE = 0xFF220000
BRAM_SIZE = 0x8000

CON_BASE = 0x4400
HDR_MAGIC = CON_BASE + 0x00
HDR_VERSION = CON_BASE + 0x04
HDR_TX_HEAD = CON_BASE + 0x08
HDR_TX_TAIL = CON_BASE + 0x0C
HDR_RX_HEAD = CON_BASE + 0x10
HDR_RX_TAIL = CON_BASE + 0x14
HDR_TX_SIZE = CON_BASE + 0x18
HDR_RX_SLOTS = CON_BASE + 0x1C
HDR_FLAGS = CON_BASE + 0x20
HDR_TX_DROPS = CON_BASE + 0x24
HDR_BOOT_EPOCH = CON_BASE + 0x28

TX_BUF_OFF = CON_BASE + 0x40
RX_BUF_OFF = CON_BASE + 0x240

CON_MAGIC = 0x49434F4E  # "ICON"
CON_VERSION = 1
TX_SIZE = 512
TX_MASK = TX_SIZE - 1
RX_SLOTS = 64
RX_MASK = RX_SLOTS - 1

FLAG_ATTACHED = 1 << 0
FLAG_NO_UART_WAIT = 1 << 1

ESCAPE_BYTE = 0x1D  # Ctrl-]


def discover_uio(expected_name: str, expected_addr: int, min_size: int) -> tuple[str, int]:
    root = Path("/sys/class/uio")
    for entry in sorted(root.iterdir()):
        name_p = entry / "name"
        if not name_p.is_file():
            continue
        if name_p.read_text(encoding="utf-8").strip() != expected_name:
            continue
        addr = int((entry / "maps/map0/addr").read_text().strip(), 16)
        size = int((entry / "maps/map0/size").read_text().strip(), 16)
        if addr != expected_addr or size < min_size:
            raise RuntimeError(
                f"{entry.name}: addr={addr:#x} size={size:#x}, "
                f"expected addr={expected_addr:#x} size>={min_size:#x}"
            )
        return f"/dev/{entry.name}", size
    raise RuntimeError(f"UIO device {expected_name!r} not found")


class BramWindow:
    """Strictly 32-bit aligned MMIO window for ARMv7 Device memory."""

    def __init__(self, dev: str, size: int):
        self.fd = os.open(dev, os.O_RDWR | os.O_SYNC)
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

    def read_tx_bytes(self, start: int, count: int) -> bytes:
        out = bytearray(count)
        i = 0
        while i < count:
            idx = (start + i) & TX_MASK
            word_off = TX_BUF_OFF + (idx & ~3)
            word = self.read32(word_off)
            lane = idx & 3
            while lane < 4 and i < count:
                out[i] = (word >> (lane * 8)) & 0xFF
                i += 1
                lane += 1
                if ((start + i) & TX_MASK) == 0:
                    break
        return bytes(out)

    def write_rx_byte(self, slot: int, byte_val: int) -> None:
        self.write32(RX_BUF_OFF + ((slot & RX_MASK) * 4), byte_val & 0xFF)


def init_console_ring(
    bram: BramWindow, flags: int, reset_ptrs: bool
) -> tuple[int, int, int]:
    valid = (
        bram.read32(HDR_MAGIC) == CON_MAGIC
        and bram.read32(HDR_VERSION) == CON_VERSION
    )
    if reset_ptrs:
        boot_epoch = bram.read32(HDR_BOOT_EPOCH) if valid else 0
        bram.write32(HDR_TX_HEAD, 0)
        bram.write32(HDR_TX_TAIL, 0)
        bram.write32(HDR_RX_HEAD, 0)
        bram.write32(HDR_RX_TAIL, 0)
        bram.write32(HDR_TX_SIZE, TX_SIZE)
        bram.write32(HDR_RX_SLOTS, RX_SLOTS)
        bram.write32(HDR_TX_DROPS, 0)
        bram.write32(HDR_FLAGS, flags)
        bram.write32(HDR_BOOT_EPOCH, boot_epoch)
        bram.write32(HDR_VERSION, CON_VERSION)
        bram.write32(HDR_MAGIC, CON_MAGIC)
        return 0, 0, boot_epoch

    if not valid:
        sys.stderr.write(
            "[hps-console] Warning: BRAM console ring not initialized by OpenSBI yet; waiting for boot...\r\n"
        )
        sys.stderr.flush()
    bram.write32(HDR_FLAGS, flags)
    tx_tail = bram.read32(HDR_TX_TAIL) if valid else 0
    rx_head = bram.read32(HDR_RX_HEAD) if valid else 0
    boot_epoch = bram.read32(HDR_BOOT_EPOCH) if valid else 0
    return tx_tail, rx_head, boot_epoch


def main() -> int:
    ap = argparse.ArgumentParser(
        description="HPS-only interactive serial console for Ingrid RV64 via shared BRAM."
    )
    ap.add_argument("--boot", action="store_true", help="Trigger OpenSBI reboot before/while attaching")
    ap.add_argument("--ingrid-hps", default="/root/opensbi-mvp/ingrid-hps")
    ap.add_argument("--opensbi", default="/root/opensbi-mvp/fw_jump.bin")
    ap.add_argument("--dtb", default="/root/linux-rv64/ingrid-linux.dtb")
    ap.add_argument("--payload", default="/root/linux-rv64/Image")
    ap.add_argument("--timeout-ms", type=int, default=15000)
    ap.add_argument(
        "--uart-wait",
        action="store_true",
        help="Keep blocking on hardware UART TX_SPACE (useful if Pi Zero is also attached)",
    )
    args = ap.parse_args()

    dev, size = discover_uio("ghrd-bram", BRAM_PHYS_BASE, BRAM_SIZE)
    bram = BramWindow(dev, size)

    flags = FLAG_ATTACHED
    if not args.uart_wait:
        flags |= FLAG_NO_UART_WAIT

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    is_tty = os.isatty(stdin_fd)
    old_termios = None
    boot_proc: subprocess.Popen[bytes] | None = None
    stop = False

    def _on_sig(_signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGHUP, _on_sig)

    pending_rx = bytearray()
    boot_checked = False
    last_tx_byte = 0
    drops = 0

    def write_stdout_norm(raw: bytes) -> None:
        nonlocal last_tx_byte
        out = bytearray()
        for b in raw:
            if b == 0x0A and last_tx_byte != 0x0D:
                out.append(0x0D)
            out.append(b)
            last_tx_byte = b
        mv = memoryview(out)
        written = 0
        while written < len(mv):
            written += os.write(stdout_fd, mv[written:])

    try:
        tx_tail, rx_head, boot_epoch = init_console_ring(
            bram, flags, reset_ptrs=args.boot
        )

        if args.boot:
            cmd = [
                args.ingrid_hps,
                "core",
                "reboot",
                "--mode",
                "opensbi",
                "--opensbi",
                args.opensbi,
                "--dtb",
                args.dtb,
                "--payload",
                args.payload,
                "--timeout-ms",
                str(args.timeout_ms),
            ]
            sys.stderr.write(
                "[hps-console] Booting OpenSBI -> Linux via shared-BRAM console (detach: Ctrl-])...\r\n"
            )
            sys.stderr.flush()
            boot_proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        else:
            sys.stderr.write(
                "[hps-console] Attached to shared-BRAM console (detach: Ctrl-])...\r\n"
            )
            sys.stderr.flush()

        if is_tty:
            old_termios = termios.tcgetattr(stdin_fd)
            tty.setraw(stdin_fd)

        while not stop:
            # Check background reboot process completion once.
            if boot_proc is not None and not boot_checked:
                rc = boot_proc.poll()
                if rc is not None:
                    boot_checked = True
                    out_b, err_b = boot_proc.communicate()
                    if rc != 0:
                        msg = (
                            f"\r\n[hps-console] ingrid-hps core reboot FAILED (rc={rc}):\r\n"
                            f"{out_b.decode('utf-8', 'replace')}"
                            f"{err_b.decode('utf-8', 'replace')}\r\n"
                        )
                        write_stdout_norm(msg.encode("utf-8"))
                        return rc

            # Detect OpenSBI re-initialization via monotonic BOOT_EPOCH.
            cur_epoch = bram.read32(HDR_BOOT_EPOCH)
            if cur_epoch != boot_epoch:
                boot_epoch = cur_epoch
                tx_tail = 0
                rx_head = 0
                pending_rx.clear()
                if bram.read32(HDR_TX_TAIL) != 0:
                    bram.write32(HDR_TX_TAIL, 0)
                if bram.read32(HDR_RX_HEAD) != 0:
                    bram.write32(HDR_RX_HEAD, 0)

            # Drain TX ring (core -> HPS).
            tx_head = bram.read32(HDR_TX_HEAD)
            avail = (tx_head - tx_tail) & 0xFFFFFFFF
            if avail > TX_SIZE:
                # Fallback resync: always publish reset tx_tail even if tx_head == 0.
                tx_tail = 0
                avail = tx_head & 0xFFFFFFFF
                if avail > TX_SIZE:
                    tx_tail = (tx_head - TX_SIZE) & 0xFFFFFFFF
                    avail = TX_SIZE
                bram.write32(HDR_TX_TAIL, tx_tail)
            if avail > 0:
                chunk = bram.read_tx_bytes(tx_tail, avail)
                tx_tail = (tx_tail + avail) & 0xFFFFFFFF
                bram.write32(HDR_TX_TAIL, tx_tail)
                write_stdout_norm(chunk)

            # Flush any pending RX bytes into BRAM RX ring (HPS -> core).
            if pending_rx:
                rx_tail = bram.read32(HDR_RX_TAIL)
                used = (rx_head - rx_tail) & 0xFFFFFFFF
                if used > RX_SLOTS:
                    rx_head = rx_tail
                    bram.write32(HDR_RX_HEAD, rx_head)
                    used = 0
                free = RX_SLOTS - used
                if free > 0:
                    take = min(free, len(pending_rx))
                    for b in pending_rx[:take]:
                        bram.write_rx_byte(rx_head, b)
                        rx_head = (rx_head + 1) & 0xFFFFFFFF
                    bram.write32(HDR_RX_HEAD, rx_head)
                    del pending_rx[:take]

            # Wait briefly for stdin (1 ms when active, 5 ms idle).
            timeout = 0.001 if (avail > 0 or pending_rx) else 0.005
            rlist, _, _ = select.select([stdin_fd], [], [], timeout)
            if rlist:
                try:
                    data = os.read(stdin_fd, 64)
                except OSError:
                    break
                if not data:
                    break
                for b in data:
                    if b == ESCAPE_BYTE:
                        stop = True
                        break
                    pending_rx.append(b)
    finally:
        if boot_proc is not None and boot_proc.poll() is None:
            boot_proc.terminate()
            try:
                boot_proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                boot_proc.kill()
                boot_proc.wait()
        if old_termios is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_termios)
            except (termios.error, OSError):
                pass
        # Always clear HPS_ATTACHED so the core never spins for a detached HPS.
        try:
            bram.write32(HDR_FLAGS, 0)
            drops = bram.read32(HDR_TX_DROPS)
        finally:
            bram.close()
        try:
            sys.stderr.write(f"\r\n[hps-console] Detached (tx_drops={drops}).\r\n")
            sys.stderr.flush()
        except OSError:
            pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
