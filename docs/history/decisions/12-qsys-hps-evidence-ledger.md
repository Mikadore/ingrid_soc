# Qsys/HPS revision one: evidence ledger and GUI work plan

This is the historical inspection ledger. The reviewed GHRD baseline is now
available through `platform-generate`; see [the baseline build guide](../../subsystems/platform-designer/ghrd-baseline.md).
References below to the old blocked `platform-generate` target and missing
RAM adapter describe the state at the time of this inspection. The later
Ingrid-specific platform revision remains blocked.

Status: **read-only inspection complete; `qsys-hps-revision-1` remains blocked.**
This note supersedes the *file-derived* rows of
[docs/10](../../subsystems/platform-designer/hps-platform-baseline.md) with values re-verified directly
from the external GHRD copies on 2026-12-20. Nothing has been edited,
saved, or generated in either external copy. No board programming or SD
write has been performed.

## 1. Evidence table

Legend: confidence H = read directly from file/tool output this session;
M = file evidence, not yet cross-checked in the GUI; L = claimed by an
older doc only.

| # | Item | Value | Source (exact) | Timestamp / revision | Conf. | Unresolved |
|---|------|-------|----------------|---------------------|-------|------------|
| 1 | GHRD original (preserved) | `/home/mikadore/Documents/ingrid/ghrd-ignore-partitions-test-2026-12-19/` | directory listing | dir mtime 2026-12-19 09:08 | H | — |
| 2 | GHRD working copy | `/home/mikadore/Documents/ingrid/ghrd-ignore-partitions-test-2026-12-19-ingrid-working-copy/` | directory listing; contains `.qsys_edit/` (GUI was opened 2026-12-20 01:00–01:46) | — | H | GUI session state unknown (dirty title seen in docs/10; `.qsys` still byte-identical) |
| 3 | Project identity | `PROJECT_REVISION = "DE10_NANO_SoC_GHRD"`, QPF `DATE = "17:14:54 March 04, 2015"`, `QUARTUS_VERSION = "14.1"` | `DE10_NANO_SoC_GHRD.qpf` | 2015-03-04 (QPF never regenerated) | H | QPF date is the original GHRD project file; QSF/Qsys are newer |
| 4 | Board variant / device | FAMILY "Cyclone V", `5CSEBA6U23I7` | QSF lines 5–6 | QSF mtime 2026-12-19 08:48 | H | — |
| 5 | Quartus release | `Version 25.1std.0 Build 1129 10/21/2025 SC Lite Edition` | `quartus_sh --version` on the installed tree **and** fitter log header | installed at `/var/home/mikadore/altera_lite/25.1std/quartus` | H | docs/10 called it "Standard"; the product string self-identifies as `25.1std.0 … Lite Edition`. Record the verbatim string; treat the edition word as an open labeling question |
| 6 | Top-level entity | `TOP_LEVEL_ENTITY = "DE10_NANO_SoC_GHRD"` | QSF line 7; Quartus Project Navigator Files-view screenshots supplied by the user on 2026-12-20 | — | H | **Source-list discrepancy stands**: the Files view shows the three QSF `VERILOG_FILE` entries (`ip/intr_capturer/intr_capturer.v`, `ip/edge_detect/altera_edge_detector.v`, `ip/debounce/debounce.v`) and the two QIPs (`ip/altsource_probe/hps_reset.qip`, `soc_system/synthesis/soc_system.qip`). The expanded HPS QIP shows `ip/altsource_probe/hps_reset.v`; the expanded SoC QIP shows generated `soc_system` HDL. `DE10_NANO_SoC_GHRD.v` does not appear in either screenshot. Why the original compile resolved the top-level entity is still unknown |
| 7 | HPS IP component identity | instance `hps_0`, kind **`altera_hps`**, version **25.1** | `soc_system.qsys` module header; confirmed in `soc_system.sopcinfo` (`<module name="hps_0" kind="altera_hps" version="25.1" path="hps_0">`) and the Platform Designer Details pane screenshot supplied by the user | `.qsys` 2026-12-19 08:11, 50,865 B, SHA-256 `fa6c6397…640c`, byte-identical in original and working copy; `.sopcinfo` 08:12; GUI 2026-12-20 | H | — |
| 8 | Saved-system components (all v25.1) | `clk_0` (clock_source), `hps_0` (altera_hps), `mm_bridge_0` (altera_avalon_mm_bridge), `sysid_qsys`, `jtag_uart`, `led_pio`, `dipsw_pio`, `button_pio` (altera_avalon_pio), `ILC` (interrupt_latency_counter), `fpga_only_master`, `hps_only_master`, `f2sdram_only_master` (altera_jtag_avalon_master) | `soc_system.qsys` | 08:11 | H | — |
| 9 | DDR geometry | `MEM_DQ_WIDTH=32`, `MEM_ROW_ADDR_WIDTH=15`, `MEM_COL_ADDR_WIDTH=10`, `MEM_BANKADDR_WIDTH=3`, `MEM_CS_WIDTH=1`, `MEM_CK_WIDTH=1` | `soc_system.qsys` hps_0 parameters | 08:11 | H | Physical part unknown: `MEM_DEVICE=MISSING_MODEL`, `MEM_VENDOR=Other` (docs/10, GUI-confirmed). Not to be inferred |
| 10 | DDR I/O standard | `SSTL-15 CLASS I` on all `HPS_DDR3_*` pins | QSF `set_instance_assignment … -tag __hps_sdram_p0` | 08:48 | H | Board-specific trace delays/skew: Altera defaults in use (docs/10) — not DE10-Nano-measured |
| 11 | Bridge enables/widths | `S2F_Width=2` (64-bit HPS-to-FPGA AXI), `LWH2F_Enable=true` (32-bit lightweight HPS-to-FPGA), `F2S_Width=2` (64-bit FPGA-to-HPS AXI), `F2SDRAM_Width=256` (one F2SDRAM0 port) | `soc_system.qsys` hps_0 parameters; Platform Designer FPGA Interfaces screenshot supplied by the user | 08:11; GUI 2026-12-20 | H | — |
| 12 | Current bridge connections | `hps_0.h2f_lw_axi_master → mm_bridge_0.s0`; `mm_bridge_0.m0 → sysid_qsys/jtag_uart/led_pio/dipsw_pio/button_pio/ILC`. **No connection from `hps_0.h2f_axi_master`.** `hps_only_master.master → hps_0.f2h_axi_slave`; `f2sdram_only_master.master → hps_0.f2h_sdram0_data` (JTAG debug paths) | `soc_system.qsys` connections; Platform Designer Address Map screenshot supplied by the user | 08:11; GUI 2026-12-20 | H | Full-H2F reach into fabric: currently **none** — any Ingrid fabric attach starts from `mm_bridge_0.m0` or a new connection from `h2f_axi_master` |
| 13 | Fabric bridge window | lw H2F: HPS-side `0xff200000` span `0x200000` (DTS bridge node `axi_h2f_lw`); full H2F `0xc0000000` span `0x20000000` (`axi_h2f`); Qsys-side `mm_bridge_0` `SYSINFO_ADDR_WIDTH=18` = **256 KiB**; the Address Map shows `mm_bridge_0.s0` at `0x0000_0000–0x0003_ffff` and `hps_0.f2h_axi_slave` at `0x0000_0000–0xffff_ffff` | `soc_system.dts` lines 93–98 (stale export); `soc_system.qsys` mm_bridge_0 params; Platform Designer Address Map screenshot supplied by the user | DTS 2026-12-19 **07:44 (stale, predates 08:11 qsys)**; qsys 08:11; GUI 2026-12-20 | M | The GUI confirms the local Qsys windows; HPS-side physical bridge bases/spans still rely on the stale DTS export |
| 14 | Decoded peripheral addresses | DTS absolute addresses: sysid `0xff201000` (8 B), jtag_uart `0xff202000` (8 B), led_pio `0xff203000` (16 B, width 7), dipsw_pio `0xff204000` (16 B), button_pio `0xff205000` (16 B), ILC `0xff230000` (0x100). Address Map local `mm_bridge_0.m0` ranges: sysid `0x0000_1000–0x0000_1007`; jtag_uart `0x0000_2000–0x0000_2007`; led_pio `0x0000_3000–0x0000_300f`; dipsw_pio `0x0000_4000–0x0000_400f`; button_pio `0x0000_5000–0x0000_500f`; ILC `0x0003_0000–0x0003_00ff` | `soc_system.dts` reg properties (stale); Platform Designer Address Map screenshot supplied by the user | DTS 2026-12-19 07:44 (stale); GUI 2026-12-20 | M | The DTS values are stale absolute addresses; the screenshot confirms the local Qsys ranges as displayed |
| 15 | Interrupts fabric→HPS | `F2SINTERRUPT_Enable=true`; on `f2h_irq0`: `dipsw_pio` irqNumber **0**, `button_pio` **1**, `jtag_uart` **2** (GIC 40/41/42 in stale DTS); `ILC.irq` taps all three senders; `f2h_irq1` is unconnected | `soc_system.qsys` interrupt connections (`irqNumber` params); System Contents and Interrupts screenshots supplied by the user | 08:11; GUI 2026-12-20 | H | The selected `f2h_irq1` row is an unconnected Interrupt Receiver. No future sender has been added to test a specific connection |
| 16 | Interrupts HPS→fabric | all `S2FINTERRUPT_*_Enable=false`, including `FPGAMANAGER`; every listed HPS-to-FPGA peripheral interrupt checkbox is unchecked in the supplied HPS Interrupts screenshot | `soc_system.qsys` hps_0 parameters; Platform Designer Interrupts screenshot supplied by the user | 08:11; GUI 2026-12-20 | H | — |
| 17 | HPS clock configuration | `EOSC1=25.0 MHz`, `EOSC2=25.0 MHz`; both FPGA-to-HPS PLL reference clocks disabled; HPS-to-FPGA user0/user1/user2 clocks disabled (GUI frequency selections: 100/100/160 MHz); “Use default MPU clock frequency” checked at 800 MHz; `S2FCLK_USER0CLK_Enable=false`, `S2FCLK_USER2CLK=4`, `S2FCLK_USER2CLK_Enable=false` | `soc_system.qsys` hps_0 parameters; Platform Designer HPS Clocks screenshots supplied by the user | 08:11; GUI 2026-12-20 | H | The `S2FCLK_USER2CLK=4` vs U-Boot `S2FUSER2CLK_CNT=5` mismatch noted in docs/10 remains unresolved |
| 18 | Reset routing | `F2SCLK_COLDRST/WARMRST/DBGRST_Enable=true` (FPGA→HPS reset requests enabled); `S2FCLK_COLDRST_Enable=false` (no dedicated HPS→FPGA cold-reset output); top-level: `hps_fpga_reset_n` net driven by `hps_0_h2f_reset_reset_n`, feeds `soc_system` reset and the JTAG reset pulse logic | `soc_system.qsys` params; `DE10_NANO_SoC_GHRD.v` lines 92, 193 | 08:11 / 07:44 | H | Reset behavior never tested on a board (docs/10) |
| 19 | Fabric clock | `clk_0` 50 MHz (`50000000` Hz) → `f2h_axi_clock`, `f2h_sdram0_clock`, `h2f_axi_clock`, `h2f_lw_axi_clock` and all fabric slaves; top-level `clk_clk = FPGA_CLK1_50` (PIN_V11, 3.3-V LVTTL) | `soc_system.qsys` connections; QSF lines 14/17; top-level line 113; Platform Designer `clk_0` Parameters screenshot supplied by the user | 2026-12-19 08:11 / 08:48; GUI 2026-12-20 | H | — |
| 20 | HPS handoff | `hps_isw_handoff/soc_system_hps_0/` written by fitter | file timestamps (emif.xml, hps.xml, sequencer_*) | 2026-12-19 09:08:46 | M | Pairing with source-built U-Boot SPL/QTS not verified (docs/10 items 2) |
| 21 | Compile evidence | Fitter **Successful** for 5CSEBA6U23I7, 2,791 ALMs (7%); critical warnings 169085 (72/172 pins no exact location) and 174073 (`HPS_DDR3_RZQ`); assembler 0 errors, warning 11713 (preloader update request) | `quartus-fit.log`, `quartus-asm.log` | 2026-12-19 09:08 | H | Report provenance points at the *original* path; working-copy compilability unproven (row 6) |
| 22 | Repo build path | `platform-generate` target exists and is **blocked** on decision `qsys-hps-revision-1`; planned command `qsys-script --script=hps_minimal.tcl --qsys-dir=build && qsys-generate build/hps_minimal --synthesis=verilog`; headless tools confirmed present at `…/25.1std/quartus/sopc_builder/bin/` (`qsys-script`, `qsys-generate`, `qsys-edit`) | `uv run ingrid graph soc`; installed tree listing | 2026-12-20 | H | `platform/hps_minimal.tcl` is a skeleton with a known-wrong placeholder component name (`altera_arria10_hps`); the real name from the GHRD is `altera_hps` (row 7) |

### Memory path analysis (ingrid_dpram → HPS)

Facts observed:

- `ingrid_dpram` (`src/rtl/ingrid/ingrid_dpram.sv`) is a raw dual-port RAM:
  `a_*`/`b_*` ports with `en/addr/wen/byte_en/wdata/rdata`, 1-cycle
  registered reads, byte lanes, no reset, no Avalon anything
  (docs/11 port contract).
- The only HPS→fabric path in the saved system is
  `hps_0.h2f_lw_axi_master → mm_bridge_0.s0`, a 32-bit Avalon-MM master
  (`mm_bridge_0.m0`, single-beat `MAX_BURST_SIZE=1`, no response signaling)
  in the `clk_0` 50 MHz domain.

What the RAM needs to be an Avalon slave:

- A **new SystemVerilog adapter** (planned, not implemented — docs/11
  "Future HPS wrapper contract"): Avalon-MM slave on one side, `b_*` port
  interface on the other. Single-beat transfers fit `MAX_BURST_SIZE=1`;
  the 1-cycle read latency maps naturally onto Avalon pipelined reads with
  `readdatavalid` (or waitrequest). Byte enables map directly to
  `byte_en`. It must be registered as a Platform Designer component so
  `mm_bridge_0.m0` can reach it and an address window is allocated inside
  the existing 256 KiB lw window (a 256-word × 8 B RAM is 2 KiB — trivially
  fits; the size is a design decision, not yet made).
- Both RAM ports must stay in one clock domain (docs/11). The lw bridge is
  clocked by `clk_0`, so an adapter in the `clk_0` domain needs **no CDC**
  provided the core-side port A also runs on `clk_0`.

Can conflicts occur between the core and HPS RAM ports? **Yes, by
construction**: port A (core) and port B (HPS adapter) are independent
interfaces. Platform Designer arbitrates multiple *Avalon masters* against
one *Avalon slave* — it can arbitrate, e.g., `mm_bridge_0.m0` and
`fpga_only_master` against the adapter's Avalon slave — but **it never sees
port A** and therefore cannot arbitrate the A/B same-word write collision,
which the dpram contract defines as undefined behavior.

Where conflict handling belongs, based on the observed interfaces:

- **In the fabric-side system wrapper that owns both RAM ports** (the
  wrapper that instantiates `ingrid_dpram`, drives port A from the core
  slot and port B from the Avalon adapter). This is exactly the docs/11
  integration policy: core reset suppresses core-side writes; HPS loads
  accepted only while the core is quiescent; core release waits for load
  completion; observable hold/idle indication.
- Not in Platform Designer, and not in the dpram itself (it has no reset
  and defines no arbitration).
- Consequence for the Qsys revision: the Platform Designer component must
  expose the wrapper's *Avalon + quiescence-control* face, not the raw
  RAM port B.

## 2. GUI guide (the work you own)

Ground rules for every session: work only in the **working copy**
(`…-ingrid-working-copy/`); the original directory stays untouched. Inspect
first; **do not save** (`File → Save` / Ctrl+S) or accept any upgrade prompt
until we have compared the observation against this ledger. After each step,
tell me the one observation requested; I will update the ledger row and give
you the next step.

### Step 1 — Project source list (completed)

Open `DE10_NANO_SoC_GHRD.qpf` from the working copy in Quartus. In Project
Navigator, switch to the **Files** view.

**Observed in the supplied screenshots:** with QIP children collapsed, the
visible top-level entries are, in order:

1. `DE10_NANO_SOC_GHRD.sdc`
2. `ip/intr_capturer/intr_capturer.v`
3. `ip/edge_detect/altera_edge_detector.v`
4. `ip/debounce/debounce.v`
5. `ip/altsource_probe/hps_reset.qip`
6. `soc_system/synthesis/soc_system.qip`

In the expanded view, `ip/altsource_probe/hps_reset.v` appears under the HPS
QIP, and generated `soc_system` HDL appears under the SoC QIP. Those are
nested QIP contents, not additional top-level QSF source assignments.
`DE10_NANO_SoC_GHRD.v` does not appear in either screenshot. This confirms
that it is absent from the Files view; it does not explain how a past compile
resolved the declared top-level entity.

### Step 2 — Open the system; capture migration state (completed)

Double-click `soc_system.qsys` to open Platform Designer. Watch for any
dialog (IP upgrade, migration, version mismatch) before the System Contents
view appears, and note the window title (does it show `*` = unsaved?).

**Observed in the supplied screenshot:** System Contents is loaded, with no
migration or version dialog visible at capture time. The title bar has no
`*` and reads:

`Platform Designer - soc_system.qsys (/var/home/mikadore/Documents/ingrid/ghrd-ignore-partitions-test-2026-12-19-ingrid-working-copy/soc_system.qsys)`

The message pane shows 0 errors, 1 warning, and 7 informational messages.
The warning reads “HPS model no longer supports simulation for HPS FPGA
Bridges.” The user confirmed that no upgrade, migration, or version dialog
appeared before this view loaded.

### Step 3 — System Contents: clock and HPS row (completed)

In System Contents: (a) click `clk_0` and read its clock frequency;
(b) click the `hps_0` row and read the component name/version shown in the
detail pane.

**Observed in the supplied screenshots:** `clk_0` is a Clock Source with
`Clock frequency = 50000000` Hz and `Clock frequency is known` checked. The
HPS Details pane shows “Arria V/Cyclone V Hard Processor System,” Name
`altera_hps`, Version `25.1`. These confirm rows 7 and 19 from the GUI side.

### Step 4 — Address map (completed)

With System Contents open, use the **Address Map** table (View → Address
Map, or the Address Map tab). It shows each Avalon master and the base/span
of every connected slave.

**Observed in the supplied screenshot:** the `mm_bridge_0.m0` rows show:

| Slave | Base | End | Inclusive span |
|---|---:|---:|---:|
| `ILC.avalon_slave` | `0x0003_0000` | `0x0003_00ff` | `0x100` |
| `button_pio.s1` | `0x0000_5000` | `0x0000_500f` | `0x10` |
| `dipsw_pio.s1` | `0x0000_4000` | `0x0000_400f` | `0x10` |
| `jtag_uart.avalon_jtag_slave` | `0x0000_2000` | `0x0000_2007` | `0x8` |
| `led_pio.s1` | `0x0000_3000` | `0x0000_300f` | `0x10` |
| `sysid_qsys.control_slave` | `0x0000_1000` | `0x0000_1007` | `0x8` |

The same map shows `mm_bridge_0.s0` under `hps_0.h2f_lw_axi_master` at
`0x0000_0000–0x0003_ffff` (inclusive span `0x40000`, 256 KiB),
`hps_0.f2h_axi_slave` under `hps_only_master.master` at
`0x0000_0000–0xffff_ffff` (4 GiB), and `hps_0.f2h_sdram0_data` under
`f2sdram_only_master.master` at `0x0000_0000–0xffff_ffff` (4 GiB).
`hps_0.h2f_axi_master` has no mapped target in the screenshot.

### Step 5 — F2H AXI slave span (completed from Step 4 screenshot)

Click the `hps_0.f2h_axi_slave` interface in System Contents and read its
address width/span from the detail pane (and the Address Map row from step
4 if present).

The Step 4 screenshot shows `hps_0.f2h_axi_slave` connected to
`hps_only_master.master` across `0x0000_0000–0xffff_ffff` (4 GiB).

### Step 6 — HPS interrupt settings (widths and source enables observed)

The FPGA Interfaces screenshot shows FPGA-to-HPS AXI **64-bit**,
HPS-to-FPGA AXI **64-bit**, lightweight HPS-to-FPGA **32-bit**, and
`f2h_sdram0` **256-bit**. In the Interrupts screenshot, **Enable FPGA-to-HPS
Interrupts** is checked; all listed HPS-to-FPGA peripheral interrupt source
checkboxes are unchecked. The System Contents screenshot lists both
`f2h_irq0` and `f2h_irq1` as Interrupt Receiver interfaces. The latest
screenshot selects `f2h_irq1`; its row is typed **Interrupt Receiver** and
has no connection shown. This confirms it is an exposed, vacant receiver
port. The saved Qsys connects DIP switch, button, and JTAG UART senders to
`f2h_irq0` at slots 0, 1, and 2, and has no sender connected to `f2h_irq1`.
No future sender was added, so a specific new connection has not been tested.

### Step 7 — Clocks page cross-check (completed)

The supplied **Input Clocks** screenshot shows EOSC1 and EOSC2 at 25.0 MHz
and both FPGA-to-HPS PLL reference checkboxes unchecked. The **Output
Clocks** screenshots show “Use default MPU clock frequency” checked, with a
default of 800 MHz. HPS-to-FPGA user0, user1, and user2 clock enables are
unchecked; their displayed frequency selections are 100, 100, and 160 MHz.
No clock settings were changed or saved.

### Step 8 — Close without saving (no prompt or asterisk)

Close the HPS editor, then close Platform Designer. If it prompts to save
changes, choose **No** (the title bar in docs/10 showed a dirty `*` with no
intentional edits; we want to know if that recurs).

**Observed:** the user closed the HPS editor and Platform Designer without a
save prompt and confirms the title bar had no `*` immediately before closing.
The earlier dirty marker noted in docs/10 did not recur in this session; its
original cause remains unknown.

Steps 9+ (after review): the smallest Qsys revision (section 3) — a new
component, one connection, one address allocation, one generation run. Only
after you have reviewed the diff of the saved `.qsys`.

## 3. Smallest reproducible revision (proposal — do not execute yet)

Once steps 1–8 are reviewed, the smallest change that makes the dpram
HPS-reachable, in the working copy:

1. **Fabric wrapper first, outside Platform Designer**: an
   `ingrid_dpram_hps_wrapper` in `src/rtl/ingrid/` that owns both ports of
   one `ingrid_dpram` — port A to the core slot, port B to a new
   Avalon-MM slave adapter, plus the quiescence/reset-suppression control
   of docs/11 (wrapper owns conflict policy; verified by cocotb before any
   Qsys work).
2. **One Qsys addition**: register the wrapper as a Platform Designer
   component; connect `mm_bridge_0.m0 → <wrapper>.avalon_slave`; let the
   address map allocate its window inside the 256 KiB lw span (or pin an
   offset we agree on). No IRQ, no new exports, no bridge changes in
   revision one.
3. **Reproducibility**: save the reviewed `soc_system.qsys` into the repo
   (`platform/`) as the source of truth, and let the existing
   `platform-generate` Ninja target run `qsys-script`/`qsys-generate` into
   `build/` (headless tools confirmed installed, ledger row 22). The
   skeleton `platform/hps_minimal.tcl` is replaced or retired only then.
4. **Verification without a board**: `uv run pytest`, `uv run ingrid test`,
   cocotb Avalon tests against the wrapper, and a Quartus compile of the
   working copy (synthesis + fitter report review). Still not a board boot.

## 4. Facts still needed before build/test

1. Why the declared top-level entity `DE10_NANO_SoC_GHRD` resolved in the
   reported compile despite `DE10_NANO_SoC_GHRD.v` being absent from the
   Project Navigator Files view and the explicit QSF source assignments.
2. The cause of the earlier dirty-title (`soc_system.qsys*`) from docs/10;
   it did not recur during this GUI session.
3. Physical DDR part on the DE10-Nano (board documentation; project says
   `MISSING_MODEL`) and whether Altera-default board settings are acceptable
   or DE10-Nano trace values are required.
4. Regenerated handoff vs the source-built image's U-Boot SPL/QTS values
   (docs/10 items 1–2) — after any generation.
5. Device-tree path: the image DTB has all bridge nodes disabled and no
   nodes for the candidate fabric peripherals; the Linux description for
   the RAM window (UIO or driver) is not designed yet.
6. dpram adapter decisions: data width (32 fits the lw bridge today), RAM
    size/window, and the M10K inference / read-during-write mode choice
    (docs/11: inference unverified on Quartus).
7. A later, explicitly authorized board session (SSH, not serial-console
    work): kernel/DTB, `/proc/cmdline`, UART0 console, DDR operation —
    none attempted yet.

`qsys-hps-revision-1` stays blocked until the outstanding Qsys/HPS evidence
above is resolved and the section-3 proposal is reviewed.
