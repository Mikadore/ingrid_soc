# 29 — Core-local interruptor (CLINT): `mtime`, `mtimecmp`, and `msip`

This document defines the hardware/software contract for the core-domain
Avalon-MM CLINT peripheral (`src/clint.spade`), its Platform Designer
integration (`platform/ghrd/ip/ingrid_clint/`), and the Zig firmware helpers
(`sw/zig/clint.zig`).

## 1. Address map and registers

### Hardware RTL Block Diagram (`src/clint.spade`)

```mermaid
flowchart LR
    subgraph AVM["Avalon-MM Slave (64-bit, 256 B, core_pll)"]
        BUS["AvalonSlaveMM (64b data, 32b addr)\nregister_grid_word(s_address)\ns_waitrequest = rst (0 wait states)\n0-cycle s_readdatavalid"]
        MERGE["merge_bytes(old, writedata, byteenable)\npartial-lane 64-bit byte merge"]
    end

    subgraph REGS["CLINT Registers (core_pll, soft_reset clears)"]
        MSIP["0x00 MSIP (msip_reg: bool)\nreset 0, lane-0 bit 0 R/W"]
        MTIME["0x08 MTIME (mtime_reg[63:0])\nreset 0, +1 per core_pll tick\n(SW write beats +1 on write edge)"]
        MCMP["0x10 MTIMECMP (mtimecmp_reg[63:0])\nreset 0xFFFF_FFFF_FFFF_FFFF"]
    end

    subgraph OUTS["Direct core_pll Conduits (No CDC)"]
        SWIRQ["irq_software = msip_reg && !rst\n-> ingrid_spade_core -> mip.MSIP (cause 3)"]
        CMP["Unsigned 64-bit Comparator\n(mtime_reg >= mtimecmp_reg) && !rst"]
        TMRIRQ["irq_timer\n-> ingrid_spade_core -> mip.MTIP (cause 7)"]
        TIMECOND["mtime_value[63:0] conduit\n-> ingrid_machine_csr time CSR (0xC01)\n& Sstc stimecmp (0x14D) comparator"]
    end

    BUS -->|"0x00 lane 0"| MSIP
    BUS --> MERGE
    MERGE -->|"0x08 any lane"| MTIME
    MERGE -->|"0x10 any lane"| MCMP
    MSIP -->|"read mux"| BUS
    MTIME -->|"read mux"| BUS
    MCMP -->|"read mux"| BUS

    MSIP --> SWIRQ
    MTIME --> CMP
    MCMP --> CMP
    CMP --> TMRIRQ
    MTIME --> TIMECOND
```

The CLINT lives in the `core_pll.outclk0` core clock domain (80 MHz default,
configured via `PlatformMapConfig.core_clock_hz` in `build.py`; reset by
`core_reset_controller.reset_out`) as a core-only Avalon-MM slave on
`ingrid_spade_core.avm`. Its authoritative address and register definitions
live in `build.py`'s `PlatformMapConfig`:

- Base address: `0x00020200` (next free 256-byte 8-byte-aligned window after
  `ingrid_mailbox` at `0x20000..0x20100` and `ingrid_uart` at
  `0x20100..0x20200`).
- Span: `0x100` (256 bytes, 64-bit data, 8 byte lanes, read latency 0).
- Tick frequency: `PlatformMapConfig.clint_tick_hz` (derived from
  `core_clock_hz`; `80_000_000` Hz default, 1 tick = 12.5 ns raw core clock).

| Offset | Register | Access | Reset | Description |
|---|---|---|---|---|
| `0x00` | `MSIP` | R/W | `0` | Bit 0 (`PENDING`) drives `irq_software` (`mip.MSIP`, cause `0x8000000000000003`). Bits `63:1` read `0` and ignore writes; writes with lane 0 disabled are ignored. |
| `0x08` | `MTIME` | R/W | `0` | 64-bit free-running counter incrementing `+1` per core clock. Byte-enabled writes update the addressed lanes and take priority over `+1` on the write edge (on a partial-lane write, unwritten lanes hold their previous value for that cycle rather than incrementing). |
| `0x10` | `MTIMECMP` | R/W | `0xFFFFFFFFFFFFFFFF` | 64-bit unsigned compare threshold. Byte-enabled writes update the addressed lanes. Reset value ensures `irq_timer` stays deasserted out of reset. |

Reserved offsets (`0x18..0xF8`) read `0`, ignore writes, and complete
normally without stalling.

The CLINT register decode rounds byte addresses to the containing 8-byte
register-grid word with the shared `register_grid_word` helper in
`src/avalon_mm.spade`; that is the UART/CLINT register-grid convention, not a
universal Avalon-MM address requirement. The Spade implementation also uses the
shared `AvalonSlaveMM` reversed bundle locally while preserving the flat
exported `s_*` ports, and `read_accepted`/`write_accepted` reset-gated
`waitrequestAllowance = 0` predicates for its reset-only stalls. Timer update
priority, byte-enabled writes, register decode, interrupt levels, and the local
`merge_bytes` helper remain local to CLINT.

### Interrupt levels and core wiring

- `irq_software = msip && !rst` → `ingrid_spade_core.irq_software` →
  `mip.MSIP` (bit 3), gated by `mie.MSIE` (bit 3) and `mstatus.MIE` (cause 3).
- `irq_timer = (mtime >= mtimecmp) && !rst` (unsigned 64-bit compare) →
  `ingrid_spade_core.irq_timer` → `mip.MTIP` (bit 7), gated by `mie.MTIE`
  (bit 7) and `mstatus.MIE` (cause 7).
- **`mtime_value` conduit (`Zicntr` `time` CSR & `Sstc` `stimecmp`):** `ingrid_clint`
  exports its live 64-bit `MTIME` value (`core_pll` domain, `clint_tick_hz = 80 MHz`
  default) over a dedicated QSys conduit directly into
  `ingrid_spade_core_wrapper` → `ingrid_spade_core` → `ingrid_machine_csr` to
  drive both:
  1. the read-only `Zicntr` `time` CSR (`0xC01`, gated by `mcounteren[1]` in
     S-mode and `mcounteren[1] && scounteren[1]` in U-mode), and
  2. ratified **`Sstc` v1.0** (`stimecmp` `0x14D`, reset `0xFFFF_FFFF_FFFF_FFFF`,
     SRW): when `menvcfg.STCE == 1` (`menvcfg[63]`), `ingrid_machine_csr`
     registers `sstc_stip_r <= (mtime_value >= next_stimecmp)` (unsigned 64-bit,
     1-cycle registered for zero 80 MHz critical-path impact) and drives
     `mip.STIP` / `sip.STIP` (bit 5) directly as read-only hardware state,
     allowing S-mode (when `menvcfg.STCE == 1 && mcounteren.TM == 1`) to arm
     and clear delegated Supervisor Timer Interrupts (`cause 5`) via `csrw
     stimecmp` without trapping through M-mode `MTI`. When `menvcfg.STCE == 0`,
     `mip.STIP` reverts cleanly to the separate legacy software-writable
     `stip_r` latch.
- **OpenSBI v1.6, Linux 6.12 & Legacy M-Monitor timer paths:**
  - **OpenSBI v1.6 (`platform/generic` + `fdt_timer_ingrid`):** on cold boot,
    OpenSBI probes `stimecmp` (`0x14D`) and parses `sstc` from `ingrid.dtb`,
    enables `mcounteren = ~0` and `menvcfg.STCE = 1`, disarms CLINT `MTIMECMP`
    to `0xFFFF_FFFF_FFFF_FFFF` under M-only PMP protection, and routes SBI
    `TIME` ecalls (`sbi_timer_event_start`) directly to `csrw stimecmp` (so
    existing SBI `TIME` clients such as `kernel/src/main_opensbi.zig` work
    transparently with zero firmware changes). Linux 6.12's `CONFIG_RISCV_TIMER`
    (`drivers/clocksource/timer-riscv.c`) auto-detects `sstc` from DTB and
    writes `stimecmp` directly from S-mode, eliminating M-mode SBI timer traps.
  - **Legacy S-mode M-monitor (`BOOT_FLAG_SMODE = 1`):** leaves `menvcfg.STCE = 0`
    and keeps CLINT MMIO (`0x20200..0x202FF`) PMP-protected M-only; S-mode reads
    `time` via `Zicntr` (`rdtime`) or `SBI_FID_GET_TIME` and schedules timers
    via `SBI_FID_SET_TIMER` (M-monitor handles `MTI` by masking `MTIE` and
    injecting `mip.STIP` via legacy `stip_r`).
- Both interrupt lines and `mtime_value` originate in the `core_pll` core clock
  domain, so they wire directly into `ingrid_spade_core_wrapper` without a CDC
  synchronizer.
- Interrupt priority inside the core remains `external (11) > software (3) >
  timer (7)` (`docs/18-m-mode-trap-mvp.md`). Both `irq_software` and
  `irq_timer` wake `WFI` when locally enabled in `mie`.
- No HPS bridge slave, HPS IRQ (`f2h_irq0`), or FPGA pin is added;
  `qsys-hps-revision-1` remains unchanged.

## 2. Generated views and firmware helpers

`pybuild.mapgen` renders CLINT constants into all declarative platform views:

- `build/generated/ingrid_platform.h` (`INGRID_CLINT_*`)
- `build/generated/ingrid_platform.ld` (`INGRID_CLINT_BASE`, `INGRID_CLINT_CORE_SPAN`)
- `build/generated/ingrid_platform.rs` (`CLINT_*`)
- `build/generated/ingrid_platform.zig` (`platform.clint.*`)
- `build/generated/ingrid_clint_map_pkg.sv` (`package ingrid_clint_map_pkg`)
- `build/generated/ingrid_platform.json` (`"clint": { ... }`)

Soft-core Zig firmware accesses the CLINT through `sw/zig/clint.zig`
(exported as `firmware.clint`: `readMsip`, `writeMsip`,
`raiseSoftwareInterrupt`, `clearSoftwareInterrupt`, `readMtime`, `writeMtime`,
`readMtimecmp`, `writeMtimecmp`, `scheduleAfter`, `disarmTimer`) and the
machine interrupt CSR helpers in `sw/zig/arch.zig` (`enableMieMsie`,
`disableMieMsie`, `enableMieMtie`, `disableMieMtie`, `readMip`,
`machine_software_cause`, `machine_timer_cause`).

## 3. Verification

- Standalone CLINT Cocotb bench (`sim/test/test_spade_clint.py`, DUT
  `ingrid_clint`): reset defaults, free-running `MTIME`, `MTIME`/`MTIMECMP`
  full and partial byte-enabled writes, unsigned 64-bit comparison across bit
  63, `MSIP` bit-0 masking and lane-0 gating, reserved offsets, and reset
  while IRQs are active.
- Vertical-slice integration Cocotb bench (`sim/test/test_ingrid_clint_irq.py`,
  DUT `ingrid_boot_slice_sim`): boots a real RV64 payload through the
  bootloader and verifies `MTIME` progression, `WFI` wake on `MTIMECMP`
  (cause 7), `WFI` wake on `MSIP` (cause 3), handler clear/disarm dropping
  `mip`, and simultaneous `MSIP + MTIP` priority (`cause 3` before `cause 7`).
- `Sstc` v1.0 supervisor timer integration (`sim/test/test_spade_csr.py`
  `17/17`, `sim/test/test_ingrid_spade_interrupts.py` `13/13`,
  `sim/test/test_ingrid_spade_sstc.py` `6/6`, plus live OpenSBI v1.6 → Sv39
  Zig kernel Verilator `hps-sim`
  `e2e_opensbi_triple_stage_boot_plic_ipc_and_warm_reboot`): verifies
  `menvcfg.STCE` / `mcounteren.TM` gating, `stimecmp` (`0x14D`) vs.
  `stimecmph` (`0x15D` illegal on RV64), 1-cycle registered `sstc_stip_r`
  comparator driven from CLINT `MTIME`, direct S-mode `STI` (`scause = 5`)
  delivery and `WFI` wake, zero phantom re-interrupt after `stimecmp` disarm,
  and legacy `STCE = 0` `mip.STIP` compatibility.
- Host tests (`tests/test_platform_map.py`, `tests/test_clint_integration.py`,
  `tests/test_uart_integration.py`, `tests/test_opensbi_dtb.py`): validate
  non-overlap, rendered map views, QSys connections, wrapper/TCL metadata,
  canonical `sstc` DTB advertising, and Ninja staging.
- Note: standalone `src/timer.spade` (`ingrid_spade_timer` / `test_spade_timer`)
  remains intact alongside `src/clint.spade`. Hardware DE10-Nano JTAG
  re-bring-up of `Sstc` on live silicon remains an explicit operator step.
