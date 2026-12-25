#!/usr/bin/env bash
# toolchain/install-rust.sh -- install the pinned Rust toolchain for the Rust
# RV64I payload. Uses rustup so `cargo +<toolchain>` and -Z build-std resolve
# the matching rust-src component; nothing is stored in the repository.
set -euo pipefail

TOOLCHAIN="${INGRID_RUST_TOOLCHAIN:-nightly-2026-12-24}"

if ! command -v rustup >/dev/null 2>&1; then
  echo "rustup is required (install it from https://rustup.rs/)" >&2
  exit 1
fi

rustup toolchain install "$TOOLCHAIN" --profile minimal --component rust-src
rustc "+$TOOLCHAIN" --version
cargo "+$TOOLCHAIN" --version
echo "pinned Rust toolchain $TOOLCHAIN with rust-src ready"
