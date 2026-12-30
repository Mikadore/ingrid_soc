/* Zig U-mode + PMP smoke payload link script: freestanding RV64 image in the
 * payload region.
 *
 * INGRID_PAYLOAD_BASE places .text.entry at byte 0 of the raw image. The
 * M-mode .text.handler follows, then the dedicated .umode_text region whose
 * [__umode_text_start, __umode_text_end) span is configured as U-mode RX by
 * the payload's PMP setup. .umode_data is a dedicated M-zeroed region whose
 * [__umode_data_start, __umode_data_end) span is configured as U-mode RW.
 * .bss is NOLOAD inside the payload region and cleared by _start.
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
  .umode_text :
  {
    __umode_text_start = .;
    KEEP(*(.umode_text))
    . = ALIGN(4);
    __umode_text_end = .;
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
  .umode_data ALIGN(16) :
  {
    __umode_data_start = .;
    KEEP(*(.umode_data))
    . = ALIGN(16);
    __umode_data_end = .;
  }
  _stack_top = INGRID_BOOT_STACK_TOP;
  _payload_end = .;
  ASSERT(_payload_end <= INGRID_PAYLOAD_END,
         "U-mode payload exceeds INGRID_PAYLOAD_END")
  /DISCARD/ :
  {
    *(.eh_frame*)
    *(.comment*)
    *(.note*)
  }
}
