# 02 — Toolchain research and compatibility matrix

Date: 2026-12-18. Primary sources: altera.com download pages (fetched live),
the old projects' transcripts, and empirical runs on this machine.

Migration note (docs/25): the repository baseline now uses Rust for HPS
userspace tooling (root Cargo workspace under `hps/`) and Zig for FPGA
soft-core firmware (`sw/`). Statements below about Zig building HPS userspace
describe the pre-migration toolchain evaluation.

## The landscape has changed (important findings)

1. **Intel FPGA tooling moved to altera.com.** `fpgasoftware.intel.com` is dead
   (404). Downloads are now at `https://www.altera.com/downloads/fpga-development-tools/...`
   and are **SSO-gated** behind a "MyAltera" sign-in (Okta). There is no
   known unauthenticated direct-tarball URL anymore; the historical
   `download.intel.com/FPGA/...` pattern returns S3 `AccessDenied`.
2. **Quartus Prime Lite is still alive.** The current Lite release is
   **25.1std** (`quartus-lite-25.1std.0.1129-linux.tar`, 8.86 GB tar,
   ~22 GB installed; the full page states 40 GB total space requirement).
   Its included device list is: Arria II, Cyclone IV, Cyclone 10 LP,
   **Cyclone V**, MAX II/V, MAX 10 — i.e. the DE10-Nano device
   (5CSEBA6U23I7) is supported by the current free edition.
   (Pro is at 26.3.1; Standard/Pro pages list newer versions than Lite.)
3. **The bundled simulator is now 64-bit.** Lite 25.1 bundles
   "Questa*-Altera FPGA and Starter Editions" — the rebranded successor of
   Questa-Intel FPGA Starter Edition. The 32-bit ModelSim problem that
   plagued Quartus 20.1 era does not exist in anything current. The old
   transcripts already prove Questa-Intel Starter 64-bit 2021.2 and 2024.1
   working on this user's projects.
4. Lite edition is marked "subject to removal from the web when support for
   all devices in this release are available in a newer version" — Cyclone V
   is legacy silicon, so the current Lite release should be pinned and the
   installer archived locally (see docs/03-manual-actions.md).

## Version choice decision

| Candidate | Verdict |
|---|---|
| Quartus Lite 20.1 + ModelSim ASE 32-bit | **Rejected** — reproduces the known 32-bit Python pain; no benefit |
| Quartus 23.1std.1 Lite (user's previous) | Known-good historically; but 25.1std is the *current* Lite, still has Cyclone V, and ships newer Questa. 23.1std remains downloadable as a fallback |
| **Quartus Lite 25.1std (chosen)** | Current Lite, Cyclone V included in the complete tar, bundles 64-bit Questa-Altera Starter; pin compatibility with 23.1-generated IP needs verification |
| Pure open-source (Verilator 5.054 + cocotb 2.0.1 + cocotbext-axi 0.1.28) | **Working now** (tested); primary daily driver |
| edalize-based flows | Rejected — previously abandoned mid-way; adds indirection without benefit at this scale |

Rationale: "newer is not automatically better" applied here means *newer
versions that still support Cyclone V and still bundle a 64-bit simulator*.
25.1std satisfies both and is the last-line defense against Lite removal.

## Compatibility matrix

Legend: ✅ tested working · 🟡 partially tested · 📄 documented, untested · ❌ failed/blocked

| Combination | Status | Notes |
|---|---|---|
| Verilator 5.054 (brew bottle) + cocotb 2.0.1 (uv venv, py3.12) | ✅ | blinky + AXI4-Lite + AXI4 memory smoke tests pass (5/5 tests) |
| cocotbext-axi 0.1.28 with cocotb 2.0.1 | ✅ | `AxiLiteMaster`, `AxiMaster` used; API notes in docs/04 |
| xPack riscv-none-elf-gcc 15.2.0-1, `-march=rv32i_zicsr -mabi=ilp32` | ✅ | ELF + dis + bin + hex; ELF runs under QEMU |
| QEMU riscv32 (10.2.2) `-M virt -bios none` | ✅ | bare-metal hello executes and prints |
| Podman container `ingrid-oss` (fedora 44: dnf verilator 5.046 + gcc-c++ + ninja + uv + xpack gcc + qemu) | ✅ | full `uv run ingrid test` passes in-container; native↔container alternation now works (container venv lives at `/opt/venv` via `UV_PROJECT_ENVIRONMENT`, and the runner wipes stale build dirs) |
| Zig 0.17.1 cross → `arm-linux-gnueabihf -mcpu cortex_a9` (static musl) | ✅ legacy | built the pre-migration Zig HPS CLI; superseded by Rust stable `armv7-unknown-linux-musleabihf` cross-build of `build/hps/ingrid-hps` |
| cocotb 2.0.1 on Python ≥3.14 | ❌ | hard version cap (`requires-python >=3.12,<3.14` now pinned in pyproject.toml) |
| Reusing host-generated `sim_build/` inside a container | ❌ | baked absolute paths; wipe `sim_build/` when switching host↔container |
| Quartus Prime Lite 25.1std Linux install on Bazzite (Fedora 44) | ✅ | installed via SFX .run installers at `~/altera_lite/25.1std`; `quartus_sh --version` = 25.1std.0 Build 1129 |
| Questa-Altera Starter 2025.2 + cocotb 2.0.1 64-bit Python | ✅ | all 5 smoke tests pass under Questa (`ingrid test smoke --sim questa`); SALT licensing works with a node-locked `.dat` |
| Headless Quartus compile → SOF → RBF (Cyclone V 5CSEBA6U23I7) | ✅ | `ingrid build soc`: full compile ~39 s, 0 errors, positive timing slack; `quartus_cpf -c in.sof out.rbf` produces a valid RBF |
| Questa 2025.2 licensing mechanics | ✅ verified | reads `SALT_LICENSE_SERVER` only (ignores `LM_LICENSE_FILE`); no license server for node-locked uncounted licenses; HOSTID on the `INCREMENT` line is strict |
| Quartus 23.1-generated IP simulated in Questa 25.x | 📄 | historically worked in one direction (23.1 libs + Questa 2024.1); reverse direction untested |
| Lite 25.1 synthesizing the 23.1 BRAM IP (`ingsoc/ip/bram`) | 📄 | re-generate the IP under 25.1 instead (recommended) |
| Quartus inside Podman container | 📄 | recipe prepared (`toolchain/Containerfile.quartus`, not yet built) |
| HPS Linux (U-Boot v2026.07 + kernel + FPGA manager flow) | 📄 | see docs/05; per zangman guide (updated for 2026 tags) |

## Bazzite (immutable OS) strategy

- Host is Bazzite 44 (Silverblue variant), kernel 7.2.11, immutable `/usr`.
- Everything lives under `/var/data/code/ingrid_soc_reborn` and `~/.local`:
  - `uv` manages the Python venv **inside the repo** (`env/.venv`).
  - Verilator and QEMU installed via **linuxbrew** (`~/.linuxbrew`), already
    present on the host — no rpm-ostree layering, no host mutation.
  - xPack RISC-V toolchain and Zig 0.17.1 extracted into `toolchain/`
    (self-contained; `toolchain/install-zig.sh` re-fetches Zig for firmware);
    Rust HPS cross-build uses rustup stable + `armv7-unknown-linux-musleabihf`
    (`toolchain/install-rust.sh`).
  - Quartus (when installed) goes to `/var/data/ingrid-tools/quartus-lite-25.1std`
    (outside the repo so installers/licenses never enter git).
- Fully containerized alternative validated: `toolchain/Containerfile.oss`
  builds `ingrid-oss` (fedora 44 + dnf verilator 5.046 + gcc-c++ + uv + xpack
  gcc + qemu-system-riscv) and the whole open-source test suite passes
  inside it. Container caveats learned empirically:
  - cocotb 2.0.1 refuses Python ≥3.14 → `requires-python` pinned to
    `>=3.12,<3.14` so uv fetches a compatible interpreter
    (`UV_PYTHON_DOWNLOADS=automatic` needed in container since uv defaults to
    manual downloads there).
  - dnf's `verilator` package does not pull `gcc-c++`; added explicitly.
  - A repo-mounted venv breaks native runs (and vice versa): the container
    sets `UV_PROJECT_ENVIRONMENT=/opt/venv` so its venv never lands in
    `env/.venv`.
  - Verilator's generated `Vtop.mk` bakes absolute paths; `sim/run_tests.py`
    now wipes each per-test build dir before building, making host↔container
    alternation automatic.

## Known cocotb 2.x API deltas encountered (relevant when porting old tests)

- `cocotb.runner` → `cocotb_tools.runner`; runner test modules need the repo
  root on `PYTHONPATH` (done in `sim/run_tests.py`).
- `cocotb.fork()` is gone → `cocotb.start_soon()` / await the task.
- `cocotb.get_sim_time` → `cocotb.utils.get_sim_time`.
- `Clock(dut.clk, 10, unit="ns")` (new `unit=` kwarg).
- cocotbext-axi: buses resolve via `from_prefix(dut, "s_axi")` — **the prefix
  must NOT include the trailing underscore** (the library inserts `_` itself).
  Signal names follow AXI camelCase (`awaddr`, `awlen`…), required signals
  (`awid`/`arid`/`bid`/`rid` for AXI4) must exist in the DUT or handles come
  back `None` and construction crashes.
- `AxiLiteMaster.read(addr, length)`/`write(addr, bytes)` — length in bytes,
  write data as `bytes`, read returns a response object with `.data`.
