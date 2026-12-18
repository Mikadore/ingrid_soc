#!/usr/bin/env bash
# sw/hello/build.sh -- reproducible bare-metal build.
#
# Requires the xPack RISC-V toolchain at toolchain/riscv-none-elf-gcc-15.2.0-1
# (see docs/03-manual-actions.md if missing).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$(dirname "$HERE")")"
TC="$ROOT/toolchain/riscv-none-elf-gcc-15.2.0-1/bin"

MARCH=rv32i_zicsr
MABI=ilp32
CC="$TC/riscv-none-elf-gcc"
OBJCOPY="$TC/riscv-none-elf-objcopy"
OBJDUMP="$TC/riscv-none-elf-objdump"

CFLAGS="-march=$MARCH -mabi=$MABI -O2 -ffreestanding -fno-builtin -nostdlib \
  -Wall -Wextra -g -mcmodel=medany -ffunction-sections -fdata-sections"
LDFLAGS="-T $HERE/link.ld -Wl,--gc-sections,--no-warn-rwx-segments"

mkdir -p "$HERE/build"
cd "$HERE"

$CC $CFLAGS -c start.S  -o build/start.o
$CC $CFLAGS -c main.c   -o build/main.o
$CC $CFLAGS $LDFLAGS build/start.o build/main.o -o build/hello.elf

$OBJDUMP -d build/hello.elf > build/hello.dis
$OBJCOPY -O binary build/hello.elf build/hello.bin
# Verilog memory init image ($readmemh, correct @ADDR semantics)
python3 "$ROOT/sw/tools/bin2hex.py" build/hello.bin build/hello.hex --base 0x80000000

echo "built:"
ls -la build/hello.elf build/hello.dis build/hello.bin build/hello.hex
