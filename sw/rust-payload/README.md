# Bare-metal Rust payload for the Ingrid RV64 core

Minimal `no_std` Rust payload loaded by the existing HPS bootloader through
the `ingrid_mailbox` doorbell. It honors the handoff contract in
`docs/19-hps-boot-handoff.md`: entry at `ENTRY_PC` (`0x8000` by default),
`sp = BOOT_STACK_TOP` (`0x4000`), `a0 = HANDOFF_BASE`, `a1 = MAILBOX_BASE`,
`mstatus.MIE = 0`. The demo writes the example result convention at
`0x4040`/`0x4048`: `INGRID_RESULT_MAGIC` (`0x494E475249444F4B` "INGRIDOK")
and an advancing 64-bit counter. It never returns and does not touch the
mailbox or UART; UART bring-up can be added later without changing the
bootloader/HPS path.

## Layout

| Path | Purpose |
|---|---|
| `Cargo.toml` / `Cargo.lock` | no external crates; release profile, abort panics |
| `rust-toolchain.toml` | pins `nightly-2026-12-24` + `rust-src` |
| `targets/riscv64i-ingrid-none-elf.json` | custom RV64I-only target spec |
| `link.ld` | payload linker script, `INCLUDE`s generated platform constants |
| `src/startup.rs` | `.text.entry` `_start`, `.bss` clear, panic park loop |
| `src/main.rs` | `rust_entry`, result convention and `.bss` counter |
| `src/panic.rs` | aborting panic handler + distinct failure magic |
| `src/console.rs` | optional polled UART console (`uart-console` feature) |

Build outputs (under disposable `build/sw/rust-payload/`):

- `ingrid-payload.elf` (linked ELF, entry `_start` at `0x8000`)
- `ingrid-payload.bin` (raw HPS-staged payload)
- `ingrid-payload.dis` (`riscv-none-elf-objdump -d -M no-aliases`)
- `ingrid-payload.map` (rust-lld link map)
- `ingrid-payload.audit.txt` (final linked-instruction audit report)

The same crate builds the optional UART bring-up variant with
`--features uart-console` as target `rust-console`, outputting
`build/sw/rust-console/ingrid-console.{elf,bin,dis,map,audit.txt}`. The
default payload stays UART-free; the console variant publishes the result
magic, configures the Avalon UART at `platform::UART_BASE` (`0x20100`),
polls LSR.THRE and transmits `RUST UART\n` before entering its counter loop.

## Toolchain and target requirements

The core implements RV64I with 32-bit instruction encodings plus the eight
machine CSRs, the six Zicsr operations, `ECALL`/`EBREAK`, `MRET`, `WFI`, and
`FENCE` (no-op). It does **not** implement M, A, F, D, C, `FENCE.I`,
S/U modes, caches, or misaligned accesses. See `docs/18-m-mode-trap-mvp.md`
and `src/decode.spade`.

The build therefore does not use a precompiled RISC-V Rust sysroot (the
`riscv64gc`/`riscv64imac` targets are not compatible) or a compiler flag on a
precompiled library:

1. Install rustup and run `toolchain/install-rust.sh` (defaults to
   `nightly-2026-12-24`, profile minimal, component `rust-src`).
2. `cargo +nightly-2026-12-24 ... -Zjson-target-spec -Z build-std=core
   -Z build-std-features=compiler-builtins-mem` compiles `core` and
   `compiler_builtins` from `rust-src` for the custom target.
3. `targets/riscv64i-ingrid-none-elf.json` sets `features: ""`,
   `atomic-cas: false`, `max-atomic-width: 0`, `relocation-model: static`,
   `panic-strategy: abort`, `llvm-target: riscv64`, `llvm-abiname: lp64`.
   No M/A/F/D/C or linker-relaxation feature is enabled.
4. Link flags pass `--no-relax` and the linker script/map path (the linker
   runs with `sw/rust-payload` as its working directory, hence the
   crate-relative `INCLUDE ../../build/generated/ingrid_platform.ld`).
5. `sw/tools/check_rv64i.py` decodes every 32-bit word in the linked `.text`
   with the same opcode/funct rules as `src/decode.spade` (including the
   eight supported CSR addresses), rejects compressed/unknown/unsupported
   encodings and undefined symbols, checks `_start`/`_stack_top`/`.bss` and
   payload-region bounds, verifies the raw binary matches the ELF's
   file-backed alloc sections, and checks the lld mapping symbols are
   RV64I-only. The build fails if the audit fails.

`compiler-builtins-mem` supplies standard `memcpy`/`memset`/`memmove`/
`memcmp` symbols from the rebuilt `compiler_builtins` if Rust lowering emits
them. Arithmetic operations without M lower to software helper routines
(`__muldi3`, `__udivdi3`, `__umoddi3`, ...) compiled from the same source.
A scratch helper-rich payload linked those helpers and `memcpy`/`memset` and
the audit passed with only RV64I instructions (see
`docs/22-rust-payload-bringup.md`).

One compiler-extension trap is worth knowing: `core::hint::spin_loop()`
emits the Zihintpause `pause` instruction (`hint` extension), which the core
does not implement. The committed panic handler uses an explicit RV64I
self-branch in `.text.park` instead. The audit also catches such extensions
in any linked panic/helper path.

## Startup, memory initialization, and restrictions

- `_start` is in `.text.entry` (linked first at `INGRID_PAYLOAD_BASE`). It
  sets `sp` from `_stack_top = INGRID_BOOT_STACK_TOP` (`0x4000`, the handoff
  value), clears `[__bss_start, __bss_end)` with 8-byte `sd zero` stores, and
  calls `rust_entry` while preserving `a0`/`a1`. `_stack_top`, `__bss_*`,
  `_payload_end`, and the payload limit are checked by the audit.
- `.data` is linked contiguously at its runtime VMA after `.text`/`.rodata`,
  so the HPS-staged raw binary already contains it at the right address; no
  startup copy is needed (verified with a non-zero `.data` scratch build).
- `.bss` is `NOBITS` in the ELF and is cleared by `_start`. The demo's
  counter lives in `.bss`, so stale memory would show up immediately.
- The payload image (`.text` + `.rodata` + `.data`) must stay inside
  `[INGRID_PAYLOAD_BASE, INGRID_PAYLOAD_END)` (`0x8000..0x20000`). Linker
  `ASSERT` and the audit enforce the limit; the HPS stages the raw binary
  there. There is no heap/allocator, libc, unwinder, or external crate.
- The boot stack is inherited at `0x4000` growing down. It is not relocated
  into the payload region and has no hardware guard; keep stack usage
  bounded and do not return. The demo currently uses only a small Rust
  prologue when a function call is present; `sp` stays `0x4000` in the
  committed loop.
- Never return to the bootloader, execute `mret`, or enable interrupts from
  this demo path: the bootloader's handler has no resume context for an
  arbitrary payload, and its `mtvec` remains installed. A payload that wants
  traps/IRQs must install its own handler and take responsibility for
  `mtvec`/`mepc` interactions.
- Panics write `INGRIDERR` (`0x494E475249444552`) to the result magic slot
  (so HPS evidence reports a missing/mismatched success magic), then park in
  an RV64I self-branch. They do not format the panic message, touch the
  mailbox, or enable interrupts.

## Build and test

```bash
toolchain/install-rust.sh
uv run ingrid graph firmware
ninja -f build/build.ninja rust-payload rust-console
# or, together with the rest of firmware:
uv run ingrid build firmware
```

The build requires the pinned xPack RISC-V tools for `objcopy`/`objdump` as
well as Cargo; `ingrid doctor --target firmware` reports missing tools. Both
`rust-payload` and `rust-console` are part of the `firmware` group and are
also their own targets.

Simulation exercises the real bootloader + Rust payload + real UART RTL in
the boot-slice bench:

```bash
ninja -f build/build.ninja \
  build/test/ingrid_uart-verilator-test_uart_avmm.stamp
ninja -f build/build.ninja \
  build/test/ingrid_boot_slice_sim-verilator-test_ingrid_boot_slice_rust.stamp
uv run ingrid test spade --sim verilator
# Questa (license-gated):
uv run ingrid test spade --sim questa
```

The console payload test decodes the real `uart_tx` pin in the boot-slice
simulation: the core issues byte-lane Avalon THR/LSR transactions at
`0x20100`, the UART polls THRE and transmits `RUST UART\n`, and the result
magic/counter liveness convention is preserved.

On hardware (manual, only after explicit authorization; never implicit):

```bash
scp build/sw/rust-payload/ingrid-payload.bin de10nano:/tmp/rust-payload.bin
# explicit SOF load + bridge enable/release, then:
ssh de10nano /tmp/ingrid-hps boot run \
  --payload /tmp/rust-payload.bin --timeout 3000
```

`boot run` stages the raw binary at `0x8000` (entry `0x8000`), submits the
BOOT request, and reads the RESULT area. Expected evidence is the accepted
core result, handoff magic `INGRIDHO`, payload magic `INGRIDOK`, and an
advancing counter. No board run is claimed in this change; only simulation
and host tests were executed. The existing bootloader and HPS loader are
unchanged, so a matching FPGA image only needs the Rust payload staged like
any other raw payload.

## UART console bring-up

`src/console.rs` (compiled only with `--features uart-console`) uses volatile
byte loads/stores at generated `platform::UART_BASE` offsets 0 (THR/DLL),
1 (DLH), 3 (LCR) and 5 (LSR). It writes divisor 6 (~416.7 kbaud at 40 MHz)
via the DLAB aliases, polls LSR bit 5 (THRE), and sends a short line before
the result counter loop. It remains polled, heap-free, and interrupt-free
(`mstatus.MIE=0`); the link/audit checks keep all instructions in the RV64I
subset and avoid `core::hint::spin_loop()` (which emits unsupported `pause`).

The boot-slice simulation now instantiates the real `ingrid_uart` RTL in the
core clock domain and routes core Avalon commands in the core-local
`0x20100..0x20107` window to its slave port; the bench decodes `uart_tx` and
asserts the transmitted line plus result evidence. This is simulation
bring-up only: QSys component/pin wiring for the board and explicit board
runs remain pending.
