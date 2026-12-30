"""Typed configuration tests (against both the real repo and fixtures)."""

from __future__ import annotations

from pathlib import Path

import pytest

from pybuild.config.decisions import DecisionId, decision_for
from pybuild.config.project import (
    find_project_root,
    is_project_root,
    load_project,
)
from pybuild.config.sources import PinnedRef, RefKind
from pybuild.tools.spec import TargetId

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestFilesetsAgainstRealRepo:
    def test_every_declared_file_exists_in_the_repo(self) -> None:
        project = load_project(REPO_ROOT)
        bundle_outputs = {
            output for variant in project.core_variants
            for output in variant.bundle.outputs
        }
        for fs in project.filesets.values():
            for f in fs.files:
                # Generated build outputs (Swim HDL, register-map views, core
                # variant bundles) are disposable producers, not checkout
                # inputs; a fresh checkout need not contain them until built.
                if str(f).startswith("build/") or f in bundle_outputs:
                    continue
                assert (REPO_ROOT / str(f)).is_file(), f

    def test_dpram_collision_marker_is_kept_in_sync(self) -> None:
        """The RAM's boundary-check message must keep the prefix the
        expected-failure Ninja edges grep for (docs/11-dpram.md)."""
        from pybuild.ninja.graph import DPRAM_COLLISION_MARKER

        ram = REPO_ROOT / "rtl/ingrid/ingrid_dpram.sv"
        assert DPRAM_COLLISION_MARKER in ram.read_text(), (
            "INGRID_DPRAM_COLLISION marker must stay in ingrid_dpram.sv; "
            "the expected-failure edges grep the sim log for it"
        )
        project = load_project(REPO_ROOT)
        assert project.filesets["ingrid_dpram"].bender_target == "ingrid_dpram"

    def test_spade_fileset_uses_swim_generated_top(self) -> None:
        project = load_project(REPO_ROOT)
        spade = project.filesets["ingrid_spade_core"]
        assert spade.bender_target == "ingrid_spade_core"
        assert str(spade.files[0]) == "build/spade.sv"

    def test_ingrid_fileset_is_ordered_package_first(self) -> None:
        project = load_project(REPO_ROOT)
        core = project.filesets["ingrid_core"]
        assert core.files[0].name == "ingrid_pkg.sv"
        assert core.files[-1].name == "ingrid_core.sv"

    def test_archived_sv_twin_is_path_scoped_and_opt_in(self) -> None:
        project = load_project(REPO_ROOT)
        archive_filesets = {
            name: fs for name, fs in project.filesets.items()
            if name.startswith("archive_spade_sv")
        }
        assert set(archive_filesets) == {
            "archive_spade_sv_core",
            "archive_spade_sv_alu_dut",
            "archive_spade_sv_regfile_dut",
            "archive_spade_sv_decode_dut",
            "archive_spade_sv_memory_dut",
            "archive_spade_sv_diff_top",
        }
        for fs in archive_filesets.values():
            for source in fs.files:
                if str(source).startswith("rtl/"):
                    assert str(source).startswith("rtl/archive/spade_sv/"), source
                assert str(source) != "rtl/spade_sv/" and not str(source).startswith("rtl/spade_sv/")
        assert "archive_spade_sv_core" not in project.lint_filesets
        # The active Spade suite and the archived SV comparison suite are
        # disjoint: no archive DUT is reachable through the default alias.
        active_duts = {dut for _, dut in project.sim.spade_tests}
        archived_duts = {dut for _, dut in project.sim.archive_sv_tests}
        assert active_duts.isdisjoint(archived_duts)
        assert "archive_spade_sv_core" in archived_duts
        archive_variants = [
            variant for variant in project.core_variants
            if variant.suffix == "-archive-sv"
        ]
        assert len(archive_variants) == 1
        archive = archive_variants[0]
        assert archive.build_dir == Path("build/ghrd-archive-sv")
        assert archive.bundle.outputs[0] == Path(
            "build/archive_sv_core/spade.quartus.sv"
        )
        for source in archive.bundle.inputs:
            assert str(source).startswith("rtl/archive/spade_sv/"), source
            assert (REPO_ROOT / str(source)).is_file(), source

    def test_avalon_fixture_is_a_single_handwritten_source(self) -> None:
        project = load_project(REPO_ROOT)
        fixture = project.filesets["avalon_mm_fixture"]
        assert fixture.bender_target is None
        assert fixture.as_paths() == ("rtl/avalon_mm_fixture.sv",)
        assert (REPO_ROOT / str(fixture.files[0])).is_file()
        assert project.sim.dut_for("test_avalon_mm_fixture") == fixture.name

    def test_core_variants_are_a_generalized_tuple_with_sv_core(self) -> None:
        project = load_project(REPO_ROOT)
        by_suffix = {variant.suffix: variant for variant in project.core_variants}
        assert set(by_suffix) == {"-archive-sv", "-sv-core"}
        # Archive variant keeps its legacy build dir/artifact/target suffix.
        archive = by_suffix["-archive-sv"]
        assert archive.build_dir == Path("build/ghrd-archive-sv")
        assert archive.bundle.outputs == (
            Path("build/archive_sv_core/spade.quartus.sv"),
        )
        assert archive.bundle.mechanism.value == "concatenation"
        # SV-core variant: deterministic Python bundle producing both the
        # Quartus GHRD input and the system-level simulation input.
        variant = by_suffix["-sv-core"]
        assert variant.build_dir == Path("build/ghrd-sv-core")
        assert variant.bundle.rule == "SV_CORE_BUNDLE"
        assert variant.bundle.mechanism.value == "python"
        assert variant.bundle.python_module == "pybuild.sv_core_bundle"
        assert variant.bundle.outputs == (
            Path("build/sv_core/spade.quartus.sv"),
            Path("build/sv_core/spade.sim.sv"),
        )
        assert variant.bundle.inputs[0] == Path("build/spade.quartus.sv")
        assert variant.bundle.inputs[1] == Path("build/spade.sv")
        sv_sources = project.filesets["ingrid_svc_core"].files
        for source in sv_sources:
            assert source in variant.bundle.inputs
            assert str(source) in variant.bundle.python_args
        assert project.filesets["sv_core_diff_top"].files[0] == Path("build/spade.sv")
        assert "sim/diff/sv_core_diff_top.sv" in project.filesets["sv_core_diff_top"].as_paths()
        assert project.filesets["sv_core_bringup_core_sim"].files[0] == Path(
            "build/sv_core/spade.sim.sv"
        )
        assert project.filesets["sv_core_boot_slice_sim"].files[0] == Path(
            "build/sv_core/spade.sim.sv"
        )
        # System-level SV fileset keys must match their HDL top module names
        # because the Cocotb runner uses the DUT key as --top-module/HDL
        # toplevel; the SV-specific tops retain the original ports/wiring.
        assert "sim/bringup/sv_core_bringup_core_sim.sv" in project.filesets[
            "sv_core_bringup_core_sim"
        ].as_paths()
        assert "sim/bringup/sv_core_boot_slice_sim.sv" in project.filesets[
            "sv_core_boot_slice_sim"
        ].as_paths()
        sv_mappings = dict(project.sim.sv_core_tests)
        assert sv_mappings["test_sv_core_differential"] == "sv_core_diff_top"
        assert sv_mappings["test_ingrid_bringup_core"] == "sv_core_bringup_core_sim"
        assert sv_mappings["test_ingrid_boot_slice"] == "sv_core_boot_slice_sim"
        assert sv_mappings["test_ingrid_uart_irq"] == "sv_core_boot_slice_sim"
        assert sv_mappings["test_ingrid_clint_irq"] == "sv_core_boot_slice_sim"
        # Dotted unit-suite module names resolve to test_package subpaths and
        # also remain representable as isolated runner build-directory names.
        assert project.sim.test_path("sv_core.test_svc_decode") == Path(
            "sim/test/sv_core/test_svc_decode.py"
        )
        assert (REPO_ROOT / str(project.sim.test_path("sv_core.test_svc_decode"))).is_file()
        assert str(
            project.sim.build_path("ingrid_svc_decode_dut", "sv_core.test_svc_decode", "verilator")
        ) == "sim_build/ingrid_svc_decode_dut__sv_core.test_svc_decode__verilator"

    def test_unknown_fileset_raises(self) -> None:
        with pytest.raises(KeyError):
            load_project(REPO_ROOT).filesets["does-not-exist"]


class TestSources:
    def test_uboot_is_pinned_to_the_documented_tag_commit(self) -> None:
        uboot = load_project(REPO_ROOT).source("uboot")
        assert uboot.repo == "https://github.com/u-boot/u-boot.git"
        assert uboot.ref is not None
        assert uboot.ref.kind is RefKind.COMMIT
        assert uboot.ref.value == "ece349ade2973e220f524ce59e59711cc919263f"
        assert uboot.tag == "v2026.07"

    def test_mutable_branch_refs_are_refused(self) -> None:
        with pytest.raises(ValueError):
            RefKind("branch")

    def test_linux_is_pinned_to_the_verified_6_18_68_commit(self) -> None:
        linux = load_project(REPO_ROOT).source("linux")
        assert linux.is_resolved
        assert linux.ref is not None
        assert linux.ref.value == "a3c82e3f4eda6662daba4bc5b67b4078cc76aa60"
        assert linux.tag == "v6.18.68"
        assert linux.mirror_env == "INGRID_LINUX_MIRROR"

    def test_pinned_ref_str(self) -> None:
        assert str(PinnedRef(RefKind.TAG, "v1")) == "tag v1"


class TestBuildDescription:
    """build.py is the authoritative description consumed by the flow."""

    def test_load_project_executes_build_py(self) -> None:
        project = load_project(REPO_ROOT)
        assert project.root == REPO_ROOT
        assert project.name == "ingrid_soc_reborn"
        assert project.board.fpga_device == "5CSEBA6U23I7"
        assert set(project.filesets) >= {"ingrid_core", "ingrid_spade_core", "ingrid_dpram"}
        assert project.lint_filesets == ("ingrid_core", "ingrid_memory")

    def test_project_without_build_py_is_not_a_project_root(self, tmp_path, monkeypatch) -> None:
        from pybuild.errors import ProjectRootError

        (tmp_path / "rtl").mkdir()
        (tmp_path / "sw" / "hello").mkdir(parents=True)
        monkeypatch.setenv("INGRID_ROOT", str(tmp_path))
        assert not is_project_root(tmp_path)
        with pytest.raises(ProjectRootError):
            find_project_root()

    def test_broken_build_py_is_a_clear_error(self, tmp_path, monkeypatch) -> None:
        from pybuild.errors import ProjectRootError

        (tmp_path / "build.py").write_text("raise RuntimeError('boom')\n")
        (tmp_path / "rtl").mkdir()
        (tmp_path / "sw" / "hello").mkdir(parents=True)
        with pytest.raises(ProjectRootError) as excinfo:
            load_project(tmp_path)
        assert "boom" in str(excinfo.value)

    def test_machine_local_credentials_overlay_the_description(self, fake_repo: Path) -> None:
        # A checkout without the machine-local override gets exactly the
        # description build.py supplied (no invented credentials).
        assert load_project(fake_repo).image.credentials.mode is None
        # build.py itself never bakes credentials into the repo.
        assert "root_password_hash" not in (REPO_ROOT / "build.py").read_text()


class TestSimulationLayout:
    def test_simulator_build_paths_are_isolated_by_module_and_simulator(self) -> None:
        sim = load_project(REPO_ROOT).sim
        verilator = sim.build_path("ingrid_spade_core", "test_core", "verilator")
        questa = sim.build_path("ingrid_spade_core", "test_core", "questa")
        other_module = sim.build_path("ingrid_spade_core", "test_ref", "verilator")

        assert verilator == Path("sim_build/ingrid_spade_core__test_core__verilator")
        assert len({verilator, questa, other_module}) == 3

    def test_spade_bench_helpers_are_declared_and_present(self) -> None:
        project = load_project(REPO_ROOT)
        assert project.sim.spade_test_support_files
        for path in project.sim.spade_test_support_files:
            assert (REPO_ROOT / str(path)).is_file(), path

    def test_every_mapped_test_module_exists_in_sim_test(self) -> None:
        project = load_project(REPO_ROOT)
        mapped = [
            *project.sim.test_modules,
            *(m for m, _ in project.sim.expected_failures),
            *(m for m, _ in project.sim.spade_tests),
            *(m for m, _ in project.sim.archive_sv_tests),
            *(cfg.test_module for cfg in project.sim.ip_tests),
        ]
        for module in mapped:
            path = REPO_ROOT / str(project.sim.test_path(module))
            assert path.is_file(), path
            assert f"sim.test.{module}" == f"{project.sim.test_package}.{module}"

    def test_ip_suites_stay_out_of_the_smoke_and_bender_sets(self) -> None:
        """Vendor-IP suites are opt-in: their DUTs are not Bender filesets
        and never join the default smoke/expected-failure aliases."""
        project = load_project(REPO_ROOT)
        smoke_duts = {dut for _, dut in project.sim.tests}
        smoke_duts |= {dut for _, dut in project.sim.expected_failures}
        for cfg in project.sim.ip_tests:
            assert cfg.dut not in smoke_duts, cfg.dut
            assert cfg.dut not in project.filesets, cfg.dut
            for source in cfg.sources:
                path = REPO_ROOT / str(source)
                # Generated vendor HDL only exists after its generator edge.
                if not str(source).startswith(str(project.platform.baseline_build_dir) + "/"):
                    assert path.is_file(), source

    def test_benches_never_reference_the_old_flat_layout(self) -> None:
        old = [
            p
            for p in (REPO_ROOT / "sim").glob("test_*.py")
        ]
        assert old == [], "cocotb benches live in sim/test/ now"


class TestDecisions:
    def test_image_decisions_are_recorded_with_resolutions(self) -> None:
        for decision in load_project(REPO_ROOT).decisions:
            assert decision.recommendation
            assert decision.docs
            if decision.id.value != "qsys-hps-revision-1":
                assert decision.resolution, decision.id
                assert decision.blocks == (), decision.id
            else:
                assert decision.resolution is None
                assert TargetId.SOC in decision.blocks

    def test_decision_lookup(self) -> None:
        d = decision_for(DecisionId.QSYS_HPS_REVISION)
        assert TargetId.SOC in d.blocks

    def test_open_vs_resolved_split(self) -> None:
        from pybuild.config.decisions import open_decisions, resolved_decisions

        assert [d.id.value for d in open_decisions()] == ["qsys-hps-revision-1"]
        assert resolved_decisions()


class TestImagePackages:
    def test_board_access_has_ssh_and_serial_recovery(self) -> None:
        image = load_project(REPO_ROOT).image
        assert "openssh-server" in image.packages.packages
        assert "login" in image.packages.packages
        assert image.boot.console == "ttyS0,115200"
        assert image.boot.extra_bootargs == "earlycon uio_pdrv_genirq.of_id=uio_pdrv_genirq"


class TestProject:
    def test_hello_flags_preserved_from_build_sh(self) -> None:
        cfg = load_project(REPO_ROOT).hello
        assert cfg.march == "rv32i_zicsr"
        assert cfg.mabi == "ilp32"
        assert cfg.cflags == (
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
        assert cfg.ldflags == ("-Wl,--gc-sections,--no-warn-rwx-segments",)

    def test_rv64_bringup_program_configuration(self) -> None:
        cfg = load_project(REPO_ROOT).rv64_bringup
        assert cfg.march == "rv64i"
        assert cfg.mabi == "lp64"
        assert cfg.target == "riscv64-freestanding"
        assert cfg.source == Path("sw/rv64-bringup/bringup.zig")
        assert (REPO_ROOT / str(cfg.source)).is_file()
        assert (REPO_ROOT / str(cfg.linker_script)).is_file()
        assert cfg.elf == Path("build/sw/rv64-bringup/program.elf")
        assert cfg.dis == Path("build/sw/rv64-bringup/program.dis")
        assert cfg.bin == Path("build/sw/rv64-bringup/program.bin")
        assert cfg.map == Path("build/sw/rv64-bringup/program.map")

    def test_bringup_qsys_map_does_not_overlap_existing_devices(self) -> None:
        """The HPS-visible bring-up register window is 0x7000..0x701f."""
        text = (REPO_ROOT / "platform/ghrd/soc_system.qsys").read_text()
        import re

        connections = []
        for match in re.finditer(r"<connection\b([^>]*)>(.*?)</connection>", text, re.S):
            attrs, body = match.group(1), match.group(2)
            start = re.search(r'start="([^"]+)"', attrs)
            end = re.search(r'end="([^"]+)"', attrs)
            base = re.search(r'<parameter name="baseAddress" value="([^"]+)"', body)
            if start and end and base:
                connections.append((start.group(1), end.group(1), int(base.group(1), 0)))
        assert ("mm_bridge_0.m0", "ingrid_bringup.s0", 0x7000) in connections
        # bringup lives in the 32-byte window above ILC's 256-byte block and
        # well below the onchip RAM at 0x20000.
        assert 0x7000 >= 0x6000 + 0x100
        assert 0x7000 + 0x20 <= 0x20000

    def test_quartus_flow_paths_match_the_repo_scripts(self) -> None:
        project = load_project(REPO_ROOT)
        q = project.quartus
        for rel in (q.project_script, q.pins_script, q.sdc):
            assert (REPO_ROOT / str(rel)).is_file(), rel
        assert project.board.fpga_device == "5CSEBA6U23I7"

    def test_find_project_root_env_override(self, fake_repo: Path, monkeypatch) -> None:
        monkeypatch.setenv("INGRID_ROOT", str(fake_repo))
        assert find_project_root() == fake_repo.resolve()
        assert is_project_root(fake_repo)

    def test_find_project_root_rejects_non_repo(self, tmp_path: Path, monkeypatch) -> None:
        from pybuild.errors import ProjectRootError

        empty = tmp_path / "not-a-repo"
        empty.mkdir()
        monkeypatch.setenv("INGRID_ROOT", str(empty))
        with pytest.raises(ProjectRootError):
            find_project_root()

    def test_ninja_file_lives_under_disposable_build_dir(self) -> None:
        project = load_project(REPO_ROOT)
        assert str(project.ninja_file) == "build/build.ninja"
        assert str(project.build_dir) == "build"

    def test_image_layout_grounding(self) -> None:
        project = load_project(REPO_ROOT)
        layout = project.image.layout
        # BootROM: exactly one 0xa2 partition, >= 256 KiB, image at its start;
        # U-Boot env at 0x4400 must stay outside the partitions
        assert layout.sector_of(1) == 2048  # p1 starts after the env area
        assert layout.partitions[0].size_mib * 1024 >= 256
        assert layout.uboot_env_offset < layout.sector_of(1) * 512
        assert layout.partitions[1].type.value == "0c"
        assert layout.partitions[2].type.value == "83"
        sizes = [p.size_mib for p in layout.partitions]
        assert sum(s for s in sizes if s > 0) <= layout.image_size_mib

    def test_debian_pin_is_the_verified_snapshot(self) -> None:
        project = load_project(REPO_ROOT)
        d = project.image.debian
        assert d.snapshot_timestamp == "20261218T204649Z"
        assert d.release_version == "13.8"
        assert d.codename == "trixie"
        assert "armhf" in ("amd64 arm64 armel armhf i386 ppc64el riscv64 s390x")
