"""Build/simulation performance policy tests (shared builds, caching, staging)."""

from __future__ import annotations

from pathlib import Path

from pybuild.config.project import load_project
from pybuild.ninja import graph as graph_gen
from pybuild.ninja.runner import default_jobs
from pybuild.tools.resolve import ToolInventory

REPO_ROOT = Path(__file__).resolve().parents[1]


def _inv(root: Path, env: dict[str, str]) -> ToolInventory:
    return ToolInventory(root=root, env=dict(env))


class TestVerilatorBuildDedup:
    def test_one_shared_build_edge_per_dut_and_param_set(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        manifest, _ = graph_gen.build_graph(project, _inv(fake_repo, tool_env))
        builds = [e for e in manifest.edges if e.rule == "VERILATOR_BUILD"]
        outputs = [str(e.outputs[0]) for e in builds]
        assert len(outputs) == len(set(outputs))
        assert all("__verilator/" in out for out in outputs)
        assert all(e.pool == graph_gen.POOL_VERILATOR_BUILD for e in builds)

        core_builds = [
            e for e in builds if e.outputs[0].name == "ingrid_spade_core"
        ]
        assert len(core_builds) == 1

        # boot_slice has one default build and one UART_BAUD_DIVISOR=1 build.
        boot_builds = [
            e for e in builds if e.outputs[0].name == "ingrid_boot_slice_sim"
        ]
        assert len(boot_builds) == 2
        assert sum("UART_BAUD_DIVISOR=1" in e.command for e in boot_builds) == 1

        run_edges = [
            e for e in manifest.edges
            if e.rule == "COCOTB_RUN" and "--sim verilator" in e.command
        ]
        # Every Verilator run edge depends on its shared build binary and
        # never rebuilds; the Questa edges keep their combined flow.
        for edge in run_edges:
            assert "--run-only" in edge.command
            assert any("__verilator/" in str(inp) for inp in edge.inputs)

    def test_split_test_cases_emit_parallel_filter_edges(
        self, fake_repo: Path, tool_env
    ) -> None:
        project = load_project(fake_repo)
        manifest, _ = graph_gen.build_graph(project, _inv(fake_repo, tool_env))
        kernel_edges = [
            e for e in manifest.edges
            if e.rule == "COCOTB_RUN"
            and "test_ingrid_kernel_boot" in e.command
            and "--sim verilator" in e.command
        ]
        assert len(kernel_edges) == 2
        names = {
            "kernel_m6_boots_runs_timers_wfi_uart_irq_and_ipc_protocol",
            "kernel_m6_panic_reports_uart_and_bram_on_stack_guard_corruption",
        }
        for edge in kernel_edges:
            assert any(name in edge.command for name in names)
            assert "--test-case" in edge.command
            assert len({str(o) for o in edge.outputs}) == 1
        assert len({str(e.outputs[0]) for e in kernel_edges}) == 2

    def test_default_ninja_jobs_are_bounded(self) -> None:
        assert default_jobs(1) == 1
        assert default_jobs(4) == 2
        assert default_jobs(16) == 6
        assert default_jobs(128) == 6


class TestSpadeCompilerCache:
    def test_cache_key_requires_pinned_commit_and_is_content_addressed(
        self, tmp_path: Path
    ) -> None:
        from pybuild.spade_ops import cache_key, resolve_cache_root

        (tmp_path / "swim.toml").write_text('name = "x"\n')
        (tmp_path / "swim.lock").write_text('[spade]\ncommit = "abc123"\n')
        k1 = cache_key(tmp_path)
        assert k1
        assert cache_key(tmp_path) == k1
        (tmp_path / "swim.toml").write_text('name = "y"\n')
        assert cache_key(tmp_path) != k1
        (tmp_path / "swim.lock").write_text("[spade]\n")
        assert cache_key(tmp_path) is None
        assert resolve_cache_root({"INGRID_SPADE_CACHE_DIR": "off"}) is None
        assert resolve_cache_root({"INGRID_SPADE_CACHE_DIR": str(tmp_path)}) == tmp_path
        assert resolve_cache_root({"INGRID_SPADE_NO_CACHE": "1"}) is None
        assert resolve_cache_root({"XDG_CACHE_HOME": str(tmp_path)}).parts[-2:] == (
            "ingrid",
            "spade-compiler",
        )

    def test_restore_and_populate_round_trip(self, tmp_path: Path) -> None:
        from pybuild.spade_ops import populate_cache, restore_cached_compiler

        root = tmp_path / "repo"
        cache = tmp_path / "cache"
        root.mkdir()
        commit = "0123456789abcdef" * 2
        bin_src = tmp_path / "built"
        bin_src.write_text("#!/bin/sh\nexit 0\n")
        (root / "build").mkdir()
        (root / "build" / "spadec").write_text("#!/bin/sh\nexit 0\n")
        (root / "build" / "compiler_hash").write_text(commit)
        populate_cache(root, cache, commit)
        assert (cache / "spadec").is_file()
        assert (cache / "commit").read_text().strip() == commit

        other = tmp_path / "other"
        other.mkdir()
        assert restore_cached_compiler(other, cache, commit)
        assert (other / "build" / "spadec").is_file()
        assert (other / "build" / "compiler_hash").read_text().strip() == commit
        assert not restore_cached_compiler(other, cache, "different")


class TestQsysContentStaging:
    def test_unchanged_content_preserves_mtimes_and_digest(
        self, tmp_path: Path
    ) -> None:
        from pybuild.qsys_ops import stage_qsys_tree

        root = tmp_path
        qsys_src = tmp_path / "platform" / "soc_system.qsys"
        qsys_src.parent.mkdir(parents=True)
        qsys_src.write_text(
            (REPO_ROOT / "platform/ghrd/soc_system.qsys").read_text()
        )
        copy_src = tmp_path / "platform" / "foo_hw.tcl"
        copy_src.write_text("package require -exact qsys 13.0\n")
        platform_json = tmp_path / "platform.json"
        platform_json.write_text('{"core_pll_mhz": "50.0"}\n')
        qsys_dest = tmp_path / "build" / "soc_system.qsys"
        copy_dest = tmp_path / "build" / "foo_hw.tcl"
        digest = tmp_path / "build" / ".qsys-inputs.sha256"

        kwargs = dict(
            root=root,
            qsys_src=qsys_src,
            qsys_dest=qsys_dest,
            platform_json=platform_json,
            copies=[(copy_src, copy_dest)],
            digest_stamp=digest,
        )
        assert stage_qsys_tree(**kwargs) is True
        qsys_mtime = qsys_dest.stat().st_mtime_ns
        copy_mtime = copy_dest.stat().st_mtime_ns
        digest_mtime = digest.stat().st_mtime_ns
        # mtime churn (git checkout/rebase) with identical content is a no-op.
        assert stage_qsys_tree(**kwargs) is False
        assert qsys_dest.stat().st_mtime_ns == qsys_mtime
        assert copy_dest.stat().st_mtime_ns == copy_mtime
        assert digest.stat().st_mtime_ns == digest_mtime

        # Any real content edit changes the digest and restages.
        copy_src.write_text("package require -exact qsys 13.0\n# changed\n")
        assert stage_qsys_tree(**kwargs) is True
        assert copy_dest.read_text().endswith("# changed\n")

        platform_json.write_text('{"core_pll_mhz": "50.0", "note": 1}\n')
        assert stage_qsys_tree(**kwargs) is True
