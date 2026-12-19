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

# FlexLM/SALT can be picky about trailing junk/CRLF from portal downloads.
# Normalize BOM + CRLF -> LF and strip the DAEMON line (only needed for served
# counted licenses; ours is uncounted + node-locked, so the license validates
# directly and the placeholder daemon path would only confuse lmgrd).
sed -e 's/^\xEF\xBB\xBF//' -e 's/\r$//' -e '/^DAEMON[[:space:]]/d' "$src" > "$dest"
chmod 644 "$dest"

echo "deployed: $dest"
echo
echo "Add this to your environment (or rely on toolchain/env-quartus.sh):"
echo "  export SALT_LICENSE_SERVER=$dest   # REQUIRED by Questa 2025.x (SALT client)"
echo "  export MGLS_LICENSE_FILE=$dest     # legacy FlexLM var, harmless to also set"
echo "  export LM_LICENSE_FILE=$dest       # legacy FlexLM var, harmless to also set"
echo
echo "Verify with (after Questa is installed):"
echo "  LM_LICENSE_FILE= SALT_LICENSE_SERVER=$dest vsim -c -do 'quit -f'"
