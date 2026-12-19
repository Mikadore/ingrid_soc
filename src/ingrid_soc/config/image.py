"""Source-built SD-card image configuration (DE10-Nano, Debian 13 armhf).

Every value here is either pinned by an upstream artifact (verified during
the image-build implementation; see docs/06) or is a documented build
policy.  Credentials are NOT part of the committed configuration: they come
from the machine-local ``ingrid.local.toml`` at build time and the build
refuses to produce an image without them.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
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
    """MBR layout grounded in the Cyclone V SoC BootROM requirements.

    The BootROM scans the MBR partition table for exactly one partition of
    type 0xa2 (verified against Intel SoC EDS 20.1 alt-boot-disk-util,
    host_tools/altera/diskutils) and reads the SPL+U-Boot image
    (u-boot-with-spl.sfp) from the very start of that partition.  The
    minimum size of the A2 partition is 256 KiB (4 x 64 KiB SPL copies);
    4 MiB leaves headroom.  U-Boot v2026.07 stores its environment at card
    byte offset 0x4400 (CONFIG_ENV_OFFSET of socfpga_de10_nano_defconfig),
    inside the MBR gap, so partition 1 must not start before sector 2048.
    """

    label: str = "dos"  # MBR (the BootROM parses an MBR, not GPT)
    image_size_mib: int = 4096
    partitions: tuple[PartitionSpec, ...] = (
        PartitionSpec(
            1, PartitionType.A2, 4, "raw",
            "raw SPL+U-Boot boot image for the SoC BootROM (u-boot-with-spl.sfp)",
        ),
        PartitionSpec(
            2, PartitionType.FAT32_LBA, 128, "vfat",
            "boot files: zImage, DTB, boot.scr (U-Boot distro scan order: after p1)",
        ),
        PartitionSpec(
            3, PartitionType.LINUX, 0, "ext4",  # 0 = remainder of the image
            "Debian rootfs",
        ),
    )
    uboot_env_offset: int = 0x4400  # card byte offset (MBR gap; keep free)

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
    """Pinned Debian snapshot (verified: snapshot.debian.org run with
    dists/trixie/Release -> Debian 13.8, armhf in Architectures)."""

    codename: str = "trixie"
    release_version: str = "13.8"
    snapshot_timestamp: str = "20261218T204649Z"
    components: tuple[str, ...] = ("main", "contrib", "non-free-firmware")
    #: what the target's apt points at after boot (moving; the *build* is
    #: pinned to the snapshot above)
    runtime_suite: str = "trixie"
    runtime_mirror: str = "https://deb.debian.org/debian"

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

    essential: bool = True
    packages: tuple[str, ...] = (
        # PID 1 + boot chain (the board boots straight into the rootfs)
        "systemd-sysv",
        # Debian 13 no longer includes login in its Essential package closure.
        # systemd's agetty starts the prompt, then execs /usr/bin/login.
        "login",
        # headless access: SSH + serial console
        "openssh-server",
        # package management on the running board; the image build itself is
        # pinned separately to the Debian snapshot below.
        "apt",
        # Debian 13 splits this resolver out of the systemd Essential closure.
        # networkd supplies DHCP DNS to resolved, which serves /etc/resolv.conf.
        "systemd-resolved",
        # Runtime APT sources use HTTPS; install Debian's trust store explicitly.
        "ca-certificates",
        # networking
        "iproute2",
        "iputils-ping",
        # boot maintenance
        "kmod",  # modprobe/depmod on the target
        "e2fsprogs",  # fsck for the ext4 rootfs
        # grow p3 to the actual SD-card size on first boot; resize2fs then
        # makes the newly available ext4 capacity usable.
        "cloud-guest-utils",
        # FPGA bring-up tools (devmem/hexdump via busybox, I2C, DT overlays)
        "busybox",
        "i2c-tools",
        "device-tree-compiler",
        "u-boot-tools",  # mkimage on the target for overlay/script work
        # usability
        "less",
    )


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
    """Boot flow (kernel command line + U-Boot boot script values)."""

    hostname: str = "ingrid-de10"
    console: str = "ttyS0,115200"  # DE10-Nano HPS UART0 (micro-USB)
    root_device: str = "/dev/mmcblk0p3"
    boot_partition: str = "0:2"  # mmc 0, MBR partition 2 (FAT)
    kernel_addr: str = "0x01000000"  # zImage must load in RAM's first 128 MiB for AUTO_ZRELADDR
    fdt_addr: str = "0x18000000"
    kernel_image: str = "zImage"
    fdt_file: str = "socfpga_cyclone5_de10nano.dtb"  # kernel-built DTB name
    boot_script: str = "boot.scr"
    extra_bootargs: str = ""


@dataclass(frozen=True)
class ImageConfig:
    """Everything the source-built SD image is built from."""

    layout: ImageLayout = field(default_factory=ImageLayout)

    layout: ImageLayout = field(default_factory=ImageLayout)
    debian: DebianPin = field(default_factory=DebianPin)
    packages: PackageList = field(default_factory=PackageList)
    boot: BootConfig = field(default_factory=BootConfig)
    #: optional: include the Quartus smoke design's .rbf as soc_system.rbf
    #: (boot-time FPGA load is NOT wired into U-Boot v2026.07's defconfig
    #: (no CONFIG_FPGA), so the file is shipped for Linux-side bring-up only)
    include_fpga_rbf: bool = False
    #: credentials resolved from the machine-local override at build time
    credentials: ImageCredentials = field(default_factory=ImageCredentials)
    #: the pinned toolchain container providing the whole image toolchain
    container_name: str = "ingrid-image"
    containerfile: PurePosixPath = PurePosixPath("toolchain/Containerfile.image")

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
