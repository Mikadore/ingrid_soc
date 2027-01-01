"""Generation of ``build/build.ninja`` from the typed configuration.

The generator assembles typed :class:`NinjaEdge` records from the project
configuration and the resolved tool inventory, renders them through
:mod:`pybuild.ninja.emitter` and writes the manifest only when its
content changed.  Blocked targets (missing tools, unresolved decisions,
unfetched sources) are *reported*, never faked: they are excluded from the
manifest until they become ready, and the CLI shows the exact blockers.

Pools: licensed Questa runs and heavyweight Quartus synthesis each get a
single-slot pool so concurrent invocations cannot fight over one license
or one machine.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import replace
from itertools import chain
from pathlib import Path, PurePosixPath

from pybuild import __version__
from pybuild.config.decisions import DecisionId
from pybuild.config.project import ProjectConfig
from pybuild.ninja.emitter import render, shjoin, shq, write_if_changed
from pybuild.ninja.model import (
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
from pybuild.tools.spec import TargetId, ToolId

_P = PurePosixPath

POOL_QUARTUS = "quartus"
POOL_QUESTA = "questa"
POOL_KBUILD = "kbuild"  # one O= tree per kernel/U-Boot: edges must not race
POOL_VERILATOR_BUILD = "verilator_build"  # bounded C++ compile concurrency

# Simulation-only marker the ingrid_dpram boundary check prefixes to its
# $error message when an unsupported cross-port same-word write collision
# occurs (rtl/ingrid/ingrid_dpram.sv).  The expected-failure Ninja edges
# grep the sim log for it; tests/test_config.py keeps the two sides in sync.
DPRAM_COLLISION_MARKER = "INGRID_DPRAM_COLLISION"

ALIAS_SOC = "soc"
ALIAS_FIRMWARE = "firmware"
ALIAS_LINT = "lint"
ALIAS_LINT_CPP = "lint-cpp"
ALIAS_LINT_CPP_TIDY = "lint-cpp-tidy"
ALIAS_LINT_CPP_FORMAT = "lint-cpp-format"
ALIAS_LINT_CPP_CPPCHECK = "lint-cpp-cppcheck"
ALIAS_BITSTREAM = "bitstream"
ALIAS_RBF = "rbf"
ALIAS_HELLO = "hello"
ALIAS_RV64_BRINGUP = "rv64-bringup"
ALIAS_BOOTLOADER = "bootloader"
ALIAS_PAYLOAD = "payload"
ALIAS_UART_PAYLOAD = "uart-payload"
ALIAS_UMODE_PAYLOAD = "umode-payload"
ALIAS_UART_RX_PROBE = "uart-rx-probe"
ALIAS_DDR_PROOF = "ddr-proof"
ALIAS_INGRID_KERNEL = "ingrid-kernel"
ALIAS_DTB = "dtb"
ALIAS_OPENSBI = "opensbi"
ALIAS_LINUX_RV64 = "linux-rv64"
ALIAS_HPS = "hps"
ALIAS_HPS_SIM = "hps-sim"
ALIAS_HPS_SIM_COSIM = "hps-sim-cosim"
ALIAS_TEST_HPS = "test-hps-rust"
ALIAS_TEST_HPS_SIM = "test-hps-sim"
ALIAS_TEST_HPS_SIM_COSIM = "test-hps-sim-cosim"
ALIAS_LINT_CPP_TIDY_COSIM = "lint-cpp-tidy-cosim"
ALIAS_TEST_KERNEL_HOST = "test-kernel-host"
ALIAS_TEST_SMOKE_VERILATOR = "test-smoke-verilator"
ALIAS_TEST_SMOKE_QUESTA = "test-smoke-questa"
ALIAS_TEST_SW = "test-sw"
ALIAS_DOCS = "docs"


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
# firmware: freestanding Zig images (RV32 hello + RV64 bring-up/boot/payload)
# ---------------------------------------------------------------------------


def _firmware(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    zig = inv.resolve(ToolId.ZIG)
    python = inv.resolve(ToolId.PYTHON)
    assert python.path is not None  # we are running in it
    py = str(python.path)
    blocker = _missing_tool_blocker(
        inv, ToolId.ZIG,
        "required to build and link the freestanding Zig firmware images",
    )
    zig_ready = zig.found

    platform_zig = _P("build/generated/ingrid_platform.zig")
    platform_json = _P("build/generated/ingrid_platform.json")
    check_script = _P("sw/tools/check_rv64i.py")
    views_script = _P("sw/tools/elf_views.py")

    def emit_image(cfg, alias: str, description: str) -> None:
        """Emit the Zig -> ELF/views -> objcopy -> audit -> HEX edge chain."""
        outputs: list[str] = [
            str(cfg.elf), str(cfg.dis), str(cfg.bin),
            str(cfg.map), str(cfg.audit),
        ]
        if cfg.emit_hex:
            outputs.append(str(cfg.hex))
        output_tuple = tuple(outputs)
        if not zig_ready:
            results.append(
                TargetResult(
                    name=alias,
                    group=TargetId.FIRMWARE,
                    description=description,
                    ready=False,
                    outputs=output_tuple,
                    blockers=(blocker,) if blocker is not None else (),
                )
            )
            return

        # Zig compiles and links the whole freestanding image from the source
        # root module. The reusable firmware library is wired as a named
        # module (`--dep firmware`/`-Mfirmware=...`), and the generated
        # platform constants module as `platform` (`--dep platform`).
        # Per-module compile settings reset after every -M, so target/cpu/
        # optimization are repeated for each module. Global flags run from
        # the repository root; the linker script INCLUDEs the generated
        # platform fragment and places .text.entry/.text.handler first.
        global_flags = [
            "-fno-entry",
            "-fno-compiler-rt",
            "-fno-unwind-tables",
            "-fno-strip",
            "-ffunction-sections",
            "-T", str(cfg.linker_script),
            f"-femit-bin={cfg.elf}",
        ]
        per_module = [
            "-target", cfg.target,
            "-mcpu", cfg.cpu,
            "-O", cfg.optimize,
        ]
        if cfg.code_model != "default":
            per_module.append(f"-mcmodel={cfg.code_model}")
        if cfg.library_root is not None:
            module_args = [
                *global_flags,
                *per_module,
                "--dep", "firmware",
                f"-Mroot={cfg.source}",
                *per_module,
                "--dep", "platform",
                f"-Mfirmware={cfg.library_root}",
                *per_module,
                f"-Mplatform={platform_zig}",
            ]
            inputs_for_zig = [
                cfg.source, cfg.linker_script,
                cfg.library_root, *cfg.library_sources, *cfg.generated_inputs,
            ]
        else:
            module_args = [
                *global_flags,
                *per_module,
                f"-Mroot={cfg.source}",
            ]
            inputs_for_zig = [
                cfg.source, cfg.linker_script, *cfg.generated_inputs,
            ]
        # Keep deterministic, duplicate-free explicit Ninja inputs.
        zig_inputs = tuple(dict.fromkeys(
            item for item in inputs_for_zig if item is not None
        ))
        edges.append(
            NinjaEdge(
                rule="ZIG_IMAGE",
                outputs=(cfg.elf,),
                inputs=zig_inputs,
                command=(
                    f"mkdir -p {shq(str(cfg.build_dir))} && "
                    + shjoin([str(zig.path), "build-exe", *module_args])
                ),
                description=(
                    f"zig link {cfg.name} ({cfg.target}, {cfg.cpu}, "
                    f"ReleaseSmall) -> {cfg.elf}"
                ),
            )
        )

        # Deterministic disassembly/map views plus a strict region check.
        # Both files come from one Python invocation and stay independent of
        # xPack GCC/Rust objdump/map tools.
        end_symbols = {
            "payload": "_payload_end",
            "bootloader": "_bootloader_end",
            "bringup": None,
            "hello": "_stack_top",
        }
        end_symbol = end_symbols.get(cfg.audit_kind)
        views_args = [
            "--elf", str(cfg.elf),
            "--dis", str(cfg.dis),
            "--map", str(cfg.map),
            "--region-name", cfg.region_name,
            "--region-base", hex(cfg.region_base) if cfg.region_base is not None else "0x0",
            "--region-size", hex(cfg.region_size) if cfg.region_size is not None else "0x0",
        ]
        if end_symbol is not None:
            views_args += ["--end-symbol", end_symbol]
        edges.append(
            NinjaEdge(
                rule="ELF_VIEWS",
                outputs=(cfg.dis, cfg.map),
                inputs=(cfg.elf,),
                implicit=(views_script, check_script),
                command=shjoin([py, str(views_script), *views_args]),
                description=f"ELF dis/map views + region check for {cfg.name}",
            )
        )

        # Raw image via Zig's own objcopy (no GCC/binutils sibling needed).
        edges.append(
            NinjaEdge(
                rule="ZIG_OBJCOPY",
                outputs=(cfg.bin,),
                inputs=(cfg.elf,),
                command=shjoin(
                    [str(zig.path), "objcopy", "-O", "binary", str(cfg.elf), str(cfg.bin)]
                ),
                description=f"zig objcopy binary image {cfg.bin}",
            )
        )

        # Final instruction audit: linked ELF + raw binary against the core's
        # implemented RV32/RV64 base + documented Zicsr/MRET/WFI subset, plus
        # startup/linker/region checks.
        audit_tmp = str(cfg.audit) + ".tmp"
        audit_args = [
            py, str(check_script),
            "--elf", str(cfg.elf),
            "--bin", str(cfg.bin),
            "--platform-json", str(platform_json),
        ]
        if cfg.audit_kind:
            audit_args += ["--kind", cfg.audit_kind]
        edges.append(
            NinjaEdge(
                rule="RV64_AUDIT",
                outputs=(cfg.audit,),
                inputs=(cfg.elf, cfg.bin, platform_json),
                implicit=(check_script,),
                command=(
                    f"rm -f {shq(str(cfg.audit))} {shq(audit_tmp)} && "
                    f"{shjoin(audit_args)} > {shq(audit_tmp)} && "
                    f"mv {shq(audit_tmp)} {shq(str(cfg.audit))}"
                ),
                description=f"ISA audit {cfg.audit}",
            )
        )

        # Optional Intel HEX / readmemh initialization view.
        if cfg.emit_hex:
            hex_args = [
                py, str(cfg.bin2hex),
                str(cfg.bin), str(cfg.hex),
                "--word-bytes", str(cfg.hex_word_bytes),
                "--format", cfg.hex_format,
                "--base", cfg.hex_base,
            ]
            if cfg.hex_max_bytes is not None:
                hex_args += ["--max-bytes", str(cfg.hex_max_bytes)]
            if cfg.hex_pad_words is not None:
                hex_args += ["--pad-words", str(cfg.hex_pad_words)]
            edges.append(
                NinjaEdge(
                    rule="BIN2HEX",
                    outputs=(cfg.hex,),
                    inputs=(cfg.bin,),
                    implicit=(cfg.bin2hex,),
                    command=shjoin(hex_args),
                    description=f"{cfg.hex_format} initialization image {cfg.hex}",
                )
            )

        aliases.append(NinjaAlias(alias, output_tuple))
        results.append(
            TargetResult(
                name=alias,
                group=TargetId.FIRMWARE,
                description=description,
                ready=True,
                outputs=output_tuple,
                ninja_target=alias,
            )
        )

    emit_image(
        project.hello,
        ALIAS_HELLO,
        "RV32I bare-metal Zig hello (ELF/dis/binary/map/audit + readmemh HEX)",
    )
    emit_image(
        project.rv64_bringup,
        ALIAS_RV64_BRINGUP,
        "RV64I bare-metal Zig bring-up program (ELF/dis/binary/map/audit)",
    )
    emit_image(
        project.bootloader,
        ALIAS_BOOTLOADER,
        "RV64I Zig HPS bootloader (ELF/dis/binary/map/audit + Quartus init HEX)",
    )
    emit_image(
        project.payload,
        ALIAS_PAYLOAD,
        "RV64I Zig example payload (ELF/dis/binary/map/audit + HEX)",
    )
    emit_image(
        project.uart_payload,
        ALIAS_UART_PAYLOAD,
        "Zig fabric-UART demo payload (ELF/dis/binary/map/audit)",
    )
    emit_image(
        project.umode_payload,
        ALIAS_UMODE_PAYLOAD,
        "Zig U-mode + PMP smoke payload (ELF/dis/binary/map/audit)",
    )
    if project.uart_rx_probe is not None:
        emit_image(
            project.uart_rx_probe,
            ALIAS_UART_RX_PROBE,
            "Minimal polled Zig UART RX probe (ELF/dis/binary/map/audit)",
        )
    if project.ddr_proof is not None:
        emit_image(
            project.ddr_proof,
            ALIAS_DDR_PROOF,
            "RV64I Zig >128 KiB DDR3 proof payload (ELF/dis/binary/map/audit)",
        )

    if project.kernel is not None:
        kcfg = project.kernel
        has_opensbi_kernel = (
            kcfg.opensbi_elf is not None
            and kcfg.opensbi_dis is not None
            and kcfg.opensbi_bin is not None
            and kcfg.opensbi_map is not None
            and kcfg.opensbi_audit is not None
            and kcfg.opensbi_region_base is not None
            and kcfg.opensbi_region_size is not None
        )
        k_outputs_list = [
            str(kcfg.elf),
            str(kcfg.dis),
            str(kcfg.bin),
            str(kcfg.map),
            str(kcfg.audit),
        ]
        if has_opensbi_kernel:
            k_outputs_list.extend([
                str(kcfg.opensbi_elf),
                str(kcfg.opensbi_dis),
                str(kcfg.opensbi_bin),
                str(kcfg.opensbi_map),
                str(kcfg.opensbi_audit),
            ])
        k_outputs = tuple(k_outputs_list)
        if not zig_ready:
            results.append(
                TargetResult(
                    name=ALIAS_INGRID_KERNEL,
                    group=TargetId.FIRMWARE,
                    description=(
                        "Standalone RV64IM Zig kernel project "
                        "(ELF/dis/binary/map/audit)"
                    ),
                    ready=False,
                    outputs=k_outputs,
                    blockers=(blocker,) if blocker is not None else (),
                )
            )
        else:
            extra_kernel_inputs = (
                (kcfg.opensbi_linker_script,)
                if kcfg.opensbi_linker_script is not None
                else ()
            )
            kernel_inputs = tuple(dict.fromkeys((
                kcfg.build_zig,
                kcfg.build_zon,
                kcfg.linker_script,
                *extra_kernel_inputs,
                *kcfg.sources,
                *kcfg.generated_inputs,
            )))
            zig_build_cmd = shjoin([
                str(zig.path),
                "build",
                "--cache-dir", str(_P("..") / kcfg.zig_cache_dir),
                "--prefix", str(_P("..") / kcfg.zig_prefix_dir),
                f"-Doptimize={kcfg.optimize}",
                "-Dplatform_zig=../build/generated/ingrid_platform.zig",
            ])
            elf_outputs = (
                (kcfg.elf, kcfg.opensbi_elf)
                if has_opensbi_kernel and kcfg.opensbi_elf is not None
                else (kcfg.elf,)
            )
            copy_cmds = [
                f"cp {shq(str(kcfg.zig_prefix_dir / 'bin' / f'{kcfg.artifact}.elf'))} "
                f"{shq(str(kcfg.elf))}"
            ]
            if has_opensbi_kernel and kcfg.opensbi_elf is not None:
                copy_cmds.append(
                    f"cp {shq(str(kcfg.zig_prefix_dir / 'bin' / f'{kcfg.opensbi_artifact}.elf'))} "
                    f"{shq(str(kcfg.opensbi_elf))}"
                )
            edges.append(
                NinjaEdge(
                    rule="ZIG_KERNEL",
                    outputs=elf_outputs,
                    inputs=kernel_inputs,
                    command=(
                        f"mkdir -p {shq(str(kcfg.build_dir))} && "
                        f"(cd {shq(str(kcfg.project_dir))} && {zig_build_cmd}) && "
                        + " && ".join(copy_cmds)
                    ),
                    description=(
                        f"zig build {kcfg.name} ({kcfg.target}, {kcfg.isa}, "
                        f"{kcfg.optimize}) -> {kcfg.elf}"
                    ),
                )
            )
            edges.append(
                NinjaEdge(
                    rule="ELF_VIEWS",
                    outputs=(kcfg.dis, kcfg.map),
                    inputs=(kcfg.elf,),
                    implicit=(views_script, check_script),
                    command=shjoin([
                        py, str(views_script),
                        "--elf", str(kcfg.elf),
                        "--dis", str(kcfg.dis),
                        "--map", str(kcfg.map),
                        "--region-name", kcfg.region_name,
                        "--region-base", hex(kcfg.region_base),
                        "--region-size", hex(kcfg.region_size),
                        "--end-symbol", "_kernel_end",
                        "--isa", kcfg.isa,
                    ]),
                    description=f"ELF dis/map views + region check for {kcfg.name}",
                )
            )
            edges.append(
                NinjaEdge(
                    rule="ZIG_OBJCOPY",
                    outputs=(kcfg.bin,),
                    inputs=(kcfg.elf,),
                    command=shjoin([
                        str(zig.path), "objcopy", "-O", "binary",
                        str(kcfg.elf), str(kcfg.bin),
                    ]),
                    description=f"zig objcopy binary image {kcfg.bin}",
                )
            )
            audit_tmp = str(kcfg.audit) + ".tmp"
            edges.append(
                NinjaEdge(
                    rule="RV64_AUDIT",
                    outputs=(kcfg.audit,),
                    inputs=(kcfg.elf, kcfg.bin, platform_json),
                    implicit=(check_script,),
                    command=(
                        f"rm -f {shq(str(kcfg.audit))} {shq(audit_tmp)} && "
                        + shjoin([
                            py, str(check_script),
                            "--elf", str(kcfg.elf),
                            "--bin", str(kcfg.bin),
                            "--platform-json", str(platform_json),
                            "--kind", "kernel",
                            "--isa", kcfg.isa,
                        ])
                        + f" > {shq(audit_tmp)} && mv {shq(audit_tmp)} {shq(str(kcfg.audit))}"
                    ),
                    description=f"ISA audit ({kcfg.isa}) {kcfg.audit}",
                )
            )
            if (
                has_opensbi_kernel
                and kcfg.opensbi_elf is not None
                and kcfg.opensbi_dis is not None
                and kcfg.opensbi_bin is not None
                and kcfg.opensbi_map is not None
                and kcfg.opensbi_audit is not None
                and kcfg.opensbi_region_base is not None
                and kcfg.opensbi_region_size is not None
            ):
                edges.append(
                    NinjaEdge(
                        rule="ELF_VIEWS",
                        outputs=(kcfg.opensbi_dis, kcfg.opensbi_map),
                        inputs=(kcfg.opensbi_elf,),
                        implicit=(views_script, check_script),
                        command=shjoin([
                            py, str(views_script),
                            "--elf", str(kcfg.opensbi_elf),
                            "--dis", str(kcfg.opensbi_dis),
                            "--map", str(kcfg.opensbi_map),
                            "--region-name", kcfg.region_name,
                            "--region-base", hex(kcfg.opensbi_region_base),
                            "--region-size", hex(kcfg.opensbi_region_size),
                            "--end-symbol", "_kernel_end",
                            "--isa", kcfg.isa,
                        ]),
                        description=f"ELF dis/map views + region check for {kcfg.name} (opensbi)",
                    )
                )
                edges.append(
                    NinjaEdge(
                        rule="ZIG_OBJCOPY",
                        outputs=(kcfg.opensbi_bin,),
                        inputs=(kcfg.opensbi_elf,),
                        command=shjoin([
                            str(zig.path), "objcopy", "-O", "binary",
                            str(kcfg.opensbi_elf), str(kcfg.opensbi_bin),
                        ]),
                        description=f"zig objcopy binary image {kcfg.opensbi_bin}",
                    )
                )
                opensbi_audit_tmp = str(kcfg.opensbi_audit) + ".tmp"
                edges.append(
                    NinjaEdge(
                        rule="RV64_AUDIT",
                        outputs=(kcfg.opensbi_audit,),
                        inputs=(kcfg.opensbi_elf, kcfg.opensbi_bin, platform_json),
                        implicit=(check_script,),
                        command=(
                            f"rm -f {shq(str(kcfg.opensbi_audit))} {shq(opensbi_audit_tmp)} && "
                            + shjoin([
                                py, str(check_script),
                                "--elf", str(kcfg.opensbi_elf),
                                "--bin", str(kcfg.opensbi_bin),
                                "--platform-json", str(platform_json),
                                "--kind", "kernel-opensbi",
                                "--isa", kcfg.isa,
                            ])
                            + f" > {shq(opensbi_audit_tmp)} && mv {shq(opensbi_audit_tmp)} {shq(str(kcfg.opensbi_audit))}"
                        ),
                        description=f"ISA audit ({kcfg.isa}, opensbi) {kcfg.opensbi_audit}",
                    )
                )
            aliases.append(NinjaAlias(ALIAS_INGRID_KERNEL, k_outputs))
            results.append(
                TargetResult(
                    name=ALIAS_INGRID_KERNEL,
                    group=TargetId.FIRMWARE,
                    description=(
                        "Standalone RV64IM Zig kernel project "
                        "(ELF/dis/binary/map/audit)"
                    ),
                    ready=True,
                    outputs=k_outputs,
                    ninja_target=ALIAS_INGRID_KERNEL,
                )
            )

    if project.opensbi is not None:
        ocfg = project.opensbi
        # --- Device Tree Blob (`build/generated/ingrid.dts` -> `.dtb`) ---
        host_dtc = inv.resolve_host(ToolId.DTC)
        container = inv.resolve(ToolId.CONTAINER_IMAGE)
        if host_dtc.found:
            dtc_cmd = shjoin([
                *host_dtc.argv(),
                "-I", "dts",
                "-O", "dtb",
                "-o", str(ocfg.dtb),
                str(ocfg.dts),
            ])
            edges.append(
                NinjaEdge(
                    rule="DTC_COMPILE",
                    outputs=(ocfg.dtb,),
                    inputs=(ocfg.dts,),
                    command=dtc_cmd,
                    description=f"dtc compile {ocfg.dts} -> {ocfg.dtb}",
                )
            )
            aliases.append(NinjaAlias(ALIAS_DTB, (str(ocfg.dtb),)))
            results.append(
                TargetResult(
                    name=ALIAS_DTB,
                    group=TargetId.FIRMWARE,
                    description="Ingrid SoC Flattened Device Tree blob (ingrid.dtb)",
                    ready=True,
                    in_group_alias=False,
                    outputs=(str(ocfg.dtb),),
                    ninja_target=ALIAS_DTB,
                )
            )
        elif container.found:
            dtc_cmd = _container_run(project, inv, [
                "dtc", "-I", "dts", "-O", "dtb",
                "-o", f"/work/{ocfg.dtb}", f"/work/{ocfg.dts}",
            ])
            edges.append(
                NinjaEdge(
                    rule="DTC_COMPILE",
                    outputs=(ocfg.dtb,),
                    inputs=(ocfg.dts,),
                    implicit=(project.image.container_stamp,),
                    command=dtc_cmd,
                    description=f"dtc compile (container) {ocfg.dts} -> {ocfg.dtb}",
                )
            )
            aliases.append(NinjaAlias(ALIAS_DTB, (str(ocfg.dtb),)))
            results.append(
                TargetResult(
                    name=ALIAS_DTB,
                    group=TargetId.FIRMWARE,
                    description="Ingrid SoC Flattened Device Tree blob (ingrid.dtb)",
                    ready=True,
                    in_group_alias=False,
                    outputs=(str(ocfg.dtb),),
                    ninja_target=ALIAS_DTB,
                )
            )
        else:
            dtc_blocker = _missing_tool_blocker(
                inv, ToolId.DTC,
                "required to compile build/generated/ingrid.dts -> ingrid.dtb",
            )
            results.append(
                TargetResult(
                    name=ALIAS_DTB,
                    group=TargetId.FIRMWARE,
                    description="Ingrid SoC Flattened Device Tree blob (ingrid.dtb)",
                    ready=False,
                    in_group_alias=False,
                    outputs=(str(ocfg.dtb),),
                    blockers=(dtc_blocker,) if dtc_blocker is not None else (),
                )
            )

        # --- Pinned OpenSBI platform/generic (`fw_jump.elf` / `.bin` / audit) ---
        osbi_outputs = (str(ocfg.elf), str(ocfg.bin), str(ocfg.audit))
        osbi_src = project.source(ocfg.source_name)
        riscv_gcc = inv.resolve(ToolId.RISCV_NONE_ELF_GCC)
        osbi_blockers: list[Blocker] = []
        if not riscv_gcc.found or riscv_gcc.path is None:
            b = _missing_tool_blocker(
                inv, ToolId.RISCV_NONE_ELF_GCC,
                "required to compile OpenSBI platform/generic (RV64IMAC)",
            )
            if b is not None:
                osbi_blockers.append(b)
        if not zig_ready or zig.path is None:
            if blocker is not None:
                osbi_blockers.append(blocker)
        if not (project.root / str(osbi_src.dest)).is_dir():
            osbi_blockers.append(
                Blocker(
                    kind=BlockerKind.SOURCE_NOT_FETCHED,
                    message=(
                        f"pinned OpenSBI source ({osbi_src.ref}, {osbi_src.repo}) "
                        f"is not fetched to {osbi_src.dest}"
                    ),
                    remedy="Run: uv run ingrid sources fetch --source opensbi",
                )
            )

        if osbi_blockers:
            results.append(
                TargetResult(
                    name=ALIAS_OPENSBI,
                    group=TargetId.FIRMWARE,
                    description=(
                        "Pinned OpenSBI platform/generic fw_jump "
                        "(ELF/binary/sign-extension audit)"
                    ),
                    ready=False,
                    in_group_alias=False,
                    outputs=osbi_outputs,
                    blockers=tuple(osbi_blockers),
                )
            )
        else:
            gcc_str = str(riscv_gcc.path)
            cross_prefix = gcc_str[:-3] if gcc_str.endswith("gcc") else f"{gcc_str}-"
            osbi_inputs = (
                _source_stamp_path(osbi_src),
                ocfg.build_script,
                ocfg.patch_file,
                ocfg.defconfig,
                *ocfg.drivers,
            )
            edges.append(
                NinjaEdge(
                    rule="OPENSBI_BUILD",
                    outputs=(ocfg.elf, ocfg.bin),
                    inputs=osbi_inputs,
                    command=shjoin([
                        py, str(ocfg.build_script),
                        "--upstream-src", str(osbi_src.dest),
                        "--overlay-dir", str(ocfg.overlay_dir),
                        "--build-dir", str(ocfg.build_dir),
                        "--cross-compile", cross_prefix,
                        "--zig", str(zig.path),
                        "--out-elf", str(ocfg.elf),
                        "--out-bin", str(ocfg.bin),
                        "--fw-text-start", hex(ocfg.fw_text_start),
                        "--fw-jump-addr", hex(ocfg.fw_jump_addr),
                        "--fw-jump-fdt-addr", hex(ocfg.fw_jump_fdt_addr),
                        "--platform-isa", ocfg.platform_isa,
                    ]),
                    description=(
                        f"build OpenSBI platform/generic ({ocfg.platform_isa}) -> {ocfg.bin}"
                    ),
                )
            )
            osbi_audit_tmp = str(ocfg.audit) + ".tmp"
            osbi_audit_cmd = shjoin([
                py, str(ocfg.audit_script),
                "--elf", str(ocfg.elf),
                "--bin", str(ocfg.bin),
                "--repo-root", str(project.root),
                "--fw-text-start", hex(ocfg.fw_text_start),
                "--fw-jump-addr", hex(ocfg.fw_jump_addr),
                "--fw-jump-fdt-addr", hex(ocfg.fw_jump_fdt_addr),
                "--ddr-end", hex(project.platform_map.ddr_core.end),
            ])
            edges.append(
                NinjaEdge(
                    rule="OPENSBI_AUDIT",
                    outputs=(ocfg.audit,),
                    inputs=(ocfg.elf, ocfg.bin),
                    implicit=(ocfg.audit_script, check_script),
                    command=(
                        f"rm -f {shq(str(ocfg.audit))} {shq(osbi_audit_tmp)} && "
                        f"{osbi_audit_cmd} > {shq(osbi_audit_tmp)} && "
                        f"mv {shq(osbi_audit_tmp)} {shq(str(ocfg.audit))}"
                    ),
                    description=f"audit OpenSBI ELF/sign-extension/PMP -> {ocfg.audit}",
                )
            )
            aliases.append(NinjaAlias(ALIAS_OPENSBI, osbi_outputs))
            results.append(
                TargetResult(
                    name=ALIAS_OPENSBI,
                    group=TargetId.FIRMWARE,
                    description=(
                        "Pinned OpenSBI platform/generic fw_jump "
                        "(ELF/binary/sign-extension audit)"
                    ),
                    ready=True,
                    in_group_alias=False,
                    outputs=osbi_outputs,
                    ninja_target=ALIAS_OPENSBI,
                )
            )

    if project.linux_rv64 is not None:
        lcfg = project.linux_rv64
        l_outputs = (
            str(lcfg.dts),
            str(lcfg.dtb),
            str(lcfg.image),
            str(lcfg.vmlinux),
            str(lcfg.busybox),
            str(lcfg.audit),
        )
        br_src = project.source(lcfg.source_name)
        host_dtc = inv.resolve_host(ToolId.DTC)
        container = inv.resolve(ToolId.CONTAINER_IMAGE)
        l_blockers: list[Blocker] = []
        if not host_dtc.found and not container.found:
            b = _missing_tool_blocker(
                inv,
                ToolId.DTC,
                "required to compile build/linux-rv64/ingrid-linux.dts -> ingrid-linux.dtb",
            )
            if b is not None:
                l_blockers.append(b)
        if not (project.root / str(br_src.dest)).is_dir():
            l_blockers.append(
                Blocker(
                    kind=BlockerKind.SOURCE_NOT_FETCHED,
                    message=(
                        f"pinned Buildroot source ({br_src.ref}, {br_src.repo}) "
                        f"is not fetched to {br_src.dest}"
                    ),
                    remedy="Run: uv run ingrid sources fetch --source buildroot",
                )
            )

        if l_blockers:
            results.append(
                TargetResult(
                    name=ALIAS_LINUX_RV64,
                    group=TargetId.FIRMWARE,
                    description=(
                        "Buildroot LTS + Linux 6.12 LTS soft-float RV64IMAC "
                        "(Image + embedded BusyBox initramfs + DTB + audit)"
                    ),
                    ready=False,
                    in_group_alias=False,
                    outputs=l_outputs,
                    blockers=tuple(l_blockers),
                )
            )
        else:
            edges.append(
                NinjaEdge(
                    rule="LINUX_RV64_DTS",
                    outputs=(lcfg.dts,),
                    inputs=(lcfg.dts_script, _P("build.py"), _P("pybuild/config/platform_map.py")),
                    command=shjoin([
                        py,
                        str(lcfg.dts_script),
                        "--root",
                        ".",
                        "--out",
                        str(lcfg.dts),
                    ]),
                    description=f"render Linux 6.12 DTS -> {lcfg.dts}",
                )
            )
            if host_dtc.found:
                edges.append(
                    NinjaEdge(
                        rule="DTC_COMPILE",
                        outputs=(lcfg.dtb,),
                        inputs=(lcfg.dts,),
                        command=shjoin([
                            *host_dtc.argv(),
                            "-I", "dts",
                            "-O", "dtb",
                            "-o", str(lcfg.dtb),
                            str(lcfg.dts),
                        ]),
                        description=f"dtc compile {lcfg.dts} -> {lcfg.dtb}",
                    )
                )
            else:
                edges.append(
                    NinjaEdge(
                        rule="DTC_COMPILE",
                        outputs=(lcfg.dtb,),
                        inputs=(lcfg.dts,),
                        implicit=(project.image.container_stamp,),
                        command=_container_run(
                            project,
                            inv,
                            [
                                "dtc",
                                "-I", "dts",
                                "-O", "dtb",
                                "-o", f"/work/{lcfg.dtb}",
                                f"/work/{lcfg.dts}",
                            ],
                        ),
                        description=f"dtc compile (container) {lcfg.dts} -> {lcfg.dtb}",
                    )
                )

            edges.append(
                NinjaEdge(
                    rule="LINUX_RV64_BUILD",
                    outputs=(lcfg.image, lcfg.vmlinux, lcfg.busybox),
                    inputs=(_source_stamp_path(br_src), lcfg.build_script, *lcfg.inputs),
                    pool=POOL_KBUILD,
                    command=shjoin([
                        py,
                        str(lcfg.build_script),
                        "--buildroot-src", str(br_src.dest),
                        "--external-dir", str(lcfg.external_dir),
                        "--build-dir", str(lcfg.build_dir),
                        "--dl-dir", str(lcfg.dl_dir),
                        "--defconfig", lcfg.defconfig,
                        "--out-image", str(lcfg.image),
                        "--out-vmlinux", str(lcfg.vmlinux),
                        "--out-busybox", str(lcfg.busybox),
                    ]),
                    description=(
                        f"build Buildroot RV64IMAC Linux 6.12 + BusyBox initramfs -> {lcfg.image}"
                    ),
                )
            )

            audit_tmp = str(lcfg.audit) + ".tmp"
            audit_cmd = shjoin([
                py,
                str(lcfg.audit_script),
                "--image", str(lcfg.image),
                "--vmlinux", str(lcfg.vmlinux),
                "--busybox", str(lcfg.busybox),
                "--dtb", str(lcfg.dtb),
                "--target-dir", str(lcfg.build_dir / "out" / "target"),
                "--max-image-bytes", str(lcfg.max_image_bytes),
                "--jump-addr", hex(lcfg.jump_addr),
                "--ddr-end", hex(lcfg.ddr_end),
            ])
            edges.append(
                NinjaEdge(
                    rule="LINUX_RV64_AUDIT",
                    outputs=(lcfg.audit,),
                    inputs=(lcfg.image, lcfg.vmlinux, lcfg.busybox, lcfg.dtb),
                    implicit=(lcfg.audit_script,),
                    command=(
                        f"rm -f {shq(str(lcfg.audit))} {shq(audit_tmp)} && "
                        f"{audit_cmd} > {shq(audit_tmp)} && "
                        f"mv {shq(audit_tmp)} {shq(str(lcfg.audit))}"
                    ),
                    description=f"audit RV64IMAC Linux Image/vmlinux/BusyBox/DTB -> {lcfg.audit}",
                )
            )
            aliases.append(NinjaAlias(ALIAS_LINUX_RV64, l_outputs))
            results.append(
                TargetResult(
                    name=ALIAS_LINUX_RV64,
                    group=TargetId.FIRMWARE,
                    description=(
                        "Buildroot LTS + Linux 6.12 LTS soft-float RV64IMAC "
                        "(Image + embedded BusyBox initramfs + DTB + audit)"
                    ),
                    ready=True,
                    in_group_alias=False,
                    outputs=l_outputs,
                    ninja_target=ALIAS_LINUX_RV64,
                )
            )
    return edges, aliases, results


# ---------------------------------------------------------------------------
# HPS userspace: Rust boundary library/CLI cross-build
# ---------------------------------------------------------------------------


def _hps(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    cargo = inv.resolve(ToolId.CARGO)
    cfg = project.hps

    if cargo.found:
        build_cmd = shjoin(
            [
                str(cargo.path),
                "build",
                "--release",
                "--locked",
                "--manifest-path",
                str(cfg.manifest),
                "--target",
                cfg.target,
                "--target-dir",
                str(cfg.cargo_dir),
                "--bin",
                "ingrid-hps",
            ]
        )
        command = (
            f"rm -f {shq(str(cfg.out))} && {build_cmd} && "
            f"cp {shq(str(cfg.cargo_out))} {shq(str(cfg.out))}"
        )
        edges.append(
            NinjaEdge(
                rule="CARGO_BUILD",
                outputs=(cfg.out,),
                inputs=(
                    cfg.manifest,
                    cfg.lockfile,
                    *cfg.sources,
                    *cfg.generated_inputs,
                ),
                command=command,
                description=f"cargo cross-build {cfg.out} ({cfg.target})",
            )
        )
        results.append(
            TargetResult(
                name=ALIAS_HPS,
                group=TargetId.HPS,
                description=f"HPS Rust library/CLI cross-build ({cfg.target})",
                ready=True,
                outputs=(str(cfg.out),),
                ninja_target=ALIAS_HPS,
            )
        )
    else:
        blocker = _missing_tool_blocker(
            inv, ToolId.CARGO, "required to cross-build the Rust HPS library/CLI"
        )
        assert blocker is not None
        results.append(
            TargetResult(
                name=ALIAS_HPS,
                group=TargetId.HPS,
                description=f"HPS Rust library/CLI cross-build ({cfg.target})",
                ready=False,
                outputs=(str(cfg.out),),
                blockers=(blocker,),
            )
        )
    return edges, aliases, results


# ---------------------------------------------------------------------------
# Spade: compile the shell to generated Verilog
# ---------------------------------------------------------------------------


def _spade(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    """Compile the root Swim project to ignored SystemVerilog under build/."""
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    swim = inv.resolve(ToolId.SWIM)
    python = inv.resolve(ToolId.PYTHON)
    cfg = project.spade
    output = cfg.generated_verilog

    if swim.found:
        spade_ops_src = project.root / "pybuild" / "spade_ops.py"
        spade_ops_dep = (
            (_P("pybuild/spade_ops.py"),) if spade_ops_src.is_file() else ()
        )
        edges.append(
            NinjaEdge(
                rule="SPADE_BUILD",
                outputs=(output,),
                inputs=(cfg.swim_config, cfg.compiler_lock, *cfg.sources),
                implicit=spade_ops_dep,
                # The repository root IS the Swim project: run swim there so
                # it builds into the root build/ directory (build/spade.sv).
                # The wrapper adds a portable spadec compiler cache when
                # available; without a cache it is a transparent swim build.
                command=shjoin([
                    *(
                        [str(python.path), "-m", "pybuild.spade_ops", "--root", str(project.root)]
                        if python.found
                        else []
                    ),
                    "--swim",
                    str(swim.path),
                    "build",
                ]) if python.found else shjoin([str(swim.path), "build"]),
                description=f"swim build {cfg.top} -> {output}",
            )
        )
        results.append(
            TargetResult(
                name="spade",
                group=TargetId.SPADE,
                description=f"Spade compiler output ({cfg.top})",
                ready=True,
                outputs=(str(output),),
                ninja_target="spade",
            )
        )
        committed = cfg.committed_verilog
        if committed is not None:
            # `swim build` rewrites build/spade.sv and swim.lock on every
            # invocation (even when it reports "up to date", the Verilog is
            # re-stamped just before the lock), so a direct dependency on
            # build/spade.sv would re-run the whole downstream chain every
            # time.  Downstream edges that must survive that churn take
            # this content-committed snapshot instead: cmp+cp only rewrites
            # it when the Spade output really changed, and restat keeps it
            # clean when the copy was skipped.
            edges.append(
                NinjaEdge(
                    rule="SPADE_COMMIT",
                    outputs=(committed,),
                    inputs=(output,),
                    command=(f"cmp -s {shq(str(output))} {shq(str(committed))} "
                             f"|| cp {shq(str(output))} {shq(str(committed))}"),
                    description=f"commit {output} snapshot -> {committed}",
                )
            )
            results.append(
                TargetResult(
                    name="spade-committed",
                    group=TargetId.SPADE,
                    description=f"Content-committed Spade snapshot ({committed})",
                    ready=True,
                    outputs=(str(committed),),
                    ninja_target=str(committed),
                )
            )
        if python.found:
            scoped_input = cfg.committed_verilog or cfg.generated_verilog
            edges.append(
                NinjaEdge(
                    rule="SPADE_QUARTUS",
                    outputs=(cfg.quartus_verilog,),
                    inputs=(scoped_input, _P("pybuild/spade_verilog.py")),
                    command=shjoin(
                        [
                            str(python.path),
                            "-m",
                            "pybuild.spade_verilog",
                            "--source",
                            str(scoped_input),
                            "--output",
                            str(cfg.quartus_verilog),
                        ]
                    ),
                    description=(
                        "flatten Spade scoped module names for Quartus -> "
                        f"{cfg.quartus_verilog}"
                    ),
                    restat=True,
                )
            )
    else:
        blocker = _missing_tool_blocker(inv, ToolId.SWIM, "required to compile the Spade workspace")
        assert blocker is not None
        results.append(
            TargetResult(
                name="spade",
                group=TargetId.SPADE,
                description=f"Spade compiler output ({cfg.top})",
                ready=False,
                outputs=(str(output),),
                blockers=(blocker,),
            )
        )
    return edges, aliases, results


# ---------------------------------------------------------------------------
# soc: RTL lint + Quartus project/compile/rbf + (blocked) QSys platform
# ---------------------------------------------------------------------------


def _soc(
    project: ProjectConfig, inv, flist_registry: set[str] | None = None
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    flist_registry = flist_registry if flist_registry is not None else set()
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    verilator = inv.resolve(ToolId.VERILATOR)
    bender = inv.resolve(ToolId.BENDER)
    quartus_sh = inv.resolve(ToolId.QUARTUS_SH)
    quartus_cpf = inv.resolve(ToolId.QUARTUS_CPF)
    qsys_script = inv.resolve(ToolId.QSYS_SCRIPT)
    qsys_generate = inv.resolve(ToolId.QSYS_GENERATE)
    swim = inv.resolve(ToolId.SWIM)
    python = inv.resolve(ToolId.PYTHON)
    # The GHRD image embeds the linked bootloader through the on-chip RAM
    # initialization file (docs/19 section 7), so Zig (which builds and links
    # the freestanding bootloader image) is the hard prerequisite of the
    # QSys/Quartus GHRD variant edges.
    zig = inv.resolve(ToolId.ZIG)
    bootloader_ready = zig.found

    # --- lint (Verilator) ------------------------------------------------
    lint_stamps = {name: _P(f"build/lint/{name}.ok") for name in project.lint_filesets}
    if verilator.found and bender.found:
        for name, stamp in lint_stamps.items():
            fs = project.filesets[name]
            top = name
            target = fs.bender_target or fs.name
            flist = _P(f"build/hdl/{target}.f")
            flist_registry.add(target)
            flist_cmd = shjoin([str(bender.path), "script", "flist", "-t", target])
            edges.append(
                NinjaEdge(
                    rule="BENDER_FLIST",
                    outputs=(flist,),
                    inputs=(_P("Bender.yml"), _P("Bender.lock")),
                    command=f"mkdir -p build/hdl && {flist_cmd} > {shq(str(flist))}",
                    description=f"bender sources {target}",
                )
            )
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
                    "-f",
                    str(flist),
                ]
            )
            edges.append(
                NinjaEdge(
                    rule="VERILATOR_LINT",
                    outputs=(stamp,),
                    inputs=(flist,),
                    implicit=fs.files,
                    command=f"{cmd} && touch {shq(str(stamp))}",
                    description=f"verilator lint {top} (-Wall)",
                )
            )
        aliases.append(NinjaAlias(ALIAS_LINT, tuple(str(s) for s in lint_stamps.values())))
        results.append(
            TargetResult(
                name=ALIAS_LINT,
                group=TargetId.SOC,
                description="Verilator -Wall lint of the RV64 RTL using Bender source sets",
                ready=True,
                outputs=tuple(str(s) for s in lint_stamps.values()),
                ninja_target=ALIAS_LINT,
            )
        )
    else:
        blockers = []
        for tool_id, context in (
            (ToolId.VERILATOR, "required for RTL lint (and the default cocotb simulator)"),
            (ToolId.BENDER, "required to resolve ordered RTL source sets"),
        ):
            b = _missing_tool_blocker(inv, tool_id, context)
            if b is not None:
                blockers.append(b)
        results.append(
            TargetResult(
                name=ALIAS_LINT,
                group=TargetId.SOC,
                description="Verilator -Wall lint of the RV64 core using Bender source sets",
                ready=False,
                blockers=tuple(blockers),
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
                command=shjoin([str(quartus_cpf.path), "-c", "-o", "bitstream_compression=on", inner_sof, inner_rbf]),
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
    # The reviewed GHRD is a separate, opt-in baseline. It does not resolve
    # Ingrid's own future platform map or make the blinky flow depend on HPS.
    # An optional ARCHIVED variant (project.platform_archive_sv) stages the
    # identical GHRD into a separate build directory with the archived
    # hand-written SystemVerilog core twin (rtl/archive/spade_sv/) in place
    # of the generated Spade core HDL, for the historical post-fit Fmax
    # comparison only. It is never part of the default baseline `soc` group.
    # Only the core HDL differs; the staged qsys/qsf/sdc and component
    # metadata are byte-identical copies.
    def emit_ghrd_variant(pd, suffix: str, *, baseline: bool) -> None:
        # suffix is "" for the baseline variant and "-archive-sv" for the
        # archived twin build.
        bd = pd.baseline_build_dir
        qip = bd / pd.baseline_system / "synthesis" / f"{pd.baseline_system}.qip"
        sopc = bd / f"{pd.baseline_system}.sopcinfo"
        sof = bd / "output_files" / f"{pd.baseline_project}.sof"
        staged_sources = tuple(bd / source.relative_to(pd.baseline_source_dir)
                               for source in pd.baseline_sources)
        # The Platform Designer component consumes a Quartus-compatible core
        # HDL copy. For the baseline that is the flattened generated Spade
        # file (its producer uses the content-committed Spade snapshot when
        # configured, so Swim's output restamping does not force a full GHRD
        # build); for the archived twin variant it is the concatenated
        # archived hand-written SystemVerilog core.
        core_verilog = project.spade.quartus_verilog if baseline else pd.core_override_verilog
        override_output = None
        override_staged = None
        if not baseline:
            assert core_verilog is not None
            override_staged = (bd / "ip" / "ingrid_spade_core" / "spade.quartus.sv")
        # Simulation-only wrappers (SimConfig.ip_tests) may bind generated
        # vendor HDL under the Platform Designer build directory (for example
        # the on-chip RAM synthesis module that qsys-generate writes next to
        # the .qip).  The generation edge below declares those files as restat
        # outputs, so they have a producer for clean checkouts and byproduct
        # rewrites do not dirty downstream edges.
        pd_generated_outputs = tuple(sorted({
            source for cfg in project.sim.ip_tests for source in cfg.sources
            if str(source).startswith(str(bd) + "/")
        }))
        # The concatenated core bundle has one producer edge (per variant).
        if not baseline and pd.core_override_sources:
            override_output = _P("build/archive_sv_core/spade.quartus.sv")
            if python.found:
                cat_parts = [shjoin(["mkdir", "-p", str(override_output.parent)])]
                cat_parts.append(
                    "cat " + " ".join(shq(str(project.root / s))
                                      for s in pd.core_override_sources)
                    + f" > {shq(str(override_output))}"
                )
                edges.append(NinjaEdge(
                    rule="ARCHIVE_SV_CORE_BUNDLE",
                    outputs=(override_output,),
                    inputs=pd.core_override_sources,
                    command=" && ".join(cat_parts),
                    description=(
                        "concatenate the ARCHIVED hand-written SystemVerilog "
                        f"core twin for Platform Designer -> {override_output}"
                    ),
                ))
        # Generated component inputs staged next to their consumers (for
        # example the mailbox register-map package rendered from the platform
        # map by the register-map edge).
        extra_staged_pairs = tuple((src, bd / dest) for src, dest in pd.extra_staged)
        # The staged system enables onchip_memory2_0.initMemContent, and
        # ingrid_spade_core_hw.tcl sets ANALYZE_HDL=false (qsys-generate only
        # checks that spade.quartus.sv exists and copies it into submodules/).
        # Decoupling both copies into lightweight post-QSys staging edges means
        # Spade-only and bootloader-only edits skip the ~90s qsys-generate step
        # while QSys regenerations (when .qsys/_hw.tcl/map files change) still
        # re-sync both files immediately via their `qip` input dependency.
        staged_spade_submod = (
            bd / pd.baseline_system / "synthesis" / "submodules" / "spade.sv"
        )
        init_hex_name = f"{pd.baseline_system}_onchip_memory2_0.hex"
        init_hex = (
            bd / pd.baseline_system / "synthesis" / "submodules" / init_hex_name
        )
        # quartus_cdb --update_mif resolves bare INIT_FILE parameters from the
        # Quartus project directory (`bd/`), whereas quartus_map resolves the
        # QIP SOURCE_FILE under `submodules/`. Staging the HEX to both paths
        # keeps full compiles and fast MIF updates in lockstep.
        root_init_hex = bd / init_hex_name
        qsys_stage_dests = (
            *staged_sources,
            *(dest for _, dest in extra_staged_pairs),
        )
        if not baseline and override_staged is not None:
            qsys_stage_dests = (*qsys_stage_dests, override_staged)
        qsys_generated_outputs = (qip, sopc, *pd_generated_outputs)
        qsys_structural_outputs = (
            qip, sopc, *qsys_stage_dests, *pd_generated_outputs,
        )
        qsys_variant_outputs = (
            *qsys_structural_outputs,
            staged_spade_submod,
            init_hex,
            root_init_hex,
        )
        if (qsys_generate.found and swim.found and python.found
                and bootloader_ready):
            # Content-preserving staging: every QSys input (tracked
            # platform/ghrd sources, generated register-map packages and the
            # platform JSON) is copied/patched only when its bytes changed;
            # the digest stamp changes only when an input's content changed.
            # Git checkout/rebase mtime churn therefore no longer re-runs the
            # ~90s qsys-generate step, while any real content edit still does.
            qsys_source = pd.baseline_source_dir / f"{pd.baseline_system}.qsys"
            platform_json = _P("build/generated/ingrid_platform.json")
            qsys_ops_src = project.root / "pybuild" / "qsys_ops.py"
            qsys_stage_src = project.root / "pybuild" / "qsys_stage.py"
            qsys_ops_dep = tuple(
                p for p in (
                    _P("pybuild/qsys_ops.py"),
                    _P("pybuild/qsys_stage.py"),
                )
                if (project.root / str(p)).is_file()
            )
            digest_stamp = bd / ".qsys-inputs.sha256"
            stage_inputs = (
                *pd.baseline_sources,
                *(src for src, _ in extra_staged_pairs),
                platform_json,
            )
            stage_cmd_parts = [
                str(python.path), "-m", "pybuild.qsys_ops",
                "--root", str(project.root),
                "--qsys-src", str(qsys_source),
                "--qsys-dest", str(bd / qsys_source.relative_to(pd.baseline_source_dir)),
                "--platform-json", str(platform_json),
                "--digest-stamp", str(digest_stamp),
            ]
            for source in pd.baseline_sources:
                if source == qsys_source:
                    continue
                dest = bd / source.relative_to(pd.baseline_source_dir)
                stage_cmd_parts += ["--copy", str(source), str(dest)]
            for source, dest in extra_staged_pairs:
                stage_cmd_parts += ["--copy", str(source), str(dest)]
            if not baseline and override_output is not None and override_staged is not None:
                stage_inputs = (*stage_inputs, override_output)
                stage_cmd_parts += [
                    "--copy", str(override_output), str(override_staged)
                ]
            stage_cmd = shjoin(stage_cmd_parts)
            stage_outputs = (*qsys_stage_dests, digest_stamp)
            edges.append(NinjaEdge(
                rule="QSYS_STAGE",
                outputs=stage_outputs,
                inputs=stage_inputs,
                implicit=qsys_ops_dep,
                command=stage_cmd,
                description=(
                    "stage QSys inputs (content-preserving via pybuild.qsys_ops "
                    f"+ pybuild.qsys_stage, {suffix or '-baseline'})"
                ),
                restat=True,
            ))
            generate = shjoin([str(qsys_generate.path), str(bd / f"{pd.baseline_system}.qsys"), "--synthesis=VERILOG"])
            remove_targets = qsys_generated_outputs
            remove_outputs = "rm -f " + " ".join(
                shq(str(p)) for p in remove_targets
            )
            qsys_outputs = qsys_generated_outputs
            qsys_inputs = stage_outputs
            qsys_order_only: tuple[PurePosixPath, ...] = (core_verilog,) if baseline else ()
            edges.append(NinjaEdge(
                rule="QSYS_BASELINE", outputs=qsys_outputs,
                inputs=qsys_inputs,
                order_only=qsys_order_only,
                command=(f"{remove_outputs} && "
                         f"{{ {generate} && test -s {shq(str(qip))} && test -s {shq(str(sopc))}; }} "
                         f"|| {{ {remove_outputs}; exit 1; }}"),
                pool=POOL_QUARTUS,
                # The command removes and recreates these outputs before running
                # qsys-generate. Ninja's restat compares mtimes, not contents, so
                # it cannot hide an unchanged-content regeneration here. Spade
                # RTL and bootloader HEX are staged by separate downstream edges
                # so pure core/firmware edits skip qsys-generate altogether.
            ))
            spade_stage_src = core_verilog if baseline else override_staged
            assert spade_stage_src is not None
            edges.append(NinjaEdge(
                rule="GHRD_STAGE_SPADE",
                outputs=(staged_spade_submod,),
                inputs=(spade_stage_src, qip),
                command=(
                    f"{shjoin(['mkdir', '-p', str(staged_spade_submod.parent)])} && "
                    f"(cmp -s {shq(str(spade_stage_src))} {shq(str(staged_spade_submod))} "
                    f"|| cp {shq(str(spade_stage_src))} {shq(str(staged_spade_submod))})"
                ),
                description=f"stage Quartus Spade HDL -> {staged_spade_submod}",
                restat=True,
            ))
            edges.append(NinjaEdge(
                rule="GHRD_STAGE_INIT_HEX",
                outputs=(init_hex, root_init_hex),
                inputs=(project.bootloader.hex, qip),
                command=(
                    f"{shjoin(['mkdir', '-p', str(init_hex.parent)])} && "
                    f"(cmp -s {shq(str(project.bootloader.hex))} {shq(str(init_hex))} "
                    f"|| cp {shq(str(project.bootloader.hex))} {shq(str(init_hex))}) && "
                    f"(cmp -s {shq(str(project.bootloader.hex))} {shq(str(root_init_hex))} "
                    f"|| cp {shq(str(project.bootloader.hex))} {shq(str(root_init_hex))})"
                ),
                description=f"stage bootloader HEX -> {init_hex} (+ project root for --update_mif)",
                restat=True,
            ))
            gen_target = f"platform-generate{suffix}"
            gen_alias_deps = (
                str(qip), str(sopc), str(staged_spade_submod), str(init_hex), str(root_init_hex),
            )
            aliases.append(NinjaAlias(f"ghrd{suffix}-generate", gen_alias_deps))
            aliases.append(NinjaAlias(gen_target, gen_alias_deps))
            results.append(TargetResult(name=gen_target, group=TargetId.SOC,
                description=("Generate the reviewed DE10-Nano GHRD baseline"
                             if baseline else
                             "Generate the ARCHIVED hand-written SystemVerilog "
                             "core twin GHRD (opt-in comparison only)"),
                ready=True, in_group_alias=False,
                outputs=(str(qip), str(sopc)), ninja_target=gen_target))
        else:
            blockers = tuple(b for b in (
                _missing_tool_blocker(inv, ToolId.QSYS_GENERATE, "needed to generate the GHRD baseline"),
                _missing_tool_blocker(inv, ToolId.SWIM, "needed to generate the Spade shell component"),
                _missing_tool_blocker(inv, ToolId.PYTHON, "needed to flatten Spade names for Quartus"),
                _missing_tool_blocker(inv, ToolId.ZIG,
                                      "needed to build/link the Zig bootloader embedded in the GHRD image"),
            ) if b is not None)
            gen_target = f"platform-generate{suffix}"
            results.append(TargetResult(name=gen_target, group=TargetId.SOC,
                description=("Generate the reviewed DE10-Nano GHRD baseline"
                             if baseline else
                             "Generate the ARCHIVED hand-written SystemVerilog "
                             "core twin GHRD (opt-in comparison only)"),
                ready=False, in_group_alias=False, blockers=blockers))
        compile_target = f"ghrd-bitstream{suffix}"
        if (qsys_generate.found and quartus_sh.found and swim.found
                and python.found and bootloader_ready):
            compile_cmd = shjoin([str(quartus_sh.path), "--flow", "compile", pd.baseline_project])
            compile_inputs = qsys_variant_outputs
            if not baseline:
                compile_inputs = (*compile_inputs, override_staged)
            edges.append(NinjaEdge(rule="QUARTUS_COMPILE", outputs=(sof,), inputs=compile_inputs,
                workdir=bd, pool=POOL_QUARTUS,
                command=f"rm -f {shq(str(sof.relative_to(bd)))} && {compile_cmd}"))
            aliases.append(NinjaAlias(compile_target, (str(sof),)))
            results.append(TargetResult(name=compile_target, group=TargetId.SOC,
                description=("Compile the reviewed DE10-Nano GHRD baseline"
                             if baseline else
                             "Compile the ARCHIVED hand-written SystemVerilog "
                             "core twin GHRD (opt-in comparison only)"),
                ready=True, in_group_alias=False, outputs=(str(sof),), ninja_target=compile_target))
        else:
            blockers = tuple(b for b in (
                _missing_tool_blocker(inv, ToolId.QSYS_GENERATE, "needed to generate the GHRD baseline"),
                _missing_tool_blocker(inv, ToolId.QUARTUS_SH, "needed to compile the GHRD baseline"),
                _missing_tool_blocker(inv, ToolId.SWIM, "needed to generate the Spade shell component"),
                _missing_tool_blocker(inv, ToolId.PYTHON, "needed to flatten Spade names for Quartus"),
                _missing_tool_blocker(inv, ToolId.ZIG,
                                      "needed to build/link the Zig bootloader embedded in the GHRD image"),
            ) if b is not None)
            results.append(TargetResult(name=compile_target, group=TargetId.SOC,
                description=("Compile the reviewed DE10-Nano GHRD baseline"
                             if baseline else
                             "Compile the ARCHIVED hand-written SystemVerilog "
                             "core twin GHRD (opt-in comparison only)"),
                ready=False, in_group_alias=False, blockers=blockers))
        rbf = bd / f"{pd.baseline_project}.rbf"
        rbf_target = f"ghrd-rbf{suffix}"
        if (qsys_generate.found and quartus_sh.found and quartus_cpf.found
                and swim.found and python.found and bootloader_ready):
            cpf_cmd = shjoin([
                str(quartus_cpf.path), "-c", "-o", "bitstream_compression=on",
                str(sof.relative_to(bd)), str(rbf.relative_to(bd)),
            ])
            edges.append(NinjaEdge(rule="QUARTUS_RBF", outputs=(rbf,), inputs=(sof,),
                workdir=bd, command=cpf_cmd))
            aliases.append(NinjaAlias(rbf_target, (str(rbf),)))
            results.append(TargetResult(name=rbf_target, group=TargetId.SOC,
                description=("Convert the GHRD baseline to RBF"
                             if baseline else
                             "Convert the ARCHIVED SV-core GHRD build to RBF (opt-in)"),
                ready=True, in_group_alias=False, outputs=(str(rbf),), ninja_target=rbf_target))
        else:
            blockers = tuple(b for b in (
                _missing_tool_blocker(inv, ToolId.QSYS_GENERATE, "needed to generate the GHRD baseline"),
                _missing_tool_blocker(inv, ToolId.QUARTUS_SH, "needed to compile the GHRD baseline"),
                _missing_tool_blocker(inv, ToolId.QUARTUS_CPF, "needed to convert the GHRD bitstream"),
                _missing_tool_blocker(inv, ToolId.SWIM, "needed to generate the Spade shell component"),
                _missing_tool_blocker(inv, ToolId.PYTHON, "needed to flatten Spade names for Quartus"),
                _missing_tool_blocker(inv, ToolId.ZIG,
                                      "needed to build/link the Zig bootloader embedded in the GHRD image"),
            ) if b is not None)
            results.append(TargetResult(name=rbf_target, group=TargetId.SOC,
                description=("Convert the GHRD baseline to RBF"
                             if baseline else
                             "Convert the ARCHIVED SV-core GHRD build to RBF (opt-in)"),
                ready=False, in_group_alias=False, blockers=blockers))

        # Fast developer-iteration and bootloader-only MIF/HEX update targets
        # (baseline GHRD only; never replace full `ghrd-bitstream` sign-off).
        if baseline:
            quartus_ops_src = project.root / "pybuild" / "quartus_ops.py"
            quartus_ops_dep = (_P("pybuild/quartus_ops.py"),) if quartus_ops_src.is_file() else ()
            fast_project = f"{pd.baseline_project}_fast"
            fast_sof = bd / "output_files" / f"{fast_project}.sof"
            fast_rbf = bd / f"{fast_project}.rbf"
            staged_base_qsf = bd / f"{pd.baseline_project}.qsf"

            if (qsys_generate.found and quartus_sh.found and swim.found
                    and python.found and bootloader_ready):
                fast_cmd = shjoin([
                    str(python.path), "-m", "pybuild.quartus_ops", "compile-fast",
                    "--quartus-sh", str(quartus_sh.path),
                    "--project-dir", str(bd),
                    "--base-qsf", str(staged_base_qsf),
                    "--fast-project", fast_project,
                    "--sof", str(fast_sof),
                ])
                edges.append(NinjaEdge(
                    rule="QUARTUS_COMPILE_FAST",
                    outputs=(fast_sof,),
                    inputs=(*qsys_variant_outputs, *quartus_ops_dep),
                    pool=POOL_QUARTUS,
                    command=fast_cmd,
                    description=f"fast dev Quartus compile (FAST FIT, no STA) -> {fast_sof}",
                ))
                aliases.append(NinjaAlias("ghrd-bitstream-fast", (str(fast_sof),)))
                results.append(TargetResult(
                    name="ghrd-bitstream-fast",
                    group=TargetId.SOC,
                    description="Fast dev GHRD compile (FAST FIT, skips STA; not for timing sign-off)",
                    ready=True,
                    in_group_alias=False,
                    outputs=(str(fast_sof),),
                    ninja_target="ghrd-bitstream-fast",
                ))
                for target_name, proj_name, rev_name, target_sof in (
                    ("ghrd-update-mif", pd.baseline_project, pd.baseline_project, sof),
                    ("ghrd-update-mif-fast", fast_project, fast_project, fast_sof),
                ):
                    stamp = bd / "output_files" / f"{rev_name}.mif-updated.stamp"
                    mif_cmd = shjoin([
                        str(python.path), "-m", "pybuild.quartus_ops", "update-mif",
                        "--quartus-sh", str(quartus_sh.path),
                        "--project-dir", str(bd),
                        "--project", proj_name,
                        "--revision", rev_name,
                        "--expected-hex", init_hex_name,
                        "--sof", str(target_sof),
                        "--stamp", str(stamp),
                        "--spade-submod", str(staged_spade_submod),
                    ])
                    edges.append(NinjaEdge(
                        rule="QUARTUS_UPDATE_MIF",
                        outputs=(stamp,),
                        inputs=(init_hex, root_init_hex, *quartus_ops_dep),
                        pool=POOL_QUARTUS,
                        command=mif_cmd,
                        description=f"update bootloader HEX in {target_sof} (--update_mif + asm)",
                    ))
                    aliases.append(NinjaAlias(target_name, (str(stamp),)))
                    results.append(TargetResult(
                        name=target_name,
                        group=TargetId.SOC,
                        description=f"Refresh bootloader HEX in {target_sof.name} without refit (~20s)",
                        ready=True,
                        in_group_alias=False,
                        outputs=(str(stamp),),
                        ninja_target=target_name,
                    ))
            else:
                fast_blockers = tuple(b for b in (
                    _missing_tool_blocker(inv, ToolId.QSYS_GENERATE, "needed to generate the GHRD baseline"),
                    _missing_tool_blocker(inv, ToolId.QUARTUS_SH, "needed to compile the GHRD baseline"),
                    _missing_tool_blocker(inv, ToolId.SWIM, "needed to generate the Spade shell component"),
                    _missing_tool_blocker(inv, ToolId.PYTHON, "needed to run Quartus build helpers"),
                    _missing_tool_blocker(inv, ToolId.ZIG,
                                          "needed to build/link the Zig bootloader embedded in the GHRD image"),
                ) if b is not None)
                for target_name, desc in (
                    ("ghrd-bitstream-fast", "Fast dev GHRD compile (FAST FIT, skips STA; not for timing sign-off)"),
                    ("ghrd-update-mif", f"Refresh bootloader HEX in {sof.name} without refit (~20s)"),
                    ("ghrd-update-mif-fast", f"Refresh bootloader HEX in {fast_sof.name} without refit (~20s)"),
                ):
                    results.append(TargetResult(
                        name=target_name,
                        group=TargetId.SOC,
                        description=desc,
                        ready=False,
                        in_group_alias=False,
                        blockers=fast_blockers,
                    ))

            if (qsys_generate.found and quartus_sh.found and quartus_cpf.found
                    and swim.found and python.found and bootloader_ready):
                cpf_fast_cmd = shjoin([
                    str(quartus_cpf.path), "-c", "-o", "bitstream_compression=on",
                    str(fast_sof.relative_to(bd)),
                    str(fast_rbf.relative_to(bd)),
                ])
                edges.append(NinjaEdge(
                    rule="QUARTUS_RBF",
                    outputs=(fast_rbf,),
                    inputs=(fast_sof,),
                    workdir=bd,
                    command=cpf_fast_cmd,
                ))
                aliases.append(NinjaAlias("ghrd-rbf-fast", (str(fast_rbf),)))
                results.append(TargetResult(
                    name="ghrd-rbf-fast",
                    group=TargetId.SOC,
                    description="Convert fast dev GHRD SOF to RBF",
                    ready=True,
                    in_group_alias=False,
                    outputs=(str(fast_rbf),),
                    ninja_target="ghrd-rbf-fast",
                ))
            else:
                rbf_fast_blockers = tuple(b for b in (
                    _missing_tool_blocker(inv, ToolId.QSYS_GENERATE, "needed to generate the GHRD baseline"),
                    _missing_tool_blocker(inv, ToolId.QUARTUS_SH, "needed to compile the GHRD baseline"),
                    _missing_tool_blocker(inv, ToolId.QUARTUS_CPF, "needed to convert the GHRD bitstream"),
                    _missing_tool_blocker(inv, ToolId.SWIM, "needed to generate the Spade shell component"),
                    _missing_tool_blocker(inv, ToolId.PYTHON, "needed to run Quartus build helpers"),
                    _missing_tool_blocker(inv, ToolId.ZIG,
                                          "needed to build/link the Zig bootloader embedded in the GHRD image"),
                ) if b is not None)
                results.append(TargetResult(
                    name="ghrd-rbf-fast",
                    group=TargetId.SOC,
                    description="Convert fast dev GHRD SOF to RBF",
                    ready=False,
                    in_group_alias=False,
                    blockers=rbf_fast_blockers,
                ))

    emit_ghrd_variant(project.platform, "", baseline=True)
    if project.platform_archive_sv is not None:
        emit_ghrd_variant(project.platform_archive_sv, "-archive-sv", baseline=False)
    pd_blockers = [_decision_blocker(project, DecisionId.QSYS_HPS_REVISION, "needed before any QSys generation runs")]
    for tool_id in (ToolId.QSYS_SCRIPT, ToolId.QSYS_GENERATE):
        b = _missing_tool_blocker(inv, tool_id, "needed by the future Ingrid platform target")
        if b is not None:
            pd_blockers.append(b)
    planned = (
        f"Planned command (once revision 1 is settled): "
        f"qsys-script --script={project.platform.script.name} --qsys-dir=build && "
        f"qsys-generate build/{project.platform.system_name} --synthesis=verilog (in {project.platform.command_dir}/)"
    )
    results.append(
        TargetResult(
            name="ingrid-platform-generate",
            group=TargetId.SOC,
            description="Platform Designer (QSys) HPS generation from platform/hps_minimal.tcl",
            ready=False,
            in_group_alias=False,  # deliberately NOT part of the soc alias yet
            outputs=(str(project.platform.build_dir / f"{project.platform.system_name}.qsys"),),
            blockers=tuple(pd_blockers + [Blocker(kind=BlockerKind.NOT_IMPLEMENTED, message=planned, remedy="Blocked until the first QSys/HPS revision is settled; see docs/06.")]),
        )
    )
    return edges, aliases, results


# ---------------------------------------------------------------------------
# test edges: cocotb smoke runs (Verilator/Questa) + QEMU hello run
# ---------------------------------------------------------------------------


def _tests(
    project: ProjectConfig, inv, flist_registry: set[str] | None = None
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    flist_registry = flist_registry if flist_registry is not None else set()
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    cargo = inv.resolve(ToolId.CARGO)
    python = inv.resolve(ToolId.PYTHON)
    bender = inv.resolve(ToolId.BENDER)
    swim = inv.resolve(ToolId.SWIM)
    zig = inv.resolve(ToolId.ZIG)
    assert python.path is not None
    py = str(python.path)
    runner_src = project.root / "pybuild" / "sim" / "runner.py"
    runner_dep = _P("pybuild/sim/runner.py") if runner_src.is_file() else None

    map_sv = _P("build/generated/smoke_axil_regs_pkg.sv")
    map_header = _P("build/generated/ingrid_smoke_axil_regs.h")
    # Platform views rendered from ProjectConfig.platform_map (docs/19): the
    # firmware C header + linker fragment + Zig firmware constants, the additive
    # HPS Rust constants module, the mailbox SystemVerilog package, and a JSON
    # view for host tests.
    platform_outputs = (
        _P("build/generated/ingrid_platform.h"),
        _P("build/generated/ingrid_platform.ld"),
        _P("build/generated/ingrid_platform.rs"),
        _P("build/generated/ingrid_platform.zig"),
        _P("build/generated/ingrid_mbox_map_pkg.sv"),
        _P("build/generated/ingrid_bringup_map_pkg.sv"),
        _P("build/generated/ingrid_uart_map_pkg.sv"),
        _P("build/generated/ingrid_clint_map_pkg.sv"),
        _P("build/generated/ingrid_cache_ctrl_map_pkg.sv"),
        _P("build/generated/ingrid_hdmi_map_pkg.sv"),
        _P("build/generated/ingrid_hdmi_font.mif"),
        _P("build/generated/ingrid_platform.json"),
        _P("build/generated/ingrid.dts"),
    )
    generated_map_outputs = (map_sv, map_header, *platform_outputs)
    map_inputs = (
        _P("build.py"),
        _P("pybuild/mapgen.py"),
        _P("pybuild/hdmi_font.py"),
        _P("pybuild/config/platform_map.py"),
    )
    edges.append(
        NinjaEdge(
            rule="MAP_GENERATE",
            outputs=generated_map_outputs,
            inputs=map_inputs,
            command=shjoin([py, "-m", "pybuild.mapgen", "--root", str(project.root)]),
            description="generate declarative register-map views",
        )
    )
    aliases.append(NinjaAlias("register-map", tuple(str(p) for p in generated_map_outputs)))
    results.append(
        TargetResult(
            name="register-map",
            group=None,
            description=(
                "generated SystemVerilog/C/Rust/Zig/ld/JSON views of the smoke "
                "map and the HPS boot platform map"
            ),
            ready=True,
            outputs=tuple(str(p) for p in generated_map_outputs),
            ninja_target="register-map",
        )
    )

    # Keep the Rust HPS workspace compile check and behavioral tests inside
    # the same Ninja graph. `cargo check --all-targets` retains a clean compile
    # diagnostic; `cargo test` executes the hardware-independent library tests.
    hps = project.hps
    hps_extra_tests = (
        project.hps_sim.test_sources if project.hps_sim is not None else ()
    )
    if cargo.found:
        check_cmd = shjoin(
            [
                str(cargo.path),
                "check",
                "--workspace",
                "--locked",
                "--all-targets",
                "--manifest-path",
                str(hps.manifest),
                "--target-dir",
                str(hps.cargo_dir),
            ]
        )
        test_cmd = shjoin(
            [
                str(cargo.path),
                "test",
                "--workspace",
                "--locked",
                "--manifest-path",
                str(hps.manifest),
                "--target-dir",
                str(hps.cargo_dir),
            ]
        )
        cargo_test_inputs = tuple(
            dict.fromkeys(
                (
                    hps.manifest,
                    hps.lockfile,
                    *hps.sources,
                    *hps_extra_tests,
                    *hps.generated_inputs,
                )
            )
        )
        edges.append(
            NinjaEdge(
                rule="CARGO_TEST",
                outputs=(hps.test_stamp,),
                inputs=cargo_test_inputs,
                command=f"mkdir -p build/test && " + check_cmd + " && " + test_cmd
                + f" && touch {shq(str(hps.test_stamp))}",
                description="cargo check and tests for the HPS Rust workspace",
            )
        )
        aliases.append(NinjaAlias(ALIAS_TEST_HPS, (str(hps.test_stamp),)))
        results.append(
            TargetResult(
                name=ALIAS_TEST_HPS,
                group=None,
                description="compile check and behavioral tests for the HPS Rust workspace",
                ready=True,
                outputs=(str(hps.test_stamp),),
                ninja_target=ALIAS_TEST_HPS,
            )
        )
    else:
        blocker = _missing_tool_blocker(
            inv, ToolId.CARGO, "required to check and test the HPS Rust workspace"
        )
        if blocker is not None:
            results.append(
                TargetResult(
                    name=ALIAS_TEST_HPS,
                    group=None,
                    description="compile check and behavioral tests for the HPS Rust workspace",
                    ready=False,
                    outputs=(str(hps.test_stamp),),
                    blockers=(blocker,),
                )
            )

    if project.kernel is not None:
        kcfg = project.kernel
        zig = inv.resolve(ToolId.ZIG)
        if zig.found:
            test_inputs = tuple(dict.fromkeys((
                kcfg.build_zig,
                kcfg.build_zon,
                *kcfg.sources,
                *kcfg.generated_inputs,
            )))
            zig_test_cmd = shjoin([
                str(zig.path),
                "build",
                "test",
                "--cache-dir", str(_P("..") / kcfg.zig_test_cache_dir),
                "-Dplatform_zig=../build/generated/ingrid_platform.zig",
            ])
            edges.append(
                NinjaEdge(
                    rule="ZIG_KERNEL_TEST",
                    outputs=(kcfg.test_stamp,),
                    inputs=test_inputs,
                    command=(
                        f"mkdir -p build/test {shq(str(kcfg.build_dir))} && "
                        f"(cd {shq(str(kcfg.project_dir))} && {zig_test_cmd}) && "
                        f"touch {shq(str(kcfg.test_stamp))}"
                    ),
                    description="zig build test for standalone kernel host tests",
                )
            )
            aliases.append(NinjaAlias(ALIAS_TEST_KERNEL_HOST, (str(kcfg.test_stamp),)))
            results.append(
                TargetResult(
                    name=ALIAS_TEST_KERNEL_HOST,
                    group=None,
                    description="host-native unit tests for the standalone Zig kernel",
                    ready=True,
                    outputs=(str(kcfg.test_stamp),),
                    ninja_target=ALIAS_TEST_KERNEL_HOST,
                )
            )
        else:
            zig_blocker = _missing_tool_blocker(
                inv, ToolId.ZIG, "required to run standalone Zig kernel host tests"
            )
            if zig_blocker is not None:
                results.append(
                    TargetResult(
                        name=ALIAS_TEST_KERNEL_HOST,
                        group=None,
                        description="host-native unit tests for the standalone Zig kernel",
                        ready=False,
                        outputs=(str(kcfg.test_stamp),),
                        blockers=(zig_blocker,),
                    )
                )

    flist_by_dut: dict[str, PurePosixPath] = {}
    if bender.found:
        emitted_targets: set[str] = set()
        # Every cocotb DUT (normal + expected-failure) gets its Bender flist.
        xfail_duts = {dut for _, dut in project.sim.expected_failures}
        normal_duts = {dut for _, dut in project.sim.tests}
        for dut in sorted(normal_duts | xfail_duts):
            fs = project.filesets[dut]
            target = fs.bender_target or fs.name
            flist = _P(f"build/hdl/{target}.f")
            flist_by_dut[dut] = flist
            if target in emitted_targets:
                continue
            emitted_targets.add(target)
            flist_cmd = shjoin([str(bender.path), "script", "flist", "-t", target])
            flist_inputs = [_P("Bender.yml"), _P("Bender.lock")]
            # Source sets that include generated map views depend on the
            # register-map edge output(s) they list.
            flist_inputs.extend(
                f for f in fs.files if str(f).startswith("build/generated/")
            )
            edges.append(
                NinjaEdge(
                    rule="BENDER_FLIST",
                    outputs=(flist,),
                    inputs=tuple(flist_inputs),
                    command=f"mkdir -p build/hdl && {flist_cmd} > {shq(str(flist))}",
                    description=f"bender sources {target}",
                )
            )

    sim_tools = (("verilator", ToolId.VERILATOR), ("questa", ToolId.VSIM))
    verilator_builds: dict[str, PurePosixPath] = {}

    def _param_args(test_module: str) -> list[str]:
        return [
            arg
            for k, v in project.sim.test_param_map(test_module).items()
            for arg in ("--param", f"{k}={v}")
        ]

    def _verilator_binary(
        *,
        dut: str,
        flist: PurePosixPath,
        source_files: tuple[PurePosixPath, ...],
        resolved_sources: list[Path],
        test_module: str,
    ) -> PurePosixPath:
        """Return (emitting once) the shared Verilator DUT binary for a config."""
        params = project.sim.test_param_map(test_module)
        build_args = list(project.sim.verilator_build_args(dut))
        build_dir = project.sim.verilator_build_path(
            dut, params, resolved_sources, build_args
        )
        binary = build_dir / dut
        key = str(binary)
        if key not in verilator_builds:
            verilator_builds[key] = binary
            param_args = [
                arg
                for k, v in sorted(params.items())
                for arg in ("--param", f"{k}={v}")
            ]
            implicit = [
                *source_files,
                *([runner_dep] if runner_dep else []),
            ]
            build_cmd = shjoin(
                [
                    py,
                    "-m",
                    "pybuild.sim.runner",
                    "--root",
                    str(project.root),
                    "--dut",
                    dut,
                    "--sources-file",
                    str(flist),
                    "--sim",
                    "verilator",
                    "--test-module",
                    test_module,
                    *param_args,
                    "--build-only",
                ]
            )
            edges.append(
                NinjaEdge(
                    rule="VERILATOR_BUILD",
                    outputs=(binary,),
                    inputs=(flist,),
                    implicit=tuple(dict.fromkeys(implicit)),
                    pool=POOL_VERILATOR_BUILD,
                    command=build_cmd,
                    description=f"verilator build {dut} -> {binary} [pool: {POOL_VERILATOR_BUILD}]",
                    restat=True,
                )
            )
        return binary

    def _emit_cocotb_run(
        *,
        dut: str,
        test_module: str,
        sim_name: str,
        flist: PurePosixPath,
        source_files: tuple[PurePosixPath, ...],
        resolved_sources: list[Path],
        stamp_base: PurePosixPath,
        implicit_extra: list[PurePosixPath],
    ) -> list[str]:
        """Emit one COCOTB_RUN per test case (or one combined edge)."""
        cases = project.sim.test_cases_for(test_module)
        variants: list[str | None] = list(cases) if cases else [None]
        stamps: list[str] = []
        param_args = _param_args(test_module)
        tb = project.sim.test_path(test_module)
        for case in variants:
            if case is None:
                stamp = stamp_base
            else:
                safe_case = re.sub(r"[^A-Za-z0-9_.-]", "_", case)
                stamp = stamp_base.with_name(
                    f"{stamp_base.stem}-{safe_case}.stamp"
                )
            work_dir = project.sim.test_work_path(dut, test_module, sim_name, case)
            results_xml = work_dir / project.sim.results_name
            implicit = [
                *source_files,
                tb,
                *implicit_extra,
                *([runner_dep] if runner_dep else []),
            ]
            if sim_name == "verilator":
                binary = _verilator_binary(
                    dut=dut,
                    flist=flist,
                    source_files=source_files,
                    resolved_sources=resolved_sources,
                    test_module=test_module,
                )
                inputs = (flist, binary)
                phase_args = ["--run-only"]
                pool = None
            else:
                inputs = (flist,)
                phase_args = []
                pool = POOL_QUESTA
            case_args = ["--test-case", case] if case is not None else []
            run_cmd = shjoin(
                [
                    py,
                    "-m",
                    "pybuild.sim.runner",
                    "--root",
                    str(project.root),
                    "--dut",
                    dut,
                    "--sources-file",
                    str(flist),
                    "--sim",
                    sim_name,
                    "--test-module",
                    test_module,
                    *param_args,
                    *case_args,
                    *phase_args,
                    "--stamp",
                    str(stamp),
                ]
            )
            desc = f"cocotb {sim_name}: {test_module}"
            if case is not None:
                desc += f"::{case}"
            desc += f" [{dut}] -> {results_xml}"
            edges.append(
                NinjaEdge(
                    rule="COCOTB_RUN",
                    outputs=(stamp,),
                    inputs=inputs,
                    implicit=tuple(dict.fromkeys(implicit)),
                    pool=pool,
                    command=run_cmd,
                    description=desc,
                )
            )
            stamps.append(str(stamp))
        return stamps

    def _emit_expected_failure(
        *,
        test_module: str,
        dut: str,
        sim_name: str,
        flist: PurePosixPath,
        source_files: tuple[PurePosixPath, ...],
        resolved_sources: list[Path],
    ) -> str:
        xfail_stamp = _P(f"build/test/{dut}-{sim_name}-xfail.stamp")
        xfail_log = _P(f"build/test/{dut}-{sim_name}-xfail.log")
        tb = project.sim.test_path(test_module)
        implicit = [*source_files, tb, *([runner_dep] if runner_dep else [])]
        param_args = _param_args(test_module)
        if sim_name == "verilator":
            binary = _verilator_binary(
                dut=dut,
                flist=flist,
                source_files=source_files,
                resolved_sources=resolved_sources,
                test_module=test_module,
            )
            inputs = (flist, binary)
            phase_args = ["--run-only"]
            pool = None
        else:
            inputs = (flist,)
            phase_args = []
            pool = POOL_QUESTA
        run_cmd = shjoin(
            [
                py,
                "-m",
                "pybuild.sim.runner",
                "--root",
                str(project.root),
                "--dut",
                dut,
                "--sources-file",
                str(flist),
                "--sim",
                sim_name,
                "--test-module",
                test_module,
                *param_args,
                *phase_args,
            ]
        )
        edges.append(
            NinjaEdge(
                rule="COCOTB_EXPECTED_FAILURE",
                outputs=(xfail_stamp,),
                inputs=inputs,
                implicit=tuple(dict.fromkeys(implicit)),
                pool=pool,
                command=(
                    f"{run_cmd} > {shq(str(xfail_log))} 2>&1; "
                    f"if grep -q {shq(DPRAM_COLLISION_MARKER)} {shq(str(xfail_log))}; "
                    f"then touch {shq(str(xfail_stamp))}; "
                    f'else echo "expected-failure run did not fail with {DPRAM_COLLISION_MARKER}" >&2; exit 1; fi'
                ),
                description=(
                    f"cocotb {sim_name} expected-failure: {test_module} [{dut}]"
                    f" (boundary check must flag; log {xfail_log})"
                ),
            )
        )
        return str(xfail_stamp)

    for sim_name, tool_id in sim_tools:
        tool = inv.resolve(tool_id)
        stamps: list[str] = []
        blockers: list[Blocker] = []
        if tool.found and bender.found:
            for test_module, dut in project.sim.tests:
                fs = project.filesets[dut]
                flist = flist_by_dut[dut]
                source_files = tuple(fs.files)
                resolved_sources = [project.root / str(p) for p in source_files]
                stamps.extend(
                    _emit_cocotb_run(
                        dut=dut,
                        test_module=test_module,
                        sim_name=sim_name,
                        flist=flist,
                        source_files=source_files,
                        resolved_sources=resolved_sources,
                        stamp_base=_P(f"build/test/{dut}-{sim_name}.stamp"),
                        implicit_extra=[],
                    )
                )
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

            # Expected-failure cocotb cases (SimConfig.expected_failures):
            # conditions an RTL boundary check must flag, run as their own
            # simulation so the flagged run never hides inside a smoke pass.
            # The edge only stamps when the run FAILED *and* the sim log
            # names the boundary condition; an unexpectedly passing run
            # fails the edge explicitly.
            xfail_stamps: list[str] = []
            for test_module, dut in project.sim.expected_failures:
                fs = project.filesets[dut]
                flist = flist_by_dut[dut]
                source_files = tuple(fs.files)
                resolved_sources = [project.root / str(p) for p in source_files]
                xfail_stamps.append(
                    _emit_expected_failure(
                        test_module=test_module,
                        dut=dut,
                        sim_name=sim_name,
                        flist=flist,
                        source_files=source_files,
                        resolved_sources=resolved_sources,
                    )
                )
            alias = f"test-xfail-{sim_name}"
            aliases.append(NinjaAlias(alias, tuple(xfail_stamps)))
            results.append(
                TargetResult(
                    name=alias,
                    group=None,
                    description=(
                        f"cocotb expected-failure cases under {sim_name} "
                        "(boundary checks must flag their condition)"
                    ),
                    ready=True,
                    outputs=tuple(xfail_stamps),
                    ninja_target=alias,
                )
            )
        else:
            if not tool.found:
                kind = "required" if sim_name == "verilator" else "optional (license-gated)"
                b = _missing_tool_blocker(inv, tool_id, f"{kind} simulator for the cocotb smoke tests")
                if b is not None:
                    blockers.append(b)
            if not bender.found:
                b = _missing_tool_blocker(inv, ToolId.BENDER, "required to resolve cocotb HDL source sets")
                if b is not None:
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

    # Generated Spade entities are an opt-in Cocotb suite, separate from the
    # existing smoke group. Swim emits all entities into one file; Bender
    # resolves that file once and Cocotb selects each independent top.
    # The ARCHIVED hand-written SystemVerilog twins
    # (SimConfig.archive_sv_tests, rtl/archive/spade_sv/) reuse the same
    # machinery with their own Bender source sets and explicit opt-in
    # aliases only; the archived benches are the same test modules, so the
    # shared support files apply. They never join `test-spade-*`.
    spade_flists: set[str] = set()

    def emit_spade_style_tests(
        tests: tuple[tuple[str, str], ...],
        alias_fmt: str,
        description: str,
        *,
        requires_swim: bool,
    ) -> None:
        for sim_name, tool_id in sim_tools:
            tool = inv.resolve(tool_id)
            alias = alias_fmt.format(sim=sim_name)
            blockers: list[Blocker] = []
            if requires_swim and not swim.found:
                blocker = _missing_tool_blocker(inv, ToolId.SWIM, "required to build the Spade cocotb DUT")
                if blocker is not None:
                    blockers.append(blocker)
            if not bender.found:
                blocker = _missing_tool_blocker(inv, ToolId.BENDER, "required to resolve the Spade source set")
                if blocker is not None:
                    blockers.append(blocker)
            if not tool.found:
                kind = "required" if sim_name == "verilator" else "optional (license-gated)"
                blocker = _missing_tool_blocker(inv, tool_id, f"{kind} simulator for the Spade cocotb test")
                if blocker is not None:
                    blockers.append(blocker)

            if not blockers:
                stamps: list[str] = []
                for test_module, dut in tests:
                    dut_fs = project.filesets[dut]
                    target = dut_fs.bender_target or dut_fs.name
                    flist = _P(f"build/hdl/{target}.f")
                    if target not in spade_flists:
                        # A generated-Spade source set rebuilds its flist when
                        # Swim output changes; the hand-written twins only
                        # need Bender. The lint edges (see _soc) may already
                        # emit the same flist path: one producer only.
                        flist_inputs = [
                            _P("Bender.yml"), _P("Bender.lock"),
                        ]
                        # Generated map views listed by the source set depend
                        # on the register-map edge; the generated Spade file on
                        # the Swim edge.
                        flist_inputs.extend(
                            f for f in dut_fs.files
                            if str(f).startswith("build/generated/")
                        )
                        if any(str(f) == str(project.spade.generated_verilog)
                               for f in dut_fs.files):
                            flist_inputs.append(project.spade.generated_verilog)
                        if target not in flist_registry:
                            flist_cmd = shjoin([str(bender.path), "script", "flist", "-t", target])
                            edges.append(
                                NinjaEdge(
                                    rule="BENDER_FLIST",
                                    outputs=(flist,),
                                    inputs=tuple(flist_inputs),
                                    command=f"mkdir -p build/hdl && {flist_cmd} > {shq(str(flist))}",
                                    description=f"bender sources {target}",
                                )
                            )
                            flist_registry.add(target)
                        spade_flists.add(target)
                    # Several test modules may share one DUT (core + reference
                    # suite), so the stamp is per test module (or per split
                    # test case inside _emit_cocotb_run).
                    source_files = tuple(dut_fs.files)
                    resolved_sources = [project.root / str(p) for p in source_files]
                    implicit_extra = [
                        *project.sim.spade_test_support_files,
                        *project.sim.test_input_files(test_module),
                    ]
                    stamps.extend(
                        _emit_cocotb_run(
                            dut=dut,
                            test_module=test_module,
                            sim_name=sim_name,
                            flist=flist,
                            source_files=source_files,
                            resolved_sources=resolved_sources,
                            stamp_base=_P(
                                f"build/test/{dut}-{sim_name}-{test_module}.stamp"
                            ),
                            implicit_extra=implicit_extra,
                        )
                    )
                aliases.append(NinjaAlias(alias, tuple(stamps)))
                results.append(
                    TargetResult(
                        name=alias,
                        group=None,
                        description=description.format(sim=sim_name),
                        ready=True,
                        outputs=tuple(stamps),
                        ninja_target=alias,
                    )
                )
            else:
                results.append(
                    TargetResult(
                        name=alias,
                        group=None,
                        description=description.format(sim=sim_name),
                        ready=False,
                        blockers=tuple(blockers),
                    )
                )

    emit_spade_style_tests(
        project.sim.spade_tests,
        "test-spade-{sim}",
        "Cocotb tests of generated Spade entities under {sim}",
        requires_swim=True,
    )
    emit_spade_style_tests(
        project.sim.archive_sv_tests,
        "test-archive-spade-sv-{sim}",
        "ARCHIVED opt-in Cocotb comparison of the hand-written SystemVerilog Spade core twin under {sim}",
        requires_swim=False,
    )

    # Opt-in vendor-IP cocotb suites (SimConfig.ip_tests, IpTestConfig):
    # each DUT combines a simulation-only wrapper (sim/ip/ or sim/bringup/)
    # with generated vendor HDL from another edge (the GHRD on-chip RAM
    # and soc_system_mm_interconnect_0: platform-generate byproducts). The
    # generated sources are explicit outputs of the QSYS_BASELINE edge (see
    # _soc), so they have a producer on a clean checkout and suites rerun when
    # generated HDL changes. Suites declare which simulators they support
    # (e.g. Questa-only for altera_mf RAM; Verilator + Questa for the portable
    # real-interconnect restart torture bench) and never join the smoke aliases.
    if project.sim.ip_tests:
        qsys_gen = inv.resolve(ToolId.QSYS_GENERATE)
        swim_tool = inv.resolve(ToolId.SWIM)
        zig_tool = inv.resolve(ToolId.ZIG)
        generator_ready = qsys_gen.found and swim_tool.found

        def _ip_gen_blockers(needs_zig: bool) -> list[Blocker]:
            blks: list[Blocker] = []
            for tool_id, context in (
                (ToolId.QSYS_GENERATE, "needed to generate the vendor-IP simulation HDL"),
                (ToolId.SWIM, "needed by the Platform Designer generation edge"),
            ):
                if not inv.resolve(tool_id).found:
                    b = _missing_tool_blocker(inv, tool_id, context)
                    if b is not None:
                        blks.append(b)
            if needs_zig and not zig_tool.found:
                b = _missing_tool_blocker(inv, ToolId.ZIG, "needed to build firmware images for the bench")
                if b is not None:
                    blks.append(b)
            return blks

        # Emit each IP DUT's SIM_SOURCES flist edge at most once (shared across
        # simulators that support that DUT).
        flist_emitted: set[str] = set()
        quartus_install_root = (
            qsys_gen.path.parents[3]
            if (qsys_gen.found and qsys_gen.path is not None and len(qsys_gen.path.parents) >= 4)
            else None
        )

        def _ip_resolved_sources(cfg) -> list[Path]:
            resolved: list[Path] = []
            if cfg.quartus_ip_sources and quartus_install_root is not None:
                for qp in cfg.quartus_ip_sources:
                    resolved.append(quartus_install_root / str(qp))
            for p in cfg.sources:
                resolved.append(project.root / str(p))
            return resolved

        def _ensure_ip_flist(cfg) -> PurePosixPath:
            flist = _P(f"build/hdl/{cfg.dut}.f")
            if cfg.dut not in flist_emitted:
                flist_emitted.add(cfg.dut)
                resolved_paths = [str(p) for p in _ip_resolved_sources(cfg)]
                listing = " ".join(shq(item) for item in resolved_paths)
                edges.append(
                    NinjaEdge(
                        rule="SIM_SOURCES",
                        outputs=(flist,),
                        implicit=cfg.sources,
                        command=f"mkdir -p build/hdl && printf '%s\\n' {listing} > {shq(str(flist))}",
                        description=f"simulation sources {cfg.dut}",
                    )
                )
            return flist

        # Per-simulator emission: Questa (owns `test-ip-questa` + any alias_stem)
        # and Verilator (owns any alias_stem for suites supporting Verilator).
        for sim_name, tool_id, tool_ctx, pool_name in (
            ("questa", ToolId.VSIM, "optional (license-gated) simulator for the vendor-IP cocotb suites", POOL_QUESTA),
            ("verilator", ToolId.VERILATOR, "simulator for portable QSys-IP cocotb suites", None),
        ):
            sim_cfgs = [cfg for cfg in project.sim.ip_tests if sim_name in cfg.simulators]
            if not sim_cfgs:
                continue
            tool = inv.resolve(tool_id)
            ip_stamps: list[str] = []
            sim_blockers: list[Blocker] = []
            if not tool.found:
                b = _missing_tool_blocker(inv, tool_id, tool_ctx)
                if b is not None:
                    sim_blockers.append(b)
            needs_zig_all = any(bool(cfg.extra_inputs) for cfg in sim_cfgs)
            if not generator_ready:
                sim_blockers.extend(_ip_gen_blockers(needs_zig=False))

            for cfg in sim_cfgs:
                cfg_blockers = list(sim_blockers)
                if cfg.extra_inputs and not zig_tool.found:
                    cfg_blockers.extend(_ip_gen_blockers(needs_zig=True))
                if not cfg_blockers:
                    flist = _ensure_ip_flist(cfg)
                    source_files = tuple(cfg.sources)
                    resolved_sources = _ip_resolved_sources(cfg)
                    cfg_stamps = _emit_cocotb_run(
                        dut=cfg.dut,
                        test_module=cfg.test_module,
                        sim_name=sim_name,
                        flist=flist,
                        source_files=source_files,
                        resolved_sources=resolved_sources,
                        stamp_base=_P(f"build/test/{cfg.dut}-{sim_name}.stamp"),
                        implicit_extra=list(cfg.extra_inputs),
                    )
                    ip_stamps.extend(cfg_stamps)
                    if cfg.alias_stem:
                        cfg_alias = f"{cfg.alias_stem}-{sim_name}"
                        aliases.append(NinjaAlias(cfg_alias, tuple(cfg_stamps)))
                        results.append(
                            TargetResult(
                                name=cfg_alias,
                                group=None,
                                description=f"cocotb {cfg.test_module} [{cfg.dut}] under {sim_name}",
                                ready=True,
                                outputs=tuple(cfg_stamps),
                                ninja_target=cfg_alias,
                            )
                        )
                elif cfg.alias_stem:
                    results.append(
                        TargetResult(
                            name=f"{cfg.alias_stem}-{sim_name}",
                            group=None,
                            description=f"cocotb {cfg.test_module} [{cfg.dut}] under {sim_name}",
                            ready=False,
                            blockers=tuple(cfg_blockers),
                        )
                    )

            if sim_name == "questa":
                questa_all_blockers = list(sim_blockers)
                if needs_zig_all and not zig_tool.found:
                    questa_all_blockers.extend(_ip_gen_blockers(needs_zig=True))
                if not questa_all_blockers and ip_stamps:
                    alias = f"test-ip-{sim_name}"
                    aliases.append(NinjaAlias(alias, tuple(ip_stamps)))
                    results.append(
                        TargetResult(
                            name=alias,
                            group=None,
                            description=f"cocotb vendor-IP suites under {sim_name}",
                            ready=True,
                            outputs=tuple(ip_stamps),
                            ninja_target=alias,
                        )
                    )
                else:
                    results.append(
                        TargetResult(
                            name=f"test-ip-{sim_name}",
                            group=None,
                            description=f"cocotb vendor-IP suites under {sim_name}",
                            ready=False,
                            blockers=tuple(questa_all_blockers),
                        )
                    )

    # QEMU smoke run of the built hello (exits 0 via the sifive-test finisher)
    hello = project.hello
    qemu = inv.resolve(ToolId.QEMU_SYSTEM_RISCV32)
    sw_stamp = _P("build/test/sw-hello.stamp")
    sw_log = _P("build/test/sw-hello.log")
    sw_blockers: list[Blocker] = []
    if not zig.found:
        b = _missing_tool_blocker(inv, ToolId.ZIG, "required to build hello.elf for the QEMU run")
        assert b is not None
        sw_blockers.append(b)
    if not qemu.found:
        b = _missing_tool_blocker(inv, ToolId.QEMU_SYSTEM_RISCV32, "required to run the RV32 smoke program")
        assert b is not None
        sw_blockers.append(b)
    if not sw_blockers:
        run = shjoin(["timeout", "10", *qemu.argv(), "-nographic", "-M", "virt", "-bios", "none", "-kernel", str(hello.elf)])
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
# HPS <-> Verilator standalone fabric simulator + Rust E2E integration tests
# ---------------------------------------------------------------------------


def _hps_sim(
    project: ProjectConfig,
    inv,
    flist_registry: set[str] | None = None,
    produced_outputs: frozenset[PurePosixPath] = frozenset(),
    firmware_targets: Mapping[str, TargetResult] | None = None,
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    """Build the standalone Verilator fabric binary, C++20 lint edges, and Rust E2E tests."""
    sim_cfg = project.hps_sim
    if sim_cfg is None:
        return [], [], []

    flist_registry = flist_registry if flist_registry is not None else set()
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []

    python = inv.resolve(ToolId.PYTHON)
    assert python.path is not None
    verilator = inv.resolve(ToolId.VERILATOR)
    bender = inv.resolve(ToolId.BENDER)
    swim = inv.resolve(ToolId.SWIM)
    cxx = inv.resolve(ToolId.CXX)
    cmake = inv.resolve(ToolId.CMAKE)
    conan = inv.resolve(ToolId.CONAN)
    ninja = inv.resolve(ToolId.NINJA)
    clang_tidy = inv.resolve(ToolId.CLANG_TIDY)
    clang_format = inv.resolve(ToolId.CLANG_FORMAT)
    cppcheck = inv.resolve(ToolId.CPPCHECK)
    zig = inv.resolve(ToolId.ZIG)
    cargo = inv.resolve(ToolId.CARGO)

    sim_blockers = [
        b
        for b in (
            _missing_tool_blocker(
                inv,
                ToolId.VERILATOR,
                "required to build the standalone Verilator HPS fabric simulator",
            ),
            _missing_tool_blocker(
                inv,
                ToolId.SWIM,
                "required to build build/spade.sv for the Verilator HPS fabric simulator",
            ),
            _missing_tool_blocker(
                inv,
                ToolId.BENDER,
                "required to resolve the Verilator HPS fabric simulator source set",
            ),
            _missing_tool_blocker(
                inv,
                ToolId.CXX,
                "required as the host C++20 compiler for the Verilator HPS fabric simulator",
            ),
            _missing_tool_blocker(
                inv,
                ToolId.CMAKE,
                "required to configure and build the Verilator HPS fabric simulator (Ninja generator)",
            ),
            _missing_tool_blocker(
                inv,
                ToolId.CONAN,
                "required to install pinned C++ dependencies ({fmt}) via sim/verilator/conan.lock",
            ),
        )
        if b is not None
    ]

    # --- Opt-in Spike (riscv-isa-sim) tandem lockstep addon discovery ------
    # Absent Spike never blocks the baseline `hps-sim` targets: it only gates
    # the `hps-sim-cosim` build/test addon and its optional clang-tidy edge.
    cosim_cfg = sim_cfg.cosim
    cosim_blockers: list[Blocker] = list(sim_blockers)
    spike_prefix_arg: str = ""
    if cosim_cfg is not None:
        spike = inv.resolve(ToolId.SPIKE)
        if not spike.found or spike.path is None:
            spike_blocker = _missing_tool_blocker(
                inv,
                ToolId.SPIKE,
                "required for the opt-in hps-sim-cosim tandem lockstep addon "
                "(baseline hps-sim does not need it)",
            )
            assert spike_blocker is not None
            cosim_blockers.append(spike_blocker)
        else:
            prefix = spike.path.parent.parent
            missing_parts = [
                rel
                for rel in (
                    "include/riscv/processor.h",
                    "include/riscv/config.h",
                    "lib/libriscv.a",
                    "lib/libdisasm.a",
                    "lib/libsoftfloat.a",
                    "lib/libfdt.a",
                )
                if not (prefix / rel).is_file()
            ]
            if missing_parts:
                cosim_blockers.append(
                    Blocker(
                        kind=BlockerKind.SOURCE_NOT_FETCHED,
                        message=(
                            f"Spike install at {prefix} is incomplete "
                            f"(missing {', '.join(missing_parts)})"
                        ),
                        remedy=(
                            "Run: toolchain/install-spike.sh "
                            "(builds the pinned riscv-isa-sim commit into toolchain/spike-<pin>)"
                        ),
                    )
                )
            else:
                try:
                    spike_prefix_arg = str(prefix.relative_to(project.root))
                except ValueError:
                    spike_prefix_arg = str(prefix)

    if not sim_blockers:
        assert verilator.path is not None
        assert bender.path is not None
        assert cxx.path is not None
        assert cmake.path is not None
        assert conan.path is not None
        fs = project.filesets[sim_cfg.fileset]
        target = fs.bender_target or fs.name
        flist = _P(f"build/hdl/{target}.f")
        if target not in flist_registry:
            flist_inputs = [_P("Bender.yml"), _P("Bender.lock")]
            flist_inputs.extend(
                f for f in fs.files if str(f).startswith("build/generated/")
            )
            if any(
                str(f) == str(project.spade.generated_verilog)
                for f in fs.files
            ):
                flist_inputs.append(project.spade.generated_verilog)
            flist_cmd = shjoin([str(bender.path), "script", "flist", "-t", target])
            edges.append(
                NinjaEdge(
                    rule="BENDER_FLIST",
                    outputs=(flist,),
                    inputs=tuple(flist_inputs),
                    command=f"mkdir -p build/hdl && {flist_cmd} > {shq(str(flist))}",
                    description=f"bender sources {target}",
                )
            )
            flist_registry.add(target)

        ops_argv = [
            str(python.path),
            "-m",
            "pybuild.cpp_ops",
            "build-hps-sim",
            "--root",
            str(project.root),
            "--source-dir",
            str(sim_cfg.source_dir),
            "--lockfile",
            str(sim_cfg.conan_lock),
            "--flist",
            str(flist),
            "--generated-dir",
            str(sim_cfg.generated_dir),
            "--build-dir",
            str(sim_cfg.build_dir),
            "--cmake-dir",
            str(sim_cfg.cmake_dir),
            "--binary",
            str(sim_cfg.binary),
            "--compile-commands",
            str(sim_cfg.compile_commands),
            "--target",
            sim_cfg.cmake_target,
            "--build-type",
            sim_cfg.build_type,
            "--cxx",
            str(cxx.path),
            "--cmake",
            str(cmake.path),
            "--conan",
            str(conan.path),
            "--verilator",
            str(verilator.path),
        ]
        if ninja.found and ninja.path is not None and not ninja.argv_prefix:
            ops_argv.extend(["--ninja", str(ninja.path)])

        edges.append(
            NinjaEdge(
                rule="VERILATOR_HPS_SIM",
                outputs=(sim_cfg.binary, sim_cfg.compile_commands),
                inputs=(flist, *sim_cfg.cpp_sources),
                implicit=(
                    *fs.files,
                    *sim_cfg.cpp_headers,
                    *sim_cfg.generated_headers,
                    sim_cfg.cmake_lists,
                    sim_cfg.conanfile,
                    sim_cfg.conan_lock,
                    _P("pybuild/cpp_ops.py"),
                ),
                command=shjoin(ops_argv),
                description=(
                    f"cmake+conan build {sim_cfg.top_module} (C++20) -> {sim_cfg.binary}"
                ),
            )
        )
        aliases.append(
            NinjaAlias(ALIAS_HPS_SIM, (str(sim_cfg.binary), str(sim_cfg.compile_commands)))
        )
        results.append(
            TargetResult(
                name=ALIAS_HPS_SIM,
                group=TargetId.HPS,
                description="standalone Verilator fabric simulator (C++20, CMake + Conan 2)",
                ready=True,
                in_group_alias=False,
                outputs=(str(sim_cfg.binary), str(sim_cfg.compile_commands)),
                ninja_target=ALIAS_HPS_SIM,
            )
        )
    else:
        results.append(
            TargetResult(
                name=ALIAS_HPS_SIM,
                group=TargetId.HPS,
                description="standalone Verilator fabric simulator (C++20, CMake + Conan 2)",
                ready=False,
                in_group_alias=False,
                outputs=(str(sim_cfg.binary), str(sim_cfg.compile_commands)),
                blockers=tuple(sim_blockers),
            )
        )

    # --- C++20 lint edges (clang-tidy, clang-format, optional cppcheck) ---
    tidy_stamp = _P("build/lint/cpp-tidy.stamp")
    tidy_blockers = [
        *sim_blockers,
        *(
            b
            for b in (
                _missing_tool_blocker(
                    inv,
                    ToolId.CLANG_TIDY,
                    "required for C++20 static analysis (clang-tidy)",
                ),
            )
            if b is not None
        ),
    ]
    if not tidy_blockers:
        tidy_cmd = shjoin(
            [
                *clang_tidy.argv(),
                "-p",
                str(sim_cfg.build_dir),
                f"--config-file={sim_cfg.clang_tidy_config}",
                *(str(src) for src in sim_cfg.cpp_sources),
            ]
        )
        edges.append(
            NinjaEdge(
                rule="CPP_LINT_TIDY",
                outputs=(tidy_stamp,),
                inputs=(sim_cfg.compile_commands, *sim_cfg.cpp_sources),
                implicit=(
                    *sim_cfg.cpp_headers,
                    *sim_cfg.generated_headers,
                    sim_cfg.clang_tidy_config,
                ),
                command=f"mkdir -p build/lint && {tidy_cmd} && touch {shq(str(tidy_stamp))}",
                description="clang-tidy C++20 analysis (sim/verilator/)",
            )
        )
        aliases.append(NinjaAlias(ALIAS_LINT_CPP_TIDY, (str(tidy_stamp),)))
        results.append(
            TargetResult(
                name=ALIAS_LINT_CPP_TIDY,
                group=TargetId.HPS,
                description="C++20 clang-tidy static analysis (.clang-tidy, compile_commands.json)",
                ready=True,
                in_group_alias=False,
                outputs=(str(tidy_stamp),),
                ninja_target=ALIAS_LINT_CPP_TIDY,
            )
        )
    else:
        results.append(
            TargetResult(
                name=ALIAS_LINT_CPP_TIDY,
                group=TargetId.HPS,
                description="C++20 clang-tidy static analysis (.clang-tidy, compile_commands.json)",
                ready=False,
                in_group_alias=False,
                outputs=(str(tidy_stamp),),
                blockers=tuple(tidy_blockers),
            )
        )

    # Cosim-only clang-tidy edge (needs the Spike headers + the cosim build's
    # compile_commands.json). Joins `lint-cpp` only when the addon is buildable.
    cosim_tidy_stamp = _P("build/lint/cpp-tidy-cosim.stamp")
    cosim_tidy_ready = False
    if cosim_cfg is not None:
        cosim_tidy_blockers = [*cosim_blockers, *tidy_blockers]
        if not cosim_tidy_blockers:
            cosim_tidy_cmd = shjoin(
                [
                    *clang_tidy.argv(),
                    "-p",
                    str(cosim_cfg.build_dir),
                    f"--config-file={sim_cfg.clang_tidy_config}",
                    *(str(src) for src in (*cosim_cfg.cpp_sources,)),
                ]
            )
            edges.append(
                NinjaEdge(
                    rule="CPP_LINT_TIDY",
                    outputs=(cosim_tidy_stamp,),
                    inputs=(cosim_cfg.compile_commands, *cosim_cfg.cpp_sources),
                    implicit=(
                        *cosim_cfg.cpp_headers,
                        *sim_cfg.cpp_headers,
                        sim_cfg.clang_tidy_config,
                    ),
                    command=(
                        f"mkdir -p build/lint && {cosim_tidy_cmd} && "
                        f"touch {shq(str(cosim_tidy_stamp))}"
                    ),
                    description="clang-tidy C++20 analysis (Spike cosim addon)",
                )
            )
            aliases.append(NinjaAlias(ALIAS_LINT_CPP_TIDY_COSIM, (str(cosim_tidy_stamp),)))
            results.append(
                TargetResult(
                    name=ALIAS_LINT_CPP_TIDY_COSIM,
                    group=TargetId.HPS,
                    description="C++20 clang-tidy analysis of the Spike cosim addon",
                    ready=True,
                    in_group_alias=False,
                    outputs=(str(cosim_tidy_stamp),),
                    ninja_target=ALIAS_LINT_CPP_TIDY_COSIM,
                )
            )
            cosim_tidy_ready = True
        else:
            results.append(
                TargetResult(
                    name=ALIAS_LINT_CPP_TIDY_COSIM,
                    group=TargetId.HPS,
                    description="C++20 clang-tidy analysis of the Spike cosim addon",
                    ready=False,
                    in_group_alias=False,
                    outputs=(str(cosim_tidy_stamp),),
                    blockers=tuple(cosim_tidy_blockers),
                )
            )

    format_stamp = _P("build/lint/cpp-format.stamp")
    cosim_sources: tuple[PurePosixPath, ...] = ()
    cosim_headers: tuple[PurePosixPath, ...] = ()
    if cosim_cfg is not None:
        cosim_sources = cosim_cfg.cpp_sources
        cosim_headers = cosim_cfg.cpp_headers
    format_files = (*sim_cfg.cpp_sources, *sim_cfg.cpp_headers, *cosim_sources, *cosim_headers)
    format_blockers = [
        b
        for b in (
            _missing_tool_blocker(
                inv,
                ToolId.CLANG_FORMAT,
                "required for C++20 format checking (clang-format)",
            ),
        )
        if b is not None
    ]
    if not format_blockers:
        format_cmd = shjoin(
            [
                *clang_format.argv(),
                "--dry-run",
                "--Werror",
                f"--style=file:{sim_cfg.clang_format_config}",
                *(str(p) for p in format_files),
            ]
        )
        edges.append(
            NinjaEdge(
                rule="CPP_LINT_FORMAT",
                outputs=(format_stamp,),
                inputs=format_files,
                implicit=(sim_cfg.clang_format_config,),
                command=f"mkdir -p build/lint && {format_cmd} && touch {shq(str(format_stamp))}",
                description="clang-format C++20 style check (sim/verilator/)",
            )
        )
        aliases.append(NinjaAlias(ALIAS_LINT_CPP_FORMAT, (str(format_stamp),)))
        results.append(
            TargetResult(
                name=ALIAS_LINT_CPP_FORMAT,
                group=TargetId.HPS,
                description="C++20 clang-format style check (.clang-format)",
                ready=True,
                in_group_alias=False,
                outputs=(str(format_stamp),),
                ninja_target=ALIAS_LINT_CPP_FORMAT,
            )
        )
    else:
        results.append(
            TargetResult(
                name=ALIAS_LINT_CPP_FORMAT,
                group=TargetId.HPS,
                description="C++20 clang-format style check (.clang-format)",
                ready=False,
                in_group_alias=False,
                outputs=(str(format_stamp),),
                blockers=tuple(format_blockers),
            )
        )

    cppcheck_stamp = _P("build/lint/cpp-cppcheck.stamp")
    if cppcheck.found:
        cppcheck_cmd = shjoin(
            [
                *cppcheck.argv(),
                "--std=c++20",
                "--language=c++",
                "--enable=warning,style,performance,portability",
                "--suppress=missingIncludeSystem",
                "--suppress=unusedFunction",
                "--inline-suppr",
                "--error-exitcode=1",
                f"-I{sim_cfg.source_dir}",
                f"-I{sim_cfg.generated_dir}",
                *((f"-I{spike_prefix_arg}/include", f"-I{spike_prefix_arg}/include/riscv") if spike_prefix_arg else ()),
                *(str(p) for p in format_files),
            ]
        )
        edges.append(
            NinjaEdge(
                rule="CPP_LINT_CPPCHECK",
                outputs=(cppcheck_stamp,),
                inputs=format_files,
                implicit=sim_cfg.generated_headers,
                command=f"mkdir -p build/lint && {cppcheck_cmd} && touch {shq(str(cppcheck_stamp))}",
                description="cppcheck C++20 static analysis (sim/verilator/)",
            )
        )
        aliases.append(NinjaAlias(ALIAS_LINT_CPP_CPPCHECK, (str(cppcheck_stamp),)))
        results.append(
            TargetResult(
                name=ALIAS_LINT_CPP_CPPCHECK,
                group=TargetId.HPS,
                description="optional C++20 secondary static analysis via cppcheck",
                ready=True,
                in_group_alias=False,
                outputs=(str(cppcheck_stamp),),
                ninja_target=ALIAS_LINT_CPP_CPPCHECK,
            )
        )
    else:
        cppcheck_blocker = _missing_tool_blocker(
            inv,
            ToolId.CPPCHECK,
            "optional secondary C++20 static analyzer (does not block lint-cpp)",
        )
        results.append(
            TargetResult(
                name=ALIAS_LINT_CPP_CPPCHECK,
                group=TargetId.HPS,
                description="optional C++20 secondary static analysis via cppcheck",
                ready=False,
                in_group_alias=False,
                outputs=(str(cppcheck_stamp),),
                blockers=(cppcheck_blocker,) if cppcheck_blocker is not None else (),
            )
        )

    cpp_lint_blockers: list[Blocker] = []
    for b in (*tidy_blockers, *format_blockers):
        if b not in cpp_lint_blockers:
            cpp_lint_blockers.append(b)
    if not cpp_lint_blockers:
        lint_cpp_stamps = [str(tidy_stamp), str(format_stamp)]
        if cppcheck.found:
            lint_cpp_stamps.append(str(cppcheck_stamp))
        if cosim_tidy_ready:
            lint_cpp_stamps.append(str(cosim_tidy_stamp))
        aliases.append(NinjaAlias(ALIAS_LINT_CPP, tuple(lint_cpp_stamps)))
        cppcheck_note = " + cppcheck" if cppcheck.found else " (cppcheck optional, absent)"
        results.append(
            TargetResult(
                name=ALIAS_LINT_CPP,
                group=TargetId.HPS,
                description="C++20 strict build + clang-tidy + clang-format" + cppcheck_note,
                ready=True,
                in_group_alias=False,
                outputs=tuple(lint_cpp_stamps),
                ninja_target=ALIAS_LINT_CPP,
            )
        )
    else:
        results.append(
            TargetResult(
                name=ALIAS_LINT_CPP,
                group=TargetId.HPS,
                description="C++20 strict build + clang-tidy + clang-format (plus optional cppcheck)",
                ready=False,
                in_group_alias=False,
                blockers=tuple(cpp_lint_blockers),
            )
        )

    test_blockers = [
        *sim_blockers,
        *(
            b
            for b in (
                _missing_tool_blocker(
                    inv,
                    ToolId.ZIG,
                    "required to build the Zig bootloader and payloads for HPS E2E simulation",
                ),
                _missing_tool_blocker(
                    inv,
                    ToolId.CARGO,
                    "required to compile and run the Rust HPS E2E integration tests",
                ),
            )
            if b is not None
        ),
    ]
    # The E2E commands consume these artifacts directly. Reuse the firmware
    # target blockers so a missing OpenSBI checkout/toolchain or DTC cannot
    # leave an unproduced input in the generated Ninja manifest.
    for target_name in (ALIAS_OPENSBI, ALIAS_DTB, ALIAS_INGRID_KERNEL):
        target = (firmware_targets or {}).get(target_name)
        if target is not None and target.ready:
            continue
        if target is not None and target.blockers:
            for blocker in target.blockers:
                if blocker not in test_blockers:
                    test_blockers.append(blocker)
        else:
            test_blockers.append(
                Blocker(
                    kind=BlockerKind.MISSING_INPUT,
                    message=f"HPS E2E tests require the {target_name} firmware producer",
                )
            )

    if not test_blockers:
        assert cargo.path is not None
        hps = project.hps
        sim_bin_abs = str(project.root / str(sim_cfg.binary))
        root_abs = str(project.root)
        env_prefix = f"INGRID_SIM_BIN={shq(sim_bin_abs)} INGRID_ROOT={shq(root_abs)} "
        cargo_cmds = [
            env_prefix
            + shjoin(
                [
                    str(cargo.path),
                    "test",
                    "--locked",
                    "--manifest-path",
                    str(hps.manifest),
                    "--target-dir",
                    str(hps.cargo_dir),
                    "-p",
                    pkg,
                    "--test",
                    test_name,
                ]
            )
            for pkg, test_name in sim_cfg.test_targets
        ]
        opensbi_test_inputs: list[PurePosixPath] = []
        if project.opensbi is not None:
            for candidate in (project.opensbi.dtb, project.opensbi.bin):
                if candidate in produced_outputs:
                    opensbi_test_inputs.append(candidate)
        test_inputs = tuple(
            dict.fromkeys(
                (
                    sim_cfg.binary,
                    *sim_cfg.firmware_inputs,
                    *sim_cfg.extra_test_inputs,
                    *opensbi_test_inputs,
                    hps.manifest,
                    hps.lockfile,
                    *hps.sources,
                    *hps.generated_inputs,
                    *sim_cfg.test_sources,
                )
            )
        )
        edges.append(
            NinjaEdge(
                rule="CARGO_HPS_SIM_TEST",
                outputs=(sim_cfg.test_stamp,),
                inputs=test_inputs,
                command=(
                    "mkdir -p build/test && "
                    + " && ".join(cargo_cmds)
                    + f" && touch {shq(str(sim_cfg.test_stamp))}"
                ),
                description="cargo Rust HPS <-> Verilator fabric E2E integration tests",
            )
        )
        aliases.append(NinjaAlias(ALIAS_TEST_HPS_SIM, (str(sim_cfg.test_stamp),)))
        results.append(
            TargetResult(
                name=ALIAS_TEST_HPS_SIM,
                group=None,
                description="Rust HPS <-> Verilator fabric end-to-end integration tests",
                ready=True,
                outputs=(str(sim_cfg.test_stamp),),
                ninja_target=ALIAS_TEST_HPS_SIM,
            )
        )
    else:
        results.append(
            TargetResult(
                name=ALIAS_TEST_HPS_SIM,
                group=None,
                description="Rust HPS <-> Verilator fabric end-to-end integration tests",
                ready=False,
                outputs=(str(sim_cfg.test_stamp),),
                blockers=tuple(test_blockers),
            )
        )

    # --- Opt-in Spike tandem lockstep addon: build + E2E edges ------------
    if cosim_cfg is not None:
        sim_common_inputs = (
            (
                flist,
                *sim_cfg.cpp_sources,
                *cosim_cfg.cpp_sources,
            )
            if not sim_blockers
            else ()
        )
        if not cosim_blockers:
            assert verilator.path is not None
            assert bender.path is not None
            assert cxx.path is not None
            assert cmake.path is not None
            assert conan.path is not None
            assert python.path is not None
            fs = project.filesets[sim_cfg.fileset]
            cosim_argv = [
                str(python.path),
                "-m",
                "pybuild.cpp_ops",
                "build-hps-sim",
                "--root",
                str(project.root),
                "--source-dir",
                str(sim_cfg.source_dir),
                "--lockfile",
                str(sim_cfg.conan_lock),
                "--flist",
                str(flist),
                "--generated-dir",
                str(sim_cfg.generated_dir),
                "--build-dir",
                str(cosim_cfg.build_dir),
                "--cmake-dir",
                str(cosim_cfg.cmake_dir),
                "--binary",
                str(cosim_cfg.binary),
                "--compile-commands",
                str(cosim_cfg.compile_commands),
                "--target",
                sim_cfg.cmake_target,
                "--build-type",
                sim_cfg.build_type,
                "--cxx",
                str(cxx.path),
                "--cmake",
                str(cmake.path),
                "--conan",
                str(conan.path),
                "--verilator",
                str(verilator.path),
                "--cosim",
                "--spike-prefix",
                spike_prefix_arg,
            ]
            if ninja.found and ninja.path is not None and not ninja.argv_prefix:
                cosim_argv.extend(["--ninja", str(ninja.path)])

            edges.append(
                NinjaEdge(
                    rule="VERILATOR_HPS_SIM",
                    outputs=(cosim_cfg.binary, cosim_cfg.compile_commands),
                    inputs=sim_common_inputs,
                    implicit=(
                        *fs.files,
                        *sim_cfg.cpp_headers,
                        *cosim_cfg.cpp_headers,
                        *sim_cfg.generated_headers,
                        sim_cfg.cmake_lists,
                        sim_cfg.conanfile,
                        sim_cfg.conan_lock,
                        cosim_cfg.install_script,
                        _P("pybuild/cpp_ops.py"),
                    ),
                    command=shjoin(cosim_argv),
                    description=(
                        f"cmake+conan build {sim_cfg.top_module} + Spike cosim (C++20) "
                        f"-> {cosim_cfg.binary}"
                    ),
                )
            )
            aliases.append(
                NinjaAlias(
                    ALIAS_HPS_SIM_COSIM,
                    (str(cosim_cfg.binary), str(cosim_cfg.compile_commands)),
                )
            )
            results.append(
                TargetResult(
                    name=ALIAS_HPS_SIM_COSIM,
                    group=TargetId.HPS,
                    description=(
                        "Verilator fabric simulator + Spike tandem lockstep addon "
                        "(C++20, CMake + Conan 2)"
                    ),
                    ready=True,
                    in_group_alias=False,
                    outputs=(str(cosim_cfg.binary), str(cosim_cfg.compile_commands)),
                    ninja_target=ALIAS_HPS_SIM_COSIM,
                )
            )
        else:
            results.append(
                TargetResult(
                    name=ALIAS_HPS_SIM_COSIM,
                    group=TargetId.HPS,
                    description=(
                        "Verilator fabric simulator + Spike tandem lockstep addon "
                        "(C++20, CMake + Conan 2)"
                    ),
                    ready=False,
                    in_group_alias=False,
                    outputs=(str(cosim_cfg.binary), str(cosim_cfg.compile_commands)),
                    blockers=tuple(cosim_blockers),
                )
            )

        cosim_test_blockers = [*cosim_blockers, *test_blockers]
        if not cosim_test_blockers:
            assert cargo.path is not None
            hps = project.hps
            cosim_bin_abs = str(project.root / str(cosim_cfg.binary))
            root_abs = str(project.root)
            cosim_env_prefix = (
                f"INGRID_SIM_BIN={shq(cosim_bin_abs)} "
                f"INGRID_ROOT={shq(root_abs)} "
                "INGRID_SIM_COSIM=1 "
                "INGRID_SIM_EXTRA_ARGS=--cosim "
            )
            cosim_cargo_cmds = [
                cosim_env_prefix
                + shjoin(
                    [
                        str(cargo.path),
                        "test",
                        "--locked",
                        "--manifest-path",
                        str(hps.manifest),
                        "--target-dir",
                        str(hps.cargo_dir),
                        "-p",
                        pkg,
                        "--test",
                        test_name,
                    ]
                )
                for pkg, test_name in sim_cfg.test_targets
            ]
            cosim_test_inputs = tuple(
                dict.fromkeys(
                    (
                        cosim_cfg.binary,
                        *sim_cfg.firmware_inputs,
                        *sim_cfg.extra_test_inputs,
                        hps.manifest,
                        hps.lockfile,
                        *hps.sources,
                        *hps.generated_inputs,
                        *sim_cfg.test_sources,
                    )
                )
            )
            edges.append(
                NinjaEdge(
                    rule="CARGO_HPS_SIM_TEST",
                    outputs=(cosim_cfg.test_stamp,),
                    inputs=cosim_test_inputs,
                    command=(
                        "mkdir -p build/test && "
                        + " && ".join(cosim_cargo_cmds)
                        + f" && touch {shq(str(cosim_cfg.test_stamp))}"
                    ),
                    description=(
                        "cargo Rust HPS <-> Verilator fabric E2E tests with Spike lockstep cosim"
                    ),
                )
            )
            aliases.append(
                NinjaAlias(ALIAS_TEST_HPS_SIM_COSIM, (str(cosim_cfg.test_stamp),))
            )
            results.append(
                TargetResult(
                    name=ALIAS_TEST_HPS_SIM_COSIM,
                    group=None,
                    description=(
                        "Rust HPS <-> Verilator fabric E2E tests with Spike tandem lockstep "
                        "checking enabled"
                    ),
                    ready=True,
                    outputs=(str(cosim_cfg.test_stamp),),
                    ninja_target=ALIAS_TEST_HPS_SIM_COSIM,
                )
            )
        else:
            results.append(
                TargetResult(
                    name=ALIAS_TEST_HPS_SIM_COSIM,
                    group=None,
                    description=(
                        "Rust HPS <-> Verilator fabric E2E tests with Spike tandem lockstep "
                        "checking enabled"
                    ),
                    ready=False,
                    outputs=(str(cosim_cfg.test_stamp),),
                    blockers=tuple(cosim_test_blockers),
                )
            )

    return edges, aliases, results


# ---------------------------------------------------------------------------
# image toolchain container (shared prerequisite for the linux/sd-image flow)
# ---------------------------------------------------------------------------


def _container_root(project: ProjectConfig) -> str:
    """Host path for podman mounts: strip the distrobox /run/host prefix."""
    root = str(project.root)
    marker = "/run/host"
    if root.startswith(marker + "/"):
        root = root[len(marker):]
    return root


def _container_run(project: ProjectConfig, inv, argv: list[str]) -> str:
    """podman run --rm -v <root>:/work:z -w /work ingrid-image <argv>"""
    podman = inv.resolve(ToolId.PODMAN)
    assert podman.found
    return shjoin([
        *podman.argv(), "run", "--rm",
        "-v", f"{_container_root(project)}:/work:z",
        "-w", "/work",
        project.image.container_name,
        *argv,
    ])


def _image_container(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    """Build the pinned ingrid-image toolchain container when stale."""
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    podman = inv.resolve(ToolId.PODMAN)
    if not podman.found:
        b = _missing_tool_blocker(inv, ToolId.PODMAN, "required to build/run the toolchain container")
        assert b is not None
        results.append(TargetResult(
            name="image-container", group=None,
            description="pinned ingrid-image toolchain container",
            ready=False, blockers=(b,)))
        return edges, aliases, results

    stamp = _P("build/image/container.stamp")
    cmd = shjoin([
        *podman.argv(), "build", "-t", project.image.container_name,
        "-f", str(project.image.containerfile),
        str(_container_root(project)),
    ]) + " && " + shjoin([
        *podman.argv(), "image", "inspect", "--format", "{{.Id}}",
        project.image.container_name,
    ]) + f" > {shq('build/image/container-id.txt')} && touch {shq(str(stamp))}"
    edges.append(NinjaEdge(
        rule="CONTAINER_BUILD",
        outputs=(stamp,),
        inputs=(project.image.containerfile,),
        command=cmd,
        description="podman build ingrid-image (pinned toolchain container)",
    ))
    aliases.append(NinjaAlias("image-container", (str(stamp),)))
    results.append(TargetResult(
        name="image-container", group=None,
        description="pinned ingrid-image toolchain container (digest-pinned Debian trixie)",
        ready=True, outputs=(str(stamp),), ninja_target="image-container"))
    return edges, aliases, results


def _source_stamp_path(source: SourceCheckout) -> PurePosixPath:
    return PurePosixPath("build/src") / f"{source.name}.srcstamp"


# ---------------------------------------------------------------------------
# linux: U-Boot + kernel source builds (container-native; Kbuild owns deps)
# ---------------------------------------------------------------------------


def _kernel_release(project: ProjectConfig) -> str:
    """Derive the kernel release from the pinned source tree's Makefile."""
    makefile = project.root / "build/src/linux/Makefile"
    try:
        text = makefile.read_text()
    except OSError:
        return ""
    vals: dict[str, str] = {}
    for name in ("VERSION", "PATCHLEVEL", "SUBLEVEL", "EXTRAVERSION"):
        m = re.search(rf"^{name} = (.+)$", text, re.M)
        vals[name] = m.group(1).strip() if m else ""
    rel = f"{vals['VERSION']}.{vals['PATCHLEVEL']}.{vals['SUBLEVEL']}{vals['EXTRAVERSION']}"
    return rel if rel != ".." else ""


def _linux(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    container = inv.resolve(ToolId.CONTAINER_IMAGE)
    python = inv.resolve(ToolId.PYTHON)
    assert python.path is not None
    py = str(python.path)
    uboot = project.source("uboot")
    linux = project.source("linux")
    k = project.linux
    img = project.image

    # Standalone U-Boot boot script target (`boot.cmd` -> `boot.scr`): needs
    # only the ingrid-image container (`mkimage`), never `qemu-arm-binfmt` or
    # U-Boot/Linux source checkouts. `_sd_image()` reuses the same output.
    boot_cmd = img.boot_cmd_file
    boot_scr = img.bootfiles_dir / img.boot.boot_script
    if container.found:
        edges.append(NinjaEdge(
            rule="BOOT_CMD",
            outputs=(boot_cmd,),
            inputs=(_P("build.py"), _P("pybuild/config/image.py")),
            command=shjoin([
                py, "-c",
                "from pybuild.config.image import main; import sys; raise SystemExit(main(sys.argv[1:]))",
                "--root", str(project.root),
                "--out", str(boot_cmd),
            ]),
            description=f"render U-Boot boot script source ({boot_cmd})",
            restat=True,
        ))
        edges.append(NinjaEdge(
            rule="MKIMAGE_SCRIPT",
            outputs=(boot_scr,),
            inputs=(boot_cmd,),
            command=_container_run(project, inv, [
                "bash", "-c",
                f"mkdir -p /work/{img.bootfiles_dir} && "
                f"mkimage -A arm -T script -C none -a 0 -e 0 "
                f"-d /work/{boot_cmd} /work/{boot_scr}",
            ]),
            description="mkimage boot.scr (U-Boot boot script image)",
        ))
        aliases.append(NinjaAlias("boot-script", (str(boot_scr),)))
        results.append(TargetResult(
            name="boot-script",
            group=TargetId.LINUX,
            description="U-Boot boot script (boot.cmd -> boot.scr)",
            ready=True,
            outputs=(str(boot_cmd), str(boot_scr)),
            ninja_target="boot-script",
        ))
    else:
        b = _missing_tool_blocker(inv, ToolId.CONTAINER_IMAGE, "mkimage runs in the toolchain container")
        assert b is not None
        results.append(TargetResult(
            name="boot-script",
            group=TargetId.LINUX,
            description="U-Boot boot script (boot.cmd -> boot.scr)",
            ready=False,
            outputs=(str(boot_cmd), str(boot_scr)),
            blockers=(b,),
        ))

    blockers: list[Blocker] = []
    if not container.found:
        b = _missing_tool_blocker(inv, ToolId.CONTAINER_IMAGE, "the U-Boot/kernel cross builds run in it")
        assert b is not None
        blockers.append(b)
    if not (project.root / str(uboot.dest)).is_dir():
        blockers.append(Blocker(
            kind=BlockerKind.SOURCE_NOT_FETCHED,
            message=f"pinned U-Boot source ({uboot.ref}, {uboot.repo}) is not fetched to {uboot.dest}",
            remedy="Run: ingrid sources fetch uboot",
        ))
    if not (project.root / str(linux.dest)).is_dir():
        blockers.append(Blocker(
            kind=BlockerKind.SOURCE_NOT_FETCHED,
            message=f"pinned Linux source ({linux.ref}, {linux.repo}) is not fetched to {linux.dest}",
            remedy="Run: ingrid sources fetch linux",
        ))

    if blockers:
        for name, desc, outs in (
            ("uboot-defconfig", f"U-Boot {k.uboot_defconfig} (out-of-tree)", (str(k.uboot_build_dir / ".config"),)),
            ("uboot", "U-Boot + SPL image (u-boot-with-spl.sfp)", (str(k.uboot_build_dir / k.uboot_target),)),
            ("kernel-config", "kernel socfpga_defconfig + fragment", (str(k.kernel_build_dir / ".config"),)),
            ("kernel", "kernel zImage + board DTB", (str(k.kernel_build_dir / "arch/arm/boot/zImage"),)),
            ("kernel-modules", f"modules install (staged for /lib/modules)", (str(k.modules_dir / "modules.ok"),)),
        ):
            results.append(TargetResult(name=name, group=TargetId.LINUX, description=desc,
                                        ready=False, outputs=outs, blockers=tuple(blockers)))
        return edges, aliases, results

    jobs = f"-j{os.cpu_count() or 4}"

    def make_cmd(src: PurePosixPath, out: PurePosixPath, *targets: str) -> str:
        return _container_run(project, inv, [
            "make", "-C", f"/work/{src}", f"O=/work/{out}",
            "ARCH=arm", f"CROSS_COMPILE={k.cross_prefix}",
            jobs, *targets,
        ])

    # --- U-Boot --------------------------------------------------------------
    uboot_frag = k.uboot_config_fragment
    uboot_patch = k.uboot_source_patch
    uboot_hps_patch = k.uboot_hps_patch
    uboot_config_cmd = _container_run(project, inv, [
        "bash", "-c",
        f"if patch --dry-run --reverse -p1 -d /work/{uboot.dest} "
        f"< /work/{uboot_patch} >/dev/null 2>&1; then "
        f"echo 'U-Boot SoCFPGA source fix already applied'; "
        f"else patch --batch --forward -p1 -d /work/{uboot.dest} "
        f"< /work/{uboot_patch}; fi && "
        f"if patch --dry-run --reverse -p1 -d /work/{uboot.dest} "
        f"< /work/{uboot_hps_patch} >/dev/null 2>&1; then "
        f"echo 'DE10-Nano U-Boot HPS QTS patch already applied'; "
        f"else patch --batch --forward -p1 -d /work/{uboot.dest} "
        f"< /work/{uboot_hps_patch}; fi && "
        f"cd /work/{k.uboot_build_dir} && "
        f"make -f /work/{uboot.dest}/Makefile O=/work/{k.uboot_build_dir} ARCH=arm "
        f"CROSS_COMPILE={k.cross_prefix} {k.uboot_defconfig} && "
        f"/work/{uboot.dest}/scripts/kconfig/merge_config.sh -m .config /work/{uboot_frag} "
        f"> /dev/null && "
        f"make -f /work/{uboot.dest}/Makefile O=/work/{k.uboot_build_dir} ARCH=arm "
        f"CROSS_COMPILE={k.cross_prefix} olddefconfig",
    ])
    edges.append(NinjaEdge(
        rule="UBOOT_CONFIG",
        outputs=(k.uboot_build_dir / ".config",),
        implicit=(_source_stamp_path(uboot), uboot_frag, uboot_patch, uboot_hps_patch),
        command=uboot_config_cmd,
        description=f"u-boot {k.uboot_defconfig} + fragment ({uboot_frag})",
        pool=POOL_KBUILD,
    ))
    edges.append(NinjaEdge(
        rule="UBOOT_BUILD",
        outputs=(k.uboot_build_dir / k.uboot_target,),
        inputs=(k.uboot_build_dir / ".config",),
        implicit=(_source_stamp_path(uboot), uboot_patch, uboot_hps_patch),
        command=make_cmd(uboot.dest, k.uboot_build_dir, k.uboot_target),
        description=f"u-boot {k.uboot_target} (SPL + U-Boot, SoC BootROM image)",
        pool=POOL_KBUILD,
        restat=True,
    )
    )
    aliases.append(NinjaAlias("uboot-defconfig", (str(k.uboot_build_dir / ".config"),)))
    aliases.append(NinjaAlias("uboot", (str(k.uboot_build_dir / k.uboot_target),)))
    results.append(TargetResult(
        name="uboot-defconfig", group=TargetId.LINUX,
        description=f"U-Boot {k.uboot_defconfig} (out-of-tree)",
        ready=True, outputs=(str(k.uboot_build_dir / ".config"),), ninja_target="uboot-defconfig"))
    results.append(TargetResult(
        name="uboot", group=TargetId.LINUX,
        description="U-Boot + SPL image (u-boot-with-spl.sfp, pinned commit)",
        ready=True, outputs=(str(k.uboot_build_dir / k.uboot_target),), ninja_target="uboot"))

    # --- kernel ---------------------------------------------------------------
    krel = _kernel_release(project)
    frag = k.kernel_config_fragment
    def kern_make(*targets: str, extra: str = "") -> str:
        # canonical out-of-tree form: run make FROM the O= dir against the
        # source tree's Makefile (avoids -C/O= sub-make cwd quirks)
        return _container_run(project, inv, [
            "bash", "-c",
            f"cd /work/{k.kernel_build_dir} && make -f /work/{linux.dest}/Makefile "
            f"O=/work/{k.kernel_build_dir} ARCH=arm "
            f"CROSS_COMPILE={k.cross_prefix} {jobs} {extra} {(' '.join(targets)).strip()}",
        ])

    merge_cmd = _container_run(project, inv, [
        "bash", "-c",
        f"if patch --dry-run --reverse -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_ddr_cache_patch} >/dev/null 2>&1; then "
        f"echo 'DE10-Nano DDR/cache UIO device-tree patch stack already applied'; "
        f"elif patch --dry-run --forward -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_ddr_cache_patch} >/dev/null 2>&1; then "
        f"patch --batch --forward -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_ddr_cache_patch}; "
        f"else "
        f"if patch --dry-run --reverse -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_source_patch} >/dev/null 2>&1; then "
        f"echo 'DE10-Nano Linux device-tree patch already applied'; "
        f"else patch --batch --forward -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_source_patch}; fi && "
        f"if patch --dry-run --reverse -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_uio_patch} >/dev/null 2>&1; then "
        f"echo 'DE10-Nano BRAM UIO device-tree patch already applied'; "
        f"else patch --batch --forward -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_uio_patch}; fi && "
        f"if patch --dry-run --reverse -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_uio_mbox_patch} >/dev/null 2>&1; then "
        f"echo 'DE10-Nano mailbox UIO device-tree patch already applied'; "
        f"else patch --batch --forward -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_uio_mbox_patch}; fi && "
        f"if patch --dry-run --reverse -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_uio_mbox_irq_patch} >/dev/null 2>&1; then "
        f"echo 'DE10-Nano mailbox UIO IRQ device-tree patch already applied'; "
        f"else patch --batch --forward -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_uio_mbox_irq_patch}; fi && "
        f"if patch --dry-run --reverse -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_serial_patch} >/dev/null 2>&1; then "
        f"echo 'DE10-Nano serial console settings already present'; "
        f"else patch --batch --forward -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_serial_patch}; fi && "
        f"patch --batch --forward -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_ddr_cache_patch}; fi && "
        f"cd /work/{k.kernel_build_dir} && "
        f"make -f /work/{linux.dest}/Makefile O=/work/{k.kernel_build_dir} ARCH=arm "
        f"CROSS_COMPILE={k.cross_prefix} {k.kernel_defconfig} && "
        f"/work/{linux.dest}/scripts/kconfig/merge_config.sh -m .config /work/{frag} "
        f"> /dev/null && "
        f"make -f /work/{linux.dest}/Makefile O=/work/{k.kernel_build_dir} ARCH=arm "
        f"CROSS_COMPILE={k.cross_prefix} olddefconfig",
    ])
    kernel_patches = (
        k.kernel_source_patch,
        k.kernel_serial_patch,
        k.kernel_uio_patch,
        k.kernel_uio_mbox_patch,
        k.kernel_uio_mbox_irq_patch,
        k.kernel_ddr_cache_patch,
    )
    edges.append(NinjaEdge(
        rule="KERNEL_CONFIG",
        outputs=(k.kernel_build_dir / ".config",),
        implicit=(_source_stamp_path(linux), frag, *kernel_patches),
        command=merge_cmd,
        description=f"kernel {k.kernel_defconfig} + fragment ({frag})",
        pool=POOL_KBUILD,
    ))
    dtb_out = k.kernel_build_dir / "arch/arm/boot/dts/intel/socfpga" / k.kernel_dtb
    edges.append(NinjaEdge(
        rule="KERNEL_BUILD",
        outputs=(k.kernel_build_dir / "arch/arm/boot/zImage", dtb_out),
        inputs=(k.kernel_build_dir / ".config",),
        implicit=(_source_stamp_path(linux), *kernel_patches),
        # `dtbs` (not per-file targets): subdir DTBs have no top-level rule
        command=kern_make("zImage", "dtbs"),
        description="kernel zImage + socfpga_cyclone5_de10nano.dtb",
        pool=POOL_KBUILD,
        restat=True,
    )
    )
    edges.append(NinjaEdge(
        rule="KERNEL_MODULES",
        outputs=(k.modules_dir / "modules.ok",),
        inputs=(k.kernel_build_dir / ".config",),
        implicit=(_source_stamp_path(linux), *kernel_patches),
        command=kern_make("modules") + " && " + _container_run(project, inv, [
            "bash", "-c",
            f"cd /work/{k.kernel_build_dir} && make -f /work/{linux.dest}/Makefile "
            f"O=/work/{k.kernel_build_dir} ARCH=arm CROSS_COMPILE={k.cross_prefix} "
            f"INSTALL_MOD_PATH=/work/{k.modules_dir} modules_install",
        ]) + f" && touch {shq(str(k.modules_dir / 'modules.ok'))}",
        description=f"kernel modules install (staged: {k.modules_dir})",
        pool=POOL_KBUILD,
    ))
    aliases.append(NinjaAlias("kernel-config", (str(k.kernel_build_dir / ".config"),)))
    aliases.append(NinjaAlias("kernel", (str(k.kernel_build_dir / "arch/arm/boot/zImage"), str(dtb_out))))
    aliases.append(NinjaAlias("kernel-modules", (str(k.modules_dir / "modules.ok"),)))
    results.append(TargetResult(
        name="kernel-config", group=TargetId.LINUX,
        description=f"kernel {k.kernel_defconfig} + fragment",
        ready=True, outputs=(str(k.kernel_build_dir / ".config"),), ninja_target="kernel-config"))
    results.append(TargetResult(
        name="kernel", group=TargetId.LINUX,
        description=f"Linux {krel or '(pinned commit)'} zImage + {k.kernel_dtb}",
        ready=True, outputs=(str(k.kernel_build_dir / "arch/arm/boot/zImage"), str(dtb_out)),
        ninja_target="kernel"))
    results.append(TargetResult(
        name="kernel-modules", group=TargetId.LINUX,
        description="matching kernel modules (staged for /lib/modules)",
        ready=True, outputs=(str(k.modules_dir / "modules.ok"),), ninja_target="kernel-modules"))
    return edges, aliases, results


# ---------------------------------------------------------------------------
# sd-image: Debian rootfs + image assembly (container-native, unprivileged)
# ---------------------------------------------------------------------------


def _sd_image(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    img = project.image
    k = project.linux

    blockers: list[Blocker] = []
    if not inv.resolve(ToolId.CONTAINER_IMAGE).found:
        b = _missing_tool_blocker(inv, ToolId.CONTAINER_IMAGE, "the rootfs bootstrap and image assembly run in it")
        assert b is not None
        blockers.append(b)
    if not inv.resolve(ToolId.QEMU_ARM_BINFMT).found:
        b = _missing_tool_blocker(inv, ToolId.QEMU_ARM_BINFMT,
                                  "required to execute Debian armhf maintainer scripts during the bootstrap")
        assert b is not None
        blockers.append(b)
    creds = img.credentials
    if creds.mode is None:
        blockers.append(Blocker(
            kind=BlockerKind.MISSING_INPUT,
            message="no first-boot credentials configured (no shared default password is ever baked in)",
            remedy=(
                "Add to ingrid.local.toml (git-ignored):\n"
                "  [image.credentials]\n"
                '  root_password_hash = "<output of: openssl passwd -6>"\n'
                "  and/or root_authorized_keys = \"path/to/id_ed25519.pub\""
            ),
        ))
    if creds.root_authorized_keys is not None and not (project.root / str(creds.root_authorized_keys)).is_file():
        blockers.append(Blocker(
            kind=BlockerKind.MISSING_INPUT,
            message=f"authorized keys file {creds.root_authorized_keys} (ingrid.local.toml) does not exist",
            remedy="Point root_authorized_keys at an existing OpenSSH public key file.",
        ))

    tree = img.rootfs_tree
    bootfiles = img.bootfiles_dir

    if blockers:
        for name, desc, outs in (
            ("rootfs-bootstrap", f"Debian {img.debian.codename} armhf rootfs (pinned snapshot)", (str(tree),)),
            ("rootfs-customize", "headless config: ssh, network, credentials, modules", (str(tree / ".customized"),)),
            ("sd-image", "source-built SD-card image (never the factory image)", (str(img.image_file),)),
        ):
            results.append(TargetResult(name=name, group=TargetId.SD_IMAGE, description=desc,
                                        ready=False, outputs=outs, blockers=tuple(blockers)))
        return edges, aliases, results

    include_list = ",".join(img.packages.packages)
    mm_cmd = _container_run(project, inv, [
        "mmdebstrap",
        "--architectures=armhf",
        "--mode=fakechroot",
        f"--variant={'essential' if img.packages.essential else 'custom'}",
        "--format=directory",
        "--hook-dir=/usr/share/mmdebstrap/hooks/merged-usr",
        *( ["--include=?essential"] if img.packages.essential else [] ),
        f"--include={include_list}",
        "--aptopt=Acquire::Check-Valid-Until false",
        img.debian.codename,
        f"/work/{tree}",
        img.debian.snapshot_url,
    ])
    edges.append(NinjaEdge(
        rule="ROOTFS_BOOTSTRAP",
        outputs=(img.rootfs_dir_stamp,),
        # All Debian inputs are already reflected in the generated command.
        # Depending on the whole image config module makes unrelated boot
        # settings rerun mmdebstrap against an existing, non-empty rootfs.
        # mmdebstrap requires an empty destination directory, so recreate its
        # generated tree whenever the package list or snapshot changes.
        command=(
            f"rm -rf {shq(str(tree))} {shq(str(img.rootfs_dir_stamp))} && "
            + mm_cmd
            + f" && touch {shq(str(img.rootfs_dir_stamp))}"
        ),
        description=f"mmdebstrap {img.debian.codename} armhf @ {img.debian.snapshot_timestamp}",
    ))

    creds_args: list[str] = []
    if creds.root_password_hash:
        creds_args += ["--password-hash", creds.root_password_hash]
    if creds.root_authorized_keys:
        creds_args += ["--authorized-keys", f"/work/{creds.root_authorized_keys}"]
    mac_args = ["--mac-address", img.mac_address] if img.mac_address else []
    ghrd_rbf = project.platform.baseline_build_dir / f"{project.platform.baseline_project}.rbf"
    rbf = ["--fpga-rbf", f"/work/{ghrd_rbf}"] if img.include_fpga_rbf else []
    rbf_inputs = (ghrd_rbf,) if img.include_fpga_rbf else ()
    fpga_boot_args: list[str] = []
    if img.boot.fpga_rbf_file:
        fpga_boot_args += ["--fpga-rbf-file", img.boot.fpga_rbf_file]
    fpga_boot_args += ["--fpga-load-addr", img.boot.fpga_load_addr]
    fpga_boot_args.append(
        "--enable-fpga-bridges" if img.boot.enable_fpga_bridges else "--no-enable-fpga-bridges"
    )
    console_args = ["--console", img.boot.console] if img.boot.console else []
    extra_boot_args = ["--extra-bootargs", img.boot.extra_bootargs] if img.boot.extra_bootargs else []

    custom_cmd = _container_run(project, inv, [
        "bash", "image/sd/customize-rootfs.sh",
        "--tree", f"/work/{tree}",
        "--modules", f"/work/{k.modules_dir}",
        "--bootfiles", f"/work/{bootfiles}",
        "--kernel-release", _kernel_release(project) or "unknown",
        "--hostname", img.boot.hostname,
        *console_args, *extra_boot_args,
        "--root-device", img.boot.root_device,
        "--boot-partition", img.boot.boot_partition,
        "--kernel-addr", img.boot.kernel_addr,
        "--fdt-addr", img.boot.fdt_addr,
        "--fdt-file", img.boot.fdt_file,
        "--kernel-image", img.boot.kernel_image,
        "--debian-snapshot", img.debian.snapshot_url,
        "--runtime-suite", img.debian.runtime_suite,
        "--runtime-mirror", img.debian.runtime_mirror,
        *creds_args, *mac_args, *rbf, *fpga_boot_args,
    ]) + f" && touch {shq(str(tree / '.customized'))} && touch {shq(str(img.rootfs_custom_stamp))}"
    edges.append(NinjaEdge(
        rule="ROOTFS_CUSTOMIZE",
        outputs=(img.rootfs_custom_stamp,),
        # customize-rootfs copies both boot artifacts; without explicit
        # dependencies Ninja can package stale kernels or device trees.
        inputs=(
            k.modules_dir / "modules.ok",
            img.rootfs_dir_stamp,
            k.kernel_build_dir / "arch/arm/boot/zImage",
            k.kernel_build_dir / "arch/arm/boot/dts/intel/socfpga" / k.kernel_dtb,
            *rbf_inputs,
        ),
        implicit=(
            _P("image/sd/customize-rootfs.sh"),
            _P("image/kernel-fragment.config"),
            _P("build.py"),
            *(
                (_P("ingrid.local.toml"),)
                if (project.root / "ingrid.local.toml").is_file()
                else ()
            ),
            *((creds.root_authorized_keys,) if creds.root_authorized_keys else ()),
        ),
        command=custom_cmd,
        description="rootfs finalize: modules, network/ssh/console/credentials, boot files",
    ))

    # boot.scr is produced once by `_linux()`'s standalone `boot-script`
    # chain (`BOOT_CMD` -> `MKIMAGE_SCRIPT`) and consumed here by IMAGE_ASSEMBLE.

    layout = img.layout
    a2, fat, root = (layout.partitions[0], layout.partitions[1], layout.partitions[2])
    assemble_cmd = _container_run(project, inv, [
        "bash", "image/sd/assemble-image.sh",
        "--image", f"/work/{img.image_file}",
        "--size-mib", str(layout.image_size_mib),
        "--uboot-sfp", f"/work/{k.uboot_build_dir / k.uboot_target}",
        "--bootfiles", f"/work/{bootfiles}",
        "--rootfs-tree", f"/work/{tree}",
        "--a2-start-sector", str(layout.sector_of(1)),
        "--a2-size-mib", str(a2.size_mib),
        "--fat-start-sector", str(layout.sector_of(2)),
        "--fat-size-mib", str(fat.size_mib),
        "--root-start-sector", str(layout.sector_of(3)),
        "--uboot-env-offset", hex(layout.uboot_env_offset),
    ])
    edges.append(NinjaEdge(
        rule="IMAGE_ASSEMBLE",
        outputs=(img.image_file, img.info_file),
        inputs=(
            img.rootfs_custom_stamp,
            bootfiles / img.boot.boot_script,
            k.uboot_build_dir / k.uboot_target,
        ),
        implicit=(
            _P("image/sd/assemble-image.sh"),
            _P("build.py"),
        ),
        command=assemble_cmd,
        description=f"assemble {img.image_file.name} (MBR: a2 + FAT + ext4)",
    ))

    aliases.append(NinjaAlias("rootfs-bootstrap", (str(img.rootfs_dir_stamp),)))
    aliases.append(NinjaAlias("rootfs", (str(img.rootfs_custom_stamp), str(bootfiles / img.boot.boot_script))))
    results.append(TargetResult(
        name="rootfs-bootstrap", group=TargetId.SD_IMAGE,
        description=f"Debian {img.debian.release_version} '{img.debian.codename}' armhf (snapshot {img.debian.snapshot_timestamp})",
        ready=True, outputs=(str(img.rootfs_dir_stamp),), ninja_target="rootfs-bootstrap"))
    results.append(TargetResult(
        name="rootfs-customize", group=TargetId.SD_IMAGE,
        description="headless config: ssh, networkd, credentials, modules, boot files",
        ready=True, outputs=(str(img.rootfs_custom_stamp),), ninja_target="rootfs"))
    results.append(TargetResult(
        name="sd-image", group=TargetId.SD_IMAGE,
        description=f"source-built SD image ({layout.image_size_mib} MiB; a2 + FAT + ext4)",
        ready=True, outputs=(str(img.image_file), str(img.info_file)), ninja_target="sd-image"))
    return edges, aliases, results


# ---------------------------------------------------------------------------
# manifest assembly
# ---------------------------------------------------------------------------


def _regenerate_edge(project: ProjectConfig, inv) -> NinjaEdge:
    python = inv.resolve(ToolId.PYTHON)
    assert python.path is not None
    deps: list[PurePosixPath] = []
    # The typed build-system implementation (pybuild) and the project
    # description (build.py) both drive manifest generation.
    pkg_dir = project.root / "pybuild"
    if pkg_dir.is_dir():
        deps.extend(
            _P(str(p.relative_to(project.root)))
            for p in sorted(pkg_dir.rglob("*.py"))
            if "__pycache__" not in p.parts
        )
    if (project.root / "build.py").is_file():
        deps.append(_P("build.py"))
    for name in ("pyproject.toml", "ingrid.toml", "ingrid.local.toml", "uv.lock", "docs-site/nav.toml"):
        if (project.root / name).is_file():
            deps.append(_P(name))
    return NinjaEdge(
        rule="REGENERATE",
        outputs=(project.ninja_file,),
        implicit=tuple(deps),
        command=shjoin([str(python.path), "-m", "pybuild", "_regenerate"]),
        description="regenerating build/build.ninja (ingrid)",
        restat=True,
    )


_CONTAINER_NATIVE_RULES = frozenset({
    "UBOOT_CONFIG", "UBOOT_BUILD", "KERNEL_CONFIG", "KERNEL_BUILD",
    "KERNEL_MODULES", "ROOTFS_BOOTSTRAP", "ROOTFS_CUSTOMIZE",
    "MKIMAGE_SCRIPT", "IMAGE_ASSEMBLE",
})


def _write_image_info(project: ProjectConfig, inv) -> None:
    """Typed provenance record for the produced image (disposable, git-ignored)."""
    img = project.image
    k = project.linux
    uboot = project.source("uboot")
    linux = project.source("linux")
    container = inv.resolve(ToolId.CONTAINER_IMAGE)
    lines = [
        "ingrid source-built SD image -- provenance record",
        f"generated: build/image/{img.image_file.name}",
        "",
        "[sources]",
        f"uboot: {uboot.repo} @ {uboot.ref.value} (tag {uboot.tag})",
        f"linux: {linux.repo} @ {linux.ref.value} (tag {linux.tag})",
        f"kernel release: {_kernel_release(project)}",
        f"kernel defconfig: {k.kernel_defconfig} + {k.kernel_config_fragment}",
        f"uboot defconfig: {k.uboot_defconfig} + {k.uboot_config_fragment}",
        f"uboot source fix: {k.uboot_source_patch} (SoCFPGA raw MMC offset hook)",
        f"uboot HPS QTS patch: {k.uboot_hps_patch} (saved DE10-Nano handoff)",
        f"kernel board DT patch: {k.kernel_source_patch} (DE10-Nano lightweight H2F bridge)",
        f"kernel UIO BRAM patch: {k.kernel_uio_patch} (GHRD BRAM UIO node, 0xff220000-0xff23ffff)",
        f"kernel UIO mailbox patch: {k.kernel_uio_mbox_patch} (GHRD mailbox UIO node, 0xff208000)",
        f"kernel UIO mailbox IRQ patch: {k.kernel_uio_mbox_irq_patch} (f2h_irq0[3] / GIC SPI 43 / level-high)",
        f"kernel serial recovery patch: {k.kernel_serial_patch}",
        f"kernel DDR/cache UIO patch: {k.kernel_ddr_cache_patch} (64 MiB reserved-memory @ 0x30000000, ingrid-ddr/ingrid-cache UIO, 32 KiB BRAM, fpga_bridge3)",
        "",
        "[debian]",
        f"codename: {img.debian.codename} ({img.debian.release_version} stable at pin time)",
        f"snapshot: {img.debian.snapshot_url}",
        f"packages: essential={'yes' if img.packages.essential else 'no'} + {', '.join(img.packages.packages)}",
        "",
        "[tools]",
        f"cross toolchain: {k.cross_prefix} (ingrid-image container: "
        f"{inv.version(ToolId.ARM_LINUX_GNUEABIHF_GCC).version or 'unknown'})",
        f"toolchain container: {container.detail or 'unknown'}",
        f"binfmt: {inv.version(ToolId.QEMU_ARM_BINFMT).version or 'kernel handler (no version)'}",
        "",
        "[image]",
        "layout: MBR; p1 0xa2 (raw u-boot-with-spl.sfp) + p2 FAT32 boot + p3 ext4 rootfs; first boot grows p3 and ext4 to the SD-card capacity",
        f"size: {img.layout.image_size_mib} MiB",
        f"boot: console={img.boot.console or 'disabled'} root={img.boot.root_device} "
        f"script={img.boot.boot_script} kernel-load={img.boot.kernel_addr} "
        f"fdt-load={img.boot.fdt_addr} fpga-rbf={img.boot.fpga_rbf_file or 'none'} "
        f"fpga-load={img.boot.fpga_load_addr} bridges={'enabled' if img.boot.enable_fpga_bridges else 'disabled'}",
        "autoboot: 2-second default delay, load mmc 0:2 0x02100000 boot.scr, source 0x02100000",
        f"credentials: {img.credentials.mode.value if img.credentials.mode else 'none'}"
        " (hash/keys from ingrid.local.toml; never stored here)",
        f"ethernet MAC: {img.mac_address or 'systemd persistent policy'}",
        "runtime package management: apt and ca-certificates installed; APT indexes are omitted, run apt update before installing",
        "runtime DNS: systemd-networkd DHCP feeds systemd-resolved; /etc/resolv.conf uses its stub resolver",
        "",
        "HARDWARE STATUS: predecessor image SHA-256 5ff7f97a25cad13bebad74d8c22d0ad3d5ae0b58dd5a0172a5533b4b7b535766",
        "reached Debian 13 multi-user.target and accepted SSH login. A later",
        "candidate was flashed and the first-boot service expanded the card to a",
        "59 GiB root filesystem. APT DNS failed because the",
        "rootfs lacked systemd-resolved (split into its own Debian 13 package).",
        "The current source adds systemd-resolved and ca-certificates, and checks",
        "that the resolver unit, resolvectl, and CA bundle exist. DNS on the",
        "rebuilt candidate still needs hardware retesting.",
        f"Linux serial console: {img.boot.console or 'disabled'}; SSH is also available.",
    ]
    info_path = project.root / str(img.info_file)
    write_if_changed(info_path, "\n".join(lines) + "\n")


_RULES: tuple[NinjaRule, ...] = (
    NinjaRule("REGENERATE", "regenerating build.ninja", generator=True, restat=True),
    NinjaRule("BENDER_FLIST", "bender source list $out"),
    NinjaRule("MAP_GENERATE", "generate declarative register map"),
    NinjaRule("ZIG_IMAGE", "zig build/link freestanding firmware $out"),
    NinjaRule("ZIG_KERNEL", "zig build freestanding RV64IM kernel $out"),
    NinjaRule("ZIG_KERNEL_TEST", "zig build test kernel host tests $out"),
    NinjaRule("ELF_VIEWS", "ELF dis/map views + region check $out"),
    NinjaRule("ZIG_OBJCOPY", "zig objcopy raw firmware image $out"),
    NinjaRule("RV64_AUDIT", "ISA + ELF/raw image audit $out"),
    NinjaRule("DTC_COMPILE", "dtc compile device tree $out"),
    NinjaRule("OPENSBI_BUILD", "build OpenSBI platform/generic $out"),
    NinjaRule("OPENSBI_AUDIT", "audit OpenSBI ELF/sign-extension/PMP $out"),
    NinjaRule("LINUX_RV64_DTS", "render Linux 6.12 DTS $out"),
    NinjaRule("LINUX_RV64_BUILD", "build Buildroot RV64IMAC Linux 6.12 + initramfs $out"),
    NinjaRule("LINUX_RV64_AUDIT", "audit RV64IMAC Linux Image/ELF/DTB $out"),
    NinjaRule("BIN2HEX", "$$readmemh image $out"),
    NinjaRule("CARGO_BUILD", "cargo cross-build $out"),
    NinjaRule("CARGO_CHECK", "cargo compile check $out"),
    NinjaRule("CARGO_TEST", "cargo check/test HPS workspace $out"),
    NinjaRule("CARGO_HPS_SIM_TEST", "cargo HPS <-> Verilator E2E tests $out"),
    NinjaRule("VERILATOR_LINT", "verilator lint $out"),
    NinjaRule("VERILATOR_HPS_SIM", "cmake+conan build Verilator HPS fabric simulator $out"),
    NinjaRule("CPP_LINT_TIDY", "clang-tidy C++20 analysis $out"),
    NinjaRule("CPP_LINT_FORMAT", "clang-format C++20 style check $out"),
    NinjaRule("CPP_LINT_CPPCHECK", "cppcheck C++20 analysis $out"),
    NinjaRule("QUARTUS_PROJECT", "quartus_sh project $out"),
    NinjaRule("QUARTUS_COMPILE", "quartus_sh --flow compile [pool: quartus]"),
    NinjaRule("QUARTUS_COMPILE_FAST", "quartus fast dev compile (FAST FIT, no STA) [pool: quartus]"),
    NinjaRule("QUARTUS_UPDATE_MIF", "quartus_cdb --update_mif + quartus_asm [pool: quartus]"),
    NinjaRule("QUARTUS_RBF", "quartus_cpf rbf $out"),
    NinjaRule("QSYS_STAGE", "stage QSys inputs (content-preserving) $out"),
    NinjaRule("QSYS_BASELINE", "generate reviewed GHRD Platform Designer system"),
    NinjaRule("GHRD_STAGE_SPADE", "stage Quartus Spade HDL $out"),
    NinjaRule("GHRD_STAGE_INIT_HEX", "stage bootloader HEX $out"),
    NinjaRule("VERILATOR_BUILD", "verilator build $out"),
    NinjaRule("COCOTB_RUN", "cocotb run $out"),
    NinjaRule("COCOTB_EXPECTED_FAILURE", "cocotb expected-failure run $out"),
    NinjaRule("SIM_SOURCES", "simulation source list $out"),
    NinjaRule("SPADE_BUILD", "swim build Spade HDL $out", restat=True),
    NinjaRule("SPADE_COMMIT", "commit Spade HDL snapshot $out", restat=True),
    NinjaRule("SPADE_QUARTUS", "flatten Spade scoped module names for Quartus $out", restat=True),
    NinjaRule("ARCHIVE_SV_CORE_BUNDLE", "concatenate the ARCHIVED hand-written SystemVerilog core twin for Quartus $out"),
    NinjaRule("QEMU_RUN", "qemu smoke run $out"),
    NinjaRule("CONTAINER_BUILD", "podman build ingrid-image"),
    NinjaRule("UBOOT_CONFIG", "u-boot defconfig $out"),
    NinjaRule("UBOOT_BUILD", "u-boot build $out"),
    NinjaRule("KERNEL_CONFIG", "kernel defconfig + fragment $out"),
    NinjaRule("KERNEL_BUILD", "kernel build $out"),
    NinjaRule("KERNEL_MODULES", "kernel modules install $out"),
    NinjaRule("ROOTFS_BOOTSTRAP", "Debian armhf bootstrap $out"),
    NinjaRule("ROOTFS_CUSTOMIZE", "rootfs finalize $out"),
    NinjaRule("BOOT_CMD", "render U-Boot boot.cmd $out", restat=True),
    NinjaRule("MKIMAGE_SCRIPT", "mkimage boot.scr $out"),
    NinjaRule("IMAGE_ASSEMBLE", "assemble SD image $out"),
    NinjaRule("DOCS_STAGE", "stage pure Markdown docs $out", restat=True),
    NinjaRule("SPHINX_BUILD", "sphinx-build HTML docs $out"),
)

_POOLS: tuple[NinjaPool, ...] = (
    NinjaPool(POOL_QUARTUS, 1),
    NinjaPool(POOL_QUESTA, 1),
    NinjaPool(POOL_KBUILD, 1),
    NinjaPool(POOL_VERILATOR_BUILD, 2),
)


def _docs(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    """Stage pure GFM docs and build the standalone Sphinx RTD HTML site."""
    from pybuild.docs_stage import nav_input_files

    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []

    python = inv.resolve(ToolId.PYTHON)
    assert python.path is not None
    py = str(python.path)

    sphinx = inv.resolve(ToolId.SPHINX_BUILD)
    blocker = _missing_tool_blocker(
        inv,
        ToolId.SPHINX_BUILD,
        "required to build the standalone Sphinx HTML documentation",
    )

    stage_stamp = _P("build/docs/stage.stamp")
    html_stamp = _P("build/docs/html.stamp")
    nav_rel = _P("docs-site/nav.toml")
    conf_rel = _P("docs-site/conf.py")
    static_dir = project.root / "docs-site" / "_static"

    nav_abs = project.root / str(nav_rel)
    stage_inputs: list[PurePosixPath] = [
        _P("build.py"),
        _P("pybuild/docs_stage.py"),
        _P("pybuild/mapgen.py"),
    ]
    if nav_abs.is_file():
        for inp in nav_input_files(project.root, nav_abs):
            stage_inputs.append(_P(inp.relative_to(project.root).as_posix()))
    else:
        stage_inputs.append(nav_rel)

    edges.append(
        NinjaEdge(
            outputs=(stage_stamp,),
            rule="DOCS_STAGE",
            inputs=tuple(stage_inputs),
            command=shjoin(
                [
                    py,
                    "-m",
                    "pybuild.docs_stage",
                    "--root",
                    ".",
                    "--nav",
                    str(nav_rel),
                    "--out",
                    "build/docs/src",
                    "--stamp",
                    str(stage_stamp),
                ]
            ),
            restat=True,
        )
    )
    results.append(
        TargetResult(
            name="docs-stage",
            group=TargetId.DOCS,
            description="stage pure GFM docs, READMEs, and generated platform map for Sphinx",
            ready=True,
            outputs=(str(stage_stamp),),
            in_group_alias=False,
        )
    )

    if not sphinx.found:
        results.append(
            TargetResult(
                name="docs-html",
                group=TargetId.DOCS,
                description="standalone Sphinx Read the Docs HTML site (build/docs/html/)",
                ready=False,
                outputs=(str(html_stamp),),
                blockers=(blocker,) if blocker is not None else (),
            )
        )
        return edges, aliases, results

    sphinx_implicit: list[PurePosixPath] = [stage_stamp, conf_rel]
    if static_dir.is_dir():
        for asset in sorted(static_dir.rglob("*")):
            if asset.is_file():
                sphinx_implicit.append(_P(asset.relative_to(project.root).as_posix()))

    sphinx_cmd = shjoin(
        [
            *sphinx.argv(),
            "-b",
            "html",
            "-c",
            "docs-site",
            "-d",
            "build/docs/doctrees",
            "-W",
            "--keep-going",
            "build/docs/src",
            "build/docs/html",
        ]
    )
    touch_cmd = shjoin(
        [
            py,
            "-c",
            "from pathlib import Path; Path('build/docs/html.stamp').write_text('ok\\n')",
        ]
    )
    edges.append(
        NinjaEdge(
            outputs=(html_stamp,),
            rule="SPHINX_BUILD",
            inputs=(),
            implicit=tuple(sphinx_implicit),
            command=f"{sphinx_cmd} && {touch_cmd}",
        )
    )
    results.append(
        TargetResult(
            name="docs-html",
            group=TargetId.DOCS,
            description="standalone Sphinx Read the Docs HTML site (build/docs/html/)",
            ready=True,
            outputs=(str(html_stamp),),
        )
    )
    return edges, aliases, results


def build_graph(
    project: ProjectConfig, inv
) -> tuple[NinjaManifest, dict[str, TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    targets: dict[str, TargetResult] = {}

    container_stamp = project.image.container_stamp
    container_stamp_str = str(container_stamp)

    def collect(parts) -> None:
        nonlocal edges, aliases
        for e, a, results in parts:
            for i, edge in enumerate(e):
                # every container-native edge must run after the toolchain
                # container exists
                if edge.rule in _CONTAINER_NATIVE_RULES:
                    e[i] = replace(edge, implicit=tuple(edge.implicit) + (container_stamp,))
            edges.extend(e)
            aliases.extend(a)
            for r in results:
                targets[r.name] = r

    collect((_image_container(project, inv),))
    firmware_parts = _firmware(project, inv)
    collect((firmware_parts,))
    firmware_targets = {result.name: result for result in firmware_parts[2]}
    collect((_hps(project, inv),))
    # The Bender flist edges are shared between the soc group (lint) and the
    # cocotb test edges: one registry keeps the graph single-producer.
    flist_registry: set[str] = set()
    collect((_soc(project, inv, flist_registry),))
    collect((_spade(project, inv),))
    collect((_tests(project, inv, flist_registry),))
    produced_outputs = frozenset(out for edge in edges for out in edge.outputs)
    collect((_hps_sim(project, inv, flist_registry, produced_outputs, firmware_targets),))
    collect((_linux(project, inv),))
    collect((_sd_image(project, inv),))
    collect((_docs(project, inv),))

    # Group aliases exist only when every member is ready -- a blocked group
    # is reported, never partially built.  They depend on the members' REAL
    # artifact paths (not nested alias names), so requesting the group always
    # reaches every producing edge.
    for group, alias_name in ((TargetId.SOC, ALIAS_SOC), (TargetId.SPADE, "spade"), (TargetId.FIRMWARE, ALIAS_FIRMWARE),
                              (TargetId.HPS, ALIAS_HPS),
                              (TargetId.LINUX, "linux"), (TargetId.SD_IMAGE, "sd-image"),
                              (TargetId.DOCS, ALIAS_DOCS)):
        members = [r for r in targets.values() if r.group is group and r.in_group_alias]
        if members and all(r.ready for r in members):
            deps = [str(o) for m in members for o in m.outputs]
            if group in (TargetId.LINUX, TargetId.SD_IMAGE) and "image-container" in targets:
                deps.insert(0, "build/image/container.stamp")
            aliases.append(NinjaAlias(alias_name, tuple(deps)))

    edges.append(_regenerate_edge(project, inv))

    ready_groups = [
        alias_name
        for group, alias_name in ((TargetId.SOC, ALIAS_SOC), (TargetId.SPADE, "spade"), (TargetId.FIRMWARE, ALIAS_FIRMWARE),
                                  (TargetId.HPS, ALIAS_HPS),
                                  (TargetId.LINUX, "linux"), (TargetId.SD_IMAGE, "sd-image"),
                                  (TargetId.DOCS, ALIAS_DOCS))
        # Spade and docs are explicit targets; do not silently join the default build.
        if group not in (TargetId.SPADE, TargetId.DOCS) and any(a.name == alias_name for a in aliases)
    ]

    manifest = NinjaManifest(
        header=(
            "Generated by pybuild " + __version__ + " -- DO NOT EDIT.",
            "Regenerate with: uv run ingrid graph   (or: python -m pybuild _regenerate)",
            "All build outputs are disposable; this file is git-ignored.",
            "Pools: 'quartus' (synthesis), 'questa' (licensed sim), and 'kbuild' are single-slot;",
            "'verilator_build' caps concurrent Verilator C++ builds (depth 2).",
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
        if r.group is group and r.in_group_alias:
            for b in r.blockers:
                if b not in out:
                    out.append(b)
    return out


def generate(project: ProjectConfig, inv) -> GenerationResult:
    manifest, targets = build_graph(project, inv)
    content = render(manifest)
    out_path = project.root / str(project.ninja_file)
    changed = write_if_changed(out_path, content)
    # pinned-source state stamps: ninja inputs for the container-native edges
    for src in project.sources:
        write_if_changed(project.root / str(_source_stamp_path(src)), f"{src.ref.value}\n")
    if not group_blockers(targets, TargetId.SD_IMAGE):
        _write_image_info(project, inv)
    return GenerationResult(
        path=project.ninja_file,
        changed=changed,
        content=content,
        targets=targets,
        aliases=tuple(a.name for a in manifest.aliases),
        edge_count=len(manifest.edges),
    )
