# 13 — HPS/DDR source and evidence audit (Workstream B)

This is a historical audit. PR #18 subsequently captured the source-checkout
edits as tracked patches, and PR #22 added the shared Avalon RAM adapter. The
reviewed GHRD baseline build is described in [docs/14](../../subsystems/platform-designer/ghrd-baseline.md).

Status: **read-only audit.** No file outside this repository was modified; the
external GHRD copies under `/home/mikadore/Documents/ingrid/` were only read
(`ls`, `grep`, `diff`, `stat`, `sed`). No Quartus command that writes output
was run; no hardware, SD card, SSH or boot action was performed.

This note verifies the claims of [docs/12](12-qsys-hps-evidence-ledger.md)
(PR #16 ledger) and [docs/10](../../subsystems/platform-designer/hps-platform-baseline.md) against the
source files themselves, resolves what can be resolved, and marks what still
needs the owner (GUI/board) or the HPS TRM.

## 0. Files read this session

**External GHRD copies (read-only), both directories identical for the audited
files (verified with `diff -q`: QSF, top-level `.v`, and all four `quartus-*.log`
are byte-identical between original and `…-ingrid-working-copy`):**

- `DE10_NANO_SoC_GHRD.qsf`, `DE10_NANO_SoC_GHRD.v`
- `ip/altsource_probe/hps_reset.qip`, `soc_system/synthesis/soc_system.qip`
- `quartus-map.log`, `quartus-map-ignore-partitions.log`, `quartus-fit.log`,
  `quartus-asm.log`
- `soc_system.qsys`, `soc_system.sopcinfo` (mm_bridge_0 / hps_0 / clk_0 sections)
- `hps_isw_handoff/soc_system_hps_0/{hps.xml}` (grep)
- Directory listings of both GHRD copies and of `ip/`

**Main checkout `/var/data/code/ingrid_soc_reborn` (read-only):**

- `build.py` (LinuxFlowConfig, ImageConfig, SourceCheckout pins)
- `image/kernel-fragment.config`, `image/uboot-fragment.config`,
  `image/uboot-fix-dead-socfpga-guard.patch`
- `build/image/{boot.cmd,image-info.txt,bootfiles/socfpga_cyclone5_de10nano.dtb}`
  (DTB decompiled with `dtc -I dtb -O dts`)
- Pinned Linux tree `build/src/linux` (tag v6.18.68): board DTS and its
  `git diff`, `drivers/uio/uio_pdrv_genirq.c`, `socfpga.dtsi` bridge nodes
- Pinned U-Boot tree `build/src/u-boot` (tag v2026.07): `board/terasic/de10-nano/qts/{pll_config.h,pinmux_config.h,sdram_config.h}` and
  their `git diff`; QTS `sdram_config.h` of all 14 upstream Cyclone V boards;
  `drivers/ddr/altera/sdram_gen5.c` (DEVWIDTH write path)

**Evidence-dir docs:** `12-qsys-hps-evidence-ledger.md`, `10-platform-designer-baseline.md`;
**repo docs:** `05-hps-linux-notes.md`, `03-manual-actions.md`, `04-repo-guide.md`,
`08-next-stage-sprint.md`, `11-dpram.md`.

**Not accessible / not found:**

- The Project-Navigator Files-view screenshots referenced by ledger row 6
  (owner-supplied; only described textually).
- The exact DDR3 **manufacturer part number** from the board schematic PDF
  (text search of the schematic surfaced the DDR3 interface sheet but not the
  chip designators/OPNs).
- No `build/` directory exists in this audit worktree; all repo-tree checks
  were done read-only in the main checkout.
- The HPS TRM register description of `SDR_CTRLGRP_DRAMDEVWIDTH` was not
  retrievable through web search (see §2c); the SDRAM-PLL clock-role statement
  in §6a is therefore marked TRM-verify.

## 1. Evidence table

Legend: H = read directly this session; M = file evidence cross-checked; L = older doc claim only.

| # | Item | Value | Source | Conf. |
|---|------|-------|--------|-------|
| 1 | Top entity | `TOP_LEVEL_ENTITY = "DE10_NANO_SoC_GHRD"` (QSF line 7); `module DE10_NANO_SoC_GHRD` exists at `DE10_NANO_SoC_GHRD.v` line 6 (268 lines) | QSF, `.v` | H |
| 2 | QSF source list | exactly 3 `VERILOG_FILE` (lines 473–475: `intr_capturer.v`, `altera_edge_detector.v`, `debounce.v`) + 2 `QIP_FILE` (476–477: `hps_reset.qip`, `soc_system.qip`); **no entry for `DE10_NANO_SoC_GHRD.v`** | QSF | H |
| 3 | Files-view consistency | The Files view shows exactly the QSF entries (ledger row 6): the view is *consistent* with the QSF; `DE10_NANO_SoC_GHRD.v` is genuinely not a registered project file | ledger row 6 + QSF | M |
| 4 | Why the compile resolved the top | `quartus-map-ignore-partitions.log:276`: **Warning (12125): "Using design file DE10_NANO_SoC_GHRD.v, which is not specified as a design file for the current project, but contains definitions for 1 design units and 1 entities in project"**; line 277 locates entity `DE10_NANO_SoC_GHRD` at the original path. Quartus synthesis auto-analyzes an unregistered file in the project directory when it defines an entity the design needs | map log | H |
| 5 | Missing file in the list | `quartus-map-ignore-partitions.log:22` + both copies: **Warning (12019): "Can't analyze file -- file ip/intr_capturer/intr_capturer.v is missing"** — the directory has no `ip/intr_capturer/`; the QSF entry is dangling in **both** copies | map log, `ls ip/` | H |
| 6 | Log provenance — successful chain | `quartus-map-ignore-partitions.log` (map OK 08:49–08:53), `quartus-fit.log` (fitter OK, started 09:06:49), `quartus-asm.log` (assembler OK 09:08:36–47) all self-report paths under `/var/home/mikadore/Documents/ingrid/ghrd-ignore-partitions-test-2026-12-19/` (the **original**; `/home` and `/var/home` are aliases to the same inodes, verified by identical directory inode numbers) | logs, `findmnt`/inode check | H |
| 7 | Log provenance — foreign log | `quartus-map.log` (started 08:22) is a **terminated run** ("Terminating backend processes… Exiting…") of a *different* project: all its paths point to `/home/mikadore/Documents/ingrid/ghrd-partition-diagnostic/`; it is byte-identical to `ghrd-partition-diagnostic/quartus-map.log`. It was carried into both GHRD copies by the copy and documents no successful GHRD compile | map log, diff | H |
| 8 | Working-copy compilability | Unproven: all logs predate the working copy and reference the original path; the working copy has never been compiled (`output_files/` copy state identical to original) | mtimes | M |
| 9 | mm_bridge_0 params | `.qsys` module: `ADDRESS_UNITS=SYMBOLS`, `ADDRESS_WIDTH=10`, `DATA_WIDTH=32`, `MAX_BURST_SIZE=1`, `MAX_PENDING_RESPONSES=4`, `PIPELINE_COMMAND/RESPONSE=1`, `SYMBOL_WIDTH=8`, `SYSINFO_ADDR_WIDTH=18`, `USE_AUTO_ADDRESS_WIDTH=1`, `USE_RESPONSE=0` (soc_system.qsys lines 975–990); read/write buffer depth 64 | `.qsys` | H |
| 10 | mm_bridge_0 sopcinfo | module `mm_bridge_0` (sopcinfo ~line 81014): `DATA_WIDTH=32`, `SYSINFO_ADDR_WIDTH=18`, derived `AUTO_ADDRESS_WIDTH=18`; master interface `m0` `addressUnits = SYMBOLS` (sopcinfo line 81659). **Contradiction with ledger: none.** | `.sopcinfo` | H |
| 11 | Bridge window | `hps_0.h2f_lw_axi_master → mm_bridge_0.s0` span 262144 B = 256 KiB (sopcinfo `<baseAddress>0</baseAddress><span>262144</span>`); bridge clocks `clkFreq 50000000` | `.sopcinfo` | H |
| 12 | HPS bridge widths | `S2F_Width=2` (64-bit H2F), `F2S_Width=2` (64-bit F2H), `LWH2F_Enable=true`, `F2SDRAM_Width=256` (soc_system.qsys lines 503–505, 569, 764) — matches ledger rows 11/12 | `.qsys` | H |
| 13 | Fabric clock | `clk_0` clock_source 50000000 Hz; HPS bridge-clock params `F2H_AXI_CLOCK_FREQ=50000000`, `F2H_SDRAM0_CLOCK_FREQ=50000000` (qsys lines 488–489); ledger row 19 confirmed | `.qsys` | H |
| 14 | DDR project values | `MEM_DQ_WIDTH=32`, `MEM_ROW_ADDR_WIDTH=15`, `MEM_COL_ADDR_WIDTH=10`, `MEM_BANKADDR_WIDTH=3`, `MEM_CK_WIDTH=1`, 1 DIMM/rank/device, 1 CS, `MEM_CLK_FREQ=400.0`, **`MEM_DEVICE=MISSING_MODEL` (qsys line 586), `MEM_VENDOR=Other` (line 623)** | `.qsys` | H |
| 15 | Board-documented DDR | DE10-Nano user manual §3.7.4: "1GB of DDR3 SDRAM comprising of two x16 bit DDR3 devices on HPS side … target speed is 400 MHz"; Terasic/Mouser product brief: "Memory Device: 1GB (2x256Mx16) DDR3 SDRAM on HPS"; RocketBoards DE10-Nano page: "1GB DDR3 SDRAM (32-bit data bus)" — see §2 for URLs | web | H |
| 16 | U-Boot QTS DDR geometry | `sdram_config.h` (de10-nano): `DRAMADDRW_ROWBITS 15`, `COLBITS 10`, `BANKBITS 3`, `CSBITS 1`, `DRAMIFWIDTH_IFWIDTH 32`, `DRAMDEVWIDTH_DEVWIDTH 8` | QTS file | H |
| 17 | DEVWIDTH pattern | All 14 upstream Cyclone V board QTS files in the pinned tree write `DRAMDEVWIDTH_DEVWIDTH 8`, including boards whose manuals document x16 devices (e.g. de0-nano-soc, de10-nano) — see §2c contradiction | QTS greps | H |
| 18 | Qsys device-width enum | `soc_system.sopcinfo`: `ENUM_MEM_IF_DQ_PER_CHIP = MEM_IF_DQ_PER_CHIP_8`, `MEM_IF_DQS_WIDTH 4` — the saved project's internal model behaves as 8-DQ slices; see §2c | `.sopcinfo` | H |
| 19 | Built-DTB bridges (ledger correction) | The **built image DTB** `build/image/bootfiles/socfpga_cyclone5_de10nano.dtb` has `fpga_bridge@ff400000` (altr,socfpga-lwhps2fpga-bridge) **`status = "okay"`**; only ff500000/ff600000/ffc25080 are disabled. Ledger row 13 / docs/10 "all bridge nodes disabled" is **outdated** for the current build | `dtc` decompile | H |
| 20 | Board-DTS local edits | `build/src/linux/.../socfpga_cyclone5_de10nano.dts` is locally modified vs upstream v6.18.68: removed `chosen { stdout-path }`, **disabled `uart0`**, added `&fpga_bridge0 { status = "okay" }` and bound it into `/soc/base_fpga_region`. These edits are **uncommitted** in the source checkout and not covered by any repo patch file | `git diff` | H |
| 21 | Built DTB reflects edits | Decompiled built DTB: no `chosen` node, `serial@ffc02000` (UART0) `status = "disabled"`, empty `bus@ff200000` simple-bus present, `memory@0` = 1 GiB | `dtc` decompile | H |
| 22 | Kernel UIO support | `image/kernel-fragment.config`: `CONFIG_UIO=y`, `CONFIG_UIO_PDRV_GENIRQ=y` (plus FPGA-manager/overlay stack from socfpga_defconfig). Pinned driver `drivers/uio/uio_pdrv_genirq.c` uses `platform_get_irq_optional()` — a UIO node **without** `interrupts` is valid | files | H |
| 23 | U-Boot QTS patched to match handoff | Upstream v2026.07 `pll_config.h`: `S2FUSER2CLK_CNT 5`, `S2FUSER1CLK_CNT 19`; `pinmux_config.h`: UART1/I2C2/I2C3/SPIM0 `USEFPGA 1`. The checkout was locally patched 2026-12-20 04:51 to `4`, `511`, and all `0` — now **matching** the GHRD handoff (`sdram_pll_c5=4`, all `USEFPGA 0` in `hps.xml` lines 224–242). `u-boot-with-spl.sfp` (built 06:27) postdates the patch; docs/10's flagged mismatches describe **upstream-vs-handoff**, already resolved locally | `git diff` in u-boot tree | H |
| 24 | Console neutrality | Built DTB: no `chosen`, UART0 disabled; `boot.cmd` still passes `console=ttyS0,115200` (harmless: no UART0 node → no ttyS0). Linux does not depend on the serial console | boot.cmd, DTB | H |
| 25 | HPS clock inputs | Qsys/handoff EOSC1/EOSC2 = 25 MHz. Board docs: DE10-Nano manual §3.5 Table 3-5 lists `HPS_CLK1_25` (PIN_E20) and `HPS_CLK2_25` (PIN_D20) as 25 MHz clock inputs; schematic clock-generator sheet: "Factory Default Configuration: 50MHz x2 25MHz x3 24MHz x2" with `HPS_CLK1_25`/`HPS_CLK2_25` signals. **Matches the 25 MHz Qsys setting** | web + `.qsys` | M |
| 26 | Image build order | QTS patch 04:51 → U-Boot build 06:27 → DTB build 06:32 (2026-12-20): the current image artifacts postdate both local source patches | mtimes | H |

## 2. Physical DDR part on the DE10-Nano

**Sources consulted (URLs):**

- Terasic DE10-Nano User Manual (Mouser mirror,
  <https://www.mouser.com/datasheet/3/996/1/DE10_Nano_User_manual.pdf>),
  §3.7.4 "DDR3 Memory": "1GB of DDR3 SDRAM comprising of **two x16 bit DDR3
  devices** on HPS side … target speed is 400 MHz."
- Terasic/Mouser product brief
  (<https://www.mouser.com/new/terasic-technologies/terasic-de10-nano-kit>): "Memory Device: **1GB (2x256Mx16) DDR3 SDRAM** on HPS".
- RocketBoards DE10-Nano page
  (<https://www.rocketboards.org/foswiki/Documentation/DE10NanoDevelopmentBoard>): "1GB DDR3 SDRAM (32-bit data bus)" — no part number.

**(a) Documented board part.** Two x16 (256M×16) DDR3 devices = 32-bit bus,
8 Gbit total = 1 GiB, targeted at 400 MHz (800 MT/s). 256M×16 is the Micron
**MT41K256M16**-class organization, but **no source I could reach states the
exact manufacturer/OPN**; the schematic text search did not surface the DDR3
chip designators. Exact part number: **unverified**.

**(b) Saved Qsys value.** `MEM_DEVICE=MISSING_MODEL`, `MEM_VENDOR=Other`
(qsys lines 586/623) — the project carries no vendor preset, so Qsys applies
Altera-default board/skew/timing settings (docs/10: Board Settings page shows
Altera defaults; DE10-Nano trace delays unknown).

**(c) What the U-Boot QTS geometry implies.** `rowbits 15 × colbits 10 ×
banks 3 × ifwidth 32` = 2³⁵ bits = **8 Gbit = 1 GiB** — consistent with (a).
`DRAMDEVWIDTH_DEVWIDTH 8`.

**Contradiction to record (not to fix):** board docs say **two x16** devices,
while the project's internal enum (`MEM_IF_DQ_PER_CHIP_8`, #18) and the QTS
controller register value `DEVWIDTH 8` (#17) read as x8. Every upstream
Cyclone V QTS file — including boards documented with x16 devices — writes 8,
so this is very likely either an encoding of `SDR_CTRLGRP_DRAMDEVWIDTH` that
the TRM must define, or a Qsys-internal slice convention, **not** a real
x8 board configuration. It is also consistent across the two independently
generated files (Terasic's GHRD handoff and upstream's QTS), and the stock
board runs with it. **Nothing should be changed in Qsys/QTS on this basis**;
the owner should (only) verify against the board schematic DDR3 sheet and the
HPS TRM register description. The total-size and interface-width facts agree
everywhere: 1 GiB, 32-bit.

## 3. QSF / top-level source-list discrepancy (read-only)

**The discrepancy is now explained (fact #4).** Quartus Prime's Analysis &
Synthesis automatically picks up a design file that sits in the project
directory but is not registered in the QSF, emitting Warning (12125) and
finding the entity `DE10_NANO_SoC_GHRD` (`quartus-map-ignore-partitions.log`
lines 276–277). The Files view is therefore *correct and consistent* with the
QSF: `DE10_NANO_SoC_GHRD.v` is simply not a project file; the past compile
succeeded anyway because synthesis found it on disk. The stale "unknown" in
docs/10 (§"Working-copy top-level source discrepancy") and ledger §4 item 1
can be closed.

**What the logs establish:**

- A complete successful map→fit→asm chain ran in the **original** directory on
  2026-12-19 (map 08:49, fit 09:06, asm 09:08; fact #6).
- `quartus-map.log` in both GHRD copies is a foreign, **terminated** map run of
  `/home/mikadore/Documents/ingrid/ghrd-partition-diagnostic/` (08:22), byte-
  identical to the log in that diagnostic directory (fact #7). It proves
  nothing about either GHRD copy.
- The working copy contains copies of the original's logs; it has never been
  compiled (fact #8). The working copy's standalone compilability remains
  **unproven** — likely, but not demonstrated.

**Additional finding:** the QSF's `ip/intr_capturer/intr_capturer.v` entry is
dangling in **both** copies (Warning 12019, `ip/intr_capturer/` does not
exist). Every compile so far carried this dangling entry.

**Recommended (owner action, not performed):**

1. In the **working copy**, either add
   `set_global_assignment -name VERILOG_FILE DE10_NANO_SoC_GHRD.v` to the QSF,
   or first run a compile as-is and confirm Warning 12125 fires. Registering
   the file explicitly is the cleaner state; relying on 12125 is fragile
   (any file rename breaks the top silently).
2. Remove or resolve the dangling `ip/intr_capturer/intr_capturer.v` QSF
   entry (it warns on every compile).
3. Before trusting working-copy output, verify the fitter report's own paths
   point at the working copy, not at copied logs.

## 4. mm_bridge_0 cross-check

All ledger values re-verified directly from the working copy's
`soc_system.qsys` and `soc_system.sopcinfo` (facts #9–#11):

| Claim | `.qsys` | `.sopcinfo` | Ledger | Verdict |
|---|---|---|---|---|
| m0/m-side `DATA_WIDTH` 32 | 32 | 32 | 32 | match |
| `MAX_BURST_SIZE` 1 | 1 | (not recorded on m0) | 1 | match |
| `addressUnits` | `ADDRESS_UNITS=SYMBOLS` (module) | `m0`: `addressUnits = SYMBOLS` (sopcinfo 81659); the separately-audited `s0` slave side and other modules differ per-interface, but the bridge's own units are SYMBOLS | "SYMBOLS/bytes" | match — file says `SYMBOLS`, i.e. addresses count bytes |
| `SYSINFO_ADDR_WIDTH` 18 | 18 | 18 (derived `AUTO_ADDRESS_WIDTH=18`) | 18 | match — 2¹⁸ = 256 KiB window |
| Bridge widths 64/64/32/256 | `S2F_Width=2`, `F2S_Width=2`, `LWH2F_Enable=true`, `F2SDRAM_Width=256` | — | same | match |
| `clk_0` 50 MHz | 50000000 | `clkFreq 50000000` | same | match |

**No contradiction with the ledger.** One precision worth keeping in the
ledger: the bridge's `USE_AUTO_ADDRESS_WIDTH=1` with derived
`AUTO_ADDRESS_WIDTH=18` means the 256 KiB span is auto-computed from the
connected slaves, not a manually pinned window. The current top slave is
the shared on-chip RAM at `0x20000`–`0x3ffff` (docs/14), which pins the
window at exactly 256 KiB; ILC now sits at `0x6000`–`0x60ff` (the old
`0x30000` allocation is gone). A new slave could grow the window only if
allocated above `0x40000`, which the current span forbids; anything
allocated inside `0x0`–`0x3ffff` leaves the window unchanged.

## 5. Device-tree audit and DPRAM proposal

### State of the pinned tree and image

- `build.py` pins Linux `v6.18.68` (`SourceCheckout`, ref
  `a3c82e3f4eda…`, `build.py` lines ~430–437) and builds DTB
  `socfpga_cyclone5_de10nano.dtb` (lines 316, 408). The pinned source **is
  present** at `/var/data/code/ingrid_soc_reborn/build/src/linux` (tag
  verified via `git describe`); the DTS exists at
  `arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dts`. This audit
  worktree has **no** build dir, so the tree was read in the main checkout.
- The checked-out board DTS carries **uncommitted local edits** (fact #20):
  stdout-path removed, UART0 disabled, `fpga_bridge0` (lw H2F bridge,
  `ff400000`) **enabled** and bound to `base_fpga_region`. The built DTB in
  `build/image/bootfiles/` reflects them (facts #19, #21). **Ledger
  correction:** the "bridge nodes all disabled" claim is outdated — the lw
  bridge is already enabled in the current build; the other three bridges are
  still (correctly) disabled.
- The empty FPGA bus `fpga: bus@ff200000` (simple-bus, 2 MiB window
  `0xff200000–0xff3fffff`) exists in both source and built DTB and is the
  intended home for fabric device nodes.
- Kernel fragment already provides `CONFIG_UIO=y`,
  `CONFIG_UIO_PDRV_GENIRQ=y` (fact #22); the pinned
  `drivers/uio/uio_pdrv_genirq.c` accepts a node **without** interrupts
  (`platform_get_irq_optional`).

### Proposed DT change for the future DPRAM window

The bridge enablement is **already done** in the board DTS; what remains is a
node for the DPRAM device under the FPGA bus. Two paths:

- **Overlay** (`…dtso` applied via configfs after the FPGA image is loaded) —
  matches docs/05's runtime-programming flow and keeps the base DTB
  image-generic. Recommended for the first window.
- **Board DTS edit** — only if the DPRAM should be present from boot without
  overlay machinery. Since the region is empty until an FPGA image is
  loaded, an overlay is the better fit either way.

Concrete snippet (overlay fragment; **explicit placeholders — no address is
guessed or allocated here**):

```dts
/* ingrid-dpram overlay fragment; apply after the FPGA image is loaded */
/ {
    fragment@0 {
        target = <&fpga>;          /* the empty bus@ff200000 simple-bus */
        __overlay__ {
            /* <BASE_OFFSET> = DPRAM window offset INSIDE the lw H2F span,
             * i.e. an offset within 0x0000_0000..0x0003_ffff (256 KiB, see
             * §4). <SIZE> = window size (must be a sub-range that leaves the
             * existing slaves' ranges untouched; actual values are owner
             * decisions made together with the Qsys address allocation). */
            ingrid_dpram@<BASE_OFFSET> {
                compatible = "uio_pdrv_genirq";
                reg = <0x<BASE_OFFSET> 0x<SIZE>>;
                clocks = <&l4_main_clk>;
                /* interrupts property OPTIONAL. Without an F2H IRQ line
                 * assigned, omit it: uio_pdrv_genirq probes fine with
                 * UIO_IRQ_NONE (pinned kernel, platform_get_irq_optional).
                 * With an IRQ, fill in from the Qsys f2h_irq0 slot (GIC SPI
                 * 40 + slot, from the stale-DTS mapping of the current
                 * design), placeholders only:
                 * interrupt-parent = <&intc>;
                 * interrupts = <0 <GIC_SPI_NUMBER> IRQ_TYPE_LEVEL_HIGH>;
                 */
            };
        };
    };
};
```

**UIO vs dedicated driver.** For revision one, `uio_pdrv_genirq` is
recommended: the Rust `ingrid-hps` tool is already built around UIO discovery
and dry-run mmap plans (docs/05), the kernel fragment already ships the
driver, and no kernel rebuild is needed for address/size changes. A dedicated
platform driver becomes worthwhile only when the mailbox/contract grows
(e.g. IRQ policy, multiple windows, protocol semantics in-kernel). Either
way the **device description above is identical**; only the `compatible`
string changes later.

**Console-neutral verification (SSH, no serial dependency).** The built DTB
has no `chosen` node and UART0 disabled (facts #20–#21, #24), so Linux does
not depend on the serial console; `console=ttyS0,115200` in `boot.cmd` is
inert. Verification steps that never touch UART0:

1. `cat /proc/cmdline` (records the inert console= argument),
   `ls /dev/ttyS0` (expected absent), `systemctl is-system-running`.
2. After applying the overlay: `ls -l /sys/class/uio/`, then
   `cat /sys/class/uio/uioN/{name,maps/map0/{addr,size}}` and cross-check
   with the Qsys address map; then run the existing `ingrid-hps uio list /
   show / plan` against the real sysfs.
3. Only later, the `devmem`/UIO read of the sysid window (`0xff201000`
   region per the stale DTS) as a positive control for the bridge path.

## 6. Handoff / U-Boot leftovers

The repo's U-Boot checkout was **locally patched** (2026-12-20 04:51,
uncommitted in the source tree, no repo patch file) so that the QTS values
now match the GHRD handoff, and `u-boot-with-spl.sfp` was rebuilt afterwards
(fact #23, #26). The mismatches docs/10 flagged describe **upstream v2026.07
vs the handoff**, not the current build vs the handoff.

**(a) `S2FUSER2CLK_CNT` 4 (Qsys/handoff) vs 5 (upstream QTS).** This counter
is the SDRAM-PLL "S2F user 2" output divider (`sdram_pll_c5` in the handoff;
Qsys parameter `S2FCLK_USER2CLK=4` with `S2FCLK_USER2CLK_Enable=false`). It
is an HPS-to-FPGA fabric-facing clock derived from the SDRAM PLL; the exact
register/clock-group semantics should be confirmed against the Cyclone V HPS
TRM "SDRAM clock group" page (<https://docs.altera.com/r/docs/683126/21.2/cyclone-v-hard-processor-system-technical-reference-manual/sdram-clock-group>) — marked **TRM-verify**, not independently
confirmed here. Why the mismatch mattered or not: in the saved system the
user-2 output is **disabled** and no `h2f_user2_clock` interface is exported,
so a differing counter value programs a PLL divider that drives nothing —
functionally immaterial today, but any future design that enables user2
would make handoff and preloader disagree in the built artifacts. That risk
is now closed by the local patch (both sides = 4).

**(b) The four `*USEFPGA` flag differences.** `UART1USEFPGA`, `I2C2USEFPGA`,
`I2C3USEFPGA`, `SPIM0USEFPGA`: upstream QTS = 1, handoff (and the patched
local QTS) = 0. These flags belong to the System-Manager pin-muxing table:
`USEFPGA=1` selects the **through-FPGA routing** for that peripheral's pads
instead of the normal HPS-I/O path. For a peripheral the design never uses,
the practical difference is a different (still-unused) mux state, plus
different handoff/QTS register values; it does not route any signal the
candidate design uses (all four peripherals are Unused in the candidate GUI).
Exactly how an unused-but-USEFPGA=1 interface behaves electrically on
Cyclone V is not established here — mark **needs HPS TRM (System Manager /
pin-muxing)**. The conservative state (0, matching the handoff) is what the
current build uses.

## 7. DE10-Nano HPS clock inputs

Verified against board documentation (fact #25): the user manual §3.5,
Table 3-5 lists `HPS_CLK1_25` (PIN_E20) and `HPS_CLK2_25` (PIN_D20) as
25 MHz clock inputs; the schematic's clock-generator sheet shows a factory
default of "50MHz x2 25MHz x3 24MHz x2" including the two HPS 25 MHz lines;
the Macnica DE10-Nano exercise manual explicitly states EOSC1/EOSC2 = 25 MHz
for the DE10-Nano. The Qsys EOSC1/EOSC2 = 25.0 MHz setting therefore matches
the documented board wiring. Confidence M (web-verified, board not
measured). URLs:

- Manual Table 3-5: <https://www.mouser.com/datasheet/3/996/1/DE10_Nano_User_manual.pdf>
- Schematic (clock generator sheet):
  <https://community.altera.com/t5/s/jgyke29768/attachments/jgyke29768/boards-and-dev-kits/13477/1/evb%20de10-nano%20schematic.pdf>

## 8. Recommended source changes (repo-side, actionable)

1. **Capture the uncommitted local source edits as repo-managed patches**
   (like the existing `image/uboot-fix-dead-socfpga-guard.patch`):
   (a) `board/terasic/de10-nano/qts/{pll_config.h,pinmux_config.h}` diff in
   the U-Boot checkout (S2FUSER2CLK 5→4, S2FUSER1CLK 19→511, USEFPGA 1→0),
   (b) the board DTS diff in the Linux checkout (stdout-path removal, UART0
   disable, fpga_bridge0 enable). Both are currently invisible to a fresh
   `ingrid sources fetch` and would silently revert on re-clone.
2. **Board-DTS maintenance path**: decide whether the DTS edits stay a patch
   or move into the planned DT-overlay workflow; the DPRAM overlay snippet in
   §5 is overlay-first, so no further board-DTS change is needed for the
   window itself.
3. **Update the evidence docs**: docs/10's "all bridge nodes disabled" and
   the two "mismatch" bullets (USEFPGA, S2FUSER2CLK) and docs/12's unresolved
   item 1 (top-level entity) are superseded by facts #4, #19, #23; PR #16
   reviewers should see this note.
4. No code/config change is required for `MISSING_MODEL`, bridge parameters,
   DDR model selection, addresses, or QSF/QTS values — those are owner/
   GUI decisions, and this audit deliberately changed none of them.

## 9. Unresolved hardware facts requiring the owner (GUI/board)

1. Exact DDR3 **manufacturer part number/OPN** on the board (schematic DDR3
   sheet / board silkscreen / Terasic resource CD BOM). Documented facts stop
   at "two x16 256M×16, 1 GiB, 400 MHz".
2. Meaning check of `MEM_IF_DQ_PER_CHIP_8` vs the documented two-x16 layout,
   and of the `DRAMDEVWIDTH=8` register encoding — consult the Cyclone V HPS
   TRM SDRAM-controller register description before drawing any conclusion;
   do not change Qsys/QTS values (§2c).
3. Working-copy standalone compilability: run one compile in the working copy
   (after registering `DE10_NANO_SoC_GHRD.v` and fixing the dangling
   `intr_capturer.v` entry, per §3) and confirm the report paths.
4. DE10-Nano trace delays/skew for the DDR board settings (docs/10 already
   flags Altera defaults in use).
5. Whether the current flashed image on the SD card is the one built 2026-12-20
   06:32 — the image provenance file records no flash/boot of this build.

## 10. Owner decision list relevant to Workstream B

- **DPRAM size / address allocation prerequisites**: the 256 KiB lw window is
  auto-sized (`USE_AUTO_ADDRESS_WIDTH=1`) and currently ends at 0x3ffff
  because the shared on-chip RAM sits at 0x20000–0x3ffff (docs/14; the old
  ILC-at-0x30000 constraint is gone — ILC is at 0x6000 now). Any further
  DPRAM window must fit **inside** 0x0000_0000–0x0003_ffff of the local
  bridge map (global 0xff200000–0xff23ffff) or a new span must be
  consciously accepted; the concrete base/size placeholders in §5 await
  this decision (docs/12 §4 item 6: width fits the 32-bit lw bridge today;
  2 KiB for a 256-word × 8 B RAM is trivial).
- **DT software path choice**: UIO (`uio_pdrv_genirq`, recommended first) vs
  a dedicated driver; overlay vs board-DTS node; IRQ included (needs an
  f2h_irq0 slot decision in Qsys) or IRQ-less revision one. The kernel and
  userspace tooling are already prepared for the UIO path (facts #22, docs/05).
- **Whether the local source-checkout edits (DTS, QTS) should be the
  permanent configuration** (then captured per §8 item 1) or superseded by
  the future Qsys-revision flow (`qsys-hps-revision-1` decision in
  `pybuild/config/decisions.py`).
