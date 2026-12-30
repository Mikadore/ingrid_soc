#!/bin/bash
# image/sd/customize-rootfs.sh -- finalize the Debian armhf rootfs tree and
# stage the boot artifacts (runs INSIDE the ingrid-image container, as the
# container's root, so numeric ownership/setuid bits/device nodes are real).
#
# Consumed by the generated Ninja graph; every value comes from the typed
# ingrid configuration (see build.py) via arguments.
set -euo pipefail

usage() { echo "usage: $0 --tree DIR --modules DIR --bootfiles DIR [--boot-cmd FILE]
 --kernel-release VER --hostname H [--console DEV] --root-device DEV
 --boot-partition MMC --kernel-addr A --fdt-addr A --fdt-file F
 --debian-snapshot URL --runtime-suite S --runtime-mirror M
 [--extra-bootargs ARGS] [--password-hash HASH] [--authorized-keys FILE]
 [--mac-address MAC] [--fpga-rbf FILE]
 [--fpga-rbf-file NAME] [--fpga-load-addr ADDR] [--enable-fpga-bridges|--no-enable-fpga-bridges]
 [--kernel-image NAME]"; }

TREE="" MODS="" BOOTFILES="" BOOTCMD="" KREL="" HOSTNAME_="" CONSOLE="" EXTRA_BOOTARGS=""
ROOTDEV="" BOOTPART="" KADDR="" FADDR="" FDTFILE="" SNAP="" SUITE="" MIRROR=""
PHASH="" AUTHKEYS="" MACADDR="" RBFFILE="" KIMG="zImage"
FPGARBFFILE="soc_system.rbf" FPGALOADADDR="0x02200000" ENABLEBRIDGES=1

while [ $# -gt 0 ]; do
  case "$1" in
    --tree) TREE="$2"; shift 2;;
    --modules) MODS="$2"; shift 2;;
    --bootfiles) BOOTFILES="$2"; shift 2;;
    --boot-cmd) BOOTCMD="$2"; shift 2;;
    --kernel-release) KREL="$2"; shift 2;;
    --hostname) HOSTNAME_="$2"; shift 2;;
    --console) CONSOLE="$2"; shift 2;;
    --extra-bootargs) EXTRA_BOOTARGS="$2"; shift 2;;
    --root-device) ROOTDEV="$2"; shift 2;;
    --boot-partition) BOOTPART="$2"; shift 2;;
    --kernel-addr) KADDR="$2"; shift 2;;
    --fdt-addr) FADDR="$2"; shift 2;;
    --fdt-file) FDTFILE="$2"; shift 2;;
    --kernel-image) KIMG="$2"; shift 2;;
    --debian-snapshot) SNAP="$2"; shift 2;;
    --runtime-suite) SUITE="$2"; shift 2;;
    --runtime-mirror) MIRROR="$2"; shift 2;;
    --password-hash) PHASH="$2"; shift 2;;
    --authorized-keys) AUTHKEYS="$2"; shift 2;;
    --mac-address) MACADDR="$2"; shift 2;;
    --fpga-rbf) RBFFILE="$2"; shift 2;;
    --fpga-rbf-file) FPGARBFFILE="$2"; shift 2;;
    --fpga-load-addr) FPGALOADADDR="$2"; shift 2;;
    --enable-fpga-bridges) ENABLEBRIDGES=1; shift 1;;
    --no-enable-fpga-bridges) ENABLEBRIDGES=0; shift 1;;
    *) echo "unknown arg: $1" >&2; usage; exit 2;;
  esac
done

for req in TREE MODS BOOTFILES KREL HOSTNAME_ ROOTDEV BOOTPART \
           KADDR FADDR FDTFILE SNAP SUITE MIRROR; do
  [ -n "${!req}" ] || { echo "missing --$(echo "$req" | tr _ - | tr A-Z a-z)" >&2; exit 2; }
done

echo "==> customizing rootfs tree: $TREE (kernel $KREL)"
test -d "$TREE/etc" || { echo "rootfs tree looks wrong" >&2; exit 1; }
# Keep both network access and the configured serial recovery path usable.
test -x "$TREE/usr/sbin/sshd" || {
  echo "ERROR: /usr/sbin/sshd is missing; add Debian package 'openssh-server'" >&2
  exit 1
}
test -f "$TREE/etc/pam.d/sshd" || {
  echo "ERROR: /etc/pam.d/sshd is missing; add Debian package 'openssh-server'" >&2
  exit 1
}
if [ -n "$CONSOLE" ]; then
  test -x "$TREE/usr/bin/login" && test -f "$TREE/etc/pam.d/login" || {
    echo "ERROR: serial login requires Debian's login package and PAM configuration" >&2
    exit 1
  }
  test -f "$TREE/usr/lib/systemd/system/serial-getty@.service" || {
    echo "ERROR: systemd serial-getty service is missing" >&2
    exit 1
  }
  test -x "$TREE/usr/lib/systemd/system-generators/systemd-getty-generator" || {
    echo "ERROR: systemd getty generator is missing" >&2
    exit 1
  }
fi
test -x "$TREE/usr/bin/apt" || {
  echo "ERROR: /usr/bin/apt is missing; add Debian package 'apt'" >&2
  exit 1
}
test -f "$TREE/usr/lib/systemd/system/systemd-resolved.service" || {
  echo "ERROR: systemd-resolved.service is missing; add Debian package 'systemd-resolved'" >&2
  exit 1
}
test -x "$TREE/usr/bin/resolvectl" || {
  echo "ERROR: /usr/bin/resolvectl is missing; add Debian package 'systemd-resolved'" >&2
  exit 1
}
test -s "$TREE/etc/ssl/certs/ca-certificates.crt" || {
  echo "ERROR: CA certificate bundle is missing; add Debian package 'ca-certificates'" >&2
  exit 1
}
test -x "$TREE/usr/bin/growpart" || {
  echo "ERROR: /usr/bin/growpart is missing; add Debian package 'cloud-guest-utils'" >&2
  exit 1
}
test -x "$TREE/usr/sbin/resize2fs" || {
  echo "ERROR: /usr/sbin/resize2fs is missing; add Debian package 'e2fsprogs'" >&2
  exit 1
}

# --- kernel modules (staged by the kernel-modules edge) ----------------------
mkdir -p "$TREE/lib/modules"
rm -rf "$TREE/lib/modules/$KREL"
cp -a "$MODS/lib/modules/$KREL" "$TREE/lib/modules/$KREL"
depmod -b "$TREE" "$KREL"

# --- base system identity -----------------------------------------------------
echo "$HOSTNAME_" > "$TREE/etc/hostname"
cat > "$TREE/etc/hosts" <<EOF
127.0.0.1       localhost
127.0.1.1       $HOSTNAME_
::1             localhost ip6-localhost ip6-loopback
ff02::1         ip6-allrouters
EOF

# --- fstab: p2 FAT mounted at /boot, p3 ext4 as root ---------------------------
cat > "$TREE/etc/fstab" <<EOF
# ingrid DE10-Nano SD layout (see docs/06)
/dev/mmcblk0p2  /boot   vfat    defaults,nofail 0 2
EOF

# --- grow the root partition and ext4 filesystem to the physical card size --
# The image is kept small for flashing. On the first boot from a larger card,
# growpart extends p3 to the card's end and resize2fs grows the mounted root.
mkdir -p "$TREE/usr/local/sbin" "$TREE/etc/systemd/system/multi-user.target.wants"
cat > "$TREE/usr/local/sbin/ingrid-grow-rootfs" <<'EOF'
#!/bin/sh
set -eu
/usr/bin/growpart /dev/mmcblk0 3
/usr/sbin/resize2fs /dev/mmcblk0p3
mkdir -p /var/lib/ingrid
touch /var/lib/ingrid/rootfs-grown
EOF
chmod 0755 "$TREE/usr/local/sbin/ingrid-grow-rootfs"
cat > "$TREE/etc/systemd/system/ingrid-grow-rootfs.service" <<'EOF'
[Unit]
Description=Expand Ingrid root filesystem to the SD card capacity
After=local-fs.target
ConditionPathExists=/dev/mmcblk0p3
ConditionPathExists=!/var/lib/ingrid/rootfs-grown

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/ingrid-grow-rootfs
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
ln -sfn ../ingrid-grow-rootfs.service \
  "$TREE/etc/systemd/system/multi-user.target.wants/ingrid-grow-rootfs.service"

# --- apt sources for the TARGET: moving suite (the BUILD pinned the snapshot;
#     record the pin in a comment so the provenance stays visible) -------------
cat > "$TREE/etc/apt/sources.list" <<EOF
# built from snapshot: $SNAP (pinned build input; see build/image/image-info.txt)
deb $MIRROR $SUITE main contrib non-free-firmware
deb $MIRROR $SUITE-updates main contrib non-free-firmware
deb http://security.debian.org/debian-security $SUITE-security main contrib non-free-firmware
EOF

# --- networking: systemd-networkd + resolved, DHCP on eth0 --------------------
mkdir -p "$TREE/etc/systemd/network" \
         "$TREE/etc/systemd/system/multi-user.target.wants" \
         "$TREE/etc/systemd/system/systemd-resolved.service.wants"
cat > "$TREE/etc/systemd/network/10-eth.network" <<'EOF'
[Match]
Name=eth0

[Network]
DHCP=yes

[DHCP]
RouteMetric=100
EOF
if [ -n "$MACADDR" ]; then
  cat > "$TREE/etc/systemd/network/10-ingrid-eth0.link" <<EOF
[Match]
Path=platform-ff702000.ethernet

[Link]
MACAddress=$MACADDR
EOF
fi
ln -sf /usr/lib/systemd/system/systemd-networkd.service \
  "$TREE/etc/systemd/system/multi-user.target.wants/systemd-networkd.service"
ln -sf /usr/lib/systemd/system/systemd-networkd.socket \
  "$TREE/etc/systemd/system/multi-user.target.wants/systemd-networkd.socket"
ln -sf /usr/lib/systemd/system/systemd-resolved.service \
  "$TREE/etc/systemd/system/multi-user.target.wants/systemd-resolved.service"
mkdir -p "$TREE/run/systemd/resolve" 2>/dev/null || true
rm -f "$TREE/etc/resolv.conf"
ln -s /run/systemd/resolve/stub-resolv.conf "$TREE/etc/resolv.conf"

# --- sshd policy + credentials (explicit; never a shared default) --------------
if [ -n "$PHASH" ]; then
  PERMIT=prohibit-password
  if [ ! -f "$TREE/root/.ssh/authorized_keys" ]; then PERMIT=yes; fi
  # A hash plus no key means password SSH login is intentional; with a key we
  # prefer prohibit-password so root SSH uses authorized keys.
  if [ -n "$AUTHKEYS" ]; then PERMIT=prohibit-password; fi
  mkdir -p "$TREE/etc/ssh/sshd_config.d"
  {
    echo "# managed by ingrid build (docs/06); override on the target if needed"
    echo "PermitRootLogin $PERMIT"
    echo "PasswordAuthentication yes"
  } > "$TREE/etc/ssh/sshd_config.d/50-ingrid.conf"
  # root password: set the hash in /etc/shadow (create it if the passwd
  # package did not ship one in this variant)
  if [ ! -f "$TREE/etc/shadow" ]; then
    cp "$TREE/etc/passwd" "$TREE/etc/shadow"
    awk -F: 'BEGIN{OFS=FS=":"} {$2="!"; print}' "$TREE/etc/passwd" > "$TREE/etc/shadow"
  fi
  sed -i "s#^root:[^:]*:#root:${PHASH//:/\\:}:#" "$TREE/etc/shadow"
  chmod 0640 "$TREE/etc/shadow"
  chown 0:42 "$TREE/etc/shadow" 2>/dev/null || chown 0:root "$TREE/etc/shadow"
else
  # keys only: root password stays locked; SSH uses authorized keys.
  mkdir -p "$TREE/etc/ssh/sshd_config.d"
  {
    echo "# managed by ingrid build (docs/06)"
    echo "PermitRootLogin prohibit-password"
    echo "PasswordAuthentication no"
  } > "$TREE/etc/ssh/sshd_config.d/50-ingrid.conf"
fi
if [ -n "$AUTHKEYS" ]; then
  mkdir -p "$TREE/root/.ssh"
  cp "$AUTHKEYS" "$TREE/root/.ssh/authorized_keys"
  chmod 700 "$TREE/root/.ssh"
  chmod 600 "$TREE/root/.ssh/authorized_keys"
  chown -R 0:0 "$TREE/root/.ssh"
fi

# --- reproducibility / image hygiene -------------------------------------------
# Rewrite symlink targets that fakechroot baked with the build-tree prefix
# (update-alternatives, systemd .wants links, profile.d, ...). On the board the
# root is /, so any target pointing into the build location must become
# root-relative.
BUILD_PREFIX="/work/build/rootfs/tree"
find "$TREE" -type l | while read -r link; do
  t=$(readlink "$link")
  case "$t" in
    "$BUILD_PREFIX"/*)
      rel=${t#"$BUILD_PREFIX"}
      ln -sfn "$rel" "$link"
      ;;
  esac
done
n_bad=$(find "$TREE" -type l -print0 2>/dev/null | xargs -0 -r -n1 sh -c 'readlink "$1"' _ | grep -c "^$BUILD_PREFIX/" || true)
[ "$n_bad" -eq 0 ] || { echo "ERROR: $n_bad symlinks still carry the build prefix" >&2; exit 1; }

rm -f "$TREE"/var/cache/apt/archives/*.deb
rm -rf "$TREE"/var/lib/apt/lists/*
mkdir -p "$TREE/var/lib/apt/lists/partial"
: > "$TREE/etc/machine-id"
rm -f "$TREE"/var/log/* 2>/dev/null || true
rm -rf "$TREE/tmp"/* 2>/dev/null || true
rm -rf "$TREE"/run/* 2>/dev/null || true

# --- boot artifacts -------------------------------------------------------------
mkdir -p "$BOOTFILES"
BOOTZ="$(find /work/build/linux/arch/arm/boot -maxdepth 1 -name zImage | head -1)"
test -n "$BOOTZ" || { echo "zImage not found under build/linux" >&2; exit 1; }
cp "$BOOTZ" "$BOOTFILES/$KIMG"
DTB="$(find /work/build/linux/arch/arm/boot/dts -name "$FDTFILE" | head -1)"
test -n "$DTB" || { echo "$FDTFILE not found under build/linux" >&2; exit 1; }
cp "$DTB" "$BOOTFILES/$FDTFILE"
if [ -n "$RBFFILE" ]; then
  RBFNAME="${FPGARBFFILE:-soc_system.rbf}"
  cp "$RBFFILE" "$BOOTFILES/$RBFNAME"
fi

if [ -n "$BOOTCMD" ]; then
  BOOTARGS="root=$ROOTDEV rootwait rw"
  if [ -n "$CONSOLE" ]; then BOOTARGS="console=$CONSOLE $BOOTARGS"; fi
  if [ -n "$EXTRA_BOOTARGS" ]; then BOOTARGS="$BOOTARGS $EXTRA_BOOTARGS"; fi
  {
    echo "# generated by ingrid from the typed image configuration -- do not edit"
    echo "setenv kernel_addr_r $KADDR"
    echo "setenv fdt_addr_r $FADDR"
    if [ -n "$FPGARBFFILE" ]; then
      echo "setenv fpga_addr_r $FPGALOADADDR"
    fi
    echo "setenv bootargs \"$BOOTARGS\""
    if [ -n "$FPGARBFFILE" ] && [ "$ENABLEBRIDGES" -eq 1 ]; then
      cat <<EOF
if load mmc $BOOTPART \${fpga_addr_r} $FPGARBFFILE; then
  if fpga load 0 \${fpga_addr_r} \${filesize}; then
    echo "ingrid: FPGA configured from $FPGARBFFILE; enabling LWH2F + F2SDRAM bridges"
    bridge enable 2
  else
    echo "ingrid: WARNING: fpga load failed; skipping bridge enable"
  fi
else
  setexpr.l fpga_stat *0xff706000
  setexpr.l fpga_mode \${fpga_stat} '&' 7
  setexpr.l fpga_mon *0xff706850
  setexpr.l fpga_ok \${fpga_mon} '&' 802
  if itest \${fpga_mode} -eq 4 && itest \${fpga_ok} -eq 802; then
    echo "ingrid: FPGA already in User Mode; enabling LWH2F + F2SDRAM bridges"
    bridge enable 2
  else
    echo "ingrid: no $FPGARBFFILE and FPGA not configured; booting without bridges"
  fi
fi
EOF
    elif [ -n "$FPGARBFFILE" ]; then
      cat <<EOF
if load mmc $BOOTPART \${fpga_addr_r} $FPGARBFFILE; then
  fpga load 0 \${fpga_addr_r} \${filesize}
fi
EOF
    elif [ "$ENABLEBRIDGES" -eq 1 ]; then
      cat <<EOF
setexpr.l fpga_stat *0xff706000
setexpr.l fpga_mode \${fpga_stat} '&' 7
setexpr.l fpga_mon *0xff706850
setexpr.l fpga_ok \${fpga_mon} '&' 802
if itest \${fpga_mode} -eq 4 && itest \${fpga_ok} -eq 802; then
  echo "ingrid: FPGA already in User Mode; enabling LWH2F + F2SDRAM bridges"
  bridge enable 2
fi
EOF
    fi
    cat <<EOF
load mmc $BOOTPART \${kernel_addr_r} $KIMG
load mmc $BOOTPART \${fdt_addr_r} $FDTFILE
bootz \${kernel_addr_r} - \${fdt_addr_r}
EOF
  } > "$BOOTCMD"
fi

echo "==> rootfs customization complete"
