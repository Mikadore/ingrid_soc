# RV64 bootloader and example payload

Freestanding images for the HPS-controlled boot milestone. The interface
contract is `docs/19-hps-boot-handoff.md` §3, §6 and §7; this directory owns
the bootloader, `sw/payload/` the example raw payload.

## Build

    ninja -f build/build.ninja bootloader payload

Outputs `build/sw/bootloader/bootloader.{elf,dis,bin,map,hex}` and
`build/sw/payload/payload.{elf,dis,bin,map,hex}`. `build.py` owns the flags
and the Intel HEX view (`sw/tools/bin2hex.py`, one record per 64-bit word,
data bytes most-significant first); the 16 KiB boot-region limit is enforced at conversion
time with `--max-bytes 0x4000`.

## Memory layout (core byte addresses)

| Range | Use |
|---|---|
| `0x0000..0x4000` | boot region: bootloader image, `_start` at 0, `sp = 0x4000` |
| `0x4000` | HANDOFF record (64 B, eight u64 fields) |
| `0x4040` | RESULT area (64 B, example-payload convention) |
| `0x8000..0x20000` | payload region: HPS stages images only here |
| `0x20000` | mailbox, core 64-bit view |

All constants come from the generated
`build/generated/ingrid_platform.h` / `.ld` (rendered from `build.py`).

## Handoff contract (summary)

1. `_start` sets `sp`/`mtvec`, publishes `CORE_STATUS = CORE_READY`, enables
   `mie.MEIE`, then sleeps in `wfi`, re-enabling `mstatus.MIE` each pass.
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
`mret`, or reuses the boot stack corrupts the machine. The example payload
never returns — it writes the RESULT magic and then spins writing an
incrementing counter (`1, 2, 3, ...`) as liveness evidence.
