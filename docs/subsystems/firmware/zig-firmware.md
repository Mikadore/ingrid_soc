# 26 — Zig soft-core firmware tree and build path

All soft-core firmware runs on the RV64IM Spade core (plus the RV32I QEMU
`hello` smoke image) and is built with pinned **Zig `0.17.1`** through the
generated Python/Ninja build graph without Cargo. The split **32 KiB BRAM /
64 MiB DDR3** memory contract lives in `build.py`'s `PlatformMapConfig`,
[HPS Boot Handoff](../../features/hps-boot-handoff.md), and
[DDR3 Main Memory & Unified L1 Cache](../../features/ddr3-and-l1-cache.md).

## 1. Tree and ownership

All soft-core firmware lives under `sw/` (plus the standalone Zig kernel under
`kernel/`) and is built by the generated Python/Ninja graph:

- `sw/zig/` — reusable freestanding firmware library (`sw/zig/README.md`).
  `firmware.zig` exports `platform`, `arch`, `mmio`, `clint`, `mailbox`,
  `uart`, `pmp`, `cache_ctrl`, and `evidence`. It is a library, not a
  runtime/OS; apps still own their `.text.entry` reset code, `.text.handler`
  trap code, linker placement, and startup sequence.
- `sw/bootloader/bootloader.zig` + `link.ld` — resident HPS boot image +
  M-mode monitor in BRAM `[0x0000_0000, 0x0000_4000)` (padded to the full
  32 KiB / 4096-word BRAM depth in Intel HEX for Quartus M10K init); validates
  DDR3 payload requests in `[0x8000_0000, 0x8400_0000)`, issues
  `CACHE_CTRL.CMD.INVAL_ALL`, and either jumps in M-mode (`BOOT_FLAG_SMODE=0`)
  or configures 8-entry PMP, `medeleg`/`mideleg`, `mcounteren=0x7`/`scounteren=0`,
  and `m2s_events` (`0x4800..0x4FFF`) and `MRET`s into S-mode (`BOOT_FLAG_SMODE=1`).
- `sw/payload/payload.zig` + `link.ld` — minimal DDR3 payload linked at
  `0x8000_0000` (RESULT magic + incrementing counter in uncached BRAM).
- `sw/uart-payload/uart-payload.zig` + `link.ld` — DDR3-linked UART demo
  payload: polled `INGRID\r\n` boot banner, RESULT magic/counter, RX-not-empty
  IRQ echo through its own direct-mode trap handler, and `PAYLOAD_ACTIVE`
  rejection for a later mailbox doorbell without returning to the bootloader.
- `sw/umode-payload/umode-payload.zig` + `link.ld` — DDR3-linked M/U-mode +
  8-entry PMP confinement verification payload.
- `sw/uart-rx-probe/uart-rx-probe.zig` + `link.ld` — DDR3-linked fabric UART
  RX diagnostic probe.
- `sw/ddr-proof/ddr-proof.zig` + `link.ld` — **>128 KiB** DDR3 proof payload
  (~139 KiB raw image, exceeding the old 128 KiB BRAM ceiling) with
  `.ddr_high_text` placed at `0x8002_2000`, a DDR stack at `0x8002_D000`,
  and an 8-bank / 256-bit lane read/write proof reporting back via BRAM `RESULT`.
- `sw/rv64-bringup/bringup.zig` + `link.ld` — RV64I standalone bring-up
  program linked at byte address `0` (BRAM bring-up / `0x7F0` mailbox store).
- `sw/hello/hello.zig` + `link.ld` — RV32I QEMU `virt` smoke image.
- `kernel/` — standalone freestanding Zig `0.17.1` S-mode (`satp=Bare`)
  **RV64IMAC + `Zbb` + `Zicntr`** kernel linked into the 64 MiB DDR3 window
  (`0x8000_0000..0x8400_0000`, ~24 KiB compressed image + ~63.96 MiB DDR heap +
  8 KiB DDR stack, uncached BRAM `RESULT`/`HANDOFF`/`m2s_events`/`IPC v2`;
  audited with `--kind kernel --privilege s`; see `kernel/README.md`).

Platform constants always come from `build.py`'s `PlatformMapConfig` via
`pybuild.mapgen` (`build/generated/ingrid_platform.{ld,zig,json,h,rs}`), never
from duplicated literals in firmware.

## 2. RV64 `-mcmodel=medium` (`medany`) DDR3 linking at `0x8000_0000`

The Spade core **rejects** any physical fetch or data address with nonzero
upper 32 bits (`addr[63:32] != 0` raises an access fault; it never silently
truncates to 32 bits). On RV64, the default `medlow` code model emits bare
`lui rd, 0x80000`, which sign-extends bit 31 to `0xFFFF_FFFF_8000_0000` and
would immediately fault on every DDR symbol reference.

Ingrid avoids this cleanly via three enforced rules:

1. **Code model (`-mcmodel=medium` / `.code_model = .medium`):** Every
   DDR3-linked image (`payload`, `uart-payload`, `umode-payload`,
   `uart-rx-probe`, `ddr-proof`, `kernel`) compiles with Zig's RV64 `medium`
   (`medany`) code model. Because `PC` starts at zero-extended
   `0x0000_0000_8000_0000`, `auipc` + signed 12-bit offset stays strictly
   zero-extended (`0x0000_0000_8xxx_xxxx`) for every code/data/rodata/BSS
   symbol across the entire 64 MiB DDR3 window.
2. **No cross-2 GiB PC-relative symbols to BRAM/MMIO:** Symbols in low BRAM
   (`0x0000_xxxx`) or peripheral MMIO (`0x0002_xxxx`) are more than `2 GiB`
   below `0x8000_xxxx`, so DDR code never uses `la` / `auipc` to address them.
   Instead, firmware reads and writes BRAM/MMIO through compile-time unsigned
   integer constants from `platform` / `mmio.zig`, which LLVM materializes
   with zero-extended `lui`/`addi`/`slli` sequences.
3. **Static sign-extension ISA audit (`sw/tools/check_rv64i.py`):** Every
   DDR-linked ELF is statically audited during `RV64_AUDIT` to reject any bare
   `lui rd, imm` with `imm >= 0x80000` targeting a DDR symbol or paired with
   `addi`/`ld`/`sd`/`lw`/`sw`/`jalr` (catching accidental `medlow` regressions
   at build time).

## 3. Build policy and generated Ninja graph

`build.py` owns one declarative `ZigImageConfig` schema for the `sw/` images
in `pybuild/config/project.py` (plus `kernel/` via `ingrid-kernel` /
`test-kernel-host`). For every `sw/` app the exported Ninja graph emits the
same chain:

1. `ZIG_IMAGE` — `zig build-exe` from the repository root with the pinned
   Zig `0.17.1` freestanding target/CPU/optimization/code-model policy owned
   by `build.py` and executed by Ninja:
   - RV64 BRAM apps (`bootloader`, `rv64-bringup`): `-target riscv64-freestanding
     -mcpu baseline_rv64-c-m-a-f-d-zaamo-zalrsc-zca-zmmul -O ReleaseSmall
     -fno-entry -fno-compiler-rt -fno-unwind-tables -fno-strip
     -ffunction-sections -T link.ld -femit-bin=<elf>`;
   - RV64 DDR3 apps (`payload`, `uart-payload`, `umode-payload`,
     `uart-rx-probe`, `ddr-proof`): same baseline plus `-mcmodel=medium`;
   - RV32 `hello`: same policy with `riscv32-freestanding` and
     `baseline_rv32-c-m-a-f-d-zaamo-zalrsc-zca-zmmul`;
   - shared module wiring (Zig CLI `--dep` / `-M` modules):
     `firmware` = `sw/zig/firmware.zig` and `platform` =
     `build/generated/ingrid_platform.zig`; per-module target settings are
     repeated because Zig resets per-module compile settings after each `-M`
     definition.
2. `ELF_VIEWS` — `sw/tools/elf_views.py` renders deterministic `.dis`/`.map`
   views and fails on region overflow (**16 KiB** boot, **32 KiB** BRAM
   bringup, **64 MiB** DDR3 payload/kernel, 64 MiB QEMU RAM); no xPack
   GCC/Rust objdump/map tools are used.
3. `ZIG_OBJCOPY` — `zig objcopy -O binary` produces the raw image.
4. `RV64_AUDIT` — `sw/tools/check_rv64i.py` decodes every linked instruction
   against the configured ISA profile (`rv64i`, `rv64im`, or `rv64imac_zbb`
   with variable-length 16-bit/32-bit streams + `Zicntr` CSRs), enforces
   `--privilege s` for `kernel` (forbidding `mret`, M-mode CSRs outside the
   64 B `.text.smode_neg_test` probe section, and writes to read-only CSRs),
   checks undefined symbols, `_start`, startup/linker symbols, BSS/stack/region
   placement, mapping symbols, raw-binary/ELF consistency, and (for DDR3-linked
   images) the RV64 upper-32-bit sign-extension guard.
5. `BIN2HEX` — `sw/tools/bin2hex.py` produces Intel HEX (one record per 64-bit
   word MSB-first, padded to the full **32 KiB / 4096-word** BRAM depth for
   `bootloader.hex`) or `$readmemh` for `hello`; `--max-bytes` enforces the
   region size (`0x4000` for bootloader, `0x0400_0000` for DDR payloads).

Aliases `hello`, `rv64-bringup`, `bootloader`, `payload`, `uart-payload`,
`umode-payload`, `uart-rx-probe`, `ddr-proof`, `ingrid-kernel`, and the
`firmware` group are available through `uv run ingrid build firmware` and
`ninja -f build/build.ninja <alias>`.

Link scripts use `KEEP` `.text.entry`/`.text.handler` sections, separate
`.text`/`.rodata`/`.data`/`.bss` (NOLOAD), generated linker fragment `INCLUDE`
(`ingrid_platform.ld`), and link `ASSERT`s on region ends so entry bytes and
trap handlers cannot be garbage-collected or reordered.

## 4. Verification

```bash
uv run ingrid build firmware             # all sw/ apps + kernel/ + ISA/sign-ext audits
ninja -f build/build.ninja test-kernel-host  # Zig host unit tests for kernel/
uv run pytest tests/test_zig_firmware.py -v  # firmware schema, link, ISA & DDR sign-ext tests
```

Current linked binary sizes (Zig `0.17.1`, `-O ReleaseSmall`):
`bootloader.bin` ~2.8 KiB (resident bootloader + M-mode monitor in 16 KiB BRAM
boot region leaving >13 KiB / ≥2 KiB M-stack, padded to 4096 words / 32 KiB
HEX), `payload.bin` ~160 B, `uart-payload.bin` ~665 B, `umode-payload.bin`
~1,968 B, `uart-rx-probe.bin` ~1,894 B, `ddr-proof.bin` ~139 KiB (>128 KiB
DDR3 proof), `kernel.bin` ~23.7 KiB (RV64IMAC+Zbb+Zicntr S-mode kernel).
Runtime execution of bootloader → DDR3 payloads (including `ddr-proof.bin` and
`kernel.bin`) is verified in Cocotb (`ingrid_boot_slice_sim`) and the
Verilator HPS fabric simulator (`uv run ingrid test hps-sim`); live DE10-Nano
board validation of the DDR3 path remains an explicit board-session step.
