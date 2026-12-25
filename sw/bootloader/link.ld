/* SCAFFOLD placeholder replaced by the bootloader workstream. */
ENTRY(_start)
INCLUDE build/generated/ingrid_platform.ld

SECTIONS
{
  .text INGRID_BOOT_BASE :
  {
    *(.text.entry)
    *(.text*)
    *(.rodata*)
  }
  .data : { *(.data*) }
  .bss : { *(.bss*) *(COMMON) }
  _bootloader_end = .;
}
