"""Conan 2 + CMake (Ninja) orchestration hidden behind the top-level Ninja graph.

This module is invoked by Ninja edges (``python -m pybuild.cpp_ops ...``) to
build C++20 targets such as the standalone Verilator HPS fabric simulator:

1. Probe the resolved C++20 compiler (``g++`` or ``clang++``) via a single
   preprocessor query (``-std=c++20 -x c++ -E -dM``) to determine the Conan
   compiler id, major version, standard library ABI, and sibling C compiler.
2. Render a deterministic Conan 2 profile inside ``build/`` (only rewriting on
   content changes) targeting ``compiler.cppstd=20`` and the Ninja generator.
3. Run ``conan install`` pinned to the committed ``conan.lock`` so ``{fmt}``
   and any future C++ dependencies stay reproducible and offline-safe once
   cached.
4. Resolve ``VERILATOR_ROOT`` from the resolved ``verilator`` executable,
   configure CMake (Ninja generator) with ``conan_toolchain.cmake``, build
   the requested target, and atomically publish both the executable and
   ``compile_commands.json`` to the paths tracked by Ninja.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pybuild.ninja.emitter import write_if_changed


@dataclass(frozen=True)
class CompilerInfo:
    """Probed host C++20 compiler metadata for Conan 2 profiles."""

    compiler: str  # "gcc", "clang", or "apple-clang"
    version: str  # Conan major version string, e.g. "16" or "23"
    libcxx: str  # "libstdc++11", "libstdc++", or "libc++"
    c_compiler: Path | None = None


def detect_conan_os(system: str | None = None) -> str:
    """Map ``platform.system()`` to Conan 2 ``settings.os``."""
    raw = platform.system() if system is None else system
    mapping = {
        "Linux": "Linux",
        "Darwin": "Macos",
        "Windows": "Windows",
    }
    return mapping.get(raw, raw or "Linux")


def detect_conan_arch(machine: str | None = None) -> str:
    """Map ``platform.machine()`` to Conan 2 ``settings.arch``."""
    raw = platform.machine() if machine is None else machine
    mapping = {
        "x86_64": "x86_64",
        "AMD64": "x86_64",
        "aarch64": "armv8",
        "arm64": "armv8",
        "armv7l": "armv7hf",
    }
    return mapping.get(raw, raw or "x86_64")


def _find_sibling_c_compiler(cxx: Path, compiler: str) -> Path | None:
    """Locate the matching C compiler next to ``cxx`` when available."""
    candidates: list[str] = []
    if compiler == "gcc":
        if "g++" in cxx.name:
            candidates.append(cxx.name.replace("g++", "gcc", 1))
        candidates.append("gcc")
    elif compiler in ("clang", "apple-clang"):
        if "clang++" in cxx.name:
            candidates.append(cxx.name.replace("clang++", "clang", 1))
        candidates.append("clang")
    for name in dict.fromkeys(candidates):
        cand = cxx.parent / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def parse_compiler_macros(
    macro_output: str,
    cxx: Path,
    *,
    os_name: str = "Linux",
) -> CompilerInfo:
    """Extract Conan 2 compiler settings from ``-E -dM`` preprocessor output."""
    macros: dict[str, str] = {}
    for line in macro_output.splitlines():
        if not line.startswith("#define "):
            continue
        rest = line[len("#define "):].strip()
        name, _, value = rest.partition(" ")
        if name and "(" not in name:
            macros[name] = value.strip()

    if "__clang__" in macros:
        if "__apple_build_version__" in macros:
            compiler = "apple-clang"
        else:
            compiler = "clang"
        version = macros.get("__clang_major__", "")
    elif "__GNUC__" in macros:
        compiler = "gcc"
        version = macros.get("__GNUC__", "")
    else:
        raise RuntimeError(
            f"unsupported C++ compiler '{cxx}': neither __GNUC__ nor __clang__ was defined"
        )

    if not version:
        raise RuntimeError(f"could not determine major compiler version for '{cxx}'")

    if "_LIBCPP_VERSION" in macros:
        libcxx = "libc++"
    elif macros.get("_GLIBCXX_USE_CXX11_ABI") == "0":
        libcxx = "libstdc++"
    elif compiler == "apple-clang" and os_name == "Macos":
        libcxx = "libc++"
    else:
        libcxx = "libstdc++11"

    return CompilerInfo(
        compiler=compiler,
        version=version,
        libcxx=libcxx,
        c_compiler=_find_sibling_c_compiler(cxx, compiler),
    )


def probe_cxx_compiler(
    cxx: Path,
    *,
    env: Mapping[str, str] | None = None,
    os_name: str | None = None,
) -> CompilerInfo:
    """Probe ``cxx`` for C++20 support and Conan 2 profile metadata."""
    target_os = detect_conan_os() if os_name is None else os_name
    proc = subprocess.run(
        [str(cxx), "-std=c++20", "-x", "c++", "-E", "-dM", "-"],
        input="#include <version>\n",
        capture_output=True,
        text=True,
        timeout=30,
        env=dict(os.environ if env is None else env),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(
            f"C++20 compiler probe failed for '{cxx}' (exit {proc.returncode}): {detail}"
        )
    return parse_compiler_macros(proc.stdout, cxx, os_name=target_os)


def render_conan_profile(
    info: CompilerInfo,
    cxx: Path,
    *,
    os_name: str,
    arch: str,
    build_type: str = "Release",
    cppstd: str = "20",
) -> str:
    """Render a deterministic Conan 2 profile for CMake + Ninja + C++20."""
    compilers: dict[str, str] = {}
    if info.c_compiler is not None:
        compilers["c"] = str(info.c_compiler)
    compilers["cpp"] = str(cxx)
    compiler_exec_conf = json.dumps(compilers, sort_keys=True)

    lines = [
        "# Generated by pybuild.cpp_ops -- DO NOT EDIT.",
        "[settings]",
        f"os={os_name}",
        f"arch={arch}",
        f"build_type={build_type}",
        f"compiler={info.compiler}",
        f"compiler.version={info.version}",
        f"compiler.libcxx={info.libcxx}",
        f"compiler.cppstd={cppstd}",
        "",
        "[conf]",
        "tools.cmake.cmaketoolchain:generator=Ninja",
        "tools.cmake.cmaketoolchain:user_presets=",
        f"tools.build:compiler_executables={compiler_exec_conf}",
        "",
    ]
    return "\n".join(lines)


def _augmented_env(
    base_env: Mapping[str, str] | None,
    tool_paths: Sequence[Path | None],
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    prefixes: list[str] = []
    for path in tool_paths:
        if path is None:
            continue
        parent = str(path.parent)
        if parent and parent not in prefixes:
            prefixes.append(parent)
    existing = env.get("PATH", "")
    if prefixes:
        env["PATH"] = os.pathsep.join([*prefixes, *([existing] if existing else [])])
    return env


def resolve_verilator_root(
    verilator: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Ask ``verilator --getenv VERILATOR_ROOT`` and verify CMake support."""
    run_env = _augmented_env(env, (verilator,))
    proc = subprocess.run(
        [str(verilator), "--getenv", "VERILATOR_ROOT"],
        capture_output=True,
        text=True,
        timeout=30,
        env=run_env,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(
            f"failed to resolve VERILATOR_ROOT via '{verilator}': {detail}"
        )
    root = Path(proc.stdout.strip())
    if not root.is_dir():
        raise RuntimeError(f"resolved VERILATOR_ROOT does not exist: {root}")
    cmake_cfg = root / "verilator-config.cmake"
    if not cmake_cfg.is_file():
        raise RuntimeError(
            f"VERILATOR_ROOT ({root}) is missing verilator-config.cmake"
        )
    return root


def find_conan_toolchain(conan_output_dir: Path, build_type: str) -> Path:
    """Locate ``conan_toolchain.cmake`` generated by Conan 2 ``cmake_layout``."""
    candidates = (
        conan_output_dir / "build" / build_type / "generators" / "conan_toolchain.cmake",
        conan_output_dir / "generators" / "conan_toolchain.cmake",
        conan_output_dir / "conan_toolchain.cmake",
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    searched = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(
        f"Conan did not generate conan_toolchain.cmake (searched: {searched})"
    )


def _clean_stale_cmake_cache(
    cmake_build_dir: Path,
    *,
    expected_cxx: Path,
    expected_verilator_root: Path,
    expected_cosim: str | None = None,
) -> None:
    """Drop stale CMake cache if the compiler or Verilator install changed."""
    cache = cmake_build_dir / "CMakeCache.txt"
    if not cache.is_file():
        return
    cached_cxx: str | None = None
    cached_verilator_root: str | None = None
    cached_cosim: str | None = None
    try:
        for line in cache.read_text().splitlines():
            if line.startswith("CMAKE_CXX_COMPILER:FILEPATH="):
                cached_cxx = line.partition("=")[2].strip()
            elif line.startswith("VERILATOR_ROOT:PATH="):
                cached_verilator_root = line.partition("=")[2].strip()
            elif line.startswith("INGRID_SIM_COSIM:BOOL="):
                cached_cosim = line.partition("=")[2].strip()
    except OSError:
        return
    cxx_changed = (
        cached_cxx is not None and Path(cached_cxx).resolve() != expected_cxx.resolve()
    )
    verilator_changed = (
        cached_verilator_root is not None
        and Path(cached_verilator_root).resolve() != expected_verilator_root.resolve()
    )
    cosim_changed = (
        expected_cosim is not None
        and cached_cosim is not None
        and cached_cosim.upper() != expected_cosim.upper()
    )
    if cxx_changed or verilator_changed or cosim_changed:
        cache.unlink(missing_ok=True)
        shutil.rmtree(cmake_build_dir / "CMakeFiles", ignore_errors=True)


def _atomic_copy(src: Path, dst: Path) -> None:
    if not src.is_file():
        raise FileNotFoundError(f"expected build artifact missing: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _run_checked(cmd: Sequence[str], *, env: Mapping[str, str], cwd: Path) -> None:
    proc = subprocess.run(list(cmd), cwd=str(cwd), env=dict(env))
    if proc.returncode != 0:
        raise RuntimeError(
            f"command exited {proc.returncode}: {' '.join(cmd)}"
        )


def build_hps_sim(
    *,
    root: Path,
    source_dir: Path,
    lockfile: Path,
    flist: Path,
    generated_dir: Path,
    build_dir: Path,
    cmake_dir: Path,
    binary: Path,
    compile_commands: Path,
    target: str,
    build_type: str,
    cxx: Path,
    cmake: Path,
    conan: Path,
    verilator: Path,
    ninja: Path | None = None,
    trace: bool = False,
    cosim: bool = False,
    spike_prefix: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Install Conan 2 deps, configure/build with CMake (Ninja), publish outputs."""
    root = root.resolve()
    source_abs = (root / source_dir).resolve()
    lockfile_abs = (root / lockfile).resolve()
    flist_abs = (root / flist).resolve()
    generated_abs = (root / generated_dir).resolve()
    build_abs = (root / build_dir).resolve()
    cmake_abs = (root / cmake_dir).resolve()
    binary_abs = (root / binary).resolve()
    compile_commands_abs = (root / compile_commands).resolve()

    build_abs.mkdir(parents=True, exist_ok=True)
    cmake_abs.mkdir(parents=True, exist_ok=True)

    run_env = _augmented_env(env, (verilator, cmake, ninja, cxx))
    os_name = detect_conan_os()
    arch = detect_conan_arch()
    compiler_info = probe_cxx_compiler(cxx, env=run_env, os_name=os_name)
    verilator_root = resolve_verilator_root(verilator, env=run_env)

    profile_path = build_abs / "conan.profile"
    profile_text = render_conan_profile(
        compiler_info,
        cxx,
        os_name=os_name,
        arch=arch,
        build_type=build_type,
        cppstd="20",
    )
    write_if_changed(profile_path, profile_text)

    conan_cmd = [
        str(conan),
        "install",
        str(source_abs),
        f"--lockfile={lockfile_abs}",
        f"--output-folder={cmake_abs}",
        "--build=missing",
        "-pr:a",
        str(profile_path),
    ]
    _run_checked(conan_cmd, env=run_env, cwd=root)

    toolchain_file = find_conan_toolchain(cmake_abs, build_type)
    cmake_build_dir = cmake_abs / "build" / build_type
    cmake_build_dir.mkdir(parents=True, exist_ok=True)

    _clean_stale_cmake_cache(
        cmake_build_dir,
        expected_cxx=cxx,
        expected_verilator_root=verilator_root,
        expected_cosim="ON" if cosim else "OFF",
    )

    cmake_configure_cmd = [
        str(cmake),
        "-S",
        str(source_abs),
        "-B",
        str(cmake_build_dir),
        "-G",
        "Ninja",
        f"-DCMAKE_TOOLCHAIN_FILE={toolchain_file}",
        f"-DCMAKE_BUILD_TYPE={build_type}",
        f"-DCMAKE_CXX_COMPILER={cxx}",
        f"-DINGRID_VERILOG_FLIST={flist_abs}",
        f"-DINGRID_GENERATED_DIR={generated_abs}",
        f"-DVERILATOR_ROOT={verilator_root}",
        "-DOBJCACHE_ENABLED=OFF",
        f"-DINGRID_SIM_TRACE={'ON' if trace else 'OFF'}",
        f"-DINGRID_SIM_COSIM={'ON' if cosim else 'OFF'}",
    ]
    if cosim:
        if spike_prefix is None:
            raise RuntimeError("--cosim requires --spike-prefix")
        prefix_abs = (root / spike_prefix).resolve() if not spike_prefix.is_absolute() else spike_prefix.resolve()
        if not (prefix_abs / "include" / "riscv" / "processor.h").is_file():
            raise RuntimeError(
                f"Spike prefix '{prefix_abs}' does not contain include/riscv/processor.h "
                "(run toolchain/install-spike.sh)"
            )
        cmake_configure_cmd.append(f"-DINGRID_SPIKE_PREFIX={prefix_abs}")
    if compiler_info.c_compiler is not None:
        cmake_configure_cmd.append(f"-DCMAKE_C_COMPILER={compiler_info.c_compiler}")
    if ninja is not None:
        cmake_configure_cmd.append(f"-DCMAKE_MAKE_PROGRAM={ninja}")

    _run_checked(cmake_configure_cmd, env=run_env, cwd=root)

    cmake_build_cmd = [
        str(cmake),
        "--build",
        str(cmake_build_dir),
        "--target",
        target,
    ]
    _run_checked(cmake_build_cmd, env=run_env, cwd=root)

    _atomic_copy(cmake_build_dir / target, binary_abs)
    _atomic_copy(cmake_build_dir / "compile_commands.json", compile_commands_abs)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pybuild.cpp_ops",
        description="Conan 2 + CMake (Ninja) build helper invoked by build/build.ninja.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser(
        "build-hps-sim",
        help="Build the standalone Verilator HPS fabric simulator via Conan 2 + CMake.",
    )
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--source-dir", type=Path, required=True)
    p.add_argument("--lockfile", type=Path, required=True)
    p.add_argument("--flist", type=Path, required=True)
    p.add_argument("--generated-dir", type=Path, required=True)
    p.add_argument("--build-dir", type=Path, required=True)
    p.add_argument("--cmake-dir", type=Path, required=True)
    p.add_argument("--binary", type=Path, required=True)
    p.add_argument("--compile-commands", type=Path, required=True)
    p.add_argument("--target", required=True)
    p.add_argument("--build-type", default="Release")
    p.add_argument("--cxx", type=Path, required=True)
    p.add_argument("--cmake", type=Path, required=True)
    p.add_argument("--conan", type=Path, required=True)
    p.add_argument("--verilator", type=Path, required=True)
    p.add_argument("--ninja", type=Path, default=None)
    p.add_argument("--trace", action="store_true")
    p.add_argument(
        "--cosim",
        action="store_true",
        help="Build the opt-in Spike tandem lockstep co-simulation addon.",
    )
    p.add_argument(
        "--spike-prefix",
        type=Path,
        default=None,
        help="Installed Spike (riscv-isa-sim) prefix; required with --cosim.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "build-hps-sim":
            build_hps_sim(
                root=args.root,
                source_dir=args.source_dir,
                lockfile=args.lockfile,
                flist=args.flist,
                generated_dir=args.generated_dir,
                build_dir=args.build_dir,
                cmake_dir=args.cmake_dir,
                binary=args.binary,
                compile_commands=args.compile_commands,
                target=args.target,
                build_type=args.build_type,
                cxx=args.cxx,
                cmake=args.cmake,
                conan=args.conan,
                verilator=args.verilator,
                ninja=args.ninja,
                trace=args.trace,
                cosim=args.cosim,
                spike_prefix=args.spike_prefix,
            )
            return 0
    except Exception as exc:
        print(f"pybuild.cpp_ops: error: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
