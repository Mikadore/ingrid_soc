/* Minimal polled UART RX probe link script (payload region). */
ENTRY(_start)
INCLUDE build/generated/ingrid_platform.ld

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
  _stack_top = INGRID_BOOT_STACK_TOP;
  _payload_end = .;
  ASSERT(_payload_end <= INGRID_PAYLOAD_END,
         "uart-rx-probe exceeds INGRID_PAYLOAD_END")
  /DISCARD/ :
  {
    *(.eh_frame*)
    *(.comment*)
    *(.note*)
  }
}
