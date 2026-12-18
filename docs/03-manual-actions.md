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

- A valid license is **already renewed** (issued 29-Nov-2026, expires
  **29-Nov-2027**), node-locked to NIC `c0180385345a` (Bazzite Laptop) with
  companion NIC `f02f74d1aedc` (this desktop's `enp4s0` — verified present).
- Deploy it once Questa is installed:
  ```bash
  toolchain/setup-license.sh <path-to-downloaded-license.dat>
  export MGLS_LICENSE_FILE=/var/data/ingrid-tools/licenses/questa-starter.dat
  export LM_LICENSE_FILE=$MGLS_LICENSE_FILE
  ```
- The script normalizes CRLF, strips the `DAEMON` line (our license is
  uncounted/node-locked — no `mgcld` daemon is run), and stores the file
  outside the repo. License files must never be committed.
- **Renewal deadline: 29-Nov-2027.** Without a valid license, Questa Starter
  refuses to run (no grace period). Add a reminder.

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
