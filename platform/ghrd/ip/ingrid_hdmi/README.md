# `ingrid_hdmi` Platform Designer IP (Variable-Mode HDMI Framebuffer Shell)

Wraps the Spade variable-mode HDMI timing, CSR controller, 5-stage character
pixel generator, and mode-aware autonomous ADV7513 I2C initializer with
Cyclone V dual-clock M10K Cell and Video Font RAMs and source-synchronous
ADV7513 output registers.

- **Control CSRs (`s_ctrl`):** `0x0002_0400..0x0002_05FF` (512 B, 64-bit, `core_pll`; includes `MODE_TIMING_H/V/CONFIG/PRESET` at `0x100..0x118`).
- **Dynamic PLL Reconfig (`hdmi_pll_reconfig`):** `0x0002_0600..0x0002_06FF` (256 B, 32-bit `altera_pll_reconfig` on `clk_0` attached to Fractional-N `hdmi_pll`).
- **Video Font RAM (`s_font`):** `0x0002_4000..0x0002_4FFF` (4 KiB, 4 M10Ks,
  `256 × 16 × 8-bit` native `8×16` glyph bitmaps in VGA/PSF byte order;
  pre-initialized from `ingrid_hdmi_font.mif` at FPGA configuration and
  preserved across warm `soft_reset`).
- **Cell Framebuffer RAM (`s_fb`):** `0x0002_8000..0x0002_FFFF` (32 KiB,
  32 M10Ks, `64 × 256 × 16-bit`, dynamic visible `8×16` grid across 480p60 /
  SVGA / XGA / 720p60 / 1080p60 / custom modes).
- **Interrupt (`irq_sender`):** `ingrid_plic` Source `3` (`VSYNC`,
  `COMMIT_DONE`, `HPD_CHANGE`).
