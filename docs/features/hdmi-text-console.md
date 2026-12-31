# Variable-Mode HDMI Framebuffer Shell (`ingrid_hdmi`)

**Sources:** `src/hdmi_timing.spade`, `src/hdmi_ctrl.spade`, `src/hdmi_font.spade`, `src/hdmi_pixel_gen.spade`, `src/adv7513_i2c.spade`, `platform/ghrd/ip/ingrid_hdmi/ingrid_hdmi_wrapper.sv`, `platform/ghrd/ip/ingrid_hdmi/ingrid_hdmi_hw.tcl`, `platform/ghrd/soc_system.qsys`, `pybuild/hdmi_font.py`, `build.py`

`ingrid_hdmi` provides Ingrid's **variable-resolution HDMI output infrastructure** on the Terasic DE10-Nano's **Analog Devices ADV7513** transmitter, booting directly into **720p60 (`1280×720 @ 60 Hz`, CEA-861 VIC 4, `74.250 MHz`)** and supporting runtime mode switching across **480p60, SVGA, XGA, 720p60, 1080p60, and arbitrary custom timings** via programmable timing CSRs, Cyclone V dynamic PLL reconfiguration (`altera_pll_reconfig` attached to Fractional-N `hdmi_pll`), mode-aware autonomous ADV7513 I2C re-initialization, a **32 KiB dual-clock Cell Framebuffer RAM** (`64 × 256 × 16-bit`), and a **4 KiB dual-clock runtime-loadable Video Font RAM** (`256 × 16 × 8-bit`, 4 M10Ks).

> [!NOTE]
> **Power-on behavior & pre-initialized native 8×16 font:** Out of FPGA
> configuration (`CTRL.TEST_PATTERN = 1`, `MODE_PRESET = 0`),
> `ingrid_hdmi_pixel_gen` immediately drives a 720p60 color-bar + RGB-ramp +
> 2 px border test pattern so you can verify HDMI / HDMI-to-VGA monitor lock
> with zero CPU intervention. Clearing `CTRL.TEST_PATTERN = 0` renders the
> 32 KiB Cell Framebuffer RAM (`cell_addr[13:0]` → `cell_rdata[15:0]`) through
> the **4 KiB dual-clock M10K Video Font RAM** (`u_font_ram`,
> `0x0002_4000..0x0002_4FFF`), which boots pre-initialized with a crisp native
> **8×16 printable ASCII (`0x20..0x7E`) + CP437 box-drawing/block
> (`0xB0..0xDF`)** font and can be overwritten live by software at any time.

---

## 1. Architecture & Clock Domains

```mermaid
flowchart LR
    subgraph CLK50["clk_0 (50 MHz Always-On)"]
        RECONF["hdmi_pll_reconfig<br/>altera_pll_reconfig (0x20600..0x206FF)"]
        PLL["hdmi_pll (Fractional-N altera_pll)<br/>50 MHz -> 25.175..148.5 MHz<br/>(boot default 74.250 MHz)"]
        I2C["ingrid_adv7513_i2c (Spade)<br/>50 kHz open-drain I2C (0x39/0x72)<br/>Soft HPD + HPD poll + mode VIC/AR/sync"]
    end

    subgraph CLKCORE["core_pll"]
        AVM["mm_interconnect_0 (64-bit)"]
        CTRL["ingrid_hdmi_ctrl (Spade)<br/>0x20400..0x205FF CSRs<br/>Mode Presets + Shadow CDC + VSYNC IRQ"]
        PLIC["ingrid_plic Source 3"]
    end

    subgraph RAM["Dual-Clock M10K Memories (36 M10Ks total)"]
        CELL["u_cell_ram (32 KiB, 32 M10Ks)<br/>Port A (core_pll): 4096x64b R/W + 8b BE<br/>Port B (hdmi_pll): 16384x16b RO"]
        FONT["u_font_ram (4 KiB, 4 M10Ks)<br/>Port A (core_pll): 512x64b R/W + 8b BE<br/>Port B (hdmi_pll): 4096x8b RO (MIF init)"]
    end

    subgraph CLKPIX["hdmi_pll (Dynamic Pixel Clock: 25.175..148.5 MHz)"]
        TIM["ingrid_hdmi_timing (Spade)<br/>Programmable 12b H x 11b V + Polarity"]
        PIX["ingrid_hdmi_pixel_gen (Spade)<br/>5-Stage Pipeline: Cell -> Font -> Palette"]
        OUT["FAST_OUTPUT_REGISTER + altddio_out<br/>180-deg inverted HDMI_TX_CLK"]
    end

    AVM -->|"0x20400..0x205FF"| CTRL
    AVM -->|"0x20600..0x206FF"| RECONF
    AVM -->|"0x24000..0x24FFF"| FONT
    AVM -->|"0x28000..0x2FFFF"| CELL
    RECONF <-->|"reconfig_{to,from}_pll"| PLL
    CTRL --> PLIC
    CTRL <-->|"VSYNC + relock CDC"| PIX
    CTRL -->|"mode + reinit sync"| I2C
    I2C -->|"status 2-FF sync"| CTRL
    PLL --> TIM
    PLL --> PIX
    PLL --> OUT
    TIM --> PIX
    CELL -->|"cell_rdata[15:0]"| PIX
    FONT -->|"font_rdata[7:0]"| PIX
    PIX --> OUT
```

- **`core_pll`:** `ingrid_hdmi_ctrl` CSR slave (`0x0002_0400..0x0002_05FF`, 512 B), Video Font RAM Port A (`0x0002_4000..0x0002_4FFF`, 4 KiB, 64-bit with 8 byte enables), and Cell RAM Port A (`0x0002_8000..0x0002_FFFF`, 32 KiB, 64-bit with 8 byte enables so `sb`/`sh`/`sw`/`sd` all work).
- **`clk_0` (50 MHz always-on):**
  - `hdmi_pll_reconfig` (`altera_pll_reconfig`, `0x0002_0600..0x0002_06FF`, 256 B, 32-bit Avalon-MM bridged via QSys from `ingrid_spade_core.avm`) reconfigures `hdmi_pll` dynamically without ever being reset by warm RISC-V restarts.
  - `ingrid_adv7513_i2c` runs 50 kHz open-drain I2C to ADV7513 (`0x39` / `0x72`) and programs per-mode registers (`0x17` sync polarities + aspect ratio, `0x56` AVI InfoFrame aspect, `0x3C` AVI VIC, `0xAF` DVI/HDMI).
- **`hdmi_pll` (Fractional-N `altera_pll`, `gui_en_reconf=true`, boot default `74.250000 MHz`):** Drives `ingrid_hdmi_timing`, Cell RAM Port B (`16384 × 16b`), Video Font RAM Port B (`4096 × 8b`), the 5-stage `ingrid_hdmi_pixel_gen` pipeline (every stage decoupled with FFs for `148.5 MHz` 1080p60 headroom), and 180°-inverted `HDMI_TX_CLK` via `altddio_out`. Whenever `hdmi_pll.locked` drops and relocks during dynamic reconfiguration, `hdmi_reset_controller` cleanly pulses `pix_reset` and `ingrid_hdmi_ctrl` detects the `pll_locked_sync` rising edge to automatically re-commit all live timing, mode, and palette registers into the pixel domain.

---

## 2. Supported Standard Modes & Cyclone V Fractional-N PLL Parameters

All 5 built-in presets match Quartus 25.1std's generated `soc_system_hdmi_pll.v` physical PLL configuration: `N = 1` (bypass, `f_PFD = 50.0 MHz`, `N_COUNTER = 0x00010101`), `pll_vco_div = 2` (so `f_post = 50 MHz × (M + K / 2^32)`, physical `f_VCO = 2 × f_post`, and `f_out = f_post / C0`), even `C0` counters (exact **50.0% duty cycle**), and `VCO ∈ [891, 1188] MHz` (`K / 2^32 ∈ [0.063, 0.910]`), achieving **0.000 ppm** pixel-clock accuracy on Cyclone V `5CSEBA6U23I7` without modifying `VCO_DIV`:

| Preset | Mode | Pixel Clock | H (`act/fp/sync/bp = tot`) | V (`act/fp/sync/bp = tot`) | Sync | VIC / AR | Active Grid (`256×64` RAM) | `M_COUNTER` (`M`) | `DSM_K` (`K`) | `C_COUNTER` (`C0`) | VCO (`f_post`) |
|---:|---|---:|---|---|---|---|---|---|---|---|---:|
| `0` | **720p60** *(boot)* | `74.250 MHz` | `1280/110/40/220 = 1650` | `720/5/5/20 = 750` | `+/+` | `4` / 16:9 | `160 × 45` *(exact)* | `0x00000404` (`8`) | `0xE8F5C28F` | `0x00000303` (`6`) | `891.0 MHz` (`445.5`) |
| `1` | **480p60 (VGA)** | `25.175 MHz` | `640/16/96/48 = 800` | `480/10/2/33 = 525` | `-/-` | `1` / 4:3 | `80 × 30` *(exact)* | `0x00020504` (`9`) | `0x1020C49C` | `0x00000909` (`18`) | `906.3 MHz` (`453.15`) |
| `2` | **SVGA** | `40.000 MHz` | `800/40/128/88 = 1056` | `600/1/4/23 = 628` | `+/+` | `0` / 4:3 | `100 × 37` *(+8 px border)* | `0x00020504` (`9`) | `0x9999999A` | `0x00000606` (`12`) | `960.0 MHz` (`480.0`) |
| `3` | **XGA** | `65.000 MHz` | `1024/24/136/160 = 1344` | `768/3/6/29 = 806` | `-/-` | `0` / 4:3 | `128 × 48` *(exact)* | `0x00000505` (`10`) | `0x66666666` | `0x00000404` (`8`) | `1040.0 MHz` (`520.0`) |
| `4` | **1080p60** | `148.500 MHz` | `1920/88/44/148 = 2200` | `1080/4/5/36 = 1125` | `+/+` | `16` / 16:9 | `240 × 64` *(+56 px border)* | `0x00020605` (`11`) | `0xE147AE14` | `0x00000202` (`4`) | `1188.0 MHz` (`594.0`) |

> [!TIP]
> **Measured 4-corner Cyclone V STA & 1080p60 (`148.5 MHz`) readiness (`1ddc25e`):**
> Fractional-N `hdmi_pll` (`74.27 MHz` boot default, `u_font_ram` 4 M10Ks +
> `altera_pll_reconfig`, constrained via `{*hdmi_pll*divclk}`) closes all 4 PVT
> corners with **`92.33 MHz` Slow `100 °C` / `90.68 MHz` Slow `−40 °C`**
> (`+2.633 / +2.436 ns` intra-clock setup slack, `hdmi_tx_clk_pin` `+3.38 /
> +5.39 ns`, `6.0 ns` shadow CDC `+1.037 / +1.381 ns`, `TNS = 0.000 ns`) —
> giving `>16 MHz` margin across 480p60, SVGA, XGA, and 720p60. Timing counters
> (`12b H × 11b V`), Fractional-N PLL parameters (`148.500 MHz`), ADV7513 VIC
> 16 I2C config, and `6.0 ns` shadow CDC are already wired for 1080p60; closing
> `148.5 MHz` STA will require adding 1 pipeline register on the current worst
> pixel path (`latched_timing_h_p → u_pixel_gen|vid_rgb_r`, `10.50–10.71 ns`).

---

## 3. Cell Framebuffer Layout (`0x0002_8000..0x0002_FFFF`, 32 KiB)

- **Backing ring storage:** Power-of-two **`64` ring rows × `256`-cell stride** (`512 bytes/row`, `32,768 bytes` total).
- **Dynamic visible grid (`GEOMETRY` CSR):** `COLS = min(H_ACTIVE / 8, 256)` and `ROWS = min(V_ACTIVE / 16, 64)`. Pixels outside `COLS × ROWS` (such as the bottom 8 px in SVGA or bottom 56 px in 1080p60) cleanly render `BORDER_RGB` without ring-row wrap-around aliasing.
- **Ring addressing:** Visible row `r ∈ [0, ROWS-1]` and column `c ∈ [0, COLS-1]` map to:
  - Cell index: `cell_addr[13:0] = { (r + SCROLL_ROW)[5:0], c[7:0] }`
  - Core byte offset from `0x0002_8000`: `((r + SCROLL_ROW) & 0x3F) * 512 + c * 2`
- **16-bit VGA-compatible cell encoding (little-endian, 4 cells per 64-bit word):**
  - `[7:0]` `CHAR`: 8-bit glyph code (`0x00..0xFF`) indexing Video Font RAM
  - `[11:8]` `FG`: foreground palette index (`0..15`)
  - `[15:12]` `BG`: background palette index (`0..15`, or `[15]` blink + `[14:12]` BG when `CTRL.BLINK_EN = 1`)

---

## 4. Video Font RAM Layout (`0x0002_4000..0x0002_4FFF`, 4 KiB)

- **Storage:** Dual-clock symmetric `512 × 64-bit` M10K `altsyncram` (`u_font_ram`, **4 M10K blocks** on Cyclone V, `BIDIR_DUAL_PORT`) with 8 byte enables on Port A (`core_pll`) and an 8:1 byte lane mux on Port B (`hdmi_pll`).
- **Standard VGA / Linux PSF 8×16 byte layout:**
  - `256` glyphs (`0x00..0xFF`) × `16` scanlines (`gy = 0..15`) × `1` byte/scanline = **`4,096` bytes (`0x1000`)**.
  - Core byte offset from `0x0002_4000`: `font_addr[11:0] = (ch << 4) | gy = ch * 16 + gy`.
  - Within each byte: **bit 7 (`0x80`) = leftmost pixel (`gx = 0`)**, **bit 0 (`0x01`) = rightmost pixel (`gx = 7`)**.
  - Each 8×16 glyph occupies 2 consecutive little-endian 64-bit words: word `ch * 2 + 0` holds scanlines `0..7` (byte 0 = row 0 .. byte 7 = row 7) and word `ch * 2 + 1` holds scanlines `8..15`. Standard Linux PSF / VGA 8×16 font tables copy directly into `0x0002_4000` byte-for-byte (`sb`/`sh`/`sw`/`sd` or `memcpy_toio`).
- **Power-on default image (`pybuild/hdmi_font.py`):**
  - `pybuild.mapgen` renders the exact same font table into both `build/generated/ingrid_hdmi_font.mif` (loaded into Quartus M10K `u_font_ram` at FPGA configuration) and `ingrid_hdmi_map_pkg::INGRID_HDMI_DEFAULT_FONT` (loaded in Verilator/Questa simulation).
  - `0x00..0x1F` and `0x7F`: blank (so zero-filled Cell RAM renders clean background).
  - `0x20..0x7E`: crisp native 8×16 printable ASCII (cap height rows `2..11`, descenders rows `12..13`, leaving rows `14..15` clear for the default underline cursor).
  - `0xB0..0xDF`: full CP437 shade (`░▒▓`), single/double box-drawing (`│..┌`), and block-element (`█▄▌▐▀`) glyphs, plus `0xF9` (`·`) and `0xFE` (`■`).
- **Runtime updates & warm restart:**
  - Writes via `s_font` (`0x0002_4000..0x0002_4FFF`) take effect immediately on the next scanline fetch (or write during `STATUS.VBLANK == 1` for tear-free full-font swaps).
  - `hdmi_soft_rst` gates Avalon-MM acceptance (`waitrequest = 1`) and preserves loaded Font RAM contents across warm core restarts.

---

## 5. Control & Status Registers (`0x0002_0400..0x0002_05FF`)

All CSRs are 64-bit on an 8-byte aligned grid (`build.py` / `pybuild/config/platform_map.py` → `ingrid_hdmi_map_pkg.sv` / `ingrid_platform.{h,zig,rs,json}` / `ingrid.dts`):

| Offset | Register | Access | Reset | Description |
|---:|---|---|---|---|
| `0x000` | `ID` | RO | `0x494E475248444D49` | ASCII `"INGRHDMI"` |
| `0x008` | `CAPS` | RO | `0x0000_0000_007D_0001` | `VERSION=1`, `[16]` `HAS_CELL_RAM=1`, `[17]` `HAS_DDR_FB=0`, `[18]` `HAS_I2C_FSM=1`, `[19]` `HAS_PALETTE_RW=1`, `[20]` `HAS_FONT_RAM=1`, `[21]` `HAS_VAR_MODES=1`, `[22]` `HAS_PLL_RECONFIG=1` |
| `0x010` | `GEOMETRY` | RO | `0x0040_0100_002D_00A0` | Dynamic `{RING_ROWS=64, ROW_STRIDE=256, ROWS, COLS}` (updates automatically with `MODE_TIMING_H/V` / `MODE_PRESET`) |
| `0x018` | `CTRL` | RW | `0x0D` | `[0]` `ENABLE` (`1`); `[1]` `BLANK`; `[2]` `AUTO_COMMIT` (`1`); `[3]` `TEST_PATTERN` (`1`); `[4]` `BLINK_EN`; `[5]` `HDMI_MODE` (`0`=DVI `0xAF=0x04`, `1`=HDMI `0xAF=0x06`); `[7:6]` reserved |
| `0x020` | `SCROLL_ROW` | RW | `0` | `[5:0]` top ring row (`0..63`) |
| `0x028` | `CURSOR_POS` | RW | `0` | `[7:0]` `COL`, `[15:8]` `ROW` |
| `0x030` | `CURSOR_SHAPE` | RW | `0x30F0E` | `[3:0]` `START` (`14`), `[11:8]` `END` (`15`), `[16]` `EN` (`1`), `[17]` `BLINK` (`1`) |
| `0x038` | `BORDER_RGB` | RW | `0` | `[23:0]` `{R, G, B}` |
| `0x040` | `COMMIT` | WO | `0` | `[0]` `LATCH` (arm VSYNC atomic shadow latch); `[1]` `I2C_REINIT` (re-run ADV7513 I2C table with current `HDMI_MODE`, sync polarity, aspect ratio, and `AVI_VIC`) |
| `0x048` | `STATUS` | RO | — | `[0]` `VBLANK`, `[1]` `COMMIT_PENDING`, `[2]` `I2C_DONE`, `[3]` `HPD_DETECTED`, `[4]` `I2C_NACK_ERR`, `[5]` `PLL_LOCKED`, `[31:16]` `I2C_INIT_COUNT` |
| `0x050` | `FRAME_COUNT` | RO | `0` | Monotonic VSYNC counter |
| `0x058` | `IRQ_ENABLE` | RW | `0` | `[0]` `VSYNC`, `[1]` `COMMIT_DONE`, `[2]` `HPD_CHANGE` |
| `0x060` | `IRQ_PENDING` | RO | `0` | Sticky pending bits (`irq` → `ingrid_plic` Source `3`) |
| `0x068` | `IRQ_CLEAR` | W1C | `0` | Write-1-to-clear `[2:0]` |
| `0x070` | `FB_NEXT_BASE` | RO | `0` | Reserved for future DDR pixel framebuffer (Phase 2) |
| `0x078` | `FB_ACTIVE_BASE` | RO | `0` | Reserved for future DDR pixel framebuffer (Phase 2) |
| `0x080`–`0x0F8` | `PALETTE[0..15]` | RW | VGA 16-color | `[23:0]` `{R, G, B}` per color index |
| `0x100` | `MODE_TIMING_H` | RW | `0x06720596056E0500` | `[11:0]` `H_ACTIVE`, `[27:16]` `H_SYNC_START`, `[43:32]` `H_SYNC_END`, `[59:48]` `H_TOTAL` |
| `0x108` | `MODE_TIMING_V` | RW | `0x02EE02DA02D502D0` | `[10:0]` `V_ACTIVE`, `[26:16]` `V_SYNC_START`, `[42:32]` `V_SYNC_END`, `[58:48]` `V_TOTAL` |
| `0x110` | `MODE_CONFIG` | RW | `0x00000404` | `[0]` `HSYNC_NEG`, `[1]` `VSYNC_NEG`, `[2]` `ASPECT_16_9`, `[14:8]` `AVI_VIC` (`0..127`), `[18:16]` `PRESET_ID` (RO tag: `0..4`, `7`=custom) |
| `0x118` | `MODE_PRESET` | RW | `0` | Write `[2:0] ∈ 0..4` to atomically load `MODE_TIMING_H`, `MODE_TIMING_V`, and `MODE_CONFIG`; reads back current `PRESET_ID` |

---

## 6. Dynamic PLL Reconfiguration (`0x0002_0600..0x0002_06FF`)

`hdmi_pll_reconfig` is Intel/Altera's `altera_pll_reconfig` IP (AN 661) mapped as a 32-bit Avalon-MM slave on `clk_0` (50 MHz), bridged onto the RV64 core bus at `0x0002_0600..0x0002_06FF` (access with 32-bit `lw`/`sw` instructions):

| Offset | Register | Access | Description |
|---:|---|---|---|
| `0x00` | `MODE` | RW | `0` = waitrequest mode, `1` = polling mode (recommended) |
| `0x04` | `STATUS` | RO | `[0]`: `1` = ready & PLL locked, `0` = reconfiguration in progress |
| `0x08` | `START` | WO | Write any 32-bit value to apply queued counter/DSM changes |
| `0x0C` | `N_COUNTER` | RW | `{odd[17], bypass[16], hi[15:8], lo[7:0]}` (`0x00010101` for `N=1`) |
| `0x10` | `M_COUNTER` | RW | `{odd[17], bypass[16], hi[15:8], lo[7:0]}` |
| `0x14` | `C_COUNTER` | RW | `{cnt_sel[22:18], odd[17], bypass[16], hi[15:8], lo[7:0]}` (`cnt_sel=0` for `C0`) |
| `0x18` | `DPS` | WO | Dynamic phase shift (unused) |
| `0x1C` | `DSM_K` | RW | 32-bit fractional multiply factor `K` (`f_VCO = 2 × (50 MHz / N) × (M + K / 2^32)` at `pll_vco_div = 2`) |
| `0x20` | `BWCTRL` | RW | Loop filter bandwidth setting `[3:0]` |
| `0x24` | `CP_CURRENT` | RW | Charge pump current setting `[2:0]` |
| `0x70` | `VCO_DIV` | RW | VCO post-scale divider `[0]` (`1` = divide by 2, Quartus boot default) |

### Recommended Runtime Mode-Switch Sequence
1. Optionally disable video output cleanly: write `CTRL.ENABLE = 0` (`0x20418`).
2. Program timing & mode: write `MODE_PRESET` (`0x20518`, values `0..4`) — or write custom `MODE_TIMING_H` (`0x20500`), `MODE_TIMING_V` (`0x20508`), and `MODE_CONFIG` (`0x20510`).
3. Reconfigure `hdmi_pll` at `0x20600` (32-bit `sw`/`lw`):
   - Write `MODE = 1` (`0x20600`) for polling mode.
   - Write `N_COUNTER` (`0x2060C`), `M_COUNTER` (`0x20610`), `C_COUNTER` (`0x20614`), `DSM_K` (`0x2061C`) from the generated `INGRID_HDMI_MODE_*_PLL_*` constants.
   - Write `START = 1` (`0x20608`) and poll `STATUS[0] == 1` (`0x20604`), then confirm `HDMI STATUS.PLL_LOCKED == 1` (`0x20448` bit 5).
4. Re-enable video (`CTRL.ENABLE = 1`) and write `COMMIT = 0x03` (`LATCH | I2C_REINIT`, `0x20440`) so ADV7513 refreshes `0x17`, `0x56`, `0x3C`, and `0xAF`. *(Note: `ingrid_hdmi_ctrl` also auto-recommits the shadow bundle on `PLL_LOCKED` rising edge.)*

### Warm Core Restart Policy
`hdmi_soft_rst` (from `ingrid_spade_core_wrapper`) clears only `IRQ_ENABLE` and `IRQ_PENDING`. Display registers, active video mode/timing (`MODE_TIMING_H/V/CONFIG/PRESET`), Cell RAM contents, Video Font RAM contents, `hdmi_pll` + `hdmi_pll_reconfig`, and the ADV7513 I2C link stay live across `ingrid-hps core reboot`.

---

## 7. Pixel Pipeline & Customizing the Default Font

`ingrid_hdmi_pixel_gen` (`src/hdmi_pixel_gen.spade`) runs a 5-stage pixel pipeline (all `x[11:0]`/`y[10:0]`/`de`/`hs`/`vs` travel in lockstep so sync alignment is exact and every stage has 1080p60 Cyclone V headroom):
1. **Stage 0 (comb):** Computes `cell_addr[13:0] = { (y[9:4] + scroll_row)[5:0], x[10:3] }` and drives `u_cell_ram` Port B.
2. **Stage 1 (reg):** `u_cell_ram` Port B read + 4:1 16-bit lane mux returns `cell_rdata[15:0]`.
3. **Stage 2 (reg):** Registers `cell_rdata_s2`, unpacks `CHAR`/`FG`/`BG`, and drives `font_addr[11:0] = { ch[7:0], y[3:0] }` directly from flip-flops into `u_font_ram` Port B.
4. **Stage 3 (reg):** `u_font_ram` Port B read + 8:1 8-bit lane mux returns `font_rdata[7:0]`.
5. **Stage 4 (reg):** Registers `font_row_s4`, selects pixel bit `font_row_pixel(font_row_s4, glyph_x_s4)`, applies blink/cursor XOR and dynamic `vis_cols`/`vis_rows` border clamping, looks up `pal_rgb`, and muxes adaptive test-pattern/border/blanking into Stage 5 `vid_rgb_r`/`vid_de_r`/`vid_hs_r`/`vid_vs_r` (followed by `FAST_OUTPUT_REGISTER` I/O flops in `ingrid_hdmi_wrapper.sv`).

To customize the **power-on default font**, edit `pybuild/hdmi_font.py` and regenerate the map targets (`ninja -f build/build.ninja build/generated/ingrid_hdmi_font.mif build/generated/ingrid_hdmi_map_pkg.sv`, or `uv run ingrid build firmware`). To load a custom font **at runtime**, write 4,096 bytes directly to `0x0002_4000..0x0002_4FFF` (or `ingrid_hdmi_map_pkg::INGRID_HDMI_FONT_BASE`).
