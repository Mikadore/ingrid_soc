"""Pinned source checkouts.

Source fetching is a separate, explicit command (``ingrid sources fetch``)
and never happens implicitly.  Only immutable references (tags, commits)
are allowed: a mutable branch reference is rejected, so builds can never
silently track a moving upstream.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import PurePosixPath


class RefKind(enum.StrEnum):
    TAG = "tag"
    COMMIT = "commit"
    # Deliberately no BRANCH: mutable refs are refused by design.


@dataclass(frozen=True)
class PinnedRef:
    kind: RefKind
    value: str

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.kind.value} {self.value}"


@dataclass(frozen=True)
class SourceCheckout:
    """One pinned source tree under ``build/src/`` (disposable, git-ignored)."""

    name: str
    repo: str | None  # None => unresolved pending a documented decision
    ref: PinnedRef | None
    dest: PurePosixPath  # repo-relative
    description: str
    unresolved_reason: str | None = None

    @property
    def is_resolved(self) -> bool:
        return self.repo is not None and self.ref is not None

    @property
    def dest_path(self) -> str:
        return str(self.dest)


#: U-Boot: the documented starting point (docs/04, docs/05): upstream tag
#: v2026.07, DE10-Nano support via socfpga_de10_nano_defconfig.
UBOOT = SourceCheckout(
    name="uboot",
    repo="https://github.com/u-boot/u-boot.git",
    ref=PinnedRef(RefKind.TAG, "v2026.07"),
    dest=PurePosixPath("build/src/u-boot"),
    description="U-Boot + SPL for the DE10-Nano HPS (socfpga_de10_nano_defconfig)",
)

#: Linux kernel: repo/ref intentionally unresolved (docs/05 lists mainline vs
#: linux-socfpga; the project has not settled one) -- see decisions.py.
LINUX = SourceCheckout(
    name="linux",
    repo=None,
    ref=None,
    dest=PurePosixPath("build/src/linux"),
    description="Linux kernel with FPGA-manager/bridge support for Cyclone V",
    unresolved_reason=(
        "kernel source and reference are not settled (decision "
        "'linux-kernel-source', docs/06)"
    ),
)

ALL_SOURCES: tuple[SourceCheckout, ...] = (UBOOT, LINUX)
