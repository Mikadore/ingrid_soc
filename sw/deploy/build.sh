#!/usr/bin/env bash
# sw/deploy/build.sh -- cross-compile the HPS userspace tooling skeleton.
#
# Requires toolchain/zig-0.17.1 (see docs/03-manual-actions.md; auto-installed
# by toolchain/install-zig.sh).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$(dirname "$HERE")")"
ZIG="$ROOT/toolchain/zig-0.17.1/zig"

mkdir -p "$HERE/build"
# HPS target: dual Cortex-A9, hardfloat ARMv7-A
"$ZIG" build-exe "$HERE/src/main.zig" \
    -target arm-linux-gnueabihf -mcpu cortex_a9 -O ReleaseSmall \
    -femit-bin="$HERE/build/ingrid-deploy"
echo "built: $HERE/build/ingrid-deploy (arm-linux-gnueabihf static)"
