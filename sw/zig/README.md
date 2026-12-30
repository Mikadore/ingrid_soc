# Ingrid Zig firmware library (`sw/zig/`)

Reusable, freestanding, compile-time Zig helpers shared by the Ingrid soft-core
apps under `sw/`. This is a library, not a runtime or OS: apps still provide
their own `.text.entry` reset code, `.text.handler` trap code, linker placement
and startup logic. It leaves room for a future Zig runtime/OS without building
one now.

- `firmware.zig` — root library module exporting `platform`, `arch`, `mmio`,
  `clint`, `mailbox`, `uart`, `pmp` and `evidence`.
- `arch.zig` — RV64I/Zicsr machine-mode trap/handoff helpers (`mcause`/`mtvec`/
  `mie`/`mstatus`/`mepc`/`mtval`, M/U privilege constants, MRET/WFI,
  `enterUserMode`, boot-stack handoff jump).
- `mmio.zig` — explicit volatile byte-addressed MMIO helpers.
- `clint.zig` — core-domain CLINT (`MSIP`, `MTIME`, `MTIMECMP`) helpers.
- `mailbox.zig` — docs/19 mailbox protocol operations: READY/NONE publication,
  BUSY marking, guarded overflow-free request validation in §6.3 order,
  HANDOFF-first / CORE_STATUS / ACK / `notifyHps()` publication,
  `HPS_NOTIFY` helpers (`notifyHps()`, `readHpsNotify()`, `hpsNotifyPending()`,
  `hpsNotifyCount()`) usable by both the bootloader and unsolicited payloads,
  and unexpected-trap / payload-active rejection paths.
- `uart.zig` — fabric Avalon-MM UART helpers for docs/23 (control/status
  accesses, DATA lane-0 byte writes, RX drain/echo, sticky error W1C,
  combined external IRQ source checks).
- `pmp.zig` — RV64 PMP CSR definitions/helpers (`pmpcfg0`, `pmpaddr0..7`,
  OFF/TOR/NA4/NAPOT encodings, cfg byte bitfields).
- `evidence.zig` — RESULT area magic/counter helpers using generated constants.

Platform constants come from `build/generated/ingrid_platform.zig`, rendered
from `build.py`'s `PlatformMapConfig` by `pybuild.mapgen`; the Ninja graph
wires it as the named `platform` module. No register/offset constant is
duplicated by hand here. Apps are built only through Zig module wiring in
`build.py`/`pybuild/ninja/graph.py` (no separate build system).
