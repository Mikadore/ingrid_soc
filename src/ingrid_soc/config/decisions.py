"""Explicitly unresolved decisions -- and their resolutions.

The build system must not silently invent memory maps, IRQ assignments,
kernel branches, rootfs distributions or boot policy.  Every choice that
repository docs left open is recorded here with its documented candidates,
a recommendation, and the targets it blocks.  Once a choice is actually
made and implemented, it gets a ``resolution`` entry (what was chosen, the
verified evidence) -- open decisions block their targets, resolved ones do
not.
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
    SD_IMAGE_DECISIONS = "sd-image-first-config"


@dataclass(frozen=True)
class Decision:
    id: DecisionId
    title: str
    detail: str
    candidates: tuple[str, ...]
    recommendation: str
    blocks: tuple[TargetId, ...]
    docs: str
    resolution: str | None = None  # None = still open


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
        title="Linux kernel source and reference were not pinned",
        detail=(
            "docs/05 documented that any modern kernel works (FPGA manager/"
            "bridge drivers for Cyclone V have been mainline for years, 5.15+)."
        ),
        candidates=(
            "mainline Linux (socfpga_defconfig + the FPGA-manager/configfs "
            "options from docs/05)",
            "altera-opensource/linux-socfpga branch",
        ),
        recommendation="Pin a mainline stable release (LTS).",
        blocks=(),
        docs="docs/05-hps-linux-notes.md; docs/06",
        resolution=(
            "RESOLVED: Linux 6.18.68 (mainline stable LTS, commit "
            "a3c82e3f4eda6662daba4bc5b67b4078cc76aa60, verified against "
            "kernel.org stable tag v6.18.68; current LTS point release as of "
            "2026-12-14).  Built from source with socfpga_defconfig + fragment "
            "in docs/06; local mirror reuse via INGRID_LINUX_MIRROR/ingrid.local.toml."
        ),
    ),
    Decision(
        id=DecisionId.ARM_CROSS_TOOLCHAIN,
        title="ARM cross toolchain for U-Boot/Linux was not chosen",
        detail=(
            "Arm DS and Linaro GCC are optional by project decision and are not "
            "required by this flow.  `zig cc` was evaluated (see docs/06 for "
            "the result)."
        ),
        candidates=(
            "distro cross package (Debian gcc-arm-linux-gnueabihf in the "
            "pinned toolchain container)",
            "arm-none-eabi bare-metal toolchain",
            "`zig cc` (vendored Zig 0.17.1)",
        ),
        recommendation="distro cross GCC; keep zig cc validated for self-containment.",
        blocks=(),
        docs="docs/06-build-system.md",
        resolution=(
            "RESOLVED: Debian gcc-arm-linux-gnueabihf 14.2.0 from the pinned "
            "toolchain container (ingrid-image, digest-pinned debian:trixie), "
            "declared through the typed toolchain system.  zig cc evaluation "
            "and results are documented in docs/06."
        ),
    ),
    Decision(
        id=DecisionId.ROOTFS_DISTRIBUTION,
        title="Root filesystem distribution/method was not chosen",
        detail="docs/05 listed the zangman guide images or a minimal custom rootfs.",
        candidates=(
            "Debian armhf rootfs (pinned snapshot)",
            "Arch Linux ARM rootfs",
            "minimal custom rootfs (busybox/musl + the Zig tooling)",
        ),
        recommendation="Debian armhf per the guide for the first image.",
        blocks=(),
        docs="docs/05-hps-linux-notes.md; docs/06",
        resolution=(
            "RESOLVED: Debian 13 'trixie' (13.8 stable) armhf, bootstrapped from "
            "the pinned snapshot.debian.org run 20261218T204649Z with an "
            "explicit minimal headless package list (see config/image.py)."
        ),
    ),
    Decision(
        id=DecisionId.ROOTFS_FILL_METHOD,
        title="How the ext4 root partition gets populated was not chosen",
        detail=(
            "The FAT boot partition is populated unprivileged with mtools; the "
            "ext4 population method needed an explicit choice."
        ),
        candidates=(
            "mkfs.ext4 -d from a container-root file tree (no loop mount)",
            "privileged loop-mount + rsync",
            "libguestfs / genext2fs",
        ),
        recommendation="mkfs.ext4 -d from the container-native tree.",
        blocks=(),
        docs="docs/06-build-system.md",
        resolution=(
            "RESOLVED: mkfs.ext4 -d populates the root partition from the "
            "container-native rootfs tree (real uid 0 inside the ingrid-image "
            "container), so numeric ownership, setuid modes, symlinks and "
            "device nodes are preserved without any loop mount and without "
            "host privileges.  The image is validated read-only with "
            "e2fsck -fn and debugfs."
        ),
    ),
    Decision(
        id=DecisionId.SD_IMAGE_DECISIONS,
        title="First image configuration was not chosen",
        detail=(
            "Which U-Boot/Linux/source layout and access policy the first "
            "source-built image uses."
        ),
        candidates=(
            "upstream U-Boot v2026.07 + mainline stable kernel + pinned Debian snapshot",
            "vendor 20.1 EDS tree + factory-image reuse (rejected: mutable, legacy)",
        ),
        recommendation="Upstream sources, pinned commits, explicit access policy.",
        blocks=(),
        docs="docs/06-build-system.md",
        resolution=(
            "RESOLVED: upstream U-Boot v2026.07 (commit ece349ade2973e220f...), "
            "Linux 6.18.68, Debian 13.8 armhf snapshot 20261218T204649Z; MBR "
            "layout with one 0xa2 partition (4 MiB) + 128 MiB FAT + ext4 "
            "remainder of a 4 GiB image; explicit credentials from the "
            "machine-local override (no shared default password)."
        ),
    ),
)


def decision_for(decision_id: DecisionId) -> Decision:
    for d in ALL_DECISIONS:
        if d.id is decision_id:
            return d
    raise KeyError(decision_id)


def open_decisions() -> tuple[Decision, ...]:
    return tuple(d for d in ALL_DECISIONS if d.resolution is None)


def resolved_decisions() -> tuple[Decision, ...]:
    return tuple(d for d in ALL_DECISIONS if d.resolution is not None)
