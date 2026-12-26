/* Example-payload link script: freestanding RV64 Zig image in the payload region.
 *
 * INCLUDE pulls in generated INGRID_* constants (build/generated/
 * ingrid_platform.ld, rendered from build.py by pybuild.mapgen). The Ninja link
 * command runs from the repository root, so the INCLUDE path is repo-relative.
 * .text.entry places _start at INGRID_PAYLOAD_BASE (byte 0 of the raw image);
 * .text/.rodata/.data follow and .bss is NOLOAD inside the payload region. HPS
 * stages images only inside [INGRID_PAYLOAD_BASE, INGRID_PAYLOAD_END); link
 * ASSERT, ELF map limit and bin2hex --max-bytes enforce the 96 KiB limit.
 */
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
         "payload exceeds INGRID_PAYLOAD_END")
  /DISCARD/ :
  {
    *(.eh_frame*)
    *(.comment*)
    *(.note*)
  }
}
