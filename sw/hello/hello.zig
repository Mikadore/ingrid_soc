// sw/hello/hello.zig -- freestanding Zig RV32I hello smoke program.
//
// Targets the QEMU riscv32 "virt" board memory map so the ELF can be smoke-run
// under QEMU and linked unchanged for FPGA BRAM (base address is link-time).
// Preserves the RV32 hello behavior contract: prints a hello message over the
// virtual 16550 UART and writes 0x5555 to the SiFive test finisher at 0x100000
// so QEMU exits with code 0.

const UART_BASE: u32 = 0x10000000;
const TEST_PASS: u32 = 0x100000;

const UART_THR: *volatile u8 = @ptrFromInt(UART_BASE + 0x00);
const UART_IER: *volatile u8 = @ptrFromInt(UART_BASE + 0x01);
const UART_FCR: *volatile u8 = @ptrFromInt(UART_BASE + 0x02);
const UART_LCR: *volatile u8 = @ptrFromInt(UART_BASE + 0x03);
const UART_LSR: *volatile u8 = @ptrFromInt(UART_BASE + 0x05);
const TEST_FINISH: *volatile u32 = @ptrFromInt(TEST_PASS);

// Reset/entry at 0x80000000 (.text.entry): set stack top, call helloMain.
export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile (
        "la sp, _stack_top\n"
        ++ "call helloMain"
    );
}

inline fn uartInit() void {
    UART_IER.* = 0x00;
    UART_LCR.* = 0x03; // 8N1, DLAB off (divisor not needed for QEMU/emu)
    UART_FCR.* = 0x07; // enable + clear FIFOs
}

inline fn uartPutc(c: u8) void {
    while ((UART_LSR.* & 0x20) == 0) {}
    UART_THR.* = c;
}

inline fn uartPuts(bytes: []const u8) void {
    var index: usize = 0;
    while (index < bytes.len) {
        uartPutc(bytes[index]);
        index += 1;
    }
}

const message =
    "Hello from ingrid_soc_reborn RV32I bare metal!\n"
    ++ "compiled by Zig, running on QEMU virt\n";

export fn helloMain() callconv(.c) noreturn {
    uartInit();
    uartPuts(message);
    TEST_FINISH.* = 0x5555;
    while (true) {}
}
