"""Source-built SD-card image schema (DE10-Nano, Debian armhf).

pybuild provides the typed schema and the build-output conventions; the
project's actual values -- the pinned Debian snapshot, the package list,
the MBR layout and boot flow -- are declared in the root ``build.py``.
Credentials are NOT part of the committed configuration anywhere: they come
from the machine-local ``ingrid.local.toml`` at build time and the build
refuses to produce an image without them.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import PurePosixPath


class PartitionType(enum.StrEnum):
    """MBR partition types used by the image layout."""

    A2 = "a2"  # 0xa2: Altera SoC BootROM boot-image partition (raw, one only)
    FAT32_LBA = "0c"  # FAT32 LBA: boot files (zImage, DTB, boot.scr)
    LINUX = "83"  # ext4 rootfs


@dataclass(frozen=True)
class PartitionSpec:
    index: int  # 1-based MBR partition number
    type: PartitionType
    size_mib: int
    fs: str  # filesystem to create ("raw" | "vfat" | "ext4")
    description: str


@dataclass(frozen=True)
class ImageLayout:
    """MBR layout schema, grounded in the Cyclone V SoC BootROM requirements.

    The BootROM scans the MBR partition table for exactly one partition of
    type 0xa2 (verified against Intel SoC EDS 20.1 alt-boot-disk-util,
    host_tools/altera/diskutils) and reads the SPL+U-Boot image
    (u-boot-with-spl.sfp) from the very start of that partition.  The
    minimum size of the A2 partition is 256 KiB (4 x 64 KiB SPL copies).
    U-Boot v2026.07 stores its environment at card byte offset
    ``uboot_env_offset`` (CONFIG_ENV_OFFSET of socfpga_de10_nano_defconfig),
    inside the MBR gap, so partition 1 must not start before sector 2048.
    """

    label: str  # "dos": the BootROM parses an MBR, not GPT
    image_size_mib: int
    partitions: tuple[PartitionSpec, ...]
    uboot_env_offset: int  # card byte offset (MBR gap; keep free)

    def sector_of(self, partition_index: int) -> int:
        """Start sector (512-byte) of a partition, 1 MiB aligned."""
        sector = 2048
        for p in self.partitions:
            if p.index == partition_index:
                return sector
            sector += p.size_mib * 2048  # 1 MiB = 2048 sectors
        raise KeyError(partition_index)

    def size_mib_of(self, partition_index: int) -> int:
        for p in self.partitions:
            if p.index == partition_index:
                return p.size_mib if p.size_mib > 0 else self._last_size()
        raise KeyError(partition_index)

    def _last_size(self) -> int:
        first_two = sum(p.size_mib for p in self.partitions if p.size_mib > 0)
        return self.image_size_mib - first_two


@dataclass(frozen=True)
class DebianPin:
    """Pinned Debian snapshot schema (values are the project description)."""

    codename: str
    release_version: str
    snapshot_timestamp: str
    components: tuple[str, ...]
    #: what the target's apt points at after boot (moving; the *build* is
    #: pinned to the snapshot above)
    runtime_suite: str
    runtime_mirror: str

    @property
    def snapshot_url(self) -> str:
        return f"https://snapshot.debian.org/archive/debian/{self.snapshot_timestamp}"


@dataclass(frozen=True)
class PackageList:
    """Explicit, minimal headless Debian selection (no desktop, no X).

    ``essential: True`` adds the Essential:yes closure via apt's ``?essential``
    term.  Everything else is named explicitly so the image content is
    auditable from the configuration alone.
    """

    essential: bool
    packages: tuple[str, ...]


class CredentialMode(enum.StrEnum):
    PASSWORD_HASH = "password-hash"
    AUTHORIZED_KEYS = "authorized-keys"
    BOTH = "both"


@dataclass(frozen=True)
class ImageCredentials:
    """Explicit first-boot access configuration.

    Never a shared default: the build refuses to produce an image unless the
    machine-local override file (ingrid.local.toml, git-ignored) provides a
    root password hash and/or an authorized_keys file.  Values are consumed
    at build time and are not stored in the committed configuration.
    """

    root_password_hash: str | None = None  # crypt(3)/yescrypt "$..." hash
    root_authorized_keys: PurePosixPath | None = None  # repo-local .pub path

    @property
    def mode(self) -> CredentialMode | None:
        if self.root_password_hash and self.root_authorized_keys:
            return CredentialMode.BOTH
        if self.root_password_hash:
            return CredentialMode.PASSWORD_HASH
        if self.root_authorized_keys:
            return CredentialMode.AUTHORIZED_KEYS
        return None

    @property
    def ssh_permit_root_login(self) -> str:
        if self.root_authorized_keys:
            return "prohibit-password"
        return "yes"


@dataclass(frozen=True)
class BootConfig:
    """Boot flow schema (kernel command line + U-Boot boot script values)."""

    hostname: str
    console: str | None
    root_device: str
    boot_partition: str
    kernel_addr: str
    fdt_addr: str
    kernel_image: str
    fdt_file: str
    boot_script: str
    extra_bootargs: str = ""
    #: optional compressed Cyclone V .rbf on the FAT boot partition loaded by
    #: U-Boot before `bridge enable` (MSEL=0x0A requires bitstream compression).
    fpga_rbf_file: str | None = "soc_system.rbf"
    #: RAM staging address for `load` + `fpga load` (must stay clear of
    #: zImage at kernel_addr, boot.scr at 0x02100000, fdt_addr, and the
    #: 0x3000_0000..0x33ff_ffff Ingrid DDR carveout).
    fpga_load_addr: str = "0x02200000"
    #: run U-Boot `bridge enable 2` (BIT(1) = LWHPS2FPGA only -> brgmodrst=0x5,
    #: l3remap=0x11, matching DT fpga_bridge0+fpga_bridge3 and ingrid-hps checks,
    #: while unconditionally writing fpgaport_rst from sysmgr.handoff3 and
    #: safely executing applycfg from I-cache) once the FPGA is in User Mode.
    enable_fpga_bridges: bool = True

    def render_bootargs(self) -> str:
        parts: list[str] = []
        if self.console:
            parts.append(f"console={self.console}")
        parts.append(f"root={self.root_device} rootwait rw")
        if self.extra_bootargs:
            parts.append(self.extra_bootargs)
        return " ".join(parts)

    def render_boot_cmd(self) -> str:
        """Render the U-Boot boot script source (`boot.cmd`)."""
        lines = [
            "# generated by ingrid from the typed image configuration -- do not edit",
            f"setenv kernel_addr_r {self.kernel_addr}",
            f"setenv fdt_addr_r {self.fdt_addr}",
        ]
        if self.fpga_rbf_file:
            lines.append(f"setenv fpga_addr_r {self.fpga_load_addr}")
        lines.append(f'setenv bootargs "{self.render_bootargs()}"')

        if self.fpga_rbf_file and self.enable_fpga_bridges:
            lines.extend([
                f"if load mmc {self.boot_partition} ${{fpga_addr_r}} {self.fpga_rbf_file}; then",
                "  if fpga load 0 ${fpga_addr_r} ${filesize}; then",
                f'    echo "ingrid: FPGA configured from {self.fpga_rbf_file}; enabling LWH2F + F2SDRAM bridges"',
                "    bridge enable 2",
                "  else",
                '    echo "ingrid: WARNING: fpga load failed; skipping bridge enable"',
                "  fi",
                "else",
                "  setexpr.l fpga_stat *0xff706000",
                "  setexpr.l fpga_mode ${fpga_stat} '&' 7",
                "  setexpr.l fpga_mon *0xff706850",
                "  setexpr.l fpga_ok ${fpga_mon} '&' 802",
                "  if itest ${fpga_mode} -eq 4 && itest ${fpga_ok} -eq 802; then",
                '    echo "ingrid: FPGA already in User Mode; enabling LWH2F + F2SDRAM bridges"',
                "    bridge enable 2",
                "  else",
                f'    echo "ingrid: no {self.fpga_rbf_file} and FPGA not configured; booting without bridges"',
                "  fi",
                "fi",
            ])
        elif self.fpga_rbf_file:
            lines.extend([
                f"if load mmc {self.boot_partition} ${{fpga_addr_r}} {self.fpga_rbf_file}; then",
                "  fpga load 0 ${fpga_addr_r} ${filesize}",
                "fi",
            ])
        elif self.enable_fpga_bridges:
            lines.extend([
                "setexpr.l fpga_stat *0xff706000",
                "setexpr.l fpga_mode ${fpga_stat} '&' 7",
                "setexpr.l fpga_mon *0xff706850",
                "setexpr.l fpga_ok ${fpga_mon} '&' 802",
                "if itest ${fpga_mode} -eq 4 && itest ${fpga_ok} -eq 802; then",
                '  echo "ingrid: FPGA already in User Mode; enabling LWH2F + F2SDRAM bridges"',
                "  bridge enable 2",
                "fi",
            ])

        lines.extend([
            f"load mmc {self.boot_partition} ${{kernel_addr_r}} {self.kernel_image}",
            f"load mmc {self.boot_partition} ${{fdt_addr_r}} {self.fdt_file}",
            "bootz ${kernel_addr_r} - ${fdt_addr_r}",
            "",
        ])
        return "\n".join(lines)


@dataclass(frozen=True)
class ImageConfig:
    """Everything the source-built SD image is built from (values: build.py)."""

    layout: ImageLayout
    debian: DebianPin
    packages: PackageList
    boot: BootConfig
    container_name: str
    containerfile: PurePosixPath
    #: optional: include the compressed GHRD .rbf on the FAT boot partition
    #: (U-Boot v2026.07 enables CONFIG_FPGA/CONFIG_CMD_FPGA and `bridge enable`
    #: so boot.scr loads it and applies F2SDRAM staticcfg before Linux boots).
    include_fpga_rbf: bool
    #: optional, machine-local Ethernet MAC override applied by a systemd .link file
    mac_address: str | None = None
    #: credentials resolved from the machine-local override at build time
    credentials: ImageCredentials = ImageCredentials()

    # --- build-output conventions (disposable, git-ignored build/) -------
    @property
    def image_file(self) -> PurePosixPath:
        return PurePosixPath("build/image/ingrid-de10-nano-sd.img")

    @property
    def info_file(self) -> PurePosixPath:
        return PurePosixPath("build/image/image-info.txt")

    @property
    def rootfs_tree(self) -> PurePosixPath:
        return PurePosixPath("build/rootfs/tree")

    @property
    def rootfs_dir_stamp(self) -> PurePosixPath:
        return PurePosixPath("build/rootfs/bootstrap.ok")

    @property
    def rootfs_custom_stamp(self) -> PurePosixPath:
        return PurePosixPath("build/rootfs/customized.ok")

    @property
    def bootfiles_dir(self) -> PurePosixPath:
        return PurePosixPath("build/image/bootfiles")

    @property
    def container_stamp(self) -> PurePosixPath:
        return PurePosixPath("build/image/container.stamp")

    @property
    def boot_cmd_file(self) -> PurePosixPath:
        return PurePosixPath("build/image/boot.cmd")


def main(argv: list[str] | None = None) -> int:
    """Render the typed U-Boot boot script source (`boot.cmd`)."""
    import argparse
    from pathlib import Path
    from pybuild.config.project import find_project_root, load_project

    ap = argparse.ArgumentParser(
        prog="pybuild.config.image",
        description="Render the declarative U-Boot boot.cmd from build.py.",
    )
    ap.add_argument("--root", default=None, help="repo root (default: INGRID_ROOT or CWD)")
    ap.add_argument("--out", required=True, help="destination boot.cmd path")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve() if args.root else find_project_root()
    project = load_project(root)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(project.image.boot.render_boot_cmd())
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry
    import sys

    sys.exit(main())
