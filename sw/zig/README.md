# Ingrid Zig firmware library (`sw/zig/`)

Reusable, freestanding, compile-time Zig helpers shared by the Ingrid soft-core
apps under `sw/`. This is a library, not a runtime or OS: apps still provide
their own `.text.entry` reset code, `.text.handler` trap code, linker placement
and startup logic. It leaves room for a future Zig runtime/OS without building
one now.

- `firmware.zig` — root library module exporting `platform`, `arch`, `mmio`,
  `clint`, `mailbox`, `uart`, `pmp`, `cache_ctrl`, and `evidence`.
- `arch.zig` — RV64I/Zicsr machine-mode trap/handoff helpers (`mcause`/`mtvec`/
  `mie`/`mstatus`/`mepc`/`mtval`, M/U privilege constants, MRET/WFI,
  `enterUserMode`, `currentPc`, `readSp`, zero-extended boot-stack handoff jump
  into DDR3) and `arch.cache_ctrl` (re-exported as `firmware.cache_ctrl`:
  `0x20300` `ingrid_cache_ctrl` `invalidateAll`/`drain`/`readStatus`/etc.).
- `mmio.zig` — explicit volatile byte-addressed MMIO helpers (safe from DDR3
  code without cross-2 GiB PC-relative symbols).
- `clint.zig` — core-domain CLINT (`MSIP`, `MTIME`, `MTIMECMP`) helpers.
- `mailbox.zig` — HPS boot handoff mailbox protocol operations: READY/NONE
  publication, BUSY marking, guarded overflow-free DDR3 payload request
  validation (`[0x8000_0000, 0x8400_0000)` with zero upper 32 bits),
  HANDOFF-first / CORE_STATUS / ACK / `notifyHps()` publication,
  `HPS_NOTIFY` helpers (`notifyHps()`, `readHpsNotify()`, `hpsNotifyPending()`,
  `hpsNotifyCount()`) usable by both the bootloader and unsolicited payloads,
  and unexpected-trap / payload-active rejection paths (bootloader executes
  `cache_ctrl.invalidateAll()` before jumping into a newly staged DDR3
  payload).
- `uart.zig` — fabric Avalon-MM UART helpers (control/status accesses, DATA
  lane-0 byte writes, RX drain/echo, sticky error W1C, combined external IRQ
  source checks).
- `pmp.zig` — RV64 PMP CSR definitions/helpers (`pmpcfg0`, `pmpaddr0..7`,
  OFF/TOR/NA4/NAPOT encodings, cfg byte bitfields).
- `evidence.zig` — RESULT area magic/counter helpers using generated constants.

Platform constants come from `build/generated/ingrid_platform.zig`, rendered
from `build.py`'s `PlatformMapConfig` by `pybuild.mapgen`; the Ninja graph
wires it as the named `platform` module. No register/offset constant is
duplicated by hand here. Apps are built only through Zig module wiring in
`build.py`/`pybuild/ninja/graph.py` (no separate build system).
