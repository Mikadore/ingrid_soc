"""Project configuration schema: the typed description of the build.

This module defines the **schema** only.  The actual project description --
board facts, filesets, the cocotb DUT mapping, the Spade/firmware/HPS/
Quartus/Linux/image configurations -- lives in the root ``build.py`` (the
authoritative entry point, analogous to a FuseSoC core file) and is loaded
from there by :func:`load_project`.  ``build.py`` is the single source of
truth for those values; nothing in pybuild duplicates them.

All paths are repo-relative ``PurePosixPath`` values resolved against the
project root at use time.  Anything not settled lives in
``pybuild.config.decisions`` as an explicit unresolved decision, never as
an invented default.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from pybuild.config.board import BoardConfig
from pybuild.config.decisions import ALL_DECISIONS, Decision, DecisionId
from pybuild.config.filesets import FileSet
from pybuild.config.image import ImageConfig
from pybuild.config.maps import MapsConfig
from pybuild.config.platform_map import PlatformMapConfig
from pybuild.config.toml import load_build_overrides
from pybuild.config.sources import SourceCheckout
from pybuild.errors import ProjectRootError

_P = PurePosixPath


@dataclass(frozen=True)
class QuartusFlowConfig:
    """Headless Quartus smoke flow schema (quartus/scripts/create_project.tcl)."""

    project_name: str
    top_level: str
    project_script: PurePosixPath
    pins_script: PurePosixPath
    sdc: PurePosixPath
    build_dir: PurePosixPath
    fileset: str
    command_dir: PurePosixPath  # Tcl paths are relative to command_dir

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

    script: PurePosixPath
    system_name: str
    command_dir: PurePosixPath
    build_dir: PurePosixPath
    baseline_source_dir: PurePosixPath
    baseline_build_dir: PurePosixPath
    baseline_project: str
    baseline_system: str
    baseline_sources: tuple[PurePosixPath, ...]
    blocks_on: DecisionId = DecisionId.QSYS_HPS_REVISION
    # Optional core-HDL override for an archived selectable-alternative GHRD
    # build (the archived hand-written SystemVerilog twin of the generated
    # Spade core).
    # `core_override_verilog` is the staged artifact consumed by the
    # Platform Designer component in place of the generated Spade copy;
    # `core_override_sources` are its ordered producers (concatenated by the
    # graph into one file). Both are None/() for the baseline Spade build.
    core_override_verilog: PurePosixPath | None = None
    core_override_sources: tuple[PurePosixPath, ...] = ()
    #: (repo-relative generated source, destination under the staged build
    #: directory) pairs copied alongside `baseline_sources` before
    #: qsys-generate runs; used for generated component inputs such as the
    #: mailbox register-map package that cannot live in platform/ghrd/.
    extra_staged: tuple[tuple[PurePosixPath, PurePosixPath], ...] = ()


@dataclass(frozen=True)
class IpTestConfig:
    """One opt-in vendor-IP cocotb suite.

    DUTs in this group are not Bender source sets: they combine a
    simulation-only repo wrapper (``sim/ip/``) with generated vendor HDL
    paths produced by other edges (for example the GHRD on-chip RAM model,
    a ``platform-generate`` byproduct).  They never join the smoke aliases;
    the Ninja graph runs them only where both the simulator and the
    generator are available.
    """

    test_module: str
    dut: str
    #: ordered compile sources (repo wrapper first? generated vendor HDL
    #: first, so the wrapper can reference it -- order matters).
    sources: tuple[PurePosixPath, ...]
    #: extra precompiled Questa libraries needed at elaboration (``-L``);
    #: vendor models such as altera_mf IP live outside the compiled sources.
    vsim_libs: tuple[str, ...] = ()


@dataclass(frozen=True)
class SimConfig:
    """cocotb test schema (per-test Bender filesets and simulator builds)."""

    #: test module name -> DUT (top) name; DUT names match fileset names.
    tests: tuple[tuple[str, str], ...]
    #: expected-failure cocotb cases: test module name -> DUT (top) name.
    #: These runs exercise conditions the RTL boundary check must flag (the
    #: RAM's unsupported same-word cross-port write collision), so the
    #: simulation is expected to fail with a message naming the condition;
    #: the Ninja graph runs them as separate explicit expected-failure edges
    #: instead of smoke passes.  They are never part of `test smoke`.
    expected_failures: tuple[tuple[str, str], ...]
    #: generated Spade Cocotb tops: test module name -> HDL top/fileset name.
    #: These run under the dedicated `test-spade-*` aliases, including the
    #: root shell and any independently testable Spade entities.
    spade_tests: tuple[tuple[str, str], ...]
    #: ARCHIVED hand-written SystemVerilog twin suites
    #: (rtl/archive/spade_sv/): test module name -> HDL top/fileset name.
    #: Explicit opt-in comparison only; never part of `test spade` or the
    #: default paths, and run under the dedicated `test-archive-spade-sv-*`
    #: aliases with the same bench modules as `spade_tests`.
    archive_sv_tests: tuple[tuple[str, str], ...]
    #: importable package + directory of the cocotb bench modules.
    test_package: str  # e.g. "sim.test"
    test_dir: PurePosixPath  # e.g. "sim/test"
    build_dir: PurePosixPath = _P("sim_build")
    results_name: str = "results.xml"
    #: Python helpers imported by the Spade benches. These are explicit Ninja
    #: inputs so edits invalidate their simulator stamps.
    spade_test_support_files: tuple[PurePosixPath, ...] = ()
    #: opt-in vendor-IP cocotb suites (see :class:`IpTestConfig`); empty by
    #: default.  The altera_mf GHRD RAM model is Questa-only.
    ip_tests: tuple[IpTestConfig, ...] = ()
    #: per-test-module extra build inputs (Ninja inputs for the matching
    #: cocotb edge): for example linked firmware images a bench loads.
    test_inputs: tuple[tuple[str, tuple[PurePosixPath, ...]], ...] = ()

    def test_path(self, test_module: str) -> PurePosixPath:
        return self.test_dir / f"{test_module}.py"

    def test_input_files(self, test_module: str) -> tuple[PurePosixPath, ...]:
        for name, files in self.test_inputs:
            if name == test_module:
                return files
        return ()

    def build_path(self, dut: str, test_module: str, simulator: str) -> PurePosixPath:
        """Return an isolated build directory for one simulator test edge."""
        return self.build_dir / f"{dut}__{test_module}__{simulator}"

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
    """Bare-metal RV32I hello schema (flags are the project description)."""

    src_dir: PurePosixPath
    sources: tuple[PurePosixPath, ...]
    linker_script: PurePosixPath
    build_dir: PurePosixPath
    march: str
    mabi: str
    cflags: tuple[str, ...]
    ldflags: tuple[str, ...]
    hex_base: str  # sw/tools/bin2hex.py --base
    bin2hex: PurePosixPath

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
class Rv64BringupProgramConfig:
    """Bare-metal RV64I bring-up program schema (linked at address 0)."""

    source: PurePosixPath
    linker_script: PurePosixPath
    build_dir: PurePosixPath
    march: str
    mabi: str
    cflags: tuple[str, ...]
    ldflags: tuple[str, ...]

    @property
    def elf(self) -> PurePosixPath:
        return self.build_dir / "program.elf"

    @property
    def dis(self) -> PurePosixPath:
        return self.build_dir / "program.dis"

    @property
    def bin(self) -> PurePosixPath:
        return self.build_dir / "program.bin"

    @property
    def map(self) -> PurePosixPath:
        return self.build_dir / "program.map"


@dataclass(frozen=True)
class Rv64BootImageConfig:
    """Freestanding RV64 image (bootloader or payload) with output views.

    Used for images linked at a fixed address with the generated
    `ingrid_platform.ld` fragment; `hex` conversion targets the Intel HEX
    form the Quartus on-chip RAM initialization consumes.
    """

    name: str
    source: PurePosixPath
    linker_script: PurePosixPath
    build_dir: PurePosixPath
    march: str
    mabi: str
    cflags: tuple[str, ...]
    ldflags: tuple[str, ...]
    bin2hex: PurePosixPath
    #: generated files (register map views / linker fragment) the image
    #: depends on; Ninja inputs, in addition to source + linker script.
    generated_inputs: tuple[PurePosixPath, ...] = ()
    linker_fragment: PurePosixPath | None = None
    #: `bin2hex.py` arguments for the initialization-file view.
    hex_format: str = "intel-hex"
    hex_word_bytes: int = 8
    hex_base: str = "0x0"
    #: linked-image region limit; the conversion fails when exceeded.
    hex_max_bytes: int | None = None
    #: intel-hex only: pad the image with zero words up to this word count so
    #: the file spans the full memory depth (matches the vendor-generated
    #: file and avoids Quartus warning 127005 about a partial depth).
    hex_pad_words: int | None = None

    def cc_args(self) -> tuple[str, ...]:
        return (f"-march={self.march}", f"-mabi={self.mabi}", *self.cflags)

    @property
    def elf(self) -> PurePosixPath:
        return self.build_dir / f"{self.name}.elf"

    @property
    def dis(self) -> PurePosixPath:
        return self.build_dir / f"{self.name}.dis"

    @property
    def bin(self) -> PurePosixPath:
        return self.build_dir / f"{self.name}.bin"

    @property
    def map(self) -> PurePosixPath:
        return self.build_dir / f"{self.name}.map"

    @property
    def hex(self) -> PurePosixPath:
        return self.build_dir / f"{self.name}.hex"


@dataclass(frozen=True)
class RustPayloadConfig:
    """Bare-metal RV64I Rust payload built with a pinned nightly toolchain.

    The custom target JSON disables M/A/F/D/C/relax; core and
    compiler_builtins are rebuilt from rust-src via -Z build-std. The final
    linked ELF is audited against the core's implemented instruction subset
    by `checker` before it is usable as a staged raw payload.
    """

    crate_dir: PurePosixPath
    manifest: PurePosixPath
    lockfile: PurePosixPath
    toolchain_file: PurePosixPath
    target_spec: PurePosixPath
    linker_script: PurePosixPath
    build_dir: PurePosixPath
    sources: tuple[PurePosixPath, ...]
    generated_inputs: tuple[PurePosixPath, ...]
    checker: PurePosixPath
    platform_json: PurePosixPath
    toolchain: str
    package: str
    profile: str = "release"
    artifact_stem: str = "ingrid-payload"
    features: tuple[str, ...] = ()

    @property
    def target_name(self) -> str:
        """Cargo's per-target output directory uses the target JSON stem."""
        return self.target_spec.stem

    @property
    def cargo_target_dir(self) -> PurePosixPath:
        return self.build_dir / "cargo"

    @property
    def cargo_elf(self) -> PurePosixPath:
        return (
            self.cargo_target_dir / self.target_name / self.profile
            / self.package
        )

    @property
    def elf(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact_stem}.elf"

    @property
    def dis(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact_stem}.dis"

    @property
    def bin(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact_stem}.bin"

    @property
    def map(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact_stem}.map"

    @property
    def audit(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact_stem}.audit.txt"


@dataclass(frozen=True)
class HpsToolConfig:
    """Standalone HPS userspace CLI and its cross-build outputs."""

    source: PurePosixPath
    target: str
    mcpu: str
    optimize: str
    out: PurePosixPath
    test_stamp: PurePosixPath
    #: Imported Zig modules tracked as build/test inputs (the entry source is
    #: listed separately in `source` and still the root passed to `zig`).
    extra_sources: tuple[PurePosixPath, ...] = ()
    #: (import name, source path) modules wired with `--dep`/`-M` for both the
    #: cross-build and the native tests (for example the generated platform
    #: constants module).
    modules: tuple[tuple[str, PurePosixPath], ...] = ()


@dataclass(frozen=True)
class SpadeConfig:
    """Swim project at the repository root and its generated output.

    The repository root IS the Swim project: ``swim.toml``/``swim.lock``
    at the root, Spade sources under ``src/`` (``src/main.spade`` today).
    Swim therefore builds into the root ``build/`` directory and writes
    ``build/spade.sv``.  Consequence (documented in docs/06 and docs/12):
    ``swim clean`` deletes the whole ``build/`` directory -- including the
    generated Ninja graph, tools, fetched sources, and every other build
    output.  There are no output-path collisions (Swim writes only
    ``build/spade.sv``, ``build/spade/``, ``build/spade-language-server``,
    ``build/compiler_hash`` and ``build/swim.log``), but ``swim clean``
    must be used deliberately; ingrid regenerates ``build/build.ninja``
    automatically when it is missing.
    """

    project_dir: PurePosixPath
    swim_config: PurePosixPath
    compiler_lock: PurePosixPath
    sources: tuple[PurePosixPath, ...]
    generated_verilog: PurePosixPath
    #: Quartus-compatible copy of ``generated_verilog``. Spade names escaped
    #: with ``::`` are valid SystemVerilog, but Quartus 25.1 parses them as
    #: package scope operators, so this output uses deterministic flat names.
    quartus_verilog: PurePosixPath
    top: str
    #: Content-committed snapshot of :attr:`generated_verilog` for edges
    #: that must not re-run merely because Swim rewrites its outputs (and
    #: ``swim.lock``) on every invocation even when up to date.  The graph
    #: produces this snapshot (copy-on-content-change + restat) when set;
    #: consumers that must survive that churn use it instead of
    #: :attr:`generated_verilog`.
    committed_verilog: PurePosixPath | None = None


@dataclass(frozen=True)
class LinuxFlowConfig:
    """U-Boot/Linux source-build schema (pins live in build.py sources).

    The cross toolchain is provided by the pinned toolchain container
    (ingrid-image): ``arm-linux-gnueabihf-`` (Debian GCC 14.2.0).  U-Boot and
    the kernel are built out-of-tree (``O=``) so the source worktrees stay
    pristine.
    """

    uboot_defconfig: str
    uboot_target: str
    uboot_config_fragment: PurePosixPath
    uboot_source_patch: PurePosixPath
    uboot_hps_patch: PurePosixPath
    cross_prefix: str  # provided by the container
    kernel_defconfig: str
    kernel_config_fragment: PurePosixPath
    kernel_source_patch: PurePosixPath
    kernel_serial_patch: PurePosixPath
    kernel_uio_patch: PurePosixPath
    kernel_uio_mbox_patch: PurePosixPath
    kernel_dtb: str  # kernel-built name
    uboot_build_dir: PurePosixPath
    kernel_build_dir: PurePosixPath
    modules_dir: PurePosixPath  # staging


@dataclass(frozen=True)
class SdImageConfig:
    """Source-built SD-card image schema (values in build.py + image schema)."""

    config_dir: PurePosixPath
    build_dir: PurePosixPath
    container_name: str
    containerfile: PurePosixPath
    blocks_on: tuple[DecisionId, ...] = ()  # all image decisions resolved


@dataclass(frozen=True)
class ProjectConfig:
    """The authoritative build description, loaded from the root build.py.

    Every project-specific field is supplied by ``build.py``; pybuild only
    defines the schema and the flow conventions (the disposable ``build/``
    directory and the Ninja file inside it).
    """

    root: Path
    name: str
    board: BoardConfig
    filesets: dict[str, FileSet]
    maps: MapsConfig
    #: authoritative platform map (BRAM layout, mailbox, boot protocol);
    #: rendered into firmware/Zig/SystemVerilog views by pybuild.mapgen.
    platform_map: PlatformMapConfig
    #: freestanding RV64 images for the HPS boot milestone.
    bootloader: Rv64BootImageConfig
    payload: Rv64BootImageConfig
    #: bare-metal Rust payload (custom RV64I target, build-std, ISA audit).
    rust_payload: RustPayloadConfig
    #: Rust console bring-up payload (same crate, uart-console feature).
    rust_console: RustPayloadConfig
    #: bender targets linted by the `lint` alias, in project.filesets
    lint_filesets: tuple[str, ...]
    quartus: QuartusFlowConfig
    platform: PlatformDesignerConfig
    sim: SimConfig
    hello: HelloConfig
    rv64_bringup: Rv64BringupProgramConfig
    hps: HpsToolConfig
    spade: SpadeConfig
    linux: LinuxFlowConfig
    image: ImageConfig
    sources: tuple[SourceCheckout, ...]
    # Optional ARCHIVED selectable-alternative GHRD build (hand-written
    # SystemVerilog core twin under rtl/archive/spade_sv/): separate build
    # outputs, opt-in historical comparison only (never part of `soc`).
    platform_archive_sv: PlatformDesignerConfig | None = None
    #: build-system policy records (pybuild.config.decisions); build.py
    #: passes them explicitly so the description dependency is visible.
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
            f"'{root}' does not look like an pybuild_reborn checkout "
            "(missing build.py, rtl/ or sw/hello/)."
        )
        raise ProjectRootError(hint)
    return root


def is_project_root(path: Path) -> bool:
    return (
        (path / "build.py").is_file()
        and (path / "rtl").is_dir()
        and (path / "sw" / "hello").is_dir()
    )


def load_build_description(root: Path) -> ProjectConfig:
    """Import the root ``build.py`` and take its ``project(root)`` factory.

    ``build.py`` is the authoritative project description; this loader is
    the only place the flow reads it, so there is exactly one description
    instance and no duplicated values anywhere in pybuild.
    """
    build_py = root / "build.py"
    spec = importlib.util.spec_from_file_location("ingrid_build_description", build_py)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ProjectRootError(f"cannot load build description from {build_py}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # a broken description is a user-facing error
        raise ProjectRootError(f"{build_py} failed to load: {exc}") from exc
    factory = getattr(module, "project", None)
    if not callable(factory):
        raise ProjectRootError(
            f"{build_py} must define a callable `project(root)` returning the "
            "ProjectConfig description"
        )
    project = factory(root)
    if not isinstance(project, ProjectConfig):
        raise ProjectRootError(
            f"{build_py}: project(root) must return a pybuild ProjectConfig"
        )
    if Path(project.root).resolve() != root.resolve():
        raise ProjectRootError(
            f"{build_py}: project(root) was called with a different root "
            f"({project.root}) than the checkout ({root})"
        )
    return project


def load_project(root: Path) -> ProjectConfig:
    """Load the description from build.py and apply machine-local overrides."""
    if not is_project_root(root):
        raise ProjectRootError(
            f"'{root}' is not an pybuild_reborn checkout "
            "(build.py, rtl/ or sw/hello/ missing)"
        )
    project = load_build_description(root)
    # Machine-local configuration (git-ignored ingrid.local.toml) is flow
    # machinery, not part of the committed description: it overlays
    # credentials and board-local network settings on build.py.
    overrides = load_build_overrides(root)
    image_changes = {}
    if overrides.credentials.mode is not None:
        image_changes["credentials"] = overrides.credentials
    if overrides.mac_address is not None:
        image_changes["mac_address"] = overrides.mac_address
    if image_changes:
        image = replace(project.image, **image_changes)
        project = replace(project, image=image)
    return project


def source_mirror(project: ProjectConfig, name: str) -> Path | None:
    """Machine-local mirror tree for object reuse (env wins over the file)."""
    src = project.source(name)
    if src.mirror_env and os.environ.get(src.mirror_env):
        return Path(os.environ[src.mirror_env]).expanduser()
    overrides = load_build_overrides(project.root)
    return overrides.source_mirrors.get(name)
