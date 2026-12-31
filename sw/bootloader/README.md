# RV64 bootloader, resident M-mode monitor & example payloads (Zig)

Freestanding Zig images for the HPS-controlled boot contract
([HPS Boot Handoff](../../docs/features/hps-boot-handoff.md),
[Supervisor Mode & Resident M-Monitor](../../docs/features/s-mode-and-monitor.md),
and [DDR3 Main Memory & Unified L1 Cache](../../docs/features/ddr3-and-l1-cache.md));
this directory owns the resident BRAM bootloader + S-mode M-monitor,
`sw/payload/` the minimal DDR3 payload, `sw/ddr-proof/` the >128 KiB DDR3
proof payload, and `sw/zig/` the reusable firmware library all apps link
against.

## Build

```bash
uv run ingrid build firmware
# or individually:
ninja -f build/build.ninja bootloader payload uart-payload ddr-proof
```

The Zig Ninja edges build from the repository root with the pinned Zig 0.17.1
flags owned by `build.py` (`zig build-exe -fno-entry -fno-compiler-rt
-fno-unwind-tables -fno-strip -ffunction-sections -T link.ld ...`, plus
`-mcmodel=medium` for all DDR3-linked payloads), wiring `sw/zig/firmware.zig`
as the `firmware` module and `build/generated/ingrid_platform.zig` as the
`platform` module. Outputs under `build/sw/<app>/`:

- `bootloader.{elf,dis,bin,map,audit.txt,hex}` (padded to 32 KiB / 4096 × 64-bit words for Quartus BRAM init)
- `payload.{elf,dis,bin,map,audit.txt,hex}`
- `uart-payload.{elf,dis,bin,map,audit.txt}`, `ddr-proof.{elf,dis,bin,map,audit.txt}`, etc.

`sw/tools/elf_views.py` generates the deterministic `.dis`/`.map` views and
fails on a region overflow; `sw/tools/check_rv64i.py` decodes every linked
instruction against the core's RV32/RV64 base + documented Zicsr/MRET/WFI
subset, enforces the RV64 upper-32-bit sign-extension guard on DDR3 payloads,
and checks startup/linker/raw-binary consistency; `sw/tools/bin2hex.py`
produces the Intel HEX view (one record per 64-bit word, data bytes
most-significant first). The 16 KiB boot-region limit (`0x4000`) and 64 MiB
DDR3 payload limit (`0x0400_0000`) are enforced by link asserts, ELF map/audit
checks, and `--max-bytes`.

## Memory layout (core byte addresses)

| Range | Size | Use |
|---|---:|---|
| `0x0000_0000..0x0000_3FFF` | 16 KiB | Uncached BRAM boot/monitor region: image (`<= 14 KiB`, `_start` at `0`), dedicated 2 KiB M-stack (`0x3800..0x4000`, `sp = mscratch = 0x4000`) |
| `0x0000_4000..0x0000_403F` | 64 B | Uncached BRAM `HANDOFF` record (`INGRIDHO`, eight `u64` fields) |
| `0x0000_4040..0x0000_407F` | 64 B | Uncached BRAM `RESULT` area (example-payload / kernel evidence) |
| `0x0000_4800..0x0000_4FFF` | 2 KiB | Uncached BRAM `m2s_events` SPSC queue (`INGRM2S1`, 16×64 B slots + 896 B `USB_TX_BUF` at `0x4C80`) |
| `0x0000_5000..0x0000_7FFF` | 12 KiB | Uncached BRAM IPC v2 shared window (HPS↔S-kernel only; never touched by M-monitor) |
| `0x0002_0000..0x0002_00FF` | 256 B | `ingrid_mailbox` core 64-bit view |
| `0x0002_0300..0x0002_03FF` | 256 B | `ingrid_cache_ctrl` core 64-bit view (`CMD.INVAL_ALL` before jump) |
| `0x8000_0000..0x83FF_FFFF` | 64 MiB | DDR3 payload window (HPS physical `0x3000_0000..0x33FF_FFFF`, UIO `ingrid-ddr`): HPS stages images only here |

All constants come from the generated
`build/generated/ingrid_platform.ld` / `.zig` views (rendered from `build.py`).

## Handoff and warm-restart contract (summary)

1. `_start` in `.text.entry` sets `sp`/`mtvec` and zeroes `.bss`
   (`__bss_start..__bss_end`) before calling `bootMain()`. Both `link.ld`
   (`ASSERT`) and `sw/tools/check_rv64i.py` enforce zero `.data`/`.sdata` so a
   warm restart back to PC `0x0000` always begins from identical static state
   without reloading BRAM.
2. `bootMain()` zeroes the 64-byte `HANDOFF` (`0x4000`) and 64-byte `RESULT`
   (`0x4040`) regions, publishes `CORE_STATUS = CORE_READY`, raises
   `HPS_NOTIFY` (`mailbox.notifyHps()`), enables `mie.MEIE`, then sleeps in
   `wfi`, re-enabling `mstatus.MIE` each pass.
3. A machine external interrupt (`mcause = 0x8000...0B`) reads `IRQ_STATUS`;
   clear PENDING (stale level) returns immediately without re-processing.
4. Otherwise the handler latches the shadow request and validates it in the
   contract order — command (1), DDR3 image bounds inside
   `[0x8000_0000, 0x8400_0000)` with zero upper 32 bits (2), and 4-byte
   aligned entry point inside the image (3) — with 64-bit unsigned, guarded,
   non-wrapping arithmetic.
5. On acceptance, before publishing the boot result and transferring control,
   the bootloader calls `cache_ctrl.invalidateAll()` (`CACHE_CTRL.CMD.INVAL_ALL`
   + poll `STATUS.BUSY == 0`) so `ingrid_cache_l1_v0` drops any stale cached
   lines and refills from the newly staged DDR3 image (completes in 1 cycle via
   its 512-bit valid FF bitmask with zero DDR traffic).
6. Publication order (both outcomes): `HANDOFF` record, then `CORE_STATUS`
   (READY kept; BUSY only while handling, cleared by the final full-register
   replace), then `ACK`, then `mailbox.notifyHps()` last, so all result
   evidence and status are visible before `PENDING` drops and `irq_hps` rises.
7. Accepted (`REQ_META[31:8] & BOOT_FLAG_SMODE == 0`, legacy M-mode):
   `a0 = 0x4000`, `a1 = 0x20000`, `sp = 0x4000`, 64-bit register jump (`jr`) to
   the validated zero-extended DDR3 `entry_pc`.
   Accepted (`BOOT_FLAG_SMODE == 1`, S-mode behind resident M-monitor):
   initializes `m2s_events` (`0x4800..0x4FFF`), configures 7 NAPOT PMP entries
   (M-only boot/monitor, mailbox, CLINT; S/U RW shared BRAM, UART, cache_ctrl;
   S/U RWX 64 MiB DDR3), sets `medeleg = 0x01FF`, `mideleg = 0x0222`,
   `mcountinhibit = 0`, `mcounteren = 0x7`, `scounteren = 0`, `mscratch = 0x4000`,
   installs `mtvec = monitorTrapEntry`, enables `mie.MEIE`, publishes
   `HANDOFF`/`CORE_STATUS`/`ACK`/`HPS_NOTIFY`, and executes `MRET` into S-mode
   with `a0 = 0x4000`, `a1 = 0x20000`, `a2 = 0x4800`, `sp = 0`. During S-mode
   execution, the resident monitor services S→M SBI `ECALL`s (`FID 0..4`),
   `MTI -> STIP`, and `MEI` mailbox (`CMD_IPC`, `CMD_EVENT(USB_TX_DATA)`,
   `CMD_BOOT -> PAYLOAD_ACTIVE`) and UART RX forwarding via `m2s_events` +
   `mip.SSIP = 1`.
   Rejected: `mret` back into the wait loop.
8. Non-mailbox traps publish `rejected`/`UNEXPECTED` (seq 0), call
   `mailbox.notifyHps()`, and return; nothing is consumed, so no handoff
   record and no ACK are written.
9. **Warm-restart image retention:** HPS warm restart (`ingrid-hps core
   restart`) runs the 6 low-bus barriers, DDR3 dirty-bank drain, and
   L1 cache invalidation, then resets the core, UART, CLINT, PLIC, mailbox, and
   `ingrid_cache_ctrl` while leaving the 32 KiB shared BRAM intact and
   restarting execution at PC `0x0000`. The bootloader bytes in
   `[0x0000, _bootloader_end)` must therefore not be overwritten while
   restarting between payloads.

## No-return rule

The bootloader keeps no resume context: a payload that returns, executes
`mret`, or reuses the boot stack corrupts the machine; returning to the
bootloader for a new payload is performed via HPS-requested warm core restart.
The example Zig payload never returns — it writes the RESULT magic and then
spins writing an incrementing counter (`1, 2, 3, ...`) as liveness evidence.
The Zig UART demo payload (`sw/uart-payload/`) keeps that rule and additionally
installs its own direct-mode trap handler for the fabric-UART RX IRQ echo and
`PAYLOAD_ACTIVE` rejection (calling `mailbox.notifyHps()` after each
`PAYLOAD_ACTIVE` rejection). Payloads may also call `mailbox.notifyHps()`
unsolicited to wake HPS userspace without an HPS-to-core doorbell.
