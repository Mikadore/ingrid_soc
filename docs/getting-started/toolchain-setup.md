# 03 — Manual actions required from you

Only the proprietary vendor tooling needs a manual step. Everything else in
this repo is installed already and scriptable.

## 1. Quartus Prime Lite 25.1std for Linux (+ bundled Questa-Altera Starter)

You must perform the download yourself because the Altera download portal is
SSO-gated. Precise details:

| Item | Value |
|---|---|
| Product | Intel/Altera Quartus Prime **Lite Edition** Design Software |
| Version | **25.1std** (build 25.1std.0.1129) — current Lite release |
| OS | Linux |
| File | `quartus-lite-25.1std.0.1129-linux.tar` ("Quartus Prime Lite Edition Software (Device support included)", ~8.86 GB tar) |
| Page | https://www.altera.com/downloads/fpga-development-tools/quartus-prime-lite-edition-design-software-version-25-1-linux |
| Entry point | https://www.altera.com/downloads/fpga-development-tools/quartus-prime-lite-current → "Linux" tab |
| Login | MyAltera account (SSO). Free. |
| Devices included in this tar | Arria II, Cyclone IV, Cyclone 10 LP, **Cyclone V**, MAX II/V, MAX 10 — no separate device package needed |
| Save the tar to | `/var/data/code/ingrid_soc_reborn/toolchain/dl/quartus-lite-25.1std.0.1129-linux.tar` (git-ignored) |
| Install to | `/var/data/ingrid-tools/quartus-lite-25.1std` (outside the repo, writable on Bazzite) |

## 1b. Questa Starter license (REQUIRED — free, renewable, node-locked)

CORRECTION to earlier notes: the bundled **Questa-Altera/Starter Edition does
require a free license file** — renewable annually, FlexLM node-locked
(`INCREMENT intelqsimstarter`, "Questa*- FPGA Starter Edition", SW-QUESTA).
Quartus Lite itself needs none, and the open-source stack needs none.

### Questa 2025.2 licensing mechanics (verified empirically on 2026-12-19)

- The installed bundle is **Questa Altera Starter 2025.2** (individual SFX
  installers under `~/altera_lite/25.1std`, not the complete tar). It uses
  the **Siemens SALT license client** and reads **`SALT_LICENSE_SERVER`** —
  the classic `LM_LICENSE_FILE`/`MGLS_LICENSE_FILE` variables are **ignored**
  (the startup error literally names `SALT_LICENSE_SERVER`).
- **No license server is needed**: the shipped Siemens manual
  (`questa_fse/docs/pdfdocs/sw_siemens_licensing_eda.pdf`) states that
  node-locked uncounted licenses require no `lmgrd`/vendor daemon.
  `SALT_LICENSE_SERVER` just points at the `.dat` file path.
- **Host-ID binding is strict**: only the `HOSTID=` on the `INCREMENT` line
  counts. The header's "Companion ID" entries are informational. Use
  `questa_fse/linux_x86_64/lmutil lmhostid` to list the IDs Questa sees.
- SALT accepts the portal `.dat` as-is (BOM/CRLF included), but
  `toolchain/setup-license.sh` normalizes it anyway (strips BOM, CRLF, and
  the placeholder `DAEMON` line).

### Current status / environment setup

- Verified on this desktop on 2026-12-19: after sourcing
  `toolchain/env-quartus.sh`, the installed node-locked license checked out
  successfully and `uv run ingrid test smoke --sim questa` passed all five
  cocotb simulation targets, including the RV64 ALU and decoder tests.
- The CLI requires `SALT_LICENSE_SERVER` in its invoking environment. A fresh
  shell that has not sourced `toolchain/env-quartus.sh` will report Questa as
  blocked even though the simulator and license file are installed. The
  legacy `LM_LICENSE_FILE` variable alone is not sufficient.
- The Questa runner path is implemented through the generated Ninja graph and
  serializes licensed runs through the single-slot `questa` pool.
- **Renewal deadline: 29-Nov-2027.** Without a valid license, Questa Starter
  refuses to run (no grace period).

After download, run (or ask me to run it):

```bash
cd /var/data/code/ingrid-tools
tar xf /var/data/code/ingrid_soc_reborn/toolchain/dl/quartus-lite-25.1std.0.1129-linux.tar
./qinst.sh --install-dir /var/data/ingrid-tools/quartus-lite-25.1 --mode untrusted
# or the extracted quartus-lite-*.run installer headless:
#   ./quartus-lite-25.1std.0.1129-linux.run --mode untrusted --inst_dir /var/data/ingrid-tools/quartus-lite-25.1 --accept_eula 1
```

Then point the repo at it:

```bash
export QUARTUS_ROOTDIR=/var/data/ingrid-tools/quartus-lite-25.1/quartus
```

(The install script in `toolchain/install-quartus.sh` automates this once the
tar is present. The `ingrid` CLI also auto-discovers the vendor-default
`~/altera_lite/<ver>/quartus` install location.)

(The install script in `toolchain/install-quartus.sh` automates this once the
tar is present.)

License requirements to expect:
- Quartus Prime Lite: free, no `*.dat` license, no host-id locking.
- Questa-Altera **Starter** Edition (bundled): free **but** requires the
  renewable node-locked license described in section 1b (already in hand,
  expires 2027-11-29).
- Questa-Altera **FPGA** Edition (full Questa): separate, larger license from
  the same portal — not needed for this project.

## 2. Optional: a MyAltera account

Needed only for the download above. Registration at
https://www.altera.com → "Sign in". No hardware/host-id registration needed
for Lite.

## 3. Nothing else

- Verilator 5.054 — installed (brew / `/usr/local/bin/verilator`). ✅
  Optional `ccache` is auto-detected on `PATH` and used through Verilator's
  `OBJCACHE` hook for faster model rebuilds (`INGRID_CCACHE=0` disables). ✅
- Host C++20 toolchain + linters — `g++` (fallback `clang++`), `cmake` (Ninja generator), `clang-tidy`, `clang-format`, plus optional `cppcheck`; Conan 2.36.0 installed into ignored `build/tools/conan` via `toolchain/install-conan.sh` (manages pinned `{fmt}` via `sim/verilator/conan.lock`). ✅
- Ninja 1.13 — installed (distro). ✅ (executes the generated graph)
- cocotb 2.0.1 / cocotbext-axi 0.1.28 — installed (`uv sync`). ✅
- xPack riscv-none-elf-gcc 15.2.0-1 — installed (`toolchain/`). ✅
- QEMU riscv32 10.2.2 — installed (brew). ✅
- Zig 0.17.1 — installed (`toolchain/install-zig.sh`); FPGA soft-core firmware toolchain (docs/25). ✅
- Rust + ARM Cortex-A9 musl target — installed (`toolchain/install-rust.sh`); HPS boundary library/CLI cross-build. ✅
- `mkimage` — **missing**; install Fedora `uboot-tools` (or build the
  fetched U-Boot host tools). Policy: never copy it into the SoC EDS
  install tree (`~/intelFPGA/20.1/embedded` on this host is missing its
  `host_tools/altera/mkimage` anyway — that is fine and expected).
- Podman image `ingrid-oss` — built and validated (`toolchain/Containerfile.oss`). ✅

## Red flags to watch during the Quartus install on Bazzite

Quartus targets RHEL/CentOS; on Fedora-family hosts the usual missing-library
suspects are `ncurses-compat-libs`-equivalent (`libncurses.so.5`),
`libnsl.so.3`, and 32-bit loader stubs for some utilities (not needed for
headless tools). If `quartus_sh --version` fails with a loader error, the fix
belongs inside the container recipe (`toolchain/Containerfile.quartus`),
not the immutable host.
