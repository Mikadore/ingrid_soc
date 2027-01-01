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

import hashlib
import importlib.util
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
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
    simulation-only repo wrapper (``sim/ip/`` or ``sim/bringup/``) with
    generated vendor HDL paths produced by other edges (for example the GHRD
    on-chip RAM model or ``soc_system_mm_interconnect_0``, both
    ``platform-generate`` byproducts).  They never join the smoke aliases;
    the Ninja graph runs them only where both the simulator and the
    generator are available.
    """

    test_module: str
    dut: str
    #: ordered compile sources (packages before importers; generated vendor HDL
    #: before wrappers that reference it -- order matters).
    sources: tuple[PurePosixPath, ...]
    #: extra precompiled Questa libraries needed at elaboration (``-L``);
    #: vendor models such as altera_mf IP live outside the compiled sources.
    vsim_libs: tuple[str, ...] = ()
    #: simulators supported by this IP suite (default Questa-only for altera_mf).
    simulators: tuple[str, ...] = ("questa",)
    #: optional Verilog primitive files relative to the Quartus install root
    #: (parent of ``quartus/``), resolved dynamically from ``qsys-generate``.
    quartus_ip_sources: tuple[PurePosixPath, ...] = ()
    #: optional extra Ninja input files read by the bench at runtime
    #: (e.g., linked firmware images).
    extra_inputs: tuple[PurePosixPath, ...] = ()
    #: optional dedicated Ninja alias stem (emits ``<alias_stem>-<sim>``).
    alias_stem: str | None = None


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
    #: per-test-module HDL top-level parameter overrides (e.g. faster UART
    #: baud divisor in simulation while keeping synthesis at real baud).
    test_params: tuple[tuple[str, tuple[tuple[str, int | str], ...]], ...] = ()
    #: DUTs whose simulations run for millions of cycles keep the higher
    #: Verilator C++ optimization level; all other DUTs compile at the fast
    #: level so unit/core rebuilds stay quick.
    verilator_slow_duts: tuple[str, ...] = ()
    verilator_fast_opt: str = "-O1"
    verilator_slow_opt: str = "-O2"
    #: Long test modules split into independent per-case Ninja edges (with a
    #: cocotb COCOTB_TEST_FILTER) so independent cases run in parallel. The
    #: union of cases must cover every test in the module (no coverage loss).
    test_case_splits: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def test_path(self, test_module: str) -> PurePosixPath:
        return self.test_dir / f"{test_module}.py"

    def test_cases_for(self, test_module: str) -> tuple[str, ...]:
        for name, cases in self.test_case_splits:
            if name == test_module:
                return cases
        return ()

    def verilator_opt_level(self, dut: str) -> str:
        """C++ optimization flag for one DUT's Verilator model build."""
        if dut in self.verilator_slow_duts:
            return self.verilator_slow_opt
        return self.verilator_fast_opt

    def verilator_build_args(self, dut: str) -> tuple[str, ...]:
        """Verilator build flags for one DUT (policy lives in build.py)."""
        return (
            "-Wno-fatal",
            "--timing",
            "--threads",
            "1",
            "-CFLAGS",
            self.verilator_opt_level(dut),
        )

    def verilator_build_path(
        self,
        dut: str,
        parameters: Mapping[str, int | str],
        sources: Sequence[Path | PurePosixPath | str],
        build_args: Sequence[str],
    ) -> PurePosixPath:
        """Shared Verilator DUT build dir keyed by DUT/params/sources/flags."""
        meta = {
            "dut": dut,
            "parameters": sorted((k, str(v)) for k, v in parameters.items()),
            "build_args": list(build_args),
            "sources": [str(Path(s).resolve()) for s in sources],
        }
        digest = hashlib.sha256(
            json.dumps(meta, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]
        return self.build_dir / f"{dut}__{digest}__verilator"

    def test_work_path(
        self,
        dut: str,
        test_module: str,
        simulator: str,
        test_case: str | None = None,
    ) -> PurePosixPath:
        """Isolated per-edge working directory (results.xml, trace output)."""
        if test_case is None:
            return self.build_path(dut, test_module, simulator)
        safe_case = re.sub(r"[^A-Za-z0-9_.-]", "_", test_case)
        return self.build_dir / f"{dut}__{test_module}__{safe_case}__{simulator}"

    def test_input_files(self, test_module: str) -> tuple[PurePosixPath, ...]:
        for name, files in self.test_inputs:
            if name == test_module:
                return files
        return ()

    def test_param_map(self, test_module: str) -> dict[str, int | str]:
        for name, pairs in self.test_params:
            if name == test_module:
                return dict(pairs)
        return {}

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
class ZigImageConfig:
    """Declarative bare-metal Zig firmware image build description.

    One schema covers every soft-core app (RV32 hello, RV64 bring-up, bootloader,
    example payload and UART demo): source/linker script, Zig target/CPU/optimize
    settings, library module inputs, generated platform views and output views
    (ELF/dis/map/bin/audit + optional HEX). Build policy stays in build.py;
    pybuild/ninja/graph.py emits the Zig/Ninja edges, never a second build system.
    """

    name: str
    artifact: str
    source: PurePosixPath
    linker_script: PurePosixPath
    build_dir: PurePosixPath
    target: str
    cpu: str
    optimize: str
    bin2hex: PurePosixPath
    library_root: PurePosixPath | None = None
    library_sources: tuple[PurePosixPath, ...] = ()
    generated_inputs: tuple[PurePosixPath, ...] = ()
    linker_fragment: PurePosixPath | None = None
    audit_kind: str | None = "payload"
    region_name: str = ""
    region_base: int | None = None
    region_size: int | None = None
    hex_format: str = "intel-hex"
    hex_word_bytes: int = 8
    hex_base: str = "0x0"
    hex_max_bytes: int | None = None
    hex_pad_words: int | None = None
    emit_hex: bool = True
    #: RISC-V code model passed per-module to `zig build-exe` when not
    #: `"default"` (e.g. `"medium"` / medany for payloads linked at 0x8000_0000).
    code_model: str = "default"
    # Legacy descriptive labels retained for existing docs/build-contract tests;
    # compilation policy is the Zig target/cpu/optimize fields above.
    march: str = ""
    mabi: str = ""
    cflags: tuple[str, ...] = ()
    ldflags: tuple[str, ...] = ()

    def replace(self, **changes) -> "ZigImageConfig":
        """Return a modified copy (mirrors the convenience API old configs had)."""
        return replace(self, **changes)

    def cc_args(self) -> tuple[str, ...]:
        """Legacy C-toolchain argv labels (kept for docs-contract tests only)."""
        return (f"-march={self.march}", f"-mabi={self.mabi}", *self.cflags)

    @property
    def elf(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.elf"

    @property
    def dis(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.dis"

    @property
    def bin(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.bin"

    @property
    def map(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.map"

    @property
    def audit(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.audit.txt"

    @property
    def opensbi_elf(self) -> PurePosixPath | None:
        return None if self.opensbi_artifact is None else self.build_dir / f"{self.opensbi_artifact}.elf"

    @property
    def opensbi_dis(self) -> PurePosixPath | None:
        return None if self.opensbi_artifact is None else self.build_dir / f"{self.opensbi_artifact}.dis"

    @property
    def opensbi_bin(self) -> PurePosixPath | None:
        return None if self.opensbi_artifact is None else self.build_dir / f"{self.opensbi_artifact}.bin"

    @property
    def opensbi_map(self) -> PurePosixPath | None:
        return None if self.opensbi_artifact is None else self.build_dir / f"{self.opensbi_artifact}.map"

    @property
    def opensbi_audit(self) -> PurePosixPath | None:
        return None if self.opensbi_artifact is None else self.build_dir / f"{self.opensbi_artifact}.audit.txt"

    @property
    def hex(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.hex"


@dataclass(frozen=True)
class ZigKernelConfig:
    """Standalone Zig kernel project (``kernel/build.zig``) wrapped by Ninja."""

    name: str
    artifact: str
    project_dir: PurePosixPath
    build_zig: PurePosixPath
    build_zon: PurePosixPath
    linker_script: PurePosixPath
    sources: tuple[PurePosixPath, ...]
    build_dir: PurePosixPath
    test_stamp: PurePosixPath
    target: str
    cpu: str
    optimize: str
    isa: str
    generated_inputs: tuple[PurePosixPath, ...]
    region_name: str
    region_base: int
    region_size: int
    opensbi_artifact: str | None = None
    opensbi_linker_script: PurePosixPath | None = None
    opensbi_region_base: int | None = None
    opensbi_region_size: int | None = None

    @property
    def zig_cache_dir(self) -> PurePosixPath:
        return self.build_dir / "zig-cache"

    @property
    def zig_global_cache_dir(self) -> PurePosixPath:
        return self.build_dir / "zig-global-cache"

    @property
    def zig_test_cache_dir(self) -> PurePosixPath:
        return self.build_dir / "zig-test-cache"

    @property
    def zig_prefix_dir(self) -> PurePosixPath:
        return self.build_dir / "zig-out"

    @property
    def elf(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.elf"

    @property
    def dis(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.dis"

    @property
    def bin(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.bin"

    @property
    def map(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.map"

    @property
    def audit(self) -> PurePosixPath:
        return self.build_dir / f"{self.artifact}.audit.txt"

    @property
    def opensbi_elf(self) -> PurePosixPath | None:
        return None if self.opensbi_artifact is None else self.build_dir / f"{self.opensbi_artifact}.elf"

    @property
    def opensbi_dis(self) -> PurePosixPath | None:
        return None if self.opensbi_artifact is None else self.build_dir / f"{self.opensbi_artifact}.dis"

    @property
    def opensbi_bin(self) -> PurePosixPath | None:
        return None if self.opensbi_artifact is None else self.build_dir / f"{self.opensbi_artifact}.bin"

    @property
    def opensbi_map(self) -> PurePosixPath | None:
        return None if self.opensbi_artifact is None else self.build_dir / f"{self.opensbi_artifact}.map"

    @property
    def opensbi_audit(self) -> PurePosixPath | None:
        return None if self.opensbi_artifact is None else self.build_dir / f"{self.opensbi_artifact}.audit.txt"


@dataclass(frozen=True)
class OpenSbiConfig:
    """Pinned OpenSBI platform/generic + Ingrid FDT drivers + DTB build schema."""

    source_name: str
    overlay_dir: PurePosixPath
    build_script: PurePosixPath
    audit_script: PurePosixPath
    patch_file: PurePosixPath
    defconfig: PurePosixPath
    drivers: tuple[PurePosixPath, ...]
    build_dir: PurePosixPath
    dts: PurePosixPath
    dtb: PurePosixPath
    fw_text_start: int
    fw_jump_addr: int
    fw_jump_fdt_addr: int
    platform_isa: str = "rv64imac_zicsr_zifencei"

    @property
    def elf(self) -> PurePosixPath:
        return self.build_dir / "fw_jump.elf"

    @property
    def bin(self) -> PurePosixPath:
        return self.build_dir / "fw_jump.bin"

    @property
    def audit(self) -> PurePosixPath:
        return self.build_dir / "fw_jump.audit.txt"


@dataclass(frozen=True)
class LinuxRv64Config:
    """Pinned Buildroot LTS + Linux 6.12 LTS soft-float RV64IMAC build schema."""

    source_name: str
    external_dir: PurePosixPath
    defconfig: str
    build_script: PurePosixPath
    dts_script: PurePosixPath
    audit_script: PurePosixPath
    inputs: tuple[PurePosixPath, ...]
    build_dir: PurePosixPath
    dl_dir: PurePosixPath
    jump_addr: int
    ddr_end: int
    max_image_bytes: int = 16 * 1024 * 1024

    @property
    def dts(self) -> PurePosixPath:
        return self.build_dir / "ingrid-linux.dts"

    @property
    def dtb(self) -> PurePosixPath:
        return self.build_dir / "ingrid-linux.dtb"

    @property
    def image(self) -> PurePosixPath:
        return self.build_dir / "Image"

    @property
    def vmlinux(self) -> PurePosixPath:
        return self.build_dir / "vmlinux"

    @property
    def busybox(self) -> PurePosixPath:
        return self.build_dir / "busybox"

    @property
    def audit(self) -> PurePosixPath:
        return self.build_dir / "linux-rv64.audit.txt"


@dataclass(frozen=True)
class HpsToolConfig:
    """Rust HPS workspace library/CLI and its cross-build outputs."""

    manifest: PurePosixPath
    lockfile: PurePosixPath
    target: str
    #: Explicit Rust source/manifest inputs tracked by the Ninja graph.
    sources: tuple[PurePosixPath, ...]
    out: PurePosixPath
    cargo_dir: PurePosixPath
    test_stamp: PurePosixPath
    #: Generated files consumed via include!/compile-time constants.
    generated_inputs: tuple[PurePosixPath, ...] = ()

    @property
    def cargo_out(self) -> PurePosixPath:
        return self.cargo_dir / self.target / "release" / "ingrid-hps"


@dataclass(frozen=True)
class HpsSimCosimConfig:
    """Opt-in Spike (`riscv-isa-sim` / `libriscv`) tandem co-simulation addon.

    Layered on top of the baseline Verilator HPS fabric simulator: the same
    `sim/verilator` sources are configured a second time with
    ``-DINGRID_SIM_COSIM=ON`` into a separate build directory, so the baseline
    binary, Ninja edges and ``compile_commands.json`` are never disturbed and
    the addon can be absent on machines without Spike.
    """

    build_dir: PurePosixPath
    cmake_dir: PurePosixPath
    binary: PurePosixPath
    compile_commands: PurePosixPath
    test_stamp: PurePosixPath
    cpp_sources: tuple[PurePosixPath, ...]
    cpp_headers: tuple[PurePosixPath, ...]
    install_script: PurePosixPath


@dataclass(frozen=True)
class HpsSimConfig:
    """Standalone Verilator fabric simulator + C++20 lint + Rust HPS E2E schema."""

    fileset: str
    top_module: str
    source_dir: PurePosixPath
    cmake_lists: PurePosixPath
    conanfile: PurePosixPath
    conan_lock: PurePosixPath
    cpp_sources: tuple[PurePosixPath, ...]
    cpp_headers: tuple[PurePosixPath, ...]
    generated_headers: tuple[PurePosixPath, ...]
    generated_dir: PurePosixPath
    build_dir: PurePosixPath
    cmake_dir: PurePosixPath
    binary: PurePosixPath
    compile_commands: PurePosixPath
    cmake_target: str
    test_stamp: PurePosixPath
    #: (cargo_package, integration_test_name) pairs executed by `test-hps-sim`.
    test_targets: tuple[tuple[str, str], ...]
    test_sources: tuple[PurePosixPath, ...]
    firmware_inputs: tuple[PurePosixPath, ...]
    extra_test_inputs: tuple[PurePosixPath, ...] = ()
    clang_tidy_config: PurePosixPath = _P(".clang-tidy")
    clang_format_config: PurePosixPath = _P(".clang-format")
    build_type: str = "Release"
    #: Optional Spike tandem lockstep addon (`hps-sim-cosim`).
    cosim: HpsSimCosimConfig | None = None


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
    kernel_uio_mbox_irq_patch: PurePosixPath
    kernel_dtb: str  # kernel-built name
    uboot_build_dir: PurePosixPath
    kernel_build_dir: PurePosixPath
    modules_dir: PurePosixPath  # staging
    kernel_ddr_cache_patch: PurePosixPath = _P("image/kernel-de10-nano-ddr-cache.patch")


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
    #: rendered into firmware/Zig/Rust/SystemVerilog views by pybuild.mapgen.
    platform_map: PlatformMapConfig
    #: freestanding RV64 images for the HPS boot milestone.
    bootloader: ZigImageConfig
    payload: ZigImageConfig
    #: Zig UART demo payload migrated from the former Rust payload.
    uart_payload: ZigImageConfig
    #: Zig U-mode + PMP smoke payload.
    umode_payload: ZigImageConfig
    #: bender targets linted by the `lint` alias, in project.filesets
    lint_filesets: tuple[str, ...]
    quartus: QuartusFlowConfig
    platform: PlatformDesignerConfig
    sim: SimConfig
    hello: ZigImageConfig
    rv64_bringup: ZigImageConfig
    hps: HpsToolConfig
    spade: SpadeConfig
    linux: LinuxFlowConfig
    image: ImageConfig
    sources: tuple[SourceCheckout, ...]
    # Optional ARCHIVED selectable-alternative GHRD build (hand-written
    # SystemVerilog core twin under rtl/archive/spade_sv/): separate build
    # outputs, opt-in historical comparison only (never part of `soc`).
    platform_archive_sv: PlatformDesignerConfig | None = None
    #: Optional standalone Verilator fabric simulator + Rust HPS E2E test flow.
    hps_sim: HpsSimConfig | None = None
    #: Optional standalone Zig kernel project (kernel/build.zig) staged via the
    #: bootloader payload flow.
    kernel: ZigKernelConfig | None = None
    #: Optional minimal polled UART RX hardware probe payload.
    uart_rx_probe: ZigImageConfig | None = None
    #: Optional >128 KiB DDR3 proof payload (verifies code/stack/data in DDR3).
    ddr_proof: ZigImageConfig | None = None
    #: Optional pinned OpenSBI M-mode firmware + Ingrid DTB build flow.
    opensbi: OpenSbiConfig | None = None
    #: Optional Buildroot LTS + Linux 6.12 LTS soft-float RV64IMAC soft-core build flow.
    linux_rv64: LinuxRv64Config | None = None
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
