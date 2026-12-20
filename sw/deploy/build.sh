#!/usr/bin/env bash
# sw/deploy/build.sh -- cross-compile the HPS userspace tooling.
#
# Requires toolchain/zig-0.17.1 (see docs/03-manual-actions.md; auto-installed
# by toolchain/install-zig.sh).
#
# Usage:
#   ./build.sh          # Cross-compile for ARM HPS (default)
#   ./build.sh native   # Build for host (native testing)
#   ./build.sh test     # Run native tests
#
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$(dirname "$HERE")")"
ZIG="$ROOT/toolchain/zig-0.17.1/zig"

mkdir -p "$HERE/build"

ACTION="${1:-cross}"

case "$ACTION" in
    cross)
        # HPS target: dual Cortex-A9, hardfloat ARMv7-A
        "$ZIG" build-exe "$HERE/src/main.zig" \
            -target arm-linux-gnueabihf -mcpu cortex_a9 -O ReleaseSmall \
            -femit-bin="$HERE/build/ingrid-deploy"
        echo "built: $HERE/build/ingrid-deploy (arm-linux-gnueabihf static)"
        ;;
    native)
        # Native build for host testing
        "$ZIG" build-exe "$HERE/src/main.zig" \
            -O Debug \
            -femit-bin="$HERE/build/ingrid-deploy-native"
        echo "built: $HERE/build/ingrid-deploy-native (native)"
        ;;
    test)
        # Run native tests
        "$ZIG" test "$HERE/src/main.zig"
        echo "tests passed"
        ;;
    *)
        echo "Usage: $0 [cross|native|test]" >&2
        exit 1
        ;;
esac
