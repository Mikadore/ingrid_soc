/* Ingrid Zig kernel link script (Milestone 1 baseline).
 *
 * Linked into the 96 KiB payload region [INGRID_PAYLOAD_BASE, INGRID_PAYLOAD_END)
 * staged by HPS and jumped to by the resident bootloader at 0x0000..0x3FFF.
 *
 * The kernel allocates its own 16-byte-aligned stack strictly inside the
 * payload region so [0x0000, 0x4000) (the resident bootloader) is never
 * touched, keeping repeatable warm restarts intact.
 */
ENTRY(_start)
INCLUDE ../build/generated/ingrid_platform.ld

SECTIONS
{
  .text.entry INGRID_PAYLOAD_BASE :
  {
    KEEP(*(.text.entry))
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
    *(.sdata)
    *(.sdata.*)
  }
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
  .stack (NOLOAD) : ALIGN(16)
  {
    . = ALIGN(16);
    _kernel_stack_bottom = .;
    . += 4096;
    . = ALIGN(16);
    _kernel_stack_top = .;
  }
  _kernel_end = .;
  ASSERT(_kernel_end <= INGRID_PAYLOAD_END,
         "Ingrid kernel exceeds INGRID_PAYLOAD_END")
  /DISCARD/ :
  {
    *(.eh_frame*)
    *(.comment*)
    *(.note*)
  }
}
