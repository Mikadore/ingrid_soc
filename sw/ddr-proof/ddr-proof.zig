// sw/ddr-proof/ddr-proof.zig -- >128 KiB production core-to-DDR3 diagnostic & proof payload.
//
// Proves end-to-end execution and full 64 MiB DDR3 integrity well beyond the
// former 96 KiB BRAM payload limit and 128 KiB total BRAM:
//   * Stage 1..3: live low PC (0x8000_0xxx) + low-window read (0x8000_0000),
//     high PC (>128 KiB at 0x8002_2000), and DDR-private 8 KiB stack pointer;
//   * Stage 4..5: 8 KiB .ddr_rodata checksum + initialized .data mutation;
//   * Stage 6..7: 32 KiB 4 KiB-aligned .bss zeroing + all 8 Cyclone V SDRAM
//     banks (addr[14:12]=0..7) x 4 64-bit lanes of each 256-bit beat with
//     64/32/16/8-bit signed/unsigned loads & stores (ld/sd, lw/lwu/sw low &
//     high halves, lh/lhu/sh, lb/lbu/sb across all 8 byte lanes);
//   * Stage 8: mapped region boundaries -- first scratch line (0x8004_0000)
//     and exact last 32-byte line (0x83FF_FFE0..0x83FF_FFFF), last valid
//     64-bit word (0x83FF_FFF8), and last valid byte (0x83FF_FFFF);
//   * Stage 9: full 64 MiB address-bit aliasing sweep across A[25:5] (writes
//     unique address-derived 64-bit patterns to all 23 probe addresses first,
//     then reads all back to catch any missing/shorted/aliased address line);
//   * Stage 10: BRAM/DDR separation -- writes distinct patterns at DDR
//     0x8004_0000, 0x8004_4000, 0x8004_4040 (matching low 15 bits of BRAM
//     boot/handoff/result) and verifies BRAM 0x0000, 0x4000, 0x4040 untouched;
//   * Stage 11: out-of-window isolation -- reads 0x8400_0000 (must return 0
//     and latch CACHE_CTRL.STATUS.ERR_UNMAPPED), then W1C-clears ERR_UNMAPPED
//     so STATUS finishes cleanly error-free;
//   * Failure reporting: on ANY mismatch writes magic "INGRDERR"
//     (0x5252454452474E49) + stage/addr/expected/observed into BRAM RESULT,
//     prints a structured diagnostic over polled UART (0x0002_0100), rings
//     HPS_NOTIFY, and parks in WFI;
//   * Pass reporting: preserves all RESULT+0x00..+0x38 fields (`INGRIDOK`,
//     COUNTER, low_pc, high_pc, live_sp, rodata_sum, span_bytes, cache_caps),
//     emits compact `DDR_PROOF PASS\r\n` over UART, rings HPS_NOTIFY, and
//     increments RESULT.COUNTER forever.
//
// Strictly pure RV64I + Zicsr (no M/A/F/D/C instructions, no div/mul).

const firmware = @import("firmware");
const arch = firmware.arch;
const cache_ctrl = firmware.cache_ctrl;
const evidence = firmware.evidence;
const mailbox = firmware.mailbox;
const mmio = firmware.mmio;
const platform = firmware.platform;
const uart = firmware.uart;

extern const _payload_base: u8;
extern const _payload_end: u8;

/// Distinct BRAM RESULT failure magic ("INGRDERR" little-endian).
const ddr_fail_magic: u64 = 0x5252_4544_5247_4E49;

const pad_words_count: usize = 1024; // 8 KiB at 0x8002_0000..0x8002_2000

inline fn padWord(i: usize) u64 {
    const idx: u64 = @intCast(i);
    return 0xD00D_0000_0000_5A00 ^ (idx << 16) ^ (idx << 40) ^ (idx +% 0x3C);
}

export const ddr_rodata_pad: [pad_words_count]u64 align(8) linksection(".ddr_rodata") = blk: {
    @setEvalBranchQuota(10_000);
    var arr: [pad_words_count]u64 = undefined;
    for (0..pad_words_count) |i| {
        arr[i] = padWord(i);
    }
    break :blk arr;
};

const expected_rodata_checksum: u64 = blk: {
    @setEvalBranchQuota(10_000);
    var acc: u64 = 0x1357_9BDF_2468_ACE0;
    for (0..pad_words_count) |i| {
        acc = (acc +% padWord(i)) ^ (acc >> 7);
    }
    break :blk acc;
};

// Initialized writable .data placed beyond 128 KiB.
export var ddr_init_data: [4]u64 align(8) = .{
    0x1111_2222_3333_4444,
    0x5555_6666_7777_8888,
    0x9999_AAAA_BBBB_CCCC,
    0xDDDD_EEEE_FFFF_0001,
};

// 32 KiB 4 KiB-aligned .bss buffer spanning all 8 Cyclone V SDRAM banks
// (addr[14:12] = 0..7 at 4 KiB stride).
export var ddr_bank_buf: [8][512]u64 align(4096) = @splat(@splat(0));

// Scratch base well above _payload_end (~0x8002_D000) for boundary, aliasing,
// and BRAM/DDR separation probes across [0x8004_0000, 0x8400_0000).
const scratch_base: u64 = platform.ddr_core_base + 0x0004_0000;

// 23 unique DDR offsets covering every address bit A[25:5] across the full
// 64 MiB window plus the exact last 32-byte line and last valid 64-bit word.
const alias_offsets = [_]u64{
    0x0004_0000, // base scratch (A18)
    0x0004_0020, // +A5 (next 256-bit DDR line)
    0x0004_0040, // +A6
    0x0004_0080, // +A7
    0x0004_0100, // +A8
    0x0004_0200, // +A9
    0x0004_0400, // +A10
    0x0004_0800, // +A11
    0x0004_1000, // +A12 (bank bit 0)
    0x0004_2000, // +A13 (bank bit 1)
    0x0004_4000, // +A14 (bank bit 2)
    0x0004_8000, // +A15
    0x0005_0000, // +A16
    0x0006_0000, // +A17
    0x0008_0000, // A19 (512 KiB)
    0x0010_0000, // A20 (1 MiB)
    0x0020_0000, // A21 (2 MiB)
    0x0040_0000, // A22 (4 MiB)
    0x0080_0000, // A23 (8 MiB)
    0x0100_0000, // A24 (16 MiB)
    0x0200_0000, // A25 (32 MiB)
    0x03FF_FFE0, // exact last 32-byte line start
    0x03FF_FFF8, // exact last 64-bit word of 64 MiB window
};

const startup_asm =
    "la sp, _stack_top\n"
    ++ "la t0, __bss_start\n"
    ++ "la t1, __bss_end\n"
    ++ "1:\n"
    ++ "bgeu t0, t1, 2f\n"
    ++ "sd zero, 0(t0)\n"
    ++ "addi t0, t0, 8\n"
    ++ "j 1b\n"
    ++ "2:\n"
    ++ "call ddrProofMain";

export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile (startup_asm);
}

// Placed past 0x8002_2000 (> 128 KiB into DDR) to prove high-offset fetch.
export fn highCodeProbe() linksection(".ddr_high_text") callconv(.c) u64 {
    return arch.currentPc();
}

noinline fn uartWriteHex64(val: u64) void {
    const hex = "0123456789abcdef";
    uart.writeBytes("0x");
    var shift: u6 = 60;
    while (true) {
        const nib: usize = @intCast((val >> shift) & 0xF);
        uart.writeByte(hex[nib]);
        if (shift == 0) break;
        shift -= 4;
    }
}

/// Structured diagnostic failure handler:
///   RESULT+0x00 = "INGRDERR" (0x5252454452474E49) (written LAST)
///   RESULT+0x08 = stage_id
///   RESULT+0x10 = failing_addr (core address)
///   RESULT+0x18 = expected
///   RESULT+0x20 = observed
noinline fn failDetail(stage: u64, addr: u64, expected: u64, observed: u64) noreturn {
    mmio.write64(platform.result.base + 0x10, addr);
    mmio.write64(platform.result.base + 0x18, expected);
    mmio.write64(platform.result.base + 0x20, observed);
    evidence.writeResultCounter(stage);
    evidence.writeResultMagic(ddr_fail_magic);

    uart.writeBytes("DDR_PROOF FAIL stage=");
    uartWriteHex64(stage);
    uart.writeBytes(" addr=");
    uartWriteHex64(addr);
    uart.writeBytes(" exp=");
    uartWriteHex64(expected);
    uart.writeBytes(" obs=");
    uartWriteHex64(observed);
    uart.writeBytes("\r\n");

    mailbox.notifyHps();
    arch.sleepForever();
}

inline fn inDdr(addr: u64) bool {
    return addr >= platform.ddr_core_base and addr < platform.ddr_core_end;
}

inline fn addrPattern(addr: u64) u64 {
    const lo = (addr ^ 0x5A5A_A5A5) & 0xFFFF_FFFF;
    const hi = ((addr +% 0x1357_9BDF) ^ (addr >> 5)) & 0xFFFF_FFFF;
    return lo | (hi << 32);
}

inline fn readU8(addr: u64) u8 {
    return @as(*volatile u8, @ptrFromInt(addr)).*;
}

inline fn readI8(addr: u64) i8 {
    return @as(*volatile i8, @ptrFromInt(addr)).*;
}

inline fn readU16(addr: u64) u16 {
    return @as(*volatile u16, @ptrFromInt(addr)).*;
}

inline fn readI16(addr: u64) i16 {
    return @as(*volatile i16, @ptrFromInt(addr)).*;
}

inline fn writeU16(addr: u64, val: u16) void {
    @as(*volatile u16, @ptrFromInt(addr)).* = val;
}

inline fn readI32(addr: u64) i32 {
    return @as(*volatile i32, @ptrFromInt(addr)).*;
}

inline fn read64AllowZero(addr: u64) u64 {
    return asm volatile ("ld %[val], 0(%[addr])"
        : [val] "=r" (-> u64),
        : [addr] "r" (addr),
        : .{ .memory = true }
    );
}

export fn ddrProofMain() callconv(.c) noreturn {
    uart.initPolled();

    // Stage 1: Verify live low PC, non-zero first DDR word (0x8000_0000).
    const low_pc = arch.currentPc();
    if (!inDdr(low_pc)) failDetail(1, low_pc, platform.ddr_core_base, low_pc);
    const first_word = mmio.read64(platform.ddr_core_base);
    if (first_word == 0) failDetail(1, platform.ddr_core_base, 1, first_word);

    // Stage 2: Verify high PC (> 128 KiB at 0x8002_2000).
    const high_pc = @call(.never_inline, highCodeProbe, .{});
    if (high_pc < platform.ddr_core_base + 0x20000 or high_pc >= platform.ddr_core_end) {
        failDetail(2, high_pc, platform.ddr_core_base + 0x22000, high_pc);
    }

    // Stage 3: Verify DDR stack pointer.
    const live_sp = arch.readSp();
    if (live_sp < platform.ddr_core_base + 0x20000 or live_sp > platform.ddr_core_end) {
        failDetail(3, live_sp, platform.ddr_core_base + 0x20000, live_sp);
    }

    // Stage 4: Checksum 8 KiB .ddr_rodata table living beyond 128 KiB.
    var rodata_sum: u64 = 0x1357_9BDF_2468_ACE0;
    const rodata_ptr: [*]const volatile u64 = @ptrCast(&ddr_rodata_pad);
    var i: usize = 0;
    while (i < pad_words_count) : (i += 1) {
        const w = rodata_ptr[i];
        rodata_sum = (rodata_sum +% w) ^ (rodata_sum >> 7);
    }
    if (rodata_sum != expected_rodata_checksum) {
        failDetail(4, @intFromPtr(&ddr_rodata_pad), expected_rodata_checksum, rodata_sum);
    }

    // Stage 5: Verify initialized .data beyond 128 KiB and mutate via byte store.
    const data_ptr: [*]volatile u64 = @ptrCast(&ddr_init_data);
    const data_exp = [4]u64{
        0x1111_2222_3333_4444,
        0x5555_6666_7777_8888,
        0x9999_AAAA_BBBB_CCCC,
        0xDDDD_EEEE_FFFF_0001,
    };
    for (0..4) |idx| {
        const obs = data_ptr[idx];
        if (obs != data_exp[idx]) {
            failDetail(5, @intFromPtr(&ddr_init_data[idx]), data_exp[idx], obs);
        }
    }
    const data_byte1: *volatile u8 = @ptrFromInt(@intFromPtr(&ddr_init_data[0]) + 1);
    data_byte1.* = 0xEE;
    const mutated = data_ptr[0];
    if (mutated != 0x1111_2222_3333_EE44) {
        failDetail(5, @intFromPtr(&ddr_init_data[0]), 0x1111_2222_3333_EE44, mutated);
    }

    // Stage 6 & 7: Verify DDR .bss zeroing and exercise all 8 SDRAM banks x 4
    // 64-bit lanes of a 256-bit beat with 64/32/16/8-bit signed/unsigned accesses
    // across all 8 byte lanes and both low/high 32-bit halves.
    var bank: usize = 0;
    while (bank < 8) : (bank += 1) {
        const bank_base = @intFromPtr(&ddr_bank_buf[bank][0]);
        if (!inDdr(bank_base)) failDetail(6, bank_base, platform.ddr_core_base, bank_base);
        var lane: usize = 0;
        while (lane < 4) : (lane += 1) {
            const word_addr = bank_base + (lane << 3);
            const z = mmio.read64(word_addr);
            if (z != 0) failDetail(6, word_addr, 0, z);
            const b_tag: u64 = @intCast(bank);
            const l_tag: u64 = @intCast(lane);
            const seed: u64 = 0xA000_0000_0000_0081 | (b_tag << 48) | (l_tag << 40);
            mmio.write64(word_addr, seed);
            // Update every byte/half/word lane (low & high 32-bit halves):
            // byte0 = 0x81 (tests signed lb!), byte1 = 0x50+tag, half[3:2] = 0xBEE0+tag,
            // hi32[7:4] = 0xCAFE_0000 + (bank<<8) + lane (tests signed lw & unsigned lwu!).
            const tag: u64 = (b_tag << 2) | l_tag;
            mmio.write8(word_addr + 1, @truncate(0x50 +% tag));
            writeU16(word_addr + 2, @truncate(0xBEE0 +% tag));
            mmio.write32(word_addr + 4, @truncate(0xCAFE_0000 +% (b_tag << 8) +% l_tag));
        }
    }

    bank = 0;
    while (bank < 8) : (bank += 1) {
        const bank_base = @intFromPtr(&ddr_bank_buf[bank][0]);
        var lane: usize = 0;
        while (lane < 4) : (lane += 1) {
            const word_addr = bank_base + (lane << 3);
            const b_u64: u64 = @intCast(bank);
            const l_u64: u64 = @intCast(lane);
            const tag: u64 = (b_u64 << 2) | l_u64;
            const b1: u64 = (0x50 +% tag) & 0xFF;
            const h2: u64 = (0xBEE0 +% tag) & 0xFFFF;
            const w4: u64 = (0xCAFE_0000 +% (b_u64 << 8) +% l_u64) & 0xFFFF_FFFF;
            const expected: u64 = 0x81 | (b1 << 8) | (h2 << 16) | (w4 << 32);
            const obs64 = mmio.read64(word_addr);
            if (obs64 != expected) failDetail(7, word_addr, expected, obs64);

            // Verify 32-bit low & high reads (`lwu` zero-extended to u64 & sign-extended `lw`).
            const obs_lo32: u64 = mmio.read32(word_addr);
            const exp_lo32: u64 = expected & 0xFFFF_FFFF;
            if (obs_lo32 != exp_lo32) failDetail(7, word_addr, exp_lo32, obs_lo32);
            const obs_hi32: u64 = mmio.read32(word_addr + 4);
            if (obs_hi32 != w4) failDetail(7, word_addr + 4, w4, obs_hi32);
            const obs_hi32_s: i64 = @as(i64, readI32(word_addr + 4));
            const exp_hi32_s: i64 = @as(i64, @as(i32, @bitCast(@as(u32, @truncate(w4)))));
            if (obs_hi32_s != exp_hi32_s) {
                failDetail(7, word_addr + 4, @bitCast(exp_hi32_s), @bitCast(obs_hi32_s));
            }

            // Verify 16-bit (`lhu` & `lh`) and all 8 individual byte lanes (`lbu` & `lb`).
            const obs_h2 = readU16(word_addr + 2);
            if (obs_h2 != @as(u16, @truncate(h2))) failDetail(7, word_addr + 2, h2, obs_h2);
            const obs_h2_s: i64 = @as(i64, readI16(word_addr + 2));
            const exp_h2_s: i64 = @as(i64, @as(i16, @bitCast(@as(u16, @truncate(h2)))));
            if (obs_h2_s != exp_h2_s) {
                failDetail(7, word_addr + 2, @bitCast(exp_h2_s), @bitCast(obs_h2_s));
            }
            const obs_b0_s: i64 = @as(i64, readI8(word_addr));
            if (obs_b0_s != -127) failDetail(7, word_addr, @bitCast(@as(i64, -127)), @bitCast(obs_b0_s));
            var bl: usize = 0;
            while (bl < 8) : (bl += 1) {
                const shift: u6 = @intCast(bl << 3);
                const exp_b: u8 = @truncate(expected >> shift);
                const obs_b = readU8(word_addr + bl);
                if (obs_b != exp_b) failDetail(7, word_addr + bl, exp_b, obs_b);
            }
        }
    }

    // Stage 8: Mapped region boundaries -- first scratch 32 B line (0x8004_0000)
    // and exact last 32 B line (0x83FF_FFE0..0x83FF_FFFF) + last word (0x83FF_FFF8)
    // + exact last valid byte (0x83FF_FFFF) using 64/32/8-bit accesses.
    const last_line: u64 = platform.ddr_core_end - 32; // 0x83FF_FFE0
    const last_word: u64 = platform.ddr_core_end - 8; // 0x83FF_FFF8
    const last_byte: u64 = platform.ddr_core_end - 1; // 0x83FF_FFFF
    for (0..4) |w_idx| {
        const off: u64 = @as(u64, @intCast(w_idx)) << 3;
        mmio.write64(scratch_base + off, addrPattern(scratch_base + off));
        mmio.write64(last_line + off, addrPattern(last_line + off));
    }
    for (0..4) |w_idx| {
        const off: u64 = @as(u64, @intCast(w_idx)) << 3;
        const a0 = scratch_base + off;
        const o0 = mmio.read64(a0);
        if (o0 != addrPattern(a0)) failDetail(8, a0, addrPattern(a0), o0);
        const a1 = last_line + off;
        const o1 = mmio.read64(a1);
        if (o1 != addrPattern(a1)) failDetail(8, a1, addrPattern(a1), o1);
    }
    // 32-bit low/high and 8-bit last-byte mutation on exact top word 0x83FF_FFF8.
    mmio.write32(last_word, 0x1234_5678);
    mmio.write32(last_word + 4, 0x9ABC_DEF0);
    mmio.write8(last_byte, 0xA5);
    const top_exp: u64 = 0xA5BC_DEF0_1234_5678;
    const top_obs = mmio.read64(last_word);
    if (top_obs != top_exp) failDetail(8, last_word, top_exp, top_obs);
    if (readU8(last_byte) != 0xA5) failDetail(8, last_byte, 0xA5, readU8(last_byte));

    // Stage 9: Full 64 MiB address-bit aliasing sweep across A[25:5].
    // Write ALL 23 probe addresses FIRST, then read ALL back so any missing
    // or shorted address line causes an immediate mismatch.
    for (alias_offsets) |off| {
        const addr = platform.ddr_core_base + off;
        mmio.write64(addr, addrPattern(addr));
    }
    for (alias_offsets) |off| {
        const addr = platform.ddr_core_base + off;
        const exp = addrPattern(addr);
        const obs = mmio.read64(addr);
        if (obs != exp) failDetail(9, addr, exp, obs);
    }

    // Stage 10: BRAM/DDR separation -- write distinct patterns to DDR offsets
    // sharing low 15 bits with BRAM boot (0x0000), handoff (0x4000), and
    // result (0x4040), verifying both DDR values and untouched BRAM contents.
    const bram_boot0_before = read64AllowZero(platform.boot_base);
    const bram_ho_before = mmio.read64(platform.handoff.base);
    const bram_res_before = mmio.read64(platform.result.base);
    const ddr_alias_boot: u64 = scratch_base; // 0x8004_0000 -> low15 == 0x0000
    const ddr_alias_ho: u64 = scratch_base + platform.handoff.base; // 0x8004_4000 -> low15 == 0x4000
    const ddr_alias_res: u64 = scratch_base + platform.result.base; // 0x8004_4040 -> low15 == 0x4040
    const sep0: u64 = 0x5EED_0000_B007_CAFE;
    const sep1: u64 = 0x5EED_4000_DEAD_BEEF;
    const sep2: u64 = 0x5EED_4040_F00D_FACE;
    mmio.write64(ddr_alias_boot, sep0);
    mmio.write64(ddr_alias_ho, sep1);
    mmio.write64(ddr_alias_res, sep2);
    if (mmio.read64(ddr_alias_boot) != sep0) failDetail(10, ddr_alias_boot, sep0, mmio.read64(ddr_alias_boot));
    if (mmio.read64(ddr_alias_ho) != sep1) failDetail(10, ddr_alias_ho, sep1, mmio.read64(ddr_alias_ho));
    if (mmio.read64(ddr_alias_res) != sep2) failDetail(10, ddr_alias_res, sep2, mmio.read64(ddr_alias_res));
    const bram_boot0_after = read64AllowZero(platform.boot_base);
    if (bram_boot0_after != bram_boot0_before) {
        failDetail(10, platform.boot_base, bram_boot0_before, bram_boot0_after);
    }
    if (mmio.read64(platform.handoff.base) != bram_ho_before or bram_ho_before != platform.handoff.magic) {
        failDetail(10, platform.handoff.base, platform.handoff.magic, mmio.read64(platform.handoff.base));
    }
    if (mmio.read64(platform.result.base) != bram_res_before) {
        failDetail(10, platform.result.base, bram_res_before, mmio.read64(platform.result.base));
    }

    // Stage 11: Out-of-window isolation (0x8400_0000 read -> 0 + ERR_UNMAPPED),
    // then clear ERR_UNMAPPED via W1C so CACHE_CTRL.STATUS finishes error-free.
    const unmapped_mask = platform.cache_ctrl.status_err_unmapped_mask;
    cache_ctrl.clearErrors(platform.cache_ctrl.err_clear_err_unmapped_mask);
    const unmapped_val = mmio.read64(platform.ddr_core_end); // 0x8400_0000
    if (unmapped_val != 0) failDetail(11, platform.ddr_core_end, 0, unmapped_val);
    const st_after = cache_ctrl.readStatus();
    if ((st_after & unmapped_mask) == 0) {
        failDetail(11, platform.cache_ctrl.base + platform.cache_ctrl.status, unmapped_mask, st_after);
    }
    cache_ctrl.clearErrors(platform.cache_ctrl.err_clear_err_unmapped_mask);
    const st_cleared = cache_ctrl.readStatus();
    if ((st_cleared & unmapped_mask) != 0) {
        failDetail(11, platform.cache_ctrl.base + platform.cache_ctrl.status, 0, st_cleared);
    }

    // Read core-side ingrid_cache_ctrl CAPS register (0x0002_0308).
    const cache_caps = cache_ctrl.readCaps();
    const span_bytes: u64 = @intFromPtr(&_payload_end) - @intFromPtr(&_payload_base);

    // Publish full DDR proof record in BRAM RESULT (0x4040..0x407F).
    // Hardware wrapper auto-drains all 8 dirty DDR banks before these BRAM
    // writes commit. Write MAGIC LAST so any reader seeing INGRIDOK observes
    // every DDR evidence field already committed.
    mmio.write64(platform.result.base + 0x10, low_pc);
    mmio.write64(platform.result.base + 0x18, high_pc);
    mmio.write64(platform.result.base + 0x20, live_sp);
    mmio.write64(platform.result.base + 0x28, rodata_sum);
    mmio.write64(platform.result.base + 0x30, span_bytes);
    mmio.write64(platform.result.base + 0x38, cache_caps);
    evidence.writeResultCounter(1);
    evidence.writeResultMagicDefault();

    // Compact 16-byte pass line fits in the hardware UART TX FIFO without stall.
    uart.writeBytes("DDR_PROOF PASS\r\n");
    mailbox.notifyHps();

    var counter: u64 = 1;
    while (true) {
        counter +%= 1;
        evidence.writeResultCounter(counter);
    }
}
