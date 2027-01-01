#!/usr/bin/env bash
# Install the pinned Spike (riscv-isa-sim / libriscv) RISC-V reference
# simulator used by the opt-in `hps-sim-cosim` tandem lockstep addon.
#
# The drop is a reproducible local toolchain (git-ignored like the pinned
# Bender/Swim/Conan/Zig drops under build/tools and toolchain/):
#
#   toolchain/install-spike.sh                       # toolchain/spike-<pin12>
#   toolchain/install-spike.sh --prefix /opt/spike   # container install
#   toolchain/install-spike.sh --jobs 8
#
# It builds the pinned upstream commit (both the `spike` executable and the
# `libriscv.a` / `libsoftfloat.a` / `libfdt.a` static archives plus headers)
# and stages the configure-generated `config.h` next to the installed headers,
# which upstream's `make install` omits but `riscv/processor.h` requires.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Pinned upstream commit (riscv-software-src/riscv-isa-sim). Nested
# submodules (berkeley-softfloat-3) are pinned by the commit's gitlink.
SPIKE_PIN="7d673bdd2582a39e39d128167c80d0e068124f5d"
SPIKE_REPO="https://github.com/riscv-software-src/riscv-isa-sim.git"

PREFIX="$ROOT/toolchain/spike-${SPIKE_PIN:0:12}"
JOBS="$(nproc 2>/dev/null || echo 4)"
SRC="$ROOT/build/tools/spike-src"

usage() {
  cat <<EOF
usage: $0 [--prefix <DIR>] [--jobs <N>] [--src <DIR>]

  --prefix <DIR>  install prefix (default: $PREFIX)
  --jobs <N>      parallel build jobs (default: $JOBS)
  --src <DIR>     pinned source checkout (default: $SRC)
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix)
      PREFIX="${2:?--prefix needs a value}"
      shift 2
      ;;
    --prefix=*)
      PREFIX="${1#--prefix=}"
      shift
      ;;
    --jobs)
      JOBS="${2:?--jobs needs a value}"
      shift 2
      ;;
    --jobs=*)
      JOBS="${1#--jobs=}"
      shift
      ;;
    --src)
      SRC="${2:?--src needs a value}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

for tool in git make c++ cc; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "error: '$tool' is required to build Spike $SPIKE_PIN" >&2
    exit 1
  fi
done

if [ -x "$PREFIX/bin/spike" ] && [ -f "$PREFIX/include/riscv/processor.h" ] \
   && [ -f "$PREFIX/include/riscv/config.h" ] && [ -f "$PREFIX/lib/libriscv.a" ]; then
  echo "Spike $SPIKE_PIN already installed at $PREFIX"
  "$PREFIX/bin/spike" --help >/dev/null 2>&1
  exit 0
fi

mkdir -p "$(dirname "$SRC")" "$(dirname "$PREFIX")"

if [ ! -d "$SRC/.git" ]; then
  rm -rf "$SRC"
  git clone --quiet "$SPIKE_REPO" "$SRC"
fi

git -C "$SRC" fetch --quiet origin "$SPIKE_PIN" || true
git -C "$SRC" checkout --quiet --force "$SPIKE_PIN"
git -C "$SRC" submodule update --init --recursive --quiet

BUILD="$SRC/build-${SPIKE_PIN:0:12}"
rm -rf "$BUILD"
mkdir -p "$BUILD"
(
  cd "$BUILD"
  "$SRC/configure" --prefix="$PREFIX" >/dev/null
  make -j"$JOBS" >/dev/null
  make install >/dev/null
)

# `make install` installs shared objects and the public headers, but not the
# generated config.h nor the static archives that libriscv consumers link.
mkdir -p "$PREFIX/lib" "$PREFIX/include/riscv"
for archive in libriscv.a libdisasm.a libsoftfloat.a libfdt.a; do
  cp "$BUILD/$archive" "$PREFIX/lib/$archive"
done
cp "$BUILD/config.h" "$PREFIX/include/riscv/config.h"

mkdir -p "$PREFIX/share"
cat > "$PREFIX/share/ingrid-spike.txt" <<EOF
repo=$SPIKE_REPO
commit=$SPIKE_PIN
prefix=$PREFIX
EOF

"$PREFIX/bin/spike" --help >/dev/null 2>&1
echo "Installed Spike $SPIKE_PIN at $PREFIX"
echo "  libriscv:  $PREFIX/lib/libriscv.a"
echo "  headers:   $PREFIX/include/riscv"
echo "  spike:     $PREFIX/bin/spike"
