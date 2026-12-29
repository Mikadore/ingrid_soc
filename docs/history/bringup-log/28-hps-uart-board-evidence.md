# 28 — DE10-Nano Rust HPS, Zig UART payload, and Pi Zero board evidence

Status date: 2026-12-26. Tree: `master` at `29c45c7`.

This document records the first DE10-Nano hardware verification of:

- the migrated **Rust** HPS userspace library/CLI (`build/hps/ingrid-hps`,
  `ingrid-hps 0.1.0`, static ARM Cortex-A9 EABI5),
- the migrated **Zig** soft-core UART demo payload
  (`build/sw/uart-payload/uart-payload.bin`, 657 bytes), and
- live fabric UART TX output (`INGRID\r\n`) captured over the DE10-Nano
  Arduino header (`FABRIC_UART_TX` / `PIN_AG13`) by the Raspberry Pi Zero 2 W
  (`/dev/serial0` at 115200 8N1).

Two full runs were performed on the same hardware setup: an initial bring-up
run and a cold-boot rerun after power-cycling both boards.

## 1. Tested artifacts and hosts

| Artifact / Host | Details | SHA-256 / Version |
|---|---|---|
| Programmed GHRD SOF | `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof` (7,461,156 B; Dec 25 UART build at `e15fd98`, `FABRIC_UART_TX=AG13`, `FABRIC_UART_RX=AF13`, prior to RV64M) | `0403e585f852584275e5173ae38e2e2c7c201c038e0173f15f079c07d7e9fbf3` |
| Rust HPS CLI | `build/hps/ingrid-hps` (1.5 MiB, ARM EABI5 static musl, `ingrid-hps 0.1.0`) | `08ccb77108400a1cc3e8b407be4c5db9a66a2fe59f273ce6cb8b0f358ebbaced` |
| Zig UART payload | `build/sw/uart-payload/uart-payload.bin` (657 B, ISA audit `PASS`) | `3309ff846a37c41dfd05359d89181cff0afa65f9f66b5e231d5182c2fbeb1436` |
| DE10-Nano (`de10nano`) | `Linux ingrid-de10 6.18.68 #16 SMP armv7l`; cmdline includes `uio_pdrv_genirq.of_id=uio_pdrv_genirq`; UIO bindings `uio0: ghrd-bram`, `uio1: ingrid-mbox` | JTAG `DE-SoC [3-1]`, `@1` `SOCVHPS` (`0x4BA00477`), `@2` `5CSEBA6` (`0x02D020DD`) |
| Raspberry Pi Zero 2 W (`pi-zero`) | `Linux pi-zero 6.18.65+rpt-rpi-v8 aarch64`; `/dev/serial0 -> ttyS0`; `enable_uart=1`; `serial-getty` inactive; `pinctrl get 14,15` reports `GPIO14 = TXD1`, `GPIO15 = RXD1` | Serial capture via Python `termios` (115200 8N1 raw) |

Both `build/hps/ingrid-hps` (`uv run ingrid build hps`) and
`build/sw/uart-payload/uart-payload.bin` (`uv run ingrid build firmware`)
were built locally from `master` (`29c45c7`) before copying to
`de10nano:/tmp/`. No SD card was written; FPGA configuration was performed
explicitly over JTAG.

## 2. Explicit JTAG programming and Rust HPS bring-up

Each run started from an unprogrammed FPGA (`fpga0/state = power off`):

```bash
scp build/hps/ingrid-hps build/sw/uart-payload/uart-payload.bin de10nano:/tmp/
quartus_pgm -c "DE-SoC [3-1]" -m jtag \
  -o "p;build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof@2"
```

Quartus Programmer succeeded on both runs (`Configuration succeeded -- 1
device(s) configured`, `0 errors, 0 warnings`, checksum `0x0467162C`).

Rust `ingrid-hps 0.1.0` commands verified on `de10nano`:

- `ghrd bridge enable`: enabled the lightweight HPS-to-FPGA bridge
  (`reset 0x00000007 -> 0x00000005`, `SYSID 0x494e4752`).
- `ghrd status`: `enabled`, `System ID: 0x494e4752 (expected 0x494e4752)`,
  `Timestamp: 0x6b2edd06`.
- `uio list` / `bram info` / `mbox info`:
  - `uio0` (`ghrd-bram`, `bram@20000`): `0xff220000..0xff23ffff` (128 KiB),
    range check `OK`.
  - `uio1` (`ingrid-mbox`): `0xff208000..0xff208fff`, `ID: 0x494e47524d424f58 (ok)`,
    `CAPS: 0x00000000001f0001 (version 1, expected 1: ok)`.
- `bram read --offset 0 --width 32 --count 4`: confirmed bootloader words
  `0x00004137`, `0x00000297`, `0x03028293`, `0x30529073`.
- `bram write --offset 0x8000 --width 64 --value 0x0123456789abcdef` followed
  by `bram read`: write verified (`0x0123456789abcdef`).
- `ghrd led get` / `set --value 0x2a` / `get`: `0x7f -> 0x2a -> 0x2a`.
- `core release`: `CONTROL 0x00000001: CORE_RELEASE yes`,
  `STATUS 0x00000002: HALTED no, CORE_RELEASED yes`.
- `mbox status` (post-release): `CORE_STATUS: 0x0000000000000001`
  (`CORE_READY: yes`, `CORE_BUSY: no`, `DOORBELL_COUNT: 0`).

## 3. Boot run, fabric UART TX banner, and second doorbell rejection

With `pi-zero` listening on `/dev/serial0` (115200 8N1 raw, flushed prior to
ringing the doorbell), `de10nano` executed:

```bash
/tmp/ingrid-hps boot run --payload /tmp/uart-payload.bin --seq 1
```

Observed results on both runs (values below from the cold-boot rerun):

```text
Payload: /tmp/uart-payload.bin (657 bytes)
Staging: base 0x8000, entry 0x8000, seq 1, timeout 2000 ms
Staged and verified 657 bytes at 0x8000
Request staged and verified: cmd BOOT, entry 0x8000, seq 1
Doorbell rung; waiting up to 2000 ms for the core result
Core result: accepted (seq 1, reason none)
Handoff: magic 0x494e47524944484f seq 1 state accepted (1) reason none (0x0)
Handoff: entry_pc 0x8000 img_base 0x8000 img_len 657 mailbox_base 0x20000
Payload evidence: magic 0x494e475249444f4b counter 0x274 -> 0x7583 (advancing)
```

- **RESULT area (`0x4040`)**: `0x494e475249444f4b` (`INGRIDOK`) with counter
  advancing continuously (`0x26f -> 0x757f -> 0x201f87 -> 0x220c00 -> 0x224c3e`
  on run 1; `0x274 -> 0x7583 -> 0x18ae79 -> 0x1a9abc -> 0x1ad7f8` on the
  cold-boot rerun).
- **Fabric UART TX (`DE10-Nano -> pi-zero`)**: `pi-zero` captured
  `494e475249440d0a` (`b'INGRID\r\n'`) cleanly on both runs.
- **Second doorbell (`--seq 2`)**: sending
  `/tmp/ingrid-hps boot run --payload /tmp/uart-payload.bin --seq 2` while
  the Zig UART payload was active produced:
  - `CORE_STATUS: 0x0000000200000621` (`CORE_READY: yes`, `CORE_BUSY: no`,
    `LAST_RESULT: rejected (2)`, `LAST_REASON: payload_active (0x6)`,
    `LAST_SEQ: 2`, `DOORBELL_COUNT: 2`).
  - `IRQ_STATUS`: `PENDING: clear`, `OVERRUN: clear`, `ACK_ERROR: clear`.
  - The payload counter continued advancing after the rejection.

## 4. Open observations and scope boundaries

1. **Fabric UART RX echo (`pi-zero -> DE10-Nano`) did not respond on hardware:**
   transmitting bytes (`b'Hello Ingrid!\r\n'` and paced single bytes `ABC`)
   from `pi-zero` (`GPIO14 = TXD1`) returned `b''` on both runs. The exact
   same `build/sw/uart-payload/uart-payload.bin` passes RX-IRQ echo in
   Verilator (`sim/test/test_ingrid_boot_slice_zig_uart.py`), and
   `DE10_NANO_SoC_GHRD.fit.rpt` confirms `FABRIC_UART_RX` is placed on
   `PIN_AF13` (Arduino D1/TX). Physical wiring between Pi pin 8 (`GPIO14/TXD`)
   and DE10-Nano Arduino D1/TX (`Arduino_IO1`) or signal integrity on the RX
   path remains to be checked.
2. **Minor Rust CLI diagnostic formatting bug:** on seq 2 rejection,
   `ingrid-hps` printed
   `Error: the bootloader rejected the request: payload_active (0x6): unknown reject reason`
   — the reason name (`payload_active`) is decoded, but the human-readable
   explanation fell through to `unknown reject reason`.
3. **Bitstream revision:** these board runs used the existing Dec 25 UART
   GHRD SOF (`e15fd98`), which predates the RV64M merge (`29c45c7`,
   `docs/27-rv64-m-extension.md`). Hardware verification of RV64M execution
   awaits a fresh `ghrd-bitstream` rebuild and explicit JTAG load.
4. **Unchanged boundaries:** no SD-card write was performed and Questa was
   not run during this board session.
