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

# Simulation-only marker the ingrid_dpram boundary check prefixes to its
# $error message when an unsupported cross-port same-word write collision
# occurs (rtl/ingrid/ingrid_dpram.sv).  The expected-failure Ninja edges
# grep the sim log for it; tests/test_config.py keeps the two sides in sync.
DPRAM_COLLISION_MARKER = "INGRID_DPRAM_COLLISION"

ALIAS_SOC = "soc"
ALIAS_FIRMWARE = "firmware"
ALIAS_LINT = "lint"
ALIAS_BITSTREAM = "bitstream"
ALIAS_RBF = "rbf"
ALIAS_HELLO = "hello"
ALIAS_RV64_BRINGUP = "rv64-bringup"
ALIAS_RUST_PAYLOAD = "rust-payload"
ALIAS_RUST_CONSOLE = "rust-console"
ALIAS_HPS = "hps"
ALIAS_TEST_HPS = "test-hps-zig"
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
# firmware: RV32 bare-metal hello
# ---------------------------------------------------------------------------


def _firmware(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    gcc = inv.resolve(ToolId.RISCV_NONE_ELF_GCC)
    cargo = inv.resolve(ToolId.CARGO)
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

    # RV64I bring-up program linked at byte address 0 (same pinned toolchain).
    rv_cfg = project.rv64_bringup
    if gcc.found and objcopy is not None and objdump is not None and not hello_blockers:
        cc = [
            str(gcc.path),
            f"-march={rv_cfg.march}",
            f"-mabi={rv_cfg.mabi}",
            *rv_cfg.cflags,
        ]
        edges.append(
            NinjaEdge(
                rule="RV64_LINK",
                outputs=(rv_cfg.elf, rv_cfg.map),
                inputs=(rv_cfg.source, rv_cfg.linker_script),
                command=shjoin(
                    [
                        *cc,
                        "-T",
                        str(rv_cfg.linker_script),
                        *rv_cfg.ldflags,
                        f"-Wl,-Map={rv_cfg.map}",
                        str(rv_cfg.source),
                        "-o",
                        str(rv_cfg.elf),
                    ]
                ),
                description=f"RV64I link {rv_cfg.elf} (linked at 0)",
            )
        )
        edges.append(
            NinjaEdge(
                rule="RV64_OBJDUMP",
                outputs=(rv_cfg.dis,),
                inputs=(rv_cfg.elf,),
                command=(
                    f"{shjoin([str(objdump), '-d', '-M', 'no-aliases', str(rv_cfg.elf)])} "
                    f"> {shq(str(rv_cfg.dis))}"
                ),
                description=f"RV64I disassemble {rv_cfg.dis}",
            )
        )
        edges.append(
            NinjaEdge(
                rule="RV64_OBJCOPY",
                outputs=(rv_cfg.bin,),
                inputs=(rv_cfg.elf,),
                command=shjoin(
                    [str(objcopy), "-O", "binary", str(rv_cfg.elf), str(rv_cfg.bin)]
                ),
                description=f"RV64I raw image {rv_cfg.bin}",
            )
        )
        aliases.append(
            NinjaAlias(
                ALIAS_RV64_BRINGUP,
                (str(rv_cfg.elf), str(rv_cfg.dis), str(rv_cfg.bin), str(rv_cfg.map)),
            )
        )
        results.append(
            TargetResult(
                name=ALIAS_RV64_BRINGUP,
                group=TargetId.FIRMWARE,
                description="RV64I bare-metal bring-up program (ELF/dis/binary/map at address 0)",
                ready=True,
                outputs=(str(rv_cfg.elf), str(rv_cfg.dis), str(rv_cfg.bin), str(rv_cfg.map)),
                ninja_target=ALIAS_RV64_BRINGUP,
            )
        )
    else:
        results.append(
            TargetResult(
                name=ALIAS_RV64_BRINGUP,
                group=TargetId.FIRMWARE,
                description="RV64I bare-metal bring-up program (ELF/dis/binary/map at address 0)",
                ready=False,
                outputs=(
                    str(rv_cfg.elf),
                    str(rv_cfg.dis),
                    str(rv_cfg.bin),
                    str(rv_cfg.map),
                ),
                blockers=tuple(hello_blockers),
            )
        )

    # Freestanding RV64 boot images (docs/19): the Quartus-initialized
    # bootloader and the example raw payload. Both link against the generated
    # platform fragment (an explicit input, so a layout change relinks) and
    # emit the ELF/dis/bin/map views; the bootloader additionally emits the
    # Intel HEX initialization view the GHRD QSYS edge consumes.
    def emit_boot_image(rv, alias: str, description: str) -> None:
        outputs = (str(rv.elf), str(rv.dis), str(rv.bin), str(rv.map), str(rv.hex))
        ready = gcc.found and objcopy is not None and objdump is not None and not hello_blockers
        if ready:
            cc = [str(gcc.path), *rv.cc_args()]
            edges.append(
                NinjaEdge(
                    rule="RV64_LINK",
                    outputs=(rv.elf, rv.map),
                    inputs=(rv.source, rv.linker_script, *rv.generated_inputs),
                    command=shjoin(
                        [
                            *cc,
                            "-T",
                            str(rv.linker_script),
                            *rv.ldflags,
                            f"-Wl,-Map={rv.map}",
                            str(rv.source),
                            "-o",
                            str(rv.elf),
                        ]
                    ),
                    description=f"RV64I link {rv.elf} ({rv.name})",
                )
            )
            edges.append(
                NinjaEdge(
                    rule="RV64_OBJDUMP",
                    outputs=(rv.dis,),
                    inputs=(rv.elf,),
                    command=(
                        f"{shjoin([str(objdump), '-d', '-M', 'no-aliases', str(rv.elf)])} "
                        f"> {shq(str(rv.dis))}"
                    ),
                    description=f"RV64I disassemble {rv.dis}",
                )
            )
            edges.append(
                NinjaEdge(
                    rule="RV64_OBJCOPY",
                    outputs=(rv.bin,),
                    inputs=(rv.elf,),
                    command=shjoin(
                        [str(objcopy), "-O", "binary", str(rv.elf), str(rv.bin)]
                    ),
                    description=f"RV64I raw image {rv.bin}",
                )
            )
            edges.append(
                NinjaEdge(
                    rule="BIN2HEX",
                    outputs=(rv.hex,),
                    inputs=(rv.bin,),
                    implicit=(rv.bin2hex,),
                    command=shjoin(
                        [
                            py,
                            str(rv.bin2hex),
                            str(rv.bin),
                            str(rv.hex),
                            "--word-bytes",
                            str(rv.hex_word_bytes),
                            "--format",
                            rv.hex_format,
                            "--base",
                            rv.hex_base,
                            *(
                                ["--max-bytes", str(rv.hex_max_bytes)]
                                if rv.hex_max_bytes is not None
                                else []
                            ),
                            *(
                                ["--pad-words", str(rv.hex_pad_words)]
                                if rv.hex_pad_words is not None
                                else []
                            ),
                        ]
                    ),
                    description=f"{rv.hex_format} initialization image {rv.hex}",
                )
            )
            aliases.append(NinjaAlias(alias, outputs))
            results.append(
                TargetResult(
                    name=alias,
                    group=TargetId.FIRMWARE,
                    description=description,
                    ready=True,
                    outputs=outputs,
                    ninja_target=alias,
                )
            )
        else:
            results.append(
                TargetResult(
                    name=alias,
                    group=TargetId.FIRMWARE,
                    description=description,
                    ready=False,
                    outputs=outputs,
                    blockers=tuple(hello_blockers),
                )
            )

    emit_boot_image(
        project.bootloader,
        "bootloader",
        "RV64I HPS bootloader (ELF/dis/binary/map + Quartus init HEX)",
    )
    emit_boot_image(
        project.payload,
        "payload",
        "RV64I example payload (ELF/dis/binary/map + HEX)",
    )

    # Bare-metal Rust payload(s): custom RV64I-only target, pinned nightly
    # toolchain + rust-src, build-std core/compiler_builtins from source, and
    # a final linked-instruction audit against the core's decode subset.
    rust_blockers: list[Blocker] = []
    if not cargo.found:
        b = _missing_tool_blocker(
            inv, ToolId.CARGO,
            "required to build the Rust RV64I payloads (pinned nightly + rust-src)",
        )
        if b is not None:
            rust_blockers.append(b)
    if not gcc.found:
        b = _missing_tool_blocker(
            inv, ToolId.RISCV_NONE_ELF_GCC,
            "required (objcopy/objdump) to produce the Rust payload views",
        )
        if b is not None:
            rust_blockers.append(b)
    else:
        for sibling, name in (
            (objcopy, "riscv-none-elf-objcopy"),
            (objdump, "riscv-none-elf-objdump"),
        ):
            if sibling is None:
                rust_blockers.append(
                    Blocker(
                        kind=BlockerKind.MISSING_TOOL,
                        message=(
                            f"{name} not found next to {gcc.path} "
                            "(incomplete toolchain for Rust payload views)"
                        ),
                        remedy="Re-extract the pinned xPack toolchain into toolchain/ (docs/03).",
                    )
                )

    def emit_rust_payload(rust_cfg, alias: str, description: str) -> None:
        rust_outputs = (
            str(rust_cfg.elf), str(rust_cfg.dis), str(rust_cfg.bin),
            str(rust_cfg.map), str(rust_cfg.audit),
        )
        ready = (
            cargo.found and gcc.found and objcopy is not None
            and objdump is not None and not rust_blockers
        )
        if ready:
            assert cargo.path is not None and objcopy is not None and objdump is not None
            assert python.path is not None
            # rustc/the linker run with the crate directory as the working
            # directory, so linker-script and map paths passed in RUSTFLAGS
            # are relative to sw/rust-payload/. The generated platform
            # fragment is INCLUDE'd by the link script with the same base.
            rel_linker = os.path.relpath(
                str(rust_cfg.linker_script), str(rust_cfg.crate_dir)
            )
            rel_map = os.path.relpath(str(rust_cfg.map), str(rust_cfg.crate_dir))
            rustflags = " ".join([
                "-C", f"link-arg=-T{rel_linker}",
                "-C", "link-arg=--no-relax",
                "-C", f"link-arg=-Map={rel_map}",
            ])
            cargo_cmd = [
                str(cargo.path),
                f"+{rust_cfg.toolchain}",
                "build",
                "--release",
                "--locked",
                "--offline",
                "--manifest-path", str(rust_cfg.manifest),
                "--target", str(rust_cfg.target_spec),
                "--target-dir", str(rust_cfg.cargo_target_dir),
                "-Zjson-target-spec",
                "-Z", "build-std=core",
                "-Z", "build-std-features=compiler-builtins-mem",
            ]
            if rust_cfg.features:
                cargo_cmd += ["--features", ",".join(rust_cfg.features)]
            build_cmd = (
                f"rm -f {shq(str(rust_cfg.elf))} {shq(str(rust_cfg.map))} && "
                f"env -u CARGO_ENCODED_RUSTFLAGS RUSTFLAGS={shq(rustflags)} "
                f"{shjoin(cargo_cmd)} && "
                f"cp {shq(str(rust_cfg.cargo_elf))} {shq(str(rust_cfg.elf))}"
            )
            edges.append(
                NinjaEdge(
                    rule="RUST_BUILD",
                    outputs=(rust_cfg.elf, rust_cfg.map),
                    inputs=(
                        rust_cfg.manifest,
                        rust_cfg.lockfile,
                        rust_cfg.toolchain_file,
                        rust_cfg.target_spec,
                        rust_cfg.linker_script,
                        *rust_cfg.sources,
                        *rust_cfg.generated_inputs,
                    ),
                    command=build_cmd,
                    description=(
                        f"Rust RV64I build-std payload {rust_cfg.elf} "
                        f"({rust_cfg.toolchain})"
                    ),
                )
            )
            edges.append(
                NinjaEdge(
                    rule="RV64_OBJDUMP",
                    outputs=(rust_cfg.dis,),
                    inputs=(rust_cfg.elf,),
                    command=(
                        f"{shjoin([str(objdump), '-d', '-M', 'no-aliases', str(rust_cfg.elf)])} "
                        f"> {shq(str(rust_cfg.dis))}"
                    ),
                    description=f"RV64I disassemble {rust_cfg.dis}",
                )
            )
            edges.append(
                NinjaEdge(
                    rule="RV64_OBJCOPY",
                    outputs=(rust_cfg.bin,),
                    inputs=(rust_cfg.elf,),
                    command=shjoin(
                        [str(objcopy), "-O", "binary", str(rust_cfg.elf), str(rust_cfg.bin)]
                    ),
                    description=f"RV64I raw image {rust_cfg.bin}",
                )
            )
            audit_tmp = str(rust_cfg.audit) + ".tmp"
            audit_cmd = shjoin([
                py, str(rust_cfg.checker),
                "--elf", str(rust_cfg.elf),
                "--bin", str(rust_cfg.bin),
                "--platform-json", str(rust_cfg.platform_json),
            ])
            edges.append(
                NinjaEdge(
                    rule="RV64_AUDIT",
                    outputs=(rust_cfg.audit,),
                    inputs=(rust_cfg.elf, rust_cfg.bin, rust_cfg.platform_json),
                    implicit=(rust_cfg.checker,),
                    command=(
                        f"rm -f {shq(str(rust_cfg.audit))} {shq(audit_tmp)} && "
                        f"{audit_cmd} > {shq(audit_tmp)} && "
                        f"mv {shq(audit_tmp)} {shq(str(rust_cfg.audit))}"
                    ),
                    description=f"RV64I instruction audit {rust_cfg.audit}",
                )
            )
            aliases.append(NinjaAlias(alias, rust_outputs))
            results.append(
                TargetResult(
                    name=alias,
                    group=TargetId.FIRMWARE,
                    description=description,
                    ready=True,
                    outputs=rust_outputs,
                    ninja_target=alias,
                )
            )
        else:
            results.append(
                TargetResult(
                    name=alias,
                    group=TargetId.FIRMWARE,
                    description=description,
                    ready=False,
                    outputs=rust_outputs,
                    blockers=tuple(rust_blockers),
                )
            )

    emit_rust_payload(
        project.rust_payload,
        ALIAS_RUST_PAYLOAD,
        "RV64I bare-metal Rust payload (custom target, pinned nightly, "
        "build-std, ISA audit)",
    )
    emit_rust_payload(
        project.rust_console,
        ALIAS_RUST_CONSOLE,
        "RV64I Rust UART console bring-up payload (uart-console feature, "
        "polled Avalon UART, ISA audit)",
    )

    return edges, aliases, results


# ---------------------------------------------------------------------------
# HPS userspace: standalone Zig CLI cross-build
# ---------------------------------------------------------------------------


def _hps(
    project: ProjectConfig, inv
) -> tuple[list[NinjaEdge], list[NinjaAlias], list[TargetResult]]:
    edges: list[NinjaEdge] = []
    aliases: list[NinjaAlias] = []
    results: list[TargetResult] = []
    zig = inv.resolve(ToolId.ZIG)
    cfg = project.hps

    if zig.found:
        # Named module wiring: the generated platform constants module is
        # imported as `platform` (see the `modules` field in build.py).
        module_args: list[str] = []
        if cfg.modules:
            for import_name, _ in cfg.modules:
                module_args += ["--dep", import_name]
            module_args.append(f"-Mroot={cfg.source}")
            for import_name, module_path in cfg.modules:
                module_args.append(f"-M{import_name}={module_path}")
        else:
            module_args.append(str(cfg.source))
        edges.append(
            NinjaEdge(
                rule="ZIG_BUILD_EXE",
                outputs=(cfg.out,),
                inputs=(cfg.source, *cfg.extra_sources, *(path for _, path in cfg.modules)),
                command=shjoin(
                    [
                        str(zig.path),
                        "build-exe",
                        "-target",
                        cfg.target,
                        "-mcpu",
                        cfg.mcpu,
                        "-O",
                        cfg.optimize,
                        f"-femit-bin={cfg.out}",
                        *module_args,
                    ]
                ),
                description=f"zig cross-build {cfg.out} ({cfg.target}, {cfg.mcpu})",
            )
        )
        results.append(
            TargetResult(
                name=ALIAS_HPS,
                group=TargetId.HPS,
                description=f"HPS userspace CLI cross-build ({cfg.target}, {cfg.mcpu})",
                ready=True,
                outputs=(str(cfg.out),),
                ninja_target=ALIAS_HPS,
            )
        )
    else:
        blocker = _missing_tool_blocker(inv, ToolId.ZIG, "required to cross-build the HPS userspace CLI")
        assert blocker is not None
        results.append(
            TargetResult(
                name=ALIAS_HPS,
                group=TargetId.HPS,
                description=f"HPS userspace CLI cross-build ({cfg.target}, {cfg.mcpu})",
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
        edges.append(
            NinjaEdge(
                rule="SPADE_BUILD",
                outputs=(output,),
                inputs=(cfg.swim_config, cfg.compiler_lock, *cfg.sources),
                # The repository root IS the Swim project: run swim there so
                # it builds into the root build/ directory (build/spade.sv).
                command=shjoin([str(swim.path), "build"]),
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
    # initialization file (docs/19 section 7), so the RISC-V toolchain is a
    # hard prerequisite of the QSys/Quartus GHRD variant edges.
    riscv_gcc = inv.resolve(ToolId.RISCV_NONE_ELF_GCC)
    riscv_objcopy = _toolchain_sibling(inv, ToolId.RISCV_NONE_ELF_GCC, "riscv-none-elf-objcopy")
    bootloader_ready = riscv_gcc.found and riscv_objcopy is not None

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
        # The staged system enables onchip_memory2_0.initMemContent. The
        # qsys-generate run rewrites the auto-named init file to all zeros, so
        # this edge overwrites it with the linked bootloader image *after*
        # generation; declaring it as an output keeps the Quartus compile (and
        # any firmware change) correctly ordered (docs/19 section 7).
        init_hex = (
            bd / pd.baseline_system / "synthesis" / "submodules"
            / f"{pd.baseline_system}_onchip_memory2_0.hex"
        )
        # Every file the QSYS edge produces; the Quartus compile consumes them
        # all, so a regenerated system or a new bootloader image recompiles.
        qsys_variant_outputs = (
            qip, sopc, *staged_sources,
            *(dest for _, dest in extra_staged_pairs),
            init_hex, *pd_generated_outputs,
        )
        if (qsys_generate.found and swim.found and python.found
                and bootloader_ready):
            # Stage only declared sources, not arbitrary local files or stale vendor outputs.
            stage_parts = []
            for source in pd.baseline_sources:
                dest = bd / source.relative_to(pd.baseline_source_dir)
                stage_parts.append(shjoin(["mkdir", "-p", str(dest.parent)]))
                stage_parts.append(shjoin(["cp", str(source), str(dest)]))
            for source, dest in extra_staged_pairs:
                stage_parts.append(shjoin(["mkdir", "-p", str(dest.parent)]))
                stage_parts.append(shjoin(["cp", str(source), str(dest)]))
            if not baseline and override_output is not None and override_staged is not None:
                stage_parts.append(shjoin(["mkdir", "-p", str(override_staged.parent)]))
                stage_parts.append(shjoin(["cp", str(override_output), str(override_staged)]))
            stage = " && ".join(stage_parts)
            generate = shjoin([str(qsys_generate.path), str(bd / f"{pd.baseline_system}.qsys"), "--synthesis=VERILOG"])
            remove_targets = (qip, sopc, *pd_generated_outputs)
            remove_outputs = "rm -f " + " ".join(
                shq(str(p)) for p in remove_targets
            )
            place_init = shjoin(["cp", str(project.bootloader.hex), str(init_hex)])
            variant_outputs = qsys_variant_outputs
            variant_inputs = (
                *pd.baseline_sources, core_verilog,
                *(src for src, _ in extra_staged_pairs),
                project.bootloader.hex,
            )
            if not baseline:
                variant_outputs = (*variant_outputs, override_staged)
                variant_inputs = (*variant_inputs, override_output)
            edges.append(NinjaEdge(
                rule="QSYS_BASELINE", outputs=variant_outputs,
                inputs=variant_inputs,
                command=(f"{stage} && {remove_outputs} && "
                         f"{{ {generate} && test -s {shq(str(qip))} && test -s {shq(str(sopc))}; }} "
                         f"|| {{ {remove_outputs}; exit 1; }} "
                         f"&& {place_init}"),
                pool=POOL_QUARTUS,
                # The command removes and recreates these outputs before running
                # qsys-generate. Ninja's restat compares mtimes, not contents, so
                # it cannot hide an unchanged-content regeneration here. Let
                # downstream edges run when Qsys inputs change; normal repeat
                # builds stay incremental through the content-stable core input.
            ))
            gen_target = f"platform-generate{suffix}"
            aliases.append(NinjaAlias(f"ghrd{suffix}-generate", (str(qip), str(sopc))))
            aliases.append(NinjaAlias(gen_target, (str(qip), str(sopc))))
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
                _missing_tool_blocker(inv, ToolId.RISCV_NONE_ELF_GCC,
                                      "needed to link the bootloader embedded in the GHRD image"),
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
            variant_outputs = qsys_variant_outputs
            if not baseline:
                variant_outputs = (*variant_outputs, override_staged)
            edges.append(NinjaEdge(rule="QUARTUS_COMPILE", outputs=(sof,), inputs=variant_outputs,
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
                _missing_tool_blocker(inv, ToolId.RISCV_NONE_ELF_GCC,
                                      "needed to link the bootloader embedded in the GHRD image"),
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
            cpf_cmd = shjoin([str(quartus_cpf.path), "-c", str(sof.relative_to(bd)), str(rbf.relative_to(bd))])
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
                _missing_tool_blocker(inv, ToolId.RISCV_NONE_ELF_GCC,
                                      "needed to link the bootloader embedded in the GHRD image"),
            ) if b is not None)
            results.append(TargetResult(name=rbf_target, group=TargetId.SOC,
                description=("Convert the GHRD baseline to RBF"
                             if baseline else
                             "Convert the ARCHIVED SV-core GHRD build to RBF (opt-in)"),
                ready=False, in_group_alias=False, blockers=blockers))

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
    zig = inv.resolve(ToolId.ZIG)
    python = inv.resolve(ToolId.PYTHON)
    bender = inv.resolve(ToolId.BENDER)
    swim = inv.resolve(ToolId.SWIM)
    assert python.path is not None
    py = str(python.path)
    runner_src = project.root / "pybuild" / "sim" / "runner.py"
    runner_dep = _P("pybuild/sim/runner.py") if runner_src.is_file() else None

    map_sv = _P("build/generated/smoke_axil_regs_pkg.sv")
    map_header = _P("build/generated/ingrid_smoke_axil_regs.h")
    # Platform views rendered from ProjectConfig.platform_map (docs/19): the
    # firmware C header + linker fragment + Rust module, the HPS Zig
    # constants module, the mailbox SystemVerilog package, and a JSON view
    # for host tests.
    platform_outputs = (
        _P("build/generated/ingrid_platform.h"),
        _P("build/generated/ingrid_platform.ld"),
        _P("build/generated/ingrid_platform.rs"),
        _P("build/generated/ingrid_platform.zig"),
        _P("build/generated/ingrid_mbox_map_pkg.sv"),
        _P("build/generated/ingrid_platform.json"),
    )
    generated_map_outputs = (map_sv, map_header, *platform_outputs)
    map_inputs = (
        _P("build.py"),
        _P("pybuild/mapgen.py"),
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

    # Keep Zig's native fixture tests inside the same generated Ninja graph.
    hps = project.hps
    if zig.found:
        test_args: list[str] = []
        if hps.modules:
            for import_name, _ in hps.modules:
                test_args += ["--dep", import_name]
            test_args.append(f"-Mroot={hps.source}")
            for import_name, module_path in hps.modules:
                test_args.append(f"-M{import_name}={module_path}")
        else:
            test_args.append(str(hps.source))
        edges.append(
            NinjaEdge(
                rule="ZIG_TEST",
                outputs=(hps.test_stamp,),
                inputs=(
                    hps.source,
                    *hps.extra_sources,
                    *(path for _, path in hps.modules),
                ),
                command=f"mkdir -p build/test && "
                + shjoin([str(zig.path), "test", *test_args])
                + f" && touch {shq(str(hps.test_stamp))}",
                description="zig native HPS CLI tests",
            )
        )
        aliases.append(NinjaAlias(ALIAS_TEST_HPS, (str(hps.test_stamp),)))
        results.append(
            TargetResult(
                name=ALIAS_TEST_HPS,
                group=None,
                description="native Zig tests for the HPS CLI",
                ready=True,
                outputs=(str(hps.test_stamp),),
                ninja_target=ALIAS_TEST_HPS,
            )
        )
    else:
        blocker = _missing_tool_blocker(inv, ToolId.ZIG, "required to run native HPS CLI tests")
        if blocker is not None:
            results.append(
                TargetResult(
                    name=ALIAS_TEST_HPS,
                    group=None,
                    description="native Zig tests for the HPS CLI",
                    ready=False,
                    outputs=(str(hps.test_stamp),),
                    blockers=(blocker,),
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
    for sim_name, tool_id in sim_tools:
        tool = inv.resolve(tool_id)
        stamps: list[str] = []
        blockers: list[Blocker] = []
        if tool.found and bender.found:
            for test_module, dut in project.sim.tests:
                fs = project.filesets[dut]
                flist = flist_by_dut[dut]
                stamp = _P(f"build/test/{dut}-{sim_name}.stamp")
                results_xml = (
                    project.sim.build_path(dut, test_module, sim_name)
                    / project.sim.results_name
                )
                tb = project.sim.test_path(test_module)
                implicit = [*fs.files, tb, *([runner_dep] if runner_dep else [])]
                pool = POOL_QUESTA if sim_name == "questa" else None
                edges.append(
                    NinjaEdge(
                        rule="COCOTB_RUN",
                        # The stamp is the tracked output: it is unique per
                        # (DUT, test module, simulator). results.xml lives in
                        # the runner's matching per-edge build directory, so
                        # it is a byproduct, not a tracked output.
                        outputs=(stamp,),
                        inputs=(flist,),
                        implicit=tuple(implicit),
                        pool=pool,
                        command=shjoin(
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
                xfail_stamp = _P(f"build/test/{dut}-{sim_name}-xfail.stamp")
                xfail_log = _P(f"build/test/{dut}-{sim_name}-xfail.log")
                tb = project.sim.test_path(test_module)
                implicit = [*fs.files, tb, *([runner_dep] if runner_dep else [])]
                pool = POOL_QUESTA if sim_name == "questa" else None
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
                    ]
                )
                edges.append(
                    NinjaEdge(
                        rule="COCOTB_EXPECTED_FAILURE",
                        outputs=(xfail_stamp,),
                        inputs=(flist,),
                        implicit=tuple(implicit),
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
                xfail_stamps.append(str(xfail_stamp))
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
                    # suite), so the stamp is per test module.
                    stamp = _P(f"build/test/{dut}-{sim_name}-{test_module}.stamp")
                    tb = project.sim.test_path(test_module)
                    implicit = [
                        *dut_fs.files,
                        tb,
                        *project.sim.spade_test_support_files,
                        *project.sim.test_input_files(test_module),
                        *([runner_dep] if runner_dep else []),
                    ]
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
                            "--stamp",
                            str(stamp),
                        ]
                    )
                    edges.append(
                        NinjaEdge(
                            rule="COCOTB_RUN",
                            outputs=(stamp,),
                            inputs=(flist,),
                            implicit=tuple(implicit),
                            pool=POOL_QUESTA if sim_name == "questa" else None,
                            command=run_cmd,
                            description=f"cocotb {sim_name}: {test_module} [{dut}]",
                        )
                    )
                    stamps.append(str(stamp))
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
    # each DUT combines a simulation-only wrapper (sim/ip/) with generated
    # vendor HDL from another edge (for the GHRD on-chip RAM: a
    # platform-generate byproduct).  The generated source is an explicit
    # restat output of the QSYS_BASELINE edge (see _soc), so it has a
    # producer on a clean checkout and the suite reruns when the generated
    # HDL content changes.  The vendor model has no in-tree Verilator
    # equivalent (altera_mf altsyncram), so these suites are Questa-only
    # and never join the smoke aliases: like the Spade suite they stay
    # explicit and license-gated.
    if project.sim.ip_tests:
        # A generated HDL input only has a producer when the baseline Qsys
        # edge is available. Keep this opt-in target blocked if either tool
        # is missing so Ninja cannot advertise a clean-checkout test whose
        # generated RAM source has no rule to make it.
        generator_ready = (inv.resolve(ToolId.QSYS_GENERATE).found
                           and inv.resolve(ToolId.SWIM).found)
        # Questa only: vendor sim models resolve from precompiled vendor
        # libraries, not from the repository source sets.
        tool = inv.resolve(ToolId.VSIM)
        sim_name = "questa"
        ip_stamps: list[str] = []
        ip_blockers: list[Blocker] = []
        if not tool.found:
            b = _missing_tool_blocker(inv, ToolId.VSIM,
                                      "optional (license-gated) simulator for the vendor-IP cocotb suites")
            if b is not None:
                ip_blockers.append(b)
        if not generator_ready:
            for tool_id, context in (
                (ToolId.QSYS_GENERATE, "needed to generate the vendor-IP simulation HDL"),
                (ToolId.SWIM, "needed by the Platform Designer generation edge"),
            ):
                b = _missing_tool_blocker(inv, tool_id, context)
                if b is not None:
                    ip_blockers.append(b)

        if not ip_blockers:
            for cfg in project.sim.ip_tests:
                flist = _P(f"build/hdl/{cfg.dut}.f")
                stamp = _P(f"build/test/{cfg.dut}-{sim_name}.stamp")
                results_xml = (
                    project.sim.build_path(cfg.dut, cfg.test_module, sim_name)
                    / project.sim.results_name
                )
                tb = project.sim.test_path(cfg.test_module)
                listing = " ".join(shq(str(project.root / str(p)))
                                   for p in cfg.sources)
                edges.append(
                    NinjaEdge(
                        rule="SIM_SOURCES",
                        outputs=(flist,),
                        implicit=cfg.sources,
                        command=f"mkdir -p build/hdl && printf '%s\\n' {listing} > {shq(str(flist))}",
                        description=f"simulation sources {cfg.dut}",
                    )
                )
                implicit = [*cfg.sources, tb, *([runner_dep] if runner_dep else [])]
                run_cmd = shjoin(
                    [
                        py,
                        "-m",
                        "pybuild.sim.runner",
                        "--root",
                        str(project.root),
                        "--dut",
                        cfg.dut,
                        "--sources-file",
                        str(flist),
                        "--sim",
                        sim_name,
                        "--test-module",
                        cfg.test_module,
                        *chain.from_iterable(
                            ("--vsim-lib", lib) for lib in cfg.vsim_libs
                        ),
                        "--stamp",
                        str(stamp),
                    ]
                )
                edges.append(
                    NinjaEdge(
                        rule="COCOTB_RUN",
                        outputs=(stamp,),
                        inputs=(flist,),
                        implicit=tuple(implicit),
                        pool=POOL_QUESTA,
                        command=run_cmd,
                        description=f"cocotb {sim_name}: {cfg.test_module} [{cfg.dut}] -> {results_xml}",
                    )
                )
                ip_stamps.append(str(stamp))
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
                    blockers=tuple(ip_blockers),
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
    uboot = project.source("uboot")
    linux = project.source("linux")
    k = project.linux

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
        f"< /work/{k.kernel_serial_patch} >/dev/null 2>&1; then "
        f"echo 'DE10-Nano serial console settings already present'; "
        f"else patch --batch --forward -p1 -d /work/{linux.dest} "
        f"< /work/{k.kernel_serial_patch}; fi && "
        f"cd /work/{k.kernel_build_dir} && "
        f"make -f /work/{linux.dest}/Makefile O=/work/{k.kernel_build_dir} ARCH=arm "
        f"CROSS_COMPILE={k.cross_prefix} {k.kernel_defconfig} && "
        f"/work/{linux.dest}/scripts/kconfig/merge_config.sh -m .config /work/{frag} "
        f"> /dev/null && "
        f"make -f /work/{linux.dest}/Makefile O=/work/{k.kernel_build_dir} ARCH=arm "
        f"CROSS_COMPILE={k.cross_prefix} olddefconfig",
    ])
    edges.append(NinjaEdge(
        rule="KERNEL_CONFIG",
        outputs=(k.kernel_build_dir / ".config",),
        implicit=(_source_stamp_path(linux), frag, k.kernel_source_patch, k.kernel_serial_patch, k.kernel_uio_patch, k.kernel_uio_mbox_patch),
        command=merge_cmd,
        description=f"kernel {k.kernel_defconfig} + fragment ({frag})",
        pool=POOL_KBUILD,
    ))
    dtb_out = k.kernel_build_dir / "arch/arm/boot/dts/intel/socfpga" / k.kernel_dtb
    edges.append(NinjaEdge(
        rule="KERNEL_BUILD",
        outputs=(k.kernel_build_dir / "arch/arm/boot/zImage", dtb_out),
        inputs=(k.kernel_build_dir / ".config",),
        implicit=(_source_stamp_path(linux), k.kernel_source_patch, k.kernel_serial_patch, k.kernel_uio_patch, k.kernel_uio_mbox_patch),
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
        implicit=(_source_stamp_path(linux), k.kernel_source_patch, k.kernel_serial_patch, k.kernel_uio_patch, k.kernel_uio_mbox_patch),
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
    rbf = [f"--fpga-rbf", "/work/quartus/build/ingrid_smoke.rbf"] if img.include_fpga_rbf else []
    console_args = ["--console", img.boot.console] if img.boot.console else []
    extra_boot_args = ["--extra-bootargs", img.boot.extra_bootargs] if img.boot.extra_bootargs else []

    custom_cmd = _container_run(project, inv, [
        "bash", "image/sd/customize-rootfs.sh",
        "--tree", f"/work/{tree}",
        "--modules", f"/work/{k.modules_dir}",
        "--bootfiles", f"/work/{bootfiles}",
        "--boot-cmd", f"/work/build/image/boot.cmd",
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
        *creds_args, *mac_args, *rbf,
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

    # boot.scr from the generated boot.cmd (U-Boot mkimage, in the container)
    edges.append(NinjaEdge(
        rule="MKIMAGE_SCRIPT",
        outputs=(bootfiles / img.boot.boot_script,),
        inputs=(img.rootfs_custom_stamp,),
        command=_container_run(project, inv, [
            "mkimage", "-A", "arm", "-T", "script", "-C", "none", "-a", "0", "-e", "0",
            "-d", f"/work/build/image/boot.cmd", f"/work/{bootfiles / img.boot.boot_script}",
        ]),
        description="mkimage boot.scr (U-Boot boot script image)",
    ))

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
    for name in ("pyproject.toml", "ingrid.toml", "ingrid.local.toml", "uv.lock"):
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
        f"kernel serial recovery patch: {k.kernel_serial_patch}",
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
        f"fdt-load={img.boot.fdt_addr}",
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
    NinjaRule("RV32_COMPILE", "RV32 compile $out"),
    NinjaRule("RV32_LINK", "RV32 link $out"),
    NinjaRule("RV32_OBJDUMP", "RV32 disassemble $out"),
    NinjaRule("RV32_OBJCOPY", "RV32 raw image $out"),
    NinjaRule("RV64_LINK", "RV64I link $out"),
    NinjaRule("RV64_OBJDUMP", "RV64I disassemble $out"),
    NinjaRule("RV64_OBJCOPY", "RV64I raw image $out"),
    NinjaRule("RUST_BUILD", "Rust RV64I build-std payload $out"),
    NinjaRule("RV64_AUDIT", "RV64I instruction audit $out"),
    NinjaRule("BIN2HEX", "$$readmemh image $out"),
    NinjaRule("ZIG_BUILD_EXE", "zig cross-build $out"),
    NinjaRule("ZIG_TEST", "zig native HPS tests $out"),
    NinjaRule("VERILATOR_LINT", "verilator lint $out"),
    NinjaRule("QUARTUS_PROJECT", "quartus_sh project $out"),
    NinjaRule("QUARTUS_COMPILE", "quartus_sh --flow compile [pool: quartus]"),
    NinjaRule("QUARTUS_RBF", "quartus_cpf rbf $out"),
    NinjaRule("QSYS_BASELINE", "generate reviewed GHRD Platform Designer system"),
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
    NinjaRule("MKIMAGE_SCRIPT", "mkimage boot.scr $out"),
    NinjaRule("IMAGE_ASSEMBLE", "assemble SD image $out"),
)

_POOLS: tuple[NinjaPool, ...] = (
    NinjaPool(POOL_QUARTUS, 1),
    NinjaPool(POOL_QUESTA, 1),
    NinjaPool(POOL_KBUILD, 1),
)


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
    collect((_firmware(project, inv),))
    collect((_hps(project, inv),))
    # The Bender flist edges are shared between the soc group (lint) and the
    # cocotb test edges: one registry keeps the graph single-producer.
    flist_registry: set[str] = set()
    collect((_soc(project, inv, flist_registry),))
    collect((_spade(project, inv),))
    collect((_tests(project, inv, flist_registry),))
    collect((_linux(project, inv),))
    collect((_sd_image(project, inv),))

    # Group aliases exist only when every member is ready -- a blocked group
    # is reported, never partially built.  They depend on the members' REAL
    # artifact paths (not nested alias names), so requesting the group always
    # reaches every producing edge.
    for group, alias_name in ((TargetId.SOC, ALIAS_SOC), (TargetId.SPADE, "spade"), (TargetId.FIRMWARE, ALIAS_FIRMWARE),
                              (TargetId.HPS, ALIAS_HPS),
                              (TargetId.LINUX, "linux"), (TargetId.SD_IMAGE, "sd-image")):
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
                                  (TargetId.LINUX, "linux"), (TargetId.SD_IMAGE, "sd-image"))
        # Spade is an explicit learning target until there is a real core;
        # it must not silently join the default build.
        if group is not TargetId.SPADE and any(a.name == alias_name for a in aliases)
    ]

    manifest = NinjaManifest(
        header=(
            "Generated by pybuild " + __version__ + " -- DO NOT EDIT.",
            "Regenerate with: uv run ingrid graph   (or: python -m pybuild _regenerate)",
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
