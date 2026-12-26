# 26 — Zig soft-core firmware tree and build path

Status: migrated on `codex/ingrid-firmware-zig` and integrated onto the
coordinator branch `codex/ingrid-hps-rust-migration` (2026-12-26).
This document supersedes the Rust-payload build path used in docs/22 and the
C/assembly firmware build path used in older docs. The frozen boot/handoff/
mailbox/UART contract in docs/19 and `build.py`'s `PlatformMapConfig` is
unchanged; docs/19 remains the authoritative contract.

## 1. Tree and ownership

All soft-core firmware lives in one Zig-based tree under `sw/` and is built by
the generated Python/Ninja graph without Cargo:

- `sw/zig/` — reusable freestanding firmware library. `firmware.zig` exports
  `platform`, `arch.zig`, `mmio.zig`, `mailbox.zig`, `uart.zig` and
  `evidence.zig`. It is a library, not a runtime/OS; apps still own their
  `.text.entry` reset code, `.text.handler` trap code, linker placement and
  startup sequence. This deliberately leaves room for a future Zig runtime/OS
  without building one now.
- `sw/bootloader/bootloader.zig` + `link.ld` — HPS boot image from docs/19 §6.
- `sw/payload/payload.zig` + `link.ld` — example raw payload (RESULT magic +
  incrementing counter).
- `sw/uart-payload/uart-payload.zig` + `link.ld` — migrated UART demo payload
  that replaces the former Rust payload: polled `INGRID\r\n` boot banner,
  RESULT magic/counter in `.bss`, RX-not-empty IRQ echo through its own
  direct-mode trap handler, and `PAYLOAD_ACTIVE` rejection for a later mailbox
  doorbell without returning/jumping to the bootloader.
- `sw/rv64-bringup/bringup.zig` + `link.ld` — RV64I bring-up program linked at
  byte address 0; computes/stores/loads `42` at `0x400`, byte-lane checks
  `0x7f` at `0x401`, full-word `0x7f2a`, success marker `0x123` at `0x408` +
  completion mailbox store at `0x7f0` + RV64I self-branch park (failure marker
  `0x456`, no `0x7f0` write).
- `sw/hello/hello.zig` + `link.ld` — RV32I QEMU virt / FPGA BRAM smoke image
  replacing C/assembly `main.c`/`start.S`/`build.sh`.
- Removed firmware sources: `sw/rust-payload/**`, `sw/bootloader/bootloader.S`,
  `sw/payload/payload.S`, `sw/rv64-bringup/program.S`, and the old
  `sw/hello/main.c`, `start.S`, `build.sh`.

Platform constants always come from `build.py`'s `PlatformMapConfig` via
`pybuild.mapgen` (`build/generated/ingrid_platform.{ld,zig,json,h,rs}`), never
from duplicated literals in firmware. No register-map, mailbox, RTL or
FPGA-flow contract changed in this migration.

## 2. Build policy and generated Ninja graph

`build.py` owns one declarative `ZigImageConfig` schema for all five images
in `pybuild/config/project.py`. For every app the exported Ninja graph emits
the same chain:

1. `ZIG_IMAGE` — `zig build-exe` from the repository root with the pinned
   Zig 0.17.1 freestanding target/Cpu/optimization policy owned by `build.py`
   and executed by Ninja:
   - RV64 apps: `-target riscv64-freestanding
     -mcpu baseline_rv64-c-m-a-f-d-zaamo-zalrsc-zca-zmmul -O ReleaseSmall
     -fno-entry -fno-compiler-rt -fno-unwind-tables -fno-strip
     -ffunction-sections -T link.ld -femit-bin=<elf>`;
   - RV32 hello: same policy with `riscv32-freestanding` and
     `baseline_rv32-c-m-a-f-d-zaamo-zalrsc-zca-zmmul`;
   - shared module wiring (Zig CLI `--dep` / `-M` modules):
     `firmware` = `sw/zig/firmware.zig` and `platform` =
     `build/generated/ingrid_platform.zig`; per-module target settings are
     repeated because Zig resets per-module compile settings after each `-M`
     definition.
   - `build.py` keeps the descriptive legacy flag labels for docs contract
     tests, but policy execution is the Zig target/Cpu/optimize fields.
2. `ELF_VIEWS` — `sw/tools/elf_views.py` renders deterministic `.dis`/`.map`
   views and fails on region overflow (16 KiB boot, 96 KiB payload, 128 KiB
   RAM/bringup, 64 MiB QEMU RAM); no xPack GCC/Rust objdump/map tools are used.
3. `ZIG_OBJCOPY` — `zig objcopy -O binary` produces the raw image.
4. `RV64_AUDIT` — rewritten `sw/tools/check_rv64i.py` decodes every linked
   instruction against RV32I/RV64I base + documented Zicsr/MRET/WFI subset,
   checks undefined symbols, `_start`, startup/linker symbols, BSS/stack/
   region placement, mapping symbols and raw-binary/ELF consistency. It
   supports ELF32/ELF64, Zig linker sections (`.text.entry`, `.text.handler`,
   `.text`) and plain Zig `$x` mapping symbols.
5. `BIN2HEX` — retained `sw/tools/bin2hex.py` produces Intel HEX (one record
   per 64-bit word MSB-first, padded to full RAM depth for bootloader HEX) or
   `$readmemh` for hello; `--max-bytes` enforces the image region size.

Aliases `hello`, `rv64-bringup`, `bootloader`, `payload`, `uart-payload` and
the `firmware` group are available through `uv run ingrid build firmware` and
`ninja -f build/build.ninja <alias>`. The `rust-payload` alias is removed;
`uart-payload` replaces it.

Link scripts use `KEEP` `.text.entry`/`.text.handler` sections, separate
`.text`/`.rodata`/`.data`/`.bss` (NOLOAD), generated linker fragment INCLUDE,
and link `ASSERT`s on region ends so entry bytes and trap handlers cannot be
garbage-collected or reordered.

## 3. Simulation artifact migration

`sim/test/test_ingrid_boot_slice_rust.py` was renamed to
`sim/test/test_ingrid_boot_slice_zig_uart.py`; its assertions preserve the
boot-slice contract (boot handoff, polled UART banner over the real slave,
RESULT magic/counter BSS-clear evidence, preserved `sp = 0x4000`, RX IRQ echo
and `PAYLOAD_ACTIVE` rejection of a later mailbox request). `build.py`'s
`SimConfig` names the test `test_ingrid_boot_slice_zig_uart` and stages
`build/sw/uart-payload/uart-payload.bin`. No simulation suite was executed
during this migration; the test artifact is wired as Ninja input/build path
only.

## 4. Interface needs resolved during coordinator integration

- `pybuild/tools/spec.py` is owned by the coordinator flow and was updated on
  integration: `ToolId.ZIG` is required by `TargetId.FIRMWARE` and
  `TargetId.SOC`; `ToolId.CARGO` is required only by `TargetId.HPS` (HPS Rust
  workspace); `ToolId.RISCV_NONE_ELF_GCC` has no target requirement (kept as
  optional historical toolchain). `toolchain/install-zig.sh` installs the
  pinned Zig 0.17.1 into `toolchain/`.
- Existing test fixtures and expectations in `tests/` (`test_ninja.py`,
  `test_zig_firmware.py`, `test_config.py`, `test_tools.py`, `conftest.py`)
  were updated to the Zig firmware schema and Rust HPS schema during
  integration; no test suite was run per the migration validation rule.
- `pybuild/mapgen.py` keeps rendering the additive HPS Rust
  `ingrid_platform.rs` view alongside the Zig firmware view and existing
  C/ld/SV/JSON views; no register-map constant changed.

## 5. Validation performed (non-test build/compile checks only)

Commands used from the checkout root with the pinned Zig binary supplied by
override (the checkout-local `toolchain/zig-0.17.1` was not installed at
validation time in this worktree):

```bash
uv run ingrid graph firmware --tool zig=<pinned-zig-0.17.1> --list
uv run ingrid build firmware --tool zig=<pinned-zig-0.17.1>
```

Results:

- Graph generation `rc=0`; all five firmware image targets (hello,
  rv64-bringup, bootloader, payload, uart-payload) and the `firmware` group
  alias listed `ready`.
- `ingrid build firmware` completed 24 Ninja edges with `rc=0`, compiling and
  linking all five ELFs, generating `.dis`/`.map` views, running all five ISA
  audits (`ISA audit: PASS`), and emitting HEX views. Raw image sizes:
  hello 198 B, rv64-bringup 108 B, bootloader 568 B, payload 56 B,
  uart-payload 657 B. Bootloader `.text.entry` `_start` at `0x0`,
  `.text.handler` at 4-byte aligned `0x18`; uart-payload `.text.entry` at
  `0x8000`, handler `0x8030`, BSS counter at `0x8298` and `_payload_end`
  `0x82a0`; bringup success/failure markers and `0x7f0` completion store
  verified in disassembly; hello 32-bit RV32I instructions verified.
- `elf_views.py` region check PASS for each image; bootloader Intel HEX is
  16384-word RAM depth padded (71 image words + zero padding), payload HEX
  7 words. `bin2hex.py --max-bytes` enforcement passed for bootloader/payload.
- A deliberate too-small-region run of `elf_views.py` fails with `region
  check FAILED` (rc=1), confirming overflow enforcement is active.
- No pytest, cocotb, `ingrid test` or hardware run was executed. Hardware boot
  remains manual/unverified; no SD card or board was touched.

Coordinator integration checks (non-test build/compile commands only) confirmed
the same results on `codex/ingrid-hps-rust-migration`: `uv run ingrid doctor
--target firmware --tool zig=<pinned>` now reports all required dependencies
present, `uv run ingrid graph all --tool zig=<pinned> --list` lists every
firmware target ready, `uv run ingrid build firmware --tool zig=<pinned>`
finished all 24 Ninja edges with all five `ISA audit: PASS`, and
`uv run ingrid build hps` rebuilt the static ARM Cortex-A9 CLI.
