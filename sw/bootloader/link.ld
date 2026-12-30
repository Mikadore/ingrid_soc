/* Bootloader link script: freestanding RV64 Zig image in the 16 KiB boot
 * region.
 *
 * INCLUDE pulls in generated INGRID_* constants (build/generated/
 * ingrid_platform.ld, rendered from build.py by pybuild.mapgen).
 * The Ninja link command runs from the repository root, so the INCLUDE path is
 * repo-relative. The image is linked at INGRID_BOOT_BASE (core byte address 0)
 * with _start in .text.entry first, so the raw objcopy binary starts at _start
 * offset 0. The direct-mode trap handler stays in its own 4-byte-aligned
 * .text.handler section; Zig helpers/constants follow in .text/.rodata/.data.
 * The 16 KiB limit is enforced by both bin2hex.py --max-bytes and the ELF map
 * limit in sw/tools/elf_views.py / check_rv64i.py.
 */
ENTRY(_start)
INCLUDE build/generated/ingrid_platform.ld

SECTIONS
{
  .text.entry INGRID_BOOT_BASE :
  {
    KEEP(*(.text.entry))
  }
  .text.handler :
  {
    KEEP(*(.text.handler))
  }
  .text :
  {
    *(.text)
    *(.text.*)
  }
  .rodata :
  {
    *(.rodata)
    *(.rodata.*)
    *(.srodata)
    *(.srodata.*)
  }
  .data :
  {
    *(.data)
    *(.data.*)
  }
  .sdata :
  {
    *(.sdata)
    *(.sdata.*)
  }
  ASSERT(SIZEOF(.data) == 0,
         "Zig bootloader .data must be empty (in-place BRAM warm restart has no ROM copy)")
  ASSERT(SIZEOF(.sdata) == 0,
         "Zig bootloader .sdata must be empty (in-place BRAM warm restart has no ROM copy)")
  .bss (NOLOAD) : ALIGN(8)
  {
    . = ALIGN(8);
    __bss_start = .;
    *(.bss)
    *(.bss.*)
    *(.sbss)
    *(.sbss.*)
    *(COMMON)
    . = ALIGN(8);
    __bss_end = .;
  }
  _bootloader_end = .;
  /* Reserve the top 2 KiB [0x3800, 0x4000) exclusively for boot & M-monitor stack. */
  ASSERT(_bootloader_end <= (INGRID_BOOT_END - 2048),
         "Zig bootloader + M-monitor exceeds 14 KiB (must preserve 2 KiB M-stack)")
  ASSERT(_bootloader_end <= INGRID_BOOT_END,
         "Zig bootloader exceeds INGRID_BOOT_END")
  /DISCARD/ :
  {
    *(.eh_frame*)
    *(.comment*)
    *(.note*)
  }
}
