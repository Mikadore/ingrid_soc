# `ingrid_hdmi` Platform Designer IP (720p60 Framebuffer Shell)

Wraps the Spade HDMI timing, CSR controller, pixel-generation hook, and
autonomous ADV7513 I2C initializer with Cyclone V dual-clock M10K cell storage
and source-synchronous ADV7513 output registers.

- **Control CSRs (`s_ctrl`):** `0x0002_0400..0x0002_04FF` (64-bit, `core_pll`).
- **Cell Framebuffer RAM (`s_fb`):** `0x0002_8000..0x0002_FFFF` (32 KiB,
  `64 × 256 × 16-bit`, `160 × 45` visible `8×16` cells at 720p60).
- **Interrupt (`irq_sender`):** `ingrid_plic` Source `3` (`VSYNC`,
  `COMMIT_DONE`, `HPD_CHANGE`).
- **Character-Rendering Hook:** Implement your Spade font ROM and glyph
  renderer inside `src/hdmi_pixel_gen.spade` without modifying QSys or this
  wrapper.
