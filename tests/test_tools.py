"""Tool resolution and version-probe tests (fully fake environment)."""

from __future__ import annotations

from pathlib import Path

import pytest

from pybuild.config.toml import load_tool_overrides
from pybuild.errors import ToolConfigError
from pybuild.tools.resolve import ToolInventory, ToolOrigin
from pybuild.tools.spec import TargetId, ToolId


class TestResolutionOrder:
    def test_path_lookup(self, inventory_factory, tool_env) -> None:
        inv = inventory_factory(tool_env)
        r = inv.resolve(ToolId.VERILATOR)
        assert r.found and r.origin is ToolOrigin.PATH

    def test_env_override_beats_path(self, inventory_factory, tool_env, fake_bin) -> None:
        env = dict(tool_env)
        env["INGRID_TOOL_VERILATOR"] = str(fake_bin / "verilator")
        inv = inventory_factory(env)
        assert inv.resolve(ToolId.VERILATOR).origin is ToolOrigin.ENV

    def test_cli_override_beats_env(self, inventory_factory, tool_env, fake_bin, tmp_path) -> None:
        custom = tmp_path / "custom-verilator"
        custom.write_text("#!/bin/sh\necho 'Verilator custom'\n")
        custom.chmod(0o755)
        env = dict(tool_env)
        env["INGRID_TOOL_VERILATOR"] = str(fake_bin / "verilator")
        inv = inventory_factory(env, cli={ToolId.VERILATOR: custom})
        r = inv.resolve(ToolId.VERILATOR)
        assert r.origin is ToolOrigin.CLI
        assert r.path == custom

    def test_root_env_quartus(self, inventory_factory, tool_env, tmp_path) -> None:
        fake_root = tmp_path / "qroot"
        sh = fake_root / "bin" / "quartus_sh"
        sh.parent.mkdir(parents=True)
        sh.write_text("#!/bin/sh\necho 'Version 25.1std'\n")
        sh.chmod(0o755)
        env = dict(tool_env)
        env["QUARTUS_ROOTDIR"] = str(fake_root)
        inv = inventory_factory(env)
        assert inv.resolve(ToolId.QUARTUS_SH).origin is ToolOrigin.ROOT_ENV

    def test_repo_local_toolchain_wins_for_riscv_gcc(self, inventory_factory, tool_env, fake_repo) -> None:
        inv = inventory_factory(tool_env)
        r = inv.resolve(ToolId.RISCV_NONE_ELF_GCC)
        assert r.origin is ToolOrigin.REPO
        assert "toolchain/riscv-none-elf-gcc-15.2.0-1" in str(r.path)

    def test_home_vendor_default_quartus(self, inventory_factory, tool_env, fake_home) -> None:
        inv = inventory_factory(tool_env)
        r = inv.resolve(ToolId.QUARTUS_SH)
        assert r.origin is ToolOrigin.HOME
        assert "altera_lite/25.1std" in str(r.path)

    def test_home_version_newest_wins(self, inventory_factory, tool_env, fake_home) -> None:
        old = fake_home / "altera_lite" / "20.1" / "quartus" / "bin" / "quartus_sh"
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text("#!/bin/sh\necho 'Version 20.1'\n")
        old.chmod(0o755)
        inv = inventory_factory(tool_env)
        assert "25.1std" in str(inv.resolve(ToolId.QUARTUS_SH).path)

    def test_vsim_via_questa_home(self, inventory_factory, tool_env) -> None:
        r = inventory_factory(tool_env).resolve(ToolId.VSIM)
        assert r.found and "questa_fse" in str(r.path)

    def test_cxx_prefers_gxx_and_falls_back_to_clangxx(
        self, inventory_factory, tool_env, fake_bin
    ) -> None:
        inv = inventory_factory(tool_env)
        r = inv.resolve(ToolId.CXX)
        assert r.found and r.origin is ToolOrigin.PATH and r.path == fake_bin / "g++"

        (fake_bin / "g++").unlink()
        clangxx = fake_bin / "clang++"
        clangxx.write_text("#!/bin/sh\necho 'clang version 23.1.6'\n")
        clangxx.chmod(0o755)
        inv2 = inventory_factory(tool_env)
        r2 = inv2.resolve(ToolId.CXX)
        assert r2.found and r2.origin is ToolOrigin.PATH and r2.path == clangxx
        assert inv2.version(ToolId.CXX).version == "clang version 23.1.6"

    def test_cxx_env_override_selects_clangxx(
        self, inventory_factory, tool_env, fake_bin
    ) -> None:
        clangxx = fake_bin / "clang++"
        clangxx.write_text("#!/bin/sh\necho 'clang version 23.1.6'\n")
        clangxx.chmod(0o755)
        env = dict(tool_env)
        env["INGRID_TOOL_CXX"] = str(clangxx)
        r = inventory_factory(env).resolve(ToolId.CXX)
        assert r.found and r.origin is ToolOrigin.ENV and r.path == clangxx

    def test_conan_repo_local_beats_venv_and_path(
        self, inventory_factory, tool_env, fake_repo
    ) -> None:
        venv_conan = fake_repo / ".venv" / "bin" / "conan"
        venv_conan.parent.mkdir(parents=True, exist_ok=True)
        venv_conan.write_text("#!/bin/sh\necho 'Conan version 2.35.0'\n")
        venv_conan.chmod(0o755)
        inv = inventory_factory(tool_env)
        r = inv.resolve(ToolId.CONAN)
        assert r.found and r.origin is ToolOrigin.REPO and r.path == venv_conan

        repo_conan = fake_repo / "build" / "tools" / "conan" / "bin" / "conan"
        repo_conan.parent.mkdir(parents=True, exist_ok=True)
        repo_conan.write_text("#!/bin/sh\necho 'Conan version 2.36.0'\n")
        repo_conan.chmod(0o755)
        inv2 = inventory_factory(tool_env)
        r2 = inv2.resolve(ToolId.CONAN)
        assert r2.found and r2.origin is ToolOrigin.REPO and r2.path == repo_conan

    def test_spike_is_an_optional_hps_tool_resolved_from_the_pinned_drop(
        self, inventory_factory, tool_env, fake_repo
    ) -> None:
        from pybuild.tools.spec import RequirementKind

        inv = inventory_factory(tool_env)
        spike = inv.resolve(ToolId.SPIKE)
        assert spike.found
        assert spike.origin is ToolOrigin.REPO
        assert "toolchain/spike-" in str(spike.path)
        assert inv.requirement(ToolId.SPIKE, TargetId.HPS) is RequirementKind.OPTIONAL
        assert inv.requirement(ToolId.SPIKE, TargetId.SOC) is None
        # Absent Spike never makes the HPS target fail.
        assert not [t for t, _ in inv.missing_required(TargetId.HPS) if t.id is ToolId.SPIKE]

    def test_spike_missing_is_reported_with_install_remedy(
        self, inventory_factory, tool_env, fake_repo
    ) -> None:
        import shutil

        shutil.rmtree(fake_repo / "toolchain" / "spike-7d673bdd2582")
        inv = inventory_factory(tool_env)
        assert not inv.resolve(ToolId.SPIKE).found
        assert "toolchain/install-spike.sh" in inv.resolve(ToolId.SPIKE).spec.missing_hint

    def test_cpp_toolchain_and_optional_cppcheck_requirements(
        self, inventory_factory, tool_env, fake_bin
    ) -> None:
        inv = inventory_factory(tool_env)
        for tid in (
            ToolId.CXX,
            ToolId.CMAKE,
            ToolId.CONAN,
            ToolId.CLANG_TIDY,
            ToolId.CLANG_FORMAT,
        ):
            assert inv.resolve(tid).found, tid
            assert inv.requirement(tid, TargetId.HPS).value == "optional"
        assert not inv.resolve(ToolId.CPPCHECK).found
        assert inv.requirement(ToolId.CPPCHECK, TargetId.HPS).value == "optional"
        assert inv.missing_required(TargetId.HPS) == []

        cppcheck = fake_bin / "cppcheck"
        cppcheck.write_text("#!/bin/sh\necho 'Cppcheck 2.18'\n")
        cppcheck.chmod(0o755)
        inv2 = inventory_factory(tool_env)
        assert inv2.resolve(ToolId.CPPCHECK).found
        assert inv2.version(ToolId.CPPCHECK).version == "Cppcheck 2.18"


class TestMkimagePolicy:
    def test_never_resolved_from_soc_eds_tree(self, inventory_factory, tool_env, fake_home) -> None:
        """The SoC EDS host_tools dir contains a (fake) mkimage on PATH;
        the resolver must refuse it by policy."""
        env = dict(tool_env)
        env["PATH"] = str(fake_home / "intelFPGA" / "20.1" / "embedded" / "host_tools" / "altera")
        inv = inventory_factory(env)
        r = inv.resolve(ToolId.MKIMAGE)
        assert not r.found, "must not pick mkimage out of the EDS install tree"
        note = inv.policy_note(ToolId.MKIMAGE)
        assert note is not None and "policy" in note

    def test_resolved_from_path_when_container_missing(self, inventory_factory, tool_env, fake_bin) -> None:
        inv = inventory_factory(tool_env)
        r = inv.resolve(ToolId.MKIMAGE)
        assert r.found and r.origin is ToolOrigin.PATH  # host fallback (no container)

    def test_resolved_from_uboot_build_output(self, inventory_factory, tool_env, fake_repo) -> None:
        out = fake_repo / "build/src/u-boot/tools/mkimage"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("#!/bin/sh\necho 'mkimage version 2026.07'\n")
        out.chmod(0o755)
        env = dict(tool_env)
        env["PATH"] = ""  # force repo-glob discovery
        inv = inventory_factory(env)
        r = inv.resolve(ToolId.MKIMAGE)
        assert r.found and r.origin is ToolOrigin.REPO


def _fake_tool(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho 'mkimage version 2026.07'\n")
    path.chmod(0o755)


class TestVersionProbes:
    def test_probe_returns_version_line(self, inventory_factory, tool_env) -> None:
        v = inventory_factory(tool_env).version(ToolId.VERILATOR)
        assert v.version == "Verilator 5.054 2026-11-01"

    def test_quartus_siblings_share_the_quartus_sh_probe(self, inventory_factory, tool_env) -> None:
        inv = inventory_factory(tool_env)
        assert "25.1std" in (inv.version(ToolId.QUARTUS_CPF).version or "")

    def test_qsys_tools_are_never_probed(self, inventory_factory, tool_env) -> None:
        v = inventory_factory(tool_env).version(ToolId.QSYS_SCRIPT)
        assert v.version is None

    def test_soc_eds_version_from_file(self, inventory_factory, tool_env) -> None:
        v = inventory_factory(tool_env).version(ToolId.SOC_EDS)
        assert v.version == "Version: 20.1, Build: 711"

    def test_python_version_came_from_sys(self, inventory_factory, tool_env) -> None:
        import sys

        v = inventory_factory(tool_env).version(ToolId.PYTHON)
        assert v.version == sys.version.split()[0]


class TestRequirements:
    def test_required_vs_optional_split(self, inventory_factory, tool_env) -> None:
        inv = inventory_factory(tool_env)
        vsim = inv.resolve(ToolId.VSIM)
        assert vsim.found
        assert inv.requirement(ToolId.VSIM, TargetId.SOC).value == "optional"
        assert inv.requirement(ToolId.VERILATOR, TargetId.SOC).value == "required"
        assert inv.requirement(ToolId.ZIG, TargetId.FIRMWARE).value == "required"
        assert inv.requirement(ToolId.ZIG, TargetId.SOC).value == "required"
        assert inv.requirement(ToolId.RISCV_NONE_ELF_GCC, TargetId.FIRMWARE) is None
        # Arm DS / bare-metal cross compilers stay optional everywhere;
        # the arm-linux-gnueabihf GCC is the REQUIRED container toolchain.
        for tool in (ToolId.ARMCLANG, ToolId.ARM_NONE_EABI_GCC):
            for target in TargetId:
                kind = inv.requirement(tool, target)
                assert kind is None or kind.value == "optional"
        for target in (TargetId.LINUX, TargetId.SD_IMAGE):
            assert inv.requirement(ToolId.ARM_LINUX_GNUEABIHF_GCC, target).value == "required"
            assert inv.requirement(ToolId.ARM_LINUX_GNUEABIHF_GCC, TargetId.SOC) is None
        assert inv.requirement(ToolId.CARGO, TargetId.HPS).value == "required"
        assert inv.requirement(ToolId.CARGO, TargetId.FIRMWARE) is None
        assert inv.resolve(ToolId.CARGO).found

    def test_missing_required_for_target(self, inventory_factory, tool_env, fake_bin) -> None:
        # with no podman, the sd-image flow reports the container-provided
        # toolchain as missing; soc is unaffected.  The armhf binfmt handler
        # is a kernel-wide prerequisite: it counts as present when the host
        # has it registered, missing otherwise.
        inv = inventory_factory(tool_env)
        missing = [t.id for t, _ in inv.missing_required(TargetId.SD_IMAGE)]
        assert ToolId.PODMAN in missing
        assert ToolId.CONTAINER_IMAGE in missing
        assert (ToolId.QEMU_ARM_BINFMT in missing) == (
            not (Path("/proc/sys/fs/binfmt_misc/qemu-arm").is_file())
        )
        assert inv.missing_required(TargetId.SOC) == []


class TestTomlOverrides:
    def test_ingrid_toml_override(self, fake_repo: Path, tool_env, inventory_factory, fake_bin) -> None:
        (fake_repo / "ingrid.toml").write_text(f'[tools]\ndtc = "{fake_bin / "dtc"}"\n')
        ov = load_tool_overrides(fake_repo)
        assert ov[ToolId.DTC] == fake_bin / "dtc"
        inv = inventory_factory(tool_env, file_ov=ov)
        assert inv.resolve(ToolId.DTC).origin is ToolOrigin.CONFIG

    def test_local_toml_wins(self, fake_repo: Path) -> None:
        (fake_repo / "ingrid.toml").write_text('[tools]\ndtc = "/a/dtc"\n')
        (fake_repo / "ingrid.local.toml").write_text('[tools]\ndtc = "/b/dtc"\n')
        ov = load_tool_overrides(fake_repo)
        assert ov[ToolId.DTC] == Path("/b/dtc")

    def test_unknown_tool_id_is_rejected(self, fake_repo: Path) -> None:
        (fake_repo / "ingrid.toml").write_text('[tools]\nflux-capacitor = "/x"\n')
        with pytest.raises(ToolConfigError):
            load_tool_overrides(fake_repo)

    def test_no_override_files_is_empty(self, fake_repo: Path) -> None:
        ov = load_tool_overrides(fake_repo)
        assert ov == {}
