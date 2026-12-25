#!/usr/bin/env python3
"""bin2hex.py -- convert a raw binary image into a text initialization file.

Usage: bin2hex.py input.bin output.hex [--word-bytes 4] [--base 0x80000000]
                   [--format readmemh|intel-hex]

Formats:

* ``readmemh`` (default): Verilog ``$readmemh`` text with ``@ADDR`` lines.
  Words are plain little-endian memory content packed ``--word-bytes`` bytes
  per word, first byte in the LSB position.  Emitted at the original
  addresses (``--base``), which avoids the objcopy -O verilog address-scaling
  quirk where addresses are emitted multiplied by the data width.

* ``intel-hex``: Intel HEX records the Quartus ``altsyncram`` initialization
  consumes for the GHRD on-chip RAM.  Verified against the vendor RAM model:
  one record per ``--word-bytes``-wide word, data bytes most-significant
  first (the first record byte is the most-significant byte of the word),
  and the record address is the **word index** (not a byte address).
  Extended linear address records (type 04) are emitted when the word index
  exceeds 16 bits.  Unaligned tails are zero-padded.
"""

import argparse
import sys
from pathlib import Path


def render_readmemh(data: bytes, word_bytes: int, base: int) -> str:
    pad = (-len(data)) % word_bytes
    data += b"\x00" * pad
    lines = []
    addr = base
    for i in range(0, len(data), 16):
        chunk = data[i:i + 16]
        words = [
            int.from_bytes(chunk[j:j + word_bytes], "little")
            for j in range(0, len(chunk), word_bytes)
        ]
        lines.append(f"@{addr:08X}")
        lines.append(" ".join(f"{w:0{word_bytes * 2}X}" for w in words))
        addr += len(chunk)
    return "\n".join(lines) + "\n"


def intel_hex_record(address: int, record_type: int, payload: bytes) -> str:
    body = bytes(
        [
            len(payload),
            (address >> 8) & 0xFF,
            address & 0xFF,
            record_type,
        ]
    ) + payload
    checksum = (-sum(body)) & 0xFF
    return ":" + body.hex().upper() + f"{checksum:02X}"


def render_intel_hex(data: bytes, word_bytes: int, pad_words: int | None = None) -> str:
    pad = (-len(data)) % word_bytes
    data += b"\x00" * pad
    word_count = len(data) // word_bytes
    if pad_words is not None:
        if pad_words < word_count:
            raise ValueError(
                f"--pad-words {pad_words} is smaller than the {word_count}-word image"
            )
        data += b"\x00" * (pad_words - word_count) * word_bytes
    lines = []
    upper = 0
    for index in range(0, len(data) // word_bytes):
        word = data[index * word_bytes:(index + 1) * word_bytes]
        high = (index >> 16) & 0xFFFF
        if high != upper:
            upper = high
            lines.append(intel_hex_record(0, 0x04, bytes([(high >> 8) & 0xFF, high & 0xFF])))
        # altsyncram interprets the first record byte as the most-significant
        # byte of the word; the raw binary is little-endian, so reverse it.
        lines.append(intel_hex_record(index & 0xFFFF, 0x00, word[::-1]))
    lines.append(intel_hex_record(0, 0x01, b""))
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--word-bytes", type=int, default=4)
    ap.add_argument("--base", default="0x0")
    ap.add_argument("--format", choices=("readmemh", "intel-hex"), default="readmemh")
    ap.add_argument(
        "--max-bytes",
        type=lambda value: int(value, 0),
        default=None,
        help="fail if the raw image is larger than this many bytes",
    )
    ap.add_argument(
        "--pad-words",
        type=lambda value: int(value, 0),
        default=None,
        help="intel-hex only: emit zero records up to this word index "
        "(full memory depth, like the vendor-generated file)",
    )
    args = ap.parse_args()
    if args.word_bytes <= 0:
        ap.error("--word-bytes must be positive")

    data = Path(args.input).read_bytes()
    if args.max_bytes is not None and len(data) > args.max_bytes:
        print(
            f"{args.input}: image is {len(data)} bytes, exceeding the "
            f"{args.max_bytes}-byte region limit",
            file=sys.stderr,
        )
        return 1
    if args.format == "readmemh":
        text = render_readmemh(data, args.word_bytes, int(args.base, 0))
    else:
        text = render_intel_hex(data, args.word_bytes, args.pad_words)

    Path(args.output).write_text(text)
    word_count = (len(data) + args.word_bytes - 1) // args.word_bytes
    print(
        f"{args.output}: {word_count} x {args.word_bytes}-byte words "
        f"from {args.input} ({args.format})",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
