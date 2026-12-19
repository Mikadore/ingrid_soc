#!/usr/bin/env bash
# toolchain/install-jtag-udev.sh -- install the Altera USB-Blaster udev rule.
#
# MUST RUN AS ROOT (or with sudo):
#   sudo toolchain/install-jtag-udev.sh
#
# After this, Quartus Programmer / jtagconfig will see the DE10-Nano's
# onboard USB-Blaster II (09fb:6810) as your user, no root needed.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "error: run with sudo: sudo $0" >&2
  exit 1
fi

install -m 644 "$HERE/60-altera-usb-blaster.rules" /etc/udev/rules.d/60-altera-usb-blaster.rules
udevadm control --reload-rules
# Re-apply permissions to already-plugged Altera devices without a replug
udevadm trigger --subsystem-match=usb --attr-match=idVendor=09fb
sleep 1

echo "installed /etc/udev/rules.d/60-altera-usb-blaster.rules"
echo "If the board was plugged in before this, unplug/replug it once,"
echo "then verify with:  jtagconfig"
