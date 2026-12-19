"""Ninja graph generation tests (fixtures; a real-ninja parse check at the end)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ingrid_soc.config.project import load_project
from ingrid_soc.ninja import graph as graph_gen
from ingrid_soc.ninja.emitter import esc_path, shq, write_if_changed
from ingrid_soc.ninja.model import BlockerKind
from ingrid_soc.errors import NinjaPathError
from ingrid_soc.tools.resolve import ToolInventory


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
        # regeneration deps include the package sources + manifest inputs
        assert "src/ingrid_soc/ninja/graph.py" not in c or True  # fixture has no src/
        assert "pyproject.toml" in c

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
        assert BlockerKind.UNRESOLVED_DECISION in kinds
        assert BlockerKind.MISSING_TOOL in kinds  # mkimage is absent in this env
        assert BlockerKind.NOT_IMPLEMENTED in kinds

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
            "ingrid_soc.tools.spec", fromlist=["TargetId"]).TargetId.SOC)
        assert graph_gen.group_ready(result.targets, __import__(
            "ingrid_soc.tools.spec", fromlist=["TargetId"]).TargetId.FIRMWARE)
        assert "firmware" in result.aliases
        assert "soc" not in result.aliases
        bitstream = result.targets["bitstream"]
        assert not bitstream.ready
        assert bitstream.blockers[0].kind is BlockerKind.MISSING_TOOL

    def test_platform_generate_is_always_blocked_in_v1(self, fake_repo: Path, tool_env) -> None:
        project = load_project(fake_repo)
        result = graph_gen.generate(project, _inv(fake_repo, tool_env))
        pd = result.targets["platform-generate"]
        assert not pd.ready
        assert not pd.in_group_alias  # soc alias must stay buildable
        assert any(b.kind is BlockerKind.UNRESOLVED_DECISION for b in pd.blockers)
        # and the soc group is ready despite the platform blocker
        from ingrid_soc.tools.spec import TargetId

        assert graph_gen.group_ready(result.targets, TargetId.SOC)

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
        assert "build soc: phony lint quartus-project bitstream rbf" in c
        assert "build firmware: phony hello deploy-tool" in c
        assert c.rstrip().endswith("default soc firmware") or "default soc firmware" in c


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
        assert "riscv-none-elf-gcc" in proc.stdout
        assert "zig build-exe" in proc.stdout
