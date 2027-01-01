# Development Changelog & Legacy Doc Index

This page records the chronological evolution of `ingrid_soc_reborn` and maps
legacy numbered doc references (`docs/01`–`docs/29`, still cited in code
comments and git commits) to their current locations.

All documents under `docs/history/` are preserved as **immutable point-in-time
records**. For current behavior, always consult the living docs under
`docs/architecture/`, `docs/core-overview/`, `docs/subsystems/`, and
`docs/features/`.

## Evolution Timeline

### Phase 1 — Foundation, Audit & Build System (2026-12-18 – 2026-12-20)
- Audited prior Ingrid iterations and removed the local `old-stuff/` archive
  ([01-audit-old-work](decisions/01-audit-old-work.md)).
- Evaluated Quartus 25.1std, Questa Starter licensing, Verilator, cocotb 2.x,
  and Bazzite container strategy
  ([02-toolchain-research](decisions/02-toolchain-research.md),
  [toolchain setup](../getting-started/toolchain-setup.md)).
- Replaced handwritten Makefiles with the typed Python + Ninja build system
  (`build.py` + `pybuild/` + `ingrid` CLI), Bender HDL source sets, and
  source-built DE10-Nano SD image flow
  ([build system](../getting-started/build-system.md)).
- Defined the initial RV64 roadmap and sprint plan before any core RTL existed
  ([07-rv64-architecture](decisions/07-rv64-architecture.md),
  [08-next-stage-sprint](decisions/08-next-stage-sprint.md),
  [core-slot-v0](decisions/core-slot-v0.md)).

### Phase 2 — Memory, Platform Designer & GHRD Baseline (2026-12-20 – 2026-12-22)
- Verified handwritten portable Avalon-MM verification fixtures
  ([avalon verification](../subsystems/rtl/avalon-verification.md)) and
  documented the `ingrid_dpram` dual-port RAM collision/inference rules
  ([dpram](../subsystems/rtl/dpram.md)).
- Audited the DE10-Nano HPS/DDR/Platform Designer candidate and established
  the reviewed `platform/ghrd/` baseline with 128 KiB dual-port
  `onchip_memory2_0` and a 40 MHz core clock
  ([hps-platform-baseline](../subsystems/platform-designer/hps-platform-baseline.md),
  [12-qsys-hps-evidence-ledger](decisions/12-qsys-hps-evidence-ledger.md),
  [13-hps-ddr-source-audit](decisions/13-hps-ddr-source-audit.md),
  [ghrd-baseline](../subsystems/platform-designer/ghrd-baseline.md)).

### Phase 3 — Spade RV64I Core Bring-Up & Fmax Experiments (2026-12-22 – 2026-12-24)
- Established the root Swim project (`src/main.spade` → `build/spade.sv`) and
  brought up the sequential RV64I Spade core with controlled DE10-Nano board
  execution under the initial EBREAK-halt contract
  ([workspace-and-sim](../subsystems/spade-core/workspace-and-sim.md),
  [15-core-program-bringup](bringup-log/15-core-program-bringup.md)).
- Benchmarked an archived hand-written SystemVerilog twin against generated
  Spade HDL ([16-spade-core-sv-fmax](experiments/16-spade-core-sv-fmax.md))
  and adopted **registered ALU inputs**, lifting post-fit core Fmax from
  44.78 MHz to 54.10 MHz
  ([17-registered-alu-inputs](experiments/17-registered-alu-inputs.md)).

### Phase 4 — M-Mode Traps, HPS Boot Handoff & Fabric UART (2026-12-24 – 2026-12-25)
- Implemented the M-mode trap/interrupt MVP (8 machine CSRs, Zicsr, MRET,
  level-sensitive interrupts, mailbox completion) and analyzed its post-fit
  critical path
  ([m-mode-traps](../subsystems/spade-core/m-mode-traps.md),
  [24-m-mode-fmax](experiments/24-m-mode-fmax.md)).
- Designed, built, and verified the HPS-controlled boot handoff: Quartus-init
  bootloader, genuine `WFI`, `ingrid_mailbox` doorbell, and DE10-Nano board
  bring-up including the Intel HEX byte-order fix
  ([hps-boot-handoff](../features/hps-boot-handoff.md),
  [20-hps-boot-evidence](bringup-log/20-hps-boot-evidence.md),
  [21-de10-nano-bringup-status](bringup-log/21-de10-nano-bringup-status.md)).
- Added the non-16550 Avalon-MM fabric UART (`src/uart.spade`), 50→40 MHz
  combined IRQ clock crossing, and Arduino D0/D1 header wiring
  ([fabric-uart](../features/fabric-uart.md)).

### Phase 5 — Rust HPS / Zig Firmware Split, RV64M & CLINT (2026-12-25 – 2026-12-26)
- Explored bare-metal Rust soft-core payloads
  ([22-rust-payload-bringup](decisions/22-rust-payload-bringup.md)), then
  standardized on **Rust for HPS userspace** (`hps/`) and **Zig for soft-core
  firmware** (`sw/`)
  ([25-hps-firmware-migration-baseline](decisions/25-hps-firmware-migration-baseline.md),
  [zig-firmware](../subsystems/firmware/zig-firmware.md)).
- Added full **RV64M** multiply/divide support (registered multiplier +
  64-step restoring divider)
  ([rv64m-extension](../subsystems/spade-core/rv64m-extension.md)).
- Verified the migrated Rust `ingrid-hps` CLI + Zig `uart-payload.bin` +
  Pi Zero 2 W UART capture on live DE10-Nano hardware across a cold power cycle
  ([28-hps-uart-board-evidence](bringup-log/28-hps-uart-board-evidence.md)).
- Added the core-domain Avalon-MM **CLINT** (`src/clint.spade`) providing
  `MSIP`, `MTIME`, and `MTIMECMP` wired to `irq_software` and `irq_timer`
  ([clint](../features/clint.md)).

### Phase 6 — Pure-GFM Docs Reorg & Single-Source 50 MHz Core Clock (2026-12-29 – 2026-12-30)
- Reorganized documentation into living docs vs. immutable history, added the
  7-page Ingrid Core Overview, and wired the standalone Sphinx RTD site build
  (`docs-site/` → `build/docs/html/` via Ninja).
- Confined core frequency configuration to `PlatformMapConfig.core_clock_hz`
  in `build.py` (set to **50 MHz** while preserving `core_pll` and CDC
  boundaries), added `pybuild.qsys_stage` to patch `core_pll` during QSys
  staging, parameterized `src/uart.spade`'s `baud_divisor` port via
  `ingrid_uart_map_pkg`, closed Quartus 50 MHz timing (`58.20 MHz` Fmax,
  `+2.818 ns` setup slack), and verified live 50 MHz DE10-Nano → Pi Zero UART
  TX (`INGRID\r\n`, divisor `27`)
  ([30-50mhz-single-source-clock-bringup](bringup-log/30-50mhz-single-source-clock-bringup.md)).

### Phase 7 — Core-to-HPS UIO Interrupts & Repeatable Warm Core Restart (2026-12-30)
- **RISC-V-to-HPS interrupts via mailbox UIO:** Added `HPS_NOTIFY` (`0x58`:
  bit `0` direct-FF `hps_pending` driving `irq_hps`, `[63:32]` 32-bit monotonic
  `hps_notify_count`, core W1S beats HPS W1C on same edge) and `CAPS` bit 21 in
  `ingrid_mailbox`, wired `ingrid_mailbox.irq_hps` → `hps_0.f2h_irq0[3]`
  (`FPGA_IRQ3`, GIC ID `75`, GIC SPI `43`, active-high level `4`) in
  `soc_system.qsys`, added incremental DT patch
  `image/kernel-de10-nano-uio-mbox-irq.patch`, implemented race-free
  `uio_pdrv_genirq` wait/ack/rearm (`WaitMode::{Auto, Irq, Poll}` with polling
  fallback) and `mbox notify-{status,ack,wait}` in `hps/ingrid-hps` +
  `ingrid-hps` CLI, and added `mailbox.notifyHps()` notifications in the Zig
  bootloader and `uart-payload`.
- **Repeatable HPS-requested warm core restart:** Expanded `ingrid_bringup` to
  64 B (`0xFF20_7000..0xFF20_703F`, 9 registers with `RESTART_CTRL`,
  `RESTART_STATUS`, `RESTART_TIMEOUT`, `RESTART_EPOCH`), implemented the
  wrapper Avalon-MM quiesce + 4-slave write-commit barrier shim (keeping
  `mm_interconnect_0` and `onchip_memory2_0` continuously out of reset to avoid
  clock-crosser toggle corruption), added synchronous `soft_reset` conduits to
  `ingrid_mailbox`, `ingrid_uart`, and `ingrid_clint`, enforced warm-restart
  boot safety in the Zig bootloader (`.data`/`.sdata == 0`, `_start` `.bss`
  clear, `HANDOFF`/`RESULT` zeroing), exposed `BringupControl` and
  `ingrid-hps core restart*`, and added the real-QSys-interconnect torture
  bench (`ingrid_restart_qsys_sim`).
- **Verification boundary (at implementation commit):** Verified via
  `qsys-generate`, Verilator/Questa simulation, pytest, and Rust host tests;
  live DE10-Nano hardware verification followed in the bring-up run below.
- **Live DE10-Nano + Pi Zero bring-up (`9a0de72`, 2026-12-30):** Built the
  50 MHz Phase 7 + Spade Avalon-MM-refactor SOF (`58.74 MHz` Slow 100°C Fmax,
  `+2.975 ns` setup slack, `0.000` TNS, `20%` ALMs) and patched DTB
  (`GIC-0 75 Level ingrid-mbox`), configured the FPGA manually over JTAG
  (`quartus_pgm`), and verified legacy IRQ-less DTB polling fallback, live
  SPI `43` UIO interrupts (`mbox notify-wait`/`notify-ack`, `--wait-mode irq`,
  `--wait-mode auto`, `BAD_ENTRY` and `PAYLOAD_ACTIVE` rejections), repeatable
  warm core restart (`--hold` with BRAM preservation and 5× consecutive
  `--auto-resume` payload-switching cycles), and 50 MHz fabric UART TX
  (`INGRID\r\n` × 3 on `pi-zero`)
  ([31-hps-uio-irq-and-warm-restart-bringup](bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md)).
  Fabric UART RX board validation, dedicated live RV64M/CLINT payload runs,
  and Rust-controlled FPGA programming remain pending.

### Phase 8 — Bidirectional Fabric UART RX Fix & Minimal Zig RV64IM Kernel Baseline (2026-12-30)
- **Live DE10-Nano fabric UART RX bring-up (`PIN_AG10`):** Audited the post-fit
  netlist and isolated `PIN_AF13` (`Arduino_IO1`) as physically stuck low on
  the target board; moved `FABRIC_UART_RX` to `Arduino_IO2` (`PIN_AG10`) with
  `WEAK_PULL_UP_RESISTOR ON`, added the minimal polled `sw/uart-rx-probe`, and
  verified empty-header idle (`fe=0`), physical `IO0 ↔ IO2` loopback (4/4
  `"U5RX"`), and bidirectional 115200 8N1 Pi Zero 2 W TX+RX (`ovr=0, fe=0`).
- **Standalone Zig RV64IM minimal kernel baseline (`kernel/`, M1–M6):** Added
  the standalone Zig `0.17.1` kernel project (`ingrid-kernel` /
  `test-kernel-host` in Ninja) with bootloader handoff validation, declarative
  12 KiB shared IPC window (`0x5000..0x7FFF`) in `PlatformMapConfig`, 8 KiB
  top-of-payload stack + 64 B canary guard + `FixedBufferAllocator` heap +
  single-init volatile `SharedRegion` ownership (`kernel/src/mem.zig`),
  CLINT-timestamped `std.log` + `std.debug.FullPanic` (`RESULT` BRAM `INGRIDER`
  crash record + UART report), full 288 B 31-GPR `TrapFrame` + Direct-mode
  `trapEntry` + static `MTI`/`MSI`/`MEI`/`ecall` dispatch (`kernel/src/trap.zig`),
  a 16-slot tickless CLINT `TimerQueue` + race-free `WFI` idle loop
  (`kernel/src/timer.zig`), and an ordered, ownership-based dual-ring
  (`8 × 256 B`) `INGRIPC1` HPS↔kernel mailbox protocol (`kernel/src/mailbox.zig`,
  `kernel/src/ipc.zig`) supporting `PING`, `ECHO`, `GET_STATS`, backpressure,
  `HPS_NOTIFY` (SPI 43), and `PAYLOAD_ACTIVE` protection for stray `CMD_BOOT`
  doorbells.
- **Verilator simulation speedups:** Parameterized `ingrid_uart_wrapper`
  (`BAUD_DIVISOR`) and `ingrid_boot_slice_sim` (`UART_BAUD_DIVISOR`, overridden
  to `1` for `test_ingrid_kernel_boot` via `SimConfig.test_params` while
  keeping synthesis and UART contract suites at `27`) and added HDL
  source/parameter fingerprint caching + parallel `-O2` builds in
  `pybuild/sim/runner.py`.

### Phase 9 — Bidirectional IPC v2 (Zig Kernel + Rust Tokio Async Driver & Full Verilator E2E) (2026-12-30)
- **Bidirectional IPC v2 contract & generated constants:** Defined the 128 B
  `INGRIPC1` v2 header + four `8 × 256 B` SPSC rings (`h2f_req`, `f2h_rsp`,
  `f2h_req`, `h2f_rsp`) with atomic 32-bit `owner` handoff, strict per-ring
  `ring_seq` + `corr_id` correlation, Option A recoverable error handling,
  2-slot `f2h_req` request reservation, and declarative `MBOX_CMD_IPC = 2`
  in `PlatformMapConfig` / `pybuild.mapgen`.
- **Zig RV64IM kernel IPC v2 (`kernel/src/ipc_v2.zig`, `main.zig`):** Added
  32-bit volatile MMIO/SharedRegion accessors, implemented all three flows
  (`PING`/`ECHO`/`GET_STATS`/`TEST_CALL_HPS`, unsolicited `EVT_BOOT_READY` /
  `EVT_HEARTBEAT` / `EVT_HOST_CALL_DONE`, and 4-slot static multi-flight
  `HOST_ECHO`/`HOST_GET_TIME` with CLINT `TimerQueue` timeouts and late-reply
  discarding), and verified in Zig host tests (`32/32`) and Verilator
  `test_ingrid_kernel_boot` (`2/2`).
- **Rust HPS async Tokio driver (`hps/ingrid-hps/src/protocol/ipc.rs`,
  `async_ipc.rs`):** Added non-blocking `IpcTransport` with coalesced
  `CMD_IPC` wakeup, single-owner Tokio driver with `AsyncFd` Linux UIO and
  bounded-chunk Verilator `SimBackend` IRQ adapters, ARM Cortex-A9 release
  cross-build verification, host unit tests (`72/72`), and full Rust Tokio ↔
  Zig kernel Verilator `ingrid_fabric_sim` E2E verification (`6/6` + `1/1`).

### Phase 10 — 64 MiB DDR3 Main Memory, 50 MHz RV64IMACSU + `Zbb` + `Zicntr`, S-Mode (`satp=Bare`) & Unified Core Reboot (2026-12-30)
- **Split 32 KiB BRAM + 64 MiB DDR3 main memory & Spade cache seam:**
  Shrank `onchip_memory2_0` from 128 KiB to 32 KiB (`0x0000..0x3FFF`
  bootloader/monitor, `0x4000..0x7FFF` shared handoff/result/`m2s_events`/IPC,
  freeing **97 M10K blocks**), wired direct 256-bit `f2h_sdram0` DDR3
  (`0x8000_0000..0x83FF_FFFF` ↔ HPS `0x3000_0000..0x33FF_FFFF`, Linux HighMem
  `no-map` carveout + UIO `ingrid-ddr`), added unified `src/cache_seam.spade`
  (`HAS_CACHE_STORAGE = 0` pass-through placeholder), dual-clock
  `ingrid_cache_ctrl` (`0x20300` / LW `0x9000` / UIO `ingrid-cache`),
  per-dirty-bank SDRAM ordering barriers, and 11-stage >128 KiB
  `sw/ddr-proof/ddr-proof.zig` (`139,304 B`) covering full 64 MiB `A[25:5]`
  aliasing, all 11 RV64I load/store ops, BRAM/DDR separation, and
  `0x8400_0000` unmapped isolation (`ERR_UNMAPPED` + W1C recovery).
- **RV64IMACSU + `Zbb` + `Zicntr`, S-mode (`satp=Bare`) & resident M-monitor:**
  Added Supervisor mode (`satp=Bare`, `medeleg`/`mideleg`, `SRET`, `s*` CSRs,
  8-entry pre-registered PMP), `Zicntr` (`cycle`/`time`/`instret` +
  `mcounteren`/`scounteren`/`mcountinhibit`), RV64C (`Zca`, `src/decompress.spade`),
  RV64 `Zbb` (`src/bitmanip.spade`), and single-hart RAM-only RV64A
  (`Zaamo` + `Zalrsc`, MMIO faults). Upgraded `sw/bootloader/bootloader.zig`
  into the resident M-mode monitor (`SBI` `ECALL`s, `m2s_events` `0x4800..0x4FFF`
  forwarding `USB_TX_DATA` / `UART_RX` via `SSIP`, and `IPC_BASE` warm-restart
  cleanup) and ported `kernel/` to S-mode `rv64imac_zbb` linked at
  `0x8000_0000` (`-mcmodel=medium`, ~63.97 MiB DDR heap) with boot self-tests.
- **Unified HPS-controlled core reset & DDR3 reboot:**
  Added typed `DrainStage`, `InvalidBootRange` pre-reset validation,
  `Mailbox::wait_ready[_with_mode]`, idempotent `IngridHps::core_reboot`, and
  `ingrid-hps core reboot` (`--payload` staged and `--no-stage --img-len`
  zero-DDR-write reuse), keeping the HPS DDR controller, `f2h_sdram0`, and
  64 MiB DDR3 preserved across soft-core resets.
- **50 MHz 4-corner PVT timing closure & live DE10-Nano bring-up (2026-12-30):**
  Added 1-cycle `TrapEntry`, split 2-cycle `CsrCommit`, registered
  `pc_plus_2_r`, pre-registered PMP NAPOT masks, parallel `regfile` read, and
  FF-only `amo_compute` to close all 4 Cyclone V PVT corners at **50 MHz**
  (`53.50 MHz`, `+1.308 ns` Slow 100 C setup slack, `0.000` TNS, `12,104 ALMs`
  `29%`, `37 M10Ks` `7%`). Passed 100% of live DE10-Nano hardware acceptance
  with zero JTAG intervention (`boot.scr` auto-config + `bridge enable 2`),
  HighMem carveout + 4 UIOs, 11-stage `ddr-proof.bin`, S-mode `kernel.bin`
  (`pc = 0x8000195a`) + `USB_TX_DATA` + IPC v2, repeated staged & `--no-stage`
  `core reboot` preserving DDR canary `0xcafebabe12345678`, and full
  post-reboot persistence
  ([32-ddr3-smode-rv64imacsu-bringup](bringup-log/32-ddr3-smode-rv64imacsu-bringup.md),
  [DE10-Nano DDR3 & S-Mode Acceptance Runbook](../getting-started/ddr-acceptance-runbook.md)).
- **Ordering review follow-up:** `FENCE` and both sides of each RAM atomic now
  wait for low-bus readbacks and dirty-bank DDR drains. The new handshake was
  added after the board run above; that historical board result does not verify
  the revised hardware. The clean-checkout Python firmware-audit tests also
  skip unavailable optional images independently.
- **Physical-board performance baseline & EEMBC CoreMark `v1.02` (`4fa3e0d`, 2026-12-30):**
  Rebuilt the `4fa3e0d` bitstream with full 4-corner 50 MHz timing closure
  (`52.30 MHz` Slow 100 °C Fmax, `+0.880 ns` setup slack, `0.000` TNS, ASM
  checksum `0x033FEC3A`, `12,001 ALMs` `29%`, `37 M10Ks` `7%`, `9 DSPs` `8%`),
  validated PR #73 on the live DE10-Nano (`ddr-proof.bin`, S-mode `kernel.bin`,
  `ipc smoke`), calibrated the physical core clock (`49.998037 MHz`, `−39.3 ppm`),
  ran the reproducible 60-case S-mode + 26-case M-mode microbenchmark/system-event
  suite (`experiments/board-perf-baseline/`), and added reproducible EEMBC
  CoreMark `v1.02` support + score-tracking ledger (`experiments/coremark/`:
  **`6.7915 CoreMark`** / `0.135835 CM/MHz` S-mode, **`6.8475 CoreMark`** /
  `0.136955 CM/MHz` M-mode)
  ([33-board-performance-baseline](experiments/33-board-performance-baseline.md)).

### Phase 11 — Unified 16 KiB Direct-Mapped L1 Cache v0 (`ingrid_cache_l1_v0`) (2026-12-30)
- **Spade unified L1 cache implementation & rename (`src/cache_l1_v0.spade`):**
  Replaced the pass-through `ingrid_cache_seam` internals with a **16 KiB
  direct-mapped, synchronous write-through, no-write-allocate unified L1 cache**
  (`512 sets × 32-byte lines`, zero posted write buffer) using portable
  `std::mem::simple_dual_port_ram` arrays (`1× 512×12` tag RAM + `4× 512×64`
  lane data RAMs) and a 512-bit valid FF bitmask for 1-cycle reset/invalidation,
  preserving the exact `#[no_mangle(all)]` entity boundary and Cyclone V
  `dirty_bank_mask[7:0]` ordering. Updated `PlatformMapConfig` in `build.py`
  (`HAS_CACHE_STORAGE = 1`, `SIZE_KIB = 16`, `WAYS = 1`, `HAS_WRITEBACK = 0`,
  `CAPS = 0x1A01_0010_050F_0001`), expanded the standalone cocotb suite to
  `10/10` tests (`sim/test/test_spade_cache_l1_v0.py`), renamed the module and
  entity from `cache_seam` / `ingrid_cache_seam` → `cache_l1_v0` /
  `ingrid_cache_l1_v0`, and updated living documentation
  ([DDR3 & L1 Cache](../features/ddr3-and-l1-cache.md)).
- **Cyclone V synthesis, live DE10-Nano acceptance & performance (`5d2c689`, 2026-12-30):**
  Closed 4-corner 50 MHz Quartus timing (`52.16 MHz` Slow 100 °C Fmax,
  `+0.827 ns` setup slack, `0.000` TNS, ASM checksum `0x03A48C63`, `12,742 ALMs`
  `30%`, `54 M10Ks` `10%` — exact `+17` M10Ks inferred as `altsyncram` Simple
  Dual Port, `0` MLABs). Deployed to live DE10-Nano (`boot.scr` zero-JTAG boot),
  verified `CAPS = 0x1a010010050f0001`, 11-stage `ddr-proof.bin`, S-mode
  `kernel.bin` + `ipc smoke`, and repeated `core reboot`, and measured
  **`16.1110 CoreMark`** (`2.372×` / `+137.2%` S-mode) and **`16.2724 CoreMark`**
  (`2.376×` / `+137.6%` M-mode, `0`-cycle spread across 3 reps), `7.00 CPI` on
  aligned ALU/Zbb loops (`2.33×`), `16.85 MiB/s` 16 KiB DDR3 read (`2.44×`),
  and `2.21×` end-to-end 32×256 B pipeline speedup
  ([34-l1-cache-v0-board-results](experiments/34-l1-cache-v0-board-results.md)).

### Phase 12 — Standalone RV64 Sv39 MMU Unit (`src/mmu.spade`) (2026-12-30)
- **Standalone Sv39 + Bare MMU (`src/mmu.spade`, `sim/test/test_spade_mmu.py`, `64b9885`..`abd6d85`):**
  Implemented `ingrid_spade_mmu` (with `ingrid_spade_mmu_dut` simulation
  boundary) supporting Bare / M-mode bypass (with `mstatus.MPRV` for data
  accesses), Sv39 canonical VA checks, 3-level radix-512 Svade page-table walks
  (4 KiB / 2 MiB / 1 GiB), shared-PMP PTE checks, 32-bit physical-address range
  checks with architectural PageFault-before-AccessFault priority, latency-≥-0
  PTW responses, and a 16-entry unified FF TLB (4-level balanced lookup tree,
  round-robin replacement, 1-cycle `SFENCE.VMA` across all 4 modes + propagated
  non-leaf `G` bit + superpage invalidation)
  ([Sv39 MMU](../core-overview/mmu-sv39.md),
  [35-sv39-mmu-architecture-and-contract](decisions/35-sv39-mmu-architecture-and-contract.md)).
- **Verification boundary:** Verified via Spade compile (`uv run ingrid build spade`),
  standalone Verilator cocotb contract suite (`test_spade_mmu`, `12/12` pass),
  and Python build-graph tests (`uv run pytest`). Not yet wired into
  `ingrid_spade_core`, synthesized in Quartus, or run on DE10-Nano hardware.

### Phase 13 — RISC-V ISA Extensions Bundle (2026-12-30)
- **RISC-V `Zicbom` (v1.0) cache-block management (`src/decode.spade`, `src/csr.spade`, `src/main.spade`, `src/cache_l1_v0.spade`, `ingrid_spade_core_wrapper.sv`):**
  Implemented ratified **RISC-V `Zicbom` v1.0** (`cbo.inval`, `cbo.clean`,
  `cbo.flush` on fixed 32-byte blocks; `cbo.zero` / `Zicboz` explicitly traps
  Illegal Instruction cause 2), MRW `menvcfg` (`0x30A`) and SRW `senvcfg`
  (`0x10A`) with `CBIE[5:4]` WARL (`10 -> 00`, `01` flush override) and
  `CBCFE[6]` M/S/U privilege gating, pre-bus `CboCheck` across all 8 × 4-byte
  PMP granules (`R || W`, Store/AMO Access Fault cause 7 with exact unmasked
  `rs1` in `mtval`/`stval` on high-64b, PMP, or non-RAM `!amo_allowed` MMIO
  faults), core-local `Zalrsc` reservation clearing on `cbo.*`, targeted
  4-phase single-line invalidation (`inval_line_req/addr/ack`) in
  `ingrid_cache_l1_v0` (preserving tag mismatches with zero DDR traffic), and
  wrapper DDR/BRAM dispatch (`cbo.inval` targeted L1 inval, `cbo.clean` DDR
  bank-drain barrier keeping L1 hits valid, `cbo.flush` bank-drain + targeted
  L1 inval).
- **RV64 `Zba` (8 ops) + `Zbs` (8 ops) bit-manipulation (`src/common.spade`, `src/decode.spade`, `src/bitmanip.spade`):**
  Extended `BitManipOp`, `DecodedInstruction::decode`, and `ingrid_bitmanip`
  (purely on registered `prepared` operands in `Compute`, with zero changes to
  the `state -> PMP -> writeback -> regfile` path) to implement all 8 RV64
  `Zba` address-generation instructions (`add.uw`/`zext.w`, `sh1add`, `sh2add`,
  `sh3add`, `sh1add.uw`, `sh2add.uw`, `sh3add.uw`, `slli.uw`) using one shared
  64-bit shift-and-add adder and sharing the 64-bit left shifter with `rol`,
  plus all 8 RV64 `Zbs` single-bit instructions (`bclr`/`bclri`, `bext`/`bexti`,
  `binv`/`binvi`, `bset`/`bseti`) sharing the 64-bit right shifter with `ror`.
  `Zbc` (`clmul*`) and non-matching neighboring encodings continue to trap
  Illegal Instruction (cause 2).
- **No-op hint extensions (`Zihintntl`, `Zicbop`, `Zihintpause`):**
  Decoded exact `Zihintpause` `PAUSE` (`0x0100000F`) in `src/decode.spade` as a
  non-ordering ALU NOP (`InstructionKind::Alu`, `AluOp::ADD`, `0 + 0 -> x0`,
  `writes_rd = false`) so spinlocks never assert `order_req` or trigger the
  5-slave low-bus + 8-bank SDRAM ordering barrier, while preserving full
  ordering `Fence` semantics on all other `MISC-MEM` `funct3 = 000` encodings.
  Verified and advertised `Zihintntl` (`ntl.{p1,pall,s1,all}` and 16-bit `Zca`
  `c.ntl.{p1,pall,s1,all}` via `src/decompress.spade`), `Zicbop`
  (`prefetch.{i,r,w}` with zero bus accesses and zero traps on unmapped,
  high-64-bit, MMIO, or PMP-denied addresses across M/S/U modes), and
  `Zihintpause`.
- **`Zifencei` (`FENCE.I` v2.0) & RV64 `Zcb` (v1.0):**
  Implemented `FENCE.I` (`InstructionKind::FenceI`, `imm12`/`rs1`/`rd` ignored,
  legal in M/S/U modes, clears `Zalrsc` reservation) wired through a dedicated
  `fence_i_req` sideband port to `ingrid_spade_core_wrapper` so every `FENCE.I`
  executes the five low-bus write-commit barriers, Cyclone V DDR dirty-bank
  drain, and 1-cycle `ingrid_cache_l1_v0` invalidation (`inval_req`/`inval_ack`)
  for coherent self-modifying code across both BRAM and DDR3. Added all 12 RV64
  `Zcb` compressed instructions (`c.lbu`, `c.lhu`, `c.lh`, `c.sb`, `c.sh`,
  `c.mul`, `c.zext.b`, `c.sext.b`, `c.zext.h`, `c.sext.h`, `c.zext.w` →
  `ADD.UW` via `Zba`, `c.not`) inside `src/decompress.spade`.
- **`Zimop` v1.0, `Zcmop` v1.0 & hardwired-zero `Zihpm` v0 (`src/`):**
  Added 32-bit `Zimop` (`MOP.R.0..31` and `MOP.RR.0..7` in `SYSTEM`
  `funct3 = 100`, writing `0` to `rd` in M/S/U via the ALU ADD path while
  keeping all other `SYSTEM` `funct3 = 100` encodings illegal), 16-bit `Zcmop`
  (`C.MOP.{1,3,5,7,9,11,13,15}` = `0x6081..0x6781` expanding to canonical NOP
  `addi x0, x0, 0` without modifying `x{n}`, while keeping `C.LUI x0, 0`,
  `C.ADDI16SP 0`, even `rd`, and `rd >= 16` `imm6 = 0` illegal), and
  hardwired-zero `Zihpm` v0 (`mhpmevent3..31`, `mhpmcounter3..31`, and
  `hpmcounter3..31` explicitly mapped to hardwired `0` with `mcounteren[31:3]`/
  `scounteren[31:3]`/`mcountinhibit[31:3]` kept WARL-0 per the RISC-V
  Privileged Spec, plus the hardware-grounded
  [Future Real Performance Counters Roadmap](../core-overview/csr-and-traps.md#7-future-real-performance-counters-roadmap)).

### Phase 14 — Critical-Path Timing Fix (`sc_failed_r`) & MMU / Memory Semantics Docs (2026-12-31)
- **PMP-to-regfile critical-path fix (`1065b31`):** Added `sc_failed_r` in
  `src/main.spade` to latch failed Store-Conditional reservation-miss status in
  `DataRequest` and commit `rd = 1`, `pc + len`, `minstret`, and reservation
  clear in `AtomicOrderAfter` on `order_ack` (zero extra cycles), removing the
  ~6 ns `shared_pmp_ok -> sc_fail_commit -> writeback -> regfile_0|regs[*]`
  path that caused a `-0.033 ns` (`49.92 MHz`) Slow −40 °C setup violation
  under Cyclone V placement seed variation.
- **Living docs, immutable records & `AGENTS.md` policy:** Added dedicated
  living documentation for the standalone Sv39 MMU
  ([Sv39 MMU](../core-overview/mmu-sv39.md)) and the unified memory model &
  coherence architecture
  ([Memory Model & Coherence](../architecture/memory-model-and-coherence.md)),
  recorded the standalone Sv39 MMU architecture/contract decision
  ([35-sv39-mmu-architecture-and-contract](decisions/35-sv39-mmu-architecture-and-contract.md))
  and Phase 10–13 memory/cache/50 MHz timing engineering lessons
  ([36-memory-cache-and-50mhz-timing-lessons](experiments/36-memory-cache-and-50mhz-timing-lessons.md)),
  and updated `AGENTS.md` to enforce continuous living-doc maintenance,
  dedicated docs for nontrivial features, immutable lessons capture, and
  accurate platform/scope boundaries.

### Phase 15 — Build, Simulation & Test Workflow Performance (2026-12-31)
- **Shared Verilator DUT builds:** one `VERILATOR_BUILD` edge per unique
  `(dut, parameters, source set, build flags)` builds
  `sim_build/<dut>__<hash>__verilator/<dut>` once (pool `verilator_build`,
  depth 2; bounded CLI Ninja jobs ≤ 6) and every `COCOTB_RUN` edge runs
  run-only in an isolated work dir, eliminating the 14× `ingrid_spade_core`
  and 8× `ingrid_boot_slice_sim` recompiles. Short DUTs compile with `-O1`,
  long SoC DUTs keep `-O2`; `ccache` is auto-wired through `OBJCACHE`.
- **Simulation tail:** boot-slice and restart benches use GPI `Clock` +
  event-driven idle-waiting BFMs; UART-heavy suites use `UART_BAUD_DIVISOR=1`
  with bench timing derived from the parameter; long test modules split into
  parallel `COCOTB_TEST_FILTER` edges; the pre-existing umode-payload `.map`
  input race was declared in `test_inputs`.
- **QSys content-hash staging:** `QSYS_STAGE` (`pybuild.qsys_ops` +
  `pybuild.qsys_stage`) stages inputs with content-preserving writes and a
  digest stamp (`restat = 1`), so mtime-only git churn skips
  `qsys-generate` while real content edits still regenerate.
- **Portable Spade compiler cache:** `pybuild.spade_ops` caches the pinned
  `spadec` in the XDG/override cache keyed by `swim.toml`/`swim.lock` +
  platform (fresh worktree cache hit ~3 s vs ~100–190 s cold; opt out with
  `INGRID_SPADE_NO_CACHE=1`).
- On this host, `test-spade-verilator` dropped from 821 s to 190 s (all 247
  tests actually executed and passing), `test-smoke-verilator` from 28 s to
  16 s, and the incremental rebuild after touching `src/main.spade` from
  911 s to 128 s; a mtime-only QSys input bump skips `qsys-generate`.

### Phase 16 — Sv39 MMU Core Integration, SiFive PLIC, OpenSBI v1.6 & Live DE10-Nano Bring-Up (2026-12-31)
- **Live Sv39 MMU + SiFive PLIC + OpenSBI v1.6 + S-mode Zig kernel (`c44bfc2`):**
  Integrated the hardware Sv39 MMU (`src/mmu.spade`) into `src/main.spade`,
  added the standard SiFive PLIC (`0x0C00_0000`, 4 sources, Contexts 0/1) with
  direct M/S external interrupts, wired the triple-stage OpenSBI v1.6
  (`fw_jump.bin` @ `0x8000_0000`, `ingrid.dtb` @ `0x801F_0000`,
  `kernel-opensbi.bin` @ `0x8020_0000`) boot chain, and activated live
  `frame_alloc` + hardware Sv39 paging (`satp = 0x8000000000080040`) inside the
  S-mode Zig kernel.
- **50 MHz 4-corner PVT timing closure & live DE10-Nano + Pi Zero 2 W silicon
  bring-up:** Closed timing across all 4 Cyclone V corners (`Slow 100C`:
  `50.63 MHz`, `+0.250 ns`; `Slow -40C`: `50.34 MHz`, `+0.136 ns`;
  `TNS = 0.000 ns` everywhere; `14,242 ALMs (34%)`, `54 M10Ks (10%)`, ASM
  checksum `0x03DE433E`) and verified zero-JTAG U-Boot RBF load, verbatim
  OpenSBI v1.6 → `DBCN` → FDT → `frame_alloc` → live Sv39 `satp` → PLIC Context
  1 `SEIP` (UART RX Source 2 & Mailbox IPC v2 Source 1 + GIC SPI `43`),
  repeatable staged warm reboot with `0x83F0_0000` DDR3 canary persistence, and
  legacy `--mode m`/`--mode s` backward compatibility on live hardware
  ([37-sv39-plic-opensbi-board-bringup](bringup-log/37-sv39-plic-opensbi-board-bringup.md)).

### Phase 17 — RISC-V `Zicboz` (v1.0) & `Zicond` (v1.0) Extensions (2026-12-31)
- **`Zicond` v1.0 (`src/common.spade`, `src/alu.spade`, `src/decode.spade`):**
  Appended `AluOp::CZERO_EQZ` and `AluOp::CZERO_NEZ` and decoded `czero.eqz`
  (`OP`, `funct7=0x07`, `funct3=5`) and `czero.nez` (`OP`, `funct7=0x07`,
  `funct3=7`) in `Compute` on registered `prepared` operands while keeping
  reserved `OP` `funct3` neighbors and `OP-32` `funct7=0x07` Illegal.
- **`Zicboz` v1.0 (`src/common.spade`, `src/decode.spade`, `src/csr.spade`,
  `src/main.spade`):** Decoded `cbo.zero` (`MISC-MEM`, `funct3=2`, `rd=0`,
  `imm12=0x004` → `CboOp::Zero`), enabled RW `CBZE[7]` in `menvcfg` (`0x30A`)
  and `senvcfg` (`0x10A`) with M/S/U privilege gating, translated `cbo.zero`
  as `MmuAccess::Store` under Sv39 (`W+A+D`, `SUM`, `MPRV`, Store Page Fault
  cause 15 with exact unmasked `rs1` in `mtval`/`stval`), enforced
  `PmpAccess::Store` (`W=1`) across all 8 × 4-byte block granules plus RAM-only
  `amo_allowed` pre-bus (Store Access Fault cause 7 with zero memory writes),
  and added `CboZeroRequest`/`CboZeroResponse` to issue 4 sequential 64-bit
  aligned `SD 0` (`byteenable=0xFF`) writes across `[pa & ~31, (pa & ~31) + 32)`
  (updating L1 on hit, no-write-allocate write-through on DDR miss, auto-drain
  on BRAM, non-interruptible, clearing `Zalrsc` reservation, retiring `minstret`
  once).
- **DTB, ISA audit & verification (`pybuild/config/platform_map.py`,
  `pybuild/mapgen.py`, `sw/tools/check_rv64i.py`, `sw/tools/elf_views.py`):**
  Advertised `zicboz` and `zicond` in `cpu_isa_string` plus
  `riscv,cbom-block-size = <32>` and `riscv,cboz-block-size = <32>` in
  `ingrid.dts`; verified via `pytest` (`517` passed), full `ingrid test spade`
  under Verilator (`47/47` test targets including `test_spade_alu`,
  `test_spade_decode`, `test_spade_csr`, `test_ingrid_spade_zicond` 3/3 with
  QEMU differential, `test_ingrid_spade_zicboz` 6/6 with Sv39/PMP/CBZE/QEMU
  differential, `test_ingrid_spade_zicbom` 5/5, and
  `test_ingrid_ddr_wrapper::test_zicboz_ddr3_l1_hit_miss_bram_and_mmio_faults`),
  and clean `ingrid build docs`. (Simulation and host verification; no DE10-Nano
  hardware run in this change.)

### Phase 18 — Buildroot RV64IMAC Linux 6.12 LTS Live DE10-Nano Bring-Up (2026-12-31)
- **Buildroot `2026.02.3` LTS + Linux `6.12.91` LTS external tree
  (`platform/linux-rv64/`, `build.py`, `pybuild/`):** Added pinned Buildroot
  source checkout (`679b9ead7620`), `br2-external` configuration targeting
  strict soft-float `RV64IMAC`/`lp64` static `musl` BusyBox + embedded gzip
  initramfs (`CONFIG_FPU=n`, `CONFIG_VECTOR=n`, `CONFIG_SMP=n`,
  `CONFIG_HZ_100=y`, `CONFIG_NONPORTABLE=y`, `CONFIG_HVC_RISCV_SBI=y`,
  `CONFIG_SERIAL_EARLYCON_RISCV_SBI=y`, `CONFIG_STRICT_KERNEL_RWX=n`),
  dedicated `c44bfc2`-safe Linux DTB generator (`gen_linux_dts.py` omitting
  `zicboz`/`zicond`), static ELF/DTB/Image auditor (`audit_linux_rv64.py`), and
  Ninja target `uv run ingrid build linux-rv64`.
- **Verified across static audit, Verilator `hps-sim`, and live DE10-Nano +
  Pi Zero 2 W silicon (`c44bfc2` bitstream, zero Quartus recompile):**
  Produced a `2.59 MiB` (`2,712,552 B`) `Image` with `0` FP/V/`Zicboz`/`Zicond`
  instructions across `vmlinux` (`495,853` insns) and `busybox` (`216,544`
  insns), verified OpenSBI v1.6 → Linux `earlycon: sbi0` handoff in Verilator
  `ingrid_fabric_sim` (`0` DDR violations), and booted live DE10-Nano hardware
  to an interactive U-mode BusyBox `/bin/sh` prompt over `/dev/serial0` in
  `20.1 s` (`57 MiB` free RAM, zero `ingrid_cache_ctrl` errors, verbatim
  `uname -a`, `/proc/cpuinfo`, `free -m`, `/proc/interrupts`, `/proc/cmdline`,
  `ls /`)
  ([linux-rv64-bringup](../getting-started/linux-rv64-bringup.md),
  [38-buildroot-linux-rv64-board-bringup](bringup-log/38-buildroot-linux-rv64-board-bringup.md)).

### Phase 19 — Cyclone V Sv39 Core Fmax Optimization (`> 60 MHz` All Slow Corners, Zero CPI Penalty) (2026-12-31)
- **Unified 29-bit shared-comparator PMP, pre-registered PMP inputs, `DataMisalignPmp`, `trap_*_r` decoupling, and CSR `commit_value` constant-folding (`src/pmp.spade`, `src/mmu.spade`, `src/csr.spade`, `src/main.spade`):**
  Replaced the 3× duplicated 30-bit PMP matcher (`1,428.8 ALMs`) with
  `pmp_access_allowed_pa32` (`529.9 ALMs`, `8 × 29-bit` carry-chain `<`/shared
  TOR comparators covering aligned `g0` and `g0 | 1` with zero 30-bit granule
  adders), added `CoreState::DataMisalignPmp` (index `26`) for trap-only
  misaligned multi-granule PMP scans, pre-registered PMP inputs behind a 1-LUT
  `in_mmu_translate_r` mux, decoupled `trap_{cause,tval,epc}_r` from
  `shared_pmp_ok`, and fixed `src/csr.spade`'s dead `commit_value` `else`
  branch so `csr_commit = false` constant-folds out the 131-CSR read mux from
  `pmp_napot_high_mask30`.
- **Synchronous M10K register file & 2-level balanced writeback (`src/regfile.spade`, `src/main.spade`):**
  Added `regfile_sync` using two mirrored `32 × 64` `simple_dual_port_ram`
  banks (`+4 M10Ks`, `4,096` bits, `0` MLABs), a 32-bit `written_mask` FF for
  1-cycle reset and `x0 == 0`, read addresses driven during
  `FetchResponse`/`FetchHiResponse` (zero extra cycles), a Quartus-pruned
  async debug shadow array, and a 2-level balanced writeback mux replacing the
  9-deep serial priority chain.
- **Measured Cyclone V 4-corner 50 MHz STA & verification:** Raised `divclk`
  Fmax from `51.79` → **`62.13 MHz`** (`+3.904 ns` setup slack) at Slow
  `−40 °C` and `52.22` → **`60.76 MHz`** (`+3.542 ns`) at Slow `100 °C`
  (`TNS = 0.000 ns` all 4 corners, ASM `0x03A1C93A`), while cutting design
  resources by **`−1,967 ALMs`** (`14,310 -> 12,343`, `29%`) and
  **`−2,056` registers** (`13,758 -> 11,702`) with **`0.00%` CPI penalty**.
  Verified via full Verilator cocotb (`80/80` + `12/12` U-mode/PMP), `pytest`
  (`527` passed), Verilator ↔ Rust `hps-sim` E2E (`10/10` incl. OpenSBI v1.6 →
  Sv39 Zig kernel + `2/2` CLI), 4-corner Quartus STA, and 0-warning Sphinx
  docs build ([39-sv39-fmax-optimization](experiments/39-sv39-fmax-optimization.md)).
  *(Simulation and Quartus STA verification; live DE10-Nano silicon run
  remains a separate supervised hardware step.)*

### Phase 20 — 80 MHz Core Fmax Optimization, Variable-Mode HDMI + Loadable M10K Font RAM & Live DE10-Nano Benchmarks (2026-12-31 – 2027-01-01)
- **3-iteration core Fmax campaign (`50 → 65 → 75 → 80 MHz`, `74792e9 → 4e916fe → 24b4d5c → 1ddc25e`):**
  Added dedicated fast `addr_sum`, pre-registered `pc_plus_4_r`, opcode-fast
  `Execute` operand/regfile prep, unified radix-4 `ingrid_alu_core` (`−61.5%`
  ALMs) and `ingrid_bitmanip_core` (`−25.1%` ALMs), 2-stage pipelined 12-DSP
  `ingrid_multiplier` (`+1` cycle on `MUL*` only, `91–94 MHz`), flat 4×4
  `tlb_lookup` mux + direct `pmp_core_g_r` PTW shadow, pre-registered
  `ingrid_spade_memory_core` with raw 64-bit capture + 2-stage `load_result`
  mux, un-wrapped `regfile_sync_scalar`, and parallel `decode.spade` legality
  predicates. Raised `PlatformMapConfig.core_clock_hz` to **`80_000_000` Hz**
  (UART divisor `43`) and tightened `clk_0 ↔ core_pll` SDC `set_max_delay`
  bounds to `12.0 ns`.
- **Integrated variable-mode HDMI + 4 KiB M10K Video Font RAM (`ff758dc`, `1ddc25e`):**
  Added dual-clock 4 KiB M10K `u_font_ram` (`0x0002_4000..0x0002_4FFF`, 4
  M10Ks, native 8×16 ASCII/CP437 MIF), programmable `MODE_TIMING_H/V/CONFIG/PRESET`
  CSRs (`0x0002_0500..0x0002_05FF`), `altera_pll_reconfig` (`0x0002_0600..0x0002_06FF`)
  attached to Fractional-N `hdmi_pll` (`CAPS = 0x7D0001`), and fixed the
  Fractional-N `hdmi_pll` SDC wildcard (`{*hdmi_pll*divclk}`).
- **4-corner Quartus STA, 100% E2E sim & live DE10-Nano silicon results (`1ddc25e`, ASM `0x04B0F110`):**
  Closed **`80.0 MHz`** across all 4 corners (`81.87 MHz` Slow `100 °C` /
  `82.22 MHz` Slow `−40 °C`, `TNS = 0.000 ns`, core `−806 ALMs`), closed
  `hdmi_pll` at `92.33 / 90.68 MHz`, passed `535` pytest + `61/61` (`290/290`)
  Spade cocotb + `10/10` QSys restart torture + `13/13` Rust↔Verilator
  `hps-sim` E2E, measured **`79.989641 MHz`** physical core clock on live
  DE10-Nano silicon, and achieved **`25.6973` S-mode / `25.9539` M-mode
  official EEMBC CoreMark `v1.02`** (**`1.595×`** vs 50 MHz L1 cache,
  **`3.784×`** vs 50 MHz uncached, `1`-cycle spread across 1.245B cycles) with
  `0/60` custom-suite checksum mismatches and `0` L1 cache errors
  ([40-80mhz-fmax-pll-and-live-board-bench](experiments/40-80mhz-fmax-pll-and-live-board-bench.md)).

### Phase 21 — RISC-V `Svvptc` v1.0 Advertisement & Cocotb Verification (2027-01-01)
- **Zero-RTL-edit compliance audit (`src/mmu.spade`, `src/main.spade`):**
  Audited `ingrid_spade_mmu` and `ingrid_spade_core` against ratified RISC-V
  `Svvptc` v1.0: `src/mmu.spade` installs only non-faulting leaves (`tlb_install = is_ptw_decode && ptw_decode_ok`), contains no non-leaf page-walk cache
  (every TLB miss walks L2 → L1 → L0 fresh from `satp.PPN`), and inherits
  immediate store-to-PTW visibility from the sequential in-order core over the
  unified write-through L1/Avalon bus. Confirmed the architectural boundary:
  cached valid leaves (`V=1, A=1, D=0 -> D=1` or permission upgrades) still
  hit the TLB and require `SFENCE.VMA`.
- **Canonical ISA & DTB advertisement (`pybuild/config/platform_map.py`,
  `sw/tools/check_rv64i.py`, `tests/test_opensbi_dtb.py`,
  `tests/test_linux_rv64.py`):**
  Appended `"svvptc"` to `PlatformMapConfig.cpu_isa_extensions` and `_svvptc`
  to `cpu_isa_string` (propagating automatically to `ingrid.dts` and
  `ingrid-linux.dts`), updated ELF mapping-symbol regexes in `check_rv64i.py`,
  and updated host DTB/ISA assertions.
- **Standalone & whole-core cocotb verification (`sim/test/test_spade_mmu.py`,
  `sim/test/test_ingrid_spade_sv39.py`):**
  Added `test_svvptc_invalid_to_valid_without_sfence` (zero-`SFENCE.VMA`
  L2/L1/L0 `V=0 -> V=1` for 4 KiB / 2 MiB / 1 GiB + non-leaf pointers in S & U
  modes across Fetch/Load/Store, malformed/PBMT-invalid/Svade `A=0` → valid
  recovery, plus negative boundary checks proving cached `V=1, D=0 -> D=1` and
  RO → RW upgrades still require `SFENCE.VMA`) and whole-core
  `sv39_svvptc_v0_to_v1_no_sfence_in_smode_and_umode` (S-mode demand-paging
  fault handler populating L2/L1/L0 `V=0 -> V=1` in DDR3 and returning via
  `sret` with zero `sfence.vma` for Fetch/Load/Store in S & U modes).
  Verified via `uv run pytest` (`531` passed, `16` skipped), Verilator cocotb
  (`test_spade_mmu` `14/14`, `test_ingrid_spade_sv39` `8/8`,
  `test_ingrid_spade_sstc` `6/6`, `test_spade_csr` `17/17`), and 0-warning
  Sphinx docs build (`uv run --group docs ingrid build docs`). *(Host and
  Verilator simulation verification; zero RTL changes; live DE10-Nano silicon
  re-bring-up remains an explicit operator step.)*

### Phase 22 — Spike Tandem Lockstep Co-Simulation Addon (`hps-sim-cosim`) with Variable-Mode HDMI/Font/PLL & PLIC Shadows and Svpbmt/Sstc Lockstep (2026-12-31 – 2027-01-01)
- **RVFI-lite commit/trap tap (`src/main.spade`):** `ingrid_spade_core` exports
  a simulation-only observation bundle (`rvfi_valid`/`rvfi_trap`/`rvfi_intr`,
  `pc`/`next_pc`, raw `insn` + length, `rd` write enable/index/value,
  privilege, trap `cause`/`tval`/`epc`/delegation, memory access metadata,
  observation-only `rvfi_fetch_addr`/`rvfi_fetch_addr_plus_2` history registers
  for page-straddling Sv39 fetches, and a live CSR snapshot including Sstc
  `stimecmp`). `ingrid_spade_core_wrapper` leaves the bundle unconnected
  (`ingrid_spade_core_hw.tcl` and QSys synthesis boundary are unchanged, so
  Quartus trims it with zero Fmax impact). `ingrid_fabric_sim_top.sv` taps it
  hierarchically alongside `rvfi_mtime`, stores the 32 KiB BRAM as a
  byte-addressed array for zero-copy Spike `addr_to_mem` backing, and exports
  HDMI/PLIC bus/state/IRQ observations.
- **Opt-in Spike addon & provisioning (`sim/verilator/spike_cosim.{hpp,cpp}`,
  `toolchain/install-spike.sh`, `pybuild/`):** pins upstream `riscv-isa-sim`
  commit `7d673bdd2582a39e39d128167c80d0e068124f5d` into `toolchain/spike-<pin>`
  (and `/opt/spike` in `Containerfile.oss`) behind optional `ToolId.SPIKE` and
  separate `build/sim/verilator-hps-cosim/` targets (`hps-sim-cosim`,
  `test-hps-sim-cosim`, additive `OP_GET_COSIM_STATS` IPC query, and
  `--cosim-inject-mismatch` negative self-test). Baseline `hps-sim`,
  `test hps-sim`, and `lint cpp` never require Spike.
- **Independent HDMI (CSR/Mode/PLL/Font/Cell RAM) & PLIC shadow models:**
  models the full 512-byte `ingrid_hdmi_ctrl` register map (including dynamic
  `GEOMETRY`, `MODE_TIMING_H/V/CONFIG/PRESET`, `CAPS=0x7D0001`,
  `pll_locked_sync`-gated VSYNC commit handshake, and frozen ADV7513 I2C mode
  CDC), behavioral `altera_pll_reconfig` (`0x20600`), 4 KiB M10K Font RAM
  (`0x24000`, initialized from canonical `pybuild/hdmi_font.py` via
  `INGRID_HDMI_DEFAULT_FONT_WORDS`), 32 KiB Cell RAM (`0x28000`), and 4-source
  `ingrid_plic` (`0x0C00_0000`) with strict pre-edge bus/read-data checks,
  post-edge state/IRQ checks every core cycle, and exact-address/length Spike
  retirement overrides (excluding wrapper `bus_gated` barrier reads).
- **Bare/Sv39, Svpbmt v1.0, Sstc v1.0 & WARL reconciliation:** configures Spike
  with `svpbmt` + `sstc`, Sv39/`ASIDLEN=0`, full old `satp` preservation on
  unsupported mode writes, `menvcfg` (`CBIE`/`CBCFE`/`CBZE`/`PBMTE`/`STCE`) and
  `senvcfg` WARL masks, `stimecmp` (`0x14D`) + live `rvfi_mtime` sync for
  direct Sstc `STIP` (including RO `mip.STIP` checks when `STCE=1`), pruned
  132-CSR map, `misa`/ID constants, `medeleg` bit 0, 30-bit `pmpaddr`, and
  hardwired-zero Zihpm counters.
- **Verification (`4ef3cf3` base):** `uv run ingrid build hps-sim` and
  `uv run ingrid build hps-sim-cosim` clean; `uv run ingrid lint cpp` clean
  (strict C++20 warnings, `clang-tidy` baseline + cosim, `clang-format`);
  `uv run pytest` **553 passed, 7 skipped** (0 failed); baseline
  `uv run ingrid test hps-sim` **13/13 `verilator_e2e` + 2/2
  `verilator_cli_e2e`** passed; Spike cosim `uv run ingrid test hps-sim-cosim`
  **13/13 `verilator_e2e` + 2/2 `verilator_cli_e2e`** passed with zero
  architectural mismatches (including full OpenSBI v1.6 + BRAM console +
  `ingrid.dtb` with `svvptc` → S-mode Sv39 Zig kernel + PLIC Context 1 SEIP +
  warm reboot, variable-mode HDMI 480p60 + 4 KiB Font RAM + `altera_pll_reconfig`
  + warm restart, Sstc `stimecmp` / direct `STIP` + Svpbmt NC/IO/reserved-fault
  S-mode lockstep, and `--cosim-inject-mismatch` negative self-test);
  `uv run --group docs ingrid build docs` clean (**0 warnings**).
  *(Simulation and host verification only; no Quartus synthesis/Fmax run,
  DE10-Nano hardware boot, or SD-card write is claimed.)*

### Phase 23 — Linux 6.12 ISA Sync, Native Interrupt-Driven `ingrid_uart` (`/dev/ttyING0`, PLIC Source 2) & Spike `Svvptc` Lockstep Verification (2027-01-01)
- **Linux 6.12 Kconfig ISA sync (`platform/linux-rv64/board/ingrid/linux-6.12.config`):**
  Enabled all Linux 6.12 Kconfig toggles matching the implemented Ingrid RTL
  ISA (`CONFIG_RISCV_ISA_ZBA=y`, `CONFIG_RISCV_ISA_ZBB=y`,
  `CONFIG_RISCV_ISA_ZICBOM=y` with `CONFIG_RISCV_DMA_NONCOHERENT=y`,
  `CONFIG_RISCV_ISA_ZICBOZ=y`, `CONFIG_RISCV_ISA_SVPBMT=y`) while keeping
  `F`/`D`/`V`/`SMP`/`Zbc`/`Svnapot`/`Zawrs`/`VENDOR_EXT_ANDES` off and
  documenting that `Svvptc`, `Zicond`, `Sstc`, `Zbs`, and `Zcb` have no
  separate Linux 6.12 Kconfig symbol and are auto-detected at boot from DT
  `riscv,isa-extensions`.
- **Native interrupt-driven `ingrid_uart` Linux serial driver (`platform/linux-rv64/board/ingrid/patches/linux/0001-tty-serial-add-ingrid-uart.patch`):**
  Added built-in `drivers/tty/serial/ingrid_uart.c` (`CONFIG_SERIAL_INGRID_UART=y`,
  `CONFIG_SERIAL_INGRID_UART_CONSOLE=y`, `/dev/ttyING0`, matching existing
  `compatible = "ingrid,uart-v1"` and `"ingrid,uart"` with zero RTL or OpenSBI
  changes). Implements `OF_EARLYCON_DECLARE` / `EARLYCON_DECLARE`,
  level-sensitive PLIC Source 2 RX/error interrupt handling (W1C `IRQ_CLEAR`
  followed by bounded RX FIFO drain before PLIC complete), and `hrtimer`-paced
  (`500 µs`) depth-8 TX refill using Linux 6.12 `tport->xmit_fifo`
  (`uart_fifo_get`) while always checking `STATUS.TX_SPACE` before writing
  `DATA` (avoiding Avalon `s_waitrequest` bus stalls). Retained
  `CONFIG_HVC_RISCV_SBI=y` + `CONFIG_SERIAL_EARLYCON_RISCV_SBI=y` so
  `console=hvc0` (HPS shared-BRAM console) remains selectable via DTB
  (`gen_linux_dts.py --console hvc0`) without rebuilding `Image`.
- **Buildroot patch wiring, incremental patch-hash invalidation, DTS/init & audit
  (`platform/linux-rv64/`, `build.py`, `tests/test_linux_rv64.py`):**
  Wired `BR2_LINUX_KERNEL_PATCH` in `ingrid_rv64imac_defconfig`, declared the
  patch in `build.py` `linux_rv64.inputs`, added SHA-256 patch-hash tracking
  in `build_linux_rv64.py` (`linux-dirclean` when `patches/linux/*` changes),
  updated `gen_linux_dts.py` (`--console ttyING0` default, `--console hvc0`
  alternate) and `rootfs_overlay/init` (auto-attaches to active `console=`
  device), and extended `audit_linux_rv64.py` (`audit_dtb()` checks `zba`,
  `zbb`, `zbs`, `zicbom`, `zicboz`, `zicond`, `sstc`, `svpbmt`, `svvptc`,
  `riscv,cbom-block-size`, `riscv,cboz-block-size`; `scan_elf_isa()` counts
  `zba`/`zbb`/`zbs` alongside `zicboz`/`zicond`/`zicbom`/`sstc`).
- **Spike `Svvptc` & full Linux `ttyING0` PLIC Source 2 lockstep verification
  (`sim/verilator/spike_cosim.cpp`, `hps/ingrid-hps/tests/verilator_e2e.rs`):**
  Appended `_svvptc` to Spike's `kIsaString` (accepted by pinned Spike
  `7d673bdd2582`), added fast `e2e_svvptc_v0_to_v1_no_sfence_smode_lockstep`
  (S-mode `V=0 -> V=1` fault recovery with zero `sfence.vma`), and added
  artifact/env-gated `e2e_linux_rv64_tty_ing0_earlycon_console_and_rx_irq`.
- **Verified results (static audit + host tests + Verilator baseline & Spike
  lockstep cosim; zero RTL edits; live DE10-Nano silicon re-bring-up remains
  an explicit operator step):**
  - `uv run ingrid build linux-rv64`: **`Linux RV64IMAC audit: PASS`** —
    `Image` `11,986,584 B` (`11.43 MiB`, `50.37 MiB` free DDR3),
    `ingrid-linux.dtb` `2,142 B` (incl. `svvptc` + `console=ttyING0`),
    `vmlinux` `fp_vec=0` (`zbb=178`, `zicboz=16`, `zicbom=5`, `sstc=2`),
    `busybox` + `58` target ELFs incl. `python3` all soft-float with
    `fp_vec=0`; `ingrid_uart.c` compiled with 0 warnings.
  - `uv run ingrid lint cpp`: **PASS**; `uv run pytest`: **PASS**;
    `uv run --group docs ingrid build docs`: **PASS (0 warnings)**.
  - `uv run ingrid test hps-sim` & `uv run ingrid test hps-sim-cosim`:
    **15/15 `verilator_e2e` + 2/2 `verilator_cli_e2e` PASS** (0 Spike
    mismatches, incl. `e2e_svvptc_v0_to_v1_no_sfence_smode_lockstep`).
  - Live Linux 6.12 `ttyING0` + PLIC Source 2 RX IRQ boot under Spike lockstep
    `ingrid_fabric_sim --cosim`: verified verbatim `OpenSBI v1.6` →
    `earlycon: ingrid_uart0 at MMIO 0x0000000000020100` →
    `riscv-timer: Timer interrupt in S-mode is available via sstc extension` →
    `20100.uart: ttyING0 at MMIO 0x20100 (irq = 1, base_baud = 5000000) is a Ingrid UART` →
    `printk: legacy console [ttyING0] enabled` → `/init` on `/dev/ttyING0` →
    interactive `ingrid-rv64:~# cat /proc/interrupts` reporting
    `1: 24 SiFive PLIC 2 Edge ingrid_uart` with **0 Spike mismatches**.

---

## Legacy Document ID lookup (`docs/01`–`docs/29`)

Code comments, test docstrings, and commit messages may refer to documents by
their original numbered path (for example `docs/19 §6.4` or `docs/18 §9`).
Use this table to resolve any legacy reference:

| Legacy Path | Category | Current Location |
|---|---|---|
| `docs/01-audit-old-work.md` | History / Decision | [history/decisions/01-audit-old-work.md](decisions/01-audit-old-work.md) |
| `docs/02-toolchain-research.md` | History / Decision | [history/decisions/02-toolchain-research.md](decisions/02-toolchain-research.md) |
| `docs/03-manual-actions.md` | Getting Started | [getting-started/toolchain-setup.md](../getting-started/toolchain-setup.md) |
| `docs/04-repo-guide.md` | Getting Started | [getting-started/repo-layout.md](../getting-started/repo-layout.md) |
| `docs/05-hps-linux-notes.md` | Subsystem (HPS) | [subsystems/hps/linux-and-sd-image.md](../subsystems/hps/linux-and-sd-image.md) |
| `docs/06-build-system.md` | Getting Started | [getting-started/build-system.md](../getting-started/build-system.md) |
| `docs/07-rv64-architecture.md` | History (superseded by [System Overview](../architecture/system-overview.md)) | [history/decisions/07-rv64-architecture.md](decisions/07-rv64-architecture.md) |
| `docs/08-next-stage-sprint.md` | History / Decision | [history/decisions/08-next-stage-sprint.md](decisions/08-next-stage-sprint.md) |
| `docs/09-portable-avalon-verification.md` | Subsystem (RTL) | [subsystems/rtl/avalon-verification.md](../subsystems/rtl/avalon-verification.md) |
| `docs/10-platform-designer-baseline.md` | Subsystem (Platform Designer) | [subsystems/platform-designer/hps-platform-baseline.md](../subsystems/platform-designer/hps-platform-baseline.md) |
| `docs/11-dpram.md` | Subsystem (RTL) | [subsystems/rtl/dpram.md](../subsystems/rtl/dpram.md) |
| `docs/12-qsys-hps-evidence-ledger.md` | History / Decision | [history/decisions/12-qsys-hps-evidence-ledger.md](decisions/12-qsys-hps-evidence-ledger.md) |
| `docs/12-spade-workspace.md` | Subsystem (Spade Core) | [subsystems/spade-core/workspace-and-sim.md](../subsystems/spade-core/workspace-and-sim.md) |
| `docs/13-hps-ddr-source-audit.md` | History / Decision | [history/decisions/13-hps-ddr-source-audit.md](decisions/13-hps-ddr-source-audit.md) |
| `docs/14-ghrd-build.md` | Subsystem (Platform Designer) | [subsystems/platform-designer/ghrd-baseline.md](../subsystems/platform-designer/ghrd-baseline.md) |
| `docs/15-core-program-bringup.md` | History / Bring-up Log | [history/bringup-log/15-core-program-bringup.md](bringup-log/15-core-program-bringup.md) |
| `docs/16-spade-core-sv-fmax.md` | History / Experiment | [history/experiments/16-spade-core-sv-fmax.md](experiments/16-spade-core-sv-fmax.md) |
| `docs/17-registered-alu-inputs.md` | History / Experiment | [history/experiments/17-registered-alu-inputs.md](experiments/17-registered-alu-inputs.md) |
| `docs/18-m-mode-trap-mvp.md` | Subsystem (Spade Core) | [subsystems/spade-core/m-mode-traps.md](../subsystems/spade-core/m-mode-traps.md) |
| `docs/19-hps-boot-handoff.md` | Feature | [features/hps-boot-handoff.md](../features/hps-boot-handoff.md) |
| `docs/20-hps-boot-evidence.md` | History / Bring-up Log | [history/bringup-log/20-hps-boot-evidence.md](bringup-log/20-hps-boot-evidence.md) |
| `docs/21-de10-nano-bringup-status.md` | History / Bring-up Log | [history/bringup-log/21-de10-nano-bringup-status.md](bringup-log/21-de10-nano-bringup-status.md) |
| `docs/22-rust-payload-bringup.md` | History / Decision | [history/decisions/22-rust-payload-bringup.md](decisions/22-rust-payload-bringup.md) |
| `docs/23-uart.md` | Feature | [features/fabric-uart.md](../features/fabric-uart.md) |
| `docs/24-m-mode-fmax.md` | History / Experiment | [history/experiments/24-m-mode-fmax.md](experiments/24-m-mode-fmax.md) |
| `docs/25-hps-firmware-migration-baseline.md` | History / Decision | [history/decisions/25-hps-firmware-migration-baseline.md](decisions/25-hps-firmware-migration-baseline.md) |
| `docs/26-zig-firmware-tree.md` | Subsystem (Firmware) | [subsystems/firmware/zig-firmware.md](../subsystems/firmware/zig-firmware.md) |
| `docs/27-rv64-m-extension.md` | Subsystem (Spade Core) | [subsystems/spade-core/rv64m-extension.md](../subsystems/spade-core/rv64m-extension.md) |
| `docs/28-hps-uart-board-evidence.md` | History / Bring-up Log | [history/bringup-log/28-hps-uart-board-evidence.md](bringup-log/28-hps-uart-board-evidence.md) |
| `docs/29-clint-mtime-msip.md` | Feature | [features/clint.md](../features/clint.md) |
| `docs/core-slot-v0.md` | History / Decision | [history/decisions/core-slot-v0.md](decisions/core-slot-v0.md) |
