#!/bin/bash
# image/sd/assemble-image.sh -- assemble the SD-card image file (regular file;
# no device, no loop mounts, nothing privileged).  Runs INSIDE the
# ingrid-image container as its root.
#
# Layout (grounded in the Cyclone V SoC BootROM, see docs/06):
#   MBR table; p1 type 0xa2 (raw SPL+U-Boot at the partition start),
#   p2 FAT32 (zImage, DTB, boot.scr), p3 ext4 rootfs (mkfs.ext4 -d from the
#   container-native tree: numeric ownership, setuid bits, symlinks and
#   device nodes preserved).  U-Boot env (card offset 0x4400) stays in the
#   MBR gap -- partition 1 starts at sector 2048.
set -euo pipefail

IMAGE="" SIZE_MIB="" SFP="" BOOTFILES="" TREE=""
A2_START="" A2_SIZE_MIB="" FAT_START="" FAT_SIZE_MIB="" ROOT_START=""
IMAGE_INFO="" UBOOT_ENV_OFFSET=0

while [ $# -gt 0 ]; do
  case "$1" in
    --image) IMAGE="$2"; shift 2;;
    --size-mib) SIZE_MIB="$2"; shift 2;;
    --uboot-sfp) SFP="$2"; shift 2;;
    --bootfiles) BOOTFILES="$2"; shift 2;;
    --rootfs-tree) TREE="$2"; shift 2;;
    --a2-start-sector) A2_START="$2"; shift 2;;
    --a2-size-mib) A2_SIZE_MIB="$2"; shift 2;;
    --fat-start-sector) FAT_START="$2"; shift 2;;
    --fat-size-mib) FAT_SIZE_MIB="$2"; shift 2;;
    --root-start-sector) ROOT_START="$2"; shift 2;;
    --image-info) IMAGE_INFO="$2"; shift 2;;
    --uboot-env-offset) UBOOT_ENV_OFFSET="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

for req in IMAGE SIZE_MIB SFP BOOTFILES TREE A2_START A2_SIZE_MIB FAT_START \
           FAT_SIZE_MIB ROOT_START; do
  [ -n "${!req}" ] || { echo "missing --$(echo "$req" | tr _ - | tr A-Z a-z)" >&2; exit 2; }
done

TOTAL_SECTORS=$(( SIZE_MIB * 2048 ))
ROOT_SECTORS=$(( TOTAL_SECTORS - ROOT_START ))
ROOT_MIB=$(( ROOT_SECTORS / 2048 ))
A2_SECTORS=$(( A2_SIZE_MIB * 2048 ))
FAT_SECTORS=$(( FAT_SIZE_MIB * 2048 ))

if [ "$ROOT_SECTORS" -le 0 ] || [ $(( ROOT_SECTORS % 2 )) -ne 0 ]; then
  echo "ERROR: root partition must occupy a positive whole number of KiB sectors" >&2
  exit 1
fi

echo "==> image: $IMAGE ($SIZE_MIB MiB; a2 ${A2_SIZE_MIB}MiB @s$A2_START, fat ${FAT_SIZE_MIB}MiB @s$FAT_START, ext4 ${ROOT_MIB}MiB @s$ROOT_START)"

work="$(mktemp -d /work/build/image/assemble.XXXXXX)"
trap 'rm -rf "$work"' EXIT

# --- partition table (MBR; the BootROM parses MBR, not GPT) ---------------------
truncate -s "$(( SIZE_MIB ))MiB" "$IMAGE"
sfdisk --quiet "$IMAGE" <<EOF
label: dos
start=$A2_START, size=$A2_SECTORS, type=0xa2
start=$FAT_START, size=$FAT_SECTORS, type=0x0c
start=$ROOT_START, size=$ROOT_SECTORS, type=0x83
EOF

# --- p1: raw SPL + U-Boot at the A2 partition start ------------------------------
dd if="$SFP" of="$IMAGE" bs=512 seek="$A2_START" conv=notrunc status=none
sfp_sectors=$(( $(stat -c %s "$SFP") / 512 ))
if [ "$sfp_sectors" -gt "$A2_SECTORS" ]; then
  echo "ERROR: u-boot-with-spl.sfp larger than the a2 partition" >&2; exit 1
fi

# --- p2: FAT boot partition, populated unprivileged with mtools ------------------
bootfat="$work/boot.vfat"
truncate -s "$(( FAT_SIZE_MIB ))MiB" "$bootfat"
mkfs.vfat -F 32 -S 512 -n INGRID "$bootfat" >/dev/null
for f in "$BOOTFILES"/*; do
  mcopy -i "$bootfat" -s "$f" ::
done
mdir -i "$bootfat" :: | head -8
dd if="$bootfat" of="$IMAGE" bs=512 seek="$FAT_START" conv=notrunc status=none

# --- p3: ext4 rootfs via mkfs.ext4 -d (no loop mount; metadata is real) ----------
rootfs="$work/rootfs.ext4"
rm -f "$rootfs"
mkfs.ext4 -F -q -d "$TREE" -L ingrid-root -b 4096 \
  -E lazy_itable_init=0,lazy_journal_init=0 \
  "$rootfs" "$(( ROOT_SECTORS / 2 ))k"
e2fsck -fn "$rootfs" | tail -2
dd if="$rootfs" of="$IMAGE" bs=512 seek="$ROOT_START" conv=notrunc status=none

# --- non-destructive self-check ---------------------------------------------------
sfdisk -d "$IMAGE"
echo "---- FAT content:"
mdir -i "$IMAGE@@$(( FAT_START ))s" :: 2>/dev/null || \
  mdir -i "$IMAGE@@$(( FAT_START * 512 ))" :: 2>/dev/null
echo "---- ext4 sanity (debugfs, read-only):"
debugfs -R "ls -l /etc/shadow" "$rootfs" 2>/dev/null | head -2

if [ -n "$IMAGE_INFO" ]; then
  : # image-info.txt is written by the graph generator (typed provenance)
fi
echo "==> image assembled: $IMAGE ($(du -h --apparent-size "$IMAGE" | cut -f1) apparent, $(du -h "$IMAGE" | cut -f1) on disk)"
