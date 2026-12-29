# 20 — HPS boot milestone: delivery, evidence, and limits

This document reports the first HPS-controlled boot milestone implemented on
branch `codex/hps-boot-milestone`. The interface contract is
[docs/19-hps-boot-handoff.md](../../features/hps-boot-handoff.md); this file records what
was built, how to build and run it, the exact checks that were executed, and
what remains deliberately unverified or deferred.

Base revision: `3ea3e55` (`master`, M-mode trap/interrupt MVP). All checks
below ran on this tree. The SD image was rebuilt and flashed manually, the
SOF was programmed explicitly over JTAG, and the board trial ran on a
DE10-Nano on 2026-12-25.

## 1. What works end to end (and what is an extension point)

End to end in simulation (Verilator and Questa) and on the DE10-Nano, with
the real linked bootloader and payload images and the real mailbox RTL:

1. Quartus-style image: the linked bootloader is converted to the exact Intel
   HEX form the on-chip RAM initialization consumes (64-bit words, data bytes
   most-significant first, word-index addresses), staged through the Ninja
   QSYS edge into `soc_system/synthesis/submodules/soc_system_onchip_memory2_0.hex`,
   and read by Quartus (the compile log confirms it parses the file and pads
   the remaining words with zeros). A firmware change rebuilds firmware → HEX
   → Qsys edge → Quartus compile as one dependency chain.
2. Reset release and wait: with `CORE_RELEASE` clear the core issues no Avalon
   command; releasing it starts the bootloader at address 0, which publishes
   `CORE_STATUS.READY`, enables `mie.MEIE`, and enters a genuine `WFI` wait
   (no bus traffic while waiting).
3. Doorbell boot: HPS stages the payload in the BRAM payload region (with
   readback verification), publishes the request with readback, rings the
   mailbox doorbell; the level IRQ crosses into the core domain, the core
   traps with machine-external cause 11 at the correct boundary, the
   bootloader validates, writes the handoff record and `CORE_STATUS`, ACKs
   with the sequence id, and transfers to the payload entry.
4. Observable execution: the example payload writes its magic and a live
   counter to the result area; the bench (and the Zig library on a board)
   reads them back as evidence that the payload actually ran.
5. Rejections and recovery: bad command, empty/out-of-range/oversized/overlapping
   image regions, misaligned and out-of-image entries are rejected with the
   documented reason code, the core returns to the wait loop, and a later
   valid request still boots.
6. Races: a doorbell while a request is pending sets the sticky OVERRUN
   diagnostic without losing the in-flight request; a seq-mismatched ACK sets
   ACK_ERROR and never clears a newer request; reset clears everything.

Extension points (documented, not implemented):

- HPS-side interrupt notification (F2H IRQ + DT `interrupts`) — polling is
  the milestone contract; the exact wiring point is docs/19 section 11.
- A timer peripheral on `irq_timer` — the core support (MTI, cause 7),
  wrapper synchronizer, and component input exist; no timer RTL is added.
- Returning from a payload — explicitly not supported; the bootloader's
  handler has no resume context for an arbitrary payload.
- A more elaborate mailbox state machine — the substitution boundary is
  docs/19 section 11 and `platform/ghrd/ip/ingrid_mailbox/README.md`.

## 2. Memory map, mailbox contract, firmware handoff

The full contract is docs/19 sections 3-6; the implementation-relevant
summary:

BRAM (128 KiB, core byte addresses; core `avm` at base 0, HPS window
`0xff220000` through `uio` device `ghrd-bram`):

| Region | Range | Use |
|---|---|---|
| boot | `0x00000-0x03FFF` | bootloader image (16 KiB); SP = `0x4000`, grows down |
| reserved | `0x04000-0x07FFF` | `0x4000` HANDOFF record (64 B), `0x4040` RESULT area (64 B) |
| payload | `0x08000-0x1FFFF` | HPS-staged application images only (96 KiB) |

HANDOFF record (u64 little-endian at `0x4000`): MAGIC `INGRIDHO` (`0x494E47524944484F`),
SEQ, STATE (1 accepted / 2 rejected), REASON, ENTRY_PC, IMG_BASE, IMG_LEN,
MAILBOX_BASE. HPS treats it as coherent only after a magic+seq match.

Mailbox (`ingrid_mbox`, single 50 MHz domain; core 64-bit view at core address
`0x20000`, HPS 32-bit view at LW offset `0x8000` = HPS `0xff208000`):

| Off | Register | Notes |
|---:|---|---|
| `0x00` | ID | `0x494E47524D424F58` ("INGRMBOX") |
| `0x08` | CAPS | version 1 + stage-shadow/seq-ack/overrun/ack-error/doorbell-count bits |
| `0x10-0x28` | ENTRY_PC / IMG_BASE / IMG_LEN / REQ_META | HPS staging; core reads the shadow latched at doorbell |
| `0x30` | DOORBELL | HPS write latches staging→shadow, sets PENDING, counts; refused (sticky OVERRUN) while PENDING |
| `0x38` | IRQ_STATUS | PENDING, OVERRUN (W1C low word), ACK_ERROR (W1C), PENDING_SEQ |
| `0x40` | ACK | core writes `seq<<32`; clears PENDING only on a match |
| `0x48` | CORE_STATUS | core-owned: READY, BUSY, LAST_RESULT (4:5), LAST_REASON (8:15), LAST_SEQ (32:63) |
| `0x50` | DOORBELL_COUNT | accepted doorbells since reset |

Firmware handoff (docs/19 section 6.4): PC = validated ENTRY_PC, SP =
`0x4000`, `a0` = `0x4000` (handoff record), `a1` = `0x20000` (mailbox base),
`mtvec` = bootloader handler, `mstatus.MIE` = 0 (trap entry cleared it),
`mie.MEIE` = 1 persists, `mepc/mcause/mtval` hold the trap-entry values.
Payloads cannot return.

Ordering contract (docs/19 sections 6.5 and 7; implemented in the Zig
library): image writes → readback verification → staging writes → staging
readback → doorbell last. Sequence-checked ACK makes the ack/new-request race
safe. Visibility is only claimed for committed cross-port accesses; no cache
coherence and no same-word cross-port synchronization is implied.

## 3. Build and use

### Build the FPGA image (firmware change included)

```bash
uv run ingrid build spade                 # Spade core → build/spade.sv/.quartus.sv
ninja -f build/build.ninja bootloader     # links sw/bootloader + renders the HEX
ninja -f build/build.ninja payload        # example raw payload
ninja -f build/build.ninja ghrd-bitstream # Qsys regeneration + Quartus + SOF
ninja -f build/build.ninja ghrd-rbf       # optional FPGA-manager image
```

`ghrd-bitstream` depends on the bootloader HEX: a firmware edit re-runs the
HEX conversion, the Qsys generation edge (which places the file where
`altsyncram` reads it), and the Quartus compile. Quartus itself confirms the
initialization: its log reads the file and pads the rest of the memory with
zeros.

### Build a payload

Any raw RV64 image linked inside the payload region works; the example is:

```bash
ninja -f build/build.ninja payload        # build/sw/payload/payload{.elf,.bin,.dis,.map}
```

The example writes `INGRID_RESULT_MAGIC` and a live counter to
`0x4040`/`0x4048`. A custom payload can be built with its own linker script
that `INCLUDE build/generated/ingrid_platform.ld` (as `sw/payload/link.ld`
does) and must not return.

### Use the Zig playground on the board (manual steps)

```bash
scp build/hps/ingrid-hps de10nano:/tmp/ && ssh de10nano chmod 755 /tmp/ingrid-hps
scp build/sw/payload/payload.bin de10nano:/tmp/payload.bin
# after an explicit JTAG load of the matching SOF and bridge enable
# (run as root; the image logs in as root and does not install sudo):
ssh -t de10nano /tmp/ingrid-hps ghrd bridge enable
ssh -t de10nano /tmp/ingrid-hps core release      # existing sticky CORE_RELEASE
ssh -t de10nano /tmp/ingrid-hps mbox status       # CORE_STATUS.READY=1
ssh -t de10nano /tmp/ingrid-hps boot run --payload /tmp/payload.bin --timeout 3000
```

The explicit JTAG programming command used for the board trial was:

```bash
quartus_pgm -c "DE-SoC [3-1]" -m jtag \
  -o "p;build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof@2"
```

The DE10-Nano JTAG chain has the HPS at device 1 and the FPGA at device 2;
the `@2` suffix is required.

`boot run` stages + verifies the image, submits the request, rings the
doorbell, waits for the result, and on acceptance waits for the handoff
record and prints the payload's result magic and an advancing counter.
`mbox info`/`mbox status` inspect the mailbox directly; the raw register
offsets are exported from `hps/ingrid.zig` for custom experiments.

Board prerequisites: an FPGA image built from this branch, and the
`ingrid-mbox` UIO device tree node — `image/kernel-de10-nano-uio-mbox.patch`
adds it (alongside the existing `image/kernel-de10-nano-uio-bram.patch`), so
the image (or at least the DTB and boot files) must be rebuilt/updated once
(`uv run ingrid build linux && uv run ingrid build sd-image`, then update the
board's boot files or card manually). On a board image without the node, the
tool reports the missing `ingrid-mbox` device explicitly.

Review follow-up: the mailbox DT node is a separate patch so an existing
BRAM-patched kernel tree updates without duplicating `bram@20000`, and
`Mbox.waitResult` ignores a previous request's `CORE_STATUS` result while the
matching new request is pending or has just completed, so retrying after a
rejected request does not spuriously report `StaleResult`.

## 4. Replacing the mailbox state machine and attaching a timer

- Mailbox: `platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv` keeps the
  Avalon decode/read mux separate from the register-file/doorbell/ACK
  section, with the software-visible contract in docs/19 section 4. Any
  replacement must keep the register map, the shadow-latch-at-doorbell
  behavior, the seq-checked ACK, the W1C diagnostics, and the level `irq`
  output; the component metadata (`ingrid_mailbox_hw.tcl`) pins the same two
  Avalon interfaces and the `irq` conduit. The Qsys system needs no change if
  the interfaces stay identical. See `ingrid_mailbox/README.md`.
- Timer: add a separate Avalon-MM component (for example `ingrid_timer`) on
  `clk_0`, with an HPS view behind `mm_bridge_0` at its own LW offset and a
  level `irq` output, then connect that output by conduit to the core
  component's existing `irq_timer` input (already synchronized by a 2FF chain
  in the core wrapper and fed to the core's `irq_timer`). The core already
  implements machine timer interrupts (cause 7, `mie.MTIE`); the bootloader
  handler treats non-external causes as `UNEXPECTED` today, so add your timer
  service there or in the payload. Do not share state with the mailbox.

## 5. Checks actually run, results, and limitations

All commands ran from the repository root on this tree; `ninja -f
build/build.ninja ...` unless noted. Simulator/tool versions: Verilator
5.055 (rev v5.054-695), Questa Altera Starter 2025.2 (license present),
Quartus Prime Lite 25.1std.0, xPack RISC-V GCC 15.2.0, Zig 0.17.1.

| Check | Result |
|---|---|
| `uv run pytest` | 146 passed, 1 skipped (147 host tests: config, ninja graph, CLI, platform map, Intel HEX, UIO DT patches; the skip is the pre-existing host-dependent one) |
| `ninja … test-spade-verilator` | pass — 12 active suites, 93 cases: core 21, WFI 10, traps 19, interrupts 12, reference 1, CSR 10, ALU 1, regfile 1, decode 8, memory 3, bringup-core 3, boot-slice 4 |
| `ninja … test-spade-questa` | same 93 cases pass under Questa |
| `ninja … build/test/ingrid_mailbox-verilator.stamp` / `…-questa.stamp` | 11/11 mailbox protocol tests pass under both simulators |
| `ninja … bootloader payload` | bootloader 392 B, payload 60 B; HEX round-trip matches the binaries word-for-word |
| Vendor RAM init check (Questa) | `soc_system_onchip_memory2_0` loads bootloader word 0 as `0x0000029700004137` and word 1 as `0x3052907303028293` from the generated Intel HEX |
| `ninja … test-hps-zig` | 75/75 native Zig tests pass (44 uio + 18 ingrid library + 13 CLI, including `core release`/`core status`) |
| `ninja … hps` | ARM Cortex-A9 static cross-build succeeds |
| `ninja … platform-generate` | Qsys generation succeeds with the mailbox; generated sopcinfo shows `ingrid_mailbox.s0` at `0x20000` (core), `ingrid_mailbox.s1` at `0xff208000` span 256, RAM unchanged at `0xff220000` |
| `ninja … ghrd-bitstream ghrd-rbf` | Quartus compile 0 errors; log confirms the init file was parsed and warning 127005 is gone after padding the HEX to the full memory depth; SOF `e461d384…c379` (7,456,768 B), RBF `ececfa67…cdd5` (7,007,204 B) |
| Timing Slow 1100mV 100C | core `divclk` (40 MHz): Fmax 53.46 MHz, setup slack +6.293 ns, hold +0.401 ns; `FPGA_CLK1_50` (50 MHz): Fmax 86.13 MHz, setup +8.389 ns, hold +0.273 ns; all TNS 0.000 |
| Timing Slow 1100mV −40C | core `divclk` setup +6.581 ns, hold +0.413 ns; `FPGA_CLK1_50` setup +8.601 ns, hold +0.258 ns; all TNS 0.000 |
| CDC constraints | the new mailbox IRQ level is false-pathed to the wrapper's `irq_meta` synchronizer, `DE10_NANO_SOC_GHRD.sdc` is read with status OK, and no new timing violations appear |
| `uv run ingrid test lint` | passes (pre-existing warnings only) |
| Board JTAG load | `quartus_pgm -c "DE-SoC [3-1]" -m jtag -o "p;build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof@2"` — configuration succeeded, device 2 JTAG ID `0x02D020DD` |
| Board bridge / core release | `ghrd bridge enable` → SYSID `0x494e4752`; `core release` → `CORE_RELEASED yes`; `mbox status` → `CORE_STATUS 0x0000000000000001`, `CORE_READY yes` |
| Board boot run | `boot run --payload /tmp/payload.bin --timeout 3000` → `Core result: accepted (seq 1, reason none)`, handoff magic `0x494e47524944484f`, payload evidence magic `0x494e475249444f4b` with advancing counter |
| Board post-boot status | `CORE_STATUS 0x0000000100000011` (`LAST_RESULT accepted`, `LAST_SEQ 1`), `IRQ_STATUS 0x0000000100000000` (`PENDING clear`, `PENDING_SEQ 1`), `DOORBELL_COUNT 1` |

Quartus critical warnings in the final build: the two pre-existing
pin-location items (169085, 174073) only; the init-file depth warning was
removed. The SOF/RBF hashes and timing numbers above are from the final
review rebuild; Quartus placement can vary slightly between runs, but the
compile remained at 0 errors with positive setup/hold slack and TNS 0.

Limitations and explicit non-claims:

- Board bring-up caught and fixed an Intel HEX byte-order bug: the vendor
  `altsyncram` model expects the first record byte to be the word's
  most-significant byte, so `sw/tools/bin2hex.py` now emits word bytes
  most-significant first. The vendor RAM model check above pins the format.
- The board run used the rebuilt SD image (with both UIO DT nodes), an
  explicit JTAG SOF load, and the example payload. It verified the real
  40/50 MHz handshake crossings, the real HPS AXI bridge, the mailbox IRQ
  path, WFI wake, bootloader validation/handoff, and payload execution.
- Qsys-generated interconnect behavior is not simulation-tested as a whole
  (the existing project has no merlin-interconnect bench); the pieces are
  covered by the generated sopcinfo/address checks, the focused mailbox
  bench, the boot-slice bench that models the crossing, and the board run.
- HPS-side IRQ notification is not implemented (polling only).
- The payload cannot return to the bootloader; the bootloader does not
  preserve a resume context. After an accepted boot the core is in the
  payload loop; retrying requires reloading the FPGA image or power cycling.
- The `sim/ref` reference tables now list WFI as supported; the opt-in
  archived SystemVerilog twin suites are unaffected by this branch and remain
  historical (documented as not behaviorally current).
