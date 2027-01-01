"""Typed tool specifications.

Every external tool the build system can invoke is described by a
:class:`ToolSpec` record: how to find it, how to ask it for its version,
which build targets require it (and whether that requirement is optional),
and the policy that governs where it may come from.  No tool path is ever
hardcoded to a specific machine: discovery is driven by environment
variables, an optional override file, repository-local toolchain
directories, vendor-default ``$HOME`` install locations, and ``PATH``.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Mapping
from dataclasses import dataclass, field


class ToolId(enum.StrEnum):
    """Stable identifiers used by --tool overrides, ingrid.toml and reports."""

    PYTHON = "python"
    UV = "uv"
    NINJA = "ninja"
    GIT = "git"
    GCC = "gcc"
    CXX = "cxx"
    CMAKE = "cmake"
    CONAN = "conan"
    CLANG_TIDY = "clang-tidy"
    CLANG_FORMAT = "clang-format"
    CPPCHECK = "cppcheck"
    PODMAN = "podman"
    CONTAINER_IMAGE = "container-image"
    VERILATOR = "verilator"
    SPIKE = "spike"
    BENDER = "bender"
    SWIM = "swim"
    VSIM = "vsim"
    QUARTUS_SH = "quartus-sh"
    QUARTUS_CPF = "quartus-cpf"
    QUARTUS_PGM = "quartus-pgm"
    QSYS_SCRIPT = "qsys-script"
    QSYS_GENERATE = "qsys-generate"
    RISCV_NONE_ELF_GCC = "riscv-none-elf-gcc"
    QEMU_SYSTEM_RISCV32 = "qemu-system-riscv32"
    ZIG = "zig"
    CARGO = "cargo"
    MKIMAGE = "mkimage"
    DTC = "dtc"
    SGDISK = "sgdisk"
    SFDISK = "sfdisk"
    PARTED = "parted"
    MKFS_VFAT = "mkfs.vfat"
    MKFS_EXT4 = "mkfs.ext4"
    DD = "dd"
    MTOOLS = "mtools"
    FAKEROOT = "fakeroot"
    MMDEBSTRAP = "mmdebstrap"
    ARM_LINUX_GNUEABIHF_GCC = "arm-linux-gnueabihf-gcc"
    ARM_NONE_EABI_GCC = "arm-none-eabi-gcc"
    ARMCLANG = "armclang"
    QEMU_ARM_BINFMT = "qemu-arm-binfmt"
    PROOT = "proot"
    SOC_EDS = "soc-eds"
    SPHINX_BUILD = "sphinx-build"


class TargetId(enum.StrEnum):
    """Build targets of the CLI (``ingrid build <target>``)."""

    SOC = "soc"
    SPADE = "spade"
    FIRMWARE = "firmware"
    HPS = "hps"
    LINUX = "linux"
    SD_IMAGE = "sd-image"
    DOCS = "docs"


class RequirementKind(enum.StrEnum):
    REQUIRED = "required"
    OPTIONAL = "optional"


def _env_name(tool_id: ToolId) -> str:
    """Environment variable overriding this tool's path directly."""
    stem = tool_id.value.upper().replace("-", "_").replace(".", "_")
    return f"INGRID_TOOL_{stem}"


@dataclass(frozen=True)
class ToolSpec:
    """Declarative description of one external tool.

    Attributes:
        exe: executable file name (or ``""`` for directory-shaped records).
        version_args: argv (after the executable) that prints a version.
            ``None`` means "do not probe" (e.g. interactive-risk tools).
        required_by: which build targets need this tool and how strictly.
        root_env: documented env var naming the tool's *install root*
            (e.g. ``QUARTUS_ROOTDIR``); ``root_subdir`` locates ``exe`` below it.
        repo_globs: glob patterns relative to the project root, matched in
            version-sorted order (repository-local toolchains, build outputs).
        home_globs: glob patterns relative to ``$HOME`` matching the vendors'
            default Linux install locations (never a hardcoded absolute path).
        version_via: probe this sibling tool instead (same install tree).
        version_file: for directory-shaped records, read this file for the
            version instead of executing anything.
        is_dir: the record resolves to a directory (informational installs).
        forbid_substrings: resolution policy -- candidates whose path
            contains any of these are skipped and reported.
    """

    id: ToolId
    exe: str
    description: str
    fallback_exes: tuple[str, ...] = ()
    version_args: tuple[str, ...] | None = None
    required_by: Mapping[TargetId, RequirementKind] = field(default_factory=dict)
    root_env: str | None = None
    root_subdir: str = ""
    repo_globs: tuple[str, ...] = ()
    home_globs: tuple[str, ...] = ()
    path_lookup: bool = True
    version_via: ToolId | None = None
    version_file: str | None = None
    is_dir: bool = False
    forbid_substrings: tuple[str, ...] = ()
    missing_hint: str = ""
    #: tool lives inside the ingrid-image container (see Containerfile.image);
    #: resolution probes inside the container instead of the host filesystem
    container_tool: bool = False
    #: tool is resolved by a kernel binfmt_misc handler (host-wide prerequisite)
    binfmt_handler: str | None = None

    @property
    def env_override(self) -> str:
        return _env_name(self.id)

    def requirement(self, target: TargetId) -> RequirementKind | None:
        return self.required_by.get(target)


def _reqs(pairs: tuple[tuple[TargetId, RequirementKind], ...]) -> Mapping[TargetId, RequirementKind]:
    return dict(pairs)


# Requirement abbreviations for readability below.
_R, _O = RequirementKind.REQUIRED, RequirementKind.OPTIONAL
_ALL_TARGETS = (TargetId.SOC, TargetId.SPADE, TargetId.FIRMWARE, TargetId.HPS, TargetId.LINUX, TargetId.SD_IMAGE, TargetId.DOCS)


ALL_TARGETS: tuple[TargetId, ...] = _ALL_TARGETS

#: The canonical tool registry. Order of resolution (first hit wins) is
#: defined in :mod:`pybuild.tools.resolve`.
SPECS: dict[ToolId, ToolSpec] = {
    spec.id: spec
    for spec in (
        # --- core of the build system itself -----------------------------
        ToolSpec(
            id=ToolId.PYTHON,
            exe="",
            description="Python interpreter running ingrid (the uv-managed venv)",
            version_args=(),
            required_by=_reqs(tuple((t, _R) for t in _ALL_TARGETS)),
            path_lookup=False,
            missing_hint="ingrid runs inside the uv project venv: uv sync",
        ),
        ToolSpec(
            id=ToolId.UV,
            exe="uv",
            description="uv -- manages the Python environment and runs the CLI",
            version_args=("--version",),
            required_by=_reqs(tuple((t, _R) for t in _ALL_TARGETS)),
            missing_hint="Install uv (https://docs.astral.sh/uv/).",
        ),
        ToolSpec(
            id=ToolId.NINJA,
            exe="ninja",
            description="Ninja -- executes the generated build graph",
            version_args=("--version",),
            required_by=_reqs(tuple((t, _R) for t in _ALL_TARGETS)),
            missing_hint="dnf install ninja-build (or brew install ninja).",
        ),
        ToolSpec(
            id=ToolId.GIT,
            exe="git",
            description="git -- pinned source checkouts",
            version_args=("--version",),
            required_by=_reqs(((TargetId.LINUX, _R), (TargetId.SD_IMAGE, _R))),
            missing_hint="dnf install git.",
        ),
        ToolSpec(
            id=ToolId.PODMAN,
            exe="podman",
            description="podman -- runs the pinned ingrid-image toolchain container",
            version_args=("--version",),
            required_by=_reqs(((TargetId.LINUX, _R), (TargetId.SD_IMAGE, _R))),
            missing_hint=(
                "Install podman (dnf install podman / brew install podman). "
                "Inside a distrobox the CLI resolves it via distrobox-host-exec."
            ),
        ),
        ToolSpec(
            id=ToolId.CONTAINER_IMAGE,
            exe="localhost/ingrid-image",
            description="ingrid-image container -- pinned toolchain for U-Boot, Linux, rootfs, image",
            version_args=None,
            required_by=_reqs(((TargetId.LINUX, _R), (TargetId.SD_IMAGE, _R))),
            missing_hint=(
                "Build it: uv run ingrid build image-container  "
                "(or podman build -t ingrid-image -f toolchain/Containerfile.image)"
            ),
        ),
        ToolSpec(
            id=ToolId.GCC,
            exe="gcc",
            description="host GCC -- Kbuild host tools (U-Boot/Linux build machinery)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.LINUX, _R), (TargetId.SD_IMAGE, _R))),
        ),
        # --- C++20 simulation & linting toolchain ----------------------------
        ToolSpec(
            id=ToolId.CXX,
            exe="g++",
            fallback_exes=("clang++",),
            description="host C++20 compiler (g++, fallback clang++) -- Verilator HPS simulator",
            version_args=("--version",),
            required_by=_reqs(((TargetId.HPS, _O),)),
            missing_hint="dnf install gcc-c++ (or clang).",
        ),
        ToolSpec(
            id=ToolId.CMAKE,
            exe="cmake",
            description="CMake -- C++20 build system (Ninja generator) for Verilator HPS simulator",
            version_args=("--version",),
            required_by=_reqs(((TargetId.HPS, _O),)),
            missing_hint="dnf install cmake (or brew install cmake).",
        ),
        ToolSpec(
            id=ToolId.CONAN,
            exe="conan",
            description="Conan 2 -- pinned C++ package manager (manages {fmt})",
            version_args=("--version",),
            required_by=_reqs(((TargetId.HPS, _O),)),
            repo_globs=("build/tools/conan/bin/conan", ".venv/bin/conan"),
            missing_hint="Run toolchain/install-conan.sh (pinned Conan 2.36.0).",
        ),
        ToolSpec(
            id=ToolId.CLANG_TIDY,
            exe="clang-tidy",
            description="clang-tidy -- C++20 static analyzer (.clang-tidy)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.HPS, _O),)),
            missing_hint="dnf install clang-tools-extra (or brew install llvm).",
        ),
        ToolSpec(
            id=ToolId.CLANG_FORMAT,
            exe="clang-format",
            description="clang-format -- C++20 format checker (.clang-format)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.HPS, _O),)),
            missing_hint="dnf install clang-tools-extra (or brew install clang-format).",
        ),
        ToolSpec(
            id=ToolId.CPPCHECK,
            exe="cppcheck",
            description="optional: cppcheck -- secondary C++ static analyzer",
            version_args=("--version",),
            required_by=_reqs(((TargetId.HPS, _O),)),
            missing_hint=(
                "Optional secondary C++ linter: dnf install cppcheck "
                "(or brew install cppcheck)."
            ),
        ),
        # --- simulation ----------------------------------------------------
        ToolSpec(
            id=ToolId.BENDER,
            exe="bender",
            description="Bender -- pinned HDL dependencies and source sets",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SOC, _R),)),
            repo_globs=("build/tools/bender/bin/bender",),
            missing_hint="Run toolchain/install-bender.sh (pinned Bender 0.31.0).",
        ),
        ToolSpec(
            id=ToolId.SWIM,
            exe="swim",
            description="Swim -- pinned Spade project compiler and build runner",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SPADE, _R),)),
            repo_globs=("build/tools/swim/bin/swim",),
            missing_hint="Run toolchain/install-swim.sh (pinned Swim 0.21.0).",
        ),
        ToolSpec(
            id=ToolId.VERILATOR,
            exe="verilator",
            description="Verilator -- RTL lint + default cocotb simulator",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SOC, _R),)),
            missing_hint="brew install verilator / dnf install verilator gcc-c++.",
        ),
        ToolSpec(
            id=ToolId.SPIKE,
            exe="spike",
            description=(
                "optional: Spike (riscv-isa-sim) RV64 reference model for the "
                "hps-sim-cosim tandem lockstep addon"
            ),
            # Spike has no --version; --help exits 0 and prints its usage.
            version_args=("--help",),
            required_by=_reqs(((TargetId.HPS, _O),)),
            repo_globs=(
                "toolchain/spike-*/bin/spike",
                "build/tools/spike-*/bin/spike",
            ),
            missing_hint=(
                "Optional co-simulation addon (baseline hps-sim never needs it): "
                "run toolchain/install-spike.sh to build the pinned riscv-isa-sim "
                "commit into toolchain/spike-<pin>."
            ),
        ),
        ToolSpec(
            id=ToolId.VSIM,
            exe="vsim",
            description="Questa (Altera Starter) -- optional cocotb simulator, license-gated",
            version_args=("-version",),
            required_by=_reqs(((TargetId.SOC, _O),)),
            root_env="QUESTA_HOME",
            root_subdir="bin",
            home_globs=("altera_lite/*/questa_fse/bin/vsim", "intelFPGA/*/questa_fse/bin/vsim"),
            missing_hint=(
                "Bundled with Quartus Lite as questa_fse. License: SALT_LICENSE_SERVER "
                "must point at the node-locked .dat (docs/03 §1b)."
            ),
        ),
        # --- Quartus family (share QUARTUS_ROOTDIR) ------------------------
        ToolSpec(
            id=ToolId.QUARTUS_SH,
            exe="quartus_sh",
            description="Quartus Prime Shell -- project creation + compile flow",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SOC, _R),)),
            root_env="QUARTUS_ROOTDIR",
            root_subdir="bin",
            home_globs=("altera_lite/*/quartus/bin/quartus_sh", "intelFPGA/*/quartus/bin/quartus_sh"),
            missing_hint=(
                "Install Quartus Prime Lite 25.1std per docs/03-manual-actions.md "
                "and set QUARTUS_ROOTDIR (or source toolchain/env-quartus.sh)."
            ),
        ),
        ToolSpec(
            id=ToolId.QUARTUS_CPF,
            exe="quartus_cpf",
            description="Quartus conversion -- .sof -> .rbf for the FPGA manager",
            version_args=None,
            required_by=_reqs(((TargetId.SOC, _R),)),
            root_env="QUARTUS_ROOTDIR",
            root_subdir="bin",
            home_globs=("altera_lite/*/quartus/bin/quartus_cpf", "intelFPGA/*/quartus/bin/quartus_cpf"),
            version_via=ToolId.QUARTUS_SH,
            missing_hint="Part of every Quartus install (QUARTUS_ROOTDIR/bin).",
        ),
        ToolSpec(
            id=ToolId.QUARTUS_PGM,
            exe="quartus_pgm",
            description="Quartus programmer -- JTAG flashing (only ever run explicitly)",
            version_args=None,
            required_by=_reqs(((TargetId.SOC, _O),)),
            root_env="QUARTUS_ROOTDIR",
            root_subdir="bin",
            home_globs=("altera_lite/*/quartus/bin/quartus_pgm", "intelFPGA/*/quartus/bin/quartus_pgm"),
            version_via=ToolId.QUARTUS_SH,
            missing_hint="Part of every Quartus install; never invoked implicitly.",
        ),
        ToolSpec(
            id=ToolId.QSYS_SCRIPT,
            exe="qsys-script",
            description="Platform Designer scripting -- QSys generation (blocked until revision 1)",
            version_args=None,  # qsys-script without args is interactive: do not probe
            required_by=_reqs(((TargetId.SOC, _O),)),
            root_env="QUARTUS_ROOTDIR",
            root_subdir="sopc_builder/bin",
            home_globs=(
                "altera_lite/*/quartus/sopc_builder/bin/qsys-script",
                "intelFPGA/*/quartus/sopc_builder/bin/qsys-script",
            ),
            missing_hint="Part of every Quartus install (QUARTUS_ROOTDIR/sopc_builder/bin).",
        ),
        ToolSpec(
            id=ToolId.QSYS_GENERATE,
            exe="qsys-generate",
            description="Platform Designer generation (blocked until revision 1)",
            version_args=None,  # do not probe (heavy interactive-style tool)
            required_by=_reqs(((TargetId.SOC, _O),)),
            root_env="QUARTUS_ROOTDIR",
            root_subdir="sopc_builder/bin",
            home_globs=(
                "altera_lite/*/quartus/sopc_builder/bin/qsys-generate",
                "intelFPGA/*/quartus/sopc_builder/bin/qsys-generate",
            ),
            missing_hint="Part of every Quartus install (QUARTUS_ROOTDIR/sopc_builder/bin).",
        ),
        # --- bare-metal RV32 software ---------------------------------------
        ToolSpec(
            id=ToolId.RISCV_NONE_ELF_GCC,
            exe="riscv-none-elf-gcc",
            description="xPack RISC-V GCC -- legacy C/assembly firmware toolchain (historical)",
            version_args=("--version",),
            required_by=_reqs(()),
            repo_globs=("toolchain/riscv-none-elf-gcc-*/bin/riscv-none-elf-gcc",),
            missing_hint=(
                "Optional historical toolchain; install into toolchain/ "
                "(toolchain/dl/riscv-gcc.tar.gz; see docs/03)."
            ),
        ),
        ToolSpec(
            id=ToolId.QEMU_SYSTEM_RISCV32,
            exe="qemu-system-riscv32",
            description="QEMU -- RV32 bare-metal smoke runs (ingrid test sw)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.FIRMWARE, _O),)),
            missing_hint="brew install qemu / dnf install qemu-system-riscv.",
        ),
        ToolSpec(
            id=ToolId.ZIG,
            exe="zig",
            description="Zig -- FPGA soft-core firmware toolchain",
            version_args=("version",),
            required_by=_reqs(((TargetId.FIRMWARE, _R), (TargetId.SOC, _R))),
            repo_globs=("toolchain/zig-*/zig",),
            missing_hint="Run toolchain/install-zig.sh (pinned Zig 0.17.1).",
        ),
        ToolSpec(
            id=ToolId.CARGO,
            exe="cargo",
            description=(
                "Cargo (rustup proxy) -- Rust HPS library/CLI workspace and "
                "ARM Cortex-A9 cross-build"
            ),
            version_args=("--version",),
            required_by=_reqs(((TargetId.HPS, _R),)),
            missing_hint=(
                "Install Rust via rustup and run toolchain/install-rust.sh "
                "(adds armv7-unknown-linux-musleabihf); see hps/README.md."
            ),
        ),
        # --- Linux / SD-image toolchain --------------------------------------
        ToolSpec(
            id=ToolId.MKIMAGE,
            exe="mkimage",
            description="U-Boot image tool -- boot.scr (u-boot-tools, in the ingrid-image container)",
            version_args=("-V",),
            required_by=_reqs(((TargetId.SD_IMAGE, _R), (TargetId.LINUX, _O))),
            container_tool=True,
            repo_globs=("build/src/u-boot/tools/mkimage",),
            forbid_substrings=("intelFPGA", "host_tools"),
            missing_hint=(
                "Provided by the ingrid-image container (u-boot-tools) once it "
                "is built; a host mkimage (e.g. brew uboot-tools) is accepted "
                "as a fallback. Policy: never take mkimage from the SoC EDS "
                "install tree."
            ),
        ),
        ToolSpec(
            id=ToolId.DTC,
            exe="dtc",
            description="device-tree compiler -- DTB checks (in the container; host fallback)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.LINUX, _R), (TargetId.SD_IMAGE, _R))),
            container_tool=True,
            missing_hint="Provided by the ingrid-image container (device-tree-compiler).",
        ),
        ToolSpec(
            id=ToolId.SGDISK,
            exe="sgdisk",
            description="GPT helper tools (gdisk, in the container; MBR layout via sfdisk)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SD_IMAGE, _O),)),
            container_tool=True,
            missing_hint="Provided by the ingrid-image container (gdisk package).",
        ),
        ToolSpec(
            id=ToolId.SFDISK,
            exe="sfdisk",
            description="MBR partition layout for the SD image (util-linux, in the container)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SD_IMAGE, _R),)),
            container_tool=True,
            missing_hint="Provided by the ingrid-image container (util-linux/fdisk).",
        ),
        ToolSpec(
            id=ToolId.PARTED,
            exe="parted",
            description="partition tooling (in the container; MBR layout via sfdisk)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SD_IMAGE, _O),)),
            container_tool=True,
            missing_hint="Provided by the ingrid-image container (parted package).",
        ),
        ToolSpec(
            id=ToolId.MKFS_VFAT,
            exe="mkfs.vfat",
            description="FAT filesystem for the boot partition (dosfstools, in the container)",
            version_args=None,  # mkfs.vfat has no --version option
            required_by=_reqs(((TargetId.SD_IMAGE, _R),)),
            container_tool=True,
            missing_hint="Provided by the ingrid-image container (dosfstools).",
        ),
        ToolSpec(
            id=ToolId.MKFS_EXT4,
            exe="mkfs.ext4",
            description="ext4 rootfs populated via mkfs.ext4 -d (e2fsprogs, in the container)",
            version_args=("-V",),
            required_by=_reqs(((TargetId.SD_IMAGE, _R),)),
            container_tool=True,
            missing_hint="Provided by the ingrid-image container (e2fsprogs).",
        ),
        ToolSpec(
            id=ToolId.DD,
            exe="dd",
            description="coreutils dd -- image file creation and partition writes",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SD_IMAGE, _R),)),
            container_tool=True,
            missing_hint="coreutils (present in the container and on Linux hosts).",
        ),
        ToolSpec(
            id=ToolId.MTOOLS,
            exe="mcopy",
            description="mtools -- populate the FAT boot partition unprivileged",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SD_IMAGE, _R),)),
            container_tool=True,
            missing_hint="Provided by the ingrid-image container (mtools).",
        ),
        ToolSpec(
            id=ToolId.FAKEROOT,
            exe="fakeroot",
            description="fakeroot -- preserves numeric metadata through unprivileged population",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SD_IMAGE, _O),)),
            container_tool=True,
            missing_hint="Provided by the ingrid-image container (fakeroot).",
        ),
        ToolSpec(
            id=ToolId.MMDEBSTRAP,
            exe="mmdebstrap",
            description="Debian armhf bootstrap (fakechroot mode via qemu-user binfmt)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SD_IMAGE, _R),)),
            container_tool=True,
            missing_hint="Provided by the ingrid-image container (mmdebstrap).",
        ),
        ToolSpec(
            id=ToolId.ARM_LINUX_GNUEABIHF_GCC,
            exe="arm-linux-gnueabihf-gcc",
            description="ARM hard-float cross GCC 14.2 (U-Boot/Linux; in the container)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.LINUX, _R), (TargetId.SD_IMAGE, _R))),
            container_tool=True,
            missing_hint=(
                "Provided by the ingrid-image container (gcc-arm-linux-gnueabihf, "
                "Debian 14.2.0). Arm DS and Linaro are NOT required."
            ),
        ),
        # --- optional ARM cross toolchains (never required by this flow) ------
        ToolSpec(
            id=ToolId.ARM_NONE_EABI_GCC,
            exe="arm-none-eabi-gcc",
            description="optional: bare-metal ARM cross GCC (not required by this flow)",
            version_args=("--version",),
            required_by=_reqs(((TargetId.LINUX, _O), (TargetId.SD_IMAGE, _O))),
            missing_hint=(
                "Optional; the documented flow uses the container's "
                "arm-linux-gnueabihf GCC."
            ),
        ),
        ToolSpec(
            id=ToolId.ARMCLANG,
            exe="armclang",
            description="optional: Arm DS compiler -- not required by the documented flow",
            version_args=("--version",),
            required_by=_reqs(((TargetId.LINUX, _O), (TargetId.SD_IMAGE, _O))),
            missing_hint="Arm Development Studio (optional; not needed by this flow).",
        ),
        ToolSpec(
            id=ToolId.QEMU_ARM_BINFMT,
            exe="qemu-arm (binfmt)",
            description="kernel binfmt_misc handler for armhf -- runs Debian maintainer scripts",
            version_args=None,
            required_by=_reqs(((TargetId.SD_IMAGE, _R),)),
            binfmt_handler="qemu-arm",
            path_lookup=False,
            missing_hint=(
                "Run once on the host (needs sudo, reversible): "
                "sudo toolchain/install-qemu-binfmt.sh   -- see docs/06."
            ),
        ),
        ToolSpec(
            id=ToolId.PROOT,
            exe="proot",
            description="proot 5.5.0 (pinned) -- no-sudo fallback for the armhf bootstrap",
            version_args=("--version",),
            required_by=_reqs(((TargetId.SD_IMAGE, _O),)),
            repo_globs=("toolchain/dl/proot-*",),
            missing_hint=(
                "Fallback path only (no kernel binfmt). Pinned upstream static "
                "build: toolchain/dl/proot-5.5.0-x86_64 (sha256 "
                "db185300a9daabbce86aca7632d8c7fdc4249f6f153171954013b70c5f491ec0)."
            ),
        ),
        # --- documentation ----------------------------------------------------
        ToolSpec(
            id=ToolId.SPHINX_BUILD,
            exe="sphinx-build",
            description="Sphinx -- builds standalone HTML docs from staged pure Markdown",
            version_args=("--version",),
            required_by=_reqs(((TargetId.DOCS, _R),)),
            repo_globs=(".venv/bin/sphinx-build",),
            missing_hint="Install optional docs dependencies: uv sync --group docs",
        ),
        # --- informational ----------------------------------------------------
        ToolSpec(
            id=ToolId.SOC_EDS,
            exe="",
            description="SoC EDS install (informational; legacy vendor flow only)",
            required_by={},
            home_globs=("intelFPGA/*/embedded",),
            version_file="version.txt",
            is_dir=True,
            path_lookup=False,
        ),
    )
}


def version_sort_key(text: str) -> tuple[int | str, ...]:
    """Numeric-aware sort key so '25.1std' sorts after '20.1'."""
    parts = re.findall(r"\d+", text)
    return tuple(int(p) for p in parts) if parts else (text,)
