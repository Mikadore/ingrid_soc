# SCAFFOLD placeholder replaced by the payload workstream (sw/payload).
# Minimal freestanding RV64 image so the Ninja manifest loads during bring-up.
    .section .text.entry
    .globl _start
_start:
    j _start
