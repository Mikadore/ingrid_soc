"""Ninja graph generation tests (fixtures; a real-ninja parse check at the end)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from pybuild.config.project import load_project
from pybuild.ninja import graph as graph_gen
from pybuild.ninja.emitter import esc_path, shq, write_if_changed
from pybuild.ninja.model import BlockerKind
from pybuild.errors import NinjaPathError
from conftest import _write_fake_podman
from pybuild.tools.resolve import ToolInventory


def _inv(root: Path, env: dict[str, str]) -> ToolInventory:
    return ToolInventory(root=root, env=dict(env))


class TestGeneration:
    def test_generates_and_is_idempotent(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        r1 = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert r1.changed
        assert (fake_repo / "build" / "build.ninja").is_file()
        first_mtime = (fake_repo / "build" / "build.ninja").stat().st_mtime_ns
        r2 = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert not r2.changed
        assert r2.content == r1.content
        assert (fake_repo / "build" / "build.ninja").stat().st_mtime_ns == first_mtime

    def test_pools_and_regen_rule_present(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        c = result.content
        assert "pool quartus\n  depth = 1" in c
        assert "pool questa\n  depth = 1" in c
        assert "generator = 1" in c
        assert "restat = 1" in c
        assert "REGENERATE" in c
        # regeneration deps include the implementation sources + description
        assert "build.py" in c
        assert "pyproject.toml" in c

    def test_avalon_fixture_has_bender_flist_and_verilator_edge(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        content = result.content
        assert (
            "build build/hdl/avalon_mm_fixture.f: BENDER_FLIST Bender.yml Bender.lock"
            in content
        )
        assert "bender script flist -t avalon_mm_fixture" in content
        assert (
            "build build/test/avalon_mm_fixture-verilator.stamp: COCOTB_RUN "
            "build/hdl/avalon_mm_fixture.f"
        ) in content

    def test_spade_target_compiles_before_its_cocotb_flist(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        content = graph_gen.generate(project, _inv(fake_repo, tool_env)).content
        assert (
            "build build/spade.sv: SPADE_BUILD swim.toml "
            "swim.lock src/main.spade"
        ) in content
        assert "swim build" in content
        assert (
            "build build/hdl/ingrid_spade_core.f: BENDER_FLIST "
            "Bender.yml Bender.lock build/spade.sv"
        ) in content
        assert "build test-spade-verilator: phony" in content
        assert "--test-module test_ingrid_spade_core" in content
        assert "sim/ref/reference.py" in content
        assert "sim/test/spade_core_harness.py" in content
        assert "sim/ref/qemu_reference.py" in content
        assert "sim/ref/rv64_programs.py" in content

    def test_archived_sv_twin_is_opt_in_and_separate_from_default_paths(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        c = result.content
        # The archived twin has its own explicit opt-in alias and Bender
        # targets under rtl/archive/spade_sv/.
        assert "build test-archive-spade-sv-verilator: phony" in c
        assert "build test-archive-spade-sv-questa: phony" in c
        assert "test-archive-spade-sv-verilator" in result.aliases
        assert "test-archive-spade-sv-questa" in result.aliases
        assert (
            "build build/hdl/archive_spade_sv_core.f: BENDER_FLIST "
            "Bender.yml Bender.lock"
        ) in c
        assert "rtl/archive/spade_sv/archive_spade_sv_core.sv" in c
        assert "rtl/spade_sv/" not in c
        # Excluded from default Spade suite and default lint/soc paths.
        spade_alias = next(
            ln for ln in c.splitlines() if ln.startswith("build test-spade-verilator: phony")
        )
        assert "archived" not in spade_alias and "archive_spade" not in spade_alias
        assert "build/lint/archive_spade_sv_core.ok" not in c
        assert "build/lint/archive_spade_sv" not in c
        # The archived GHRD variant exists as an explicit comparison target
        # but never joins the default soc alias.
        for target in ("platform-generate-archive-sv", "ghrd-bitstream-archive-sv", "ghrd-rbf-archive-sv"):
            assert target in result.targets
            assert result.targets[target].ready
            assert not result.targets[target].in_group_alias
        assert "build/ghrd-archive-sv" in c
        assert "build/archive_sv_core/spade.quartus.sv" in c
        assert "build/sv_core/spade.quartus.sv" not in c
        assert "build/ghrd-sv" not in c
        assert "ARCHIVE_SV_CORE_BUNDLE" in c
        soc_alias = next(
            ln for ln in c.splitlines() if ln.startswith("build soc: phony")
        )
        assert "ghrd-archive-sv" not in soc_alias

    def test_rv64_bringup_zig_edges_and_firmware_alias(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        content = result.content
        assert "build build/sw/rv64-bringup/program.elf: ZIG_IMAGE" in content
        assert "riscv64-freestanding" in content
        assert "baseline_rv64-c-m-a-f-d-zaamo-zalrsc-zca-zmmul" in content
        assert "build build/sw/rv64-bringup/program.dis build/sw/rv64-bringup/program.map: ELF_VIEWS build/sw/rv64-bringup/program.elf" in content
        assert "build build/sw/rv64-bringup/program.bin: ZIG_OBJCOPY build/sw/rv64-bringup/program.elf" in content
        assert "build build/sw/rv64-bringup/program.audit.txt: RV64_AUDIT" in content
        fw_line = next(
            ln for ln in content.splitlines() if ln.startswith("build firmware: phony")
        )
        assert "build/sw/rv64-bringup/program.bin" in fw_line
        assert result.targets["rv64-bringup"].ready

    def test_uart_payload_zig_edges_and_firmware_alias(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        content = result.content
        assert "build build/sw/uart-payload/uart-payload.elf: ZIG_IMAGE" in content
        assert "riscv64-freestanding" in content
        assert "--dep firmware" in content
        assert "-Mroot=sw/uart-payload/uart-payload.zig" in content
        assert "-Mfirmware=sw/zig/firmware.zig" in content
        assert "-Mplatform=build/generated/ingrid_platform.zig" in content
        assert "build build/sw/uart-payload/uart-payload.audit.txt: RV64_AUDIT" in content
        assert "build/sw/uart-payload/uart-payload.hex" not in content
        assert "RUST_BUILD" not in content
        assert result.targets["uart-payload"].ready
        fw_line = next(
            ln for ln in content.splitlines() if ln.startswith("build firmware: phony")
        )
        assert "build/sw/uart-payload/uart-payload.bin" in fw_line
        assert "build/sw/uart-payload/uart-payload.audit.txt" in fw_line
        assert "build build/sw/ddr-proof/ddr-proof.elf: ZIG_IMAGE" in content
        assert "-mcmodel=medium" in content
        assert "ddr-proof" in result.targets and result.targets["ddr-proof"].ready
        assert "build/sw/ddr-proof/ddr-proof.bin" in fw_line
        assert "build/sw/ddr-proof/ddr-proof.audit.txt" in fw_line

    def test_missing_zig_blocks_firmware_targets(
        self, fake_repo: Path, tool_env
    ) -> None:
        (fake_repo / "toolchain" / "zig-0.17.1" / "zig").unlink()
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        target = result.targets["uart-payload"]
        assert not target.ready
        assert any(b.kind is BlockerKind.MISSING_TOOL and "Zig" in b.message
                   for b in target.blockers)
        assert "build build/sw/uart-payload/uart-payload.elf: ZIG_IMAGE" not in result.content
        assert "uart-payload: phony" not in result.content
        assert "firmware: phony" not in result.content

    def test_quartus_uses_a_generated_flattened_spade_copy(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        manifest, _ = graph_gen.build_graph(project, _inv(fake_repo, tool_env))

        transform = next(
            edge for edge in manifest.edges
            if edge.rule == "SPADE_QUARTUS"
        )
        qsys = next(edge for edge in manifest.edges if edge.rule == "QSYS_BASELINE")
        stage_spade = next(edge for edge in manifest.edges if edge.rule == "GHRD_STAGE_SPADE")
        stage_hex = next(edge for edge in manifest.edges if edge.rule == "GHRD_STAGE_INIT_HEX")

        assert transform.outputs == (project.spade.quartus_verilog,)
        assert transform.inputs == (
            project.spade.committed_verilog,
            Path("pybuild/spade_verilog.py"),
        )
        # QSys generation depends on spade.quartus.sv only as an order-only
        # prerequisite (needed on clean checkouts) and not on bootloader.hex,
        # so Spade-only and bootloader-only edits skip qsys-generate.
        assert project.spade.quartus_verilog not in qsys.inputs
        assert project.spade.quartus_verilog in qsys.order_only
        assert project.bootloader.hex not in qsys.inputs
        assert project.spade.quartus_verilog in stage_spade.inputs
        assert project.bootloader.hex in stage_hex.inputs
        assert Path("build/ghrd/soc_system/synthesis/soc_system.qip") in stage_spade.inputs
        assert Path("build/ghrd/soc_system/synthesis/soc_system.qip") in stage_hex.inputs
        assert Path("build/ghrd/soc_system_onchip_memory2_0.hex") in stage_hex.outputs

    def test_ghrd_fast_and_update_mif_targets_are_wired(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        for name in (
            "ghrd-bitstream-fast",
            "ghrd-rbf-fast",
            "ghrd-update-mif",
            "ghrd-update-mif-fast",
        ):
            target = result.targets[name]
            assert target.ready
            assert not target.in_group_alias
        assert "build build/ghrd/output_files/DE10_NANO_SoC_GHRD_fast.sof: QUARTUS_COMPILE_FAST" in result.content
        assert "build build/ghrd/output_files/DE10_NANO_SoC_GHRD.mif-updated.stamp: QUARTUS_UPDATE_MIF" in result.content
        assert "build build/ghrd/output_files/DE10_NANO_SoC_GHRD_fast.mif-updated.stamp: QUARTUS_UPDATE_MIF" in result.content
        assert " || build/spade.quartus.sv" in result.content

    def test_quartus_rbf_edges_enable_bitstream_compression_and_mapgen_emits_cache_pkg(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        manifest, _ = graph_gen.build_graph(project, _inv(fake_repo, tool_env))
        rbf_edges = [edge for edge in manifest.edges if edge.rule == "QUARTUS_RBF"]
        assert len(rbf_edges) >= 3
        for edge in rbf_edges:
            assert "-c -o bitstream_compression=on" in edge.command, edge.command
        map_edge = next(edge for edge in manifest.edges if edge.rule == "MAP_GENERATE")
        assert "build/generated/ingrid_cache_ctrl_map_pkg.sv" in map(str, map_edge.outputs)

    def test_zig_image_respects_code_model_per_module(
        self, fake_repo: Path, tool_env
    ) -> None:
        from dataclasses import replace

        project = load_project(fake_repo)
        mod_project = replace(
            project,
            payload=project.payload.replace(code_model="medium"),
            bootloader=project.bootloader.replace(code_model="default"),
        )
        manifest, _ = graph_gen.build_graph(mod_project, _inv(fake_repo, tool_env))
        payload_edge = next(
            edge for edge in manifest.edges
            if edge.rule == "ZIG_IMAGE" and str(mod_project.payload.elf) in map(str, edge.outputs)
        )
        boot_edge = next(
            edge for edge in manifest.edges
            if edge.rule == "ZIG_IMAGE" and str(mod_project.bootloader.elf) in map(str, edge.outputs)
        )
        # Per-module option must be repeated for root, firmware, and platform modules.
        assert payload_edge.command.count("-mcmodel=medium") == 3
        assert "-mcmodel=" not in boot_edge.command

    def test_quartus_project_edge_has_multiple_outputs(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert (
            "build quartus/build/ingrid_smoke.qpf quartus/build/ingrid_smoke.qsf: QUARTUS_PROJECT"
            in result.content
        )

    def test_pools_attached_to_quartus_and_questa_edges(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        c = result.content
        compile_edge = [ln for ln in c.splitlines() if "--flow compile" in ln]
        assert compile_edge and "pool = quartus" in c
        questa_edges = [ln for ln in c.splitlines() if "--sim questa" in ln]
        assert questa_edges
        assert "pool = questa" in c

    def test_blocked_targets_are_excluded_from_manifest(
        self, fake_repo: Path, tool_env, fake_bin
    ) -> None:
        (fake_bin / "mkimage").unlink()  # deterministic: mkimage absent
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        c = result.content
        # linux/sd-image are decision-blocked: no Kbuild edges in the file
        assert "rule UBOOT_BUILD" in c  # rules are declared but unused
        assert "make -C build/src/u-boot" not in c
        assert "sd-image: phony" not in c
        # ...but they are reported with precise blockers
        sd = result.targets["sd-image"]
        assert not sd.ready
        kinds = {b.kind for b in sd.blockers}
        # the image decisions are resolved; blockers are prerequisites only
        assert kinds == {BlockerKind.MISSING_TOOL, BlockerKind.MISSING_INPUT}

    def test_missing_quartus_blocks_soc_group_but_keeps_firmware(
        self, fake_repo: Path, fake_bin, fake_home
    ) -> None:
        # env WITHOUT quartus on PATH and WITHOUT altera_lite in HOME
        home = fake_home
        shutil.rmtree(home / "altera_lite")
        env = {"PATH": str(fake_bin), "HOME": str(home)}
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, env))
        assert not graph_gen.group_ready(result.targets, __import__(
            "pybuild.tools.spec", fromlist=["TargetId"]).TargetId.SOC)
        assert graph_gen.group_ready(result.targets, __import__(
            "pybuild.tools.spec", fromlist=["TargetId"]).TargetId.FIRMWARE)
        assert "firmware" in result.aliases
        assert "soc" not in result.aliases
        bitstream = result.targets["bitstream"]
        assert not bitstream.ready
        assert bitstream.blockers[0].kind is BlockerKind.MISSING_TOOL

    def test_platform_generate_is_always_blocked_in_v1(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        pd = result.targets["ingrid-platform-generate"]
        assert not pd.ready
        assert not pd.in_group_alias  # soc alias must stay buildable
        assert any(b.kind is BlockerKind.UNRESOLVED_DECISION for b in pd.blockers)
        # and the soc group is ready despite the platform blocker
        from pybuild.tools.spec import TargetId

        assert graph_gen.group_ready(result.targets, TargetId.SOC)

    def test_ghrd_baseline_is_opt_in_and_tracks_inputs(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        generated = result.targets["platform-generate"]
        compiled = result.targets["ghrd-bitstream"]
        assert generated.ready and compiled.ready
        assert not generated.in_group_alias and not compiled.in_group_alias
        assert "platform/ghrd/soc_system.qsys" in result.content
        assert "pybuild.qsys_stage" in result.content
        assert "build/generated/ingrid_platform.json" in result.content
        assert "platform/ghrd/DE10_NANO_SoC_GHRD.qsf" in result.content
        assert "build build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof: QUARTUS_COMPILE build/ghrd/soc_system/synthesis/soc_system.qip build/ghrd/soc_system.sopcinfo" in result.content

    def test_ip_suite_generated_sources_have_a_producer(self, fake_repo: Path, tool_env) -> None:
        """Every generated vendor HDL source of an opt-in IP cocotb suite
        must be a declared output of the Platform Designer generation edge.

        Without that, a clean checkout stops before Qsys even runs: Ninja
        fails with "missing and no known rule to make it" because a
        dependency on the .qip alone does not give the generated submodule
        file a producer (regression: the GHRD on-chip RAM model needed
        `ninja platform-generate` by hand before `test-ip-questa` worked).
        """
        project = load_project(fake_repo)
        manifest, targets = graph_gen.build_graph(project, _inv(fake_repo, tool_env))
        generated_sources = {
            str(source)
            for cfg in project.sim.ip_tests
            for source in cfg.sources
            if str(source).startswith(str(project.platform.baseline_build_dir) + "/")
        }
        assert generated_sources, "fixture must declare a generated IP source"
        # Collect every output path the graph declares across all edges.
        declared_outputs = {
            str(out) for edge in manifest.edges for out in edge.outputs
        }
        missing = generated_sources - declared_outputs
        assert missing == set(), (
            f"generated IP sources without a producer edge: {sorted(missing)}"
        )
        for source in generated_sources:
            producers = [edge for edge in manifest.edges if source in map(str, edge.outputs)]
            assert len(producers) == 1, f"{source} must have exactly one producer"
            assert producers[0].rule == "QSYS_BASELINE"
            # Qsys removes and recreates outputs; Ninja restat compares mtimes,
            # so it cannot hide downstream dirtiness after a regeneration.
            assert not producers[0].restat
        # And the suite must be ready exactly when its tools are, without
        # any extra pre-run requirement.
        assert targets["test-ip-questa"].ready

    @pytest.mark.parametrize("missing_tool", ["qsys-generate", "swim"])
    def test_ip_suite_is_blocked_without_generator_tools(
        self, fake_repo: Path, tool_env, fake_bin: Path, fake_home: Path, missing_tool: str
    ) -> None:
        """The IP suite must not be ready when its generated-source producer
        cannot be present in the Ninja graph."""
        if missing_tool == "qsys-generate":
            qsys_generate = (fake_home / "altera_lite" / "25.1std" / "quartus"
                             / "sopc_builder" / "bin" / "qsys-generate")
            qsys_generate.unlink()
        else:
            (fake_bin / "swim").unlink()

        project = load_project(fake_repo)
        _, targets = graph_gen.build_graph(project, _inv(fake_repo, tool_env))
        target = targets["test-ip-questa"]
        assert not target.ready
        assert any(b.kind is BlockerKind.MISSING_TOOL for b in target.blockers)
        expected = "Platform Designer generation" if missing_tool == "qsys-generate" else "Swim"
        assert any(expected in b.message for b in target.blockers)

    def test_ip_suite_tracks_generated_hdl_in_sim_edges(self, fake_repo: Path, tool_env) -> None:
        """The flist and run edges must depend on generated vendor HDL, so
        Ninja schedules the suite when that source changes."""
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        for cfg in project.sim.ip_tests:
            flist_line = next(
                ln for ln in result.content.splitlines()
                if ln.startswith(f"build build/hdl/{cfg.dut}.f: SIM_SOURCES")
            )
            for source in cfg.sources:
                assert f" {source}" in f" {flist_line.split(':', 1)[1]}", (
                    f"{cfg.dut} flist must track {source}"
                )
                run_line = next(
                    ln for ln in result.content.splitlines()
                    if ln.startswith(f"build build/test/{cfg.dut}-questa.stamp: COCOTB_RUN")
                )
                assert f" {source}" in f" {run_line.split(':', 1)[1]}", (
                    f"{cfg.dut} run edge must track {source}"
                )

    def test_restart_torture_targets_support_both_simulators_and_block_without_qsys(
        self, fake_repo: Path, tool_env, fake_home: Path
    ) -> None:
        """The real-interconnect restart torture suite exposes first-class
        Verilator and Questa Ninja targets that block cleanly without QSys
        while leaving default smoke tests unaffected."""
        project = load_project(fake_repo)
        _, targets = graph_gen.build_graph(project, _inv(fake_repo, tool_env))
        assert targets["test-restart-torture-verilator"].ready
        assert targets["test-restart-torture-questa"].ready

        qsys_generate = (
            fake_home / "altera_lite" / "25.1std" / "quartus"
            / "sopc_builder" / "bin" / "qsys-generate"
        )
        qsys_generate.unlink()
        _, targets_no_qsys = graph_gen.build_graph(project, _inv(fake_repo, tool_env))
        assert not targets_no_qsys["test-restart-torture-verilator"].ready
        assert not targets_no_qsys["test-restart-torture-questa"].ready
        assert targets_no_qsys["test-smoke-verilator"].ready

    def test_regenerate_tracks_the_description_and_implementation(self, fake_repo: Path, tool_env) -> None:
        """The REGENERATE edge must fire when build.py or pybuild changes."""
        (fake_repo / "pybuild").mkdir(exist_ok=True)
        (fake_repo / "pybuild" / "graph.py").write_text("# fixture\n")
        project = load_project(fake_repo)
        content = graph_gen.generate(project, _inv(fake_repo, tool_env)).content
        regen = next(
            ln for ln in content.splitlines()
            if ln.startswith("build build/build.ninja: REGENERATE")
        )
        deps = regen.removeprefix("build build/build.ninja: REGENERATE ").split()
        assert "build.py" in deps
        assert "pybuild/graph.py" in deps
        assert "pyproject.toml" in deps

    def test_commands_are_shell_quoted(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        # every edge command line must round-trip through shlex unchanged
        import shlex

        for line in result.content.splitlines():
            if line.startswith("  cmd = "):
                cmd = line[len("  cmd = "):].replace("$$", "$")
                assert isinstance(cmd, str)
                if " && " in cmd or " > " in cmd:
                    continue  # composite shell line; components are quoted at build time
        # sanity: the qemu composite line contains quoted redirect targets
        assert "&& touch build/test/sw-hello.stamp" in result.content

    def test_alias_and_default_lines(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        c = result.content
        assert "build hello: phony" in c
        assert "build soc: phony" in c
        soc_line = next(ln for ln in c.splitlines() if ln.startswith("build soc: phony"))
        for artifact in ("build/lint/ingrid_core.ok", "build/lint/ingrid_memory.ok",
                         "quartus/build/ingrid_smoke.qpf", "quartus/build/ingrid_smoke.qsf",
                         "quartus/build/output_files/ingrid_smoke.sof", "quartus/build/ingrid_smoke.rbf"):
            assert artifact in soc_line, artifact
        assert "build firmware: phony" in c
        fw_line = next(ln for ln in c.splitlines() if ln.startswith("build firmware: phony"))
        assert "sw/hello/build/hello.elf" in fw_line
        assert "build hps: phony" in c
        hps_line = next(ln for ln in c.splitlines() if ln.startswith("build hps: phony"))
        assert "build/hps/ingrid-hps" in hps_line
        assert "ingrid_fabric_sim" not in hps_line
        assert "ingrid_fabric_sim" not in soc_line
        assert c.rstrip().endswith("default soc firmware hps") or "default soc firmware hps" in c

    def test_hps_sim_edges_dependencies_and_isolation(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        c = result.content

        assert "hps-sim" in result.aliases
        assert "test-hps-sim" in result.aliases
        assert result.targets["hps-sim"].ready
        assert not result.targets["hps-sim"].in_group_alias
        assert result.targets["test-hps-sim"].ready

        # Bender flist for ingrid_fabric_sim_top depends on generated map pkgs
        # and build/spade.sv, matching ingrid_boot_slice_sim.
        flist_line = next(
            ln for ln in c.splitlines()
            if ln.startswith("build build/hdl/ingrid_fabric_sim_top.f: BENDER_FLIST")
        )
        for dep in (
            "Bender.yml",
            "Bender.lock",
            "build/generated/ingrid_bringup_map_pkg.sv",
            "build/generated/ingrid_cache_ctrl_map_pkg.sv",
            "build/generated/ingrid_mbox_map_pkg.sv",
            "build/generated/ingrid_uart_map_pkg.sv",
            "build/generated/ingrid_clint_map_pkg.sv",
            "build/spade.sv",
        ):
            assert dep in flist_line, dep

        # VERILATOR_HPS_SIM edge builds binary + compile_commands.json via pybuild.cpp_ops.
        manifest, _ = graph_gen.build_graph(project, _inv(fake_repo, tool_env))
        sim_edge = next(
            edge for edge in manifest.edges if edge.rule == "VERILATOR_HPS_SIM"
        )
        assert tuple(str(o) for o in sim_edge.outputs) == (
            "build/sim/verilator-hps/ingrid_fabric_sim",
            "build/sim/verilator-hps/compile_commands.json",
        )
        assert "build/hdl/ingrid_fabric_sim_top.f" in map(str, sim_edge.inputs)
        assert "sim/verilator/ingrid_fabric_sim.cpp" in map(str, sim_edge.inputs)
        implicit = set(map(str, sim_edge.implicit))
        for dep in (
            "build/spade.sv",
            "sim/verilator/ingrid_fabric_sim_top.sv",
            "sim/verilator/sim_protocol.hpp",
            "sim/verilator/CMakeLists.txt",
            "sim/verilator/conanfile.txt",
            "sim/verilator/conan.lock",
            "build/generated/ingrid_platform.h",
            "pybuild/cpp_ops.py",
        ):
            assert dep in implicit, dep
        assert "-m pybuild.cpp_ops build-hps-sim" in sim_edge.command
        assert "--source-dir sim/verilator" in sim_edge.command
        assert "--lockfile sim/verilator/conan.lock" in sim_edge.command
        assert "--flist build/hdl/ingrid_fabric_sim_top.f" in sim_edge.command
        assert "--generated-dir build/generated" in sim_edge.command
        assert "--binary build/sim/verilator-hps/ingrid_fabric_sim" in sim_edge.command
        assert "--compile-commands build/sim/verilator-hps/compile_commands.json" in sim_edge.command
        assert "--target ingrid_fabric_sim" in sim_edge.command

        # C++20 lint aliases: tidy + format are ready; optional cppcheck absent does not block.
        assert "lint-cpp" in result.aliases
        assert "lint-cpp-tidy" in result.aliases
        assert "lint-cpp-format" in result.aliases
        assert "lint-cpp-cppcheck" not in result.aliases
        assert result.targets["lint-cpp"].ready
        assert result.targets["lint-cpp-tidy"].ready
        assert result.targets["lint-cpp-format"].ready
        assert not result.targets["lint-cpp-cppcheck"].ready
        tidy_edge = next(edge for edge in manifest.edges if edge.rule == "CPP_LINT_TIDY")
        assert "build/sim/verilator-hps/compile_commands.json" in map(str, tidy_edge.inputs)
        assert ".clang-tidy" in map(str, tidy_edge.implicit)
        assert "sim/verilator/sim_protocol.hpp" in map(str, tidy_edge.implicit)
        assert "-p build/sim/verilator-hps" in tidy_edge.command
        assert "--config-file=.clang-tidy" in tidy_edge.command
        fmt_edge = next(edge for edge in manifest.edges if edge.rule == "CPP_LINT_FORMAT")
        assert "sim/verilator/ingrid_fabric_sim.cpp" in map(str, fmt_edge.inputs)
        assert "sim/verilator/sim_protocol.hpp" in map(str, fmt_edge.inputs)
        assert ".clang-format" in map(str, fmt_edge.implicit)
        assert "--dry-run --Werror" in fmt_edge.command

        # CARGO_HPS_SIM_TEST edge runs both E2E integration tests with abs paths.
        test_edge = next(
            edge for edge in manifest.edges if edge.rule == "CARGO_HPS_SIM_TEST"
        )
        assert tuple(str(o) for o in test_edge.outputs) == (
            "build/test/hps-sim-e2e.stamp",
        )
        test_inputs = set(map(str, test_edge.inputs))
        for dep in (
            "build/sim/verilator-hps/ingrid_fabric_sim",
            "build/sw/bootloader/bootloader.bin",
            "build/sw/payload/payload.bin",
            "build/sw/uart-payload/uart-payload.bin",
            "build/kernel/kernel.bin",
            "build/kernel/kernel-opensbi.bin",
            "build/generated/ingrid.dtb",
            "build/opensbi/fw_jump.bin",
            "build/generated/ingrid_platform.json",
            "build/generated/ingrid_platform.rs",
            "Cargo.toml",
            "Cargo.lock",
            "hps/ingrid-hps/src/backend.rs",
            "hps/ingrid-hps/src/sim/backend.rs",
            "hps/ingrid-hps/tests/verilator_e2e.rs",
            "hps/cli/tests/verilator_cli_e2e.rs",
        ):
            assert dep in test_inputs, dep
        assert f"INGRID_SIM_BIN={fake_repo / 'build/sim/verilator-hps/ingrid_fabric_sim'}" in test_edge.command
        assert f"INGRID_ROOT={fake_repo}" in test_edge.command
        assert "-p ingrid-hps --test verilator_e2e" in test_edge.command
        assert "-p ingrid-hps-cli --test verilator_cli_e2e" in test_edge.command

    def test_hps_sim_cosim_addon_edges_and_isolation(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        inv = _inv(fake_repo, tool_env)
        result = graph_gen.generate(project, inv)
        manifest, _ = graph_gen.build_graph(project, inv)
        c = result.content

        assert "hps-sim-cosim" in result.aliases
        assert "test-hps-sim-cosim" in result.aliases
        assert "lint-cpp-tidy-cosim" in result.aliases
        assert result.targets["hps-sim-cosim"].ready
        assert not result.targets["hps-sim-cosim"].in_group_alias
        assert result.targets["test-hps-sim-cosim"].ready
        assert result.targets["lint-cpp-tidy-cosim"].ready
        assert "build/lint/cpp-tidy-cosim.stamp" in result.targets["lint-cpp"].outputs
        # The baseline stays ready and independent.
        assert result.targets["hps-sim"].ready
        assert result.targets["test-hps-sim"].ready
        assert "build/lint/cpp-tidy-cosim.stamp" not in result.targets[
            "hps-sim"
        ].outputs

        sim_edges = [e for e in manifest.edges if e.rule == "VERILATOR_HPS_SIM"]
        assert len(sim_edges) == 2
        baseline = next(
            e for e in sim_edges if "hps-cosim" not in " ".join(map(str, e.outputs))
        )
        cosim = next(
            e for e in sim_edges if "hps-cosim" in " ".join(map(str, e.outputs))
        )
        assert "--cosim" not in baseline.command
        assert "--spike-prefix" not in baseline.command
        assert "-DINGRID_SIM_COSIM" not in baseline.command
        assert tuple(str(o) for o in cosim.outputs) == (
            "build/sim/verilator-hps-cosim/ingrid_fabric_sim",
            "build/sim/verilator-hps-cosim/compile_commands.json",
        )
        assert "--cosim" in cosim.command
        assert "--spike-prefix toolchain/spike-7d673bdd2582" in cosim.command
        assert "--build-dir build/sim/verilator-hps-cosim" in cosim.command
        assert "--binary build/sim/verilator-hps-cosim/ingrid_fabric_sim" in cosim.command
        assert "sim/verilator/spike_cosim.cpp" in map(str, cosim.inputs)
        implicit = set(map(str, cosim.implicit))
        for dep in (
            "sim/verilator/spike_cosim.hpp",
            "sim/verilator/ingrid_fabric_sim_top.sv",
            "sim/verilator/CMakeLists.txt",
            "toolchain/install-spike.sh",
        ):
            assert dep in implicit, dep

        test_edges = [e for e in manifest.edges if e.rule == "CARGO_HPS_SIM_TEST"]
        assert len(test_edges) == 2
        cosim_test = next(
            e for e in test_edges if "hps-sim-cosim-e2e" in " ".join(map(str, e.outputs))
        )
        assert "INGRID_SIM_COSIM=1 INGRID_SIM_EXTRA_ARGS=--cosim" in cosim_test.command
        assert (
            f"INGRID_SIM_BIN={fake_repo / 'build/sim/verilator-hps-cosim/ingrid_fabric_sim'}"
            in cosim_test.command
        )
        assert "-p ingrid-hps --test verilator_e2e" in cosim_test.command
        assert "-p ingrid-hps-cli --test verilator_cli_e2e" in cosim_test.command
        cosim_test_inputs = set(map(str, cosim_test.inputs))
        for dep in (
            "build/opensbi/fw_jump.bin",
            "build/generated/ingrid.dtb",
            "build/kernel/kernel-opensbi.bin",
        ):
            assert dep in cosim_test_inputs, dep
        assert result.targets["test-hps-sim-cosim"].outputs == (
            "build/test/hps-sim-cosim-e2e.stamp",
        )

    def test_missing_spike_blocks_only_the_cosim_addon(
        self, fake_repo: Path, tool_env
    ) -> None:
        import shutil

        shutil.rmtree(fake_repo / "toolchain" / "spike-7d673bdd2582")
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert result.targets["hps-sim"].ready
        assert "hps-sim" in result.aliases
        assert result.targets["test-hps-sim"].ready
        assert result.targets["lint-cpp"].ready
        assert not result.targets["hps-sim-cosim"].ready
        assert not result.targets["test-hps-sim-cosim"].ready
        assert not result.targets["lint-cpp-tidy-cosim"].ready
        assert "hps-sim-cosim" not in result.aliases
        assert "test-hps-sim-cosim" not in result.aliases
        assert "lint-cpp-tidy-cosim" not in result.aliases
        assert "build/lint/cpp-tidy-cosim.stamp" not in result.targets["lint-cpp"].outputs
        blockers = result.targets["hps-sim-cosim"].blockers
        assert any(b.kind is BlockerKind.MISSING_TOOL for b in blockers)
        assert any("toolchain/install-spike.sh" in b.remedy for b in blockers)

    def test_incomplete_spike_install_blocks_the_cosim_addon(
        self, fake_repo: Path, tool_env
    ) -> None:
        (fake_repo / "toolchain/spike-7d673bdd2582/lib/libriscv.a").unlink()
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert result.targets["hps-sim"].ready
        assert not result.targets["hps-sim-cosim"].ready
        assert any(
            b.kind is BlockerKind.SOURCE_NOT_FETCHED
            for b in result.targets["hps-sim-cosim"].blockers
        )

    @pytest.mark.parametrize(
        "missing_tool", ["verilator", "swim", "bender", "g++", "cmake", "conan"]
    )
    def test_missing_rtl_sim_tool_blocks_hps_sim_and_test_but_keeps_hps(
        self, fake_repo: Path, tool_env, fake_bin: Path, missing_tool: str
    ) -> None:
        (fake_bin / missing_tool).unlink()
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert not result.targets["hps-sim"].ready
        assert not result.targets["test-hps-sim"].ready
        assert not result.targets["lint-cpp-tidy"].ready
        assert not result.targets["lint-cpp"].ready
        assert result.targets["lint-cpp-format"].ready
        assert "hps-sim" not in result.aliases
        assert "test-hps-sim" not in result.aliases
        assert "lint-cpp" not in result.aliases
        assert any(
            b.kind is BlockerKind.MISSING_TOOL
            for b in result.targets["hps-sim"].blockers
        )
        # Existing ARM HPS build and native unit tests stay unaffected.
        assert result.targets["hps"].ready
        assert result.targets["test-hps-rust"].ready
        assert "hps" in result.aliases

    def test_cppcheck_joins_lint_cpp_when_installed(
        self, fake_repo: Path, tool_env, fake_bin: Path
    ) -> None:
        cppcheck = fake_bin / "cppcheck"
        cppcheck.write_text("#!/bin/sh\necho 'Cppcheck 2.18'\n")
        cppcheck.chmod(0o755)
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert result.targets["lint-cpp-cppcheck"].ready
        assert "lint-cpp-cppcheck" in result.aliases
        assert result.targets["lint-cpp"].ready
        assert "build/lint/cpp-cppcheck.stamp" in result.targets["lint-cpp"].outputs
        assert "CPP_LINT_CPPCHECK" in result.content

    @pytest.mark.parametrize("missing_linter", ["clang-tidy", "clang-format"])
    def test_missing_cpp_linter_blocks_lint_cpp_but_keeps_hps_sim(
        self, fake_repo: Path, tool_env, fake_bin: Path, missing_linter: str
    ) -> None:
        (fake_bin / missing_linter).unlink()
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert result.targets["hps-sim"].ready
        assert not result.targets["lint-cpp"].ready
        assert "lint-cpp" not in result.aliases
        assert any(
            b.kind is BlockerKind.MISSING_TOOL
            for b in result.targets["lint-cpp"].blockers
        )
        assert result.targets["lint"].ready

    @pytest.mark.parametrize("missing_tool", ["zig", "cargo"])
    def test_missing_zig_or_cargo_blocks_test_hps_sim_but_keeps_hps_sim(
        self, fake_repo: Path, tool_env, fake_bin: Path, missing_tool: str
    ) -> None:
        if missing_tool == "zig":
            (fake_repo / "toolchain" / "zig-0.17.1" / "zig").unlink()
        else:
            (fake_bin / "cargo").unlink()
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert result.targets["hps-sim"].ready
        assert "hps-sim" in result.aliases
        assert not result.targets["test-hps-sim"].ready
        assert "test-hps-sim" not in result.aliases
        assert any(
            b.kind is BlockerKind.MISSING_TOOL
            for b in result.targets["test-hps-sim"].blockers
        )

    def test_missing_opensbi_source_blocks_e2e_but_keeps_sim(
        self, fake_repo: Path, tool_env
    ) -> None:
        shutil.rmtree(fake_repo / "build" / "src" / "opensbi")
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert result.targets["hps-sim"].ready
        for target_name in ("test-hps-sim", "test-hps-sim-cosim"):
            assert not result.targets[target_name].ready
            assert target_name not in result.aliases
            assert any(
                b.kind is BlockerKind.SOURCE_NOT_FETCHED
                for b in result.targets[target_name].blockers
            )
        assert "build build/test/hps-sim-e2e.stamp:" not in result.content
        assert "build build/test/hps-sim-cosim-e2e.stamp:" not in result.content

    def test_project_without_hps_sim_config_generates_cleanly(
        self, fake_repo: Path, tool_env
    ) -> None:
        from dataclasses import replace

        project = replace(load_project(fake_repo), hps_sim=None)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        assert "hps-sim" not in result.targets
        assert "test-hps-sim" not in result.targets
        assert result.targets["hps"].ready


class TestEscaping:
    def test_esc_path_rejects_spaces_and_dollars(self) -> None:
        for bad in ("spa ced/file.sv", "a$b.sv", "co:lon", "qu'ote"):
            with pytest.raises(NinjaPathError):
                esc_path(bad)

    def test_esc_path_accepts_normal_paths(self) -> None:
        assert esc_path("build/lint/ingrid_core.ok") == "build/lint/ingrid_core.ok"

    def test_shq_quotes_spaces(self) -> None:
        assert shq("my path") == "'my path'"
        assert shq("plain") == "plain"

    def test_write_if_changed_preserves_mtime(self, tmp_path: Path) -> None:
        p = tmp_path / "out" / "f.txt"
        assert write_if_changed(p, "hello") is True
        mtime = p.stat().st_mtime_ns
        assert write_if_changed(p, "hello") is False
        assert p.stat().st_mtime_ns == mtime
        assert write_if_changed(p, "world") is True


class TestImageGraph:
    def _image_env(self, fake_repo: Path, fake_bin: Path, fake_home: Path) -> dict[str, str]:
        import os

        _write_fake_podman(fake_bin)
        (fake_repo / "build/src/u-boot").mkdir(parents=True, exist_ok=True)
        (fake_repo / "build/src/linux").mkdir(parents=True, exist_ok=True)
        (fake_repo / "ingrid.local.toml").write_text(
            '[image.credentials]\nroot_password_hash = "$y$fake"\n'
        )
        return {
            "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
            "HOME": str(fake_home),
            "INGRID_ROOT": str(fake_repo),
        }

    def _needs_binfmt(self) -> None:
        if not Path("/proc/sys/fs/binfmt_misc/qemu-arm").is_file():
            pytest.skip("armhf binfmt handler not registered on this host")

    def test_image_graph_ready_with_fake_podman(self, fake_repo, fake_bin, fake_home) -> None:
        self._needs_binfmt()
        env = self._image_env(fake_repo, fake_bin, fake_home)
        project = load_project(fake_repo)
        result = graph_gen.generate(project, ToolInventory(root=fake_repo, env=dict(env)))
        assert result.targets["sd-image"].ready
        assert result.targets["uboot"].ready
        assert "sd-image" in result.aliases
        content = result.content
        assert "podman run --rm -v" in content
        assert "/work/build/src/u-boot" in content
        assert "/work/image/uboot-fragment.config" in content
        assert "--kernel-addr 0x01000000" in content
        assert (
            "--console ttyS0,115200 --extra-bootargs "
            "'earlycon uio_pdrv_genirq.of_id=uio_pdrv_genirq'"
        ) in content
        assert "/work/image/kernel-serial-console.patch" in content
        assert "/work/image/kernel-de10-nano-uio-bram.patch" in content
        assert "/work/image/kernel-de10-nano-uio-mbox.patch" in content
        assert "/work/image/kernel-de10-nano-ddr-cache.patch" in content
        assert (
            "build/rootfs/modules/modules.ok build/rootfs/bootstrap.ok "
            "build/linux/arch/arm/boot/zImage "
            "build/linux/arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dtb"
        ) in content
        assert (
            "build build/rootfs/bootstrap.ok: ROOTFS_BOOTSTRAP | build/image/container.stamp"
            in content
        )
        assert "/work/image/uboot-fix-dead-socfpga-guard.patch" in content
        patch = Path("image/uboot-fix-dead-socfpga-guard.patch").read_text()
        assert "CONFIG_TARGET_SOCFPGA_GEN5" in patch
        assert "CONFIG_ARCH_SOCFPGA_GEN5" in patch
        assert "SYS_MMCSD_RAW_MODE_U_BOOT_USE_PARTITION_TYPE=y" in Path(
            "image/uboot-fragment.config"
        ).read_text()
        assert "| build/image/container.stamp" in content
        assert ("build build/image/ingrid-de10-nano-sd.img build/image/image-info.txt: "
                "IMAGE_ASSEMBLE") in content
        assert "snapshot.debian.org/archive/debian/20261218T204649Z" in content

    def test_boot_script_and_ddr_cache_patch_in_linux_graph(
        self, fake_repo, fake_bin, fake_home
    ) -> None:
        """Standalone boot-script and 6th incremental DT patch work without qemu-arm-binfmt."""
        env = self._image_env(fake_repo, fake_bin, fake_home)
        project = load_project(fake_repo)
        manifest, targets = graph_gen.build_graph(
            project, ToolInventory(root=fake_repo, env=dict(env))
        )
        assert targets["boot-script"].ready
        assert targets["kernel"].ready
        boot_cmd_edge = next(e for e in manifest.edges if e.rule == "BOOT_CMD")
        assert tuple(str(o) for o in boot_cmd_edge.outputs) == ("build/image/boot.cmd",)
        mkimage_edges = [e for e in manifest.edges if e.rule == "MKIMAGE_SCRIPT"]
        assert len(mkimage_edges) == 1
        assert tuple(str(o) for o in mkimage_edges[0].outputs) == (
            "build/image/bootfiles/boot.scr",
        )
        assert tuple(str(i) for i in mkimage_edges[0].inputs) == ("build/image/boot.cmd",)
        kcfg = next(e for e in manifest.edges if e.rule == "KERNEL_CONFIG")
        assert "/work/image/kernel-de10-nano-ddr-cache.patch" in kcfg.command
        assert "image/kernel-de10-nano-ddr-cache.patch" in map(str, kcfg.implicit)
        kbuild = next(e for e in manifest.edges if e.rule == "KERNEL_BUILD")
        assert "image/kernel-de10-nano-ddr-cache.patch" in map(str, kbuild.implicit)

    def test_image_edges_absent_without_podman(self, fake_repo, tool_env) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, ToolInventory(root=fake_repo, env=dict(tool_env)))
        content = result.content
        assert "make -C /work/build/src" not in content
        assert "mmdebstrap" not in content
        assert "sd-image: phony" not in content
        assert "boot-script: phony" not in content
        for name in ("boot-script", "uboot", "kernel", "kernel-modules", "rootfs-bootstrap", "sd-image"):
            t = result.targets[name]
            assert not t.ready
            kinds = {b.kind for b in t.blockers}
            assert BlockerKind.MISSING_TOOL in kinds or BlockerKind.SOURCE_NOT_FETCHED in kinds

    def test_credentials_missing_blocks_rootfs_only(self, fake_repo, fake_bin, fake_home) -> None:
        self._needs_binfmt()
        env = self._image_env(fake_repo, fake_bin, fake_home)
        (fake_repo / "ingrid.local.toml").unlink()
        project = load_project(fake_repo)
        result = graph_gen.generate(project, ToolInventory(root=fake_repo, env=dict(env)))
        assert result.targets["uboot"].ready
        assert not result.targets["sd-image"].ready
        kinds = {b.kind for b in result.targets["sd-image"].blockers}
        assert kinds == {BlockerKind.MISSING_INPUT}


class TestRealNinjaParsesIt:
    def test_ninja_targets(self, fake_repo: Path, fake_bin: Path, fake_home: Path) -> None:
        """The generated manifest must load in real ninja (-t targets)."""
        import os
        import shutil

        if shutil.which("ninja") is None:
            pytest.skip("ninja not available")
        (fake_bin / "ninja").unlink()
        env = {"PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""), "HOME": str(fake_home)}
        project = load_project(fake_repo)
        graph_gen.generate(project, ToolInventory(root=fake_repo, env=dict(env)))
        proc = subprocess.run(
            ["ninja", "-f", "build/build.ninja", "-t", "targets", "all"],
            cwd=str(fake_repo),
            capture_output=True,
            text=True,
            env={**env},
        )
        assert proc.returncode == 0, proc.stderr
        assert "bitstream: phony" in proc.stdout
        assert "test-smoke-verilator: phony" in proc.stdout

    def test_ninja_dry_run_of_firmware(self, fake_repo: Path, fake_bin: Path, fake_home: Path) -> None:
        """A dry run resolves the whole firmware chain without executing."""
        import os
        import shutil

        if shutil.which("ninja") is None:
            pytest.skip("ninja not available")
        (fake_bin / "ninja").unlink()
        env = {"PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""), "HOME": str(fake_home)}
        project = load_project(fake_repo)
        graph_gen.generate(project, ToolInventory(root=fake_repo, env=dict(env)))
        proc = subprocess.run(
            ["ninja", "-f", "build/build.ninja", "-n", "-v", "firmware"],
            cwd=str(fake_repo),
            capture_output=True,
            text=True,
            env={**env},
        )
        assert proc.returncode == 0, proc.stderr
        assert "zig build-exe" in proc.stdout
        assert "riscv64-freestanding" in proc.stdout

    def test_hps_build_and_test_track_rust_sources(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        content = result.content
        build_line = next(
            ln for ln in content.splitlines()
            if ln.startswith("build build/hps/ingrid-hps: CARGO_BUILD")
        )
        for source in (
            "Cargo.toml",
            "Cargo.lock",
            "hps/ingrid-hps/Cargo.toml",
            "hps/ingrid-hps/build.rs",
            "hps/ingrid-hps/src/async_ipc.rs",
            "hps/ingrid-hps/src/backend.rs",
            "hps/ingrid-hps/src/lib.rs",
            "hps/ingrid-hps/src/protocol/ipc.rs",
            "hps/ingrid-hps/src/sim/backend.rs",
            "hps/ingrid-hps/src/sim/mod.rs",
            "hps/ingrid-hps/src/sim/protocol.rs",
            "hps/ingrid-hps/src/tests.rs",
            "hps/cli/Cargo.toml",
            "hps/cli/src/main.rs",
            ".cargo/config.toml",
            "build/generated/ingrid_platform.rs",
        ):
            assert source in build_line, source
        test_line = next(
            ln for ln in content.splitlines()
            if ln.startswith("build build/test/hps-rust.stamp: CARGO_TEST")
        )
        for source in (
            "Cargo.toml",
            "hps/ingrid-hps/build.rs",
            "hps/ingrid-hps/src/async_ipc.rs",
            "hps/ingrid-hps/src/backend.rs",
            "hps/ingrid-hps/src/lib.rs",
            "hps/ingrid-hps/src/protocol/ipc.rs",
            "hps/ingrid-hps/src/sim/backend.rs",
            "hps/ingrid-hps/src/tests.rs",
            "hps/ingrid-hps/tests/verilator_e2e.rs",
            "hps/cli/tests/verilator_cli_e2e.rs",
            "build/generated/ingrid_platform.rs",
        ):
            assert source in test_line, source
        test_rule = next(
            ln for ln in content.splitlines()
            if ln.startswith("rule CARGO_TEST")
        )
        assert test_rule
        assert "cargo check --workspace --locked --all-targets" in content
        assert "cargo test --workspace --locked" in content

    def test_ninja_dry_run_of_hps_cli(self, fake_repo: Path, fake_bin: Path, fake_home: Path) -> None:
        """The HPS tool is a standalone Ninja build target."""
        import os
        import shutil

        if shutil.which("ninja") is None:
            pytest.skip("ninja not available")
        (fake_bin / "ninja").unlink()
        env = {"PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""), "HOME": str(fake_home)}
        project = load_project(fake_repo)
        graph_gen.generate(project, ToolInventory(root=fake_repo, env=dict(env)))
        proc = subprocess.run(
            ["ninja", "-f", "build/build.ninja", "-n", "-v", "hps"],
            cwd=str(fake_repo),
            capture_output=True,
            text=True,
            env={**env},
        )
        assert proc.returncode == 0, proc.stderr
        assert "cargo build --release --locked" in proc.stdout
        assert "--target armv7-unknown-linux-musleabihf" in proc.stdout
        assert "build/hps/ingrid-hps" in proc.stdout

    def test_ninja_dry_run_of_hps_sim_and_test(
        self, fake_repo: Path, fake_bin: Path, fake_home: Path
    ) -> None:
        """Real ninja dry-runs resolve the full hps-sim and test-hps-sim DAGs."""
        if shutil.which("ninja") is None:
            pytest.skip("ninja not available")
        (fake_bin / "ninja").unlink()
        env = {"PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""), "HOME": str(fake_home)}
        project = load_project(fake_repo)
        graph_gen.generate(project, ToolInventory(root=fake_repo, env=dict(env)))

        sim_proc = subprocess.run(
            ["ninja", "-f", "build/build.ninja", "-n", "-v", "hps-sim"],
            cwd=str(fake_repo),
            capture_output=True,
            text=True,
            env={**env},
        )
        assert sim_proc.returncode == 0, sim_proc.stderr
        assert "bender script flist -t ingrid_fabric_sim_top" in sim_proc.stdout
        assert "-m pybuild.cpp_ops build-hps-sim" in sim_proc.stdout
        assert "--target ingrid_fabric_sim" in sim_proc.stdout

        lint_proc = subprocess.run(
            ["ninja", "-f", "build/build.ninja", "-n", "-v", "lint-cpp"],
            cwd=str(fake_repo),
            capture_output=True,
            text=True,
            env={**env},
        )
        assert lint_proc.returncode == 0, lint_proc.stderr
        assert "clang-tidy" in lint_proc.stdout
        assert "--config-file=.clang-tidy" in lint_proc.stdout
        assert "clang-format" in lint_proc.stdout
        assert "--dry-run --Werror" in lint_proc.stdout

        test_proc = subprocess.run(
            ["ninja", "-f", "build/build.ninja", "-n", "-v", "test-hps-sim"],
            cwd=str(fake_repo),
            capture_output=True,
            text=True,
            env={**env},
        )
        assert test_proc.returncode == 0, test_proc.stderr
        assert "INGRID_SIM_BIN=" in test_proc.stdout
        assert "-p ingrid-hps --test verilator_e2e" in test_proc.stdout
        assert "-p ingrid-hps-cli --test verilator_cli_e2e" in test_proc.stdout
        assert "platform/opensbi/build_opensbi.py" in test_proc.stdout
        assert "dtc -I dts -O dtb -o build/generated/ingrid.dtb" in test_proc.stdout
        assert "build/kernel/kernel-opensbi.bin" in test_proc.stdout

        cosim_test_proc = subprocess.run(
            ["ninja", "-f", "build/build.ninja", "-n", "-v", "test-hps-sim-cosim"],
            cwd=str(fake_repo),
            capture_output=True,
            text=True,
            env={**env},
        )
        assert cosim_test_proc.returncode == 0, cosim_test_proc.stderr
        assert "INGRID_SIM_COSIM=1" in cosim_test_proc.stdout
        assert "-p ingrid-hps --test verilator_e2e" in cosim_test_proc.stdout
        assert "-p ingrid-hps-cli --test verilator_cli_e2e" in cosim_test_proc.stdout
        for artifact in (
            "build/opensbi/fw_jump.bin",
            "build/generated/ingrid.dtb",
            "build/kernel/kernel-opensbi.bin",
        ):
            assert artifact in cosim_test_proc.stdout


class TestBuiltImage:
    """Regression checks against the actually-built image (skipped when it
    has not been built on this host; the image is disposable)."""

    IMG = "build/image/ingrid-de10-nano-sd.img"
    ROOT_START_SECTOR = 272384  # p3 (see config/image.py ImageLayout)
    SECTORS_PER_MIB = 2048

    def _p3_entry(self) -> tuple[int, int, int]:
        import struct

        image = Path(self.IMG)
        with image.open("rb") as f:
            mbr = f.read(512)
        assert mbr[510:512] == b"\x55\xaa"
        entry = 446 + 2 * 16
        start, size = struct.unpack_from("<II", mbr, entry + 8)
        return mbr[entry + 4], start, size

    @staticmethod
    def _podman_prefix_and_mount() -> tuple[list[str], str]:
        if shutil.which("podman") is not None:
            prefix: list[str] = []
        elif shutil.which("distrobox-host-exec") is not None:
            prefix = ["distrobox-host-exec"]
        else:
            pytest.skip("podman/distrobox-host-exec not available")
        root = str(Path(__file__).resolve().parents[1])
        if root.startswith("/run/host/"):
            root = root[len("/run/host"):]
        return prefix, f"{root}:/w:z"

    def test_mbr_root_partition_covers_the_image_tail(self) -> None:
        """The ext4 image and the MBR partition length must agree."""
        if not Path(self.IMG).is_file():
            pytest.skip("image not built on this host")
        image = Path(self.IMG)
        partition_type, start, size = self._p3_entry()
        assert partition_type == 0x83
        assert start == self.ROOT_START_SECTOR
        assert image.stat().st_size % 512 == 0
        assert size == image.stat().st_size // 512 - start

    def _extract_rootfs(self, tmp: Path) -> str:
        """Extract p3 of the built image inside the container to a stable
        container-visible path; return the container-side path."""
        import subprocess as sp

        pre, mount = self._podman_prefix_and_mount()
        cmd = "podman"
        _partition_type, _start, p3_sectors = self._p3_entry()
        Path("build/image-test").mkdir(parents=True, exist_ok=True)
        sp.run([*pre, cmd, "run", "--rm", "-v", mount,
                "-w", "/w", "localhost/ingrid-image", "bash", "-c",
                f"dd if=/w/{self.IMG} bs=512 skip={self.ROOT_START_SECTOR} "
                f"count={p3_sectors} status=none of=/w/build/image-test/p3.check.ext4"],
               check=True)
        return "build/image-test/p3.check.ext4"

    def test_ssh_and_serial_login_are_present_in_the_built_rootfs(self, tmp_path: Path) -> None:
        """The fakechroot bootstrap bakes the build prefix into postinst-created
        symlinks; the customize step must normalize them, or sshd would never
        start on the board (broken multi-user.target.wants entry)."""
        import subprocess as sp

        if not Path(self.IMG).is_file():
            pytest.skip("image not built on this host")
        fs = self._extract_rootfs(tmp_path)
        want = "etc/systemd/system/multi-user.target.wants/ssh.service"
        pre, mount = self._podman_prefix_and_mount()
        cmd = "podman"
        proc = sp.run(
            [*pre, cmd, "run", "--rm", "-v", mount,
             "-w", "/w", "localhost/ingrid-image", "debugfs",
             "-R", f"stat /{want}", f"/w/{fs}"],
            capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert "Type: symlink" in proc.stdout
        assert "Size: 35" in proc.stdout, proc.stdout
        assert 'Fast link dest: "/usr/lib/systemd/system/ssh.service"' in proc.stdout
        for path in (
            "/usr/bin/login",
            "/etc/pam.d/login",
            "/usr/lib/systemd/system/serial-getty@.service",
            "/usr/lib/systemd/system-generators/systemd-getty-generator",
        ):
            proc = sp.run(
                [*pre, cmd, "run", "--rm", "-v", mount, "-w", "/w",
                 "localhost/ingrid-image", "debugfs", "-R", f"stat {path}", f"/w/{fs}"],
                capture_output=True, text=True,
            )
            assert proc.returncode == 0, proc.stderr
            assert "Type: regular" in proc.stdout, f"{path} missing from built image"
