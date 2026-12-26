# 19 — HPS-controlled boot: interface and memory-layout contract

Status: **implementation contract, written before coding**. This is the single
agreed interface between the Quartus-initialized RISC-V bootloader, the
HPS-to-core mailbox/doorbell peripheral, the bootloader-to-payload handoff,
the BRAM layout, and the HPS Rust boundary library. Every dependent workstream
(soft-core firmware in Zig, RTL, HPS Rust library/CLI, simulation) consumes
the constants generated from `build.py`; this document explains the rules
those constants implement. The HPS library migration is recorded in
`docs/25-hps-firmware-migration-baseline.md`; the register/mailbox/boot
contract below is unchanged.

Base revision: `3ea3e55` (`master`, M-mode trap/interrupt MVP). All statements
about the existing system were re-verified against that revision, the staged
GHRD under `build/ghrd/` and the generated Platform Designer metadata under
`build/ghrd/soc_system/`.

## 1. Scope

In scope: first HPS-controlled boot milestone.

1. The GHRD on-chip RAM (`onchip_memory2_0`, 128 KiB, dual port) is
   initialized through the FPGA configuration image with the linked
   bootloader; the core fetches it from address 0 after the existing HPS
   `CORE_RELEASE` sticky release.
2. Genuine `WFI` in the Spade core (decode, wait state, wake rules).
3. A modular `ingrid_mailbox` Avalon-MM peripheral with two slave views
   (core 64-bit, HPS 32-bit), a shadow-latching doorbell, sticky pending,
   IRQ level, and a seq-checked acknowledgement.
4. A freestanding RV64 bootloader that publishes READY, waits in WFI, traps
   on the doorbell, validates a BOOT request, publishes an accepted/rejected
   result, writes a handoff record, and jumps to the payload entry.
5. A reusable HPS Rust boundary library plus thin CLI examples that stage a
   raw payload, submit BOOT, and read results. Polling only; HPS-side IRQ
   notification is a documented extension point.
6. Payload and result conventions that make execution observable from HPS.

Out of scope (must stay explicit): caches, FENCE.I, S/U modes, DMA, a
hardware copy engine, a timer implementation, HPS DDR use, mid-run core-only
reset, SD-card or board programming as a build side effect, and any F2H IRQ
number that is not verified against the generated handoff metadata.

## 2. Authoritative source of constants

`build.py` (`ProjectConfig.platform_map`, type
`pybuild.config.platform_map.PlatformMapConfig`) is the single authoritative
description of the BRAM layout, the mailbox register map, the HPS physical
window, and the protocol constants. `pybuild.mapgen` renders it into:

| Generated file | Consumed by |
|---|---|
| `build/generated/ingrid_platform.h` | bootloader firmware constants |
| `build/generated/ingrid_platform.ld` | bootloader/payload linker scripts (`INCLUDE`) |
| `build/generated/ingrid_platform.rs` | HPS Rust boundary library constants view (the crate's Cargo `build.rs` also renders this same authoritative view into `OUT_DIR` via `pybuild.mapgen --rust-out`, so clean-checkout `cargo check`/`cargo test` need no pre-generated `build/` artifacts) |
| `build/generated/ingrid_platform.zig` | Zig soft-core firmware constants module |
| `build/generated/ingrid_mbox_map_pkg.sv` | `ingrid_mailbox.sv` register offsets |
| `build/generated/ingrid_platform.json` | host tests / tooling that prefer data over parsing |

The Ninja edge `register-map` is renamed/extended to produce all of them;
`uv run ingrid build register-map` (or any target depending on it) rewrites
them. Generated files are never edited by hand. A Python test cross-checks the
rendered values (regions disjoint and ordered, register offsets 8-byte
aligned, the RAM size matching the Qsys `memorySize`) so drift fails CI.

Hardware-side duplicates that cannot consume the generated header (the Qsys
`memorySize`, the Qsys connection base addresses, the SD-image device-tree
node) are verified against the generated values by tests/queries, not by
copying values into prose:
- Qsys `onchip_memory2_0.memorySize` must equal `ram_size`;
- Qsys connection base addresses must equal `mailbox_core_base` (core view)
  and `mailbox_hps_page` (HPS view, byte offset in the lightweight bridge);
- the kernel device-tree node must use `mailbox_hps_page` and the same span.

## 3. BRAM layout (128 KiB, core byte addresses)

```text
0x00000  +--------------------------+  RAM base (core `avm` view, s2 port)
         |  BOOT region  (16 KiB)   |  bootloader .text/.rodata/.data/.bss
         |  stack grows down from   |  bootloader stack; SP = BOOT_STACK_TOP
0x04000  +--------------------------+  BOOT_STACK_TOP / end of boot region
         |  RESERVED     (16 KiB)   |
         |   0x04000 HANDOFF record |  64-byte bootloader->HPS record
         |   0x04040 RESULT area    |  64-byte convention for payload evidence
0x08000  +--------------------------+
         |  PAYLOAD region (96 KiB) |  HPS stages images only here
0x20000  +--------------------------+  end of RAM (core view)
```

Rules:

- The bootloader image must fit in `[0x00000, 0x04000)`. The published
  `build/sw/bootloader/bootloader.map` records the actual end; a build check
  fails if the linked image exceeds the region.
- `SP` on handoff is `BOOT_STACK_TOP = 0x04000` (stacks grow down; the
  bootloader does not use memory below `SP` after the jump).
- The HANDOFF record is written by the bootloader before it publishes the
  mailbox result; the HPS treats it as coherent only after a magic+seq match
  (see §7.5). The RESULT area is an example-payload convention, not hardware:
  the example payload writes its magic/counter there and the HPS library can
  read it back; nothing enforces payloads to use it.
- HPS software must not write outside `[PAYLOAD_BASE, PAYLOAD_END)`; the
  Rust library enforces this and the bootloader independently rejects images
  that are not fully inside the payload region. The mailbox itself is not in
  BRAM.

HANDOFF record (little-endian u64 fields, at `HANDOFF_BASE`, 64 bytes):

| Offset | Field | Value |
|---:|---|---|
| `+0x00` | magic | `HANDOFF_MAGIC` (`0x494E47524944484F`, "INGRIDHO") |
| `+0x08` | seq | sequence identifier of the request |
| `+0x10` | state | 1 = accepted, 2 = rejected |
| `+0x18` | reason | reject reason code (0 when accepted) |
| `+0x20` | entry_pc | entry address passed to the payload |
| `+0x28` | img_base | validated image base |
| `+0x30` | img_len | validated image length |
| `+0x38` | mailbox_base | core view mailbox base (for payload self-reporting) |

## 4. Mailbox peripheral (`ingrid_mailbox`)

### 4.1 Instance and bus placement (verified against the Qsys system)

| Property | Value |
|---|---|
| Qsys instance | `ingrid_mailbox` |
| Component clock/reset | `clk_0` 50 MHz / `clk_0.clk_reset` (single domain) |
| Core view `s0` | 64-bit data, word-addressed, 16 words, base `0x20000` in the core byte space, shared with `onchip_memory2_0.s2` on the core's single Avalon master |
| HPS view `s1` | 32-bit data, byte-addressed (`SYMBOLS`), span 0x100, lightweight bridge offset `0x8000` → HPS physical `0xFF208000` |
| IRQ | level output `irq` = pending, exposed as an Avalon interrupt sender in `clk_0` and connected to the core component's 2-bit `irq_external` receiver vector through `mailbox_irq_crosser` (`altera_irq_clock_crosser`, the single 50→40 MHz CDC owner; bit 0). The UART sender shares this vector on bit 1 in the 40 MHz core domain; the wrapper reduces the vector to scalar `irq_external` (machine external, cause 11). The separate `irq_timer` conduit is unconnected (no PLIC) |
| HPS IRQ | **not implemented**: no `f2h_irq` connection; polling is the contract. Extension point in §11 |

The core's 64-bit view crosses the existing 40 MHz→50 MHz handshake crossing
that Platform Designer inserts for the RAM `s2` path; the mailbox must
tolerate arbitrary `waitrequest` stalls and held commands like any fixed
latency Avalon slave. The HPS view is in the same 50 MHz domain as
`mm_bridge_0` (no crossing; `interconnect_2` routes it 1:1).

### 4.2 Register map (byte offsets; one 64-bit register each)

Byte lanes: HPS accesses low word at offset and high word at offset+4; the
pair is **not** atomic. The core accesses whole 64-bit registers with
byte enables. Reads have one-cycle latency; writes take effect on the write
edge. Unmapped offsets read 0 and ignore writes.

| Off | Name | HPS | Core | Semantics |
|---:|---|---|---|---|
| `0x00` | `ID` | RO | RO | `INGRID_MBOX_ID` = `0x494E47524D424F58` ("INGRMBOX") |
| `0x08` | `CAPS` | RO | RO | [15:0] version = `0x0001`; bit16 STAGE_SHADOW; bit17 SEQ_ACK; bit18 OVERRUN flag; bit19 ACK_ERROR flag; bit20 DOORBELL_COUNT |
| `0x10` | `ENTRY_PC` | RW staging | RO shadow | requested entry byte address |
| `0x18` | `IMG_BASE` | RW staging | RO shadow | image base byte address |
| `0x20` | `IMG_LEN` | RW staging | RO shadow | image length in bytes |
| `0x28` | `REQ_META` | RW staging | RO shadow | [63:32] seq, [7:0] cmd (1 = BOOT) |
| `0x30` | `DOORBELL` | WO | RO 0 | writing (any byte enable) latches staging→shadow and sets PENDING when clear |
| `0x38` | `IRQ_STATUS` | RO/W1C | RO | bit0 PENDING; bit1 OVERRUN (W1C by HPS); bit2 ACK_ERROR (W1C by HPS); [63:32] PENDING_SEQ = seq latched by the last accepted doorbell |
| `0x40` | `ACK` | RO 0 | WO | core writes data[63:32] = seq; clears PENDING iff it matches PENDING_SEQ |
| `0x48` | `CORE_STATUS` | RO | RW | core-owned full replace: bit0 CORE_READY, bit1 CORE_BUSY, [5:4] LAST_RESULT (0 none, 1 accepted, 2 rejected), [15:8] LAST_REASON, [63:32] LAST_SEQ |
| `0x50` | `DOORBELL_COUNT` | RO | RO | count of accepted doorbells since reset |

### 4.3 Ownership and ordering (hardware-enforced)

- HPS owns the four staging registers and the doorbell; the core never writes
  them. The core reads shadow copies, latched atomically at doorbell accept,
  so the HPS may speculatively stage the next request while one is pending
  without corrupting the in-flight one.
- Core owns `CORE_STATUS` and the `ACK` write; the HPS never writes either.
- **Doorbell accept**: `PENDING == 0` → shadow ← staging (all four fields
  together), `PENDING_SEQ` ← staged seq, `PENDING` ← 1, `DOORBELL_COUNT`++.
  `PENDING == 1` → the doorbell is ignored (shadow unchanged) and the sticky
  `OVERRUN` diagnostic sets. A second request may be issued only after the
  core clears PENDING or after FPGA reconfiguration.
- **ACK**: with `PENDING == 1` and `seq == PENDING_SEQ` → `PENDING` ← 0;
  otherwise sticky `ACK_ERROR` sets and nothing changes. This makes the
  "new request and acknowledgement close together" race safe: an ack can
  never clear a newer request, and a doorbell that arrives while an old
  request is pending is reported instead of silently replacing it.
- `OVERRUN` and `ACK_ERROR` are W1C from the HPS and reset with the block.
- Reset (FPGA configuration or `clk_0` reset) clears all state and the IRQ.

### 4.4 IRQ behavior

`irq = PENDING` level in the 50 MHz domain. It is an Avalon interrupt sender
feeding the Platform Designer `altera_irq_clock_crosser` instance
`mailbox_irq_crosser` (the single CDC owner into the 40 MHz core domain, so
the core wrapper has no second mailbox synchronizer). The crosser output and
the 40 MHz UART interrupt sender share the core component's 2-bit
`irq_external` receiver vector, which the wrapper reduces to the core's level
`irq_external` input; the core samples it only at `FetchRequest`. Firmware
identifies the source(s) from mailbox `IRQ_STATUS.PENDING` and UART
`IRQ_PENDING`/`IRQ_ENABLE`. The bootloader processes boot requests before
handoff; the Rust UART demo rejects a later mailbox request as
`PAYLOAD_ACTIVE`, publishes its result and handoff record, then writes `ACK`.
The ACK write crosses to the mailbox and `PENDING` drops, while the crosser
output level drops a few core cycles later. Software must tolerate a
spurious/second entry if it re-enables interrupts (MIE via MRET) before the
synchronized level has dropped; because the handler's subsequent register
read is ordered after its own ACK write through the same crossing, the read
observes `PENDING == 0` and the handler returns without re-processing. This is
tested (§10 and `sim/test/test_ingrid_uart_irq.py`).

## 5. Core WFI behavior (implemented contract)

`WFI` (encoding `0x10500073`) decodes to a new `SystemOp::Wfi` variant
appended after the existing variants (declaration-order indices 0..9 are
unchanged). Implemented behavior, following the RISC-V privileged
specification's "Wait for Interrupt" rules:

- Executing WFI when `(mie & mip) != 0` completes immediately: with
  `mstatus.MIE=1` the interrupt is taken at the next instruction boundary
  (already the case before WFI executes, because interrupts are sampled in
  `FetchRequest`); with `mstatus.MIE=0` execution continues at `pc+4` and the
  pending interrupt stays pending.
- Otherwise the core enters a new `Wait` state: **no Avalon command is
  issued** and the adapter stays idle. The core resumes when a locally
  enabled interrupt is pending: `(mie & mip) != 0`, evaluated every cycle.
  Global `mstatus.MIE` does **not** gate the wake-up.
- On wake with `mstatus.MIE=1` and `(mie & mip) != 0`, the interrupt is
  taken on that edge with the normal trap-entry updates, `mepc = pc_of_wfi +
  4`, `mcause = 0x8000... | code`, `mtval = 0`. `mepc` is the instruction
  after WFI: WFI has completed; the interrupt is taken at the following
  boundary, exactly like an interrupt arriving after any other retired
  instruction.
- On wake with `mstatus.MIE=0` (or with pending interrupts not locally
  enabled) the core resumes at `pc+4` with no trap.
- An interrupt arriving before, during the WFI execute cycle, or during
  `Wait` is handled by the same level check, so there is no
  check-then-sleep lost-wakeup window.
- Reset during `Wait` returns to `FetchRequest` with all other reset
  semantics unchanged. `WFI` with an out-of-range `pc+4` traps like other
  instructions (cause 1, `mtval=pc+4`).
- Spec limitation to document in the core docs: the wait is a plain stall
  (no clock gating, no power management); `mip` has no edge captures, so a
  pulse that is not locally enabled at any sampled cycle can be missed, as
  documented in docs/18 §6 — integration must hold levels (the mailbox
  does).

## 6. Bootloader and handoff contract

### 6.1 Bootloader sequence

1. `mtvec` ← handler base (direct mode), `sp` ← `BOOT_STACK_TOP`.
2. Publish `CORE_STATUS = CORE_READY` (LAST_RESULT = none).
3. `mie.MEIE` ← 1 (machine external).
4. Wait loop: `mstatus.MIE` ← 1; `wfi`; `j wait_loop` (the loop re-enables
   MIE each pass so the reject/MRET path and the accept path share it).

Ordering note: the core is held in reset by the sticky `CORE_RELEASE` until
the HPS releases it; the bootloader publishes READY before entering the wait
loop. No mid-run reassertable reset exists (docs/15 contract retained).

### 6.2 Trap handling

On any trap, the handler distinguishes by `mcause`:

- Machine external interrupt (`0x8000...0B`): read `IRQ_STATUS`; if PENDING
  is clear (spurious/re-entry), `mret`. Otherwise read the shadow request
  fields and validate (§6.3).
- Any other cause/interrupt: record `LAST_RESULT=rejected`,
  `LAST_REASON=UNEXPECTED`, then `mret` (no mailbox state is touched).

Validation result is published as `CORE_STATUS` (READY kept, BUSY set during
handling, then LAST_RESULT/LAST_REASON/LAST_SEQ) and the HANDOFF record is
written; then the handler writes `ACK` with the request seq.

- Rejected: `CORE_STATUS` and HANDOFF record updated → `ACK` → `mret` back to
  the wait loop.
- Accepted: `CORE_STATUS` and HANDOFF record updated → `ACK` → jump to the
  payload entry.

### 6.3 Validation rules (overflow-free, all 64-bit unsigned)

Reject, in order, with the first applicable reason:

| Reason | Code | Rule |
|---|---:|---|
| `NONE` | 0 | — |
| `BAD_COMMAND` | 1 | `REQ_META.cmd != 1` |
| `BAD_IMAGE` | 2 | `IMG_LEN == 0`, `IMG_BASE < PAYLOAD_BASE`, `IMG_LEN > PAYLOAD_SIZE`, or `IMG_LEN > PAYLOAD_END - IMG_BASE` (computed after the two `IMG_BASE < PAYLOAD_END` guard) |
| `BAD_ENTRY` | 3 | `ENTRY_PC & 3 != 0`, `ENTRY_PC < IMG_BASE`, or `ENTRY_PC - IMG_BASE >= IMG_LEN` |
| `UNEXPECTED` | 4 | non-mailbox trap (not a request rejection) |
| `ACK_MISMATCH` | 5 | hardware `ACK_ERROR` observed (reserved for software/diagnostics) |
| `PAYLOAD_ACTIVE` | 6 | a new mailbox boot request arrives after the Rust demo has replaced the bootloader trap handler; reject and ACK without jumping |
| `INTERNAL` | 255 | any future internal error |

The arithmetic never wraps: `IMG_LEN > PAYLOAD_SIZE` is checked before
`IMG_LEN > PAYLOAD_END - IMG_BASE`, and the latter subtraction is only
evaluated when `IMG_BASE < PAYLOAD_END`.

### 6.4 Handoff state

When jumping to the payload entry:

- `pc` = validated `ENTRY_PC` (4-byte aligned, inside the accepted image).
- `sp` = `BOOT_STACK_TOP`.
- `a0` = `HANDOFF_BASE` (address of the handoff record).
- `a1` = mailbox core base (`MAILBOX_CORE_BASE`).
- `mtvec`: bootloader handler address (unchanged).
- `mstatus.MIE = 0` (cleared by trap entry); `mie.MEIE = 1` persists.
- `mepc`/`mcause`/`mtval`: trap-entry values (not a return frame).
- Other integer registers: unspecified.

**Payloads cannot return to the bootloader.** There is no implemented,
tested re-entry path: the bootloader's trap handler does not preserve a
resume context for an arbitrary payload, and nothing restores `sp`/CSRs on a
"return". A payload that needs more work should re-enter Wait itself or set
up its own trap path; the demo payload spins after writing its result. The
Rust UART demo handles a later mailbox doorbell in its payload-owned trap
handler by publishing a rejected `PAYLOAD_ACTIVE` result (including the
request sequence and handoff record) before ACK. It never jumps to a new
entry or claims that the bootloader resumed. Other payloads must either
service the combined external IRQ sources themselves or keep `mie.MEIE`
disabled.

### 6.5 Visibility/ordering assumptions (no caches, no FENCE.I)

- The core has no instruction/data caches and does not implement `FENCE.I`;
  fetches read the shared RAM directly through the same Avalon path.
- HPS writes to the payload image are committed to the RAM before the core
  can observe the doorbell *only if HPS software enforces it*. The contract:
  1. write the image; 2. **read it back through the same UIO mapping and
  verify** (the library does this by default); 3. write the staging fields
  and read them back; 4. ring the doorbell. The doorbell write is ordered
  after the field writes because both are writes from the same master to the
  same slave and the interleaved readback completes on that slave.
- A RISC-V `FENCE` in payload/bootloader code orders local accesses through
  its own port only; it says nothing about HPS writes through the other port.
  No general cross-port coherence is claimed beyond: both ports address the
  same physical M10K cells, writes committed through either port are visible
  to subsequent reads on the other port once the writing transaction has
  committed (each port is serialized by the interconnect; the device has no
  cache). Cross-port *simultaneous same-word* access relies on the M10K's
  read-during-write "OLD_DATA" behavior and is not a synchronization
  primitive; software must not use it as one.
- The HPS must never re-write the request fields for an in-flight request
  and must wait for the result of the previous request before ringing again;
  staging registers exist so a *next* request can be prepared early, but the
  doorbell-refuses-when-pending rule bounds the protocol.
- UIO mappings: the pinned kernel's `uio_mmap_physical` applies
  `pgprot_noncached` for `UIO_MEM_PHYS` (`drivers/uio/uio.c`;
  `uio_pdrv_genirq` sets `memtype = UIO_MEM_PHYS`), so the mapping is
  non-cached device memory. The library still uses volatile accesses plus
  `dmb sy` (`uio.ioBarrier`) around ordered MMIO and never treats a pair of
  32-bit accesses as an atomic 64-bit transfer.

## 7. Build integration contract (firmware → FPGA image)

- The bootloader is built from `sw/bootloader/` (freestanding, `rv64i_zicsr`,
  `-nostdlib`, linked at 0 with the generated `ingrid_platform.ld` fragment)
  into `build/sw/bootloader/bootloader.{elf,bin,dis,map}`.
- `sw/tools/bin2hex.py --format intel-hex --word-bytes 8` converts the raw
  binary into the Intel HEX form the Quartus `altsyncram` initialization
  consumes for this IP: one record per 64-bit word, data bytes
  most-significant first (the vendor model interprets the first record byte
  as the word's MSB), record address = word index, image zero-padded to a
  whole word. This format was verified against the vendor `altsyncram` RAM
  model (`:08<0000>00<16 hex digits>CC` records, word-index addresses, EOF
  record). The same conversion enforces
  the linked-image region limit (`--max-bytes`: 0x4000 for the bootloader,
  0x18000 for the payload), so an oversized image fails the build instead of
  silently overwriting adjacent state.
- The GHRD build enables `initMemContent` on `onchip_memory2_0`. Because
  `qsys-generate` rewrites the auto-named file
  `build/ghrd/soc_system/synthesis/submodules/soc_system_onchip_memory2_0.hex`
  on every generation, the Ninja QSYS edge itself appends a step that
  overwrites that file with the converted bootloader image; the edge depends
  on the bootloader binary and the converter. A firmware change therefore
  rebuilds: firmware → hex → Qsys regeneration → Quartus compile, as one
  dependency chain. Host tests (`tests/test_platform_map.py`) pin the
  conversion format and the linked-image size limit; the Quartus compile log
  is the vendor-side confirmation that the file is parsed as the memory
  initialization content.
- Quartus resolves the init file relative to the generated module's
  directory for this flow (the qip adds the `.hex` as a HEX file); the final
  check for this claim is the full Quartus compile + timing run recorded in
  the evidence section, not an assumption.
- `sw/payload/` builds the example raw payload binary
  (`build/sw/payload/payload.bin`) with the same toolchain and linker
  fragment; the HPS CLI can load any raw binary, the example is just the
  demo default.
- The HPS `ingrid-mbox` UIO binding is added to the pinned kernel DT patch
  (`image/kernel-*.patch` + `docs/05`): node at lightweight offset
  `0x8000`, span `0x1000`, `linux,uio-name = "ingrid-mbox"`, no interrupts.
  On a board whose image lacks the node the Rust library reports the missing
  device explicitly; it never falls back to guessing `/dev/uioN`.

## 8. Verification contract

Levels are reported separately, never conflated:

1. **Host/Python**: mapgen rendering + invariants; Intel HEX conversion
   round-trip against the ELF/binary; Ninja graph checks (dependencies,
   QSYS edge contains the conversion); existing `uv run pytest`.
2. **Component simulation (Verilator + Questa)**: mailbox focused bench
   (protocol, shadowing, doorbell/ack races, diagnostics, byte enables,
   reset, IRQ level, page/word addressing); WFI directed core tests
   (wake on locally enabled pending with MIE=0, trap on wake with MIE=1 with
   `mepc=pc+4`, no bus traffic while waiting, ECall/EBreak/MRET/reset
   regressions); existing core suites stay green.
3. **Integration simulation**: `ingrid_boot_slice` — bootloader words loaded
   into a RAM model, hold-release, READY, WFI, doorbell from a modeled HPS
   port, trap, validation (accept and each reject class), payload execution
   observable in the RAM model, ACK/pending drop, second request after
   completion, and mailbox located at the real core address with the core
   address decode.
4. **Vendor**: `qsys-generate` for the modified system (checked in CI when
   available) and the full `ninja -f build/build.ninja ghrd-bitstream` +
   timing reports; init-file resolution verified through the compile.
5. **Board**: explicitly manual and out of scope for the implementing
   change; the doc lists the exact steps and expected observations.

The GHRD clock-crossing and mailbox CDC constraints are added to the staged
SDC: a false path from the 50 MHz `clk_0` domain to the Platform Designer
`mailbox_irq_crosser` synchronizer registers (the single mailbox CDC owner;
the old wrapper `irq_meta` path is gone), plus the separate `irq_timer`
wrapper synchronizer path. Nothing relies on an unconstrained CDC.

## 9. HPS Rust boundary library contract

Module layout (all under `hps/`, root Cargo workspace, built for
`armv7-unknown-linux-musleabihf`, Cortex-A9; repository evidence is in
`docs/25-hps-firmware-migration-baseline.md`, Rust + musl pinned through
`toolchain/install-rust.sh`):

- `hps/ingrid-hps` — reusable library with one public boundary API: generated
  platform constants (rendered from the authoritative `build.py` map by the
  crate's Cargo `build.rs` into `OUT_DIR` and by `pybuild.mapgen` into
  `build/generated/ingrid_platform.rs`),
  UIO device discovery by name (`ghrd-bram`, `ingrid-mbox`), map planning
  metadata, bounds-checked volatile MMIO (mapping-backed views carry shared
  ownership of the live mapping; raw `Mmio::from_raw` construction remains
  `unsafe` with documented lifetime/alignment invariants), GHRD bridge/reset
  primitives, bounds-checked BRAM read/write/verify, modular mailbox behavior
  (request submission with readback, `wait_result(seq, timeout)`, sticky
  diagnostics), ordered boot sequencing (docs/19 §6.5), handoff/result
  readers, FPGA-manager overlay inspection and typed errors. Low-level
  primitives (`Mmio`, map plans, `GhrdHardware`) and composable protocols
  (`Mailbox`, `Bram`, `boot::execute`) stay public. Linux mechanisms (UIO,
  `/dev/mem`, FPGA manager/configfs, bridge controls/resets) remain behind
  the API. Hardware-independent behavioral tests cover these contracts via
  sysfs/temp-file fixtures and mock MMIO, and the Ninja `test-hps-rust`
  target runs them with `cargo test` after `cargo check --all-targets`.
- `hps/cli` — thin CLI using `clap` for arguments and `tracing` for
  diagnostics. It carries `mbox info`, `mbox status`, `boot run --payload
  FILE [--base BASE] [--entry ENTRY] [--timeout MS]`, existing UIO/BRAM/GHRD/
  core commands, and prints returned data from the library rather than
  implementing Linux mechanisms itself.

Timeouts are mandatory for every poll (no unbounded spin). No hard-coded
`/dev/uio0`: devices are found by sysfs name. 64-bit register fields are two
ordered 32-bit accesses; image writes are read back and verified before the
doorbell. Mailbox behavior is preserved while its implementation is isolated
in `protocol/mailbox.rs` so it can be revisited later.

## 10. File ownership (parallel workstreams)

| Workstream | Owns |
|---|---|
| Orchestrator | `build.py`, `pybuild/`, `docs/`, `platform/ghrd/soc_system.qsys`, `platform/ghrd/DE10_NANO_SoC_GHRD.*`, `platform/ghrd/ip/ingrid_spade_core/*`, `platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox_hw.tcl`, `sim/bringup/ingrid_boot_slice_sim.sv`, `tests/`, `Bender.yml` |
| WFI (core) | `src/common.spade`, `src/decode.spade`, `src/main.spade`, `sim/test/test_ingrid_spade_wfi.py`, plus the WFI regression updates in `sim/test/test_ingrid_spade_traps.py` and `sim/test/test_spade_decode.py` |
| Mailbox | `platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv`, `platform/ghrd/ip/ingrid_mailbox/README.md`, `sim/test/test_ingrid_mailbox.py` |
| Firmware | `sw/bootloader/*`, `sw/payload/*` |
| HPS library/CLI | `hps/ingrid-hps/**`, `hps/cli/**`, root Cargo workspace, HPS tool/build integration |

Interface changes are negotiated through this document first; dependent code
is not changed until the contract is updated.

## 11. Extension points

- **Replace the mailbox state machine**: `ingrid_mailbox.sv` keeps the
  register file/doorbell/shadow logic in a small section separate from the
  Avalon decode; the software-visible contract is §4.2–§4.4. Substituting a
  more elaborate controller means keeping those registers and the `irq`
  level; the component metadata (`ingrid_mailbox_hw.tcl`) defines the same
  interfaces.
- **Timer**: add a separate Avalon-MM component (e.g. `ingrid_timer`) on
  `clk_0` with an HPS view behind `mm_bridge_0` (new connection, new LW
  offset) and a level `irq` output wired to the core component's separate
  `irq_timer` conduit (already present in the wrapper with its own
  synchronizer; currently unconnected/0; the machine timer stays separate
  from the combined external interrupt vector, no PLIC). The core supports
  machine timer interrupts (cause 7, `mie.MTIE`); the bootloader handler must
  treat non-external interrupts per §6.2. Clock/reset/address/CDC: same
  pattern as the mailbox; do not share state with the mailbox.
- **HPS IRQ**: connect an interrupt sender (e.g. the mailbox's `irq` or a
  dedicated HPS sender) to `hps_0.f2h_irq0` with a free `irqNumber`, then add
  the `interrupts` property to the DT node using the number verified in the
  generated `soc_system.sopcinfo`/handoff files. The core-side mailbox/UART
  `irq_external` vector is not an HPS IRQ; HPS notification remains polling
  only. Not done here; polling is verified.

## 12. Evidence and status (filled in after implementation)

See `docs/20-hps-boot-evidence.md` for the implemented result, commands,
machine-readable values, and the exact verification levels reached.
