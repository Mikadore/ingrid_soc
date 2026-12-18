#!/usr/bin/env bash
# toolchain/install-quartus.sh -- headless Quartus Prime Lite install from a
# manually downloaded tar (see docs/03-manual-actions.md).
#
# Usage:
#   QUARTUS_VERSION=25.1std QUARTUS_BUILD=1129 ./toolchain/install-quartus.sh
#
# Expects: toolchain/dl/quartus-lite-${QUARTUS_VERSION}.0.${QUARTUS_BUILD}-linux.tar
# Installs to: /var/data/ingrid-tools/quartus-lite-${QUARTUS_VERSION}
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"

QUARTUS_VERSION="${QUARTUS_VERSION:-25.1std}"
QUARTUS_BUILD="${QUARTUS_BUILD:-1129}"
TARBALL="$ROOT/toolchain/dl/quartus-lite-${QUARTUS_VERSION}.0.${QUARTUS_BUILD}-linux.tar"
INSTALL_DIR="/var/data/ingrid-tools/quartus-lite-${QUARTUS_VERSION}"

if [ ! -f "$TARBALL" ]; then
  echo "ERROR: $TARBALL not found."
  echo "Download it manually (SSO required) per docs/03-manual-actions.md:"
  echo "  https://www.altera.com/downloads/fpga-development-tools/quartus-prime-lite-edition-design-software-version-25-1-linux"
  exit 1
fi

mkdir -p "$(dirname "$INSTALL_DIR")"
workdir=$(mktemp -d /var/data/ingrid-tools/quartus-extract.XXXXXX)
echo "Extracting $TARBALL to $workdir ..."
tar -xf "$TARBALL" -C "$workdir"

installer=$(find "$workdir" -maxdepth 2 -name '*.run' -o -name 'qinst.sh' | head -1)
if [ -z "$installer" ]; then
  echo "ERROR: no installer (.run/qinst.sh) found in tarball"
  exit 1
fi

chmod +x "$installer"
"$installer" --mode untrusted \
  --inst_dir "$INSTALL_DIR" \
  --accept_eula 1 \
  --unattended_mode_ui none \
  ${QUARTUS_EXTRA_ARGS:-}

echo "Quartus installed to $INSTALL_DIR"
echo "Add to your shell (or make/Makefile env):"
echo "  export QUARTUS_ROOTDIR=$INSTALL_DIR/quartus"
echo
echo "Questa Starter needs the node-locked license (renews annually!):"
echo "  toolchain/setup-license.sh <your-license.dat>"
echo "  export MGLS_LICENSE_FILE=/var/data/ingrid-tools/licenses/questa-starter.dat"

# cleanup staging
rm -rf "$workdir"
