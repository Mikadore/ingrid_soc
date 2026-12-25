#!/usr/bin/env bash
# toolchain/install-zig.sh -- vendor Zig into toolchain/ for FPGA soft-core firmware builds.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ZIG_VER="${ZIG_VER:-0.17.1}"
URL="https://ziglang.org/download/${ZIG_VER}/zig-x86_64-linux-${ZIG_VER}.tar.xz"

if [ -x "$HERE/zig-${ZIG_VER}/zig" ]; then
  echo "zig ${ZIG_VER} already installed"
  exit 0
fi
mkdir -p "$HERE/dl"
curl -sL --max-time 600 -o "$HERE/dl/zig-${ZIG_VER}.tar.xz" "$URL"
tar xJf "$HERE/dl/zig-${ZIG_VER}.tar.xz" -C "$HERE"
mv "$HERE/zig-x86_64-linux-${ZIG_VER}" "$HERE/zig-${ZIG_VER}"
"$HERE/zig-${ZIG_VER}/zig" version
