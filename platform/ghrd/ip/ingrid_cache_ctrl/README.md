# ingrid_cache_ctrl

Platform Designer component: dual-clock DDR3 / cache control, maintenance, and
diagnostic register block bridging the RV64IM core (`core_pll`) and the HPS
lightweight bridge (`clk_0`) without introducing QSys clock crossers onto
`mm_bridge_0`.

Authoritative register offsets, `ID`, `CAPS`, bitfields, multi-bit fields, and
DDR window constants are declared once in `build.py` (`PlatformMapConfig`) and
rendered by `pybuild.mapgen` into `build/generated/ingrid_cache_ctrl_map_pkg.sv`
(see also `docs/features/ddr3-and-cache-seam.md` and the generated Platform Map
Reference).

## Files

| File | Role |
|---|---|
| `ingrid_cache_ctrl_hw.tcl` | QSys component metadata: `s0` core slave (64-bit SYMBOLS, 256 B, lat-0, `clk_core`), `s1` HPS slave (32-bit SYMBOLS, 256 B, lat-1, no `waitrequest`, `clk_hps`), `soft_reset` conduit (`clk_core`), and `maint` conduit to `ingrid_spade_core_wrapper`. |
| `ingrid_cache_ctrl.sv` | Dual-clock RTL implementation (internal 4-phase toggle CDC for `CMD` / `ERR_CLEAR` / overlap + 4-phase atomic 64-bit `STATUS` snapshot bridge). |
| `ingrid_cache_ctrl_map_pkg.sv` | **Generated** (`pybuild.mapgen` from `build.py`) into `build/generated/` and copied next to this component by the Ninja `QSYS_BASELINE` edge. Never edit a copy. |

## Bus Views and CDC

- **Core view (`s0`, `clk_core` / `reset_core`, core base `0x0002_0300`):**
  64-bit, byte-addressed (`SYMBOLS`), 256 B span, latency 0 (`s0_readdatavalid`
  combinational on `s0_read && !reset_core`, `s0_waitrequest = reset_core`),
  matching `ingrid_uart` and `ingrid_clint`.
- **HPS view (`s1`, `clk_hps` / `reset_hps`, LW offset `0x0000_9000` → HPS
  physical `0xFF20_9000`, 4 KiB UIO page `ingrid-cache`):** 32-bit, byte-addressed
  (`SYMBOLS`), 256 B span, latency 1, no `waitrequest`. Low 32-bit word at
  `offset`, high 32-bit word at `offset + 4`.
- **Internal CDC (`clk_hps` ↔ `clk_core`):**
  - `s1` writes to `CMD` (`0x10`) and `ERR_CLEAR` (`0x20`) cross via independent
    4-phase toggle handshakes (`hps_cmd_*`, `hps_clr_*`, plus `hps_ovl_*` for
    back-to-back HPS `CMD` overlap).
  - `STATUS[63:0]` (`0x18`) crosses back from `clk_core` → `clk_hps` via an
    atomic 4-phase 64-bit snapshot bridge (`st_req_c`/`st_ack_h`,
    `st_snapshot_c`) so HPS never sees torn 64-bit status reads or stale `DONE`
    bits after issuing a `CMD` (`s1` holds `STATUS.BUSY = 1` until the
    post-command snapshot lands).
- **Warm-restart `soft_reset` (`clk_core`):** synchronous active-high input
  driven by `ingrid_spade_core_wrapper.cache_ctrl_soft_rst`. Clears maintenance
  FSM state, sticky errors, and `MAINT_EPOCH`, while continuing to acknowledge
  any open HPS CDC toggles and keeping `s1` reads (`ID`, `CAPS`, `DDR_*`) live
  and non-stalling.
- **Maintenance watchdog (`MAINT_TIMEOUT_CYCLES`):** defaults to `4_000_000`
  `clk_core` cycles (0 disables). On timeout, sets sticky `ERR_TIMEOUT` while
  keeping the active maintenance request asserted until the wrapper's in-flight
  DDR bus transaction completes cleanly (preserving Avalon-MM stability).

## Register Summary

Authoritative offsets and values come from `ingrid_cache_ctrl_map_pkg`:

- `0x00 ID` (RO): `0x494E4752_43414348` (`"INGRCACH"`)
- `0x08 CAPS` (RO): version `1`, `HAS_CACHE_STORAGE = 0`, `UNIFIED_I_D = 1`,
  `HAS_DRAIN = 1`, `HAS_INVAL_ALL = 1`, `HAS_WRITEBACK = 0`, `LINE_LOG2 = 5`
  (32 B), `SIZE_KIB = 0`, `WAYS = 0`, `DDR_WINDOW_LOG2 = 26` (64 MiB) →
  `0x1A00_0000_050E_0001`
- `0x10 CMD` (WO, reads 0): `[0] DRAIN`, `[1] INVAL_ALL`, `[2] DRAIN_FORCE`
- `0x18 STATUS` (RO): `[0] BUSY`, `[1] DRAIN_DONE`, `[2] INVAL_DONE`,
  `[3] DDR_DIRTY`, `[4] ERR_OVERLAP`, `[5] ERR_TIMEOUT`, `[6] ERR_PROTOCOL`,
  `[7] ERR_UNMAPPED`, `[15:8] DIRTY_BANK_MASK`, `[63:32] MAINT_EPOCH`
- `0x20 ERR_CLEAR` (W1C): bits `[7:4]` matching `STATUS[7:4]` (hardware set
  wins over simultaneous W1C)
- `0x28 DDR_CORE_BASE` (RO): `0x0000_0000_8000_0000`
- `0x30 DDR_SPAN` (RO): `0x0000_0000_0400_0000`
- `0x38 DDR_HPS_PHYS_BASE` (RO): `0x0000_0000_3000_0000`
