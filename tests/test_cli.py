"""CLI behavior tests (CliRunner; fully fake environment)."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pybuild.cli import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def _scrub_host_tool_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep CLI tests hermetic when host INGRID_TOOL_* env vars are exported."""
    for key in list(os.environ):
        if key.startswith("INGRID_TOOL_"):
            monkeypatch.delenv(key, raising=False)


def _invoke(env: dict[str, str], *args: str):
    return runner.invoke(app, list(args), env=dict(env))


class TestHelpAndVersion:
    def test_help_lists_all_commands(self, tool_env) -> None:
        result = _invoke(tool_env, "--help")
        assert result.exit_code == 0
        for cmd in ("doctor", "graph", "build", "lint", "test", "sources", "deploy", "test-hardware"):
            assert cmd in result.output

    def test_version(self, tool_env) -> None:
        result = _invoke(tool_env, "--version")
        assert result.exit_code == 0
        assert "ingrid" in result.output


class TestDoctor:
    def test_all_required_present_exits_zero(
        self, fake_repo: Path, podman_full_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pybuild.tools.resolve import ResolvedTool, ToolInventory, ToolOrigin

        monkeypatch.setattr(
            ToolInventory,
            "_resolve_binfmt",
            lambda _self, spec: ResolvedTool(
                spec,
                Path("/usr/bin/qemu-arm-static"),
                ToolOrigin.BINFMT,
                detail="fake binfmt handler",
            ),
        )
        env = dict(podman_full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "doctor")
        assert result.exit_code == 0, result.output
        assert "required dependencies" in result.output

    def test_missing_required_tool_exits_one(
        self, fake_repo: Path, tool_env
    ) -> None:
        # hermetic env: no podman anywhere -> the sd-image target has a
        # missing required tool (doctor exits 1 for that target)
        env = dict(tool_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "doctor", "--target", "sd-image")
        assert result.exit_code == 1
        assert "podman" in result.output

    def test_optional_missing_is_not_fatal(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        # arm cross compilers are absent but optional: firmware/soc stay green
        result = _invoke(env, "doctor", "--target", "firmware", "--target", "soc")
        assert result.exit_code == 0
        assert "missing" in result.output  # reported as optional-missing rows

    def test_doctor_reports_open_decisions(self, fake_repo: Path, podman_full_env) -> None:
        env = dict(podman_full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "doctor", "--target", "soc")
        assert "OPEN DECISION" in result.output
        assert "QSys" in result.output or "HPS" in result.output

    def test_doctor_reports_resolved_decisions(self, fake_repo: Path, podman_full_env) -> None:
        env = dict(podman_full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "doctor")
        assert "RESOLVED" in result.output
        assert "6.18.68" in result.output

    def test_tool_override_option(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        fake = Path(env["PATH"].split(":")[0]) / "verilator"
        result = _invoke(env, "doctor", "--target", "soc", "--tool", f"verilator={fake}")
        assert result.exit_code == 0
        assert "cli:" in result.output

    def test_doctor_hps_shows_cpp_tools_and_optional_cppcheck(
        self, fake_repo: Path, tool_env
    ) -> None:
        env = dict(tool_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "doctor", "--target", "hps")
        assert result.exit_code == 0, result.output
        normalized = " ".join(result.output.split())
        for label in ("host C++20", "CMake", "Conan 2", "clang-tidy", "clang-format", "cppcheck"):
            assert label in normalized

    def test_bad_tool_override_name(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "doctor", "--tool", "no-such-tool=/bin/x")
        assert result.exit_code == 1
        assert "unknown tool" in result.output.lower()


class TestGraph:
    def test_graph_writes_manifest(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "graph", "all")
        assert result.exit_code == 0, result.output
        assert (fake_repo / "build" / "build.ninja").is_file()
        assert "hello" in result.output
        assert "blocked" in result.output

    def test_graph_is_idempotent(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        _invoke(env, "graph", "all")
        result = _invoke(env, "graph", "all")
        assert "unchanged" in result.output

    def test_graph_list_is_plain(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "graph", "--list")
        assert result.exit_code == 0
        assert "hello\tready\t" in result.output
        assert "sd-image\tblocked\t" in result.output

    def test_graph_no_generate_does_not_write(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "graph", "all", "--no-generate")
        assert result.exit_code == 0
        assert not (fake_repo / "build" / "build.ninja").exists()


class TestBuild:
    def test_build_blocked_target_reports_and_exits_one(self, fake_repo: Path, tool_env) -> None:
        env = dict(tool_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "build", "sd-image")
        assert result.exit_code == 1
        assert "missing-tool" in result.output
        assert "podman" in result.output
        assert "missing-input" in result.output
        assert "credentials" in result.output
        assert "Nothing was built and nothing was downloaded" in result.output

    def test_build_linux_blocked_by_unfetched_sources(
        self, fake_repo: Path, tool_env
    ) -> None:
        env = dict(tool_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "build", "linux")
        assert result.exit_code == 1
        assert "source-not-fetched" in result.output
        assert "ingrid sources fetch uboot" in result.output
        assert "ingrid sources fetch linux" in result.output

    def test_build_firmware_dry_run(self, fake_repo: Path, full_env) -> None:
        """A dry run goes through ninja -n: exit 0 and nothing is built."""
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "build", "firmware", "--dry-run")
        assert result.exit_code == 0, result.output
        assert (fake_repo / "build" / "build.ninja").is_file()
        assert not (fake_repo / "sw" / "hello" / "build").exists()

    def test_build_hps_sim_dry_run(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "build", "hps-sim", "--dry-run")
        assert result.exit_code == 0, result.output
        assert (fake_repo / "build" / "build.ninja").is_file()
        assert not (fake_repo / "build" / "sim" / "verilator-hps").exists()

    def test_build_hps_sim_cosim_dry_run(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "build", "hps-sim-cosim", "--dry-run")
        assert result.exit_code == 0, result.output
        ninja = (fake_repo / "build" / "build.ninja").read_text()
        assert "--cosim" in ninja
        assert "--spike-prefix toolchain/spike-7d673bdd2582" in ninja
        assert "build/sim/verilator-hps-cosim/ingrid_fabric_sim" in ninja
        assert not (fake_repo / "build" / "sim" / "verilator-hps-cosim").exists()

    def test_build_hps_sim_cosim_blocked_without_spike(
        self, fake_repo: Path, tmp_path, fake_bin
    ) -> None:
        import shutil

        shutil.rmtree(fake_repo / "toolchain" / "spike-7d673bdd2582")
        env = {
            "PATH": str(fake_bin),
            "HOME": str(tmp_path),
            "INGRID_ROOT": str(fake_repo),
        }
        result = _invoke(env, "build", "hps-sim-cosim")
        assert result.exit_code == 1
        assert "BLOCKED" in result.output
        assert "spike" in result.output.lower()
        assert "install-spike.sh" in result.output
        # The baseline target is untouched by the missing addon.
        base = _invoke(env, "build", "hps-sim", "--dry-run")
        assert base.exit_code == 0, base.output

    def test_build_hps_sim_blocked_without_verilator(
        self, fake_repo: Path, tmp_path, fake_bin
    ) -> None:
        (fake_bin / "verilator").unlink()
        env = {
            "PATH": str(fake_bin),
            "HOME": str(tmp_path),
            "INGRID_ROOT": str(fake_repo),
        }
        result = _invoke(env, "build", "hps-sim")
        assert result.exit_code == 1
        assert "verilator" in result.output.lower()
        assert "missing-tool" in result.output

    def test_graph_hps_lists_hps_sim_target(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "graph", "hps")
        assert result.exit_code == 0, result.output
        assert "hps-sim" in result.output
        assert "hps-sim-cosim" in result.output
        assert "lint-cpp" in result.output


class TestLint:
    @pytest.mark.parametrize(
        ("args", "expected_targets"),
        [
            ((), ["lint"]),
            (("rtl",), ["lint"]),
            (("cpp",), ["lint-cpp"]),
            (("all",), ["lint", "lint-cpp"]),
        ],
    )
    def test_lint_routes_scopes_to_expected_ninja_aliases(
        self,
        fake_repo: Path,
        full_env,
        monkeypatch: pytest.MonkeyPatch,
        args: tuple[str, ...],
        expected_targets: list[str],
    ) -> None:
        import pybuild.cli as cli_mod

        called: list[tuple[list[str], bool]] = []

        def fake_run_ninja(_root, _manifest, targets, _argv, *, dry_run=False, **_kw):
            called.append((list(targets), dry_run))
            return 0

        monkeypatch.setattr(cli_mod, "run_ninja", fake_run_ninja)
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "lint", *args, "--dry-run")
        assert result.exit_code == 0, result.output
        assert (fake_repo / "build" / "build.ninja").is_file()
        assert not (fake_repo / "build" / "lint").exists()
        assert called == [(expected_targets, True)]

    def test_lint_cpp_blocked_without_clang_tidy(
        self, fake_repo: Path, tmp_path, fake_bin
    ) -> None:
        (fake_bin / "clang-tidy").unlink()
        env = {
            "PATH": str(fake_bin),
            "HOME": str(tmp_path),
            "INGRID_ROOT": str(fake_repo),
        }
        result = _invoke(env, "lint", "cpp")
        assert result.exit_code == 1
        assert "BLOCKED" in result.output
        assert "lint-cpp" in result.output
        assert "clang-tidy" in result.output

    def test_test_lint_cpp_blocked_without_conan(
        self, fake_repo: Path, tmp_path, fake_bin
    ) -> None:
        (fake_bin / "conan").unlink()
        env = {
            "PATH": str(fake_bin),
            "HOME": str(tmp_path),
            "INGRID_ROOT": str(fake_repo),
        }
        result = _invoke(env, "test", "lint-cpp")
        assert result.exit_code == 1
        assert "BLOCKED" in result.output
        assert "Conan 2" in result.output


class TestTest:
    def test_questa_without_license_env_is_blocked(
        self, fake_repo: Path, full_env, monkeypatch
    ) -> None:
        monkeypatch.delenv("SALT_LICENSE_SERVER", raising=False)
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "test", "smoke", "--sim", "questa")
        assert result.exit_code == 1
        assert "SALT_LICENSE_SERVER" in result.output
        assert "BLOCKED" in result.output

    def test_questa_without_vsim_is_blocked(self, fake_repo: Path, fake_bin, tmp_path) -> None:
        env = {
            "PATH": str(fake_bin),  # no altera_lite in HOME: no vsim anywhere
            "HOME": str(tmp_path),
            "INGRID_ROOT": str(fake_repo),
        }
        result = _invoke(env, "test", "smoke", "--sim", "questa")
        assert result.exit_code == 1
        assert "vsim" in result.output

    def test_suite_with_missing_simulator_reports_blocker(
        self, fake_repo: Path, tmp_path, fake_bin
    ) -> None:
        (fake_bin / "verilator").unlink()
        env = {
            "PATH": str(fake_bin),  # only fake tools: no verilator left
            "HOME": str(tmp_path),
            "INGRID_ROOT": str(fake_repo),
        }
        result = _invoke(env, "test", "smoke")
        assert result.exit_code == 1
        assert "verilator" in result.output

    def test_hps_sim_cosim_suite_reports_missing_spike_blocker(
        self, fake_repo: Path, tmp_path, fake_bin
    ) -> None:
        import shutil

        shutil.rmtree(fake_repo / "toolchain" / "spike-7d673bdd2582")
        env = {
            "PATH": str(fake_bin),
            "HOME": str(tmp_path),
            "INGRID_ROOT": str(fake_repo),
        }
        result = _invoke(env, "test", "hps-sim-cosim")
        assert result.exit_code == 1
        assert "BLOCKED" in result.output
        assert "test-hps-sim-cosim" in result.output
        assert "install-spike.sh" in result.output

    def test_hps_sim_suite_reports_missing_zig_blocker(
        self, fake_repo: Path, tmp_path, fake_bin
    ) -> None:
        (fake_repo / "toolchain" / "zig-0.17.1" / "zig").unlink()
        env = {
            "PATH": str(fake_bin),
            "HOME": str(tmp_path),
            "INGRID_ROOT": str(fake_repo),
        }
        result = _invoke(env, "test", "hps-sim")
        assert result.exit_code == 1
        assert "BLOCKED" in result.output
        assert "test-hps-sim" in result.output
        assert "Zig" in result.output


class TestSources:
    def test_list(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "sources", "list")
        assert result.exit_code == 0
        assert "v2026.07" in result.output  # documented tag in the provenance column
        assert "a3c82e3f4eda" in result.output  # linux pin shown as a commit

    def test_status_unfetched(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "sources", "status")
        assert result.exit_code == 0
        assert "not fetched" in result.output
        assert "ingrid sources fetch uboot" in result.output

    def test_fetch_dry_run_never_downloads(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "sources", "fetch", "--dry-run")
        assert result.exit_code == 0
        # both sources are pinned by commit -> full-clone plans (immutable)
        assert "clone https://github.com/u-boot/u-boot.git" in result.output
        assert "kernel.org" in result.output
        assert not (fake_repo / "build/src/u-boot").exists()

    def test_fetch_unknown_source(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "sources", "fetch", "--source", "not-a-source")
        assert result.exit_code == 1

    def test_fetch_from_mirror_creates_worktree_at_pinned_commit(
        self, tmp_path
    ) -> None:
        """Mirror flow: tag fetched into the mirror as ingrid-stable, then a
        detached worktree at the pinned commit; the mirror's branch is kept."""
        import subprocess

        from pybuild.config.sources import PinnedRef, RefKind, SourceCheckout
        from pybuild.sources_ops import MIRROR_REMOTE, fetch_from_mirror

        origin = tmp_path / "linux-origin"
        origin.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
        (origin / "Makefile").write_text("VERSION = 6\nPATCHLEVEL = 18\n")
        subprocess.run(["git", "-C", str(origin), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(origin), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "v6.18 base"],
            check=True,
        )
        subprocess.run(["git", "-C", str(origin), "commit", "-q", "--allow-empty", "-m", "6.18.68"], check=True)
        subprocess.run(["git", "-C", str(origin), "tag", "v6.18.68"], check=True)
        commit = subprocess.run(
            ["git", "-C", str(origin), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()

        mirror = tmp_path / "linux-mirror"
        subprocess.run(["git", "clone", "-q", str(origin), str(mirror)], check=True)
        subprocess.run(["git", "-C", str(mirror), "checkout", "-q", "-b", "master"], check=True)

        src = SourceCheckout(
            name="linux",
            repo=str(origin),
            ref=PinnedRef(RefKind.COMMIT, commit),
            tag="v6.18.68",
            dest=tmp_path / "dest" / "linux",
            description="test",
            mirror_env="INGRID_LINUX_MIRROR",
        )
        dest = tmp_path / "dest" / "linux"
        git = shutil.which("git")
        assert git is not None

        planned = fetch_from_mirror(git, src, mirror, dest, dry_run=True)
        assert planned.ok and "planned" in planned.message
        assert not dest.exists()

        result = fetch_from_mirror(git, src, mirror, dest)
        assert result.ok, result.message
        assert (dest / "Makefile").is_file()
        head = subprocess.run(["git", "-C", str(dest), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        assert head == commit
        remotes = subprocess.run(["git", "-C", str(mirror), "remote"],
                                 capture_output=True, text=True).stdout.split()
        assert MIRROR_REMOTE in remotes
        branch = subprocess.run(
            ["git", "-C", str(mirror), "branch", "--show-current"],
            capture_output=True, text=True).stdout.strip()
        assert branch == "master"  # mirror branch untouched

        again = fetch_from_mirror(git, src, mirror, dest)
        assert again.ok and "current" in again.message

    def test_fetch_unresolved_source(self, tmp_path) -> None:
        from pybuild.config.sources import SourceCheckout
        from pybuild.sources_ops import fetch_checkout

        bogus = SourceCheckout(
            name="linux", repo=None, ref=None,
            dest=tmp_path / "linux", description="test",
        )
        result = fetch_checkout("/usr/bin/git", bogus, tmp_path / "linux")
        assert not result.ok
        assert "unresolved" in result.message

    def test_fetch_local_repo_and_pinned_tag(self, tmp_path) -> None:
        """End-to-end fetch against a local origin: pinned tag, real clone."""
        import subprocess

        from pybuild.config.sources import PinnedRef, RefKind, SourceCheckout
        from pybuild.sources_ops import fetch_checkout

        origin = tmp_path / "uboot-origin"
        origin.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
        (origin / "README").write_text("u-boot fake\n")
        subprocess.run(["git", "-C", str(origin), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(origin), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
            check=True,
        )
        subprocess.run(["git", "-C", str(origin), "tag", "v2026.07"], check=True)

        src = SourceCheckout(
            name="uboot",
            repo=f"file://{origin}",
            ref=PinnedRef(RefKind.TAG, "v2026.07"),
            tag="v2026.07",
            dest=tmp_path / "dest" / "u-boot",
            description="test source",
        )
        dest = tmp_path / "dest" / "u-boot"
        git = shutil.which("git")
        assert git is not None

        # dry run plans without downloading
        planned = fetch_checkout(git, src, dest, dry_run=True)
        assert planned.ok and "planned:" in planned.message
        assert not dest.exists()

        result = fetch_checkout(git, src, dest)
        assert result.ok, result.message
        assert (dest / "README").is_file()
        describe = subprocess.run(
            ["git", "-C", str(dest), "describe", "--tags", "--exact-match", "HEAD"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert describe == "v2026.07"

        # re-fetch is a no-op
        again = fetch_checkout(git, src, dest)
        assert again.ok and "already fetched" in again.message


class TestPlannedCommandsAreHonest:
    def test_deploy_not_implemented(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "deploy")
        assert result.exit_code == 2
        assert "NOT IMPLEMENTED" in result.output
        assert "Nothing was written" in result.output
        assert "ingrid build sd-image" in result.output

    def test_test_hardware_not_implemented(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "test-hardware")
        assert result.exit_code == 2
        assert "NOT IMPLEMENTED" in result.output


class TestRegenerate:
    def test_hidden_regenerate_command_writes_manifest(self, fake_repo: Path, full_env) -> None:
        env = dict(full_env)
        env["INGRID_ROOT"] = str(fake_repo)
        result = _invoke(env, "_regenerate")
        assert result.exit_code == 0, result.output
        assert (fake_repo / "build" / "build.ninja").is_file()
