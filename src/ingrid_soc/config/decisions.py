"""Explicitly unresolved decisions.

The build system must not silently invent memory maps, IRQ assignments,
kernel branches, rootfs distributions or boot policy.  Every choice that
repository docs leave open is recorded here with its documented
candidates, a recommendation, and the targets it blocks.  ``ingrid
doctor`` and ``ingrid graph`` surface these; the affected build targets
fail early with these exact reasons instead of guessing.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from ingrid_soc.tools.spec import TargetId


class DecisionId(enum.StrEnum):
    QSYS_HPS_REVISION = "qsys-hps-revision-1"
    LINUX_KERNEL_SOURCE = "linux-kernel-source"
    ARM_CROSS_TOOLCHAIN = "arm-cross-toolchain"
    ROOTFS_DISTRIBUTION = "rootfs-distribution"
    ROOTFS_FILL_METHOD = "rootfs-fill-method"


@dataclass(frozen=True)
class Decision:
    id: DecisionId
    title: str
    detail: str
    candidates: tuple[str, ...]
    recommendation: str
    blocks: tuple[TargetId, ...]
    docs: str


ALL_DECISIONS: tuple[Decision, ...] = (
    Decision(
        id=DecisionId.QSYS_HPS_REVISION,
        title="First QSys/HPS platform revision is not settled",
        detail=(
            "platform/hps_minimal.tcl is a documented-but-untested skeleton: the "
            "HPS IP component name for Quartus 25.1 Lite is a placeholder "
            "(the file's 'altera_arria10_hps' must be replaced with the name "
            "25.1 uses, confirmed from the HPS IP wizard), and its "
            "connections/exports are commented out.  No HPS pin assignments, "
            "address map, IRQ assignment or bridge parameterization has been "
            "decided yet."
        ),
        candidates=(
            "settle a minimal revision 1: clock source + Cyclone V HPS with the "
            "FPGA-facing bridges exported, no extra peripherals",
            "confirm the exact HPS IP component/parameter names against the "
            "25.1 Lite wizard or qsys-script",
        ),
        recommendation=(
            "Keep revision 1 minimal (clocks, HPS, lw/f2h bridges) and validate "
            "the Tcl against the 25.1 HPS IP wizard before generating anything."
        ),
        blocks=(TargetId.SOC,),
        docs="platform/hps_minimal.tcl; docs/04; docs/06",
    ),
    Decision(
        id=DecisionId.LINUX_KERNEL_SOURCE,
        title="Linux kernel source and reference are not pinned",
        detail=(
            "docs/05 documents that any modern kernel works (FPGA manager/"
            "bridge drivers for Cyclone V have been mainline for years, 5.15+), "
            "and lists both mainline and altera-opensource/linux-socfpga as "
            "sources, but the project has not settled one.  Required kernel "
            "config options for the FPGA-manager/configfs overlay flow are "
            "already documented in docs/05."
        ),
        candidates=(
            "mainline Linux (socfpga_defconfig + the FPGA-manager/configfs "
            "options from docs/05)",
            "altera-opensource/linux-socfpga branch",
        ),
        recommendation=(
            "Pin a mainline stable release (LTS) -- it carries the Cyclone V "
            "FPGA manager/bridge drivers the runtime reconfiguration flow in "
            "docs/05 depends on, without coupling to a vendor fork."
        ),
        blocks=(TargetId.LINUX, TargetId.SD_IMAGE),
        docs="docs/05-hps-linux-notes.md",
    ),
    Decision(
        id=DecisionId.ARM_CROSS_TOOLCHAIN,
        title="ARM cross toolchain for U-Boot/Linux is not chosen",
        detail=(
            "The documented U-Boot build line uses CROSS_COMPILE=arm-none-eabi- "
            "but the repo does not settle where that compiler comes from.  Arm "
            "DS and Linaro GCC are optional by project decision and must not be "
            "required.  `zig cc` cross-compilation of C has not been validated "
            "yet either."
        ),
        candidates=(
            "distro cross package (e.g. Fedora gcc-arm-linux-gnu providing "
            "arm-linux-gnueabihf-*)",
            "arm-none-eabi bare-metal toolchain",
            "`zig cc` as the cross compiler (Zig 0.17.1 is already vendored; "
            "unvalidated for this purpose)",
            "SoC EDS / Arm DS / Linaro installs (present-host options, but "
            "optional by decision)",
        ),
        recommendation=(
            "Use a distro arm-linux-gnueabihf cross GCC as the low-risk default, "
            "and validate `zig cc` on the side for a self-contained repo "
            "toolchain before making it the default."
        ),
        blocks=(TargetId.LINUX, TargetId.SD_IMAGE),
        docs="docs/05-hps-linux-notes.md; docs/06-build-system.md",
    ),
    Decision(
        id=DecisionId.ROOTFS_DISTRIBUTION,
        title="Root filesystem distribution/method is not chosen",
        detail=(
            "docs/05 documents the zangman guide images (Debian / Arch ARM) or "
            "a minimal custom rootfs with the Zig tooling, but the project has "
            "not picked one for the source-built image."
        ),
        candidates=(
            "Debian armhf rootfs (zangman guide route)",
            "Arch Linux ARM rootfs (zangman guide route)",
            "minimal custom rootfs (busybox/musl + the Zig tooling)",
        ),
        recommendation=(
            "Start from a Debian armhf rootfs per the zangman guide for the "
            "first source-built image, then move to the minimal custom rootfs."
        ),
        blocks=(TargetId.SD_IMAGE,),
        docs="docs/05-hps-linux-notes.md",
    ),
    Decision(
        id=DecisionId.ROOTFS_FILL_METHOD,
        title="How the ext4 root partition gets populated is not chosen",
        detail=(
            "The FAT boot partition can be populated without privileges using "
            "mtools, but populating ext4 without a root loop-mount needs an "
            "explicit choice of tooling."
        ),
        candidates=(
            "privileged loop-mount + rsync/copy (documented as a manual step)",
            "libguestfs / virt-make-fs",
            "genext2fs-style offline builder",
        ),
        recommendation=(
            "Keep the first image assembly explicit: mtools for FAT, and a "
            "documented privileged loop-mount step for ext4 until a no-root "
            "method is validated."
        ),
        blocks=(TargetId.SD_IMAGE,),
        docs="docs/06-build-system.md",
    ),
)


def decision_for(decision_id: DecisionId) -> Decision:
    for d in ALL_DECISIONS:
        if d.id is decision_id:
            return d
    raise KeyError(decision_id)
