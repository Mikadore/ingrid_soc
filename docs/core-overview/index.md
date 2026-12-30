# Ingrid Core Overview

The **Ingrid Spade Core** (`ingrid_spade_core`) is a sequential, single-hart, in-order **RV64IM** Machine-mode processor written in [Spade](https://spade-lang.org/) under `src/` and integrated into the DE10-Nano Cyclone V (`5CSEBA6U23I7`) SoC fabric via Platform Designer.

It executes one instruction at a time with no pipeline, no speculation, and no caches. Architectural registers, the program counter, immediates, and ALU/MDU datapaths are 64 bits wide (`XLEN = 64`), instructions use fixed 32-bit encodings (`INSTR_WIDTH = 32`), and physical bus addresses are 32 bits wide (`ADDR_WIDTH = 32`) behind a single 64-bit **Avalon-MM** master interface.

> [!NOTE]
> All signal names, port widths, FSM states, register offsets, and address maps in this guide reflect the current repository RTL under `src/` and `platform/ghrd/` and the single-source platform map in `build.py`.

---

## 1. SoC Architecture and Clock-Domain Boundaries

Inside the DE10-Nano Platform Designer system (`platform/ghrd/soc_system.qsys`), the SoC is split across two fabric clock domains:

- **50 MHz `clk_0` domain (`FPGA_CLK1_50`):** hosts the HPS lightweight bridge (`hps_0.h2f_lw_axi_master` → `mm_bridge_0`), the bring-up register block (`ingrid_bringup`), the HPS↔core doorbell mailbox (`ingrid_mailbox`), and the 128 KiB dual-port M10K on-chip RAM (`onchip_memory2_0`, configured with `singleClockOperation = true` on `clk_0.clk`).
- **Core PLL domain (`core_pll.outclk0`, 50 MHz default):** hosts `ingrid_spade_core`, the fabric UART (`ingrid_uart`), and the core-local interruptor (`ingrid_clint`), released by `core_reset_controller` once `clk_0.clk_reset` clears and `core_pll.locked` asserts. The target frequency is configured once via `PlatformMapConfig.core_clock_hz` in `build.py` (which patches `core_pll` during QSys staging, sets CLINT's tick rate, and derives the UART baud divisor); `core_pll` and the CDC boundaries stay in place so the core clock remains easily reconfigurable.

```mermaid
flowchart TB
    subgraph CLK50["50 MHz clk_0 Domain (FPGA_CLK1_50)"]
        direction LR
        HPS["hps_0 (ARM Cortex-A9)<br/>h2f_lw_axi_master"]
        MMB["mm_bridge_0<br/>32-bit · base 0xFF20_0000"]
        BRINGUP["ingrid_bringup<br/>0x7000 · 32-bit"]
        MBOX["ingrid_mailbox<br/>s1: 0x8000 · s0: 64-bit"]
        BRAM["onchip_memory2_0<br/>128 KiB M10K · 64-bit dual-port"]
        HPS --> MMB
        MMB -->|"0x7000"| BRINGUP
        MMB -->|"0x8000"| MBOX
        MMB -->|"0x20000 (s1)"| BRAM
    end

    subgraph CDC["Clock-Domain Crossings"]
        direction LR
        REL_CDC["Wrapper 2-FF Sync<br/>core_release (clk_0 -> core_pll)"]
        STAT_CDC["Bringup 2-FF Sync + Capture<br/>status (core_pll -> clk_0)"]
        IRQ_CDC["mailbox_irq_crosser<br/>altera_irq_clock_crosser (clk_0 -> core_pll)"]
        AVM_CDC["QSys Avalon-MM<br/>Handshake Crosser (core_pll <-> clk_0)"]
    end

    subgraph CLKCORE["Core PLL Domain (core_pll.outclk0, 50 MHz default)"]
        direction LR
        CORE["ingrid_spade_core_wrapper<br/>(ingrid_spade_core)"]
        UART["ingrid_uart<br/>0x20100 · 64-bit · 8N1"]
        CLINT["ingrid_clint<br/>0x20200 · 64-bit · core_pll"]
        CORE -->|"avm 0x20100"| UART
        CORE -->|"avm 0x20200"| CLINT
        UART -->|"irq_external bit 1"| CORE
        CLINT -->|"irq_software conduit"| CORE
        CLINT -->|"irq_timer conduit"| CORE
    end

    BRINGUP -->|"core_release / restart handshake"| REL_CDC
    REL_CDC -->|"core_rst / periph_soft_rst"| CORE
    CORE -->|"status / drain_ack / reset_ack / stage_gray"| STAT_CDC
    STAT_CDC --> BRINGUP
    MBOX -->|"irq (PENDING level)"| IRQ_CDC
    IRQ_CDC -->|"irq_external bit 0"| CORE
    CORE -->|"avm 0x00000 / 0x20000"| AVM_CDC
    AVM_CDC -->|"s2 (0x00000)"| BRAM
    AVM_CDC -->|"s0 (0x20000)"| MBOX
```

### Clock-Domain Crossing (CDC) Summary

| Boundary | Direction | Mechanism | Notes |
|---|---|---|---|
| Core Avalon master → BRAM `s2` / Mailbox `s0` | `core_pll` ↔ `clk_0` | QSys `altera_avalon_st_handshake_clock_crosser` | Single outstanding command; core stalls on `avm_waitrequest`. During warm core restart, `mm_interconnect_0` stays out of reset while the wrapper quiesces `avm` and issues 4 sequential write-commit barrier reads (BRAM, Mailbox, UART, CLINT) before resetting the core, peripherals, and mailbox. |
| Mailbox doorbell IRQ (`ingrid_mailbox.irq`) | `clk_0` → `core_pll` | `mailbox_irq_crosser` (`altera_irq_clock_crosser`) | Single CDC owner for HPS→core mailbox IRQ. Feeds `irq_external[0]`; wrapper adds no second synchronizer. |
| Mailbox HPS notify IRQ (`ingrid_mailbox.irq_hps`) | `clk_0` → HPS GIC | Direct glitch-free FF (`hps_pending`) into `hps_0.f2h_irq0[3]` | Active-high level (GIC SPI 43 / GIC ID 75); synchronized inside Cyclone V HPS hard macro. |
| Core release & warm-restart control (`core_release`, `restart_req`, `reset_phase_go`) | `clk_0` → `core_pll` | 2-FF / 3-FF synchronizers in `ingrid_spade_core_wrapper` | Controls initial release (`CONTROL[0]`) and repeatable warm restart (`RESTART_CTRL`, `AUTO_RESUME=0/1`). |
| Core status & restart acks (`halt`, `core_released`, `drain_ack`, `reset_ack`, `drain_stage_gray[2:0]`) | `core_pll` → `clk_0` | 2-FF synchronizers + Gray-coded stage in `ingrid_bringup` | Reports live/fault drain stage, handshake acks, and synchronized `CORE_RELEASED` / `CORE_HELD`. |
| Mailbox staging → shadow handoff | Single 50 MHz domain | Atomic doorbell latch inside `ingrid_mailbox` | Not a clock crossing: isolates HPS speculative staging (`s1`) from the core's read-only shadow (`s0`). |

---

## 2. Core Microarchitecture and Execution Lifecycle

The top-level entity `ingrid_spade_core` (`src/main.spade`) connects six sub-blocks around a registered execution context (`PreparedExec`):

```mermaid
flowchart TD
    PC["pc (64-bit) + instruction (32-bit)"]
    DEC["DecodedInstruction::decode<br/>src/decode.spade"]
    RF["regfile<br/>src/regfile.spade · 32x64 · async dbg"]
    PREP["prepared: PreparedExec<br/>registered in Execute"]
    ALU["ingrid_alu<br/>src/alu.spade · combinational"]
    MUL["ingrid_multiplier<br/>src/multiplier.spade · 1-cycle"]
    DIV["ingrid_divider<br/>src/divider.spade · 64-step restoring"]
    CSR["ingrid_machine_csr<br/>src/csr.spade · 8 M-mode CSRs"]
    MEM["ingrid_spade_memory<br/>src/memory_unit.spade + avalon_mm.spade · Avalon-MM"]
    FSM["CoreState FSM<br/>9 states · precise retirement"]

    PC --> DEC
    DEC --> RF
    DEC --> CSR
    DEC --> PREP
    RF -->|"rs1, rs2"| PREP
    RF -->|"rs1"| CSR
    PREP -->|"alu_op, a, b"| ALU
    PREP -->|"mul_op, a, b"| MUL
    PREP -->|"div_op, a, b"| DIV
    ALU -->|"result / eff_addr / target"| FSM
    MUL -->|"response_result"| FSM
    DIV -->|"response_result"| FSM
    CSR -->|"csr_read_value, trap_target, mret_target, irq"| FSM
    ALU -->|"eff_addr"| MEM
    PREP -->|"write_data (rs2)"| MEM
    PC -->|"fetch addr"| MEM
    MEM -->|"fetched instr / load_value / fault"| FSM
    FSM -->|"writeback (rd, data)"| RF
    FSM -->|"next_pc, next_instruction"| PC
```

### Why `Execute` and `Compute` Are Split

To meet the 40 MHz Cyclone V timing target cleanly, instruction execution is split across two states:

1. **`Execute`** decodes the registered 32-bit `instruction`, reads `rs1`/`rs2` from `regfile`, evaluates branch comparisons and combinational CSR queries, and latches ALU/MDU operands (`a`, `b`, `write_data`, `rd`, control flags) into `prepared`. System instructions (`ECALL`, `EBREAK`, `MRET`, `Zicsr`, `WFI`) and illegal instructions resolve immediately in `Execute` without entering `Compute`.
2. **`Compute`** evaluates the combinational `ingrid_alu` strictly on the registered `prepared` operands, validates branch/jump targets or sequential `pc + 4` range, and either commits (`ALU`, `FENCE`, `Branch`, `JAL`/`JALR`) or forwards the effective address into `DataRequest` (loads/stores).

### CoreState FSM Overview

```mermaid
stateDiagram-v2
    [*] --> FetchRequest : rst
    FetchRequest --> FetchRequest : irq / fetch addr trap / !fetch_ready
    FetchRequest --> FetchResponse : fetch_allowed & fetch_ready
    FetchResponse --> FetchResponse : !fetch_done
    FetchResponse --> FetchRequest : fetch_fault (cause 1)
    FetchResponse --> Execute : fetch_done & !fetch_fault

    Execute --> FetchRequest : trap / mret_valid / csr_commit
    Execute --> Wait : WFI & seq_ok
    Execute --> MduRequest : Multiply / Divide
    Execute --> Compute : ALU / Load / Store / Branch / Jump / Fence

    Compute --> FetchRequest : trap / ALU / Branch / Jump / Fence
    Compute --> DataRequest : Load / Store & seq_ok

    DataRequest --> FetchRequest : out-of-range addr trap (cause 5 or 7)
    DataRequest --> DataRequest : !data_ready
    DataRequest --> DataResponse : data_in_range & data_ready
    DataResponse --> DataResponse : !data_done
    DataResponse --> FetchRequest : data_done (commit or misaligned trap 4/6)

    MduRequest --> FetchRequest : !seq_ok trap (cause 1)
    MduRequest --> MduRequest : !mdu_request_accepted
    MduRequest --> MduResponse : mdu_request_accepted
    MduResponse --> MduResponse : !mdu_response_valid
    MduResponse --> FetchRequest : mdu_response_consumed

    Wait --> Wait : (mie & mip) == 0
    Wait --> FetchRequest : (mie & mip) != 0 (trap if MIE=1, else pc+4)
```

### Typical Execution-Phase Latencies (Excluding Bus Wait)

| Instruction Class | States After `FetchResponse` | Execution Cycles | Notes |
|---|---|---:|---|
| `ECALL`, `EBREAK`, `Illegal` | `Execute` | 1 | Enters trap handler directly (`FetchRequest`). |
| `CSR*`, `MRET` | `Execute` | 1 | Commits CSR + `rd` (or restores `mstatus`/`pc`) in `Execute`. |
| `WFI` (when `(mie & mip) == 0`) | `Execute` → `Wait` | 1 + wait | No bus traffic in `Wait`; wakes on `(mie & mip) != 0`. |
| `ALU`, `FENCE`, `Branch`, `JAL`/`JALR` | `Execute` → `Compute` | 2 | Commits in `Compute`. |
| `MUL`, `MULH`, `MULHU`, `MULHSU`, `MULW` | `Execute` → `MduRequest` → `MduResponse` | 3 | Registered 64×64→128 multiply (1 cycle in `MduResponse`). |
| `DIV*`/`REM*` (divisor == 0) | `Execute` → `MduRequest` → `MduResponse` | 3 | Fast-path zero-divisor result (1 cycle in `MduResponse`). |
| `DIV*`/`REM*` (divisor != 0) | `Execute` → `MduRequest` → `MduResponse` | 67 | 64 restoring cycles + 1 `Response` cycle in `ingrid_divider`. |
| `Load` / `Store` | `Execute` → `Compute` → `DataRequest` → `DataResponse` | 5 + bus | `Execute` (1) + `Compute` (1) + 3-cycle data phase on a latency-0 slave or local misalignment (`bus` = extra `waitrequest`/`WaitRead` cycles); out-of-range traps in `DataRequest` in 3 cycles. |

---

## 3. Avalon-MM Single-Master Protocol and Signaling

A single 64-bit, byte-addressed Avalon-MM master (`avm_*`) serves both instruction fetches and data accesses through `ingrid_spade_memory` (`src/memory_unit.spade`). Its signal bundle `AvalonMasterMM<DWIDTH, AWIDTH>` and helpers live in the shared `src/avalon_mm.spade` module alongside the reversed `AvalonSlaveMM` view used by UART and CLINT.

- **One command at a time, `waitrequestAllowance = 0`:** a command transfers on the rising clock edge where its command signal is asserted, `avm_waitrequest` is low, and reset is deasserted (shared reset-gated acceptance predicates). While `avm_waitrequest` is high, the adapter holds `avm_address`, `avm_read`/`avm_write`, `avm_writedata`, and `avm_byteenable` stable.
- **Word-aligned address + byte-lane steering:** `avm_address` is always `address & 0xFFFF_FFF8` (8-byte aligned). The low three address bits `address[2:0]` shift `avm_byteenable` and `avm_writedata` to the target little-endian lanes (4-byte instruction fetches enable `0x0F` when `pc[2] == 0` and `0xF0` when `pc[2] == 1`).
- **Variable read latency (0 or more cycles):** reads accept `avm_readdatavalid` either on the same rising edge as command acceptance (latency-0 slaves such as `ingrid_uart` and `ingrid_clint`) or on any later edge (`WaitRead`, such as `onchip_memory2_0` and `ingrid_mailbox` through the QSys clock crossing).
- **Arbitration and response tagging:** `ingrid_spade_memory` merges `data_req` and `fetch_req` into one `pending` slot (`data_req` wins if both assert simultaneously) and remembers whether the in-flight transaction is a fetch or data access. In the sequential core, fetch and data states are mutually exclusive.
- **No Avalon `response` (bus-error) port:** the core's Avalon-MM master does **not** expose an `avm_response` error input. Unmapped interconnect addresses or slave timeouts cannot be detected by the core; only address-range checks (`addr >> 32 != 0`) and natural-alignment checks generate memory access/misaligned faults.

```mermaid
sequenceDiagram
    participant Core as CoreState FSM
    participant Adapter as ingrid_spade_memory
    participant Bus as Avalon-MM Interconnect / Slave

    Note over Core,Bus: 1. Instruction Fetch (latency >= 1 with waitrequest stall)
    Core->>Adapter: FetchRequest(addr=pc) [FetchRequest -> FetchResponse]
    Adapter->>Bus: avm_read=1, avm_address=(pc & ~7), avm_byteenable=0x0F/0xF0
    Bus-->>Adapter: avm_waitrequest=1 (stall; adapter holds command)
    Bus-->>Adapter: avm_waitrequest=0 (command accepted -> WaitRead)
    Adapter->>Bus: avm_read=0
    Bus-->>Adapter: avm_readdatavalid=1, avm_readdata=word64 (-> Respond)
    Adapter-->>Core: FetchResponse(instr32, fault=0) [FetchResponse -> Execute]

    Note over Core,Bus: 2. Data Load from Latency-0 Core Peripheral (e.g., CLINT / UART)
    Core->>Adapter: DataRequest(addr, LD) [DataRequest -> DataResponse]
    Adapter->>Bus: avm_read=1, avm_address=(addr & ~7), avm_byteenable=0xFF
    Bus-->>Adapter: avm_waitrequest=0, avm_readdatavalid=1, avm_readdata=val (same edge!)
    Adapter-->>Core: DataResponse(data=val, fault=0) [DataResponse -> FetchRequest]

    Note over Core,Bus: 3. Data Store (no bus write response; local ack on acceptance)
    Core->>Adapter: DataRequest(addr, SW, data) [DataRequest -> DataResponse]
    Adapter->>Bus: avm_write=1, avm_address=(addr & ~7), avm_byteenable=mask<<off, avm_writedata=data<<shift
    Bus-->>Adapter: avm_waitrequest=0 (write committed -> Respond locally)
    Adapter-->>Core: DataResponse(data=0, fault=0) [DataResponse -> FetchRequest]
```

---

## 4. Dual-Perspective Memory Map and Interrupt Routing

All base addresses, spans, and register offsets are declared once in `build.py` (`PlatformMapConfig`) and rendered by `pybuild.mapgen` into SystemVerilog packages, C/Zig/Rust headers, linker scripts, and JSON.

### Core Byte Address Space (`ingrid_spade_core.avm`, 32-bit physical)

| Core Address Range | Size | Target Component | Clock | Purpose |
|---|---:|---|---|---|
| `0x0000_0000`–`0x0000_3FFF` | 16 KiB | `onchip_memory2_0.s2` | 50 MHz (CDC) | **BOOT region** — Quartus-initialized bootloader (`.text`/`.rodata`/`.data`/`.bss`, stack grows down from `0x04000`). |
| `0x0000_4000`–`0x0000_403F` | 64 B | `onchip_memory2_0.s2` | 50 MHz (CDC) | **HANDOFF record** — bootloader→HPS metadata (`MAGIC = "INGRIDHO"`, `SEQ`, `STATE`, `REASON`, `ENTRY_PC`, `IMG_BASE`, `IMG_LEN`, `MAILBOX_BASE`). |
| `0x0000_4040`–`0x0000_407F` | 64 B | `onchip_memory2_0.s2` | 50 MHz (CDC) | **RESULT area** — payload evidence convention (`MAGIC = "INGRIDOK"`, `COUNTER`). |
| `0x0000_4080`–`0x0000_7FFF` | ~16 KiB | `onchip_memory2_0.s2` | 50 MHz (CDC) | **RESERVED** remainder of the 16 KiB reserved BRAM window (`0x04000`–`0x07FFF`). |
| `0x0000_8000`–`0x0001_FFFF` | 96 KiB | `onchip_memory2_0.s2` | 50 MHz (CDC) | **PAYLOAD region** — HPS stages executable soft-core binaries here. |
| `0x0002_0000`–`0x0002_00FF` | 256 B | `ingrid_mailbox.s0` | 50 MHz (CDC) | **Doorbell Mailbox** (64-bit, 32 words: `ID`, `CAPS`, shadow staging regs, `IRQ_STATUS`, `ACK`, `CORE_STATUS`, `DOORBELL_COUNT`, `HPS_NOTIFY`). |
| `0x0002_0100`–`0x0002_01FF` | 256 B | `ingrid_uart.s0` | `core_pll` (native) | **Fabric UART** (`DATA`, `STATUS`, `IRQ_ENABLE`, `IRQ_PENDING`, `IRQ_CLEAR`; lane 0, 8N1 115200 nominal via generated baud divisor). |
| `0x0002_0200`–`0x0002_02FF` | 256 B | `ingrid_clint.s0` | `core_pll` (native) | **CLINT** (`0x00 MSIP`, `0x08 MTIME`, `0x10 MTIMECMP`; `core_clock_hz` tick). |

### HPS Lightweight Bridge Map (`hps_0.h2f_lw_axi_master`, base `0xFF20_0000`)

| LW Offset | HPS Physical Base | Target Component | Width | Notes |
|---:|---:|---|---|---|
| `0x0000_1000` | `0xFF20_1000` | `sysid_qsys.control_slave` | 32-bit | GHRD System ID |
| `0x0000_2000` | `0xFF20_2000` | `jtag_uart.avalon_jtag_slave` | 32-bit | GHRD JTAG UART (`f2h_irq0[2]`) |
| `0x0000_3000` | `0xFF20_3000` | `led_pio.s1` | 32-bit | GHRD LEDs |
| `0x0000_4000` | `0xFF20_4000` | `dipsw_pio.s1` | 32-bit | GHRD DIP switches (`f2h_irq0[0]`) |
| `0x0000_5000` | `0xFF20_5000` | `button_pio.s1` | 32-bit | GHRD pushbuttons (`f2h_irq0[1]`) |
| `0x0000_6000` | `0xFF20_6000` | `ILC.avalon_slave` | 32-bit | GHRD Interrupt Latency Counter |
| `0x0000_7000` | `0xFF20_7000` | `ingrid_bringup.s0` | 32-bit | 64 B bring-up & repeatable warm-restart block (`CONTROL`, `STATUS`, `HALT_*`, `RESTART_CTRL`, `RESTART_STATUS`, `RESTART_TIMEOUT`, `RESTART_EPOCH`) |
| `0x0000_8000` | `0xFF20_8000` | `ingrid_mailbox.s1` | 32-bit | HPS view of mailbox (256 B registers in a 4 KiB UIO page `ingrid-mbox`; `irq_hps` on `f2h_irq0[3]`, GIC SPI 43 / ID 75) |
| `0x0002_0000` | `0xFF22_0000` | `onchip_memory2_0.s1` | 32→64-bit | 128 KiB shared BRAM (`0xFF22_0000`–`0xFF23_FFFF`, UIO device `ghrd-bram`) |

### Interrupt Routing Summary

| Core Input | QSys Source(s) | CDC | `mip` / `mie` Bit | `mcause` | Priority |
|---|---|---|---|---|---:|
| `irq_external` | `ingrid_spade_core_wrapper` OR-reduces `irq_external[1:0]`: bit `0` = `mailbox_irq_crosser.sender` (`ingrid_mailbox.irq`), bit `1` = `ingrid_uart.irq_sender` | Bit 0: `altera_irq_clock_crosser` (`clk_0`→`core_pll`). Bit 1: native `core_pll` | Bit 11 (`MEIP`/`MEIE`) | `0x8000_0000_0000_000B` (11) | **1 (highest)** |
| `irq_software` | `ingrid_clint.irq_software` (`MSIP[0] && !rst`) | Native `core_pll` conduit | Bit 3 (`MSIP`/`MSIE`) | `0x8000_0000_0000_0003` (3) | **2** |
| `irq_timer` | `ingrid_clint.irq_timer` (`(MTIME >= MTIMECMP) && !rst`) | Native `core_pll` conduit | Bit 7 (`MTIP`/`MTIE`) | `0x8000_0000_0000_0007` (7) | **3 (lowest)** |

---

## 5. Step-by-Step Walkthroughs

### A. Executing a Normal Instruction (`ADD` / `LD` / `MUL`)

1. **`FetchRequest`:** If no enabled interrupt is pending and `pc` is 4-byte aligned and inside `[0, 0xFFFF_FFFF]`, the core hands `FetchRequest { address: trunc(pc) }` to `ingrid_spade_memory` and transitions to `FetchResponse`.
2. **`FetchResponse`:** The memory adapter issues `avm_read` on the containing 8-byte word, waits for `avm_readdatavalid`, extracts the low (`pc[2] == 0`) or high (`pc[2] == 1`) 32-bit half, and delivers it. The core latches `instruction` and enters `Execute`.
3. **`Execute`:** `DecodedInstruction::decode(instruction)` decodes the opcodes, `regfile` asynchronously returns `rs1`/`rs2`, and `prepared` captures the operand mux outputs (`a`, `b`), `write_data` (`rs2`), `rd`, and control flags.
   - For **`ADD`**: transitions to `Compute`, where `ingrid_alu` adds `prepared.a + prepared.b`, checks `(pc + 4) >> 32 == 0`, writes `rd`, advances `pc <= pc + 4`, and returns to `FetchRequest`.
   - For **`LD`**: transitions to `Compute` (verifying `pc + 4` in range) → `DataRequest` (verifying `alu.result >> 32 == 0`, issuing `DataRequest`) → `DataResponse` (waiting for `load_value`, writing `rd`, advancing `pc <= pc + 4`) → `FetchRequest`.
   - For **`MUL`**: skips `Compute` and enters `MduRequest` (verifying `pc + 4` in range, asserting `mul_request_valid`) → `MduResponse` (consuming `multiplier.response_result` one cycle later, writing `rd`, advancing `pc <= pc + 4`) → `FetchRequest`.

### B. Accessing Shared RAM and MMIO Peripherals

- **Shared RAM (`0x0000_0000`–`0x0001_FFFF`):** Both `onchip_memory2_0.s2` (core) and `onchip_memory2_0.s1` (HPS) access the same M10K cells. Because there are no caches and no `FENCE.I`, instructions fetched by the core read BRAM directly. HPS software writes payloads, reads them back to ensure bus commitment, stages mailbox metadata, and rings the doorbell.
- **MMIO Peripherals (`0x0002_0000`–`0x0002_02FF`):** All three core peripherals sit on 8-byte-aligned register offsets inside 256-byte windows. `ingrid_uart` and `ingrid_clint` respond in 0 cycles (`readdatavalid` on the acceptance edge) in the `core_pll` domain, while `ingrid_mailbox.s0` crosses to 50 MHz `clk_0` with 1-cycle slave latency and `avm_waitrequest` handshaking.

### C. Taking a Trap or Interrupt and Returning via `MRET`

- **Synchronous trap** (e.g., illegal instruction in `Execute`, misaligned branch target in `Compute`, out-of-range load in `DataRequest`, misaligned store in `DataResponse`): the core suppresses all architectural register writes, stores, and sequential PC updates. On the trap edge, `ingrid_machine_csr` updates `mepc <= pc & ~3`, `mcause <= cause`, `mtval <= tval`, `mstatus.MPIE <= mstatus.MIE`, `mstatus.MIE <= 0`, sets `pc <= trap_target` (`mtvec & ~3`), and returns to `FetchRequest`.
- **Asynchronous interrupt:** sampled **only** at the `FetchRequest` boundary (or when waking from `Wait`). When `mstatus.MIE == 1` and `(mie & mip) != 0`, no fetch command is issued; the highest-priority pending interrupt (`MEI > MSI > MTI`) triggers trap entry with `mepc <= boundary_pc`, `mcause <= 0x8000_0000_0000_0000 | code`, `mtval <= 0`, and `pc <= trap_target` (`base + 4*code` in vectored mode, or `base` in direct mode).
- **`MRET`:** resolves in `Execute`, checks that `mepc` is aligned and in the 32-bit physical space, restores `mstatus.MIE <= mstatus.MPIE`, sets `mstatus.MPIE <= 1`, redirects `pc <= mepc`, and enters `FetchRequest`.

### D. Sleeping and Waking on `WFI`

1. In `Execute`, `WFI` (`0x10500073`) checks that `pc + 4` fits in the 32-bit physical space (otherwise trapping with cause 1, `mtval = pc + 4`), holds `pc` unchanged, writes nothing, and transitions to `CoreState::Wait`.
2. In `Wait`, the core emits **zero Avalon commands** and evaluates `(csr.mie & csr.mip) != 0` every clock, **independent of `mstatus.MIE`**.
3. When a locally enabled interrupt becomes pending:
   - If `mstatus.MIE == 1`: `wait_wake_trap` fires on that edge with `mepc <= pc + 4` (because `WFI` has completed), `mcause <= interrupt_cause`, `mtval <= 0`, `pc <= trap_target`, and state → `FetchRequest`.
   - If `mstatus.MIE == 0`: no trap is taken; `pc <= pc + 4`, state → `FetchRequest`, and the interrupt remains pending until software enables `MIE`.

---

## 6. Component Reference and Related Documentation

### Core Component Reference Pages

| Page | Source Files Covered | Summary |
|---|---|---|
| [Control Unit and Top-Level FSM](./control-and-fsm.md) | `src/main.spade`, `src/common.spade` | Port list, 9-state FSM, `PreparedExec`, precise retirement, reset, `WFI`, legacy ports |
| [Decoder and Register File](./decode-and-regfile.md) | `src/decode.spade`, `src/regfile.spade` | RV64IM/Zicsr/MRET/WFI ISA matrix, immediates, illegal detection, triple-read regfile |
| [ALU and RV64M Multiply/Divide](./alu-and-rv64m.md) | `src/alu.spade`, `src/multiplier.spade`, `src/divider.spade` | Registered ALU boundary, 1-cycle multiplier, 64-step restoring divider, corner cases |
| [Machine CSRs, Exceptions, and Interrupts](./csr-and-traps.md) | `src/csr.spade`, `src/main.spade` | 8 machine CSRs, WARL masks, Zicsr rules, exception causes/priority, `MRET`, timing |
| [Avalon-MM Memory Unit](./avalon-memory-unit.md) | `src/avalon_mm.spade`, `src/memory_unit.spade` | Shared bundle subset/helpers, single-master arbitration, byte-enable/lane steering, load extension, fault split |
| [Platform Wrapper, CDC, and Peripherals](./platform-wrapper-and-bus.md) | `platform/ghrd/ip/ingrid_*`, `soc_system.qsys`, `build.py` | QSys wrapper, clock/reset domains, shared BRAM, bringup/mailbox/UART/CLINT |

### Normative Feature and Subsystem Specs

- [M-Mode Trap and Interrupt MVP Contract](../subsystems/spade-core/m-mode-traps.md)
- [RV64M Multiply and Divide Extension](../subsystems/spade-core/rv64m-extension.md)
- [Spade Workspace and Simulation Path](../subsystems/spade-core/workspace-and-sim.md)
- [HPS-Controlled Boot and Mailbox Handoff](../features/hps-boot-handoff.md)
- [Fabric Avalon-MM UART and DE10-Nano Wiring](../features/fabric-uart.md)
- [Core-Local Interruptor (CLINT)](../features/clint.md)
