# DE10-Nano HPS and Platform Designer baseline

> [!NOTE]
> **Historical candidate audit:** This document preserves the initial
> 2026-12-19 read-only GHRD candidate inspection ledger (when `onchip_memory2_0`
> was 128 KiB and `f2sdram_only_master` sat on `f2h_sdram0_data`). For the
> **current** saved Platform Designer system — shrunk 32 KiB `onchip_memory2_0`,
> direct 256-bit `ingrid_spade_core.avm_ddr` → `hps_0.f2h_sdram0_data`
> (replacing `f2sdram_only_master`), `ingrid_cache_ctrl` (`0x20300` / LW
> `0x9000`), UIO `ingrid-ddr`/`ingrid-cache`, and `&fpga_bridge3` — see
> [Reviewed GHRD Baseline](ghrd-baseline.md),
> [Memory & IRQ Map](../../architecture/memory-and-irq-map.md), and
> [DDR3 Main Memory & Unified L1 Cache](../../features/ddr3-and-l1-cache.md).

**Serial-console update:** the later bring-up diagnostic image restores the
HPS UART0 Linux console and serial login. Historical SSH-only statements
below describe the prior image, not the current diagnostic configuration.

Status: **HPS reference pairing is not approved; `qsys-hps-revision-1` remains
blocked.** This note records the supplied candidate and the current
source-built image. The image-side U-Boot and Linux board-DT source changes
in this branch use saved handoff evidence but have not been built or tested
on hardware. No Platform Designer component has been edited.

## Evidence set and limits

The reference project is
`/home/mikadore/Documents/ingrid/ghrd-ignore-partitions-test-2026-12-19/`.
An independent 100 MiB working copy was made at
`/home/mikadore/Documents/ingrid/ghrd-ignore-partitions-test-2026-12-19-ingrid-working-copy/`.
The original is preserved. The candidate project targets Cyclone V
`5CSEBA6U23I7`; its fitter and assembler logs identify Quartus Prime
Standard `25.1std.0 Build 1129`.

The saved `soc_system.qsys` is timestamped 08:11 on 2026-12-19 and its
`.sopcinfo` is timestamped 08:12. The checked-in-with-the-candidate
`soc_system.dts` and `.dtb` are timestamped 07:44, before that saved Qsys
file. Treat those device-tree exports as stale until Platform Designer
regenerates them from the saved system. The current fitter wrote
`hps_isw_handoff/soc_system_hps_0/` at 09:08. The fitter/assembler logs are
from 09:08.

The project has now been opened in Platform Designer from the working copy.
The initial System Contents view and the HPS SDRAM PHY Settings, Memory
Parameters, Memory Timing, Board Settings, Peripheral Pins, and HPS Clocks
pages have been inspected without intentional edits. Other HPS parameter
pages and board-level pin assignments still need GUI review. File-derived
values below remain the starting ledger for that review.

The initial GUI view showed 0 errors, 1 warning, and 7 informational
messages. The warning reads: “HPS model no longer supports simulation for
HPS FPGA Bridges.” The HPS row still exposes the bridge interfaces in the
design. This is a simulation-model limitation, not a message that the
bridges are disabled or that synthesis/fit failed; the prior Quartus fit
and assembly logs are separate compile evidence. It does mean we should not
expect the built-in HPS model to simulate transactions through those
bridges. Altera describes the Cyclone V HPS bridges as the hardware paths
between HPS and FPGA masters/slaves in its [bridge guide](https://docs.altera.com/r/docs/683360/18.0/an-796-cyclone-v-and-arria-v-soc-device-design-guidelines/hps-fpga-bridges?contentId=3Vep1SW6J~fb9uGulcW8WQ).

The GUI also shows both `f2h_irq0` and `f2h_irq1` as interrupt receiver
interfaces with IRQ indices 0–31. The saved Qsys connection data uses
`f2h_irq0` for the current PIO/JTAG UART interrupt connections and has no
connection from `f2h_irq1`; its availability for a future peripheral still
needs confirmation in the HPS interrupt settings. The remaining messages
are informational: the PIO inputs are not driven by a simulation testbench,
HPS PLL counter values are displayed, the JTAG UART clock should be at least
twice board JTAG TCK, and the System ID is not auto-assigned while its
timestamp updates at generation. No HDL generation was requested during
this inspection.

## HPS configuration observed in the candidate

### DDR and clocks

The HPS component parameters and generated EMIF handoff report:

- DDR type: DDR3, 32-bit DQ bus, 8 DQ bits per DQS group (four DQS groups),
  15 row-address bits, 10 column-address bits, and 3 bank-address bits.
- One DIMM, one rank per DIMM/device, one chip-select bit; 1.5 V DDR3;
  configured memory clock 400 MHz, CL 7, and write CL 7.
- `MEM_DEVICE=MISSING_MODEL` and `MEM_VENDOR=Other`: the exact memory part
  is **unknown from this project export** and must not be inferred.
- The saved Qsys system's `clk_0` is 50 MHz. It supplies the HPS bridge
  clocks and fabric peripherals. The HPS handoff lists OSC1 and OSC2 at
  25 MHz, the configured MPU target at 800 MHz, and 50 MHz for the H2F,
  lightweight H2F, F2H, and F2SDRAM0 bridge clocks.

The GUI's HPS Clocks → Input Clocks page shows EOSC1 and EOSC2 each at
25.0 MHz, matching the saved Qsys and generated HPS handoff. These are
configured external HPS clock inputs; their actual board frequencies have
not been measured. The FPGA-to-HPS PLL Reference Clocks section was
expanded and shows both “Enable FPGA-to-HPS SDRAM PLL reference clock” and
“Enable FPGA-to-HPS peripheral PLL reference clock” unchecked; both
frequency fields read 0.0 MHz. This matches the saved Qsys enable/frequency
parameters and the zero reference-frequency values in the generated HPS
handoff. These are optional FPGA-fabric-supplied reference inputs to HPS
PLLs, distinct from the FPGA-to-HPS SDRAM port clock interfaces such as
`f2h_sdram0_clock`. This does not disable the HPS DDR controller or mean
that the DDR clock is 0 MHz. The peripheral and SDRAM PLLs can use
FPGA-provided reference clocks; the fabric must provide a selected
reference before the HPS uses it
([peripheral PLL](https://docs.altera.com/r/docs/683126/21.2/cyclone-v-hard-processor-system-technical-reference-manual/peripheral-clock-group),
[SDRAM PLL](https://docs.altera.com/r/docs/683126/21.2/cyclone-v-hard-processor-system-technical-reference-manual/sdram-clock-group)).
Those sources are disabled in this baseline. The displayed 100.0 MHz values
under Peripheral FPGA Clocks match
the Qsys `FPGA_PERIPHERAL_INPUT_CLOCK_FREQ_*` settings. Intel describes
these as frequency entries for HPS peripherals routed to FPGA pins
([Cyclone V HPS TRM](https://docs.altera.com/r/docs/683126/21.2/cyclone-v-hard-processor-system-technical-reference-manual/peripheral-fpga-clocks?tocId=cUjFm5tnZ4O~2hB1IsvL_Q)).
They do not prove that corresponding FPGA clock sources are present or
active. In this candidate, the visible HPS peripheral selections use HPS
I/O Set 0 or are unused.

On HPS Clocks → Output Clocks, the GUI selects EOSC1 as the Peripheral PLL
reference, the Peripheral NAND SDMMC clock for SDMMC and NAND, Main QSPI
clock for QSPI, and Peripheral base clock for both L4 MP and L4 SP. “Use
default MPU clock frequency” is checked: MPU is 800 MHz, L3 MP 200 MHz,
L3 SP 100 MHz, Debug AT 25 MHz, Debug 12.5 MHz, Debug trace 25 MHz, L4 MP
and L4 SP 100 MHz, and the Configuration/HPS-to-FPGA user 0 clock field
shows 100 MHz. The main and peripheral PLLs derive clock groups for the HPS
processor, buses, peripherals, and FPGA-facing clocks ([main clock group](https://docs.altera.com/r/docs/683126/21.2/cyclone-v-hard-processor-system-technical-reference-manual/main-clock-group),
[peripheral clock group](https://docs.altera.com/r/docs/683126/21.2/cyclone-v-hard-processor-system-technical-reference-manual/peripheral-clock-group)).
These are configured HPS clock targets and sources, not measurements of
clocks currently running on the board. Whether the user 0 clock is enabled
and consumed in this design still needs confirmation. Any additional
output-clock rows below the captured viewport remain uninspected.

`hps_sdram_p0_summary.csv` reports positive setup and hold margins for its
listed DDR timing paths and corners. The GUI's Board Settings page shows
“Use Altera's default settings” selected for both setup/hold derating and
channel uncertainty. The page explains that these defaults represent
specific Altera boards and must be adjusted for the target board. Therefore
the reported margins are conditional on this default model and are not yet
DE10-Nano-specific board timing evidence. The exact DE10-Nano trace delays
and skew values remain unknown. This is also not proof that the preloader
initializes this DDR configuration or that the board trained and accessed
RAM successfully.

The GUI's SDRAM → PHY Settings page confirms DDR3, 400.0 MHz memory clock,
400.0 MHz achieved clock, 25.0 MHz PLL reference, and 1.5 V DDR3. “Use
specified frequency instead of calculated frequency” is unchecked, so the
400 MHz value is calculated. The I/O standard is shown as SSTL-15.

The GUI's Memory Parameters page confirms `Other` vendor, `Discrete Device`
format, 800 MHz device speed-grade selection, 32-bit total interface width,
four DQS groups, one chip-select/depth-expansion setting, one clock, row/column/bank
widths of 15/10/3, and DM and DQS# enabled. The 800 MHz value is the selected
device speed grade; it is not the configured 400 MHz memory clock. The exact
device remains unknown because no manufacturer/device model is selected.

The same page shows mirror addressing 0, burst length 4 or 8 on the fly,
sequential read bursts, DLL-off power-down, CAS and write-CAS latencies 7,
RZQ/6 output drive and nominal ODT, manual auto-self-refresh method, normal
self-refresh temperature, and dynamic ODT off.

The GUI's Memory Timing page agrees with the Qsys parameters: tIS 175 ps,
tIH 250 ps, tDS 50 ps, tDH 125 ps, tDQSQ 120 ps, tQH 0.38 cycles,
tDQSCK 400 ps, tQSS 0.25 cycles, tQSH 0.38 cycles, tDSH/tDSS 0.2 cycles,
tINIT 500 us, tMRD 4 cycles, tRAS 35 ns, tRCD/tRP 13.75 ns, tREFI 7.8 us,
tRFC 300 ns, tWR 15 ns, tWTR 4 cycles, tFAW 37.5 ns, tRRD 7.5 ns, and
tRTP 7.5 ns.

The GUI's Board Settings page has the Altera-default derating method
selected. It displays CK/CK# differential slew 2.0 V/ns, address/command
slew 1.0 V/ns, DQS/DQS# differential slew 2.0 V/ns, DQ slew 1.0 V/ns, and
derated tIS/tIH/tDS/tDH values of 0.325/0.350/0.200/0.225 ns. Channel
uncertainty is also set to Altera defaults; the displayed address/command
eye reductions, write/read DQ eye reductions, and delta-DQS arrival values
are all 0.0 ns. The displayed board-skew values are: maximum CK and DQS
delay to device 0.6 ns each; CK-to-DQS minimum/maximum delay difference
-0.01/0.01 ns; maximum skew within/between DQS groups 0.02/0.02 ns; average
DQ-to-DQS delay difference 0.0 ns; maximum address/command bus skew 0.02 ns;
and average address/command-to-CK delay difference 0.0 ns. These are the
current project settings, not verified DE10-Nano trace measurements. Do not
replace them until board-specific evidence is found.

### Enabled peripheral muxes

The HPS component selects these functions on HPS I/O Set 0:

| HPS function | Candidate setting | Handoff pad selection |
| --- | --- | --- |
| EMAC1 | RGMII | MIXED1IO0–13: TX clock/data, RX data/control/clock, MDIO and MDC |
| SDIO | 4-bit data | FLASHIO0=CMD, FLASHIO2/3/10/11=D0/D1/D2/D3, FLASHIO9=CLK |
| USB1 | SDR | EMACIO1–8=data[0:7], EMACIO10=CLK, EMACIO11=STP, EMACIO12=DIR, EMACIO13=NXT |
| SPI master 1 | Single slave select | GENERALIO15=CLK, 16=MOSI, 17=MISO, 18=SS0 |
| UART0 | No flow control | GENERALIO1=RX, GENERALIO2=TX |
| I2C0 | I2C | GENERALIO7=SDA, GENERALIO8=SCL |
| I2C1 | I2C | GENERALIO3=SDA, GENERALIO4=SCL |

The GUI's Peripheral Pins page confirms these Set 0 selections and shows
EMAC0, NAND, QSPI, USB0, SPI master 0, SPI slaves 0/1, UART1, I2C2/3, and
CAN0/1 unused. In the Peripherals Mux Table, UART0 RX/TX appear on
TRACE_D0/TRACE_D1, corresponding to HPS GPIO49/GPIO50; the source-built
board DTS uses the same UART0 pad labels. The other colored cells in that
matrix are alternate mux choices, not simultaneously active functions. The
view does not establish package-ball locations.

The candidate marks EMAC0, UART1, CAN0/1, I2C2/3, QSPI, SPI master 0,
SPI slaves 0/1, and USB0 unused (`N/A`/`Unused`). Handoff GPIO/LoanIO
selections also exist; their complete board-level use still needs to be
checked in the GUI and the top-level pin assignments. No package-ball
locations are inferred here.

### UART0 ownership and Linux console policy

The candidate HPS handoff enables UART0 RX/TX with no flow control, muxed to
GENERALIO1/2. The generated top-level wrapper exposes these as
`HPS_UART_RX` and `HPS_UART_TX`; the candidate QSF gives them 3.3-V LVTTL
I/O standards. These are HPS I/O signals, not an Avalon fabric UART.

The upstream board DT aliases `serial0` to UART0 and describes the Mini-USB
J4 FT232R connection. Before this branch, the image also set
`stdout-path = "serial0:115200n8"` and passed `console=ttyS0,115200`. The
Linux board-DT patch in this branch removes that console selection and marks
UART0 disabled in Linux. U-Boot's early serial output remains available; the
running Linux system uses SSH.

The candidate also has a *fabric* `jtag_uart`, separate from HPS UART0.
The current source-built kernel has `CONFIG_SERIAL_ALTERA_JTAGUART` unset,
so this image does not currently bind that candidate JTAG UART as a Linux
serial port. It can still be considered as a Quartus/JTAG debug endpoint;
that is a different output path from the Linux console.

## Bridges, resets, interrupts, and existing fabric peripherals

The HPS handoff marks the full H2F AXI master, lightweight H2F AXI master,
and F2H AXI slave as used. The Qsys system also routes the F2SDRAM0 data
interface to a JTAG Avalon master. The saved Qsys connections show:

- The HPS FPGA Interfaces page shows FPGA-to-HPS AXI width 64 bits,
  HPS-to-FPGA AXI width 64 bits, and lightweight HPS-to-FPGA AXI width
  32 bits. It lists one FPGA-to-HPS SDRAM port, `f2h_sdram0`, as bidirectional
  Avalon-MM, 256 bits wide. Qsys records `F2SDRAM_Width=256`; the handoff
  marks its command, read, and write paths used (`F2SDRAM_COMMAND_PORT_USED=0x1`,
  `F2SDRAM_READ_PORT_USED=0xF`, `F2SDRAM_WRITE_PORT_USED=0xF`).
- Of the General FPGA Interfaces shown, only System Trace Macrocell
  hardware events are enabled (`STM_Enable=true`); MPU standby/event,
  general-purpose, Debug APB, CTI, Trace Port, boot-from-FPGA, and HLGPI
  interfaces are unchecked or unavailable.
- The visible DMA peripheral request IDs 0–5 are set to `No`; request rows
  outside the captured viewport remain uninspected.
- HPS `h2f_lw_axi_master` → `mm_bridge_0.s0`, then the bridge's Avalon-MM
  master reaches the existing slaves below. This is the current HPS-to-
  fabric control path.
- The full H2F bridge has a window in the older generated device tree, but
  no connection from that master to these control peripherals appears in
  the saved Qsys connection list.
- `hps_only_master` (a JTAG Avalon master) connects to the HPS `f2h_axi_slave`;
  `f2sdram_only_master` connects to HPS `f2h_sdram0_data` (256-bit setting).
  These are present as debug/test access paths, not as the Ingrid core's
  memory interface.
- The System Contents view confirms `clk_0.clk_in` is exported as system
  clock `clk`, and `clk_0.clk_in_reset` is exported as system reset `reset`.
  The clock source produces `clk` and `clk_reset`; Qsys fans `clk_reset` to
  the fabric bridge, PIO, JTAG UART, System ID, interrupt monitor, and JTAG
  masters, as confirmed in the System Contents screenshots. The top-level
  connects `clk` to `FPGA_CLK1_50` and `reset_reset_n` to `hps_fpga_reset_n`;
  that same net is driven by the HPS `h2f_reset` output. On the HPS FPGA
  Interfaces page, the dedicated
  HPS-to-FPGA cold-reset output and HPS warm-reset handshake are unchecked;
  FPGA-to-HPS cold-, warm-, and debug-reset requests are checked. Qsys
  exports the active-low `hps_0_h2f_reset_reset_n` output and all three
  active-low `hps_0_f2h_*_reset_req_reset_n` inputs. The DE10 top-level
  connects the HPS reset output to `hps_fpga_reset_n`. Its JTAG source/probe
  reset controls generate cold, warm, and debug pulses on `fpga_clk_50`,
  then drive the request inputs with the inverted pulses. This documents
  the candidate wiring; reset behavior has not been tested on a board.
- The HPS `f2h_irq0` connection is used by the existing peripherals.
  Qsys assigns dipswitch PIO IRQ slot 0, button PIO slot 1, and JTAG UART
  slot 2; the `ILC` component is the interrupt-latency monitor. The older
  generated DTS translates those to GIC IDs 40, 41, and 42 respectively.
  Do not reuse or assign a new IRQ until the current HPS interrupt bus and
  connection are inspected in Platform Designer.

### HPS peripheral interrupt exports

The global “Enable FPGA-to-HPS Interrupts” option is checked, and saved Qsys
sets `F2SINTERRUPT_Enable=true`. This enables the FPGA interrupt receiver
interfaces `f2h_irq0` and `f2h_irq1` toward the HPS MPU ([Cyclone V HPS TRM](https://docs.altera.com/r/docs/683126/21.2/cyclone-v-hard-processor-system-technical-reference-manual/interrupts?tocId=n6vhD~_nbP4KYcBYHSzMWg)).
The existing peripheral IRQ connections are described above; this global
enable does not make unconnected IRQ slots available for reassignment.

The HPS-to-FPGA interrupt page inspected in the GUI shows the HPS peripheral
interrupt export checkboxes unchecked, including “Enable FPGA manager
interrupt.” The saved Qsys parameters agree: all `S2FINTERRUPT_*_Enable`
values are false.

These are **HPS-to-FPGA** event signals. In particular,
`Enable FPGA manager interrupt` exposes the HPS FPGA manager's interrupt to
logic in the FPGA fabric (`h2f_fpga_man_interrupt`). It is not the fabric-to-
HPS/Linux interrupt route. The opposite direction is the existing
`f2h_irq0`/`f2h_irq1` receiver interfaces.

The current source-built Linux image enables the SoCFPGA FPGA manager driver.
Its SoC device tree supplies the HPS manager's GIC interrupt (`<0 175 4>`),
and the driver obtains that platform IRQ and requests it directly. Exporting
the same event to FPGA logic is not needed for Linux to use the manager; it
would matter only if a fabric block needs to react to manager events as an
input. Keep it disabled in this baseline. Revisit only if that specific
fabric-side behavior is designed.

The Cyclone V HPS reference manual lists FPGA manager interrupt under the
HPS-to-FPGA interrupt interface and distinguishes it from the FPGA-to-HPS
`f2h_irq0`/`f2h_irq1` interfaces ([interrupt interface table](https://docs.altera.com/r/docs/683126/21.2/cyclone-v-hard-processor-system-technical-reference-manual/interrupts?tocId=n6vhD~_nbP4KYcBYHSzMWg)).
The manager's monitor block separately generates interrupts to the MPU/GIC
([FPGA Manager functional description](https://www.intel.com/programmable/technical-pdfs/683126.pdf#page=101)).

| Component | Purpose in this candidate | H2F lightweight offset |
| --- | --- | ---: |
| `sysid_qsys` | Readable system ID/revision check | `0x1000` |
| `jtag_uart` | Debug character I/O over FPGA JTAG | `0x2000` |
| `led_pio` | Memory-mapped FPGA LED output PIO | `0x3000` |
| `dipsw_pio` | Memory-mapped switch input PIO | `0x4000` |
| `button_pio` | Memory-mapped button input PIO | `0x5000` |
| `onchip_memory2_0` | Shared 128 KiB dual-port on-chip RAM (s1 only; see docs/14) | `0x20000` |
| `ILC` | Interrupt-latency counter/monitor | `0x6000` |

The RAM `s1` window is `0x20000`–`0x3ffff` (128 KiB, 64-bit words). Its
second port `s2` is connected to the idle Spade shell in the saved system,
not to `mm_bridge_0.m0`, so it has no lightweight-bridge offset (docs/14).

Other components: `hps_0` is the hard ARM/HPS, DDR, and HPS peripheral
subsystem; `mm_bridge_0` adapts its lightweight AXI-Lite control path to
Avalon-MM; `clk_0` supplies the 50-MHz fabric clock/reset; and the
`fpga_only_master`, `hps_only_master`, and `f2sdram_only_master` blocks are
JTAG-based debug masters. A future Ingrid Avalon-MM slave could eventually
attach behind `mm_bridge_0.m0`, after address allocation and the Linux
description/driver are designed. No Ingrid address or IRQ is allocated by
this baseline.

## Quartus report interpretation

- The fitter status is **Successful** for `5CSEBA6U23I7`; it reports 2,791
  ALMs (7%) and final timing models. That says Quartus produced a fitted
  result, not that the board boots this HPS setup.
- The fitter reports critical warning 169085: 72 of 172 pins have no exact
  location assignment. It also reports critical warning 174073 for
  `HPS_DDR3_RZQ`, plus incomplete I/O assignments. The I/O warning table
  includes HDMI, HPS DDR, Ethernet, SD, SPI, UART, USB, LED, and other
  signals missing drive strength/slew settings. These assignments must be
  reviewed before treating this as a board-ready compile.
- The QSF contains `set_global_assignment -name IGNORE_PARTITIONS ON`.
  Quartus documents this as ignoring design-partition assignments and
  compiling without regard to partition boundaries or netlists. The
  candidate QSF contains no other explicit partition assignment, so the
  practical effect in this project remains to be confirmed from the full
  project/report view. This setting does not itself mean HPS logic was
  omitted.
- The assembler succeeded with 0 errors and 2 warnings, and the report
  lists only `DE10_NANO_SoC_GHRD.sof` as generated. Warning 11713 says the
  HPS configuration changed and that preloader software must be updated
  from `hps_isw_handoff/soc_system_hps_0/`. Comparing `soc_system.BAK.qsys`
  with the saved Qsys shows one HPS parameter removed
  (`FPGA_PERIPHERAL_INPUT_CLOCK_FREQ_SDIO_CLK_IN`); the assembler message
  does not say whether that change is the cause or whether it is material.
  The original preloader and its matching configuration were not supplied,
  so the exact mismatch is **unknown**.

### Working-copy top-level source discrepancy

The working-copy directory contains `DE10_NANO_SoC_GHRD.v`, but it is not
shown in the Quartus Project Navigator Files view. The QSF sets
`TOP_LEVEL_ENTITY` to `DE10_NANO_SoC_GHRD`, but its source assignments list
only three other Verilog files and two QIP files; neither the QSF nor those
QIPs reference the board-level `.v` file. The visible
`soc_system/synthesis/soc_system.v` is a generated module named
`soc_system`, not the board-level top.

The copied fitter report says the flow succeeded, but its source diagnostics
refer to the original project directory
(`/var/home/mikadore/Documents/ingrid/ghrd-ignore-partitions-test-2026-12-19/DE10_NANO_SoC_GHRD.v`).
It therefore documents a successful original-path compile; it does not
confirm that the current working-copy project file list includes the
top-level source. Why that original compile resolved the top-level despite
the QSF text lacking a `VERILOG_FILE` assignment remains unknown. Resolve
the source-list and report-provenance discrepancy before treating the
working copy as independently compilable. Do not add a source assignment
or generate HDL until the discrepancy is reviewed.

`IGNORE_PARTITIONS` is documented in the [Quartus Standard design
compilation guide](https://docs.altera.com/r/docs/683283/18.1/design-compilation-user-guide-quartus-prime-standard-edition/enabling-or-disabling-design-partition-assignments-during-compilation).
Altera describes the handoff folder as the source for HPS peripheral,
pin-mux, IOCSR, and memory settings used by the preloader generator in its
[SoC FPGA hardware/software flow](https://docs.altera.com/r/docs/683187/20.1/altera-soc-fpga-embedded-development-suite-soc-eds-user-guide/hardware-software-development-flow).

## Relationship to the current source-built SD image

`build/image/image-info.txt` records a source-built image using U-Boot
`v2026.07` with `socfpga_de10_nano_defconfig`, Linux `v6.18.68` with
`socfpga_defconfig`, and the board DTB described above. This image build
uses U-Boot SPL settings and the upstream board device tree; it does not
consume this external candidate's HPS handoff. Its kernel configuration
enables the Cyclone V FPGA manager, SoC FPGA bridge, FPGA region, device-tree
overlays, configfs, and UIO generic IRQ support. The board DTS contains an
empty FPGA bus at `0xff200000`, intended for device nodes supplied when an
FPGA image is integrated.

The image provenance file records successful board login and first-boot
filesystem expansion for an earlier candidate, but says the rebuilt image's
DNS fix still needs hardware retesting. That history is not a boot test of
the current image with this candidate SOF.

Therefore, the assembler warning is directly relevant: a successful SOF
does not update the image's U-Boot SPL or kernel DTB. Compatibility requires
checking the handoff DDR/mux/clock/reset values against the SPL's actual
initialization, and the generated hardware map against the DTB or overlay
that Linux will use. The current image build's UART0 console intent is
known, but pairing this candidate HPS handoff with its SPL has not been
verified. The current image also does not include this candidate's `.sof`
as an FPGA programming file by default.

### Read-only comparison with the source-built image

The saved Qsys file, the 09:08 HPS handoff, the candidate's older generated
preloader BSP, and the source-built image's U-Boot QTS files were compared
without generating or changing project files:

- The saved Qsys parameters and current HPS handoff agree on the main PLL
  multiplier (`main_pll_m=63`, 1.6 GHz VCO). The image's U-Boot QTS also
  sets main PLL VCO numerator 63 and the 100-MHz user0 divider count 15.
  The older candidate `software/spl_bsp/generated/pll_config.h`, timestamped
  07:44 before the saved Qsys file, instead uses numerator 73 (1.85 GHz)
  and user0 count 18. This is concrete evidence that the checked-in
  candidate preloader output is stale relative to the saved Qsys and is
  consistent with the assembler's request to update the preloader. It does
  not prove which stale file triggered the assembler warning.
- The candidate's generated SDRAM preloader header and the source-built
  image's U-Boot QTS `sdram_config.h` agree on DDR3, 32-bit interface, x8
  devices, 15/10/3 row/column/bank geometry, one chip-select, CL/WL 7, and
  the controller timing values (including tRFC 120, tREFI 3120, tRCD/tRP
  6, tRAS 14, and tFAW 15 in controller cycles). The current HPS handoff's
  `emif.xml` reports matching 32-bit width, four DQS groups, geometry, and
  CL/WL values. This is a useful static match for the DDR initialization
  data; it does not identify the exact physical DDR part or prove training
  on the board.
- Comparing the named pin-mux fields in the current HPS handoff with the
  source-built image's U-Boot board QTS pinmux data, all pad-selection
  values match (115 comparable named pads; all other handoff entries are
  default 0). Four `*USEFPGA` flags differed: the current handoff has
  `UART1USEFPGA`, `I2C2USEFPGA`, `I2C3USEFPGA`, and `SPIM0USEFPGA` at 0;
  pristine U-Boot v2026.07 QTS has them at 1. The source patch in this
  branch now sets those four QTS values to 0. The rebuilt SPL is source
  alignment; artifact/hardware verification still needs the board session.
- The handoff and its generated preloader header both record the user2
  divider value as 4; source-built U-Boot QTS had 5. The source patch in
  this branch aligns U-Boot QTS to 4. The saved Qsys exports only
  `h2f_user0_clock`, so the user2 output is not consumed by this design.
- A full field-by-field PLL comparison (re-run for this branch) found one
  additional register difference: the handoff parks the peripheral-PLL
  user1 divider (`periph_pll_c5=511`, divide-by-512) while pristine U-Boot
  QTS programmed `CFG_HPS_PERPLLGRP_S2FUSER1CLK_CNT=19` (divide-by-20,
  50 MHz). The candidate's own generated preloader header writes 511,
  confirming that value as the handoff-derived one; the design exports no
  user1 clock, so neither value has a consumer. The patch aligns U-Boot QTS
  to 511. All mapped clock *frequency* targets (MPU 800, L4 MP/SP 100,
  EMAC1 250, SDMMC 200, user0 100, ...) agree between the handoff and the
  QTS after this alignment; the handoff's `*_internal` divider fields
  differ from the QTS CNT+ALTERAGRP encoding but describe the same
  frequencies.
- The pre-change image DTB aliases `serial0` to HPS UART0 and sets
  `stdout-path = "serial0:115200n8"`; its boot script passed
  `console=ttyS0,115200`. This matches the candidate's UART0 HPS I/O Set 0
  selection, but Linux does not need that route. This branch's Linux board-DT
  patch removes `stdout-path` and disables `uart0`, while the image boot script
  stops passing a Linux `console=` argument. U-Boot's own serial console is
  unchanged. The updated Linux DTB has not been built or inspected.
- The same image DTB has a generic FPGA region and FPGA manager node, but
  the H2F, lightweight H2F, F2H, and F2SDRAM bridge nodes were all
  `status = "disabled"`. A kernel source patch in this branch enables the
  lightweight H2F bridge driver confirmed in the saved GHRD and associates
  it with the base FPGA region, allowing the FPGA-region flow to manage the
  bridge during a later fabric load. The patch leaves initial bridge state
  to the platform/FPGA-region flow. The rebuilt DTB has not been inspected.
  There are still no nodes for this candidate's `sysid_qsys`, JTAG UART,
  LED PIO, switch/button PIO, or ILC. The image does not load an overlay or
  this candidate's `.sof` in its boot script. Linux therefore still has no
  per-device description for those candidate fabric peripherals. A future
  Linux-forwarded fabric mailbox needs a matching device description and
  software path; no Ingrid register address or IRQ is allocated here. The
  candidate `.dts` remains stale because it predates the saved Qsys; this
  branch uses only bridge facts confirmed by the saved `.sopcinfo` and HPS
  handoff.

This comparison narrows the source-built image's likely compatibility with
the candidate HPS setup. This branch aligns the source-built SPL's four
unused-route flags and both unmatched PLL divider registers (SDR-PLL user2
count 4 and peripheral-PLL user1 parked count 511), and enables the
confirmed lightweight bridge in the Linux board DT source. The rebuilt
U-Boot and kernel artifacts come from the pinned sources through the
generated Ninja graph; they have not been exercised on hardware. Missing
per-device DT nodes, absent final image/bitstream pairing, and unknown live
Linux state remain blockers.

## Compatibility evidence still required

Before claiming a bitstream/image pairing is compatible, gather all of the
following from the exact final revision:

1. Regenerate Platform Designer HDL, HPS handoff, `.sopcinfo`, and Linux
   device-tree inputs from the saved `.qsys`. Confirm they share one
   generation and check DDR timing/width, peripheral muxes, bridges,
   clocks, reset, and address/IRQ assignments.
2. Compare that handoff to the actual U-Boot SPL/QTS initialization used in
   `u-boot-with-spl.sfp`. If it differs, update the source-built SPL/HPS
   setup through the project's chosen workflow and rebuild the image.
3. Rebuild and inspect the kernel DTB to confirm the lightweight H2F bridge
   is enabled and tied to the FPGA region. Add per-device nodes only from
   the final Qsys address/IRQ data. The currently supplied candidate
   `.dts`/`.dtb` predates the saved Qsys.
4. Review Quartus pin, I/O standard, drive/slew, DDR, timing, and fitter
   reports; resolve or explicitly justify the current unplaced pins and
   HPS_DDR3_RZQ warning. Recompile the final source set with the intended
   partition policy.
5. On a later explicitly authorized board session, verify the running
   kernel/DTB, `/proc/cmdline`, DDR operation, and SSH access, then verify
   the FPGA manager/bridge state and mapped peripheral nodes. Linux serial
   output is not part of the demonstration. No runtime check has been made
   for this candidate.

### Linux access and fabric visibility

SSH is the Linux management and observation path. The Linux DT disables HPS
UART0 and the image passes no serial console argument; U-Boot's boot console
remains separate. The fabric debug JTAG UART is also separate and is not
required for the Linux path.

The saved GHRD confirms the lightweight H2F path used by the Linux board-DT
patch in this branch. A future mailbox/FIFO-style Avalon-MM slave can sit
behind that bridge, but its compatible string, address, IRQ, and software
path must come from the final Qsys/RTL contract. This change allocates no
Ingrid address or IRQ.

## First GUI inspection session

Open the **working copy** in Quartus Prime Standard 25.1:

1. Open `DE10_NANO_SoC_GHRD.qpf` from the copied directory.
2. In Project Navigator, open `soc_system.qsys` in Platform Designer.
3. For now, inspect only: note any migration/IP-upgrade prompts; scan the
   System Contents names; open `hps_0` and compare the DDR, peripheral pins,
   bridges, clocks, and reset settings with this ledger; return to System
   Contents and trace the lightweight H2F connections and IRQs.
4. Do not save an upgrade or change parameters yet. Record any differences
   and prompts first. The next revision remains blocked until those facts
   and the board/software contracts are checked.

No board programming or SD-card writes have been performed.

During the GUI inspection the Platform Designer title displayed
`soc_system.qsys*`. A read-only comparison confirmed the original and
working-copy `soc_system.qsys` files are still byte-identical (both 50,865
bytes, timestamped 2026-12-19 08:11, SHA-256
`fa6c63977af499238e3bb44c27f04dcf8477882b6c2db0eef49c56ae436c640c`). No
Qsys changes have been saved; the cause of the in-memory dirty marker is
unknown.
