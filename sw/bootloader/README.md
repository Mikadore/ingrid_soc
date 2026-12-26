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

## Handoff contract (summary)

1. `_start` in `.text.entry` sets `sp`/`mtvec`, publishes
   `CORE_STATUS = CORE_READY`, enables `mie.MEIE`, then sleeps in `wfi`,
   re-enabling `mstatus.MIE` each pass.
2. A machine external interrupt (`mcause = 0x8000...0B`) reads `IRQ_STATUS`;
   clear PENDING (stale level) returns immediately without re-processing.
3. Otherwise the handler latches the shadow request and validates it in the
   docs/19 §6.3 order — command (1), image bounds (2), entry point (3) — with
   64-bit unsigned, guarded, non-wrapping arithmetic.
4. Publication order (both outcomes): HANDOFF record, then `CORE_STATUS`
   (READY kept; BUSY only while handling, cleared by the final full-register
   replace), then `ACK` last, so the result is visible before PENDING drops
   and a stale ACK can never clear a newer doorbell.
5. Accepted: `a0 = 0x4000`, `a1 = 0x20000`, `sp = 0x4000`, jump to the
   validated entry. Rejected: `mret` back into the wait loop.
6. Non-mailbox traps publish `rejected`/`UNEXPECTED` (seq 0) and return;
   nothing is consumed, so no handoff record and no ACK are written.

## No-return rule

The bootloader keeps no resume context: a payload that returns, executes
`mret`, or reuses the boot stack corrupts the machine. The example Zig
payload never returns — it writes the RESULT magic and then spins writing an
incrementing counter (`1, 2, 3, ...`) as liveness evidence. The Zig UART demo
payload (`sw/uart-payload/`) keeps that rule and additionally installs its own
direct-mode trap handler for the fabric-UART RX IRQ echo and `PAYLOAD_ACTIVE`
rejection.
