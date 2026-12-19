"""Generation of ``build/build.ninja`` from the typed configuration.

The generator assembles typed :class:`NinjaEdge` records from the project
configuration and the resolved tool inventory, renders them through
:mod:`ingrid_soc.ninja.emitter` and writes the manifest only when its
content changed.  Blocked targets (missing tools, unresolved decisions,
unfetched sources) are *reported*, never faked: they are excluded from the
manifest until they become ready, and the CLI shows the exact blockers.

Pools: licensed Questa runs and heavyweight Quartus synthesis each get a
single-slot pool so concurrent invocations cannot fight over one license
or one machine.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from ingrid_soc import __version__
from ingrid_soc.config.decisions import DecisionId
from ingrid_soc.config.filesets import INGRID_CORE, INGRID_MEMORY
from ingrid_soc.config.project import ProjectConfig
from ingrid_soc.config.sources import UBOOT
from ingrid_soc.ninja.emitter import render, shjoin, shq, write_if_changed
from ingrid_soc.ninja.model import (
    Blocker,
    BlockerKind,
    GenerationResult,
    NinjaAlias,
    NinjaEdge,
    NinjaManifest,
    NinjaPool,
    NinjaRule,
    TargetResult,
)
from ingrid_soc.tools.spec import TargetId, ToolId

_P = PurePosixPath

POOL_QUARTUS = "quartus"
POOL_QUESTA = "questa"

ALIAS_SOC = "soc"
ALIAS_FIRMWARE = "firmware"
ALIAS_LINT = "lint"
ALIAS_BITSTREAM = "bitstream"
ALIAS_RBF = "rbf"
ALIAS_HELLO = "hello"
ALIAS_DEPLOY_TOOL = "deploy-tool"
ALIAS_TEST_SMOKE_VERILATOR = "test-smoke-verilator"
ALIAS_TEST_SMOKE_QUESTA = "test-smoke-questa"
ALIAS_TEST_SW = "test-sw"


def _missing_tool_blocker(inv, tool_id: ToolId, context: str) -> Blocker | None:
    resolved = inv.resolve(tool_id)
    if resolved.found:
        return None
    spec = resolved.spec
    return Blocker(
        kind=BlockerKind.MISSING_TOOL,
        message=f"{spec.description} -- {context}",
        remedy=spec.missing_hint,
    )


def _decision_blocker(project: ProjectConfig, decision_id: DecisionId, context: str) -> Blocker:
    d = project.decision(decision_id)
    return Blocker(
        kind=BlockerKind.UNRESOLVED_DECISION,
        message=f"{d.title} -- {context}",
        remedy=(
            f"Decide and pin it in the configuration (decision '{d.id.value}'). "
            f"Recommendation: {d.recommendation} (see {d.docs})"
        ),
    )


def _toolchain_sibling(inv, tool_id: ToolId, exe: str) -> Path | None:
    """Resolve a sibling executable inside the same resolved toolchain."""
    base = inv.resolve(tool_id).path
    if base is None:
        return None
    cand = base.parent / exe
    if cand.is_file() and os.access(cand, os.X_OK):
        return cand
    return None


# ---------------------------------------------------------------------------
# firmware: RV32 bare-metal hello + HPS Zig userspace cross-build
# ---------------------------------------------------------------------------


def _firmware(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    gcc = inv.resolve(ToolId.RISCV_NONE_ELF_GCC)
    zig = inv.resolve(ToolId.ZIG)
    python = inv.resolve(ToolId.PYTHON)
    assert python.path is not None  # we are running in it
    py = str(python.path)

    cfg = project.hello
    objcopy = _toolchain_sibling(inv, ToolId.RISCV_NONE_ELF_GCC, "riscv-none-elf-objcopy")
    objdump = _toolchain_sibling(inv, ToolId.RISCV_NONE_ELF_GCC, "riscv-none-elf-objdump")

    hello_blockers: list[Blocker] = []
    if not gcc.found:
        b = _missing_tool_blocker(inv, ToolId.RISCV_NONE_ELF_GCC, "required to build the RV32 bare-metal firmware")
        assert b is not None
        hello_blockers.append(b)
    for sibling, name in ((objcopy, "riscv-none-elf-objcopy"), (objdump, "riscv-none-elf-objdump")):
        if gcc.found and sibling is None:
            hello_blockers.append(
                Blocker(
                    kind=BlockerKind.MISSING_TOOL,
                    message=f"{name} not found next to {gcc.path} (incomplete toolchain)",
                    remedy="Re-extract the pinned xPack toolchain into toolchain/ (docs/03).",
                )
            )

    if gcc.found and objcopy is not None and objdump is not None and not hello_blockers:
        cc = [str(gcc.path), *cfg.cc_args()]
        start_o = cfg.build_dir / "start.o"
        main_o = cfg.build_dir / "main.o"
        edges.append(
            NinjaEdge(
                rule="RV32_COMPILE",
                outputs=(start_o,),
                inputs=(cfg.sources[0],),
                command=shjoin([*cc, "-c", str(cfg.sources[0]), "-o", str(start_o)]),
                description=f"RV32 compile {cfg.sources[0]}",
            )
        )
        edges.append(
            NinjaEdge(
                rule="RV32_COMPILE",
                outputs=(main_o,),
                inputs=(cfg.sources[1],),
                command=shjoin([*cc, "-c", str(cfg.sources[1]), "-o", str(main_o)]),
                description=f"RV32 compile {cfg.sources[1]}",
            )
        )
        edges.append(
            NinjaEdge(
                rule="RV32_LINK",
                outputs=(cfg.elf,),
                inputs=(start_o, main_o, cfg.linker_script),
                command=shjoin([*cc, "-T", str(cfg.linker_script), *cfg.ldflags, str(start_o), str(main_o), "-o", str(cfg.elf)]),
                description=f"RV32 link {cfg.elf}",
            )
        )
        edges.append(
            NinjaEdge(
                rule="RV32_OBJDUMP",
                outputs=(cfg.dis,),
                inputs=(cfg.elf,),
                command=f"{shjoin([str(objdump), '-d', str(cfg.elf)])} > {shq(str(cfg.dis))}",
                description=f"RV32 disassemble {cfg.dis}",
            )
        )
        edges.append(
            NinjaEdge(
                rule="RV32_OBJCOPY",
                outputs=(cfg.bin,),
                inputs=(cfg.elf,),
                command=shjoin([str(objcopy), "-O", "binary", str(cfg.elf), str(cfg.bin)]),
                description=f"RV32 raw image {cfg.bin}",
            )
        )
        edges.append(
            NinjaEdge(
                rule="BIN2HEX",
                outputs=(cfg.hex,),
                inputs=(cfg.bin,),
                implicit=(cfg.bin2hex,),
                command=shjoin([py, str(cfg.bin2hex), str(cfg.bin), str(cfg.hex), "--base", cfg.hex_base]),
                description=f"$readmemh image {cfg.hex}",
            )
        )
        aliases.append(NinjaAlias(ALIAS_HELLO, (str(cfg.elf), str(cfg.dis), str(cfg.bin), str(cfg.hex))))
        results.append(
            TargetResult(
                name=ALIAS_HELLO,
                group=TargetId.FIRMWARE,
                description="RV32I bare-metal hello (elf/dis/bin/hex)",
                ready=True,
                outputs=(str(cfg.elf), str(cfg.dis), str(cfg.bin), str(cfg.hex)),
                ninja_target=ALIAS_HELLO,
            )
        )
    else:
        results.append(
            TargetResult(
                name=ALIAS_HELLO,
                group=TargetId.FIRMWARE,
                description="RV32I bare-metal hello (elf/dis/bin/hex)",
                ready=False,
                outputs=tuple(str(p) for p in (cfg.elf, cfg.dis, cfg.bin, cfg.hex)),
                blockers=tuple(hello_blockers),
            )
        )

    if zig.found:
        d = project.deploy
        edges.append(
            NinjaEdge(
                rule="ZIG_BUILD_EXE",
                outputs=(d.out,),
                inputs=(d.source,),
                command=shjoin(
                    [
                        str(zig.path),
                        "build-exe",
                        str(d.source),
                        "-target",
                        d.target,
                        "-mcpu",
                        d.mcpu,
                        "-O",
                        d.optimize,
                        f"-femit-bin={d.out}",
                    ]
                ),
                description=f"zig cross-build {d.out} ({d.target}, {d.mcpu})",
            )
        )
        aliases.append(NinjaAlias(ALIAS_DEPLOY_TOOL, (str(d.out),)))
        results.append(
            TargetResult(
                name=ALIAS_DEPLOY_TOOL,
                group=TargetId.FIRMWARE,
                description=f"HPS userspace cross-build ({d.target} static, Zig)",
                ready=True,
                outputs=(str(d.out),),
                ninja_target=ALIAS_DEPLOY_TOOL,
            )
        )
    else:
        b = _missing_tool_blocker(inv, ToolId.ZIG, "required to cross-build sw/deploy for the HPS")
        assert b is not None
        results.append(
            TargetResult(
                name=ALIAS_DEPLOY_TOOL,
                group=TargetId.FIRMWARE,
                description=f"HPS userspace cross-build ({project.deploy.target} static, Zig)",
                ready=False,
                outputs=(str(project.deploy.out),),
                blockers=(b,),
            )
        )
    return edges, aliases, results


# ---------------------------------------------------------------------------
# soc: RTL lint + Quartus project/compile/rbf + (blocked) QSys platform
# ---------------------------------------------------------------------------


def _soc(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    verilator = inv.resolve(ToolId.VERILATOR)
    quartus_sh = inv.resolve(ToolId.QUARTUS_SH)
    quartus_cpf = inv.resolve(ToolId.QUARTUS_CPF)
    qsys_script = inv.resolve(ToolId.QSYS_SCRIPT)
    qsys_generate = inv.resolve(ToolId.QSYS_GENERATE)

    # --- lint (Verilator) ------------------------------------------------
    lint_stamp_core = _P("build/lint/ingrid_core.ok")
    lint_stamp_mem = _P("build/lint/ingrid_memory.ok")
    if verilator.found:
        for fs, top, stamp in (
            (INGRID_CORE, "ingrid_core", lint_stamp_core),
            (INGRID_MEMORY, "ingrid_memory", lint_stamp_mem),
        ):
            # -Wno-fatal matches the documented lint result (rtl/ingrid/README.md):
            # warnings -- incl. the retained IMPORTSTAR idiom -- are reported
            # but do not fail the edge.
            cmd = shjoin(
                [
                    str(verilator.path),
                    "--lint-only",
                    "-Wall",
                    "-Wno-fatal",
                    "--top-module",
                    top,
                    *fs.as_paths(),
                ]
            )
            edges.append(
                NinjaEdge(
                    rule="VERILATOR_LINT",
                    outputs=(stamp,),
                    inputs=tuple(_P(p) for p in fs.as_paths()),
                    command=f"{cmd} && touch {shq(str(stamp))}",
                    description=f"verilator lint {top} (-Wall)",
                )
            )
        aliases.append(NinjaAlias(ALIAS_LINT, (str(lint_stamp_core), str(lint_stamp_mem))))
        results.append(
            TargetResult(
                name=ALIAS_LINT,
                group=TargetId.SOC,
                description="Verilator -Wall lint of the assembled core (two tops)",
                ready=True,
                outputs=(str(lint_stamp_core), str(lint_stamp_mem)),
                ninja_target=ALIAS_LINT,
            )
        )
    else:
        b = _missing_tool_blocker(inv, ToolId.VERILATOR, "required for RTL lint (and the default cocotb simulator)")
        assert b is not None
        results.append(
            TargetResult(
                name=ALIAS_LINT,
                group=TargetId.SOC,
                description="Verilator -Wall lint of the assembled core (two tops)",
                ready=False,
                blockers=(b,),
            )
        )

    # --- Quartus project + compile + rbf -----------------------------------
    q = project.quartus
    inner_build = str(q.build_dir.relative_to(q.command_dir))  # "build" under quartus/
    inner_sof = str(q.sof.relative_to(q.command_dir))
    inner_rbf = str(q.rbf.relative_to(q.command_dir))

    if quartus_sh.found:
        edges.append(
            NinjaEdge(
                rule="QUARTUS_PROJECT",
                outputs=(q.qpf, q.qsf),
                inputs=(q.project_script, q.pins_script),
                workdir=q.command_dir,
                command=shjoin(
                    [str(quartus_sh.path), "-t", str(q.project_script.relative_to(q.command_dir)), "-device", project.board.fpga_device]
                ),
                description=f"quartus_sh create project {q.project_name} ({project.board.fpga_device})",
            )
        )
        aliases.append(NinjaAlias("quartus-project", (str(q.qpf), str(q.qsf))))
        results.append(
            TargetResult(
                name="quartus-project",
                group=TargetId.SOC,
                description=f"headless Quartus project ({q.qpf.name} + .qsf)",
                ready=True,
                outputs=(str(q.qpf), str(q.qsf)),
                ninja_target="quartus-project",
            )
        )
        edges.append(
            NinjaEdge(
                rule="QUARTUS_COMPILE",
                outputs=(q.sof,),
                inputs=(q.qpf,),
                implicit=(q.qsf, *project.filesets[q.fileset].files, q.sdc),
                workdir=q.command_dir,
                pool=POOL_QUARTUS,
                command=shjoin([str(quartus_sh.path), "--flow", "compile", f"{inner_build}/{q.project_name}"]),
                description=f"quartus_sh --flow compile {q.project_name} [pool: {POOL_QUARTUS}]",
            )
        )
        aliases.append(NinjaAlias(ALIAS_BITSTREAM, (str(q.sof),)))
        results.append(
            TargetResult(
                name=ALIAS_BITSTREAM,
                group=TargetId.SOC,
                description=f"Quartus compile -> {q.sof.name}",
                ready=True,
                outputs=(str(q.sof),),
                ninja_target=ALIAS_BITSTREAM,
            )
        )
    else:
        b = _missing_tool_blocker(inv, ToolId.QUARTUS_SH, "required for the headless Quartus compile flow")
        assert b is not None
        for name, desc, outs in (
            ("quartus-project", f"headless Quartus project ({q.qpf.name} + .qsf)", (str(q.qpf), str(q.qsf))),
            (ALIAS_BITSTREAM, f"Quartus compile -> {q.sof.name}", (str(q.sof),)),
        ):
            results.append(
                TargetResult(name=name, group=TargetId.SOC, description=desc, ready=False, outputs=outs, blockers=(b,))
            )

    if quartus_cpf.found:
        edges.append(
            NinjaEdge(
                rule="QUARTUS_RBF",
                outputs=(q.rbf,),
                inputs=(q.sof,),
                workdir=q.command_dir,
                command=shjoin([str(quartus_cpf.path), "-c", inner_sof, inner_rbf]),
                description=f"quartus_cpf {inner_rbf} (FPGA manager image)",
            )
        )
        aliases.append(NinjaAlias(ALIAS_RBF, (str(q.rbf),)))
        results.append(
            TargetResult(
                name=ALIAS_RBF,
                group=TargetId.SOC,
                description="SOF -> RBF conversion for HPS runtime FPGA loading",
                ready=True,
                outputs=(str(q.rbf),),
                ninja_target=ALIAS_RBF,
            )
        )
    else:
        b = _missing_tool_blocker(inv, ToolId.QUARTUS_CPF, "required to convert the .sof into a .rbf")
        assert b is not None
        results.append(
            TargetResult(
                name=ALIAS_RBF,
                group=TargetId.SOC,
                description="SOF -> RBF conversion for HPS runtime FPGA loading",
                ready=False,
                outputs=(str(q.rbf),),
                blockers=(b,),
            )
        )

    # --- Platform Designer generation: blocked until QSys/HPS revision 1 ----
    pd = project.platform
    pd_blockers = [_decision_blocker(project, DecisionId.QSYS_HPS_REVISION, "needed before any QSys generation runs")]
    if not qsys_script.found or not qsys_generate.found:
        b = _missing_tool_blocker(inv, ToolId.QSYS_SCRIPT, "needed by the future platform-generate target")
        if b is not None:
            pd_blockers.append(b)
    planned = (
        f"Planned command (once revision 1 is settled): "
        f"qsys-script --script={pd.script.name} --qsys-dir=build && "
        f"qsys-generate build/{pd.system_name} --synthesis=verilog (in {pd.command_dir}/)"
    )
    results.append(
        TargetResult(
            name="platform-generate",
            group=TargetId.SOC,
            description="Platform Designer (QSys) HPS generation from platform/hps_minimal.tcl",
            ready=False,
            in_group_alias=False,  # deliberately NOT part of the soc alias yet
            outputs=(str(pd.build_dir / f"{pd.system_name}.qsys"),),
            blockers=tuple(pd_blockers + [Blocker(kind=BlockerKind.NOT_IMPLEMENTED, message=planned, remedy="Blocked until the first QSys/HPS revision is settled; see docs/06.")]),
        )
    )
    return edges, aliases, results


# ---------------------------------------------------------------------------
# test edges: cocotb smoke runs (Verilator/Questa) + QEMU hello run
# ---------------------------------------------------------------------------


def _tests(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    python = inv.resolve(ToolId.PYTHON)
    assert python.path is not None
    py = str(python.path)
    runner_src = project.root / "src" / "ingrid_soc" / "sim" / "runner.py"
    runner_dep = _P("src/ingrid_soc/sim/runner.py") if runner_src.is_file() else None

    sim_tools = (("verilator", ToolId.VERILATOR), ("questa", ToolId.VSIM))
    for sim_name, tool_id in sim_tools:
        tool = inv.resolve(tool_id)
        stamps: list[str] = []
        blockers: list[Blocker] = []
        if tool.found:
            for test_module, dut in project.sim.tests:
                fs = project.filesets[dut]
                stamp = _P(f"build/test/{dut}-{sim_name}.stamp")
                results_xml = project.sim.build_dir / dut / project.sim.results_name
                tb = _P(f"{project.sim.test_package}/{test_module}.py")
                implicit = [tb, *([runner_dep] if runner_dep else [])]
                pool = POOL_QUESTA if sim_name == "questa" else None
                edges.append(
                    NinjaEdge(
                        rule="COCOTB_RUN",
                        # The stamp is the tracked output: it is unique per
                        # (DUT, simulator). results.xml lives in the shared
                        # sim_build/<dut>/ dir, which the runner wipes on
                        # every invocation (per-test build dir, see docs/04),
                        # so it is a byproduct, not a tracked output.
                        outputs=(stamp,),
                        inputs=tuple(fs.files),
                        implicit=tuple(implicit),
                        pool=pool,
                        command=shjoin(
                            [
                                py,
                                "-m",
                                "ingrid_soc.sim.runner",
                                "--root",
                                str(project.root),
                                "--dut",
                                dut,
                                "--sim",
                                sim_name,
                                "--stamp",
                                str(stamp),
                            ]
                        ),
                        description=f"cocotb {sim_name}: {test_module} [{dut}] -> {results_xml}",
                    )
                )
                stamps.append(str(stamp))
            alias = f"test-smoke-{sim_name}"
            aliases.append(NinjaAlias(alias, tuple(stamps)))
            results.append(
                TargetResult(
                    name=alias,
                    group=None,
                    description=f"cocotb smoke tests under {sim_name}",
                    ready=True,
                    outputs=tuple(stamps),
                    ninja_target=alias,
                )
            )
        else:
            kind = "required" if sim_name == "verilator" else "optional (license-gated)"
            b = _missing_tool_blocker(inv, tool_id, f"{kind} simulator for the cocotb smoke tests")
            assert b is not None
            blockers.append(b)
            results.append(
                TargetResult(
                    name=f"test-smoke-{sim_name}",
                    group=None,
                    description=f"cocotb smoke tests under {sim_name}",
                    ready=False,
                    blockers=tuple(blockers),
                )
            )

    # QEMU smoke run of the built hello (exits 0 via the sifive-test finisher)
    hello = project.hello
    gcc = inv.resolve(ToolId.RISCV_NONE_ELF_GCC)
    qemu = inv.resolve(ToolId.QEMU_SYSTEM_RISCV32)
    sw_stamp = _P("build/test/sw-hello.stamp")
    sw_log = _P("build/test/sw-hello.log")
    sw_blockers: list[Blocker] = []
    if not gcc.found:
        b = _missing_tool_blocker(inv, ToolId.RISCV_NONE_ELF_GCC, "required to build hello.elf for the QEMU run")
        assert b is not None
        sw_blockers.append(b)
    if not qemu.found:
        b = _missing_tool_blocker(inv, ToolId.QEMU_SYSTEM_RISCV32, "required to run the RV32 smoke program")
        assert b is not None
        sw_blockers.append(b)
    if not sw_blockers:
        run = shjoin(
            ["timeout", "10", str(qemu.path), "-nographic", "-M", "virt", "-bios", "none", "-kernel", str(hello.elf)]
        )
        edges.append(
            NinjaEdge(
                rule="QEMU_RUN",
                outputs=(sw_log, sw_stamp),
                implicit=(hello.elf,),
                command=f"{run} > {shq(str(sw_log))} 2>&1 && touch {shq(str(sw_stamp))}",
                description="qemu-system-riscv32 smoke run (hello.elf)",
            )
        )
        aliases.append(NinjaAlias(ALIAS_TEST_SW, (str(sw_stamp),)))
        results.append(
            TargetResult(
                name=ALIAS_TEST_SW,
                group=None,
                description="QEMU riscv32 run of the bare-metal hello",
                ready=True,
                outputs=(str(sw_stamp),),
                ninja_target=ALIAS_TEST_SW,
            )
        )
    else:
        results.append(
            TargetResult(
                name=ALIAS_TEST_SW,
                group=None,
                description="QEMU riscv32 run of the bare-metal hello",
                ready=False,
                outputs=(str(sw_stamp),),
                blockers=tuple(sw_blockers),
            )
        )
    return edges, aliases, results


# ---------------------------------------------------------------------------
# linux: U-Boot (+ kernel) source builds -- blocked on documented decisions
# ---------------------------------------------------------------------------


def _linux(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    uboot_dir = UBOOT.dest
    uboot_fetched = (project.root / str(uboot_dir)).is_dir()
    cross = project.linux.cross_prefix

    blockers: list[Blocker] = []
    blockers.append(
        _decision_blocker(project, DecisionId.ARM_CROSS_TOOLCHAIN, "no CROSS_COMPILE prefix is pinned for the U-Boot build")
    )
    for tool_id in (ToolId.GIT, ToolId.GCC, ToolId.DTC):
        b = _missing_tool_blocker(inv, tool_id, "required by the U-Boot/Linux Kbuild machinery")
        if b is not None:
            blockers.append(b)
    if not uboot_fetched:
        blockers.append(
            Blocker(
                kind=BlockerKind.SOURCE_NOT_FETCHED,
                message=f"pinned U-Boot source ({UBOOT.ref}, {UBOOT.repo}) is not fetched to {uboot_dir}",
                remedy="Run: ingrid sources fetch uboot   (fetching is always explicit)",
            )
        )

    defconfig_target = "uboot-defconfig"
    uboot_target = "uboot"
    kernel_target = "kernel"

    if cross and not blockers:
        # Reachable once the cross-toolchain decision is settled in the
        # configuration: one clear Ninja edge per Kbuild step; Kbuild itself
        # owns its internal source dependencies.
        edges.append(
            NinjaEdge(
                rule="UBOOT_CONFIG",
                outputs=(uboot_dir / ".config",),
                command=shjoin(
                    [
                        "make",
                        "-C",
                        str(uboot_dir),
                        "ARCH=arm",
                        f"CROSS_COMPILE={cross}",
                        project.linux.uboot_defconfig,
                    ]
                ),
                description=f"u-boot {project.linux.uboot_defconfig}",
            )
        )
        edges.append(
            NinjaEdge(
                rule="UBOOT_BUILD",
                outputs=(uboot_dir / "u-boot-with-spl.sfp",),
                inputs=(uboot_dir / ".config",),
                command=shjoin(["make", "-C", str(uboot_dir), "ARCH=arm", f"CROSS_COMPILE={cross}", "u-boot-with-spl.sfp"]),
                description="u-boot-with-spl.sfp (SPL + U-Boot, HPS boot image)",
            )
        )
        aliases.append(NinjaAlias(defconfig_target, (str(uboot_dir / ".config"),)))
        aliases.append(NinjaAlias(uboot_target, (str(uboot_dir / "u-boot-with-spl.sfp"),)))
        results.append(
            TargetResult(
                name=defconfig_target,
                group=TargetId.LINUX,
                description=f"U-Boot {project.linux.uboot_defconfig}",
                ready=True,
                outputs=(str(uboot_dir / ".config"),),
                ninja_target=defconfig_target,
            )
        )
        results.append(
            TargetResult(
                name=uboot_target,
                group=TargetId.LINUX,
                description="U-Boot + SPL image (u-boot-with-spl.sfp)",
                ready=True,
                outputs=(str(uboot_dir / "u-boot-with-spl.sfp"),),
                ninja_target=uboot_target,
            )
        )
    else:
        planned = (
            f"Planned edges (once unblocked): make -C {uboot_dir} ARCH=arm "
            f"CROSS_COMPILE=<decided-prefix> {project.linux.uboot_defconfig} ; "
            "make u-boot-with-spl.sfp  (Kbuild owns its internal dependencies)"
        )
        for name, desc, outs in (
            (defconfig_target, f"U-Boot {project.linux.uboot_defconfig}", (str(uboot_dir / ".config"),)),
            (uboot_target, "U-Boot + SPL image (u-boot-with-spl.sfp)", (str(uboot_dir / "u-boot-with-spl.sfp"),)),
        ):
            results.append(
                TargetResult(
                    name=name,
                    group=TargetId.LINUX,
                    description=desc,
                    ready=False,
                    outputs=outs,
                    blockers=tuple(blockers),
                )
            )

    kernel_blockers: list[Blocker] = [
        _decision_blocker(project, DecisionId.LINUX_KERNEL_SOURCE, "the kernel source repo and reference are not pinned"),
        _decision_blocker(project, DecisionId.ARM_CROSS_TOOLCHAIN, "the kernel build needs the same cross toolchain decision"),
    ]
    results.append(
        TargetResult(
            name=kernel_target,
            group=TargetId.LINUX,
            description="Linux kernel (socfpga_defconfig + FPGA-manager options, docs/05)",
            ready=False,
            outputs=(),
            blockers=tuple(kernel_blockers),
        )
    )
    return edges, aliases, results


# ---------------------------------------------------------------------------
# sd-image: source-built image assembly -- blocked on documented decisions
# ---------------------------------------------------------------------------


def _sd_image(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    cfg = project.sd_image
    blockers: list[Blocker] = []
    for decision_id in cfg.blocks_on:
        blockers.append(_decision_blocker(project, decision_id, "the SD-card image cannot be assembled without it"))
    for tool_id in (
        ToolId.MKIMAGE,
        ToolId.DTC,
        ToolId.SGDISK,
        ToolId.PARTED,
        ToolId.MKFS_VFAT,
        ToolId.MKFS_EXT4,
        ToolId.DD,
        ToolId.MTOOLS,
    ):
        b = _missing_tool_blocker(inv, tool_id, "required by the image assembly")
        if b is not None:
            blockers.append(b)
    if cfg.image_size_mb is None or cfg.boot_part_size_mb is None:
        blockers.append(
            Blocker(
                kind=BlockerKind.MISSING_INPUT,
                message="image and boot-partition sizes are not set (docs settle the 2-partition layout, not sizes)",
                remedy="Pin image sizes in the sd-image configuration once the rootfs is chosen.",
            )
        )
    planned = (
        "Planned pipeline (docs/05): create image (dd) -> partition (sgdisk/parted: "
        f"p1 {cfg.boot_partition_fs} boot, p2 {cfg.root_partition_fs} rootfs) -> mkfs -> "
        "mcopy boot files (u-boot-with-spl.sfp, zImage, socfpga.dtb, u-boot.scr, "
        "soc_system.rbf) -> fill rootfs -> mkimage u-boot.scr"
    )
    blockers.append(Blocker(kind=BlockerKind.NOT_IMPLEMENTED, message=planned, remedy="Blocked until the image decisions are settled; see docs/06."))
    result = TargetResult(
        name="sd-image",
        group=TargetId.SD_IMAGE,
        description="source-built DE10-Nano SD-card image (never the factory image)",
        ready=False,
        outputs=(),
        blockers=tuple(blockers),
    )
    return [], [], [result]


# ---------------------------------------------------------------------------
# manifest assembly
# ---------------------------------------------------------------------------


def _regenerate_edge(project: ProjectConfig, inv) -> NinjaEdge:
    python = inv.resolve(ToolId.PYTHON)
    assert python.path is not None
    deps: list[PurePosixPath] = []
    pkg_dir = project.root / "src" / "ingrid_soc"
    if pkg_dir.is_dir():
        deps.extend(
            _P(str(p.relative_to(project.root)))
            for p in sorted(pkg_dir.rglob("*.py"))
            if "__pycache__" not in p.parts
        )
    for name in ("pyproject.toml", "ingrid.toml", "ingrid.local.toml", "uv.lock"):
        if (project.root / name).is_file():
            deps.append(_P(name))
    return NinjaEdge(
        rule="REGENERATE",
        outputs=(project.ninja_file,),
        implicit=tuple(deps),
        command=shjoin([str(python.path), "-m", "ingrid_soc", "_regenerate"]),
        description="regenerating build/build.ninja (ingrid)",
        restat=True,
    )


_RULES: tuple[NinjaRule, ...] = (
    NinjaRule("REGENERATE", "regenerating build.ninja", generator=True, restat=True),
    NinjaRule("RV32_COMPILE", "RV32 compile $out"),
    NinjaRule("RV32_LINK", "RV32 link $out"),
    NinjaRule("RV32_OBJDUMP", "RV32 disassemble $out"),
    NinjaRule("RV32_OBJCOPY", "RV32 raw image $out"),
    NinjaRule("BIN2HEX", "$$readmemh image $out"),
    NinjaRule("ZIG_BUILD_EXE", "zig cross-build $out"),
    NinjaRule("VERILATOR_LINT", "verilator lint $out"),
    NinjaRule("QUARTUS_PROJECT", "quartus_sh project $out"),
    NinjaRule("QUARTUS_COMPILE", "quartus_sh --flow compile [pool: quartus]"),
    NinjaRule("QUARTUS_RBF", "quartus_cpf rbf $out"),
    NinjaRule("COCOTB_RUN", "cocotb run $out"),
    NinjaRule("QEMU_RUN", "qemu smoke run $out"),
    NinjaRule("UBOOT_CONFIG", "u-boot defconfig $out"),
    NinjaRule("UBOOT_BUILD", "u-boot build $out"),
)

_POOLS: tuple[NinjaPool, ...] = (
    NinjaPool(POOL_QUARTUS, 1),
    NinjaPool(POOL_QUESTA, 1),
)


def build_graph(
    project: ProjectConfig, inv
) -> tuple[NinjaManifest, dict[str, TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    targets: dict[str, TargetResult] = {}

    def collect(parts) -> None:
        nonlocal edges, aliases
        for e, a, results in parts:
            edges.extend(e)
            aliases.extend(a)
            for r in results:
                targets[r.name] = r

    collect((_firmware(project, inv),))
    collect((_soc(project, inv),))
    collect((_tests(project, inv),))
    collect((_linux(project, inv),))
    collect((_sd_image(project, inv),))

    # Group aliases exist only when every member is ready -- a blocked group
    # is reported, never partially built.
    for group, alias_name in ((TargetId.SOC, ALIAS_SOC), (TargetId.FIRMWARE, ALIAS_FIRMWARE)):
        members = [r for r in targets.values() if r.group is group and r.in_group_alias]
        if members and all(r.ready for r in members):
            aliases.append(NinjaAlias(alias_name, tuple(r.name for r in members)))

    edges.append(_regenerate_edge(project, inv))

    ready_groups = [
        alias_name
        for group, alias_name in ((TargetId.SOC, ALIAS_SOC), (TargetId.FIRMWARE, ALIAS_FIRMWARE))
        if any(a.name == alias_name for a in aliases)
    ]

    manifest = NinjaManifest(
        header=(
            "Generated by ingrid_soc " + __version__ + " -- DO NOT EDIT.",
            "Regenerate with: uv run ingrid graph   (or: python -m ingrid_soc _regenerate)",
            "All build outputs are disposable; this file is git-ignored.",
            "Pools: 'quartus' (synthesis) and 'questa' (licensed sim) are single-slot.",
            "Blocked targets are excluded on purpose and reported by 'ingrid graph'.",
        ),
        build_dir=_P("build"),
        pools=_POOLS,
        rules=_RULES,
        edges=tuple(edges),
        aliases=tuple(aliases),
        defaults=tuple(ready_groups),
    )
    return manifest, targets


def group_ready(targets: Mapping[str, TargetResult], group: TargetId) -> bool:
    members = [r for r in targets.values() if r.group is group and r.in_group_alias]
    return bool(members) and all(r.ready for r in members)


def group_blockers(targets: Mapping[str, TargetResult], group: TargetId) -> list[Blocker]:
    out: list[Blocker] = []
    for r in targets.values():
        if r.group is group:
            for b in r.blockers:
                if b not in out:
                    out.append(b)
    return out


def generate(project: ProjectConfig, inv) -> GenerationResult:
    manifest, targets = build_graph(project, inv)
    content = render(manifest)
    out_path = project.root / str(project.ninja_file)
    changed = write_if_changed(out_path, content)
    return GenerationResult(
        path=project.ninja_file,
        changed=changed,
        content=content,
        targets=targets,
        aliases=tuple(a.name for a in manifest.aliases),
        edge_count=len(manifest.edges),
    )
