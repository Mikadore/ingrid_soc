# Supervisor Mode, Legacy M-Mode Monitor & M→S Event Queue

**Sources:** `src/csr.spade`, `src/pmp.spade`, `src/main.spade`,
`sw/bootloader/bootloader.zig`, `kernel/src/{main,arch,trap,sbi,m2s_events,ipc_v2}.zig`,
`hps/ingrid-hps/src/protocol/m2s.rs`, `build.py`

Ingrid implements single-hart RISC-V **Supervisor mode (S-mode)** with two
supported boot paths:

1. **Primary OpenSBI v1.6 + SiFive PLIC + live Sv39 path (`--mode opensbi`):**
   Stage-0 BRAM bootloader launches upstream **OpenSBI v1.6** (`fw_jump.bin`
   @ `0x8000_0000`, DTB @ `0x801F_0000`), which boots `kernel-opensbi.bin`
   (`0x8020_0000`) with hardware Sv39 virtual memory (`src/mmu.spade`,
   `SFENCE.VMA`, delegated page faults `12`/`13`/`15`) and direct S-mode PLIC
   Context 1 `SEIP` interrupts. See [Sv39 MMU](../core-overview/mmu-sv39.md),
   [PLIC](../features/plic.md),
   [OpenSBI Board Runbook](../getting-started/opensbi-board-runbook.md), and
   [Bring-Up Log 37](../history/bringup-log/37-sv39-plic-opensbi-board-bringup.md).
2. **Legacy resident M-mode monitor path (`--mode s`, documented below):**
   Runs `kernel.bin` (`0x8000_0000`) in **`satp=Bare`** behind the resident
   M-mode monitor in uncached BRAM (`0x0000_0000..0x0000_3FFF`), using custom
   SBI `ECALL`s and the `m2s_events` ring (`0x4800..0x4FFF`).

> [!NOTE]
> **PMP vs. Sv39 S/U Isolation:**
> The 8-entry PMP applies identically to both S-mode and U-mode
> (`!is_m_mode`). Under the legacy `--mode s` (`satp=Bare`) monitor path, PMP
> isolates the M-mode monitor, mailbox, and CLINT from S/U-mode, but does not
> isolate S-mode kernel memory from U-mode tasks. Full S/U virtual-memory
> isolation uses the integrated **Sv39 MMU** (`satp.MODE = 8`, `U` leaf bit,
> `sstatus.SUM`).

---

## 1. Privilege Modes, Transitions & Trap Delegation

The core tracks three architectural privilege levels (`M = 3`, `S = 1`, `U = 0`)
and resets in M-mode with all PMP entries `OFF` and `medeleg = mideleg = 0`,
keeping every legacy M-mode payload (`BOOT_FLAG_SMODE == 0`) 100% backward
compatible.

| Mechanism | M-Mode | S-Mode | U-Mode |
|---|---|---|---|
| `ECALL` cause | `11` (always M) | `9` (M when `medeleg[9]==0`) | `8` (S when `medeleg[8]==1`) |
| `MRET` | Restores `MPP`, `MPIE -> MIE`, `MPP <- U` | Illegal Instruction (cause 2) | Illegal Instruction (cause 2) |
| `SRET` | Restores `SPP`, `SPIE -> SIE`, `SPP <- U` | Restores `SPP`, `SPIE -> SIE`, `SPP <- U` iff `mstatus.TSR == 0` (else cause 2) | Illegal Instruction (cause 2) |
| `WFI` | Legal (`CoreState::Wait`) | Legal (`CoreState::Wait`) iff `mstatus.TW == 0` (else cause 2) | Illegal Instruction (cause 2) |
| `SFENCE.VMA` | Legal (1-cycle TLB inval) | Legal iff `mstatus.TVM == 0` (else cause 2) | Illegal Instruction (cause 2) |
| M-mode CSRs (`csr[9:8] == 2'b11`) | Legal (RO write traps) | Illegal Instruction (cause 2) | Illegal Instruction (cause 2) |
| S-mode CSRs (`csr[9:8] == 2'b01`) | Legal | Legal | Illegal Instruction (cause 2) |
| `Zicntr` URO (`cycle`/`time`/`instret`) | Legal | Legal iff `mcounteren[bit] == 1` | Legal iff `mcounteren[bit] && scounteren[bit]` |
| `Zihpm` MRW (`mhpmevent3..31`, `mhpmcounter3..31`) | Hardwired `0` (RAZ/WI) | Illegal Instruction (cause 2) | Illegal Instruction (cause 2) |
| `Zihpm` URO (`hpmcounter3..31`) | Reads `0`; writes trap (cause 2) | Illegal Instruction (cause 2; `mcounteren[31:3]==0`) | Illegal Instruction (cause 2; `mcounteren[31:3]==0`) |
| `Zicbom` (`cbo.{inval,clean,flush}`) | Always permitted (PMP + RAM-only enforced) | Gated by `menvcfg.{CBIE,CBCFE}` (`CBIE=01` runs `inval` as flush) | Gated by `menvcfg` + `senvcfg` (`01` overrides `11` to flush) |
| `Zicboz` (`cbo.zero`) | Always permitted (W-PMP + RAM-only enforced) | Gated by `menvcfg.CBZE` (bit 7; Sv39 Store `W+A+D` + W-PMP + RAM-only enforced) | Gated by `menvcfg.CBZE && senvcfg.CBZE` (Sv39 Store `W+A+D` + W-PMP + RAM-only enforced) |
| `Sstc` (`stimecmp` `0x14D`) | Always RW | RW iff `menvcfg.STCE == 1 && mcounteren.TM == 1` (else cause 2); drives RO `mip.STIP`/`sip.STIP` via `mtime >= stimecmp` when `STCE == 1` | Illegal Instruction (cause 2) |
| `Svpbmt` (Sv39 leaf PTE `[62:61]`) | Bypassed (Bare/M-mode emits `PBMT = PMA`) | Active when `menvcfg.PBMTE == 1` (`00=PMA`, `01=NC`, `10=IO`, `11=PageFault`; non-leaf `[62:61]` must be `0`) | Same Sv39 leaf `PBMT` rules when `menvcfg.PBMTE == 1` |
| `Zicond` (`czero.{eqz,nez}`), `Zifencei` (`FENCE.I`), `Zihintntl`, `Zicbop`, `Zihintpause` (`PAUSE`) | Legal | Legal | Legal |
| `Zimop` (`MOP.R.0..31`, `MOP.RR.0..7`) & `Zcmop` (`C.MOP.{1..15}`) | Legal (`rd = 0` / NOP) | Legal (`rd = 0` / NOP) | Legal (`rd = 0` / NOP) |

### Hardware Delegation Masks & Resident Monitor Configuration

- **`medeleg` (`0x302`, MRW):** hardware implements bits `[9:0]` plus page-fault
  causes `{12, 13, 15}` (mask `0xB3FF`; M-mode `ECALL` cause 11 is never
  delegatable). The legacy resident M-monitor writes **`medeleg = 0x01FF`**
  before entering S-mode (delegating causes `0..8` while keeping S-mode `ECALL`
  cause 9 in M-mode); OpenSBI v1.6 configures **`medeleg = 0xB109`** (also
  delegating Sv39 page faults `12`, `13`, `15`).
- **`mideleg` (`0x303`, MRW):** hardware implements bits `{9, 5, 1}` (mask
  `0x0222`: `SEIP`, `STIP`, `SSIP`). M-mode interrupts (`MEIP`, `MTIP`, `MSIP`)
  are never delegatable. The resident M-monitor writes **`mideleg = 0x0222`**.
- **Interrupt priority & preemption:** M-mode interrupts (`MEI > MSI > MTI`)
  always preempt S-mode and U-mode regardless of `mstatus.MIE` or
  `sstatus.SIE`. Delegated S-mode interrupts (`SEI > SSI > STI`) are gated by
  `sstatus.SIE` while in S-mode and are always globally enabled while in U-mode.

---

## 2. Boot Selection (`BOOT_FLAG_SMODE`) & Resident M-Mode Monitor

HPS selects the execution mode per boot in `ingrid_mailbox.REQ_META`:

| `REQ_META` Bits | Field | Values |
|---|---|---|
| `[7:0]` | `CMD` | `1 = CMD_BOOT`, `2 = CMD_IPC`, `3 = CMD_EVENT` |
| `[31:8]` | `FLAGS` / `EVENT_ID` | For `CMD_BOOT`: bit `0` = `BOOT_FLAG_SMODE (1)` (`0` = legacy M-mode, `1` = S-mode behind M-monitor). For `CMD_EVENT`: `event_id` (`2 = M2S_EVENT_USB_TX_DATA`). |
| `[63:32]` | `SEQ` | Monotonic non-zero HPS request sequence number |

### Bootloader → S-Mode Launch Sequence (`sw/bootloader/bootloader.zig`)

When `CMD_BOOT` carries `BOOT_FLAG_SMODE == 1` (e.g., `ingrid-hps boot run --mode s`):

1. Validates DDR3 image bounds `[0x8000_0000, 0x8400_0000)` and executes
   `CACHE_CTRL.CMD.INVAL_ALL`.
2. Initializes the `m2s_events` SPSC queue in uncached BRAM (`0x4800..0x4FFF`),
   marking all 16 slots `FREE` and publishing magic `INGRM2S1` last.
3. Programs the **8-entry NAPOT PMP table** (`L = 0`, so M-mode retains full
   RWX while S/U-mode is strictly confined):

| Entry | Core Physical Range | Size | S/U Permissions | Owner |
|---:|---|---:|---|---|
| `0` | `0x0000_0000` – `0x0000_3FFF` | 16 KiB | **None (M-only)** | Resident bootloader + M-monitor + 2 KiB M-stack (`0x3800..0x4000`) |
| `1` | `0x0000_4000` – `0x0000_7FFF` | 16 KiB | **RW, no-X** | Uncached BRAM (`HANDOFF`, `RESULT`, `m2s_events`, `IPC v2`) |
| `2` | `0x0002_0000` – `0x0002_00FF` | 256 B | **None (M-only)** | `ingrid_mailbox` |
| `3` | `0x0002_0100` – `0x0002_01FF` | 256 B | **RW, no-X** | `ingrid_uart` |
| `4` | `0x0002_0200` – `0x0002_02FF` | 256 B | **None (M-only)** | `ingrid_clint` |
| `5` | `0x0002_0300` – `0x0002_03FF` | 256 B | **RW, no-X** | `ingrid_cache_ctrl` |
| `6` | `0x8000_0000` – `0x83FF_FFFF` | 64 MiB | **RWX** | DDR3 main memory (kernel image, heap, stack, U-mode stubs) |
| `7` | `OFF` | — | Default deny | All other physical addresses denied to S/U |

4. Configures `medeleg = 0x01FF`, `mideleg = 0x0222`, `mcountinhibit = 0`,
   `mcounteren = 0x7` (`CY | TM | IR` enabled for S-mode), `scounteren = 0`
   (U-mode counters disabled by default), zeroes all S-mode CSRs (`satp = 0`),
   sets `mscratch = 0x4000` (dedicated 2 KiB M-stack enforced by
   `sw/bootloader/link.ld`), installs `mtvec = monitorTrapEntry`, and enables
   `mie.MEIE`.
5. Publishes `HANDOFF`, `CORE_STATUS = ACCEPTED`, `ACK`, and `HPS_NOTIFY`, then
   executes `MRET` into S-mode with `a0 = 0x4000` (`HANDOFF`), `a1 = 0x20000`
   (`MAILBOX`), `a2 = 0x4800` (`M2S_EVENTS`), `sp = 0`, `sstatus.SIE = 0`.

All resident monitor mutable state lives strictly in `.bss` (zero `.data` /
`.sdata`, enforced by `link.ld` and `check_rv64i.py`) so repeatable HPS warm
restarts always restart cleanly from identical initial state.

---

## 3. Minimal S→M `ECALL` (SBI) ABI

Because `medeleg[9] == 0`, an `ECALL` executed in S-mode traps cleanly into the
resident M-mode monitor (`a7` = FID, `a0`/`a1` = arguments, `a0`/`a1` = return
values):

| FID (`a7`) | Name | Inputs | Outputs | Behavior |
|---:|---|---|---|---|
| `0` | `SBI_FID_PING` | `a0`, `a1` | `a0 = a0 +% a1` | Liveness / ABI round-trip check |
| `1` | `SBI_FID_GET_TIME` | — | `a0 = CLINT.MTIME` | Reads 64-bit `MTIME` (`50 MHz`) on behalf of S-mode |
| `2` | `SBI_FID_SET_TIMER` | `a0 = deadline` | `a0 = 0` | Writes `CLINT.MTIMECMP = deadline`, clears `mip.STIP`, enables `mie.MTIE` unless `deadline == u64::MAX` |
| `3` | `SBI_FID_NOTIFY_HPS` | — | `a0 = 0` | Pulses `ingrid_mailbox.HPS_NOTIFY` (raises GIC SPI 43 to HPS) |
| `4` | `SBI_FID_GET_MONITOR_STATS` | — | `a0 = traps`, `a1 = irqs` | Returns resident monitor trap and IRQ counters |

Unknown FIDs return `a0 = 0xFFFF_FFFF_FFFF_FFFF` without crashing the core.

---

## 4. M→S Event Queue (`m2s_events`, `0x4800..0x4FFF`) & `USB_TX_DATA` Flow

Hardware external interrupts (`MEIP`: `ingrid_mailbox` and `ingrid_uart` RX)
trap into the resident M-mode monitor. M-mode **never** reads or consumes
S-mode's bidirectional IPC v2 rings (`0x5000..0x7FFF`); instead, it owns the
sole producer side of the 2 KiB `m2s_events` region (`0x4800..0x4FFF`) and
notifies S-mode by raising `mip.SSIP = 1`:

```mermaid
sequenceDiagram
    participant HPS as HPS Linux (ingrid-hps)
    participant BRAM as Uncached BRAM (m2s_events + IPC v2)
    participant M as Resident M-Monitor (0x0000..0x3FFF)
    participant S as S-Mode Kernel (DDR3 0x8000_0000)

    HPS->>BRAM: Write payload into USB_TX_BUF (0x4C80..0x4FFF)
    HPS->>M: Mailbox CMD_EVENT=3, event_id=2 (USB_TX_DATA), offset, len, cookie
    M->>M: ACK doorbell + validate event_id==2 and bounds (no pointers!)
    M->>BRAM: Enqueue 64 B slot in m2s_events (0x4880..0x4C7F), owner=READY last
    M->>S: Set mip.SSIP = 1 (wakes S-mode WFI)
    S->>S: Clear sip.SSIP FIRST, drain m2s_events slot, verify bounds
    S->>BRAM: Read USB_TX_BUF[offset..offset+len], compute FNV-1a 64-bit
    S->>BRAM: Publish hdr_usb_tx_* stats + OP_EVT_USB_TX_DONE (0x8003) on IPC v2 f2h_req
    S->>M: ECALL SBI_FID_NOTIFY_HPS (3)
    M->>HPS: Pulse HPS_NOTIFY -> GIC SPI 43 (UIO ingrid-mbox)
    HPS->>BRAM: Consume OP_EVT_USB_TX_DONE and verify cookie + FNV-1a checksum
```

### `m2s_events` Memory Layout (`0x4800..0x4FFF`, 2 KiB)

| Offset | Core Address | Size | Producer / Consumer | Contents |
|---|---|---:|---|---|
| `0x000` – `0x07F` | `0x4800` – `0x487F` | 128 B | Split header (M writes `0x00..0x28`, `0x38..0x48`; S writes `0x30`, `0x50..0x68`) | `MAGIC = "INGRM2S1"` (`0x3153324D52474E49`), `VERSION = 1`, `SLOT_COUNT = 16`, `SLOT_SIZE = 64`, `IPC_DOORBELL_EPOCH`, `PROD_COUNT`, `CONS_COUNT`, `OVERFLOW_COUNT`, `MALFORMED_COUNT`, `LAST_MBOX_SEQ`, `USB_TX_DONE_COUNT`, `LAST_USB_TX_COOKIE`, `LAST_USB_TX_LEN`, `LAST_USB_TX_CHECKSUM` |
| `0x080` – `0x47F` | `0x4880` – `0x4C7F` | 1 KiB | Strictly SPSC (M produces, S consumes) | `16 × 64 B` event slots: atomic 32-bit `owner` (`0 = FREE`, `1 = READY`) at `+0x00` written last by M and cleared last by S, `event_id` (`u16`), `flags` (`u16`), `event_seq` (`u32`), `mbox_seq` (`u32`), `arg0..arg2` (`u64`), `timestamp` (`u64`), `inline_data[16]` |
| `0x480` – `0x7FF` | `0x4C80` – `0x4FFF` | 896 B | HPS stages payload, S reads | `USB_TX_BUF` — bounded data window referenced strictly by validated `(buf_offset, len)` offsets (zero executable pointers) |

### Mailbox Command Classification in M-Monitor

- **`CMD_BOOT (1)`:** rejected with `PAYLOAD_ACTIVE` (preserves boot ownership
  guard; warm restart is required to load a new payload).
- **`CMD_IPC (2)`:** ACKs hardware doorbell, increments `IPC_DOORBELL_EPOCH`,
  and sets `mip.SSIP = 1` so S-mode polls `0x5000..0x7FFF` (M-mode never reads
  IPC v2 slots).
- **`CMD_EVENT (3)`:** ACKs hardware doorbell first, validates
  `event_id == 2 (M2S_EVENT_USB_TX_DATA)`, `1 <= len <= 896`, and
  `buf_offset <= 896 - len` (using shadow registers `IMG_BASE = buf_offset`,
  `IMG_LEN = len`, `ENTRY_PC = transfer_cookie`). Valid events enqueue into
  `m2s_events` and raise `mip.SSIP = 1`; malformed events (including
  `event_id == 3` `UART_RX` or overflowed ranges) increment `MALFORMED_COUNT`
  without enqueuing.
- **UART RX IRQ (`MEIP`):** M-monitor drains up to 16 bytes per batch from
  `ingrid_uart.DATA` into an `M2S_EVENT_UART_RX (3)` slot (`inline_data[0..count]`)
  and raises `mip.SSIP = 1`.

### Completion Event (`OP_EVT_USB_TX_DONE = 0x8003`)

S-mode re-validates `(buf_offset, len)` defensively, computes the standard
64-bit **FNV-1a** checksum (`offset = 0xcbf29ce484222325`,
`prime = 0x00000100000001b3`) over `USB_TX_BUF[buf_offset..buf_offset+len]`,
updates `hdr_last_usb_tx_*` / `hdr_usb_tx_done_count`, and emits a 32-byte
little-endian IPC v2 event (`opcode = 0x8003`, `kind = Event`, `corr_id = 0`)
on `f2h_req`: `[0..4] event_seq (u32)`, `[4..8] mbox_seq (u32)`,
`[8..16] transfer_cookie (u64)`, `[16..24] len (u64)`, `[24..32] checksum (u64)`.

---

## 5. Static & Runtime S-Mode Verification

- **Static privilege audit (`sw/tools/check_rv64i.py --kind kernel`):** defaults
  to `--privilege s`, rejecting every `mret`, every M-mode CSR
  (`csr[9:8] == 2'b11`, including `mcycle`/`minstret`/`mcounteren`/
  `mcountinhibit` and hardwired-zero `Zihpm` `mhpmevent3..31`/
  `mhpmcounter3..31`) outside the capped 64 B `.text.smode_neg_test` probe
  section, and every write to read-only CSRs (`csr[11:10] == 2'b11`, including
  `hpmcounter3..31`).
- **Hardwired-zero `Zihpm` v0 note:** All 29 HPM event/counter CSRs are
  currently hardwired `0` (`mcounteren[31:3] = scounteren[31:3] = 0`); see the
  [Future Real Performance Counters Roadmap](../core-overview/csr-and-traps.md#7-future-real-performance-counters-roadmap)
  for planned live cache/DDR/core event counters and SBI PMU integration.
- **Kernel boot self-tests (`kernel/src/main.zig`):** verify `satp == 0` and
  non-Bare write ignored, S→M `SBI_FID_PING`, delegated U-mode `ECALL`
  (`scause = 8`, `sscratch` stack swap, `sret`), negative M-CSR read
  (`mhartid` → `scause = 2`), negative PMP-denied loads (`boot`/`mbox`/`clint` →
  `scause = 5`), negative MMIO atomics (`LR.D` → cause 5, `AMOADD.D` → cause 7),
  `SSIP`, tickless `STIP`+`WFI`, and `Zicntr` (`cycle`/`instret`/`time`).

## Related Pages

- [Unified Memory Model, PMAs, Ordering & Coherence](../architecture/memory-model-and-coherence.md)
- [Sv39 Memory Management Unit](../core-overview/mmu-sv39.md)
- [Machine/Supervisor/User CSRs, Exceptions, PMP & Interrupts](../core-overview/csr-and-traps.md)
- [Memory & Interrupt Map](../architecture/memory-and-irq-map.md)
- [HPS Boot Handoff](./hps-boot-handoff.md)
- [Zig Kernel Baseline](../subsystems/firmware/zig-kernel.md)
