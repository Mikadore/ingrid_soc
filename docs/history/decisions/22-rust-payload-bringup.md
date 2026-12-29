# 22 — Bare-metal Rust payload bring-up for the Ingrid RV64 core

> **Migration status (2026-12-26).** This document remains the historical
> record of the Rust payload bring-up. The Rust project under `sw/rust-payload/`
> was migrated into the Zig firmware tree under `sw/uart-payload/` and
> `sw/zig/` (see [docs/26-zig-firmware-tree.md](../../subsystems/firmware/zig-firmware.md)).
> The agreed baseline uses Zig for soft-core firmware and a Rust boundary
> library/CLI for HPS tooling under `hps/` (docs/25); the historical commands/
> results below describe the pre-migration tree. Current build targets are
> `uart-payload` (formerly `rust-payload`) and
> `test_ingrid_boot_slice_zig_uart` (formerly `test_ingrid_boot_slice_rust`).
> The hardware/register-map/handoff contract in docs/19 is unchanged.

Status: implemented and verified in host tests + Verilator simulation on
2026-12-25; **no board run was performed** (no FPGA programming, reset, or
SD-card action). Base tree: `master` at
`5656cd86e92cba2416b54c568c067686c1274a4c` (after the timer branch merge).

## 1. What was added

A clean, self-contained `no_std` Rust payload under `sw/rust-payload/`,
wired into the Python/Ninja build graph as the `rust-payload` firmware target
(and part of the `firmware` group):

- `sw/rust-payload/` project (`Cargo.toml`, committed `Cargo.lock`,
  `rust-toolchain.toml`, custom target JSON, `link.ld`, `src/{main,startup,
  panic}.rs`, README).
- Generated platform constants view `build/generated/ingrid_platform.rs`
  rendered by `pybuild.mapgen` from the single authoritative `build.py`
  platform map (alongside the existing C/Zig/ld/SV/JSON views).
- `sw/tools/check_rv64i.py`: final ELF/raw-binary audit against the core's
  implemented instruction decode subset and payload-region/startup contract.
- `ToolId.CARGO` (`firmware` requirement), `RustPayloadConfig`, Ninja
  `RUST_BUILD`/`RV64_AUDIT` edges, and `toolchain/install-rust.sh` pinning
  `nightly-2026-12-24` + `rust-src`.
- `sim/test/test_ingrid_boot_slice_rust.py`: boot-slice simulation using the
  real bootloader and the staged Rust binary (prefills non-image payload RAM
  with `0xAA` to prove startup clears `.bss`, checks handoff/result evidence,
  advancing counter, and preserved `sp = 0x4000`).
- Host tests in the pre-migration `tests/test_rust_payload.py` plus graph/map/
  fixture updates (the test module now lives as `tests/test_zig_firmware.py`).

The original Rust bring-up did not change the bootloader, boot handoff,
memory map, HPS Zig loader, or UART; the subsequent UART integration adds the
polled boot console and RX IRQ echo described in
[docs/23-uart.md](../../features/fabric-uart.md) and the update section at the end of this
document.

## 2. Core-fit and toolchain decisions

Core inspection (src/decode.spade, src/csr.spade, docs/18, docs/19 §5):
RV64I 32-bit instructions only, plus the eight machine CSRs (`mstatus`,
`mie`, `mtvec`, `mscratch`, `mepc`, `mcause`, `mtval`, `mip`), six Zicsr ops,
`ECALL`/`EBREAK`, `MRET`, `WFI`, and `FENCE` (no-op). No M, A, F, D, C,
`FENCE.I`, misaligned accesses, caches, or S/U modes. Fetch/data addresses
are 32-bit and aligned.

The Rust setup therefore does not rely on a precompiled `core`/sysroot or a
single flag:

- Pinned nightly `nightly-2026-12-24` (`rustc 1.103.0-nightly (9431e4e32
  2026-12-23)`) with `rust-src`; `toolchain/install-rust.sh` installs it.
- Custom target `sw/rust-payload/targets/riscv64i-ingrid-none-elf.json`:
  `llvm-target: riscv64`, `llvm-abiname: lp64`, `features: ""`,
  `atomic-cas: false`, `max-atomic-width: 0`, `relocation-model: static`,
  `panic-strategy: abort`, `target-pointer-width: 64`.
- `cargo +nightly-2026-12-24 build --release --locked --offline
  -Zjson-target-spec -Z build-std=core
  -Z build-std-features=compiler-builtins-mem` rebuilds `core` and
  `compiler_builtins` from `rust-src` for that target; no registry crates.
- `RUSTFLAGS` supplies `-Tlink.ld`, `--no-relax`, and the link map. The
  linker (`rust-lld`, LLD 23.1.8) runs with the crate dir as cwd; `link.ld`
  includes `../../build/generated/ingrid_platform.ld`. The linker script
  places `.text.entry` at `INGRID_PAYLOAD_BASE`, `.rodata`/`.data`
  contiguously, `.bss` `NOLOAD`, and `ASSERT`s the payload end limit.
- Every build runs `sw/tools/check_rv64i.py` on the linked ELF + raw binary.
  It mirrors `decode.spade` (including the supported CSR addresses), rejects
  compressed and M/A/F/D/C/unknown encodings, rejects undefined symbols,
  checks `_start`/`_stack_top`/`__bss_*`/section placement, verifies the raw
  binary matches the ELF alloc sections, and requires lld `$xrv64i...`
  mapping symbols only. A non-matching instruction fails the build.

Compiler-generated runtime helpers were investigated beyond the tiny demo:

- A scratch build forced `memcpy`/`memset` (via `write_bytes`/
  `copy_nonoverlapping`) and 64-bit multiply/divide/remainder helpers
  (`__muldi3`, `__udivdi3`, `__umoddi3`, `u64_div_rem`). Because `core` and
  `compiler_builtins` are built from source with the custom target, the
  linked 1240-byte image (307 instructions) passed the audit with only
  RV64I instructions (`add/sub/addi/addiw/.../ld/sd/branches`, no M/A/C/F/D).
- A scratch build with a real panic path exposed a concrete compiler-extension
  hazard: `core::hint::spin_loop()` emits RISC-V `pause`
  (`Zihintpause`, mapping symbol `$xrv64i2p1_zihintpause2p0`), which the
  core does not implement. The committed panic handler was changed to call
  an explicit RV64I self-branch `ingrid_panic_park` (`.text.park`); the
  scratch panic build then passed the audit (216 bytes, 49 instructions).
- A scratch build with a non-zero mutable static confirmed `.data` is
  present in the raw objcopy binary at its runtime VMA (1256-byte image,
  `.data` 8 bytes) and passes the audit, so no runtime `.data` copy is
  needed; `.bss` is cleared by `_start` before Rust runs.

## 3. Payload behavior and constraints

- Entry/`sp`/handoff: `_start` at `0x8000`, `sp = _stack_top =
  INGRID_BOOT_STACK_TOP = 0x4000` (matching the bootloader handoff),
  preserves `a0 = 0x4000` (handoff) and `a1 = 0x20000` (mailbox) while
  clearing `.bss`, then calls `rust_entry`.
- Evidence: writes `INGRID_RESULT_MAGIC` at `0x4040` and an advancing
  counter at `0x4048`, matching the existing example payload convention.
  The counter itself lives in `.bss` (zeroed by startup), so simulation can
  distinguish cleared from stale RAM.
- BSS clear uses aligned 8-byte `sd zero` stores over
  `[__bss_start, __bss_end)`; linker/audit assert 8-byte alignment/region.
- Panic: writes `INGRIDERR` (`0x494E475249444552`, deliberately not
  `INGRIDOK`) to the result magic slot, then parks in the RV64I self-branch;
  no formatting, heap, unwinding, or interrupts.
- Restrictions (as of the original bring-up; updated by the UART integration
  section below): never return or rely on the bootloader `mtvec` resume
  context, follow the inherited stack (no relocation, no guard; keep stack
  shallow), no allocator/libc/atomics, image must fit `[0x8000, 0x20000)`,
  and `FENCE.I`/caches are absent. The committed payload now installs its own
  M-mode handler for its UART RX echo demo after the polled boot banner and
  result magic.

## 4. Commands and observed results

### Host/build

```bash
toolchain/install-rust.sh
uv run ingrid graph firmware
ninja -f build/build.ninja register-map bootloader rust-payload
```

Observed Rust outputs (`build/sw/rust-payload/`): `ingrid-payload.elf`,
`ingrid-payload.bin` (104 bytes), `ingrid-payload.dis`, `ingrid-payload.map`,
`ingrid-payload.audit.txt`. Audit report:

```text
ELF: build/sw/rust-payload/ingrid-payload.elf
entry: 0x8000 (_start at payload base)
.text: 0x8000..0x8060 (96 bytes, 24 instructions)
.rodata: 0x8060 (8 bytes)
.data: absent (0 bytes)
.bss: 0x8068..0x8070 (8 bytes, zeroed by startup)
_stack_top: 0x4000
_payload_end: 0x8070
raw image: 104 bytes (limit 98304 bytes, payload end 0x20000)
instruction histogram: addi=6, auipc=6, bgeu=1, jal=3, jalr=1, ld=2, lui=1, sd=4
ISA audit: PASS (all instructions in the RV64I + documented Zicsr/MRET/WFI subset)
```

(The exact byte size/instruction histogram can change with a Rust/LLVM
update; the audit must stay green.)

Host tests: `uv run pytest` — **168 passed, 3 skipped** (includes target/
toolchain config, mapgen Rust view, Ninja edges, decoder whitelist, and the
built-payload audit when present).

### Simulation

```bash
ninja -f build/build.ninja \
  build/test/ingrid_boot_slice_sim-verilator-test_ingrid_boot_slice_rust.stamp
```

Observed Verilator (5.054/5.55) result:

```text
sim.test.test_ingrid_boot_slice_rust.rust_payload_boots_clears_bss_and_advances_counter
PASS  25691.00 ns
TESTS=1 PASS=1 FAIL=0 SKIP=0
```

The same single test also passed under Questa (same 25691.00 ns simulated
time).

The bench embeds the real bootloader, stages the 104-byte Rust image at
`0x8000`, prefills remaining payload RAM (including the Rust `.bss`) with
`0xAA`, and verifies: accepted boot/handoff (`entry_pc = img_base = 0x8000`,
`img_len = 104`), result magic `INGRIDOK`, counter near zero and advancing
(cleared `.bss`), and architectural `sp` still `0x4000`.

The full Verilator suite also passed: **14 suites / 96 cocotb cases, 0
failures** (`ingrid_spade_core` 21, WFI 10, traps 19, interrupts 12,
reference 1, CSR 10, ALU 1, regfile 1, decode 8, memory 3, timer 2,
bringup-core 3, boot-slice 4, boot-slice Rust 1). The full Questa suite
passed the same **14 suites / 96 cases, 0 failures** under Questa-Altera
Starter 2025.2 (including the new Rust payload case). No board run was
performed.

## 5. Board loading (not performed)

Commands for an explicitly authorized board trial (matching SOF + UIO devices
present, no implicit programming):

```bash
scp build/sw/rust-payload/ingrid-payload.bin de10nano:/tmp/rust-payload.bin
# explicit JTAG load of the matching SOF (manual, authorized only), then:
ssh de10nano /tmp/ingrid-hps ghrd bridge enable
ssh de10nano /tmp/ingrid-hps core release
ssh de10nano /tmp/ingrid-hps boot run \
  --payload /tmp/rust-payload.bin --timeout 3000
ssh de10nano /tmp/ingrid-hps bram read --offset 0x4040 --width 64 --count 2
```

Expected: core result accepted, handoff magic `INGRIDHO`, payload evidence
magic `INGRIDOK` with advancing counter. **No board run, FPGA programming,
reset, or SD-card write was performed for this change.**

## 6. Remaining risks and next steps

- The pinned nightly and custom target spec are part of the build contract:
  a newer compiler could emit new RISC-V extensions/instructions. The audit
  fails the build if that happens (as it did for `pause` from
  `core::hint::spin_loop()`); update the target spec/audit only when the
  core actually implements an extension.
- Helper coverage: `compiler-builtins-mem` plus software arithmetic helpers
  were audited in scratch builds, but arbitrary future Rust constructs can
  pull other helpers (e.g. 128-bit operations) or formatting/unwinding
  machinery. Keep no `alloc`/std, rebuild `core`/`compiler_builtins` from
  source, and let the linked-instruction audit gate every build. Atomics are
  disabled (`max-atomic-width: 0`).
- The panic path intentionally does not format `PanicInfo`; if formatted
  panic output is wanted, add a minimal formatting/console path and audit it.
- No stack guard or heap; the inherited boot stack grows down from `0x4000`.
  A larger Rust application should track stack depth or adopt an agreed
  memory plan before growth beyond the payload contract.
- The committed payload now installs its own M-mode trap handler for the
  UART RX echo demo; it still never returns to the bootloader and keeps
  `sp` restored to `0x4000` on the echo path. Any further trap work must
  keep the handler save/restore discipline and update the ISA audit.
- UART is now integrated (docs/23): generated constants, polled boot banner
  (`src/console.rs`), and RX echo IRQ demo (`src/uart_irq.rs`). The existing
  `boot run --payload` path still needs no HPS loader changes. Board
  wiring uses the DE10-Nano Arduino D0/RX and D1/TX header pins
  (`FABRIC_UART_TX`/`RX`);
  the remaining manual step is a hardware programming/observation run.
- Hardware evidence is still pending; simulation and host tests are not a
  DE10-Nano board run.

## 7. Update: fabric UART console and RX IRQ demo

Subsequent UART integration (docs/23) adds:

- `sw/rust-payload/src/console.rs`: inline polled console consuming the
  generated `UART_*` constants, 64-bit control/status accesses, volatile
  byte writes to `DATA` lane 0, and the `INGRID\r\n` boot banner before the
  result magic/counter loop. Inline-only code keeps the inherited `sp` at
  `0x4000`.
- `sw/rust-payload/src/uart_irq.rs`: a payload-installed direct-mode M-mode
  handler (`mtvec` replaced), UART RX-not-empty IRQ enable, register
  save/restore on the inherited stack, RX drain/echo, sticky error W1C, and
  explicit rejection of later mailbox requests as `PAYLOAD_ACTIVE` with
  handoff/CORE_STATUS publication before ACK.
- The final linked audit remains green for the expanded payload (all
  instructions in the RV64I + documented Zicsr/MRET/WFI subset; no
  compressed/M/A/F/D or unsupported CSR instructions).
- `sim/test/test_ingrid_boot_slice_rust.py` verifies the real Rust payload
  through the bootloader handoff: `.bss` clear, result magic/counter, the
  polled `INGRID\r\n` banner decoded from the real UART TX pin, preserved
  `sp`, one echoed RX byte driven through the real UART RX pin via the
  payload's RX IRQ handler, and an explicit `PAYLOAD_ACTIVE` result for a
  second mailbox request. The combined mailbox+UART IRQ path has a dedicated
  boot-slice test (`sim/test/test_ingrid_uart_irq.py`).
- No board programming/observation was performed; Arduino header wiring and
  the Raspberry Pi/3.3 V UART receiver step are documented in docs/23.
