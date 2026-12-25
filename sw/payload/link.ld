/* SCAFFOLD placeholder replaced by the payload workstream. */
ENTRY(_start)
INCLUDE build/generated/ingrid_platform.ld

SECTIONS
{
  .text INGRID_PAYLOAD_BASE :
  {
    *(.text.entry)
    *(.text*)
    *(.rodata*)
  }
  .data : { *(.data*) }
  .bss : { *(.bss*) *(COMMON) }
  _payload_end = .;
}
