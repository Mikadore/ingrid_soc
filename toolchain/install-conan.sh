#!/usr/bin/env bash
# Install the pinned Conan 2 C++ package manager into ignored build/tools/conan.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="2.36.0"
VENV="$ROOT/build/tools/conan"

if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required to install Conan $VERSION into $VENV" >&2
  exit 1
fi

uv venv --clear "$VENV"
uv pip install --python "$VENV/bin/python" "conan==${VERSION}"
"$VENV/bin/conan" --version
