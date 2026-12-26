/* Zig UART-payload link script: freestanding RV64 image in the payload region.
 *
 * INCLUDE pulls in generated INGRID_* constants (build/generated/
 * ingrid_platform.ld, rendered from build.py by pybuild.mapgen). _start is in
 * .text.entry at INGRID_PAYLOAD_BASE (byte 0 of the raw image); the payload's
 * own trap handler stays in its own 4-byte-aligned .text.handler section.
 * .bss is NOLOAD inside the payload region and is cleared by _start before
 * payloadMain runs. The inherited stack top is BOOT_STACK_TOP; _payload_end and
 * the link ASSERT keep the image below INGRID_PAYLOAD_END.
 */
ENTRY(_start)
INCLUDE build/generated/ingrid_platform.ld

SECTIONS
{
  .text.entry INGRID_PAYLOAD_BASE :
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
    *(.sdata)
    *(.sdata.*)
  }
  .bss (NOLOAD) :
  {
    __bss_start = .;
    *(.bss)
    *(.bss.*)
    *(.sbss)
    *(.sbss.*)
    *(COMMON)
    . = ALIGN(8);
    __bss_end = .;
  }
  _stack_top = INGRID_BOOT_STACK_TOP;
  _payload_end = .;
  ASSERT(_payload_end <= INGRID_PAYLOAD_END,
         "UART payload exceeds INGRID_PAYLOAD_END")
  /DISCARD/ :
  {
    *(.eh_frame*)
    *(.comment*)
    *(.note*)
  }
}
