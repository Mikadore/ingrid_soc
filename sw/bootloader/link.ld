/* Bootloader link script: freestanding RV64 image in the 16 KiB boot region.
 *
 * INCLUDE pulls in the generated INGRID_* constants (build/generated/
 * ingrid_platform.ld, rendered from build.py by pybuild.mapgen).
 *
 * Layout: .text starts at INGRID_BOOT_BASE (byte address 0) with the reset
 * vector (.text.entry) first, so the raw objcopy binary starts with _start at
 * offset 0. .rodata, .data and .bss stay inside [INGRID_BOOT_BASE,
 * INGRID_BOOT_END); the 16 KiB limit is enforced by bin2hex.py --max-bytes
 * 0x4000 at conversion time.
 */
ENTRY(_start)
INCLUDE build/generated/ingrid_platform.ld

SECTIONS
{
  .text INGRID_BOOT_BASE :
  {
    *(.text.entry)          /* reset entry first: byte 0 is _start */
    *(.text*)
    *(.rodata*)
  }
  .data : { *(.data*) }
  .bss : { *(.bss*) *(COMMON) }
  _bootloader_end = .;
}
