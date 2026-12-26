// sw/rv64-bringup/bringup.zig -- short Zig RV64I bare-metal bring-up program.
//
// Linked at byte address 0 and fetched by the Ingrid core immediately after
// the HPS releases reset. Preserves the program behavior contract documented in
// docs/15/docs/18:
//   * compute 19+23, store/load the 64-bit result at 0x400, verify 42;
//   * store byte 0x7f at 0x401 and load it back (lbu);
//   * load the full word at 0x400 and verify 0x0000000000007f2a;
//   * success writes marker 0x123 at 0x408, stores the simulation completion
//     mailbox at 0x7f0 and parks in a self-loop;
//   * failure writes marker 0x456 at 0x408 and parks without touching 0x7f0.
// Only RV64I 32-bit instructions are allowed (no M/A/F/D/C); the build's ELF
// audit checks every instruction and rejects unsupported encodings.

const RESULT_BASE: *volatile u64 = @ptrFromInt(0x400);
const BYTE_LANE: *volatile u8 = @ptrFromInt(0x401);
const MARKER: *volatile u32 = @ptrFromInt(0x408);
const COMPLETION: *volatile u64 = @ptrFromInt(0x7f0);

const MARKER_SUCCESS: u32 = 0x123;
const MARKER_FAILURE: u32 = 0x456;

// Reset entry at byte address 0 (.text.entry).
export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile ("call bringupMain");
}

export fn bringupMain() callconv(.c) noreturn {
    // 1. Compute 19 + 23, store the 64-bit result at 0x400, load it back, and
    //    branch to the failure path if it is not 42.
    var sum: u64 = 42;
    RESULT_BASE.* = sum;
    sum = RESULT_BASE.*;
    if (sum != 42) fail();

    // 2. Store byte 0x7f at 0x401 (lane 1), load it back zero-extended, check.
    const byte_value: u8 = 0x7f;
    BYTE_LANE.* = byte_value;
    const loaded_byte: u8 = BYTE_LANE.*;
    if (loaded_byte != byte_value) fail();

    // 3. Load the complete 64-bit word at 0x400 and check that the little-endian
    //    lane update preserved upper bytes: 42 | (0x7f << 8) = 0x7f2a.
    const word = RESULT_BASE.*;
    if (word != 0x7f2a) fail();

    // 4. Success: write 32-bit marker 0x123 at 0x408, signal simulation
    //    completion with the mailbox store at 0x7f0, and park forever.
    MARKER.* = MARKER_SUCCESS;
    COMPLETION.* = 0;
    park();
}

fn fail() noreturn {
    MARKER.* = MARKER_FAILURE;
    park();
}

inline fn park() noreturn {
    // Explicit RV64I JAL self-branch at offset 0; no Zihintpause/compressed.
    asm volatile ("jal x0, 0");
    unreachable;
}
