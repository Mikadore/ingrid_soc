# Platform-Level Interrupt Controller (`ingrid_plic`)

**Sources:** `src/plic.spade`, `platform/ghrd/ip/ingrid_plic/ingrid_plic_wrapper.sv`, `platform/ghrd/ip/ingrid_plic/ingrid_plic_hw.tcl`, `src/csr.spade`, `platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`, `build.py`, `sim/test/test_spade_plic.py`

`ingrid_plic` is Ingrid's standard RISC-V / SiFive **Platform-Level Interrupt
Controller** (`sifive,plic-1.0.0` / `riscv,plic0`) implemented in Spade in the
`core_pll.outclk0` clock domain. It routes **4 active-high level-triggered
external interrupt sources** (IDs `1..4`; ID `0` reserved) to **2 hart
contexts** — Context `0` (Hart 0 M-mode → `irq_m_external`) and Context `1`
(Hart 0 S-mode → `irq_s_external`) — behind a single 64-bit Avalon-MM slave
window (`0x0C00_0000..0x0C3F_FFFF`, 4 MiB NAPOT) with independent dual 32-bit
lane decoding.

> [!NOTE]
> **Integration target (`codex/sv39-plic-opensbi-mvp` / PR #81):**
> `ingrid_plic` replaces the earlier 2-bit OR-reduced `irq_external` vector
> with standard PLIC claim/complete routing for OpenSBI and S-mode kernels.
> Inside `ingrid_machine_csr` (`src/csr.spade`), `irq_m_external` drives live
> `mip.MEIP` (bit `11`) and `irq_s_external` ORs with software-writable
> `seip_r` to drive `mip.SEIP = seip_r || irq_s_external` (bit `9`), while
> `CSRRS`/`CSRRC` RMW instructions on `mip` (`0x344`) read `seip_r` (not the
> OR'd wire) per RISC-V Privileged Spec §3.1.9.

---

## 1. Hardware RTL Architecture & Datapath (`src/plic.spade`)

```mermaid
flowchart LR
    subgraph SRCS["Level-Triggered Sources (core_pll)"]
        S1["irq_in[0] - Source 1\ningrid_mailbox (via IRQ crosser)"]
        S2["irq_in[1] - Source 2\ningrid_uart (native core_pll)"]
        S3["irq_in[2] - Source 3\ningrid_hdmi (native core_pll)"]
        S4["irq_in[3] - Source 4 (spare)"]
    end

    subgraph GW["Gateway & Priority Storage (soft_rst clears all)"]
        CLM["claimed[3:0] FFs\nset on claim, clear on complete"]
        PEND["pending[3:0]\nirq_in & ~claimed"]
        PRIO["prio1..prio4 (4 x 3-bit)\n0=disabled, 1..7 active"]
    end

    subgraph CTX0["Context 0 (Hart 0 M-mode)"]
        ENM["enable_m[3:0], thresh_m[2:0]"]
        ARBM["select_best_irq (2-level tree)\neligible: pend & en & prio > thresh\nmax prio, lowest ID tie-break"]
    end

    subgraph CTXS["Context 1 (Hart 0 S-mode)"]
        ENS["enable_s[3:0], thresh_s[2:0]"]
        ARBS["select_best_irq (2-level tree)\neligible: pend & en & prio > thresh\nmax prio, lowest ID tie-break"]
    end

    subgraph CSR["ingrid_machine_csr (src/csr.spade)"]
        MEIP["mip.MEIP (bit 11)\n= irq_m_external"]
        SEIP["mip.SEIP (bit 9)\n= seip_r || irq_s_external\n(CSRRS/CSRRC reads seip_r)"]
    end

    S1 --> PEND
    S2 --> PEND
    S3 --> PEND
    S4 --> PEND
    CLM --> PEND

    PEND --> ARBM
    PRIO --> ARBM
    ENM --> ARBM
    ARBM -->|"best_id_m != 0 && !eff_rst"| MEIP

    PEND --> ARBS
    PRIO --> ARBS
    ENS --> ARBS
    ARBS -->|"best_id_s != 0 && !eff_rst"| SEIP

    ARBM -. "claim_set_m (read +0x20_0004 hi)" .-> CLM
    ARBS -. "claim_set_s (read +0x20_1004 hi)" .-> CLM
```

### Arbitration & Tie-Break Rules (`select_best_irq`)

- Each source `i ∈ {1, 2, 3, 4}` has a 3-bit priority `prio[i]` (`0..7`).
  Priority `0` disables the source completely.
- For context `c ∈ {M, S}`, source `i` is eligible iff:
  `pending[i-1] && enable_c[i-1] && (prio[i] > thresh_c)`.
- `select_best_irq` uses a **balanced 2-level comparison tree** (`(1 vs 2)` and
  `(3 vs 4)`, then `(winner12 vs winner34)`): the higher priority wins, and
  equal priorities break strictly in favor of the **lowest source ID** (`1 < 2 < 3 < 4`).
- If no source is eligible, `best_id_c = 0` and the context output
  (`irq_m_external` / `irq_s_external`) is `false`.
- Both interrupt outputs are gated by `!eff_rst` (`!(rst || soft_rst)`).

---

## 2. Level-Triggered Gateway State Machine & Claim/Complete Sequence

`ingrid_plic` implements a **level-triggered gateway** per source `i` using a
single `claimed[i-1]` flip-flop (`claimed: uint<4>`). Pending status is purely
combinational: `pending[i-1] = irq_in[i-1] && !claimed[i-1]`.

```mermaid
stateDiagram-v2
    [*] --> Idle : rst = 1 or soft_rst = 1 (claimed[i] = 0)

    Idle --> Pending : irq_in[i] = 1 (pending[i] = 1, eligible if en & prio > thresh)
    Pending --> Idle : irq_in[i] = 0 before claim (pending[i] = 0)
    Pending --> Claimed : context reads CLAIM (+0x04) & best_id == i (claimed[i] <= 1)

    Claimed --> Claimed : while in ISR (pending[i] forced 0 regardless of irq_in[i])
    Claimed --> Idle : context writes COMPLETE(i) & enable_c[i] == 1 & irq_in[i] == 0 (claimed[i] <= 0)
    Claimed --> Pending : context writes COMPLETE(i) & enable_c[i] == 1 & irq_in[i] == 1 (re-arms immediately)
    Claimed --> Idle : soft_rst = 1 (claimed[i] <= 0)
```

> [!IMPORTANT]
> **Context-qualified completion (`complete_clr`):** writing `id` to
> `CLAIM/COMPLETE[c]` clears `claimed[id - 1]` **only** when `1 <= id <= 4`
> **and** source `id` is currently enabled in that context (`enable_c[id - 1] == 1`).
> Writes with `id == 0`, `id > 4`, or a source disabled in that context are
> ignored per the RISC-V PLIC specification.

### S-Mode External Interrupt Claim/Complete Flow

```mermaid
sequenceDiagram
    participant Dev as "Device (Mailbox / UART)"
    participant PLIC as "ingrid_plic (0x0C00_0000)"
    participant CSR as "ingrid_machine_csr"
    participant Core as "S-Mode Trap Handler"

    Dev->>PLIC: irq_in[id-1] = 1 (level high)
    Note right of PLIC: claimed[id-1]==0 -> pending[id-1]=1, best_id_s=id
    PLIC->>CSR: irq_s_external = 1
    Note right of CSR: mip.SEIP = seip_r || 1 (delegated -> S-mode trap cause 9)
    CSR->>Core: Enter S-mode trap (scause = 0x8000_0000_0000_0009)

    Core->>PLIC: lw rd, 0x20_1004 (s_byteenable = 0xF0, CLAIM[1])
    PLIC-->>Core: 0-cycle readdata[63:32] = id (sets claimed[id-1] <= 1)
    Note right of PLIC: pending[id-1] drops to 0 -> irq_s_external = 0
    PLIC->>CSR: irq_s_external = 0

    Core->>Dev: Service device & clear device interrupt cause
    Dev-->>PLIC: irq_in[id-1] = 0 (or stays 1 if another event is queued)

    Core->>PLIC: sw id, 0x20_1004 (s_byteenable = 0xF0, COMPLETE[1])
    Note right of PLIC: enable_s[id-1]==1 -> clears claimed[id-1] <= 0
    alt Device still asserting irq_in[id-1] = 1
        Note right of PLIC: pending[id-1] immediately becomes 1 -> re-arms SEIP
        PLIC->>CSR: irq_s_external = 1
    else Device deasserted irq_in[id-1] = 0
        Note right of PLIC: Source returns to Idle
    end
```

---

## 3. Dual 32-Bit Lane Decode on 64-Bit Avalon-MM (`AvalonSlaveMM<64, 22>`)

OpenSBI, Linux, and Zig kernels access standard SiFive PLIC registers with
32-bit `lw` / `sw` instructions at 4-byte offsets (`+0x0` and `+0x4`), whereas
`ingrid_spade_core.avm` is a 64-bit Avalon-MM bus emitting 8-byte aligned
addresses (`address & ~7`) with shifted `s_byteenable[7:0]`.

To prevent a 32-bit read of `THRESHOLD[c]` at `+0x00` from accidentally
triggering a destructive `CLAIM[c]` read side effect at `+0x04` (in the same
8-byte Avalon word), `src/plic.spade` decodes the low and high 32-bit lanes
strictly independently:

```mermaid
flowchart LR
    AVM["64-bit Avalon-MM Slave (s0)\ns_address[21:0], s_byteenable[7:0]\ns_writedata[63:0], readLatency=0"]
    ALIGN["8-Byte Word Decode\nword_addr = s_address & 0x3FFFF8"]

    LO["Low 32-Bit Lane [31:0] (+0x0)\nlo_en = (be & 0x0F) != 0\nlo_b0 = be[0]\nPRIORITY[0/2/4], PENDING,\nENABLE[0/1], THRESHOLD[0/1]"]
    HI["High 32-Bit Lane [63:32] (+0x4)\nhi_en = (be & 0xF0) != 0\nhi_b0 = be[4]\nPRIORITY[1/3],\nCLAIM/COMPLETE[0/1]"]

    RDATA["s_readdata[63:0]\n{ hi_en ? hi_word : 0,\n  lo_en ? lo_word : 0 }"]
    SIDE["Claim / Complete Guard\nCLAIM fires iff read_valid && is_ctx && hi_en\nCOMPLETE fires iff write_valid && is_ctx && hi_b0"]

    AVM --> ALIGN
    ALIGN --> LO
    ALIGN --> HI
    LO --> RDATA
    HI --> RDATA
    HI --> SIDE
```

- **Zero wait states (outside reset):** `s_waitrequest = rst || soft_rst`;
  `s_readdatavalid = read_accepted(s_read, s_waitrequest, eff_rst)` (0-cycle
  read latency, matching `ingrid_uart` and `ingrid_clint`).
- **64-bit `ld`/`sd` safety:** if software issues a 64-bit load across
  `0x20_0000` (`be = 0xFF`), both `lo_en` and `hi_en` assert, returning
  `{best_id, thresh}` and claiming `best_id`. A normal 32-bit `lw` of
  `THRESHOLD` (`be = 0x0F`) keeps `hi_en = 0` and triggers **zero** claim side
  effect.
- **Unimplemented offsets:** return `0` on read and ignore writes without
  stalling.

---

## 4. Register Map & Entity Interface

### Register Offset Table (Base `0x0C00_0000`, 4 MiB NAPOT Span)

| Offset | 8-Byte Word / Lane | Register | Access | Reset | Bits & Behavior |
|---|---|---|---|---|---|
| `0x00_0000` | `0x00_0000` lo | `PRIORITY[0]` | RO | `0` | Reserved Source 0; hardwired `0`, writes ignored. |
| `0x00_0004` | `0x00_0000` hi | `PRIORITY[1]` | R/W | `0` | `[2:0]` priority for Source 1 (`ingrid_mailbox`, `0..7`). |
| `0x00_0008` | `0x00_0008` lo | `PRIORITY[2]` | R/W | `0` | `[2:0]` priority for Source 2 (`ingrid_uart`, `0..7`). |
| `0x00_000C` | `0x00_0008` hi | `PRIORITY[3]` | R/W | `0` | `[2:0]` priority for Source 3 (`ingrid_hdmi`, `0..7`). |
| `0x00_0010` | `0x00_0010` lo | `PRIORITY[4]` | R/W | `0` | `[2:0]` priority for Source 4 (spare, `0..7`). |
| `0x00_1000` | `0x00_1000` lo | `PENDING` | RO | `0` | `[4:1]` = `irq_in[i-1] && !claimed[i-1]`; bit `0` hardwired `0`. |
| `0x00_2000` | `0x00_2000` lo | `ENABLE[0]` (M) | R/W | `0` | `[4:1]` per-source enable for Context 0 (Hart 0 M-mode); bit `0` hardwired `0`. |
| `0x00_2080` | `0x00_2080` lo | `ENABLE[1]` (S) | R/W | `0` | `[4:1]` per-source enable for Context 1 (Hart 0 S-mode); bit `0` hardwired `0`. |
| `0x20_0000` | `0x20_0000` lo | `THRESHOLD[0]` (M) | R/W | `0` | `[2:0]` priority threshold for Context 0 (`0..7`). |
| `0x20_0004` | `0x20_0000` hi | `CLAIM/COMPLETE[0]` (M) | R/W | `0` | Read (`hi_en`): returns `best_id_m` and sets `claimed[id-1]`. Write (`hi_b0`): clears `claimed[id-1]` if enabled in Context 0. |
| `0x20_1000` | `0x20_1000` lo | `THRESHOLD[1]` (S) | R/W | `0` | `[2:0]` priority threshold for Context 1 (`0..7`). |
| `0x20_1004` | `0x20_1000` hi | `CLAIM/COMPLETE[1]` (S) | R/W | `0` | Read (`hi_en`): returns `best_id_s` and sets `claimed[id-1]`. Write (`hi_b0`): clears `claimed[id-1]` if enabled in Context 1. |

### Entity & QSys Wrapper Ports (`ingrid_plic` / `ingrid_plic_wrapper`)

| Port | Direction | Width | Clock / Reset | Role |
|---|---|---:|---|---|
| `clk` | Input | 1 | `core_pll.outclk0` | Core clock domain (50 MHz default). |
| `rst` (`reset`) | Input | 1 | Synchronous active-high | Hard reset from `core_reset_controller.reset_out`. |
| `soft_rst` (`soft_reset`) | Input | 1 | `core_pll` | Warm-restart synchronous clear from `ingrid_spade_core_wrapper.plic_soft_rst`; clears priorities, enables, thresholds, and `claimed`, stalls bus, and deasserts both IRQ outputs. |
| `s_address` | Input | 22 | `core_pll` | 22-bit local byte address inside 4 MiB NAPOT window (`0x0C00_0000..0x0C3F_FFFF`). |
| `s_read`, `s_write`, `s_writedata[63:0]`, `s_byteenable[7:0]` | Input | 1 / 1 / 64 / 8 | `core_pll` | 64-bit SYMBOLS Avalon-MM slave command channels (`waitrequestAllowance = 0`). |
| `s_waitrequest`, `s_readdata[63:0]`, `s_readdatavalid` | Output | 1 / 64 / 1 | `core_pll` | 0-cycle read response; stalls only when `rst \|\| soft_rst`. |
| `irq_in[3:0]` (`irq_sources[3:0]`) | Input | 4 | `core_pll` | Active-high level-triggered sources: bit 0 = Source 1 (`ingrid_mailbox` via IRQ crosser), bit 1 = Source 2 (`ingrid_uart`), bit 2 = Source 3 (`ingrid_hdmi`), bit 3 = spare. |
| `irq_m_external` | Output | 1 | `core_pll` | Context 0 (Hart 0 M-mode) active-high level IRQ → `ingrid_spade_core` → `mip.MEIP`. |
| `irq_s_external` | Output | 1 | `core_pll` | Context 1 (Hart 0 S-mode) active-high level IRQ → `ingrid_spade_core` → `mip.SEIP`. |

### Core Wrapper & Warm-Restart Integration

- **Address routing:** `ingrid_spade_core_wrapper` routes
  `0x0C00_0000..0x0C3F_FFFF` onto the low-bus `avm` (`mm_interconnect_0`),
  keeping PLIC MMIO non-cacheable and outside `amo_allowed` (so RV64A atomics
  and `Zicbom` targeting PLIC trap pre-bus with zero register side effects).
- **Write-commit barrier:** warm restart, `FENCE`, `FENCE.I`, and atomic
  barriers include PLIC `PENDING` (`0x0C00_1000`, `INGRID_BARRIER_ADDR_PLIC`)
  as the 6th sequential low-bus readback barrier before DDR drain / core soft
  reset.

---

## 5. Verification

```bash
# Build Spade HDL and run the standalone PLIC cocotb suite (Verilator)
uv run ingrid build spade
ninja -f build/build.ninja build/test/ingrid_plic-verilator-test_spade_plic.stamp
```

- **Standalone contract suite (`sim/test/test_spade_plic.py`):** verifies reset
  and `soft_rst` defaults, priority/enable/threshold masking, 4-source balanced
  arbitration with lowest-ID tie-breaking, independent 32-bit lane decode
  (no spurious claim on `THRESHOLD` read), level-triggered gateway claim/complete
  and re-arming, context-qualified completion ignoring disabled/invalid IDs,
  and unimplemented offset reads/writes.
- **System integration:** exercised in `ingrid_fabric_sim` OpenSBI triple-stage
  boot (real OpenSBI v1.6 + S-mode Zig kernel PLIC `SEIP` mailbox/UART
  interrupts and warm reboot) and verified in 4-corner 50 MHz Cyclone V Quartus
  synthesis (`47.0 ALMs`, `34 regs`, `0 M10Ks`).

---

## Related Pages

- [Core-Local Interruptor (CLINT)](./clint.md)
- [Fabric Avalon-MM UART](./fabric-uart.md)
- [Machine/Supervisor/User CSR Unit, Exceptions, PMP, and Interrupts](../core-overview/csr-and-traps.md)
- [Platform Designer Integration, CDC, and SoC Peripherals](../core-overview/platform-wrapper-and-bus.md)
- [Unified Memory Model, PMAs, Ordering & Coherence](../architecture/memory-model-and-coherence.md)
