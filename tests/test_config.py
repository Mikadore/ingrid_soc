"""Typed configuration tests (against both the real repo and fixtures)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ingrid_soc.config.decisions import DecisionId, decision_for
from ingrid_soc.config.filesets import INGRID_CORE, INGRID_MEMORY, fileset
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
        for fs in (INGRID_CORE, INGRID_MEMORY):
            for f in fs.files:
                assert (REPO_ROOT / str(f)).is_file(), f

    def test_ingrid_fileset_is_ordered_package_first(self) -> None:
        assert INGRID_CORE.files[0].name == "ingrid_pkg.sv"
        assert INGRID_CORE.files[-1].name == "ingrid_core.sv"

    def test_unknown_fileset_raises(self) -> None:
        with pytest.raises(KeyError):
            fileset("does-not-exist")


class TestSources:
    def test_uboot_is_pinned_to_the_documented_tag(self) -> None:
        assert UBOOT.repo == "https://github.com/u-boot/u-boot.git"
        assert UBOOT.ref is not None
        assert UBOOT.ref.kind is RefKind.TAG
        assert UBOOT.ref.value == "v2026.07"

    def test_mutable_branch_refs_are_refused(self) -> None:
        with pytest.raises(ValueError):
            RefKind("branch")

    def test_linux_source_is_explicitly_unresolved(self) -> None:
        linux = {s.name: s for s in ALL_SOURCES}["linux"]
        assert not linux.is_resolved
        assert "decision" in (linux.unresolved_reason or "")

    def test_pinned_ref_str(self) -> None:
        assert str(PinnedRef(RefKind.TAG, "v1")) == "tag v1"


class TestDecisions:
    def test_every_decision_blocks_at_least_one_target(self) -> None:
        for decision in ProjectConfig(root=REPO_ROOT).decisions:
            assert decision.blocks, decision.id
            assert decision.recommendation
            assert decision.docs

    def test_decision_lookup(self) -> None:
        d = decision_for(DecisionId.QSYS_HPS_REVISION)
        assert TargetId.SOC in d.blocks

    def test_linux_and_sd_image_are_blocked_by_kernel_decision(self) -> None:
        d = decision_for(DecisionId.LINUX_KERNEL_SOURCE)
        assert set(d.blocks) == {TargetId.LINUX, TargetId.SD_IMAGE}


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
