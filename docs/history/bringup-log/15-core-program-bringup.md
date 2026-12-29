# Controlled RV64I program bring-up on the DE10-Nano

> **Historical pre-M-mode report.** This document records the board run at
> commit `b481f897c3d25bc15c47ec1b7adfa48f979dcaca` and its EBREAK-halt
> success contract. The M-mode trap/interrupt MVP in
> [docs/18-m-mode-trap-mvp.md](../../subsystems/spade-core/m-mode-traps.md) supersedes that
> execution environment: EBREAK/ECALL trap, the core's legacy halt outputs
> stay inactive, and `sw/rv64-bringup/program.S` now signals simulation
> completion with a mailbox store at `0x7F0` followed by a self-loop (see the
> update note under “Test program”). No board run of the M-mode MVP or the
> updated firmware has been performed; the hardware evidence below is for the
> historical revision only.

This is the first controlled program-level execution run of the Spade RV64I
core on the DE10-Nano. It establishes whether a short bare-metal program
executes correctly on the board through the generated Platform Designer
Avalon clock crossing, using explicit HPS-visible bring-up controls. The run
is a targeted bring-up check, not general RV64I certification and not full
timing closure.

## Source revision and build inputs

- Base master commit: `3f3dd2cd34d11973e438375efa163ab7af2baf58`
  (`fix: run core at 40 MHz`, PR #35).
- Implementation branch: `codex/de10nano-core-bringup`; implementation
  commit `b481f897c3d25bc15c47ec1b7adfa48f979dcaca` (the tested hardware
  image was built from that commit; this report is a follow-up
  documentation commit on the same branch).
- Pre-existing 40 MHz GHRD SOF preserved before rebuilding:
  `build/preserved/DE10_NANO_SoC_GHRD_40mhz_prior.sof` (and
  `/tmp/opencode/DE10_NANO_SoC_GHRD_40mhz_prior.sof`), SHA-256
  `c954b8074332033285318cf2f4cd8825454884cbb81b0a4bc26ec5a209de7d7f`
  (not committed; the board's JTAG image is volatile).
- Tools used: Quartus Prime Lite
  `25.1std.0 Build 1129 10/21/2025 SC Lite Edition`; bundled
  Questa-Altera Starter FPGA Edition-64 `2025.2`; xPack GNU RISC-V Embedded
  GCC `15.2.0`; Verilator `5.054`; Ninja `1.13`; Python `3.12` from the `uv`
  project; board Debian 13 (trixie) kernel `6.18.68 #14`.
- Board identity: host `ingrid-de10`, model `Terasic DE10-Nano`,
  Cyclone V `5CSEBA6U23I7`; USB-Blaster cable `DE-SoC [3-1]`, dual-TAP chain
  (`SOCVHPS` + Cyclone V fabric).

## Implemented bring-up controls

The existing 40 MHz `core_pll`, 50 MHz RAM (`onchip_memory2_0`), and the
Platform Designer-generated handshake clock crossing between the core and RAM
are unchanged. A small optional component
`platform/ghrd/ip/ingrid_bringup/` and the core wrapper add:

1. **Default-held core reset.** The wrapper holds the Spade core in
   synchronous reset while its `core_release` input is low. The bring-up
   register's `CORE_RELEASE` bit resets to 0 at FPGA configuration, so the
   core does not fetch or issue Avalon traffic until the HPS sets it. The
   HPS bridge and RAM remain out of reset and accessible.
2. **Release crossing.** `CORE_RELEASE` is a write-one-to-set sticky bit in
   the 50 MHz `clk_0` domain. It is synchronized into the 40 MHz core clock
   domain through a two-flop synchronizer in
   `platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`; the
   wrapper deasserts the core reset only after the synchronized release is
   high. There is no HPS write to reassert reset.
3. **Coherent status snapshot and CDC.** The wrapper latches
   `halt`, `halt_reason`, and `halt_pc` together on the first 40 MHz core
   clock edge where the core's halt is observed, and holds them stable until
   reset (`core_released` is the synchronized release flop). In the 50 MHz
   `ingrid_bringup` block, the halt flag and core-released level pass through
   two-flop synchronizers; the reason and PC are captured only after the
   synchronized halt plus one additional destination clock cycle, so the
   31-bit reason/PC payload is stable when captured. The register values
   remain latched until FPGA/base reset.
4. **HPS-visible register window.** Platform Designer generated
   `mm_bridge_0.m0 -> ingrid_bringup.s0` at local base `0x7000`, span
   `0x20`. The generated `build/ghrd/soc_system.sopcinfo` map gives HPS
   physical `0xff207000–0xff20701f`; existing devices occupy
   `0x1000` (SYSID), `0x2000` (JTAG UART), `0x3000` (LED PIO),
   `0x4000` (DIPSW PIO), `0x5000` (button PIO), `0x6000–0x60ff` (ILC), and
   `0x20000–0x3ffff` (RAM), so there is no overlap.

### Register behavior and reset values

| Offset | HPS physical | Register | Reset | Behavior |
|---:|---:|---|---:|---|
| `0x00` | `0xff207000` | `CONTROL` | `0x00000000` | bit 0 `CORE_RELEASE`, write-one-to-set (write 1 sets, write 0/other bits ignored; sticky until FPGA/base reset); read returns bit 0. |
| `0x04` | `0xff207004` | `STATUS` | `0x00000000` | bit 0 `HALTED` (synchronized captured halt flag); bit 1 `CORE_RELEASED` (synchronized core-domain reset-deasserted indication); other bits 0. |
| `0x08` | `0xff207008` | `HALT_REASON` | `0x00000000` | bits [2:0] `HaltReason` enum index (declaration order in `src/common.spade`: `0=None`, `1=IllegalInstruction`, `2=Ecall`, **`3=Ebreak`**, `4=TargetFault`, `5=NextPcFault`, `6=AddressFault`, `7=FetchFault`). Generated `build/spade.quartus.sv` confirms SYSTEM funct3=2 selects `3'd3`. |
| `0x0c` | `0xff20700c` | `HALT_PC_LO` | `0x00000000` | low 32 bits of captured `halt_pc`. |
| `0x10` | `0xff207010` | `HALT_PC_HI` | `0x00000000` | high 32 bits of captured `halt_pc`. |

The Avalon slave is byte-addressed (`addressUnits SYMBOLS`, 5-bit address,
32-bit data, read latency 1, no waitrequest), matching the generated
interconnect translator. Unmapped offsets `0x14–0x1c` read 0 and ignore writes.

### Reset and outstanding Avalon transactions

The generated 139-bit `altera_avalon_st_handshake_clock_crosser` in
`mm_interconnect_0` has separate in/out resets and does **not** drop a token
on a partial reset. That was verified directly against the generated module
in `sim/test/test_ghrd_clock_crosser_reset.py` (Questa):

- resetting only the destination side while a token is pending leaves the
  source toggle intact; after destination reset release the same token is
  presented again (stale response / duplicate command);
- resetting only the source side after the destination consumed a token
  flips the source toggle back and produces a phantom zero-data token;
- asserting reset on both sides clears the toggles/buffers, and no token is
  presented after release.

Consequently the bring-up control never exposes an HPS mid-run core reset.
At FPGA configuration, the core is in reset and no Avalon request can be
outstanding; the sticky release happens only after the HPS has loaded RAM.
For the second run the FPGA is reconfigured afresh (which resets both sides
of the generated crossing and the bring-up registers) instead of depending
on a response disappearing. Core local state resets with the wrapper's
synchronous reset; any RAM write committed before an unexpected external
reset would remain, which is why the HPS rewrites the program and sentinels
while reset is held for each fresh configuration.

A loss of PLL lock during execution also resets the core-side wrapper while
the HPS-side release bit can remain set. The current design does not establish
safe recovery from that partial reset: after lock returns the core may restart
with the clock crossing still holding an earlier transaction. Recover by
reconfiguring the FPGA before loading and running another program; do not
rely on automatic restart following a PLL lock loss.

### Timing constraints

`platform/ghrd/DE10_NANO_SOC_GHRD.sdc` false-paths the 40 MHz -> 50 MHz
single-bit halt and release indications only to their first synchronizer
flops, and the 50 MHz -> 40 MHz release level only to the wrapper's
`release_meta` synchronizer flop. The synchronizer flip-flops carry Quartus
synchronizer/preserve attributes. The multi-bit halt reason and PC are held
stable and captured after the halt synchronizer and an extra destination
clock edge. A 20 ns maximum delay bounds their path to the capture registers;
the hold path is exempt because those registers capture only after the
handshake's settling interval. The generated 40 MHz clock and existing
Avalon handshake crossing remain in the design and timing reports.

### Instrumented SOF and timing result

The full Platform Designer, Quartus Analysis & Synthesis, Fitter, Assembler,
Timing Analyzer, and SOF build completed with **0 errors** (3103 warnings in
the full flow). Generated SOF:
`build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof`, 7,452,289 bytes, SHA-256
`a63a7f2b60d6d3de6be17baed067f90e3249c6e1ca3ec716df737092ca455cee`.

The final timing report identifies
`u0|core_pll|altera_pll_i|general[0].gpll~PLL_OUTPUT_COUNTER|divclk` at
25.000 ns (40.0 MHz). For Slow 1100 mV 100 C, the core clock setup slack is
**+1.886 ns** (TNS 0.000), hold slack **+0.461 ns** (TNS 0.000), and
reported Fmax **43.26 MHz**; the worst core-clock setup path is still the
instruction-to-register-file path (18 logic levels, 22.525 ns data delay).
For Slow 1100 mV -40 C the core setup slack is +2.369 ns, hold +0.467 ns,
Fmax 44.19 MHz. The 50 MHz `FPGA_CLK1_50` clock has Slow 100 C setup slack
+8.632 ns and hold +0.264 ns. All reported clock setup/hold corners have
zero violations.

For the original board-tested SOF, the CDC constraints were recognized as Complete in
`build/ghrd/BRINGUP_exceptions.rpt`; the custom CDC reports
(`BRINGUP_CDC_50_to_40_setup.rpt`, `BRINGUP_CDC_40_to_50_setup.rpt`) show
only the existing generated handshake-crosser data-buffer paths (positive
slack 90–100 ns under their vendor constraints), while the new bring-up
status/release paths were excluded from inter-clock analysis by the original
false-path scheme. That scheme was narrowed in review to constrain the
multi-bit payload, as described above. Quartus reported **68 synchronizer chains
found** (up from 65 before the change), including the three new two-flop
chains (`release_meta/release_sync`, `halt_meta/halt_sync`,
`released_meta/released_sync`). The pre-existing fitter critical warnings
169085 (72/172 pins without exact location) and 174073 (`HPS_DDR3_RZQ`) and
the “design is not fully constrained” timing notes remain separate open
items.

## Test program

> **Current-branch update (not re-run on the board).** Under the M-mode MVP,
> `sw/rv64-bringup/program.S` and the embedded `FIRMWARE_WORDS` in
> `sim/test/test_ingrid_bringup_core.py` replace the two EBREAK termination
> points with mailbox completion: at `0x48` `sd x0, 0x7F0(x0)` (word
> `0x7E003823`), at `0x4C` a success park loop `jal x0, 0` (`0x0000006F`),
> failure at `0x50` (`addi x12, x0, 0x456` = `0x45600613`), `0x54` marker
> store (`sw x12, 8(x4)` = `0x00C22423`), and `0x58` failure park loop
> (`0x0000006F`). The three failure branches now target `0x50` (words at
> `0x1C/0x2C/0x3C` are `0x02629A63`, `0x02741063`, `0x00A49A63`); the
> binary is 92 bytes (`0x5C`). The bring-up core simulation observes the
> accepted mailbox write and asserts the legacy `STATUS.HALTED`/reason/PC
> registers remain 0. The firmware could not be reassembled in the M-mode
> worktree because the xPack RISC-V GCC toolchain is absent (`uv run ingrid
> build firmware` blocked as missing-tool); the bench's embedded words and
> assembler source were updated consistently. The description below is the
> historical pre-M-mode program and board evidence.

`sw/rv64-bringup/program.S` was assembled and linked at byte address 0 with
`sw/rv64-bringup/link.ld` using `-march=rv64i -mabi=lp64`, `.option norvc`,
`.option norelax`, and `-Wl,--no-relax`. The Ninja target `rv64-bringup`
(also part of the `firmware` group) produces the ELF, objdump disassembly
(`-M no-aliases`), raw binary, and map under `build/sw/rv64-bringup/`.
The binary is 88 bytes (`0x58`), SHA-256
`545f4eb7e4eb8c2dfc45ff548433120d1c5cd1392d59fbc048f10074f3702835`.

Disassembly (machine words and addresses are linked at 0):

```text
0000000000000000 <_start>:
   0: 01300093 addi ra,zero,19
   4: 01700113 addi sp,zero,23
   8: 002081b3 add    gp,ra,sp
   c: 40000213 addi tp,zero,1024       # 0x400
  10: 00323023 sd     gp,0(tp)
  14: 00023283 ld     t0,0(tp)
  18: 02a00313 addi t1,zero,42
  1c: 02629863 bne    t0,t1,4c <fail>
  20: 07f00393 addi t2,zero,127       # 0x7f
  24: 007200a3 sb     t2,1(tp)        # 0x401
  28: 00124403 lbu    s0,1(tp)
  2c: 02741063 bne    s0,t2,4c <fail>
  30: 00023483 ld     s1,0(tp)
  34: 00008537 lui    a0,0x8
  38: f2a50513 addi a0,a0,-214        # 0x7f2a
  3c: 00a49863 bne    s1,a0,4c <fail>
  40: 12300593 addi a1,zero,291       # 0x123
  44: 00b22423 sw     a1,8(tp)        # 0x408
  48: 00100073 ebreak                # success_ebreak
  4c: 45600613 addi a2,zero,1110      # 0x456 (fail)
  50: 00c22423 sw     a2,8(tp)        # 0x408
  54: 00100073 ebreak                # failure_ebreak
```

Recorded linked addresses: `success_ebreak = 0x48`,
`failure_ebreak = 0x54`. No compressed (16-bit) instructions are present.
Before each board run the HPS initializes the distinct sentinels:
`mem64[0x400] = 0x1122334455667788` and
`mem32[0x408] = 0x0badf00d`. A successful run must reach `status.halted = 1`,
`halt_reason = 3` (`Ebreak`), `halt_pc = 0x48`, `mem64[0x400] = 0x0000000000007f2a`,
and `mem32[0x408] = 0x00000123`; the failure path writes marker `0x00000456`
and stops at PC `0x54` with reason 3.

## Pre-hardware simulation evidence

The bring-up implementation was verified in simulation before board use
(separate from the live hardware result below):

- `sim/test/test_ingrid_bringup.py` (Verilator, 4 tests passed): reset
  values, sticky W1S control with byte-enable behavior, coherent/latched
  asynchronous status transfer, synchronized `CORE_RELEASED`.
- `sim/test/test_ingrid_bringup_core.py` (Verilator, 3 tests passed;
  50 MHz + 25 ns-average 40 MHz clocks with aligned and offset phases):
  default held reset produced zero Avalon commands even with code at 0;
  release started fetch at address 0; the exact 88-byte program completed
  with Ebreak (3) at PC `0x48` and result `0x7f2a` / marker `0x123`.
- `sim/test/test_ghrd_clock_crosser_reset.py` (Questa, 3 tests passed):
  generated handshake crosser partial-reset hazards and both-side reset
  clearing described above.
- Both new bring-up test modules also passed under Questa; the full
  `uv run ingrid test spade --sim verilator` suite passed, including the
  QEMU differential reference case (`qemu-riscv64` 11.2.0); `uv run pytest`
  passed the Python graph/config tests.

## Live board runs

The instrumented SOF (`a63a7f2b...`) was built from implementation commit
`b481f897...` and loaded explicitly with Quartus Programmer. The board was
not flashed from or written to an SD card and its root filesystem was not
replaced; `/boot/boot.scr`, DTB, and zImage hashes were unchanged before and
after (`c6f07f27...`, `a4e44871...`, `66828341...`). Each run started from a
fresh FPGA configuration. While `CONTROL == 0` the HPS wrote the complete
binary and sentinels through the existing UIO `ghrd-bram` interface, read
both back against the built binary, and only then wrote `CONTROL = 1`.
After halt, the HPS did not access RAM until synchronized status reported
halted, then captured status/reason/PC twice for stability and read the
result/marker with a bounded wait. The host HPS binary on the board was
`/tmp/ingrid-hps`, SHA-256
`8b4160c46681fcb90bb2082c993c2421e3ef8ae4c983ff470ed8cc1aa11cac2b`.

Board identity: `ingrid-de10`, `Terasic DE10-Nano`, Linux
`6.18.68 #14` armv7l, Debian 13; cable `DE-SoC [3-1]` with `SOCVHPS` and
Cyclone V `5CSEBA6U23@2` (JTAG ID `0x02D020DD`). On both runs the HPS bridge
reported enabled, SYSID `0x494e4752` (timestamp `0x6b2a6379`), UIO
`ghrd-bram` mapped `0xff220000–0xff23ffff` (128 KiB, offset 0), and the LED
PIO remained `0x7f`.

### Run 1 — fresh configuration at 13:00:51–13:00:55

Quartus Programmer command and result:

```text
quartus_pgm -c "DE-SoC [3-1]" -m jtag -o "p;<repo>/build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof@2"
Info (213045): Using programming cable "DE-SoC [3-1]"
Info (213011): Using programming file .../DE10_NANO_SoC_GHRD.sof with checksum 0x044A6691 for device 5CSEBA6U23@2
Info (209060): Started Programmer operation at Tue Dec 22 13:00:52 2026
Info (209016): Configuring device index 2
Info (209017): Device 2 contains JTAG ID code 0x02D020DD
Info (209007): Configuration succeeded -- 1 device(s) configured
Info (209011): Successfully performed operation(s)
Info (209061): Ended Programmer operation at Tue Dec 22 13:00:55 2026
Info: Quartus Prime Programmer was successful. 0 errors, 0 warnings
```

Before release, all five registers read 0 (`CONTROL=0, STATUS=0, REASON=0,
PC_LO=0, PC_HI=0`). The 11 program qwords and two sentinels were written and
verified; the complete program readback matched `program.bin` (SHA-256
`545f4eb7...`), result sentinel readback was `0x1122334455667788`, marker
sentinel readback was `0x0badf00d`. Writing `CONTROL=1` read back `1`; the
first bounded status poll returned `STATUS=0x00000003` (`HALTED` +
`CORE_RELEASED`). Two separated captures both returned `REASON=3` and
`PC=0x0000000000000048`; the first bounded data read returned
`result64=0x0000000000007f2a` and `marker32=0x00000123`. **Result: PASS**
(success EBREAK at PC `0x48`).

### Run 2 — fresh FPGA configuration at 13:01:36–13:01:40

Quartus Programmer was invoked again with the same SOF, checksum
`0x044A6691`, device 2 JTAG ID `0x02D020DD`: configuration succeeded for
1 device, 0 errors/0 warnings. Registers again read all zero before loading;
the full program and sentinel readback matched the built binary and expected
sentinels. After writing `CONTROL=1`, the first bounded status poll returned
`STATUS=0x00000003`; two captures returned `REASON=3` and
`PC=0x0000000000000048`; the bounded data read returned
`result64=0x0000000000007f2a` and `marker32=0x00000123`. **Result: PASS.**

The run harness classifies the negative outcomes explicitly: a 5 s bounded
release timeout would report `timeout`; the failure marker `0x00000456`
would report `program_reported_failure`; a different reason/PC reports
`unexpected_halt`; wrong result/marker reports a data mismatch. None of
those occurred in either run.

### Final board state

At the end of the initial runs the **tested instrumented SOF remained loaded**
(JTAG-volatile); the prior 40 MHz SOF was not restored (preserved copy:
`build/preserved/DE10_NANO_SoC_GHRD_40mhz_prior.sof`, SHA-256
`c954b807...`). The HPS bridge remains enabled, SYSID `0x494e4752`, UIO
mapping unchanged, LED PIO `0x7f`, and the core is halted at the successful
program end: `CONTROL=0x00000001`, `STATUS=0x00000003`,
`HALT_REASON=0x00000003`, `HALT_PC=0x0000000000000048`, RAM `0x400` =
`0x0000000000007f2a`, RAM `0x408` = `0x00000123`. No SD card or root
filesystem writes were made.

### Review follow-up: constrained status payload

The review replaced the broad 40-to-50 MHz false path with the targeted
synchronizer exceptions and 20 ns payload limit described above. A fresh
Platform Designer, Quartus and RBF build completed with zero errors. The
revised SOF's BLAKE3 hash is
`672c7988200abf7d479cd6258441b7a58f4304923c0252fcfe17b37c905a6175`.
At the Slow 1100 mV 100 C corner, core-clock setup slack was +2.218 ns and
hold slack +0.448 ns. The targeted report found the payload setup paths,
with worst slack +12.238 ns and no violations; the maximum-delay exception
was reported as Complete. Existing overall constraint and pin warnings
remain.

The revised SOF was loaded twice via JTAG, once per fresh run. On each run,
all control/status registers initially read zero, all 22 program words and
the result sentinels were read back, and the released core halted with
`STATUS=3`, `REASON=3` and `PC=0x48`. Both runs returned result
`0x0000000000007f2a` and marker `0x00000123`. The revised JTAG-volatile SOF
remained loaded after the second run, with the core halted at the success
instruction.

## Limitations and boundaries

- This is one short control/data-path program on one board; it does not
  claim general RV64I correctness, compliance-suite coverage, interrupts,
  caches, or privileged/Linux execution.
- The run checks the short program through the generated 40 MHz/50 MHz
  Avalon clock crossing and the new HPS status/release CDC, not full
  concurrent HPS/core RAM ownership or same-word collision behavior.
- The 40 MHz clock is verified from the generated PLL configuration and
  Quartus timing report, not measured with an oscilloscope.
- Quartus still reports the overall design as not fully constrained and
  carries pre-existing HPS DDR calibration/timing and pin-location warnings;
  a passing short program does not constitute complete timing closure.
- The JTAG-loaded image and bridge enable are volatile. The tested image
  remains loaded as recorded above; a power cycle or reset will require
  reloading the SOF and checking/re-enabling the bridge.
