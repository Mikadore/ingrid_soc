#!/usr/bin/env bash
# toolchain/install-qemu-binfmt.sh -- one-time host setup for the source-built
# DE10-Nano SD image (needs sudo; run as: sudo ./toolchain/install-qemu-binfmt.sh)
#
# Registers a kernel binfmt_misc handler for 32-bit little-endian ARM
# executables (armhf), backed by the static qemu-arm binary that ships in the
# ingrid-image container. This is what lets `mmdebstrap --architectures=armhf
# --mode=fakechroot` execute Debian armhf package maintainer scripts during the
# rootfs bootstrap (docs/06).
#
# The host already has an aarch64 handler; this adds ONLY armv7. It is fully
# reversible:
#   sudo rm /proc/sys/fs/binfmt_misc/qemu-arm
#   sudo rm /var/usrlocal/bin/qemu-arm-static
#
# The static qemu binary is extracted from the ingrid-image container image
# (built from toolchain/Containerfile.image, Debian trixie qemu-user-static) by
# a NON-privileged step first; it is expected staged at:
#   build/tools/qemu-arm-static
# (`uv run ingrid env stage-tools` does this, or manually:
#   podman run --rm -v "$PWD/build/tools":/out localhost/ingrid-image \
#     cp /usr/bin/qemu-arm-static /out/)

set -euo pipefail

BINFMT=/proc/sys/fs/binfmt_misc
DEST=/var/usrlocal/bin/qemu-arm-static
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STAGED="$ROOT/build/tools/qemu-arm-static"

test -x "$STAGED" || { echo "ERROR: $STAGED missing -- run the staging step first (see header)."; exit 1; }

# 1. install it where the kernel can find it at exec time (persistent path,
#    survives container rebuilds; /var/usrlocal is writable on Bazzite)
sudo mkdir -p /var/usrlocal/bin
sudo cp "$STAGED" "$DEST"
sudo chmod 755 "$DEST"

# 2. register the handler (standard Debian qemu-user-binfmt entry for arm).
#    Magic matches 32-bit little-endian ARM ELF only; flags O,C,F:
#    O = legacy value kept for compatibility, C = do not strip credentials
#    (needed so sudo etc. work under emulation), F = fix binary (the kernel
#    opens the interpreter eagerly, so it survives even after chroot changes).
if [ -e "$BINFMT/qemu-arm" ]; then
  echo "binfmt handler qemu-arm already registered -- refreshing."
  echo -1 | sudo tee "$BINFMT/qemu-arm" >/dev/null
fi
printf ':qemu-arm:M::\\x7fELF\\x01\\x01\\x01\\x00\\x00\\x00\\x00\\x00\\x00\\x00\\x00\\x00\\x02\\x00\\x28\\x00:\\xff\\xff\\xff\\xff\\xff\\xff\\xff\\x00\\xff\\xff\\xff\\xff\\xff\\xff\\xff\\xff\\xfe\\xff\\xff\\xff:%s:OCF\n' \
  "$DEST" | sudo tee "$BINFMT/register" >/dev/null

echo "registered:"
cat "$BINFMT/qemu-arm"
echo
echo "smoke test (armv7 binary executed through the handler):"
# run an actual armhf binary (busybox from the pinned Debian bootstrap) on the
# host through the new handler
armbin="$(mktemp /tmp/arm-busybox.XXXXXX)"
for cand in "$ROOT/build/image-test/rfs/usr/bin/busybox" "$ROOT/build/rootfs/tree/usr/bin/busybox"; do
  if [ -x "$cand" ]; then cp "$cand" "$armbin"; break; fi
done
if [ ! -x "$armbin" ]; then echo "no armhf busybox found for the smoke test (harmless)"; rm -f "$armbin"; exit 0; fi
chmod +x "$armbin"
"$armbin" uname -m && echo "binfmt armhf handler: OK"
rm -f "$armbin"
