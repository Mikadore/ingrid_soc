#!/usr/bin/env python3
"""bin2hex.py -- convert a raw binary image into a Verilog $readmemh file.

Usage: bin2hex.py input.bin output.hex [--word-bytes 4] [--base 0x80000000]

Emits 32-bit big-endian-in-file-order words (i.e. plain little-endian memory
content packed 4 bytes per word, first byte in the LSB position) at the
original addresses as @ADDR lines. Unaligned tails are zero-padded.

This avoids the objcopy -O verilog address-scaling quirk where addresses are
emitted multiplied by the data width.
"""
import argparse
import sys
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--word-bytes", type=int, default=4)
    ap.add_argument("--base", default="0x0")
    args = ap.parse_args()

    data = Path(args.input).read_bytes()
    wb = args.word_bytes
    pad = (-len(data)) % wb
    data += b"\x00" * pad
    base = int(args.base, 0)

    lines = []
    addr = base
    for i in range(0, len(data), 16):
        chunk = data[i:i+16]
        words = [int.from_bytes(chunk[j:j+wb], "little") for j in range(0, len(chunk), wb)]
        lines.append(f"@{addr:08X}")
        lines.append(" ".join(f"{w:0{wb*2}X}" for w in words))
        addr += len(chunk)

    Path(args.output).write_text("\n".join(lines) + "\n")
    print(f"{args.output}: {len(data)//wb} words from {args.input}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
