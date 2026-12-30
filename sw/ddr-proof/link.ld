/* DDR proof payload link script: >128 KiB freestanding RV64I Zig image in DDR.
 *
 * Proves DDR3 main memory beyond the former 96 KiB BRAM payload limit and
 * 128 KiB total BRAM:
 *   0x8000_0000  .text.entry / .text / .rodata
 *   0x8002_0000  .ddr_rodata (8 KiB deterministic table beyond 128 KiB)
 *   0x8002_2000  .ddr_high_text (executable probe beyond 128 KiB) + .data
 *   0x8002_3000+ .bss (32 KiB 4 KiB-aligned 8-bank buffer, NOLOAD)
 *   +8 KiB       .stack (DDR-private 16-byte-aligned stack, NOLOAD)
 */
ENTRY(_start)
INCLUDE build/generated/ingrid_platform.ld

_ddr_proof_stack_size = 8192;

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
  .ddr_rodata INGRID_PAYLOAD_BASE + 0x20000 : ALIGN(8)
  {
    _ddr_rodata_start = .;
    KEEP(*(.ddr_rodata))
    _ddr_rodata_end = .;
  }
  .ddr_high_text : ALIGN(4)
  {
    _ddr_high_text_start = .;
    KEEP(*(.ddr_high_text))
    . = ALIGN(4);
    _ddr_high_text_end = .;
  }
  .data : ALIGN(8)
  {
    *(.data)
    *(.data.*)
    *(.sdata)
    *(.sdata.*)
  }
  .bss (NOLOAD) : ALIGN(4096)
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
    _stack_bottom = .;
    . += _ddr_proof_stack_size;
    _stack_top = .;
  }
  _payload_end = _stack_top;
  ASSERT(SIZEOF(.ddr_rodata) >= 8192,
         "ddr-proof .ddr_rodata must contain the 8 KiB probe table")
  ASSERT(SIZEOF(.ddr_high_text) >= 4,
         "ddr-proof .ddr_high_text must contain highCodeProbe")
  ASSERT(_ddr_high_text_start >= INGRID_PAYLOAD_BASE + 0x22000,
         "ddr-proof .ddr_high_text must lie beyond 136 KiB into DDR")
  ASSERT((_stack_top % 16) == 0,
         "ddr-proof stack top must be 16-byte aligned")
  ASSERT(_payload_end <= INGRID_PAYLOAD_END,
         "ddr-proof exceeds INGRID_PAYLOAD_END")
  /DISCARD/ :
  {
    *(.eh_frame*)
    *(.comment*)
    *(.note*)
  }
}
