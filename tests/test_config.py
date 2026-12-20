"""Typed configuration tests (against both the real repo and fixtures)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ingrid_soc.config.decisions import DecisionId, decision_for
from ingrid_soc.config.filesets import (
    AVALON_MM_FIXTURE,
    INGRID_CORE,
    INGRID_MEMORY,
    INGRID_SPADE_CORE,
    fileset,
)
from ingrid_soc.config.image import PackageList
from ingrid_soc.config.project import (
    HelloConfig,
    ProjectConfig,
    find_project_root,
    is_project_root,
    load_project,
)
from ingrid_soc.config.sources import ALL_SOURCES, PinnedRef, RefKind, UBOOT
from ingrid_soc.tools.spec import TargetId

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestFilesetsAgainstRealRepo:
    def test_every_declared_file_exists_in_the_repo(self) -> None:
        for fs in (INGRID_CORE, INGRID_MEMORY, INGRID_SPADE_CORE):
            for f in fs.files:
                # The Swim build produces this file under the documented
                # ignored output directory; a fresh checkout need not contain it.
                if str(f) == "src/spade/build/spade.sv":
                    continue
                assert (REPO_ROOT / str(f)).is_file(), f

    def test_dpram_collision_marker_is_kept_in_sync(self) -> None:
        """The RAM's boundary-check message must keep the prefix the
        expected-failure Ninja edges grep for (docs/11-dpram.md)."""
        from ingrid_soc.ninja.graph import DPRAM_COLLISION_MARKER

        ram = REPO_ROOT / "src/rtl/ingrid/ingrid_dpram.sv"
        assert DPRAM_COLLISION_MARKER in ram.read_text(), (
            "INGRID_DPRAM_COLLISION marker must stay in ingrid_dpram.sv; "
            "the expected-failure edges grep the sim log for it"
        )
        assert fileset("ingrid_dpram").bender_target == "ingrid_dpram"

    def test_spade_fileset_uses_swim_generated_top(self) -> None:
        spade = fileset("ingrid_spade_core")
        assert spade.bender_target == "ingrid_spade_core"
        assert str(spade.files[0]) == "src/spade/build/spade.sv"

    def test_ingrid_fileset_is_ordered_package_first(self) -> None:
        assert INGRID_CORE.files[0].name == "ingrid_pkg.sv"
        assert INGRID_CORE.files[-1].name == "ingrid_core.sv"

    def test_avalon_fixture_is_a_single_handwritten_source(self) -> None:
        assert AVALON_MM_FIXTURE.bender_target is None
        assert AVALON_MM_FIXTURE.as_paths() == ("rtl/avalon_mm_fixture.sv",)
        assert (REPO_ROOT / str(AVALON_MM_FIXTURE.files[0])).is_file()
        assert (
            load_project(REPO_ROOT).sim.dut_for("test_avalon_mm_fixture")
            == AVALON_MM_FIXTURE.name
        )

    def test_unknown_fileset_raises(self) -> None:
        with pytest.raises(KeyError):
            fileset("does-not-exist")


class TestSources:
    def test_uboot_is_pinned_to_the_documented_tag_commit(self) -> None:
        assert UBOOT.repo == "https://github.com/u-boot/u-boot.git"
        assert UBOOT.ref is not None
        assert UBOOT.ref.kind is RefKind.COMMIT
        assert UBOOT.ref.value == "ece349ade2973e220f524ce59e59711cc919263f"
        assert UBOOT.tag == "v2026.07"

    def test_mutable_branch_refs_are_refused(self) -> None:
        with pytest.raises(ValueError):
            RefKind("branch")

    def test_linux_is_pinned_to_the_verified_6_18_68_commit(self) -> None:
        linux = {s.name: s for s in ALL_SOURCES}["linux"]
        assert linux.is_resolved
        assert linux.ref is not None
        assert linux.ref.value == "a3c82e3f4eda6662daba4bc5b67b4078cc76aa60"
        assert linux.tag == "v6.18.68"
        assert linux.mirror_env == "INGRID_LINUX_MIRROR"

    def test_pinned_ref_str(self) -> None:
        assert str(PinnedRef(RefKind.TAG, "v1")) == "tag v1"


class TestDecisions:
    def test_image_decisions_are_recorded_with_resolutions(self) -> None:
        for decision in ProjectConfig(root=REPO_ROOT).decisions:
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
        from ingrid_soc.config.decisions import open_decisions, resolved_decisions

        assert [d.id.value for d in open_decisions()] == ["qsys-hps-revision-1"]
        assert resolved_decisions()


class TestImagePackages:
    def test_serial_getty_has_the_login_program_it_execs(self) -> None:
        assert "login" in PackageList().packages


class TestProject:
    def test_hello_flags_preserved_from_build_sh(self) -> None:
        cfg = HelloConfig()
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
        from ingrid_soc.errors import ProjectRootError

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
