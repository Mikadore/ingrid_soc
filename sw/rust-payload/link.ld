/* Rust-payload link script: freestanding RV64I image in the payload region.
 *
 * Cargo invokes rustc/the linker with the crate directory as its working
 * directory, so the INCLUDE path below is relative to sw/rust-payload/.
 * INCLUDE pulls in the generated INGRID_* constants
 * (build/generated/ingrid_platform.ld, rendered from build.py by
 * pybuild.mapgen).
 *
 * Layout: .text starts at INGRID_PAYLOAD_BASE with the startup entry
 * (.text.entry) first, so the raw objcopy binary starts with _start at
 * offset 0. .rodata and .data follow as file-backed sections; .bss is
 * NOLOAD inside the payload region and is cleared by _start before Rust
 * runs. _stack_top is the inherited boot handoff SP (BOOT_STACK_TOP).
 * The build's instruction audit rejects unsupported instructions and the
 * linked image must stay below INGRID_PAYLOAD_END (ASSERT here and the
 * payload-size check in sw/tools/check_rv64i.py).
 */
ENTRY(_start)
INCLUDE ../../build/generated/ingrid_platform.ld

SECTIONS
{
  .text INGRID_PAYLOAD_BASE :
  {
    KEEP(*(.text.entry))   /* _start at byte 0 of the raw image */
    *(.text .text.*)
  }
  .rodata : { *(.rodata .rodata.*) *(.srodata .srodata.*) }
  .data : { *(.data .data.*) *(.sdata .sdata.*) }
  . = ALIGN(8);
  .bss (NOLOAD) :
  {
    __bss_start = .;
    *(.bss .bss.*) *(.sbss .sbss.*) *(COMMON)
    . = ALIGN(8);
    __bss_end = .;
  }
  _stack_top = INGRID_BOOT_STACK_TOP;
  _payload_end = .;
  ASSERT(_payload_end <= INGRID_PAYLOAD_END,
         "Rust payload exceeds INGRID_PAYLOAD_END")
  /DISCARD/ :
  {
    *(.eh_frame*)
    *(.comment*)
    *(.riscv.attributes*)
    *(.note*)
  }
}
