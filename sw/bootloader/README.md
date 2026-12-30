# RV64 bootloader and example payload (Zig)

Freestanding Zig images for the HPS-controlled boot milestone. The interface
contract is `docs/19-hps-boot-handoff.md` §3, §6 and §7; this directory owns
the bootloader, `sw/payload/` the example raw payload, and `sw/zig/` the
reusable firmware library both apps link against.

## Build

```bash
uv run ingrid build firmware
# or individually:
ninja -f build/build.ninja bootloader payload uart-payload
```

The Zig Ninja edges build from the repository root with the pinned Zig 0.17.1
flags owned by `build.py` (`zig build-exe -fno-entry -fno-compiler-rt
-fno-unwind-tables -fno-strip -ffunction-sections -T link.ld ...`), wiring
`sw/zig/firmware.zig` as the `firmware` module and
`build/generated/ingrid_platform.zig` as the `platform` module. Outputs under
`build/sw/bootloader/` and `build/sw/payload/`:

- `bootloader.{elf,dis,bin,map,audit.txt,hex}`
- `payload.{elf,dis,bin,map,audit.txt,hex}`
- `uart-payload.{elf,dis,bin,map,audit.txt}` under `build/sw/uart-payload/`

`sw/tools/elf_views.py` generates the deterministic `.dis`/`.map` views and
fails on a region overflow; `sw/tools/check_rv64i.py` decodes every linked
instruction against the core's RV32/RV64 base + documented Zicsr/MRET/WFI
subset and checks startup/linker/raw-binary consistency; `sw/tools/bin2hex.py`
produces the Intel HEX view (one record per 64-bit word, data bytes
most-significant first). The 16 KiB boot-region limit is enforced by link
assert, ELF map/audit checks and `--max-bytes`.

## Memory layout (core byte addresses)

| Range | Use |
|---|---|
| `0x0000..0x4000` | boot region: bootloader image, `_start` at 0, `sp = 0x4000` |
| `0x4000` | HANDOFF record (64 B, eight u64 fields) |
| `0x4040` | RESULT area (64 B, example-payload convention) |
| `0x8000..0x20000` | payload region: HPS stages images only here |
| `0x20000` | mailbox, core 64-bit view |

All constants come from the generated
`build/generated/ingrid_platform.ld` / `.zig` views (rendered from `build.py`).

## Handoff and warm-restart contract (summary)

1. `_start` in `.text.entry` sets `sp`/`mtvec` and zeroes `.bss`
   (`__bss_start..__bss_end`) before calling `bootMain()`. Both `link.ld`
   (`ASSERT`) and `sw/tools/check_rv64i.py` enforce zero `.data`/`.sdata` so a
   warm restart back to PC `0x0000` always begins from identical static state
   without reloading RAM.
2. `bootMain()` zeroes the 64-byte `HANDOFF` (`0x4000`) and 64-byte `RESULT`
   (`0x4040`) regions, publishes `CORE_STATUS = CORE_READY`, raises
   `HPS_NOTIFY` (`mailbox.notifyHps()`), enables `mie.MEIE`, then sleeps in
   `wfi`, re-enabling `mstatus.MIE` each pass.
3. A machine external interrupt (`mcause = 0x8000...0B`) reads `IRQ_STATUS`;
   clear PENDING (stale level) returns immediately without re-processing.
4. Otherwise the handler latches the shadow request and validates it in the
   docs/19 §6.3 order — command (1), image bounds (2), entry point (3) — with
   64-bit unsigned, guarded, non-wrapping arithmetic.
5. Publication order (both outcomes): `HANDOFF` record, then `CORE_STATUS`
   (READY kept; BUSY only while handling, cleared by the final full-register
   replace), then `ACK`, then `mailbox.notifyHps()` last, so all result
   evidence and status are visible before `PENDING` drops and `irq_hps` rises.
6. Accepted: `a0 = 0x4000`, `a1 = 0x20000`, `sp = 0x4000`, jump to the
   validated entry. Rejected: `mret` back into the wait loop.
7. Non-mailbox traps publish `rejected`/`UNEXPECTED` (seq 0), call
   `mailbox.notifyHps()`, and return; nothing is consumed, so no handoff
   record and no ACK are written.
8. **Warm-restart image retention:** HPS warm restart (`ingrid-hps core
   restart`) resets the core, UART, CLINT, and mailbox while leaving shared
   BRAM intact and restarting execution at PC `0x0000`. The bootloader bytes in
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
