# 720p60 HDMI Framebuffer Shell (`ingrid_hdmi`)

**Sources:** `src/hdmi_timing.spade`, `src/hdmi_ctrl.spade`, `src/hdmi_font.spade`, `src/hdmi_pixel_gen.spade`, `src/adv7513_i2c.spade`, `platform/ghrd/ip/ingrid_hdmi/ingrid_hdmi_wrapper.sv`, `platform/ghrd/ip/ingrid_hdmi/ingrid_hdmi_hw.tcl`, `build.py`

`ingrid_hdmi` provides Ingrid's **720p60 (`1280×720 @ 60 Hz`, CEA-861 VIC 4, `74.25 MHz`)** HDMI output infrastructure on the Terasic DE10-Nano's **Analog Devices ADV7513** transmitter, backed by a **32 KiB dual-clock mixed-width Cell Framebuffer RAM** (`64 × 256 × 16-bit`, `160 × 45` visible `8×16` cells) and an **autonomous FPGA I2C initializer**.

> [!NOTE]
> **Built-in basic ASCII font renderer:** Out of FPGA configuration
> (`CTRL.TEST_PATTERN = 1`), `ingrid_hdmi_pixel_gen` immediately drives a 720p60
> color-bar + RGB-ramp + 2 px border test pattern so you can verify HDMI /
> HDMI-to-VGA monitor lock with zero CPU intervention. Clearing
> `CTRL.TEST_PATTERN = 0` renders the 32 KiB Cell Framebuffer RAM
> (`cell_addr[13:0]` → `cell_rdata[15:0]`) using the hardcoded 95-glyph
> printable ASCII (`0x20..0x7E`) 8×8 bitmap font in `src/hdmi_font.spade`
> vertically doubled `2×` (`glyph_y >> 1`) to fill each `8×16` cell, with
> 16-color VGA palette lookup, blink attribute, and hardware cursor.

---

## 1. Architecture & Clock Domains

```mermaid
flowchart LR
    subgraph CLK50["clk_0 (50 MHz Always-On)"]
        PLL["hdmi_pll (altera_pll)<br/>50 MHz -> 74.25 MHz"]
        I2C["ingrid_adv7513_i2c (Spade)<br/>50 kHz open-drain I2C (0x39/0x72)<br/>Soft HPD + HPD poll + DVI/HDMI"]
    end

    subgraph CLKCORE["core_pll (50 MHz)"]
        AVM["mm_interconnect_0 (64-bit)"]
        CTRL["ingrid_hdmi_ctrl (Spade)<br/>0x20400..0x204FF CSRs<br/>Shadow CDC + VSYNC IRQ"]
        PLIC["ingrid_plic Source 3"]
    end

    subgraph RAM["Dual-Clock Cell Framebuffer RAM (32 KiB, 32 M10Ks)"]
        CELL["altsyncram BIDIR_DUAL_PORT<br/>Port A (core_pll): 4096 x 64b R/W + 8b BE<br/>Port B (hdmi_pll): 16384 x 16b RO"]
    end

    subgraph CLKPIX["hdmi_pll (74.25 MHz)"]
        TIM["ingrid_hdmi_timing (Spade)<br/>CEA-861 1280x720@60 (1650x750)"]
        PIX["ingrid_hdmi_pixel_gen (Spade)<br/>Test Pattern & 8x16 ASCII Font"]
        OUT["FAST_OUTPUT_REGISTER + altddio_out<br/>180-deg inverted HDMI_TX_CLK"]
    end

    AVM -->|"0x20400..0x204FF"| CTRL
    AVM -->|"0x28000..0x2FFFF"| CELL
    CTRL --> PLIC
    CTRL <-->|"VSYNC toggle CDC"| PIX
    I2C -->|"status 2-FF sync"| CTRL
    PLL --> TIM
    PLL --> PIX
    PLL --> OUT
    TIM --> PIX
    CELL -->|"cell_rdata[15:0]"| PIX
    PIX --> OUT
```

- **`core_pll` (50 MHz):** `ingrid_hdmi_ctrl` CSR slave (`0x0002_0400..0x0002_04FF`) and Cell RAM Port A (`0x0002_8000..0x0002_FFFF`, 64-bit with 8 byte enables so `sb`/`sh`/`sw`/`sd` all work).
- **`hdmi_pll` (74.25 MHz nominal; `74.242424 MHz` / `59.994 Hz` actual from Cyclone V Integer-N PLL on 50 MHz `clk_0`, `-102 ppm`, well within CEA-861's ±0.5% tolerance):** `ingrid_hdmi_timing` (CEA-861 VIC 4: `1280` active + `110` FP + `40` HS+ + `220` BP = `1650`; `720` active + `5` FP + `5` VS+ + `20` BP = `750`), Cell RAM Port B (`16384 × 16b`), and `ingrid_hdmi_pixel_gen`. `HDMI_TX_CLK` is driven 180° inverted via `altddio_out` (`+5.0 ns` setup, `+6.7 ns` hold margin at 74.25 MHz against ADV7513's `1.7 ns / 0.0 ns` window).
- **`clk_0` (50 MHz always-on):** `ingrid_adv7513_i2c` runs 50 kHz open-drain I2C to ADV7513 (`0x39` / `0x72`). It is independent of `hdmi_soft_rst` so warm RISC-V core restarts never drop HDMI sync.

---

## 2. Cell Framebuffer Layout (`0x0002_8000..0x0002_FFFF`, 32 KiB)

- **Grid geometry:** `160 × 45` visible `8×16` cells (`160 × 8 = 1280`, `45 × 16 = 720`, exact fit) inside a power-of-two **`64` ring rows × `256`-cell stride** (`512 bytes/row`, `32,768 bytes` total).
- **Ring addressing:** Visible row `r ∈ [0, 44]` and column `c ∈ [0, 159]` map to:
  - Cell index: `cell_addr[13:0] = { (r + SCROLL_ROW)[5:0], c[7:0] }`
  - Core byte offset from `0x0002_8000`: `((r + SCROLL_ROW) & 0x3F) * 512 + c * 2`
- **16-bit VGA-compatible cell encoding (little-endian, 4 cells per 64-bit word):**
  - `[7:0]` `CHAR`: ASCII / CP437 glyph code
  - `[11:8]` `FG`: foreground palette index (`0..15`)
  - `[15:12]` `BG`: background palette index (`0..15`, or `[15]` blink + `[14:12]` BG when `CTRL.BLINK_EN = 1`)

---

## 3. Control & Status Registers (`0x0002_0400..0x0002_04FF`)

All CSRs are 64-bit on an 8-byte aligned grid (`build.py` `PlatformMapConfig` → `ingrid_hdmi_map_pkg.sv` / `ingrid_platform.zig` / `ingrid.dts`):

| Offset | Register | Access | Reset | Description |
|---:|---|---|---|---|
| `0x00` | `ID` | RO | `0x494E475248444D49` | ASCII `"INGRHDMI"` |
| `0x08` | `CAPS` | RO | `0x0000_0000_000D_0001` | `VERSION=1`, `HAS_CELL_RAM=1`, `HAS_DDR_FB=0`, `HAS_I2C_FSM=1`, `HAS_PALETTE_RW=1` |
| `0x10` | `GEOMETRY` | RO | `0x0040_0100_002D_00A0` | `COLS=160`, `ROWS=45`, `ROW_STRIDE=256`, `RING_ROWS=64` |
| `0x18` | `CTRL` | RW | `0x0D` | `[0]` `ENABLE` (`1`); `[1]` `BLANK`; `[2]` `AUTO_COMMIT` (`1`); `[3]` `TEST_PATTERN` (`1`); `[4]` `BLINK_EN`; `[5]` `HDMI_MODE` (`0`=DVI `0xAF=0x04`, `1`=HDMI `0xAF=0x06`); `[7:6]` reserved `MODE` |
| `0x20` | `SCROLL_ROW` | RW | `0` | `[5:0]` top ring row (`0..63`) |
| `0x28` | `CURSOR_POS` | RW | `0` | `[7:0]` `COL` (`0..159`), `[15:8]` `ROW` (`0..44`) |
| `0x30` | `CURSOR_SHAPE` | RW | `0x30F0E` | `[3:0]` `START` (`14`), `[11:8]` `END` (`15`), `[16]` `EN` (`1`), `[17]` `BLINK` (`1`) |
| `0x38` | `BORDER_RGB` | RW | `0` | `[23:0]` `{R, G, B}` |
| `0x40` | `COMMIT` | WO | `0` | `[0]` `LATCH` (arm VSYNC atomic shadow latch); `[1]` `I2C_REINIT` (re-run ADV7513 I2C table with current `CTRL.HDMI_MODE`) |
| `0x48` | `STATUS` | RO | — | `[0]` `VBLANK`, `[1]` `COMMIT_PENDING`, `[2]` `I2C_DONE`, `[3]` `HPD_DETECTED`, `[4]` `I2C_NACK_ERR`, `[5]` `PLL_LOCKED`, `[31:16]` `I2C_INIT_COUNT` |
| `0x50` | `FRAME_COUNT` | RO | `0` | Monotonic VSYNC counter |
| `0x58` | `IRQ_ENABLE` | RW | `0` | `[0]` `VSYNC`, `[1]` `COMMIT_DONE`, `[2]` `HPD_CHANGE` |
| `0x60` | `IRQ_PENDING` | RO | `0` | Sticky pending bits (`irq` → `ingrid_plic` Source `3`) |
| `0x68` | `IRQ_CLEAR` | W1C | `0` | Write-1-to-clear `[2:0]` |
| `0x70` | `FB_NEXT_BASE` | RO | `0` | Reserved for future DDR pixel framebuffer (Phase 2) |
| `0x78` | `FB_ACTIVE_BASE` | RO | `0` | Reserved for future DDR pixel framebuffer (Phase 2) |
| `0x80`–`0xF8` | `PALETTE[0..15]` | RW | VGA 16-color | `[23:0]` `{R, G, B}` per color index |

### Warm Core Restart Policy
`hdmi_soft_rst` (from `ingrid_spade_core_wrapper`) clears only `IRQ_ENABLE` and `IRQ_PENDING`. Display registers, Cell RAM contents, `hdmi_pll`, timing, and the ADV7513 I2C link stay live across `ingrid-hps core reboot`.

---

## 4. Customizing the Spade Character Renderer / Font

Edit `src/hdmi_font.spade` and/or `src/hdmi_pixel_gen.spade` (`ingrid_hdmi_pixel_gen`):
1. Keep the `#[no_mangle(all)]` port list unchanged so `ingrid_hdmi_wrapper.sv` and `soc_system.qsys` require zero structural edits.
2. Stage 0 outputs `cell_addr[13:0] = { (y[9:4] + scroll_row)[5:0], x[10:3] }` to Port B of the 32 KiB Cell RAM.
3. Stage 1 receives `cell_rdata[15:0]` one cycle later (`CHAR = [7:0]`, `FG = [11:8]`, `BG = [15:12]`) and currently looks up `font_pixel_8x8(ch_s1, glyph_x_s1, glyph_y_s1 >> 1)` combinationally in `src/hdmi_font.spade`.
4. To upgrade to a native 8×16 synchronous M10K Font ROM (e.g., full CP437 / box-drawing glyphs), replace `font_pixel_8x8` and add one extra pipeline register stage for `de`/`hs`/`vs`/`fg`/`bg`/`glyph_x`/`cursor_hit` to match the 1-cycle ROM read latency.
5. Rebuild via `uv run ingrid build spade` and `ninja -f build/build.ninja ghrd-bitstream-fast` (or `ghrd-bitstream`) — pure Spade edits skip `qsys-generate`.
