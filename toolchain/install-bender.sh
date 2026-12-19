#!/usr/bin/env bash
# Install the pinned Bender HDL source/dependency manager into ignored build/.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="0.31.0"

if ! command -v cargo >/dev/null 2>&1; then
  echo "cargo is required to install Bender $VERSION" >&2
  exit 1
fi

cargo install --locked --version "$VERSION" --root "$ROOT/build/tools/bender" bender
"$ROOT/build/tools/bender/bin/bender" --version
