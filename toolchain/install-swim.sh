#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cargo install --locked --force \
  --root "${repo_root}/build/tools/swim" \
  --git https://codeberg.org/spade-lang/swim.git \
  --rev 278293cd495063f70f60079626625943a77591a4

printf 'Installed pinned Swim at %s\n' "${repo_root}/build/tools/swim/bin/swim"
