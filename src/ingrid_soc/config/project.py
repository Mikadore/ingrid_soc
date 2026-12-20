"""Project configuration: the authoritative, typed description of the build.

All paths are repo-relative ``PurePosixPath`` values resolved against the
project root at use time.  Values come from the repository's own files and
docs; anything not settled lives in ``config/decisions.py`` as an explicit
unresolved decision, never as an invented default.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

from ingrid_soc.config.board import BoardConfig
from ingrid_soc.config.decisions import ALL_DECISIONS, Decision, DecisionId
from ingrid_soc.config.filesets import (
    AVALON_MM_FIXTURE,
    DE10_NANO_BLINKY,
    INGRID_ALU,
    INGRID_CORE,
    INGRID_CORE_SLOT,
    INGRID_DPRAM,
    INGRID_SPADE_CORE,
    INGRID_DECODE,
    INGRID_MEMORY,
    SMOKE_AXI_MEM,
    SMOKE_AXIL_PERIPH,
    SMOKE_BLINKY,
    FileSet,
)
from ingrid_soc.config.image import ImageConfig, ImageCredentials
from ingrid_soc.config.toml import load_build_overrides
from ingrid_soc.config.sources import ALL_SOURCES, SourceCheckout
from ingrid_soc.errors import ProjectRootError

_P = PurePosixPath


@dataclass(frozen=True)
class QuartusFlowConfig:
    """Headless Quartus smoke flow (quartus/scripts/create_project.tcl)."""

    project_name: str = "ingrid_smoke"
    top_level: str = "de10_nano_blinky"
    project_script: PurePosixPath = _P("quartus/scripts/create_project.tcl")
    pins_script: PurePosixPath = _P("quartus/de10_nano_pins.tcl")
    sdc: PurePosixPath = _P("quartus/de10_nano.sdc")
    build_dir: PurePosixPath = _P("quartus/build")
    fileset: str = DE10_NANO_BLINKY.name
    command_dir: PurePosixPath = _P("quartus")  # Tcl paths are relative to quartus/

    @property
    def qpf(self) -> PurePosixPath:
        return self.build_dir / f"{self.project_name}.qpf"

    @property
    def qsf(self) -> PurePosixPath:
        return self.build_dir / f"{self.project_name}.qsf"

    @property
    def sof(self) -> PurePosixPath:
        return self.build_dir / "output_files" / f"{self.project_name}.sof"

    @property
    def rbf(self) -> PurePosixPath:
        return self.build_dir / f"{self.project_name}.rbf"


@dataclass(frozen=True)
class PlatformDesignerConfig:
    """Platform Designer entry point (blocked until QSys/HPS revision 1)."""

    script: PurePosixPath = _P("platform/hps_minimal.tcl")
    system_name: str = "hps_minimal"
    command_dir: PurePosixPath = _P("platform")
    build_dir: PurePosixPath = _P("platform/build")
    blocks_on: DecisionId = DecisionId.QSYS_HPS_REVISION


@dataclass(frozen=True)
class SimConfig:
    """cocotb tests (per-test Bender filesets, sim_build/<dut>/)."""

    build_dir: PurePosixPath = _P("sim_build")
    results_name: str = "results.xml"
    test_package: str = "sim"  # repo-root testbench package (sim.test_*)
    #: test module name -> DUT (top) name; DUT names match fileset names.
    tests: tuple[tuple[str, str], ...] = (
        ("test_smoke_blinky", "smoke_blinky"),
        ("test_smoke_axil", "smoke_axil_periph"),
        ("test_smoke_axi_mem", "smoke_axi_mem"),
        ("test_avalon_mm_fixture", AVALON_MM_FIXTURE.name),
        ("test_rv64_alu", "ingrid_alu"),
        ("test_rv64_decode", "ingrid_decode"),
        ("test_ingrid_dpram", "ingrid_dpram"),
        ("test_ingrid_core_slot", "ingrid_core_slot"),
    )
    #: expected-failure cocotb cases: test module name -> DUT (top) name.
    #: These runs exercise conditions the RTL boundary check must flag (the
    #: RAM's unsupported same-word cross-port write collision), so the
    #: simulation is expected to fail with a message naming the condition;
    #: the Ninja graph runs them as separate explicit expected-failure edges
    #: instead of smoke passes.  They are never part of `test smoke`.
    expected_failures: tuple[tuple[str, str], ...] = (
        ("test_ingrid_dpram_collision", "ingrid_dpram"),
    )
    spade_test_module: str = "test_ingrid_spade_core"

    def dut_for(self, test_module: str) -> str:
        for name, dut in self.tests:
            if name == test_module:
                return dut
        raise KeyError(test_module)

    @property
    def test_modules(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.tests)


@dataclass(frozen=True)
class HelloConfig:
    """Bare-metal RV32I hello (sw/hello) -- flags preserved from build.sh."""

    src_dir: PurePosixPath = _P("sw/hello")
    sources: tuple[PurePosixPath, ...] = (_P("sw/hello/start.S"), _P("sw/hello/main.c"))
    linker_script: PurePosixPath = _P("sw/hello/link.ld")
    build_dir: PurePosixPath = _P("sw/hello/build")
    march: str = "rv32i_zicsr"
    mabi: str = "ilp32"
    cflags: tuple[str, ...] = (
        "-O2",
        "-ffreestanding",
        "-fno-builtin",
        "-nostdlib",
        "-Wall",
        "-Wextra",
        "-g",
        "-mcmodel=medany",
        "-ffunction-sections",
        "-fdata-sections",
    )
    ldflags: tuple[str, ...] = ("-Wl,--gc-sections,--no-warn-rwx-segments",)
    hex_base: str = "0x80000000"  # sw/tools/bin2hex.py --base
    bin2hex: PurePosixPath = _P("sw/tools/bin2hex.py")

    def cc_args(self) -> tuple[str, ...]:
        return (f"-march={self.march}", f"-mabi={self.mabi}", *self.cflags)

    @property
    def elf(self) -> PurePosixPath:
        return self.build_dir / "hello.elf"

    @property
    def dis(self) -> PurePosixPath:
        return self.build_dir / "hello.dis"

    @property
    def bin(self) -> PurePosixPath:
        return self.build_dir / "hello.bin"

    @property
    def hex(self) -> PurePosixPath:
        return self.build_dir / "hello.hex"


@dataclass(frozen=True)
class HpsToolConfig:
    """Standalone HPS userspace CLI and its cross-build outputs."""

    source: PurePosixPath = _P("src/hps/main.zig")
    target: str = "arm-linux-gnueabihf"
    mcpu: str = "cortex_a9"
    optimize: str = "ReleaseSmall"
    out: PurePosixPath = _P("build/hps/ingrid-hps")
    test_stamp: PurePosixPath = _P("build/test/hps-zig.stamp")


@dataclass(frozen=True)
class SpadeConfig:
    """Spade shell project and compiler-generated SystemVerilog output."""

    project_dir: PurePosixPath = _P("src/spade")
    swim_config: PurePosixPath = _P("src/spade/swim.toml")
    compiler_lock: PurePosixPath = _P("src/spade/swim.lock")
    sources: tuple[PurePosixPath, ...] = (_P("src/spade/src/main.spade"),)
    generated_verilog: PurePosixPath = _P("src/spade/build/spade.sv")
    top: str = "ingrid_spade_core"


@dataclass(frozen=True)
class LinuxFlowConfig:
    """U-Boot/Linux source-build configuration (all pins resolved).

    The cross toolchain is provided by the pinned toolchain container
    (ingrid-image): ``arm-linux-gnueabihf-`` (Debian GCC 14.2.0).  U-Boot and
    the kernel are built out-of-tree (``O=``) so the source worktrees stay
    pristine.
    """

    uboot_defconfig: str = "socfpga_de10_nano_defconfig"
    uboot_target: str = "u-boot-with-spl.sfp"
    uboot_config_fragment: PurePosixPath = _P("image/uboot-fragment.config")
    uboot_source_patch: PurePosixPath = _P("image/uboot-fix-dead-socfpga-guard.patch")
    cross_prefix: str = "arm-linux-gnueabihf-"  # provided by the container
    kernel_defconfig: str = "socfpga_defconfig"
    kernel_config_fragment: PurePosixPath = _P("image/kernel-fragment.config")
    kernel_dtb: str = "socfpga_cyclone5_de10nano.dtb"  # kernel-built name
    uboot_build_dir: PurePosixPath = _P("build/uboot")
    kernel_build_dir: PurePosixPath = _P("build/linux")
    modules_dir: PurePosixPath = _P("build/rootfs/modules")  # staging


@dataclass(frozen=True)
class SdImageConfig:
    """Source-built SD-card image (docs/06; values in config/image.py)."""

    config_dir: PurePosixPath = _P("image/sd")
    build_dir: PurePosixPath = _P("build/image")
    container_name: str = "ingrid-image"
    containerfile: PurePosixPath = _P("toolchain/Containerfile.image")
    blocks_on: tuple[DecisionId, ...] = ()  # all image decisions resolved


@dataclass(frozen=True)
class ProjectConfig:
    """The authoritative build description. All paths repo-relative."""

    root: Path
    name: str = "ingrid_soc_reborn"
    board: BoardConfig = field(default_factory=BoardConfig)
    filesets: dict[str, FileSet] = field(default_factory=lambda: {
        fs.name: fs for fs in (
            SMOKE_BLINKY,
            SMOKE_AXIL_PERIPH,
            SMOKE_AXI_MEM,
            AVALON_MM_FIXTURE,
            DE10_NANO_BLINKY,
            INGRID_DPRAM,
            INGRID_SPADE_CORE,
            INGRID_CORE,
            INGRID_MEMORY,
            INGRID_CORE_SLOT,
            INGRID_ALU,
            INGRID_DECODE,
        )
    })
    quartus: QuartusFlowConfig = field(default_factory=QuartusFlowConfig)
    platform: PlatformDesignerConfig = field(default_factory=PlatformDesignerConfig)
    sim: SimConfig = field(default_factory=SimConfig)
    hello: HelloConfig = field(default_factory=HelloConfig)
    hps: HpsToolConfig = field(default_factory=HpsToolConfig)
    spade: SpadeConfig = field(default_factory=SpadeConfig)
    linux: LinuxFlowConfig = field(default_factory=LinuxFlowConfig)
    image: ImageConfig = field(default_factory=ImageConfig)
    sources: tuple[SourceCheckout, ...] = ALL_SOURCES
    decisions: tuple[Decision, ...] = ALL_DECISIONS

    @property
    def build_dir(self) -> PurePosixPath:
        return _P("build")

    @property
    def ninja_file(self) -> PurePosixPath:
        return self.build_dir / "build.ninja"

    def abs(self, rel: PurePosixPath | str) -> Path:
        """Resolve a repo-relative path against the project root."""
        return self.root / str(rel)

    def decision(self, decision_id: DecisionId) -> Decision:
        for d in self.decisions:
            if d.id is decision_id:
                return d
        raise KeyError(decision_id)

    def source(self, name: str) -> SourceCheckout:
        for s in self.sources:
            if s.name == name:
                return s
        raise KeyError(name)


def find_project_root(env: dict[str, str] | None = None) -> Path:
    """Project root from INGRID_ROOT or the current working directory."""
    environ = os.environ if env is None else env
    explicit = environ.get("INGRID_ROOT")
    root = Path(explicit).expanduser().resolve() if explicit else Path.cwd().resolve()
    if not is_project_root(root):
        hint = (
            "Run ingrid from the repository root (or set INGRID_ROOT). "
            f"'{root}' does not look like an ingrid_soc_reborn checkout "
            "(missing rtl/ and sw/hello/)."
        )
        raise ProjectRootError(hint)
    return root


def is_project_root(path: Path) -> bool:
    return (path / "rtl").is_dir() and (path / "sw" / "hello").is_dir()


def load_project(root: Path) -> ProjectConfig:
    if not is_project_root(root):
        raise ProjectRootError(f"'{root}' is not an ingrid_soc_reborn checkout (rtl/ + sw/hello/ missing)")
    overrides = load_build_overrides(root)
    cfg = ProjectConfig(root=root)
    if overrides.credentials.mode is not None:
        cfg = replace(cfg, image=ImageConfig(credentials=overrides.credentials))
    return cfg


def source_mirror(project: ProjectConfig, name: str) -> Path | None:
    """Machine-local mirror tree for object reuse (env wins over the file)."""
    import os

    src = project.source(name)
    if src.mirror_env and os.environ.get(src.mirror_env):
        return Path(os.environ[src.mirror_env]).expanduser()
    overrides = load_build_overrides(project.root)
    return overrides.source_mirrors.get(name)
