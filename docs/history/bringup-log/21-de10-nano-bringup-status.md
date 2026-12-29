# 21 — DE10-Nano board bring-up status report

Status date: 2026-12-25. Tree: `master` at
`19ec5551dce35418ee6b4a72232634c9e91cbb3a`.

> **Later tree note.** The tree now also contains the fabric Avalon-MM UART
> and combined IRQ integration ([docs/23-uart.md](../../features/fabric-uart.md)), the Rust HPS
> workspace + Zig soft-core firmware migration
> ([docs/25-hps-firmware-migration-baseline.md](../decisions/25-hps-firmware-migration-baseline.md),
> [docs/26-zig-firmware-tree.md](../../subsystems/firmware/zig-firmware.md)), and the RV64M
> extension ([docs/27-rv64-m-extension.md](../../subsystems/spade-core/rv64m-extension.md)). For the
> subsequent DE10-Nano + Pi Zero 2 W hardware run verifying the Rust
> `ingrid-hps` CLI, Zig `uart-payload.bin`, live fabric UART `INGRID\r\n` TX
> banner, and `PAYLOAD_ACTIVE` rejection, see
> [docs/28-hps-uart-board-evidence.md](28-hps-uart-board-evidence.md). The
> sections below remain the earlier boot-milestone evidence.

This is the status report for the first DE10-Nano board bring-up of the
HPS-controlled boot milestone. It includes the earlier delivery evidence in
[docs/20-hps-boot-evidence.md](20-hps-boot-evidence.md), the board bring-up
and follow-up fix, the current board state, and the greenfield Zig workflow
used to run custom payloads on the core.

## 1. Executive summary

The first board bring-up is complete:

- The rebuilt SD image boots Linux on the DE10-Nano and exposes both UIO
  devices: `ghrd-bram` and `ingrid-mbox`.
- An explicit JTAG load of the rebuilt GHRD SOF succeeds, the lightweight
  HPS bridge enables (`SYSID 0x494e4752`), and `core release` publishes
  `CORE_READY`.
- The HPS doorbell boot works end to end on hardware: the bootloader accepts
  the BOOT request, writes the HANDOFF record and mailbox result, ACKs the
  doorbell, jumps to the payload, and the payload runs and advances its
  result counter.
- Bring-up exposed one real defect: the bootloader image in the FPGA BRAM
  was byte-reversed because of the Intel HEX byte order. It was fixed in
  PR #42, verified against the vendor RAM model, and confirmed on the board
  after rebuilding and reprogramming the SOF.
- A freestanding Zig playground produced a 64-byte RV64I payload that was
  also accepted and run on the board. The board is currently spinning in
  that Zig payload and needs an SOF reload (or power cycle) before the next
  boot trial.

| Item | Current value |
|---|---|
| Final `master` | `19ec5551dce35418ee6b4a72232634c9e91cbb3a` |
| Boot-milestone merge (PR #41) | `e174b5675904c81c1c4ecbe84f94f6cc6467162f` |
| Intel HEX fix merge (PR #42) | `19ec5551dce35418ee6b4a72232634c9e91cbb3a` |
| SD image | `build/image/ingrid-de10-nano-sd.img`, 4,294,967,296 B, SHA-256 `efddb15c4fe113d2747dfa2da929b4a60416498008cffd219baa9ace5816fe45` |
| Programmed SOF | `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof`, 7,456,768 B, SHA-256 `e461d384f7025fd1ce73a73ba45b5fb22be55ab2f4a754d298a2b71ef0b2c379` |
| RBF | `build/ghrd/DE10_NANO_SoC_GHRD.rbf`, 7,007,204 B, SHA-256 `ececfa67c346a835879af19c8686f56309bcef1079eed995f991db95a9d6cdd5` |
| Current board state | Running the 64-byte Zig test payload; `CORE_STATUS` accepted seq 1, handoff present, result counter advancing |

## 2. Board configuration and prerequisites

- Board host: DE10-Nano at SSH alias `de10nano`, logged in as `root`.
  `sudo` is not installed and is not needed.
- Linux: kernel 6.18.68; `/proc/cmdline` contains
  `uio_pdrv_genirq.of_id=uio_pdrv_genirq`.
- Device tree/boot files: `socfpga_cyclone5_de10nano.dtb` has both
  `bram@20000` and `mbox@8000`; `boot.scr` includes the UIO driver ID
  parameter.
- UIO devices on the board:
  - `uio0`: `ghrd-bram` at `0xff220000`, size `0x20000`.
  - `uio1`: `ingrid-mbox` at `0xff208000`, size `0x1000`.
- JTAG chain: cable `DE-SoC [3-1]`; chain device 1 is the `SOCVHPS`
  (`0x4BA00477`), device 2 is the FPGA `5CSEBA6` (`0x02D020DD`). The FPGA
  must be programmed with the `@2` suffix.
- Mailbox identification from HPS:
  - ID `0x494e47524d424f58` (`INGRMBOX`), ok.
  - CAPS `0x00000000001f0001` (version 1, expected 1: ok).
  - Window `0xff208000..0xff208fff`, span `0x100`.
- The rebuilt SD image was flashed manually and the SOF was programmed
  explicitly over JTAG. No build/test command writes to the SD card or
  programs hardware as a side effect.

One transient observation during bring-up: immediately after an early
JTAG load/bridge enable, `core status` hit an external abort at virtual
`0xb6eee000` (page `0xff207000`). Retrying `core status` succeeded; all
subsequent loads and commands were clean.

## 3. Bring-up defect and fix: Intel HEX word byte order

### 3.1 Symptom

The first programmed SOF configured correctly and the bridge/UIO devices
worked. `core release` set `CORE_RELEASE=1` and `CORE_RELEASED=1`, but
`mbox status` reported:

```text
CORE_STATUS: 0x0000000000000000
  CORE_READY: no
  DOORBELL_COUNT: 0
```

Reading the BRAM from HPS showed the bootloader image was byte-reversed:

| BRAM offset | Observed | Expected first bootloader bytes |
|---:|---|---|
| `0x00` | `0x97020000` | `0x00004137` (word 0 low half) |
| `0x04` | `0x37410000` | `0x00000297` (word 0 high half) |
| `0x08` | `0x73905230` | `0x03028293` (word 1 low half) |
| `0x0c` | `0x93820203` | `0x30529073` (word 1 high half) |

The vendor `altsyncram` model loaded the first Intel HEX record as
`0x3741000097020000` instead of the expected `0x0000029700004137`;
word 1 loaded as `0x9382020373905230` instead of
`0x3052907303028293`. The core fetched an illegal instruction at PC 0 and
never reached the bootloader's `CORE_STATUS` write.

### 3.2 Root cause

`sw/tools/bin2hex.py --format intel-hex` emitted each 64-bit word's bytes in
little-endian order. The vendor `altsyncram` initialization format
interprets the first Intel HEX record byte as the word's **most-significant**
byte, so every word was loaded reversed.

### 3.3 Fix and verification

- `sw/tools/bin2hex.py` now reverses each word before emitting the Intel HEX
  record data (most-significant byte first), keeping word-index addresses and
  checksums.
- `tests/test_platform_map.py` now asserts the corrected record contents and
  explicitly checks that a little-endian raw word is reversed in the record.
- Docs (`docs/19`, `docs/20`, `sw/bootloader/README.md`) describe the vendor
  byte order and record the board trial.
- Questa vendor RAM model check:
  `soc_system_onchip_memory2_0` loads bootloader word 0 as
  `0x0000029700004137` and word 1 as `0x3052907303028293` from the
  regenerated Intel HEX.
- After rebuilding with the fix:
  - `sw/bootloader/bootloader.hex` begins with records that load the correct
    words (`:080000000000029700004137E7`,
    `:08000100305290730302829358`).
  - HPS BRAM reads show `0x00004137` at `0x00`, `0x00000297` at `0x04`,
    `0x03028293` at `0x08`, and `0x30529073` at `0x0c`.
  - Host tests: `uv run pytest` → 146 passed, 1 skipped.
- The fix and evidence updates were merged through PR #42:
  `Fix Intel HEX word byte order for altsyncram init`,
  merge commit `19ec5551dce35418ee6b4a72232634c9e91cbb3a`.

## 4. Board trial commands and observed evidence

### 4.1 Explicit JTAG load and bridge setup

```bash
quartus_pgm -c "DE-SoC [3-1]" -m jtag \
  -o "p;build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof@2"
```

Output confirmed:

```text
Info (209007): Configuration succeeded -- 1 device(s) configured
Info (209011): Successfully performed operation(s)
Info: Quartus Prime Programmer was successful. 0 errors, 0 warnings
```

Board commands (root shell, no `sudo`):

```bash
ssh de10nano /tmp/ingrid-hps ghrd bridge enable
ssh de10nano /tmp/ingrid-hps core release
ssh de10nano /tmp/ingrid-hps mbox status
```

Observed:

```text
GHRD lightweight bridge enabled (... SYSID 0x494e4752)
CONTROL 0x00000001: CORE_RELEASE yes
STATUS  0x00000002: HALTED no, CORE_RELEASED yes
CORE_STATUS: 0x0000000000000001
  CORE_READY: yes
  CORE_BUSY: no
  LAST_RESULT: none (0)
  DOORBELL_COUNT: 0
```

### 4.2 Example payload boot run

```bash
ssh de10nano /tmp/ingrid-hps boot run \
  --payload /tmp/payload.bin --timeout 3000
```

Observed:

```text
Payload: /tmp/payload.bin (60 bytes)
Staging: base 0x8000, entry 0x8000, seq 1, timeout 3000 ms
Staged and verified 60 bytes at 0x8000
Request staged and verified: cmd BOOT, entry 0x8000, seq 1
Doorbell rung; waiting up to 3000 ms for the core result
Core result: accepted (seq 1, reason none)
Handoff: magic 0x494e47524944484f seq 1 state accepted (1) reason none (0x0)
Handoff: entry_pc 0x8000 img_base 0x8000 img_len 60 mailbox_base 0x20000
Payload evidence: magic 0x494e475249444f4b counter 0x519 -> 0xde75 (advancing)
```

Post-boot mailbox status:

```text
IRQ_STATUS: 0x0000000100000000
  PENDING: clear
  OVERRUN: clear
  ACK_ERROR: clear
  PENDING_SEQ: 1
CORE_STATUS: 0x0000000100000011
  CORE_READY: yes
  CORE_BUSY: no
  LAST_RESULT: accepted (1)
  LAST_REASON: none (0x0)
  LAST_SEQ: 1
DOORBELL_COUNT: 1
```

The handoff record at `0x4000` read back correctly:

```text
0x00004000: 0x494e47524944484f   # INGRIDHO magic
0x00004008: 0x0000000000000001   # seq 1
0x00004010: 0x0000000000000001   # state accepted
0x00004018: 0x0000000000000000   # reason none
0x00004020: 0x0000000000008000   # entry_pc
0x00004028: 0x0000000000008000   # img_base
0x00004030: 0x000000000000003c   # img_len 60
0x00004038: 0x0000000000020000   # mailbox_base
```

The result area at `0x4040`/`0x4048` showed the `INGRIDOK` magic and a
live counter.

## 5. Current board state

The last board action was a fresh SOF load followed by the 64-byte Zig test
payload described in section 6. The board is currently spinning in that
payload's counter loop. Current status read from HPS:

```text
IRQ_STATUS: 0x0000000100000000
  PENDING: clear
  PENDING_SEQ: 1
CORE_STATUS: 0x0000000100000011
  CORE_READY: yes
  CORE_BUSY: no
  LAST_RESULT: accepted (1)
  LAST_REASON: none (0x0)
  LAST_SEQ: 1
DOORBELL_COUNT: 1
CONTROL 0x00000001: CORE_RELEASE yes
STATUS  0x00000002: HALTED no, CORE_RELEASED yes
```

The handoff record reports `entry_pc=0x8000`, `img_base=0x8000`,
`img_len=0x40` (64 bytes), `mailbox_base=0x20000`, state accepted, reason
none. The result area shows magic `0x494e475249444f4b` and a counter that
was still advancing (`0x0000000006031ebb` at the most recent read).

Because `core release` is sticky until FPGA/base reset and the accepted
payload never returns, the next boot trial requires an explicit SOF reload
(or a power cycle), then `ghrd bridge enable`, `core release`, and another
`boot run`.

## 6. Greenfield Zig playground for the core

The core can be treated as a bare-metal RV64I target and Zig can produce a
raw payload image. A complete scratch setup was built and verified on the
board at `/tmp/opencode/zig-playground/`:

```text
/tmp/opencode/zig-playground/
  main.zig
  link.ld
  build.sh
```

The scratch path is temporary; the snippets below are the full recipe if
it is recreated elsewhere.

### 6.1 Core constraints that shape the Zig flags

- RV64I only, plus a subset of Zicsr/WFI/MRET. There is no `M`, `A`, `F`,
  `D`, `C`, or `FENCE.I`.
- No compressed instructions: all instructions are 32 bits.
- No OS, libc, allocator, UART, or Linux syscalls.
- Payload region is `[0x8000, 0x20000)` (96 KiB); HPS stages a raw binary
  there.
- Handoff contract: `pc = entry` (`0x8000` by default),
  `a0 = 0x4000` (handoff record), `a1 = 0x20000` (core-side mailbox),
  `sp = 0x4000`, `mstatus.MIE = 0`. Payloads must never return.
- Loads/stores must be naturally aligned; misaligned accesses trap.
- Example result convention at `0x4040`: little-endian `u64` magic
  `0x494E475249444F4B` at `+0`, then a counter at `+8`.

### 6.2 Working `main.zig`

```zig
// Bare-metal RV64I Zig payload for the Ingrid Spade core.
// Handoff: pc = 0x8000, a0 = handoff base, a1 = mailbox base,
// sp = 0x4000, mstatus.MIE = 0. A payload never returns.
const platform = @import("platform");

noinline fn next(value: u64) u64 {
    return value +% 1;
}

export fn _start(
    handoff: [*]volatile u8,
    mailbox: [*]volatile u8,
) callconv(.c) noreturn {
    _ = handoff;
    _ = mailbox;

    const result: *volatile [8]u64 = @ptrFromInt(platform.result.base);
    result[0] = platform.result.magic;

    var counter: u64 = 0;
    while (true) {
        counter = next(counter);
        result[1] = counter;
    }
}
```

`a0`/`a1` arrive as the first two C-ABI arguments, so
`_start(handoff, mailbox)` receives them naturally. The given
`sp = 0x4000` is valid for normal Zig function prologues and calls; the
payload never returns to the bootloader.

### 6.3 Standalone linker script

`link.ld`:

```ld
ENTRY(_start)

SECTIONS
{
  .text 0x8000 :
  {
    *(.text.entry)
    *(.text*)
    *(.rodata*)
    *(.srodata*)
  }
  .data : { *(.data*) *(.sdata*) }
  .bss : { *(.bss*) *(.sbss*) *(COMMON) }
  /DISCARD/ : { *(.eh_frame*) *(.comment*) *(.riscv.attributes*) *(.note*) }
}
```

### 6.4 Build recipe

`build.sh`:

```sh
#!/bin/sh
set -eu
REPO=/var/data/code/ingrid_soc_reborn
ZIG="$REPO/toolchain/zig-0.17.1/zig"
SRC="${1:-/tmp/opencode/zig-playground/main.zig}"

"$ZIG" build-exe \
  -target riscv64-freestanding \
  -mcpu=baseline_rv64-c-m-a-f-d-zaamo-zalrsc-zca-zmmul \
  -O ReleaseSmall \
  -fno-entry \
  -fno-compiler-rt \
  -fno-unwind-tables \
  --dep platform \
  -Mroot="$SRC" \
  -Mplatform="$REPO/build/generated/ingrid_platform.zig" \
  -T /tmp/opencode/zig-playground/link.ld \
  -femit-bin=/tmp/opencode/zig-playground/main.elf

"$ZIG" objcopy -O binary \
  /tmp/opencode/zig-playground/main.elf \
  /tmp/opencode/zig-playground/main.bin
```

Why these flags:

- `-target riscv64-freestanding`: bare-metal RV64, no OS.
- `-mcpu=baseline_rv64-c-m-a-f-d-zaamo-zalrsc-zca-zmmul`: strips the
  unsupported baseline extensions. The emitted assembly carries
  `.attribute 5, "rv64i2p1_zicsr2p0"`; disassembly shows only 32-bit
  RV64I instructions.
- `-fno-entry`: no Zig startup code; the exported `_start` is the entry,
  placed by `ENTRY(_start)` and the link script at `0x8000`.
- `-fno-compiler-rt`: avoids compiler-rt failing to build its atomic
  spinlock when the `A` extension is disabled. Keep initial code to simple
  scalar operations; if you cause lowerings that need runtime helpers
  (`__muldi3`, `memset`, etc.), supply your own or avoid those constructs.
  `ReleaseSmall` also avoids debug-mode safety/runtime machinery.
- `-fno-unwind-tables`: avoids `.eh_frame` orphan sections that would bloat
  the raw binary; the link script also discards non-loadable metadata.
- `zig objcopy -O binary`: converts the ELF to a raw image. `-ofmt=raw`
  did not produce a usable image for this ELF.
- `--dep platform -Mroot=... -Mplatform=...`: imports the generated
  `build/generated/ingrid_platform.zig` constants module as `platform`.
- The standalone `link.ld` avoids the relative `INCLUDE` path in
  `sw/payload/link.ld`; it fixes `.text` at `0x8000` and keeps `.data`/`.bss`
  inside the payload region.

The built Zig payload was 64 bytes:

```text
0000000000008000 <.text>:
    8000:  ff010113  addi sp,sp,-16
    8004:  00113423  sd ra,8(sp)
    8008:  00813023  sd s0,0(sp)
    800c:  00000513  addi a0,zero,0
    8010:  000085b7  lui a1,0x8
    8014:  0385b583  ld a1,56(a1)      # 0x8038: magic constant
    8018:  00004437  lui s0,0x4
    801c:  04b43023  sd a1,64(s0)      # 0x4040: result magic
    8020:  00000097  auipc ra,0x0
    8024:  010080e7  jalr ra,16(ra)    # call next()
    8028:  04a43423  sd a0,72(s0)      # 0x4048: counter
    802c:  ff5ff06f  jal zero,0x8020
    8030:  00150513  addi a0,a0,1
    8034:  00008067  jalr zero,0(ra)
```

This exercises normal Zig stack/call code on the core (`sp` prologue,
`jalr` call/return, `ld`/`sd`, `auipc`), not just a naked loop.

### 6.5 Board run and observed result

```bash
scp /tmp/opencode/zig-playground/main.bin de10nano:/tmp/zigplay.bin

quartus_pgm -c "DE-SoC [3-1]" -m jtag \
  -o "p;build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof@2"

ssh de10nano '/tmp/ingrid-hps ghrd bridge enable
/tmp/ingrid-hps core release
sleep 1
/tmp/ingrid-hps boot run --payload /tmp/zigplay.bin --timeout 3000'

ssh de10nano '/tmp/ingrid-hps bram read --offset 0x4040 --width 64 --count 2'
```

Observed:

```text
Payload: /tmp/zigplay.bin (64 bytes)
Staging: base 0x8000, entry 0x8000, seq 1, timeout 3000 ms
Staged and verified 64 bytes at 0x8000
Request staged and verified: cmd BOOT, entry 0x8000, seq 1
Doorbell rung; waiting up to 3000 ms for the core result
Core result: accepted (seq 1, reason none)
Handoff: magic 0x494e47524944484f seq 1 state accepted (1) reason none (0x0)
Handoff: entry_pc 0x8000 img_base 0x8000 img_len 64 mailbox_base 0x20000
Payload evidence: magic 0x494e475249444f4b counter 0x2df -> 0x7d21 (advancing)
0x00004040: 0x494e475249444f4b
0x00004048: 0x0000000000008851
```

### 6.6 Things to play with next

- **Read the handoff record** at `0x4000`: magic, seq, state, entry, image
  base/length. `handoff` is the pointer in `a0`.
- **Use the core-side mailbox** at `0x20000` through `a1`: readable `ID`,
  `CAPS`, shadow request fields, `IRQ_STATUS`, `CORE_STATUS`,
  `DOORBELL_COUNT`. Use `volatile` pointer accesses. Writing
  `ACK`/`CORE_STATUS` is normally bootloader-owned; disturbing its status
  requires a fresh SOF load to reset.
- **Use BRAM as shared memory**: HPS has `ingrid-hps bram
  read/write/fill/info`. Reserve scratch space after your code if you need
  inputs or outputs; do not overwrite the bootloader/handoff/result regions
  or your own image.
- **Use a different entry point**: if `_start` is not at the image base,
  pass `boot run --entry 0x...`. The bootloader requires the entry to be
  4-byte aligned and inside the staged image.
- **Keep `_start` at `0x8000`** by checking `objdump -d`; the provided link
  script places `.text` at `0x8000`, and the sample starts there. For larger
  multi-function experiments verify the entry address or pass `--entry`.
- **Do not return or enable interrupts** from a payload; the bootloader has
  no resume context for an arbitrary payload.
- **Do not commit scratch outputs**: keep the raw binary in `/tmp`/ignored
  `build/` locations; do not leave generated ELF binaries untracked in the
  repository root.

### 6.7 Promoting the playground into the repository

Right now this is deliberately a scratch recipe, not a new build system.
If it grows into a committed experiment, place its source under a `sw/`
area and wire compilation/conversion through `build.py` and the generated
Ninja graph (with `ToolId.ZIG`, the same module wiring, and
`zig objcopy -O binary`) rather than adding a second top-level build system.

## 7. Verification summary

All checks below ran on this tree unless noted. Full simulation and
host-test matrices from the milestone are in
[docs/20-hps-boot-evidence.md](20-hps-boot-evidence.md).

| Check | Result |
|---|---|
| `uv run pytest` | 146 passed, 1 skipped (host tests: config, Ninja graph, CLI, platform map, Intel HEX, UIO DT patches) |
| Vendor RAM model (Questa) | `soc_system_onchip_memory2_0` loads bootloader word 0 as `0x0000029700004137`, word 1 as `0x3052907303028293` from the corrected Intel HEX |
| `ninja -f build/build.ninja ghrd-bitstream ghrd-rbf` | Quartus compile 0 errors; fitter 0 errors / 135 warnings; timing analyzer 0 errors / 138 warnings; only pre-existing critical warnings (169085, 174073, no exact pin assignments) |
| Timing Slow 1100mV 100C | core `divclk` (40 MHz): Fmax 53.46 MHz, setup +6.293 ns, hold +0.401 ns; `FPGA_CLK1_50` (50 MHz): Fmax 86.13 MHz, setup +8.389 ns, hold +0.273 ns; TNS 0.000 |
| Timing Slow 1100mV −40C | `divclk` setup +6.581 ns, hold +0.413 ns; `FPGA_CLK1_50` setup +8.601 ns, hold +0.258 ns; TNS 0.000 |
| CDC constraints | mailbox IRQ level false-pathed to `irq_meta` synchronizer; SDC read status OK; no new violations |
| `uv run ingrid test lint` | passes (pre-existing warnings only) |
| Board JTAG load | `quartus_pgm ... SOF@2` succeeds; device 2 JTAG ID `0x02D020DD` |
| Board bridge / release | SYSID `0x494e4752`; `CORE_RELEASED yes`; `CORE_STATUS 0x0000000000000001`, `CORE_READY yes` |
| Board example payload | accepted seq 1; handoff magic `0x494e47524944484f`; payload evidence magic `0x494e475249444f4b` with advancing counter |
| Board post-boot mailbox | `CORE_STATUS 0x0000000100000011`; `IRQ_STATUS 0x0000000100000000`; `DOORBELL_COUNT 1` |
| Board Zig payload | 64-byte RV64I image accepted seq 1; result magic and advancing counter read back at `0x4040`/`0x4048` |

The `Zig` attribute check for the payload is
`rv64i2p1_zicsr2p0`, and the generated disassembly contains no compressed,
multiply/divide, atomic, or floating-point instructions.

## 8. Limitations, non-claims, and next steps

Limitations and explicit non-claims:

- The latest board profile was established with the rebuilt SD image
  (DTB/boot files with both UIO nodes), an explicit JTAG SOF load, and the
  example and Zig payloads. It is not an automated hardware test suite.
- No board rejection/recovery retry has been run yet. The simulation and
  host tests cover validation/reason codes and `Mbox.waitResult` retry
  behavior, but hardware proof of the reject-then-valid sequence is still
  outstanding.
- The core payload cannot return to the bootloader; after accepted boot a
  retry requires an FPGA image reload or power cycle.
- Qsys-generated interconnect behavior is not simulation-tested as a whole
  (no merlin-interconnect bench); coverage is from generated sopcinfo/address
  checks, focused mailbox and boot-slice benches, timing, and board runs.
- HPS-side IRQ notification is not implemented (polling only). A timer
  peripheral on `irq_timer` is an extension point.
- Caches, `FENCE.I`, S/U modes, and Linux execution on the new core remain
  roadmap items. The DE10-Nano Linux boot is HPS Linux; it does not mean
  the RV64 core runs Linux.
- Static partition/filesystem checks and build logs are not hardware-boot
  proof; the hardware evidence here is the observed board outputs recorded
  above.

Suggested next steps:

1. Reload the SOF, then exercise the reject path and retry on hardware:

   ```bash
   ssh de10nano /tmp/ingrid-hps boot run \
     --payload /tmp/payload.bin --entry 0x8001 --timeout 3000
   # expect rejected / BAD_ENTRY, exit 1

   ssh de10nano /tmp/ingrid-hps boot run \
     --payload /tmp/payload.bin --timeout 3000
   # expect accepted seq 2 and payload evidence advancing
   ```

   This exercises the bootloader's reject path and the `Mbox.waitResult`
   stale-result retry fix on real hardware.

2. If desired, promote the Zig playground into a tracked `sw/` source area
   and a Ninja edge; keep Python/Ninja as the build policy.

3. Continue roadmap work only after its architecture and verification plan
   are agreed: HPS IRQ notification, timer, caches/Linux, and payload
   resume context.

## 9. Reference index

- Contract: [docs/19-hps-boot-handoff.md](../../features/hps-boot-handoff.md)
- Milestone evidence and simulation checks:
  [docs/20-hps-boot-evidence.md](20-hps-boot-evidence.md)
- Board CLI and UIO/boot library: `hps/README.md`, `hps/ingrid.zig`,
  `hps/uio.zig`, `hps/main.zig`
- Mailbox RTL: `platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv`
- Core Avalon fetch/data adapter: `src/memory_unit.spade`
- Bootloader: `sw/bootloader/bootloader.S`
- Intel HEX converter: `sw/tools/bin2hex.py`
- Generated platform constants:
  `build/generated/ingrid_platform.{h,ld,zig,json}`
- Built artifacts:
  `build/image/ingrid-de10-nano-sd.img`,
  `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof`,
  `build/ghrd/DE10_NANO_SoC_GHRD.rbf`,
  `build/hps/ingrid-hps`,
  `build/sw/payload/payload.bin`
- Scratch Zig playground (recreate from section 6 if `/tmp` is cleaned):
  `/tmp/opencode/zig-playground/{main.zig,link.ld,build.sh}`
