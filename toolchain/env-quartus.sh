#!/usr/bin/env bash
# toolchain/env-quartus.sh -- source this to get the vendor toolchain on PATH.
#
#   source toolchain/env-quartus.sh
#
# Exports QUARTUS_ROOTDIR, QUESTA_HOME, PATH, and the license vars.
#
# Questa 2025.2 licensing: the SALT client reads SALT_LICENSE_SERVER (a file
# path for our node-locked uncounted license; NO license server needed).
# LM_LICENSE_FILE / MGLS_LICENSE_FILE are exported too but Questa 2025.x
# ignores them.
#
# Questa Starter license is node-locked (NIC) and expires annually -- renew
# before 2027-11-29 (see docs/03-manual-actions.md §1b). Reissue on the portal
# if you change machines: only the INCREMENT-line HOSTID counts.

export ALTERA_HOME=/var/home/mikadore/altera_lite/25.1std
export QUARTUS_ROOTDIR="$ALTERA_HOME/quartus"
export QUESTA_HOME="$ALTERA_HOME/questa_fse"

export PATH="$QUARTUS_ROOTDIR/bin:$QUESTA_HOME/bin:$PATH"

_LICENSE="$ALTERA_HOME/license.dat"
if [ -f "$_LICENSE" ]; then
    export SALT_LICENSE_SERVER="$_LICENSE"
    export MGLS_LICENSE_FILE="$_LICENSE"
    export LM_LICENSE_FILE="$_LICENSE"
else
    echo "WARNING: no Questa license at $_LICENSE" \
         "-- run toolchain/setup-license.sh <downloaded-license.dat>" >&2
fi
unset _LICENSE
