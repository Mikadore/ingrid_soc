# Ingrid Core Overview

The **Ingrid Spade Core** (`ingrid_spade_core`) is a sequential, single-hart, in-order **RV64IMACSU + `Zicsr` + `Zicntr` + `Zihpm` (0-mapped) + `Zifencei` + `Zba` + `Zbb` + `Zbs` + `Zcb` + `Zicbom` + `Zicbop` + `Zicboz` + `Zicond` + `Zihintntl` + `Zihintpause` + `Zimop` + `Zcmop` + `Sstc` + `Svpbmt` + `Svvptc`** processor with **M/S/U privilege modes (Sv39/Bare MMU)** and an **8-entry PMP**, written in [Spade](https://spade-lang.org/) under `src/` and integrated into the DE10-Nano Cyclone V (`5CSEBA6U23I7`) SoC fabric via Platform Designer.

It executes one instruction at a time with no pipeline and no speculation, backed on the 64 MiB DDR3 window by a 16 KiB direct-mapped write-through unified L1 cache (`ingrid_cache_l1_v0`, leaving the 32 KiB shared BRAM uncached). Architectural registers, the program counter, immediates, and ALU/`Zba`/`Zbb`/`Zbs`/MDU datapaths are 64 bits wide (`XLEN = 64`), instructions use variable-length 16-bit (`RV64C`/`Zca`+`Zcb`+`Zcmop`, IALIGN=16) and 32-bit encodings, and physical bus addresses are 32 bits wide (`ADDR_WIDTH = 32`) behind a single 64-bit **Avalon-MM** master interface. Note that the `Zihpm` CSRs (`mhpmcounter3..31`, `hpmcounter3..31`, `mhpmevent3..31`) are currently **mapped to hardwired `0`** (see [CSR & Traps](./csr-and-traps.md) for the contract and future live-counter roadmap).

> [!NOTE]
> All signal names, port widths, FSM states, register offsets, and address maps in this guide reflect the current repository RTL under `src/` and `platform/ghrd/` and the single-source platform map in `build.py`.

---

## 1. SoC Architecture and Clock-Domain Boundaries

Inside the DE10-Nano Platform Designer system (`platform/ghrd/soc_system.qsys`), the SoC is split across two fabric clock domains:

- **50 MHz `clk_0` domain (`FPGA_CLK1_50`):** hosts the HPS lightweight bridge (`hps_0.h2f_lw_axi_master` → `mm_bridge_0`), the bring-up register block (`ingrid_bringup`), the HPS↔core doorbell mailbox (`ingrid_mailbox`), the HPS side (`s1`) of `ingrid_cache_ctrl`, and the 32 KiB dual-port M10K on-chip RAM (`onchip_memory2_0`, configured with `singleClockOperation = true` on `clk_0.clk`).
- **Core PLL domain (`core_pll.outclk0`, 80 MHz default):** hosts `ingrid_spade_core`, the 16 KiB direct-mapped unified L1 cache (`ingrid_cache_l1_v0`, driving direct 256-bit `avm_ddr` into `hps_0.f2h_sdram0_data` for the 64 MiB DDR3 carveout), the fabric UART (`ingrid_uart`), the core-local interruptor (`ingrid_clint`), the SiFive PLIC (`ingrid_plic`), the core side (`s0`) of `ingrid_cache_ctrl`, and the core-domain CSR/Font/Cell ports of `ingrid_hdmi`, released by `core_reset_controller` once `clk_0.clk_reset` clears and `core_pll.locked` asserts. The target frequency is configured once via `PlatformMapConfig.core_clock_hz` in `build.py` (which patches `core_pll` during QSys staging, sets CLINT's tick rate, and derives the UART baud divisor); `core_pll` and the CDC boundaries stay in place so the core clock remains easily reconfigurable.

```mermaid
flowchart TB
    subgraph CLK50["50 MHz clk_0 Domain"]
        direction LR
        HPS["hps_0 (ARM Cortex-A9)<br/>h2f_lw_axi_master"]
        MMB["mm_bridge_0<br/>32-bit · base 0xFF20_0000"]
        BRINGUP["ingrid_bringup<br/>0x7000 · 32-bit · 4b stage"]
        MBOX["ingrid_mailbox<br/>s1: 0x8000 · s0: 64-bit"]
        BRAM["onchip_memory2_0<br/>32 KiB M10K · 64-bit dual-port"]
        HPS --> MMB
        MMB -->|"0x7000"| BRINGUP
        MMB -->|"0x8000"| MBOX
        MMB -->|"0x20000 (s1)"| BRAM
    end

    subgraph CDC["Clock-Domain Crossings"]
        direction LR
        REL_CDC["Wrapper 2-FF / 3-FF Sync<br/>control (clk_0 -> core_pll)"]
        STAT_CDC["Bringup 2-FF Sync + Capture<br/>status & 4b Gray stage (core_pll -> clk_0)"]
        IRQ_CDC["mailbox_irq_crosser<br/>altera_irq_clock_crosser (clk_0 -> core_pll)"]
        AVM_CDC["QSys Avalon-MM<br/>Handshake Crosser (core_pll <-> clk_0)"]
    end

    subgraph CLKCORE["Core PLL Domain (core_pll)"]
        direction LR
        CORE["ingrid_spade_core_wrapper<br/>(ingrid_spade_core + ingrid_cache_l1_v0)"]
        UART["ingrid_uart<br/>0x20100 · 64-bit · 8N1"]
        CLINT["ingrid_clint<br/>0x20200 · 64-bit · core_pll"]
        CCTRL["ingrid_cache_ctrl<br/>s0: 0x20300 · s1: LW 0x9000"]
        PLIC["ingrid_plic<br/>0x0C00_0000 · 4 srcs · 2 ctx"]
        DDR["hps_0.f2h_sdram0_data<br/>256-bit WORDS · 64 MiB DDR3<br/>Phys 0x3000_0000..0x33FF_FFFF"]
        CORE -->|"avm 0x20100"| UART
        CORE -->|"avm 0x20200"| CLINT
        CORE -->|"avm 0x20300"| CCTRL
        CORE -->|"avm 0x0C00_0000"| PLIC
        CORE -->|"avm_ddr (direct 1:1)"| DDR
        CCTRL <-->|"maint conduit"| CORE
        UART -->|"src 2"| PLIC
        PLIC -->|"irq_m_external / irq_s_external"| CORE
        CLINT -->|"irq_software conduit"| CORE
        CLINT -->|"irq_timer conduit"| CORE
    end

    MMB -->|"0x9000 (s1 · internal CDC)"| CCTRL
    BRINGUP -->|"core_release / restart handshake"| REL_CDC
    REL_CDC -->|"core_rst / periph_soft_rst"| CORE
    CORE -->|"status / drain_ack / reset_ack / stage_gray[3:0]"| STAT_CDC
    STAT_CDC --> BRINGUP
    MBOX -->|"irq (PENDING level)"| IRQ_CDC
    IRQ_CDC -->|"src 1"| PLIC
    CORE -->|"avm 0x00000 / 0x20000"| AVM_CDC
    AVM_CDC -->|"s2 (0x00000)"| BRAM
    AVM_CDC -->|"s0 (0x20000)"| MBOX
```

### Clock-Domain Crossing (CDC) Summary

| Boundary | Direction | Mechanism | Notes |
|---|---|---|---|
| Core Avalon master → BRAM `s2` / Mailbox `s0` | `core_pll` ↔ `clk_0` | QSys `altera_avalon_st_handshake_clock_crosser` | Single outstanding command; core stalls on `avm_waitrequest`. During warm core restart, `mm_interconnect_0` stays out of reset while the wrapper quiesces `avm` and issues 6 sequential write-commit barrier reads (BRAM, Mailbox, UART, CLINT, Cache Ctrl, PLIC) + DDR drain + `cache.inval` before resetting the core, peripherals, and mailbox. |
| Core DDR master → `hps_0.f2h_sdram0_data` | `core_pll` → SDRAM hard controller | Direct 1:1 256-bit WORDS connection (`f2h_sdram0_clock = core_pll`) | Hardwired prefix `6'b001100` (`0x3000_0000..0x33FF_FFFF`); Cyclone V inter-bank ordering enforced by wrapper `dirty_bank_mask[7:0]` readbacks. |
| Cache control HPS view (`ingrid_cache_ctrl.s1`) | `clk_0` ↔ `core_pll` | Internal 4-phase toggle CDC + atomic 64-bit `STATUS` snapshot | Keeps `mm_bridge_0` single-clock `clk_0` with zero QSys clock crossers. |
| Mailbox doorbell IRQ (`ingrid_mailbox.irq`) | `clk_0` → `core_pll` | `mailbox_irq_crosser` (`altera_irq_clock_crosser`) | Single CDC owner for HPS→core mailbox IRQ. Feeds PLIC Source 1 (`irq_sources[0]`); wrapper adds no second synchronizer. |
| Mailbox HPS notify IRQ (`ingrid_mailbox.irq_hps`) | `clk_0` → HPS GIC | Direct glitch-free FF (`hps_pending`) into `hps_0.f2h_irq0[3]` | Active-high level (GIC SPI 43 / GIC ID 75); synchronized inside Cyclone V HPS hard macro. |
| Core release & warm-restart control (`core_release`, `restart_req`, `reset_phase_go`) | `clk_0` → `core_pll` | 2-FF / 3-FF synchronizers in `ingrid_spade_core_wrapper` | Controls initial release (`CONTROL[0]`) and repeatable warm restart (`RESTART_CTRL`, `AUTO_RESUME=0/1`). |
| Core status & restart acks (`halt`, `core_released`, `drain_ack`, `reset_ack`, `drain_stage_gray[3:0]`) | `core_pll` → `clk_0` | 2-FF synchronizers + 4-bit Gray-coded stage in `ingrid_bringup` | Reports live/fault drain stage (`0..11`, incl. `BARRIER_PLIC`), handshake acks, and synchronized `CORE_RELEASED` / `CORE_HELD`. |
| Mailbox staging → shadow handoff | Single 50 MHz domain | Atomic doorbell latch inside `ingrid_mailbox` | Not a clock crossing: isolates HPS speculative staging (`s1`) from the core's read-only shadow (`s0`). |

---

## 2. Core Microarchitecture and Execution Lifecycle

The top-level entity `ingrid_spade_core` (`src/main.spade`) connects seven sub-blocks around a registered execution context (`PreparedExec`):

```mermaid
flowchart TD
    PC["pc (64-bit) + instruction (32-bit)"]
    DEC["DecodedInstruction::decode<br/>src/decode.spade"]
    RF["regfile_sync_scalar<br/>src/regfile.spade · 2x 32x64 M10K · async dbg"]
    PREP["prepared: PreparedExec<br/>registered in Execute"]
    ALU["ingrid_alu_core + ingrid_bitmanip_core<br/>src/alu.spade · src/bitmanip.spade"]
    MUL["ingrid_multiplier<br/>src/multiplier.spade · 2-stage (12 DSPs)"]
    DIV["ingrid_divider<br/>src/divider.spade · 64-step restoring"]
    CSR["ingrid_machine_csr<br/>src/csr.spade · 132 M/S/PMP/Zicntr/Zihpm/Sstc/envcfg CSRs"]
    MMU["ingrid_spade_mmu<br/>src/mmu.spade · Bare/Sv39+Svpbmt+Svvptc · 16-entry TLB"]
    MEM["ingrid_spade_memory_core<br/>src/memory_unit.spade + avalon_mm.spade · Avalon-MM"]
    FSM["CoreState FSM<br/>27 states · precise retirement"]

    PC --> DEC
    PC --> MMU
    DEC --> RF
    DEC --> PREP
    RF -->|"rs1, rs2"| PREP
    PREP -->|"alu_op, a, b"| ALU
    PREP -->|"mul_op, a, b"| MUL
    PREP -->|"div_op, a, b"| DIV
    PREP -->|"csr_addr, rs1"| CSR
    ALU -->|"result / eff_addr / target"| FSM
    MUL -->|"response_result"| FSM
    DIV -->|"response_result"| FSM
    CSR -->|"csr_read_value, satp, trap_target, irq"| FSM
    CSR -->|"satp, priv, mstatus"| MMU
    MMU -->|"translated PA / PTW / fault"| FSM
    MMU -->|"PTW PTE loads"| MEM
    ALU -->|"eff_addr"| MEM
    PREP -->|"write_data (rs2)"| MEM
    PC -->|"fetch addr"| MEM
    MEM -->|"fetched instr / load_value / fault"| FSM
    FSM -->|"writeback (rd, data)"| RF
    FSM -->|"next_pc, next_instruction"| PC
```

### Why `Execute`, `Compute`, `CsrCommit`, and `TrapEntry` Are Split

To meet the 80 MHz Cyclone V timing target cleanly (`82.39 / 83.09 MHz` 4-corner STA, `TNS = 0.000 ns`), instruction execution is split across registered stages:

1. **`Execute`** decompresses and decodes the fetched 16-bit (`RV64C`/`Zca`+`Zcb`+`Zcmop`) or 32-bit instruction in parallel with the M10K `regfile_sync_scalar` read (whose `rf_rs1`/`rf_rs2` addresses are extracted directly from un-gated fetch bits during `FetchResponse` bypassing the full decompressor), evaluates branch comparisons, pre-registers ALU/bitmanip shift controls, and latches operands into `prepared` via fast opcode-only muxes. Only illegal encodings, `ECALL`, `EBREAK`, and `WFI` resolve directly in `Execute` (traps latch into `TrapEntry`).
2. **`Compute`** evaluates the combinational `ingrid_alu_core`, `ingrid_bitmanip_core` (`Zba`/`Zbb`/`Zbs`), a dedicated fast `addr_sum = prepared.a + prepared.b` adder (for branch/jump targets, `data_addr_r`, and `pmp_core_g_r`), CSR queries (`csr_check` from registered `prepared`), `MRET`/`SRET`, and S/U `menvcfg`/`senvcfg` gating for `cbo.*`, validates 16-bit-aligned branch/jump targets or pre-registered `pc + length_bytes` range, and either commits (`ALU`, `BitManip`, `FENCE`, `FENCE.I`, `Branch`, `JAL`/`JALR`, `MRET`/`SRET`), latches `(csr_old_r, csr_wdata_r, csr_wen_r)` into **`CsrCommit`** (so `decode` never drives CSR FFs combinationally), enters `CboCheck` → `CboExecute` (`Zicbom`), or registers `data_addr_r <= addr_sum` into `DataRequest` (where range, shared precomputed PMP (`cmp30_entry`), and RAM-only `amo_allowed` checks execute pre-bus with zero combinational ALU→PMP path).
3. **`TrapEntry`** applies registered `(trap_cause_r, trap_tval_r, trap_epc_r)` to `ingrid_machine_csr` in a dedicated 1-cycle state, decoupling PMP/ALU/IRQ detection from CSR delegation and 64-bit `mtvec`/`stvec` vector addition.

### CoreState FSM Overview

```mermaid
stateDiagram-v2
    [*] --> FetchRequest : rst
    FetchRequest --> TrapEntry : irq / fetch addr or PMP trap
    FetchRequest --> FetchRequest : fetch_allowed & !fetch_ready
    FetchRequest --> FetchResponse : fetch_allowed & fetch_ready
    FetchResponse --> FetchResponse : !fetch_done
    FetchResponse --> TrapEntry : fetch_fault or Beat-2 range/PMP fault (cause 1)
    FetchResponse --> FetchHiRequest : 32-bit straddle at (pc & 7) == 6
    FetchResponse --> Execute : instr ready (2B or 4B)
    FetchHiRequest --> FetchHiResponse : Beat-2 handshake
    FetchHiResponse --> TrapEntry : fetch_fault (cause 1)
    FetchHiResponse --> Execute : Beat-2 merged

    Execute --> TrapEntry : illegal / ECALL / EBREAK / U-WFI / !seq_ok WFI
    Execute --> Wait : M/S WFI & seq_ok
    Execute --> MduRequest : Multiply / Divide
    Execute --> Compute : ALU / BitManip / Load / Store / Atomic / Branch / Jump / Fence / CBO / CSR / MRET / SRET

    Compute --> TrapEntry : target / seq / CSR / MRET / SRET / CBO priv trap
    Compute --> CsrCommit : valid CSR
    CsrCommit --> FetchRequest : direct_write_valid + rd wr + pc+len
    Compute --> FetchRequest : ALU / BitManip / Branch / Jump / MRET / SRET / acked Fence or Fence.I
    Compute --> Compute : Fence / Fence.I waits for order_ack
    Compute --> CboCheck : permitted CBO (data_addr_r <= rs1 & ~31)
    CboCheck --> CboCheck : scanning 4x8B block chunks (PMP + RAM)
    CboCheck --> TrapEntry : range / PMP / !amo_allowed fault (cause 7)
    CboCheck --> CboExecute : all 32B block checks passed
    CboExecute --> CboExecute : !cbo_ack
    CboExecute --> FetchRequest : cbo_ack (clears reservation, retires)
    Compute --> DataRequest : Load / Store / Atomic & seq_ok (data_addr_r <= alu.result)

    DataRequest --> TrapEntry : range / PMP / !amo_allowed / atomic misalign
    DataRequest --> AtomicOrderBefore : valid atomic prior to data operation
    AtomicOrderBefore --> DataRequest : order_ack
    DataRequest --> AtomicOrderAfter : sc_fail_enter (latches sc_failed_r, zero bus write)
    DataRequest --> DataRequest : !data_ready
    DataRequest --> DataResponse : Load / Store / LR / valid SC
    DataRequest --> AmoReadResponse : AMO read handshake
    DataResponse --> DataResponse : !data_done
    DataResponse --> TrapEntry : data_fault (cause 4/6)
    DataResponse --> FetchRequest : non-atomic completion
    DataResponse --> AtomicOrderAfter : LR or valid SC completion
    AmoReadResponse --> AmoWriteRequest : AMO read done (non-interruptible)
    AmoWriteRequest --> AmoWriteResponse : AMO write handshake
    AmoWriteResponse --> AtomicOrderAfter : AMO commit
    AtomicOrderAfter --> FetchRequest : order_ack (commits failed SC if sc_failed_r)

    MduRequest --> TrapEntry : !seq_ok trap (cause 1)
    MduRequest --> MduRequest : !mdu_request_accepted
    MduRequest --> MduResponse : mdu_request_accepted
    MduResponse --> MduResponse : !mdu_response_valid
    MduResponse --> FetchRequest : mdu_response_consumed

    Wait --> Wait : (mie & mip) == 0
    Wait --> TrapEntry : wait_wake_trap (epc <= pc+len)
    Wait --> FetchRequest : wait_wake & !irq_enabled (resume pc+len)

    TrapEntry --> FetchRequest : apply trap_*_r, clear reservation, pc <= trap_target
```

### Typical Execution-Phase Latencies (Excluding Bus Wait)

| Instruction Class | States After `FetchResponse` | Execution Cycles | Notes |
|---|---|---:|---|
| `ECALL`, `EBREAK`, `Illegal` | `Execute` → `TrapEntry` | 2 | Latches trap in `Execute`, applies in `TrapEntry`, fetches handler in `FetchRequest`. |
| `MRET`, `SRET` | `Execute` → `Compute` | 2 | Restores privilege/`MIE`/`SIE`/`pc` and clears reservation in `Compute`. |
| `CSR*` (`Zicsr`/`Zicntr`/`Zihpm`) | `Execute` → `Compute` → `CsrCommit` | 3 | Queries/validates in `Compute`, commits `csr_wdata_r` + `rd` in `CsrCommit`. |
| `WFI` (when `(mie & mip) == 0`) | `Execute` → `Wait` | 1 + wait | No bus traffic in `Wait`; wakes on `(mie & mip) != 0` (traps via `TrapEntry` if globally eligible). |
| `ALU`, `Zicond` (`czero.{eqz,nez}`), `BitManip`, `PAUSE` (`Zihintpause`), `Zihintntl`, `Zicbop`, `Zimop`/`Zcmop`, `Branch`, `JAL`/`JALR` | `Execute` → `Compute` | 2 | Commits in `Compute` with zero `order_req` barrier. |
| `FENCE` (non-`PAUSE`), `FENCE.I` (`Zifencei`) | `Execute` → `Compute` | 2 + barrier | Asserts `order_req` (plus `fence_i_req` for L1 invalidation on `FENCE.I`) and waits in `Compute` for `order_ack`. |
| `Zicbom` (`cbo.{inval,clean,flush}`) | `Execute` → `Compute` → (`CboTranslate` →) `CboCheck` (4 cycles) → `CboExecute` | 6 + maint | 4-cycle 32 B block PMP/RAM scan in `CboCheck`, then waits in `CboExecute` for `cbo_ack`. |
| `Zicboz` (`cbo.zero`) | `Execute` → `Compute` → (`CboTranslate` →) `CboCheck` (4 cycles) → 4 × (`CboZeroRequest` → `CboZeroResponse`) | 6 + 4 × store | 4-cycle 32 B W-PMP/RAM scan in `CboCheck`, then 4 sequential 64-bit aligned `SD 0` writes (`byteenable = 0xFF`) over Avalon-MM (updates L1 on hit, write-through to DDR3, clears `Zalrsc` reservation, retires once). |
| `MUL`, `MULH`, `MULHU`, `MULHSU`, `MULW` | `Execute` → `MduRequest` → 2× `MduResponse` | 4 | 2-stage pipelined 64×64→128 DSP multiply (2 cycles in `MduResponse`; 12 DSP blocks). |
| `DIV*`/`REM*` (divisor == 0) | `Execute` → `MduRequest` → `MduResponse` | 3 | Fast-path zero-divisor result (1 cycle in `MduResponse`). |
| `DIV*`/`REM*` (divisor != 0) | `Execute` → `MduRequest` → `MduResponse` | 67 | 64 restoring cycles + 1 `Response` cycle in `ingrid_divider`. |
| `Load` / `Store` | `Execute` → `Compute` → `DataRequest` → `DataResponse` | 5 + bus | `Execute` (1) + `Compute` (1) + 3-cycle data phase on a latency-0 slave or local misalignment (`bus` = extra `waitrequest`/`WaitRead` cycles); out-of-range/PMP traps via `TrapEntry` from `DataRequest`. |

---

## 3. Avalon-MM Single-Master Protocol and Signaling

A single 64-bit, byte-addressed Avalon-MM master (`avm_*`) serves both instruction fetches and data accesses through `ingrid_spade_memory_core` (`src/memory_unit.spade`, alongside the preserved standalone `ingrid_spade_memory` / `ingrid_spade_memory_dut` test wrapper). Its signal bundle `AvalonMasterMM<DWIDTH, AWIDTH>` and helpers live in the shared `src/avalon_mm.spade` module alongside the reversed `AvalonSlaveMM` view used by UART and CLINT.

- **One command at a time, `waitrequestAllowance = 0`:** a command transfers on the rising clock edge where its command signal is asserted, `avm_waitrequest` is low, and reset is deasserted (shared reset-gated acceptance predicates). While `avm_waitrequest` is high, the adapter holds `avm_address`, `avm_read`/`avm_write`, `avm_writedata`, and `avm_byteenable` stable.
- **Word-aligned address + byte-lane steering:** `avm_address` is always `address & 0xFFFF_FFF8` (8-byte aligned). The low three address bits `address[2:0]` shift `avm_byteenable` and `avm_writedata` to the target little-endian lanes (RV64C `IALIGN=16` instruction fetches enable `0x0F`/`0x3C`/`0xF0` for 4-byte reads at offsets `0`/`2`/`4` and `0xC0` for the 2-byte Beat-1 read at offset `6`).
- **Variable read latency (0 or more cycles):** reads accept `avm_readdatavalid` either on the same rising edge as command acceptance (latency-0 slaves such as `ingrid_uart`, `ingrid_clint`, and `ingrid_cache_ctrl.s0`) or on any later edge (`WaitRead`, such as `onchip_memory2_0` and `ingrid_mailbox` through the QSys clock crossing).
- **Arbitration and response tagging:** `ingrid_spade_memory` merges `data_req` and `fetch_req` into one `pending` slot (`data_req` wins if both assert simultaneously) and remembers whether the in-flight transaction is a fetch or data access. In the sequential core, fetch and data states are mutually exclusive.
- **No Avalon `response` (bus-error) port:** the core's Avalon-MM master does **not** expose an `avm_response` error input. Unmapped 32-bit addresses are intercepted locally inside `ingrid_spade_core_wrapper` (returning `0` on read, dropping writes, and setting `CACHE_CTRL.STATUS.ERR_UNMAPPED` with zero bus traffic), while upper-64-bit range checks (`addr >> 32 != 0`), PMP checks, `!amo_allowed` RAM guards, and natural-alignment checks trap synchronously pre-bus. See [Unified Memory Model & Coherence](../architecture/memory-model-and-coherence.md).

```mermaid
sequenceDiagram
    participant Core as CoreState FSM
    participant Adapter as ingrid_spade_memory
    participant Bus as Avalon-MM Interconnect / Slave

    Note over Core,Bus: 1. Instruction Fetch (latency >= 1 with waitrequest stall)
    Core->>Adapter: FetchRequest(addr=pc) [FetchRequest -> FetchResponse]
    Adapter->>Bus: avm_read=1, avm_address=(pc & ~7), avm_byteenable=0x0F/0xF0
    Bus-->>Adapter: avm_waitrequest=1 (stall, adapter holds command)
    Bus-->>Adapter: avm_waitrequest=0 (command accepted -> WaitRead)
    Adapter->>Bus: avm_read=0
    Bus-->>Adapter: avm_readdatavalid=1, avm_readdata=word64 (-> Respond)
    Adapter-->>Core: FetchResponse(instr32, fault=0) [FetchResponse -> Execute]

    Note over Core,Bus: 2. Data Load from Latency-0 Core Peripheral (e.g., CLINT / UART)
    Core->>Adapter: DataRequest(addr, LD) [DataRequest -> DataResponse]
    Adapter->>Bus: avm_read=1, avm_address=(addr & ~7), avm_byteenable=0xFF
    Bus-->>Adapter: avm_waitrequest=0, avm_readdatavalid=1, avm_readdata=val (same edge!)
    Adapter-->>Core: DataResponse(data=val, fault=0) [DataResponse -> FetchRequest]

    Note over Core,Bus: 3. Data Store (no bus write response, local ack on acceptance)
    Core->>Adapter: DataRequest(addr, SW, data) [DataRequest -> DataResponse]
    Adapter->>Bus: avm_write=1, avm_address=(addr & ~7), avm_byteenable=mask<<off, avm_writedata=data<<shift
    Bus-->>Adapter: avm_waitrequest=0 (write committed -> Respond locally)
    Adapter-->>Core: DataResponse(data=0, fault=0) [DataResponse -> FetchRequest]
```

---

## 4. Dual-Perspective Memory Map and Interrupt Routing

All base addresses, spans, and register offsets are declared once in `build.py` (`PlatformMapConfig`) and rendered by `pybuild.mapgen` into SystemVerilog packages, C/Zig/Rust headers, linker scripts, and JSON.

### Core Byte Address Space (`ingrid_spade_core_wrapper`, 32-bit physical)

| Core Address Range | Size | Target Component | Clock | Purpose |
|---|---:|---|---|---|
| `0x0000_0000`–`0x0000_3FFF` | 16 KiB | `onchip_memory2_0.s2` | 50 MHz (CDC) | **BOOT region** — Quartus-initialized bootloader (`.text`/`.rodata`/`.bss`, stack grows down from `0x04000`, uncached). |
| `0x0000_4000`–`0x0000_403F` | 64 B | `onchip_memory2_0.s2` | 50 MHz (CDC) | **HANDOFF record** — bootloader→HPS metadata (`MAGIC = "INGRIDHO"`, `SEQ`, `STATE`, `REASON`, `ENTRY_PC`, `IMG_BASE`, `IMG_LEN`, `MAILBOX_BASE`). |
| `0x0000_4040`–`0x0000_407F` | 64 B | `onchip_memory2_0.s2` | 50 MHz (CDC) | **RESULT area** — payload evidence convention (`MAGIC = "INGRIDOK"`, `COUNTER`, plus optional DDR runtime evidence). |
| `0x0000_4800`–`0x0000_4FFF` | 2 KiB | `onchip_memory2_0.s2` | 50 MHz (CDC) | **`m2s_events` queue** — M-monitor → S-mode SPSC event queue (`INGRM2S1`, 16×64 B slots + 896 B `USB_TX_BUF` at `0x4C80`). |
| `0x0000_5000`–`0x0000_7FFF` | 12 KiB | `onchip_memory2_0.s2` | 50 MHz (CDC) | **IPC v2 window** — uncached bidirectional HPS↔kernel shared rings inside the 16 KiB reserved BRAM (`0x4000`–`0x7FFF`). |
| `0x0002_0000`–`0x0002_00FF` | 256 B | `ingrid_mailbox.s0` | 50 MHz (CDC) | **Doorbell Mailbox** (64-bit, 32 words: `ID`, `CAPS`, shadow staging regs, `IRQ_STATUS`, `ACK`, `CORE_STATUS`, `DOORBELL_COUNT`, `HPS_NOTIFY`). |
| `0x0002_0100`–`0x0002_01FF` | 256 B | `ingrid_uart.s0` | `core_pll` (native) | **Fabric UART** (`DATA`, `STATUS`, `IRQ_ENABLE`, `IRQ_PENDING`, `IRQ_CLEAR`; lane 0, 8N1 115200 nominal via generated baud divisor). |
| `0x0002_0200`–`0x0002_02FF` | 256 B | `ingrid_clint.s0` | `core_pll` (native) | **CLINT** (`0x00 MSIP`, `0x08 MTIME`, `0x10 MTIMECMP`; `core_clock_hz` tick). |
| `0x0002_0300`–`0x0002_03FF` | 256 B | `ingrid_cache_ctrl.s0` | `core_pll` (native) | **Cache & DDR Control** (`ID`, `CAPS`, `CMD`, `STATUS`, `ERR_CLEAR`, `DDR_*`; [DDR3 & L1 Cache](../features/ddr3-and-l1-cache.md)). |
| `0x0C00_0000`–`0x0C3F_FFFF` | 4 MiB | `ingrid_plic.s0` | `core_pll` (native) | **SiFive PLIC** (`sifive,plic-1.0.0`, 4 sources, 2 contexts M/S; [PLIC](../features/plic.md)). |
| `0x8000_0000`–`0x83FF_FFFF` | 64 MiB | `ingrid_cache_l1_v0` → `avm_ddr` → `hps_0.f2h_sdram0_data` | `core_pll` (direct 1:1) | **DDR3 / PAYLOAD region** — HPS-staged soft-core executables, kernel image, heap, and stack (phys `0x3000_0000`–`0x33FF_FFFF`). |

### HPS Address Map (Lightweight Bridge `0xFF20_0000` + DDR3 Carveout)

| Bus / Offset | HPS Physical Base | Target Component | Width | Notes |
|---:|---:|---|---|---|
| LW `0x0000_1000` | `0xFF20_1000` | `sysid_qsys.control_slave` | 32-bit | GHRD System ID |
| LW `0x0000_2000` | `0xFF20_2000` | `jtag_uart.avalon_jtag_slave` | 32-bit | GHRD JTAG UART (`f2h_irq0[2]`) |
| LW `0x0000_3000` | `0xFF20_3000` | `led_pio.s1` | 32-bit | GHRD LEDs |
| LW `0x0000_4000` | `0xFF20_4000` | `dipsw_pio.s1` | 32-bit | GHRD DIP switches (`f2h_irq0[0]`) |
| LW `0x0000_5000` | `0xFF20_5000` | `button_pio.s1` | 32-bit | GHRD pushbuttons (`f2h_irq0[1]`) |
| LW `0x0000_6000` | `0xFF20_6000` | `ILC.avalon_slave` | 32-bit | GHRD Interrupt Latency Counter |
| LW `0x0000_7000` | `0xFF20_7000` | `ingrid_bringup.s0` | 32-bit | 64 B bring-up & repeatable warm-restart block (`CONTROL`, `STATUS`, `HALT_*`, `RESTART_*`, 4-bit `DRAIN_STAGE`) |
| LW `0x0000_8000` | `0xFF20_8000` | `ingrid_mailbox.s1` | 32-bit | HPS view of mailbox (4 KiB UIO page `ingrid-mbox`; `irq_hps` on `f2h_irq0[3]`, GIC SPI 43 / ID 75) |
| LW `0x0000_9000` | `0xFF20_9000` | `ingrid_cache_ctrl.s1` | 32-bit | HPS view of DDR/cache control (4 KiB UIO page `ingrid-cache`, internal CDC to `core_pll`) |
| LW `0x0002_0000` | `0xFF22_0000` | `onchip_memory2_0.s1` | 32→64-bit | 32 KiB shared BRAM (`0xFF22_0000`–`0xFF22_7FFF`, UIO device `ghrd-bram`) |
| SDRAM carveout | `0x3000_0000` | `/reserved-memory` `no-map` DDR3 | 64 MiB | Backing memory for core `0x8000_0000`–`0x83FF_FFFF` (UIO device `ingrid-ddr`) |

### Interrupt Routing Summary

| Core Input | QSys Source(s) | CDC | `mip` / `mie` Bit | `mcause` / `scause` | Priority |
|---|---|---|---|---|---:|
| `irq_m_external` | `ingrid_plic.irq_m_external` (Context 0: Source 1 = `mailbox_irq_crosser.sender`, Source 2 = `ingrid_uart.irq_sender`, Sources 3–4 spare) | Source 1: `altera_irq_clock_crosser` (`clk_0`→`core_pll`). Source 2 & PLIC: native `core_pll` | Bit 11 (`MEIP`/`MEIE`) | `0x8000_0000_0000_000B` (11) | **1 (highest M)** |
| `irq_software` | `ingrid_clint.irq_software` (`MSIP[0] && !rst`) | Native `core_pll` conduit | Bit 3 (`MSIP`/`MSIE`) | `0x8000_0000_0000_0003` (3) | **2 (M)** |
| `irq_timer` | `ingrid_clint.irq_timer` (`(MTIME >= MTIMECMP) && !rst`) | Native `core_pll` conduit | Bit 7 (`MTIP`/`MTIE`) | `0x8000_0000_0000_0007` (7) | **3 (M)** |
| `irq_s_external` | `ingrid_plic.irq_s_external` (Context 1, ORed into `mip.SEIP` read view) | Native `core_pll` conduit | Bit 9 (`SEIP`/`SEIE`) | `0x8000_0000_0000_0009` (9, delegated via `mideleg[9]`) | **1 (highest S)** |

---

## 5. Step-by-Step Walkthroughs

### A. Executing a Normal Instruction (`ADD` / `LD` / `MUL`)

1. **`FetchRequest`:** If no enabled interrupt is pending and `pc` is 16-bit aligned (`(pc & 1) == 0`), inside `[0, 0xFFFF_FFFF]`, and PMP-allowed, the core hands `FetchRequest { address: trunc(pc) }` to `ingrid_spade_memory` and transitions to `FetchResponse`.
2. **`FetchResponse`:** The memory adapter issues `avm_read` on the containing 8-byte word, waits for `avm_readdatavalid`, and extracts the target halfword/word. If `pc % 4 == 2` and `raw16[1:0] == 2'b11` (a 32-bit instruction straddling `pc + 2`), the core checks range + PMP at `pc + 2` and runs a second beat (`FetchHiRequest` → `FetchHiResponse`) before latching the 32-bit instruction and entering `Execute`.
3. **`Execute`:** `src/decompress.spade` expands any 16-bit `RV64C` (`Zca`+`Zcb`+`Zcmop`) encoding, `DecodedInstruction::decode` decodes the canonical 32-bit instruction, `regfile` asynchronously returns `rs1`/`rs2`, and `prepared` captures the operand mux outputs (`a`, `b`), `write_data` (`rs2`), `rd`, and control flags.
   - For **`ADD`** (or **`Zba`/`Zbb`/`Zbs` BitManip**): transitions to `Compute`, where `ingrid_alu` / `ingrid_bitmanip` computes the result, checks `(pc + length_bytes) >> 32 == 0`, writes `rd`, advances `pc <= pc + length_bytes`, and returns to `FetchRequest`.
   - For **`LD`**: transitions to `Compute` (verifying `pc + length_bytes` in range and registering `data_addr_r <= alu.result`) → `DataRequest` (verifying `data_addr_r >> 32 == 0` and shared 30-bit PMP pre-bus, issuing `DataRequest`) → `DataResponse` (waiting for `load_value`, writing `rd`, advancing `pc <= pc + length_bytes`) → `FetchRequest`.
   - For **`MUL`**: skips `Compute` and enters `MduRequest` (verifying `pc + length_bytes` in range, asserting `mul_request_valid`) → `MduResponse` (consuming `multiplier.response_result` one cycle later, writing `rd`, advancing `pc <= pc + length_bytes`) → `FetchRequest`.

### B. Accessing Shared BRAM, DDR3 Main Memory, and MMIO Peripherals

- **Shared BRAM (`0x0000_0000`–`0x0000_7FFF`, 32 KiB):** Both `onchip_memory2_0.s2` (core) and `onchip_memory2_0.s1` (HPS) access the same uncached M10K cells for bootloader/M-monitor storage, handoff/result records, `m2s_events`, and IPC v2 rings.
- **DDR3 Main Memory (`0x8000_0000`–`0x83FF_FFFF`, 64 MiB):** Routed inside `ingrid_spade_core_wrapper` through `ingrid_cache_l1_v0` (16 KiB direct-mapped write-through unified L1 cache and 64↔256-bit adapter) onto direct 256-bit `avm_ddr` (`hps_0.f2h_sdram0_data`, physical `0x3000_0000`–`0x33FF_FFFF`). HPS stages payloads into `ingrid-ddr`, reads them back, stages mailbox metadata, and rings the doorbell; the bootloader issues `CACHE_CTRL.CMD.INVAL_ALL` before jumping. Core writes to HPS-visible BRAM/mailbox automatically trigger Cyclone V `dirty_bank_mask[7:0]` DDR drain barriers first.
- **MMIO Peripherals (`0x0002_0000`–`0x0002_03FF` & `0x0C00_0000`–`0x0C3F_FFFF`):** The four low-address peripherals sit on 8-byte-aligned register offsets inside 256-byte windows, and `ingrid_plic` occupies the 4 MiB window at `0x0C00_0000`. `ingrid_uart`, `ingrid_clint`, `ingrid_cache_ctrl.s0`, and `ingrid_plic` respond in 0 cycles (`readdatavalid` on the acceptance edge) in the `core_pll` domain, while `ingrid_mailbox.s0` crosses to 50 MHz `clk_0` with 1-cycle slave latency and `avm_waitrequest` handshaking.

### C. Taking a Trap or Interrupt and Returning via `MRET` / `SRET`

- **Synchronous trap** (e.g., illegal instruction in `Execute`, misaligned branch target or illegal CSR/CBO in `Compute`, out-of-range/PMP-denied/`!amo_allowed` access in `DataRequest`/`CboCheck`, misaligned load/store in `DataResponse`): the core suppresses all architectural register writes, stores, `minstret` increments, and sequential PC updates, latches `(trap_cause_r, trap_tval_r, trap_epc_r)` into `TrapEntry`, and clears any `LR`/`SC` reservation. Traps from S/U-mode with `medeleg[code] == 1` delegate to S-mode (`sepc <= pc & ~1`, `scause <= cause`, `stval <= tval`, `SPP <= priv`, `SPIE <= SIE`, `SIE <= 0`, `pc <= stvec & ~3`); all other traps enter M-mode (`mepc <= pc & ~1`, `mcause <= cause`, `mtval <= tval`, `MPP <= priv`, `MPIE <= MIE`, `MIE <= 0`, `pc <= mtvec & ~3`).
- **Asynchronous interrupt:** sampled **only** at the `FetchRequest` boundary (or when waking from `Wait`; suppressed mid-`AMO` and mid-`CboExecute`). M-mode interrupts (`MEI > MSI > MTI`) preempt S/U-mode unconditionally and jump via `TrapEntry` to `mtvec`; delegated S-mode interrupts (`SEI > SSI > STI` via `mideleg = 0x0222`) jump via `TrapEntry` to `stvec` (`base + 4*code` in vectored mode, or `base` in direct mode).
- **`MRET` / `SRET`:** resolve in `Compute`, check that `mepc` / `sepc` is 16-bit aligned (`& 1 == 0`) and in the 32-bit physical space, restore privilege and `MIE`/`SIE` from `MPP`/`SPP` and `MPIE`/`SPIE`, clear any `LR`/`SC` reservation, redirect `pc <= epc`, and enter `FetchRequest`.

### D. Sleeping and Waking on `WFI`

1. In `Execute`, M-mode or S-mode `WFI` (`0x10500073`; U-mode traps Illegal) checks that `pc + length_bytes` fits in the 32-bit physical space (otherwise trapping with cause 1, `tval = pc + length_bytes`), holds `pc` unchanged, writes nothing, and transitions to `CoreState::Wait`.
2. In `Wait`, the core emits **zero Avalon commands** and evaluates `(csr.mie & csr.mip) != 0` every clock, **independent of global `MIE`/`SIE`**.
3. When a locally enabled interrupt becomes pending:
   - If the highest-priority pending interrupt is globally eligible (M-mode interrupt when `priv < M || MIE == 1`, or delegated S-mode interrupt when `priv == S && SIE == 1`): the wake trap fires on that edge with `mepc`/`sepc <= pc + length_bytes`, `cause <= interrupt_cause`, `tval <= 0`, `pc <= trap_target`, and state → `FetchRequest`.
   - If globally masked: no trap is taken; `pc <= pc + length_bytes` (retiring `WFI` cleanly), state → `FetchRequest`, and the interrupt remains pending until software enables `MIE`/`SIE`.

---

## 6. Component Reference and Related Documentation

### Core Component Reference Pages

| Page | Source Files Covered | Summary |
|---|---|---|
| [Control Unit and Top-Level FSM](./control-and-fsm.md) | `src/main.spade`, `src/common.spade` | Port list, 27-state FSM, `PreparedExec`, precise retirement, reset, `WFI`, `Zifencei`, `Zicbom`, `Zicboz`, Sv39 states, `DataMisalignPmp`, legacy ports |
| [Decoder and Register File](./decode-and-regfile.md) | `src/decode.spade`, `src/decompress.spade`, `src/regfile.spade` | RV64IMACSU+Zba/Zbb/Zbs+Zcb+Zifencei+Zicbom+Zicbop+Zicboz+Zicond+Zihintntl+Zihintpause+Zimop+Zcmop+Zicsr ISA matrix, immediates, illegal detection, 2-bank M10K `regfile_sync` |
| [ALU and RV64M Multiply/Divide](./alu-and-rv64m.md) | `src/alu.spade`, `src/multiplier.spade`, `src/divider.spade` | Registered ALU boundary (`ingrid_alu_core` + `ingrid_bitmanip_core`), 2-stage pipelined multiplier, 64-step restoring divider, corner cases |
| [Machine/Supervisor/User CSRs, Traps & HPM](./csr-and-traps.md) | `src/csr.spade`, `src/pmp.spade`, `src/main.spade` | 131 CSRs (44 M/S/PMP/`Zicntr`/envcfg + 87 hardwired-zero `Zihpm`), WARL masks, exception priority, `MRET`/`SRET`, future live-HPM roadmap |
| [Avalon-MM Memory Unit](./avalon-memory-unit.md) | `src/avalon_mm.spade`, `src/memory_unit.spade` | Shared bundle subset/helpers, single-master arbitration, byte-enable/lane steering, load extension, fault split |
| [Sv39 Memory Management Unit](./mmu-sv39.md) | `src/mmu.spade`, `sim/test/test_spade_mmu.py`, `sim/test/test_ingrid_spade_sv39.py` | Integrated Bare/Sv39 PTW, Svade A/D policy, `Svpbmt` v1.0, `Svvptc` v1.0, 16-entry unified FF TLB, `SFENCE.VMA` contract |
| [Platform Wrapper, CDC, and Peripherals](./platform-wrapper-and-bus.md) | `platform/ghrd/ip/ingrid_*`, `soc_system.qsys`, `build.py` | QSys wrapper, clock/reset domains, shared BRAM, bringup/mailbox/UART/CLINT/cache_ctrl/PLIC |

### Normative Feature and Subsystem Specs

- [Unified Memory Model, PMAs, Ordering & Coherence](../architecture/memory-model-and-coherence.md)
- [M-Mode Trap and Interrupt MVP Contract](../subsystems/spade-core/m-mode-traps.md)
- [RV64M Multiply and Divide Extension](../subsystems/spade-core/rv64m-extension.md)
- [Spade Workspace and Simulation Path](../subsystems/spade-core/workspace-and-sim.md)
- [HPS-Controlled Boot and Mailbox Handoff](../features/hps-boot-handoff.md)
- [DDR3 Main Memory & Unified L1 Cache](../features/ddr3-and-l1-cache.md)
- [Fabric Avalon-MM UART and DE10-Nano Wiring](../features/fabric-uart.md)
- [Core-Local Interruptor (CLINT)](../features/clint.md)
