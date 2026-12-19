"""Pinned source checkouts.

Source fetching is a separate, explicit command (``ingrid sources fetch``)
and never happens implicitly.  Sources are pinned by *resolved commit* (not
by a tag that could keep moving): the commit values below were verified
against the upstream repositories during the image-build implementation
(docs/06).  Branch references are refused by design.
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


def _commit(value: str) -> PinnedRef:
    return PinnedRef(RefKind.COMMIT, value)


@dataclass(frozen=True)
class SourceCheckout:
    """One pinned source tree.

    ``dest`` is repo-relative under ``build/src/`` (disposable, git-ignored).
    ``tag`` documents the upstream tag the commit was verified against (the
    commit is the actual pin).  ``mirror_env`` names an environment variable
    that may point at an existing local clone used purely for object reuse
    (``ingrid sources fetch`` adds a worktree/clone from it and never touches
    that mirror's checked-out branch).
    """

    name: str
    repo: str
    ref: PinnedRef
    dest: PurePosixPath  # repo-relative
    description: str
    tag: str | None = None
    mirror_env: str | None = None
    shallow: bool = True

    @property
    def is_resolved(self) -> bool:
        return self.repo is not None and self.ref is not None

    @property
    def dest_path(self) -> str:
        return str(self.dest)


#: U-Boot: upstream v2026.07 tag, verified against the tag object:
#: commit ece349ade2973e220f524ce59e59711cc919263f ("v2026.07", shallow tag
#: clone).  DE10-Nano support verified in-tree: configs/socfpga_de10_nano_defconfig,
#: board/terasic/de10-nano/qts/*, arch/arm/dts/socfpga_cyclone5_de10_nano.dts.
UBOOT = SourceCheckout(
    name="uboot",
    repo="https://github.com/u-boot/u-boot.git",
    ref=_commit("ece349ade2973e220f524ce59e59711cc919263f"),
    tag="v2026.07",
    dest=PurePosixPath("build/src/u-boot"),
    description="U-Boot + SPL for the DE10-Nano HPS (socfpga_de10_nano_defconfig)",
)

#: Linux: mainline stable v6.18.68 -- the current LTS point release on
#: kernel.org at the time of pinning; verified via the stable repository
#: (fetched into the local mirror as tag v6.18.68).  The commit is the pin.
LINUX = SourceCheckout(
    name="linux",
    repo="https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git",
    ref=_commit("a3c82e3f4eda6662daba4bc5b67b4078cc76aa60"),
    tag="v6.18.68",
    dest=PurePosixPath("build/src/linux"),
    description="Linux 6.18 LTS with mainline Cyclone V SoC support (socfpga_defconfig)",
    mirror_env="INGRID_LINUX_MIRROR",
    shallow=False,  # worktree from the local mirror carries full history
)

ALL_SOURCES: tuple[SourceCheckout, ...] = (UBOOT, LINUX)
