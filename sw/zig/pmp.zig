// sw/zig/pmp.zig -- RV64 PMP CSR definitions, encodings and access helpers.
//
// This milestone implements eight PMP entries in M-mode:
//   pmpcfg0 (0x3A0) holds cfg bytes for entries 0..7;
//   pmpaddr0..pmpaddr7 (0x3B0..0x3B7) hold physical address bits [31:2] in
//   bits [29:0] (G=0, 4-byte minimum granule, ADDR_WIDTH=32 WARL mask).
// Only pmpcfg0 exists (entries 0..7); pmpcfg1..3 are not implemented.
// Address modes are OFF=0, TOR=1, NA4=2, NAPOT=3; cfg byte bits are
// L[7], A[4:3], X[2], W[1], R[0]. Reserved R=0,W=1 normalizes to R=W=0.
// PMP confines only the RV64IM core Avalon-MM master, not the HPS path.

pub const cfg0_csr: u12 = 0x3A0;
pub const addr0_csr: u12 = 0x3B0;
pub const num_entries: usize = 8;
pub const addr_mask: u64 = 0x3FFFFFFF;

pub const mode_off: u8 = 0;
pub const mode_tor: u8 = 1;
pub const mode_na4: u8 = 2;
pub const mode_napot: u8 = 3;

pub const cfg_r: u8 = 1 << 0;
pub const cfg_w: u8 = 1 << 1;
pub const cfg_x: u8 = 1 << 2;
pub const cfg_lock: u8 = 1 << 7;

pub fn cfgByte(
    mode: u8,
    r: bool,
    w: bool,
    x: bool,
    lock: bool,
) u8 {
    var value: u8 = (mode & 3) << 3;
    if (r) value |= cfg_r;
    if (w) value |= cfg_w;
    if (x) value |= cfg_x;
    if (lock) value |= cfg_lock;
    return value;
}

/// pmpaddr encoding for a TOR boundary / NA4 base at a byte address.
pub fn byteAddressToPmpaddr(address: u64) u64 {
    return (address >> 2) & addr_mask;
}

/// pmpaddr encoding for a naturally aligned power-of-two NAPOT region.
/// `size` must be a power of two >= 8 bytes (G=0 min granule).
pub fn napotAddr(base: u64, size: u64) u64 {
    return ((base >> 2) | ((size >> 3) - 1)) & addr_mask;
}

pub inline fn readPmpcfg0() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], pmpcfg0" : [out] "=r" (out));
    return out;
}

pub inline fn writePmpcfg0(value: u64) void {
    asm volatile ("csrw pmpcfg0, %[value]" : : [value] "r" (value));
}

pub inline fn readPmpaddr(index: u3) u64 {
    var out: u64 = undefined;
    switch (index) {
        0 => asm volatile ("csrr %[out], pmpaddr0" : [out] "=r" (out)),
        1 => asm volatile ("csrr %[out], pmpaddr1" : [out] "=r" (out)),
        2 => asm volatile ("csrr %[out], pmpaddr2" : [out] "=r" (out)),
        3 => asm volatile ("csrr %[out], pmpaddr3" : [out] "=r" (out)),
        4 => asm volatile ("csrr %[out], pmpaddr4" : [out] "=r" (out)),
        5 => asm volatile ("csrr %[out], pmpaddr5" : [out] "=r" (out)),
        6 => asm volatile ("csrr %[out], pmpaddr6" : [out] "=r" (out)),
        7 => asm volatile ("csrr %[out], pmpaddr7" : [out] "=r" (out)),
    }
    return out;
}

pub inline fn writePmpaddr(index: u3, value: u64) void {
    switch (index) {
        0 => asm volatile ("csrw pmpaddr0, %[value]" : : [value] "r" (value)),
        1 => asm volatile ("csrw pmpaddr1, %[value]" : : [value] "r" (value)),
        2 => asm volatile ("csrw pmpaddr2, %[value]" : : [value] "r" (value)),
        3 => asm volatile ("csrw pmpaddr3, %[value]" : : [value] "r" (value)),
        4 => asm volatile ("csrw pmpaddr4, %[value]" : : [value] "r" (value)),
        5 => asm volatile ("csrw pmpaddr5, %[value]" : : [value] "r" (value)),
        6 => asm volatile ("csrw pmpaddr6, %[value]" : : [value] "r" (value)),
        7 => asm volatile ("csrw pmpaddr7, %[value]" : : [value] "r" (value)),
    }
}
