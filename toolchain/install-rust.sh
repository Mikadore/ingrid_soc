#!/usr/bin/env bash
# toolchain/install-rust.sh -- install Rust and the ARM Cortex-A9 target for
# the Rust HPS boundary library/CLI workspace. Nothing is stored in the
# repository; rustup manages the toolchain and target components.
set -euo pipefail

TOOLCHAIN="${INGRID_RUST_TOOLCHAIN:-stable}"
ARM_TARGET="${INGRID_HPS_TARGET:-armv7-unknown-linux-musleabihf}"

if ! command -v rustup >/dev/null 2>&1; then
  echo "rustup is required (install it from https://rustup.rs)" >&2
  exit 1
fi

rustup toolchain install "$TOOLCHAIN" --profile minimal
rustup target add --toolchain "$TOOLCHAIN" "$ARM_TARGET"
rustc "+$TOOLCHAIN" --version
cargo "+$TOOLCHAIN" --version
echo "Rust $TOOLCHAIN with $ARM_TARGET ready for the HPS workspace"
