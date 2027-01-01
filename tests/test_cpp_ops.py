"""Unit tests for pybuild.cpp_ops (Conan 2 + CMake Ninja orchestration)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from pybuild import cpp_ops


class TestCompilerMacroParsing:
    def test_gcc_16_libstdcxx11(self, tmp_path: Path) -> None:
        gxx = tmp_path / "g++"
        gcc = tmp_path / "gcc"
        for p in (gxx, gcc):
            p.write_text("#!/bin/sh\n")
            p.chmod(0o755)
        macros = "\n".join(
            [
                "#define __GNUC__ 16",
                "#define _GLIBCXX_USE_CXX11_ABI 1",
            ]
        )
        info = cpp_ops.parse_compiler_macros(macros, gxx, os_name="Linux")
        assert info.compiler == "gcc"
        assert info.version == "16"
        assert info.libcxx == "libstdc++11"
        assert info.c_compiler == gcc

    def test_clang_23_libstdcxx11_and_libcxx(self, tmp_path: Path) -> None:
        clangxx = tmp_path / "clang++"
        clang = tmp_path / "clang"
        for p in (clangxx, clang):
            p.write_text("#!/bin/sh\n")
            p.chmod(0o755)
        macros_gnu = "\n".join(
            [
                "#define __clang__ 1",
                "#define __clang_major__ 23",
                "#define __GNUC__ 4",
                "#define _GLIBCXX_USE_CXX11_ABI 1",
            ]
        )
        info = cpp_ops.parse_compiler_macros(macros_gnu, clangxx, os_name="Linux")
        assert info.compiler == "clang"
        assert info.version == "23"
        assert info.libcxx == "libstdc++11"
        assert info.c_compiler == clang

        macros_libcxx = "\n".join(
            [
                "#define __clang__ 1",
                "#define __clang_major__ 23",
                "#define _LIBCPP_VERSION 230106",
            ]
        )
        info2 = cpp_ops.parse_compiler_macros(macros_libcxx, clangxx, os_name="Linux")
        assert info2.compiler == "clang"
        assert info2.libcxx == "libc++"

    def test_apple_clang(self, tmp_path: Path) -> None:
        cxx = tmp_path / "clang++"
        macros = "\n".join(
            [
                "#define __clang__ 1",
                "#define __clang_major__ 17",
                "#define __apple_build_version__ 17000000",
            ]
        )
        info = cpp_ops.parse_compiler_macros(macros, cxx, os_name="Macos")
        assert info.compiler == "apple-clang"
        assert info.version == "17"
        assert info.libcxx == "libc++"

    def test_old_abi_and_unknown_compiler(self, tmp_path: Path) -> None:
        cxx = tmp_path / "g++"
        info = cpp_ops.parse_compiler_macros(
            "#define __GNUC__ 14\n#define _GLIBCXX_USE_CXX11_ABI 0\n",
            cxx,
            os_name="Linux",
        )
        assert info.libcxx == "libstdc++"

        with pytest.raises(RuntimeError, match="unsupported C\\+\\+ compiler"):
            cpp_ops.parse_compiler_macros("#define FOO 1\n", cxx, os_name="Linux")


class TestPlatformAndProfile:
    def test_os_and_arch_mapping(self) -> None:
        assert cpp_ops.detect_conan_os("Linux") == "Linux"
        assert cpp_ops.detect_conan_os("Darwin") == "Macos"
        assert cpp_ops.detect_conan_arch("x86_64") == "x86_64"
        assert cpp_ops.detect_conan_arch("aarch64") == "armv8"
        assert cpp_ops.detect_conan_arch("arm64") == "armv8"

    def test_render_conan_profile_cpp20_ninja(self, tmp_path: Path) -> None:
        info = cpp_ops.CompilerInfo(
            compiler="gcc",
            version="16",
            libcxx="libstdc++11",
            c_compiler=tmp_path / "gcc",
        )
        text = cpp_ops.render_conan_profile(
            info,
            tmp_path / "g++",
            os_name="Linux",
            arch="x86_64",
            build_type="Release",
        )
        assert "compiler=gcc" in text
        assert "compiler.version=16" in text
        assert "compiler.libcxx=libstdc++11" in text
        assert "compiler.cppstd=20" in text
        assert "tools.cmake.cmaketoolchain:generator=Ninja" in text
        assert "tools.cmake.cmaketoolchain:user_presets=" in text
        exec_line = next(
            ln for ln in text.splitlines()
            if ln.startswith("tools.build:compiler_executables=")
        )
        parsed = json.loads(exec_line.partition("=")[2])
        assert parsed == {"c": str(tmp_path / "gcc"), "cpp": str(tmp_path / "g++")}

    def test_find_conan_toolchain_cmake_layout_and_fallback(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            cpp_ops.find_conan_toolchain(tmp_path, "Release")

        fallback = tmp_path / "conan_toolchain.cmake"
        fallback.write_text("# fallback\n")
        assert cpp_ops.find_conan_toolchain(tmp_path, "Release") == fallback

        layout = tmp_path / "build" / "Release" / "generators" / "conan_toolchain.cmake"
        layout.parent.mkdir(parents=True)
        layout.write_text("# layout\n")
        assert cpp_ops.find_conan_toolchain(tmp_path, "Release") == layout

    def test_clean_stale_cmake_cache_only_on_change(self, tmp_path: Path) -> None:
        cxx_a = tmp_path / "g++"
        cxx_b = tmp_path / "clang++"
        vroot = tmp_path / "verilator"
        cache_dir = tmp_path / "b"
        (cache_dir / "CMakeFiles").mkdir(parents=True)
        cache = cache_dir / "CMakeCache.txt"
        cache.write_text(
            f"CMAKE_CXX_COMPILER:FILEPATH={cxx_a}\nVERILATOR_ROOT:PATH={vroot}\n"
        )

        cpp_ops._clean_stale_cmake_cache(
            cache_dir, expected_cxx=cxx_a, expected_verilator_root=vroot
        )
        assert cache.is_file() and (cache_dir / "CMakeFiles").is_dir()

        cpp_ops._clean_stale_cmake_cache(
            cache_dir, expected_cxx=cxx_b, expected_verilator_root=vroot
        )
        assert not cache.exists() and not (cache_dir / "CMakeFiles").exists()


class TestBuildHpsSimFlow:
    def test_live_host_compiler_probe(self) -> None:
        gxx = shutil.which("g++")
        if gxx is None:
            pytest.skip("host g++ not available")
        info = cpp_ops.probe_cxx_compiler(Path(gxx))
        assert info.compiler in ("gcc", "clang", "apple-clang")
        assert info.version.isdigit()

    def test_build_hps_sim_invokes_conan_and_cmake_and_publishes_outputs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "repo"
        (root / "sim" / "verilator").mkdir(parents=True)
        (root / "sim" / "verilator" / "conan.lock").write_text("{}\n")
        (root / "build" / "hdl").mkdir(parents=True)
        (root / "build" / "hdl" / "ingrid_fabric_sim_top.f").write_text("foo.sv\n")
        (root / "build" / "generated").mkdir(parents=True)

        vroot = tmp_path / "vroot"
        vroot.mkdir()
        (vroot / "verilator-config.cmake").write_text("# fake\n")

        cxx = tmp_path / "bin" / "g++"
        cmake = tmp_path / "bin" / "cmake"
        conan = tmp_path / "bin" / "conan"
        verilator = tmp_path / "bin" / "verilator"
        ninja = tmp_path / "bin" / "ninja"
        cxx.parent.mkdir(parents=True)
        for p in (cxx, cmake, conan, verilator, ninja):
            p.write_text("#!/bin/sh\n")
            p.chmod(0o755)

        monkeypatch.setattr(
            cpp_ops,
            "probe_cxx_compiler",
            lambda _cxx, **_kw: cpp_ops.CompilerInfo("gcc", "16", "libstdc++11", None),
        )
        monkeypatch.setattr(
            cpp_ops,
            "resolve_verilator_root",
            lambda _verilator, **_kw: vroot,
        )

        calls: list[list[str]] = []

        def fake_run(cmd, *, env, cwd):
            argv = list(cmd)
            calls.append(argv)
            if argv[0] == str(conan):
                out_flag = next(a for a in argv if a.startswith("--output-folder="))
                out_dir = Path(out_flag.partition("=")[2])
                tc = out_dir / "build" / "Release" / "generators" / "conan_toolchain.cmake"
                tc.parent.mkdir(parents=True, exist_ok=True)
                tc.write_text("# fake conan toolchain\n")
            elif argv[0] == str(cmake) and "--build" in argv:
                bdir = Path(argv[argv.index("--build") + 1])
                bdir.mkdir(parents=True, exist_ok=True)
                exe = bdir / "ingrid_fabric_sim"
                exe.write_text("#!/bin/sh\necho ok\n")
                exe.chmod(0o755)
                (bdir / "compile_commands.json").write_text("[]\n")

        monkeypatch.setattr(cpp_ops, "_run_checked", fake_run)

        cpp_ops.build_hps_sim(
            root=root,
            source_dir=Path("sim/verilator"),
            lockfile=Path("sim/verilator/conan.lock"),
            flist=Path("build/hdl/ingrid_fabric_sim_top.f"),
            generated_dir=Path("build/generated"),
            build_dir=Path("build/sim/verilator-hps"),
            cmake_dir=Path("build/sim/verilator-hps/cmake"),
            binary=Path("build/sim/verilator-hps/ingrid_fabric_sim"),
            compile_commands=Path("build/sim/verilator-hps/compile_commands.json"),
            target="ingrid_fabric_sim",
            build_type="Release",
            cxx=cxx,
            cmake=cmake,
            conan=conan,
            verilator=verilator,
            ninja=ninja,
        )

        assert len(calls) == 3
        conan_call, cmake_cfg, cmake_build = calls
        assert conan_call[1] == "install"
        assert "--build=missing" in conan_call
        assert f"--lockfile={root / 'sim/verilator/conan.lock'}" in conan_call

        assert "-G" in cmake_cfg and "Ninja" in cmake_cfg
        assert f"-DINGRID_VERILOG_FLIST={root / 'build/hdl/ingrid_fabric_sim_top.f'}" in cmake_cfg
        assert f"-DINGRID_GENERATED_DIR={root / 'build/generated'}" in cmake_cfg
        assert f"-DVERILATOR_ROOT={vroot}" in cmake_cfg
        assert "-DOBJCACHE_ENABLED=OFF" in cmake_cfg
        assert f"-DCMAKE_MAKE_PROGRAM={ninja}" in cmake_cfg

        assert cmake_build[1] == "--build"
        assert "--target" in cmake_build and "ingrid_fabric_sim" in cmake_build

        assert (root / "build/sim/verilator-hps/conan.profile").is_file()
        assert (root / "build/sim/verilator-hps/ingrid_fabric_sim").is_file()
        assert (root / "build/sim/verilator-hps/compile_commands.json").read_text() == "[]\n"


class TestBuildHpsSimCosim:
    def _setup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        root = tmp_path / "repo"
        (root / "sim" / "verilator").mkdir(parents=True)
        (root / "sim" / "verilator" / "conan.lock").write_text("{}\n")
        (root / "build" / "hdl").mkdir(parents=True)
        (root / "build" / "hdl" / "ingrid_fabric_sim_top.f").write_text("foo.sv\n")
        (root / "build" / "generated").mkdir(parents=True)
        spike_prefix = root / "toolchain" / "spike-pin"
        (spike_prefix / "include" / "riscv").mkdir(parents=True)
        (spike_prefix / "include" / "riscv" / "processor.h").write_text("// hdr\n")
        (spike_prefix / "lib").mkdir(parents=True)

        vroot = tmp_path / "vroot"
        vroot.mkdir()
        (vroot / "verilator-config.cmake").write_text("# fake\n")

        cxx = tmp_path / "bin" / "g++"
        cmake = tmp_path / "bin" / "cmake"
        conan = tmp_path / "bin" / "conan"
        verilator = tmp_path / "bin" / "verilator"
        cxx.parent.mkdir(parents=True)
        for p in (cxx, cmake, conan, verilator):
            p.write_text("#!/bin/sh\n")
            p.chmod(0o755)

        monkeypatch.setattr(
            cpp_ops,
            "probe_cxx_compiler",
            lambda _cxx, **_kw: cpp_ops.CompilerInfo("gcc", "16", "libstdc++11", None),
        )
        monkeypatch.setattr(
            cpp_ops,
            "resolve_verilator_root",
            lambda _verilator, **_kw: vroot,
        )
        calls: list[list[str]] = []

        def fake_run(cmd, *, env, cwd):
            argv = list(cmd)
            calls.append(argv)
            if argv[0] == str(conan):
                out_flag = next(a for a in argv if a.startswith("--output-folder="))
                out_dir = Path(out_flag.partition("=")[2])
                tc = out_dir / "build" / "Release" / "generators" / "conan_toolchain.cmake"
                tc.parent.mkdir(parents=True, exist_ok=True)
                tc.write_text("# fake conan toolchain\n")
            elif argv[0] == str(cmake) and "--build" in argv:
                bdir = Path(argv[argv.index("--build") + 1])
                bdir.mkdir(parents=True, exist_ok=True)
                exe = bdir / "ingrid_fabric_sim"
                exe.write_text("#!/bin/sh\necho ok\n")
                exe.chmod(0o755)
                (bdir / "compile_commands.json").write_text("[]\n")

        monkeypatch.setattr(cpp_ops, "_run_checked", fake_run)
        return root, spike_prefix, cxx, cmake, conan, verilator, calls

    def test_cosim_flags_reach_cmake_and_outputs_are_published(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, spike_prefix, cxx, cmake, conan, verilator, calls = self._setup(
            tmp_path, monkeypatch
        )
        cpp_ops.build_hps_sim(
            root=root,
            source_dir=Path("sim/verilator"),
            lockfile=Path("sim/verilator/conan.lock"),
            flist=Path("build/hdl/ingrid_fabric_sim_top.f"),
            generated_dir=Path("build/generated"),
            build_dir=Path("build/sim/verilator-hps-cosim"),
            cmake_dir=Path("build/sim/verilator-hps-cosim/cmake"),
            binary=Path("build/sim/verilator-hps-cosim/ingrid_fabric_sim"),
            compile_commands=Path("build/sim/verilator-hps-cosim/compile_commands.json"),
            target="ingrid_fabric_sim",
            build_type="Release",
            cxx=cxx,
            cmake=cmake,
            conan=conan,
            verilator=verilator,
            cosim=True,
            spike_prefix=spike_prefix,
        )
        _, cmake_cfg, _ = calls
        assert "-DINGRID_SIM_COSIM=ON" in cmake_cfg
        assert f"-DINGRID_SPIKE_PREFIX={spike_prefix.resolve()}" in cmake_cfg
        assert (root / "build/sim/verilator-hps-cosim/ingrid_fabric_sim").is_file()
        assert (root / "build/sim/verilator-hps-cosim/compile_commands.json").is_file()

    def test_baseline_build_disables_cosim(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, _spike, cxx, cmake, conan, verilator, calls = self._setup(
            tmp_path, monkeypatch
        )
        cpp_ops.build_hps_sim(
            root=root,
            source_dir=Path("sim/verilator"),
            lockfile=Path("sim/verilator/conan.lock"),
            flist=Path("build/hdl/ingrid_fabric_sim_top.f"),
            generated_dir=Path("build/generated"),
            build_dir=Path("build/sim/verilator-hps"),
            cmake_dir=Path("build/sim/verilator-hps/cmake"),
            binary=Path("build/sim/verilator-hps/ingrid_fabric_sim"),
            compile_commands=Path("build/sim/verilator-hps/compile_commands.json"),
            target="ingrid_fabric_sim",
            build_type="Release",
            cxx=cxx,
            cmake=cmake,
            conan=conan,
            verilator=verilator,
        )
        _, cmake_cfg, _ = calls
        assert "-DINGRID_SIM_COSIM=OFF" in cmake_cfg
        assert not any(arg.startswith("-DINGRID_SPIKE_PREFIX") for arg in cmake_cfg)

    def test_cosim_without_prefix_fails_fast(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, _spike, cxx, cmake, conan, verilator, _calls = self._setup(
            tmp_path, monkeypatch
        )
        with pytest.raises(RuntimeError, match="spike-prefix"):
            cpp_ops.build_hps_sim(
                root=root,
                source_dir=Path("sim/verilator"),
                lockfile=Path("sim/verilator/conan.lock"),
                flist=Path("build/hdl/ingrid_fabric_sim_top.f"),
                generated_dir=Path("build/generated"),
                build_dir=Path("build/sim/verilator-hps-cosim"),
                cmake_dir=Path("build/sim/verilator-hps-cosim/cmake"),
                binary=Path("build/sim/verilator-hps-cosim/ingrid_fabric_sim"),
                compile_commands=Path("build/sim/verilator-hps-cosim/compile_commands.json"),
                target="ingrid_fabric_sim",
                build_type="Release",
                cxx=cxx,
                cmake=cmake,
                conan=conan,
                verilator=verilator,
                cosim=True,
            )

    def test_incomplete_spike_prefix_fails_fast(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, spike_prefix, cxx, cmake, conan, verilator, _calls = self._setup(
            tmp_path, monkeypatch
        )
        (spike_prefix / "include" / "riscv" / "processor.h").unlink()
        with pytest.raises(RuntimeError, match="processor.h"):
            cpp_ops.build_hps_sim(
                root=root,
                source_dir=Path("sim/verilator"),
                lockfile=Path("sim/verilator/conan.lock"),
                flist=Path("build/hdl/ingrid_fabric_sim_top.f"),
                generated_dir=Path("build/generated"),
                build_dir=Path("build/sim/verilator-hps-cosim"),
                cmake_dir=Path("build/sim/verilator-hps-cosim/cmake"),
                binary=Path("build/sim/verilator-hps-cosim/ingrid_fabric_sim"),
                compile_commands=Path("build/sim/verilator-hps-cosim/compile_commands.json"),
                target="ingrid_fabric_sim",
                build_type="Release",
                cxx=cxx,
                cmake=cmake,
                conan=conan,
                verilator=verilator,
                cosim=True,
                spike_prefix=spike_prefix,
            )
