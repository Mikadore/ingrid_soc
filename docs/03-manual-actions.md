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
| Login | MyAltera account (SSO). Free. The "Lite" edition needs **no license file** (free edition). Questa-Altera **Starter** Edition bundled with it also needs no license; the **FPGA** Edition (full Questa) does |
| Devices included in this tar | Arria II, Cyclone IV, Cyclone 10 LP, **Cyclone V**, MAX II/V, MAX 10 — no separate device package needed |
| Save the tar to | `/var/data/code/ingrid_soc_reborn/toolchain/dl/quartus-lite-25.1std.0.1129-linux.tar` (git-ignored) |
| Install to | `/var/data/ingrid-tools/quartus-lite-25.1` (outside the repo, writable on Bazzite) |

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
tar is present.)

License requirements to expect:
- Quartus Prime Lite: free, no `*.dat` license, no host-id locking.
- Questa-Altera Starter Edition: free, no license; **if** you later want the
  full Questa-Altera FPGA Edition, that needs a (free-on-request) license tied
  to your NIC MAC / disk ID — obtainable from the same portal.

## 2. Optional: a MyAltera account

Needed only for the download above. Registration at
https://www.altera.com → "Sign in". No hardware/host-id registration needed
for Lite.

## 3. Nothing else

- Verilator 5.054 — installed (brew). ✅
- cocotb 2.0.1 / cocotbext-axi 0.1.28 — installed (`make setup`). ✅
- xPack riscv-none-elf-gcc 15.2.0-1 — installed (`toolchain/`). ✅
- QEMU riscv32 10.2.2 — installed (brew). ✅
- Zig 0.17.1 — installed (`toolchain/install-zig.sh`). ✅
- Podman image `ingrid-oss` — built and validated (`toolchain/Containerfile.oss`). ✅

## Red flags to watch during the Quartus install on Bazzite

Quartus targets RHEL/CentOS; on Fedora-family hosts the usual missing-library
suspects are `ncurses-compat-libs`-equivalent (`libncurses.so.5`),
`libnsl.so.3`, and 32-bit loader stubs for some utilities (not needed for
headless tools). If `quartus_sh --version` fails with a loader error, the fix
belongs inside the container recipe (`toolchain/Containerfile.quartus`),
not the immutable host.
