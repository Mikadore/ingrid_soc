#!/usr/bin/env bash
# toolchain/setup-license.sh -- deploy the (free, node-locked) Questa Starter
# license and print the env vars Questa needs.
#
# Usage:
#   toolchain/setup-license.sh <path-to-downloaded-license-file>
#
# The license file is a FlexLM .dat issued from the Altera self-service
# licensing portal (feature: intelqsimstarter, "Questa*- FPGA Starter
# Edition"). It is node-locked to your NIC(s) and expires annually -- renew it
# before the expiration date or Questa stops working (no grace period).
#
# The license file is NEVER copied into the repo: it lands in
# /var/data/ingrid-tools/licenses/ (git-ignored area) and only its *path* is
# exported via MGLS_LICENSE_FILE / LM_LICENSE_FILE.
set -euo pipefail

if [ $# -ne 1 ]; then
  echo "usage: $0 <license-file.dat>" >&2
  exit 1
fi

src="$1"
[ -f "$src" ] || { echo "not a file: $src" >&2; exit 1; }

dest_dir="/var/data/ingrid-tools/licenses"
dest="$dest_dir/questa-starter.dat"
mkdir -p "$dest_dir"

# FlexLM can be picky about trailing junk/CRLF from portal downloads.
# Normalize CRLF -> LF and strip the DAEMON line (only needed for served
# counted licenses; ours is uncounted + node-locked, so vsim validates the
# file directly and the placeholder daemon path would only confuse lmgrd).
sed -e 's/\r$//' -e '/^DAEMON[[:space:]]/d' "$src" > "$dest"
chmod 644 "$dest"

echo "deployed: $dest"
echo
echo "Add this to your environment (or rely on toolchain env files):"
echo "  export MGLS_LICENSE_FILE=$dest"
echo "  export LM_LICENSE_FILE=$dest"
echo
echo "Verify with (after Questa is installed):"
echo '  $QUARTUS_ROOTDIR/../../questa_fse/linux_amd64/vsim -version 2>/dev/null || true'
echo '  lmutil lmhostid   # should list c0180385345a and/or f02f74d1aedc'
