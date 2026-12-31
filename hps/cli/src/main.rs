//! Thin first client of the `ingrid-hps` boundary library.
//!
//! Argument parsing is `clap`; diagnostics are routed through `tracing`.
//! All Linux UIO/`/dev/mem`/FPGA-manager mechanics and protocol behavior live
//! behind the library API, so this binary only parses arguments and prints
//! typed results returned by `IngridHps`.

use clap::{Parser, Subcommand};
use std::time::Duration;

use ingrid_hps::error::{
    BootError, BramError, CacheCtrlError, DdrError, GhrdError, HpsError, IpcError, MailboxError,
    UioError, WaitError,
};
use ingrid_hps::platform;
use ingrid_hps::{
    AccessWidth, BootMode, BootRunOptions, BoundaryConfig, BramSelector, CacheErrorMask,
    CacheStatus, CoreRebootOptions, CoreRestartOptions, CoreResult, DdrAccessMode, DdrSelector,
    DdrTransport, IngridHps, KernelIpcVersion, M2sHeader, MboxInfo, OpenSbiImages,
    RebootPayloadSource, RestartStatus, UioIrqControlResult, WaitMode, OPENSBI_DEFAULT_DTB_ADDR,
    OPENSBI_DEFAULT_FW_ADDR, OPENSBI_DEFAULT_KERNEL_ADDR,
};

#[derive(Parser, Debug)]
#[command(
    name = "ingrid-hps",
    version,
    about = "HPS userspace tool for the Ingrid DE10-Nano SoC boundary",
    long_about = None
)]
struct Cli {
    /// Override the sysfs root (default: /sys).
    #[arg(long, global = true, value_name = "PATH")]
    sysfs_root: Option<String>,

    /// Override the device root (default: /dev).
    #[arg(long, global = true, value_name = "PATH")]
    dev_root: Option<String>,

    /// Connect to a Verilator fabric simulator Unix domain socket instead of
    /// local Linux UIO and /dev/mem (env fallback: INGRID_SIM_SOCKET).
    #[arg(long, global = true, value_name = "PATH")]
    sim_socket: Option<String>,

    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand, Debug)]
enum Command {
    /// Inspect and plan Linux UIO bindings.
    #[command(subcommand)]
    Uio(UioCommand),

    /// GHRD BRAM playground commands (32 KiB on-chip RAM).
    #[command(subcommand)]
    Bram(BramCommand),

    /// Ingrid DDR3 main-memory commands (64 MiB carveout).
    #[command(subcommand)]
    Ddr(DdrCommand),

    /// Ingrid cache/DDR control block (`ingrid_cache_ctrl`) commands.
    #[command(subcommand)]
    Cache(CacheCommand),

    /// Ingrid mailbox inspection and typed event commands.
    #[command(subcommand)]
    Mbox(MboxCommand),

    /// Bidirectional IPC v2 (`0x5000..0x7FFF`) and M-to-S monitor event commands.
    #[command(subcommand)]
    Ipc(IpcCommand),

    /// Ordered HPS->bootloader boot request.
    #[command(subcommand)]
    Boot(BootCommand),

    /// Temporary reviewed-GHRD `/dev/mem` bring-up controls.
    #[command(subcommand)]
    Ghrd(GhrdCommand),

    /// Ingrid core bring-up release/status (GHRD-only, temporary).
    #[command(subcommand)]
    Core(CoreCommand),
}

#[derive(Subcommand, Debug)]
enum UioCommand {
    List,
    Show {
        #[arg(long)]
        device: String,
    },
    Plan {
        #[arg(long)]
        device: String,
        #[arg(long = "map")]
        map_index: usize,
    },
    /// Show optional sysfs IRQ metadata (event count, DT `interrupts` hint).
    IrqInfo {
        #[arg(long)]
        device: String,
    },
    /// Wait for a UIO interrupt and print the cumulative event count.
    IrqWait {
        #[arg(long)]
        device: String,
        /// Timeout in milliseconds (0 = non-blocking check; omit to wait indefinitely).
        #[arg(long, value_name = "MS", value_parser = parse_u64_auto)]
        timeout: Option<u64>,
        /// Enable (re-arm) the interrupt on the same file before waiting.
        #[arg(long)]
        rearm: bool,
    },
    /// Enable (re-arm) a UIO interrupt (writes 1u32 to /dev/uioN).
    IrqEnable {
        #[arg(long)]
        device: String,
    },
    /// Disable (mask) a UIO interrupt (writes 0u32 to /dev/uioN).
    IrqDisable {
        #[arg(long)]
        device: String,
    },
}

#[derive(Subcommand, Debug)]
enum BramCommand {
    Info {
        #[arg(long, default_value = "ghrd-bram")]
        device: String,
        #[arg(long = "map", default_value = "0")]
        map_index: usize,
    },
    Read {
        #[arg(long, default_value = "ghrd-bram")]
        device: String,
        #[arg(long = "map", default_value = "0")]
        map_index: usize,
        #[arg(long, value_parser = parse_u64_auto)]
        offset: u64,
        #[arg(long, value_parser = parse_width)]
        width: Option<AccessWidth>,
        #[arg(long, value_parser = parse_positive_usize)]
        count: Option<usize>,
    },
    Write {
        #[arg(long, default_value = "ghrd-bram")]
        device: String,
        #[arg(long = "map", default_value = "0")]
        map_index: usize,
        #[arg(long, value_parser = parse_u64_auto)]
        offset: u64,
        #[arg(long, value_parser = parse_width)]
        width: Option<AccessWidth>,
        #[arg(long, value_parser = parse_u64_auto)]
        value: u64,
    },
    Fill {
        #[arg(long, default_value = "ghrd-bram")]
        device: String,
        #[arg(long = "map", default_value = "0")]
        map_index: usize,
        #[arg(long, value_parser = parse_u64_auto)]
        offset: u64,
        #[arg(long, value_parser = parse_width)]
        width: Option<AccessWidth>,
        #[arg(long, value_parser = parse_positive_usize)]
        count: usize,
        #[arg(long, value_parser = parse_u64_auto)]
        value: u64,
    },
}

#[derive(Subcommand, Debug)]
enum DdrCommand {
    /// Show DDR3 carveout mapping, core<->HPS translation, and active transport.
    Info {
        #[arg(long, default_value = "ingrid-ddr")]
        device: String,
        #[arg(long = "map", default_value = "0")]
        map_index: usize,
        /// Require explicit /dev/mem (O_SYNC) mapping instead of UIO auto-discovery.
        #[arg(long)]
        dev_mem: bool,
    },
    /// Read 8/16/32/64-bit words from DDR3 at a zero-based DDR byte offset.
    Read {
        #[arg(long, default_value = "ingrid-ddr")]
        device: String,
        #[arg(long = "map", default_value = "0")]
        map_index: usize,
        #[arg(long)]
        dev_mem: bool,
        #[arg(long, value_parser = parse_u64_auto)]
        offset: u64,
        #[arg(long, value_parser = parse_width)]
        width: Option<AccessWidth>,
        #[arg(long, value_parser = parse_positive_usize)]
        count: Option<usize>,
    },
    /// Write and verify an 8/16/32/64-bit word in DDR3 at a zero-based DDR byte offset.
    Write {
        #[arg(long, default_value = "ingrid-ddr")]
        device: String,
        #[arg(long = "map", default_value = "0")]
        map_index: usize,
        #[arg(long)]
        dev_mem: bool,
        #[arg(long, value_parser = parse_u64_auto)]
        offset: u64,
        #[arg(long, value_parser = parse_width)]
        width: Option<AccessWidth>,
        #[arg(long, value_parser = parse_u64_auto)]
        value: u64,
    },
    /// Verify a payload binary file against DDR3 contents at core address `--base`.
    Verify {
        #[arg(long, value_name = "FILE")]
        payload: String,
        #[arg(long, value_parser = parse_u64_auto)]
        base: Option<u64>,
        #[arg(long, default_value = "ingrid-ddr")]
        device: String,
        #[arg(long = "map", default_value = "0")]
        map_index: usize,
        #[arg(long)]
        dev_mem: bool,
    },
}

#[derive(Subcommand, Debug)]
enum CacheCommand {
    /// Inspect `ingrid_cache_ctrl` identity, capabilities, DDR window, and status.
    Info {
        #[arg(long, default_value = "ingrid-cache")]
        device: String,
    },
    /// Inspect `ingrid_cache_ctrl` live status, dirty bank mask, errors, and epoch.
    Status {
        #[arg(long, default_value = "ingrid-cache")]
        device: String,
    },
    /// Issue `CMD.DRAIN` (or `CMD.DRAIN_FORCE` with `--force`) and wait for completion.
    Drain {
        #[arg(long, default_value = "ingrid-cache")]
        device: String,
        /// Force readback barriers across all 8 SDRAM banks even when clean.
        #[arg(long)]
        force: bool,
        #[arg(long, value_name = "MS", value_parser = parse_u64_auto)]
        timeout: Option<u64>,
    },
    /// Issue `CMD.INVAL_ALL` and wait for completion.
    Invalidate {
        #[arg(long, default_value = "ingrid-cache")]
        device: String,
        #[arg(long, value_name = "MS", value_parser = parse_u64_auto)]
        timeout: Option<u64>,
    },
    /// Clear sticky `ERR_*` status bits via W1C `ERR_CLEAR` (all bits if none specified).
    ClearErrors {
        #[arg(long, default_value = "ingrid-cache")]
        device: String,
        #[arg(long)]
        overlap: bool,
        #[arg(long)]
        timeout: bool,
        #[arg(long)]
        protocol: bool,
        #[arg(long)]
        unmapped: bool,
        #[arg(long, value_name = "MS", value_parser = parse_u64_auto)]
        poll_timeout: Option<u64>,
    },
}

#[derive(Subcommand, Debug)]
enum MboxCommand {
    Info {
        #[arg(long, default_value = "ingrid-mbox")]
        device: String,
    },
    Status {
        #[arg(long, default_value = "ingrid-mbox")]
        device: String,
    },
    /// Inspect core-to-HPS notification pending level and monotonic count.
    NotifyStatus {
        #[arg(long, default_value = "ingrid-mbox")]
        device: String,
    },
    /// Acknowledge (W1C) the core-to-HPS notification level with MMIO readback.
    NotifyAck {
        #[arg(long, default_value = "ingrid-mbox")]
        device: String,
    },
    /// Wait via UIO for a core-to-HPS notification event (race-free ack/rearm).
    NotifyWait {
        #[arg(long, default_value = "ingrid-mbox")]
        device: String,
        /// Timeout in milliseconds (0 = non-blocking check; omit to wait indefinitely).
        #[arg(long, value_name = "MS", value_parser = parse_u64_auto)]
        timeout: Option<u64>,
        /// Clear any pre-existing pending notification before waiting.
        #[arg(long)]
        clear_first: bool,
        /// Leave HPS_NOTIFY asserted upon return instead of acknowledging it.
        #[arg(long)]
        no_ack: bool,
    },
    /// Send a typed `MBOX_CMD_EVENT` doorbell to the resident M-mode monitor.
    SendEvent {
        #[arg(long, default_value = "ingrid-mbox")]
        device: String,
        #[arg(long, default_value = "ghrd-bram")]
        bram_device: String,
        /// 24-bit event ID (integer or 'usb-tx-data' / 'uart-rx'; default: 2 = USB_TX_DATA).
        #[arg(long, default_value = "usb-tx-data", value_parser = parse_event_id)]
        event_id: u32,
        /// Optional UTF-8 payload staged into uncached BRAM USB_TX_BUF before ringing the doorbell.
        #[arg(long, value_name = "TEXT")]
        usb_tx_data: Option<String>,
        /// USB_TX_BUF byte offset (`arg0`, default: 0).
        #[arg(long, default_value = "0", value_parser = parse_u64_auto)]
        buf_offset: u64,
        /// Transfer byte length (`arg1`; inferred from `--usb-tx-data` when omitted).
        #[arg(long, value_parser = parse_u64_auto)]
        len: Option<u64>,
        /// Transfer cookie (`arg2`, default: 1).
        #[arg(long, default_value = "1", value_parser = parse_u64_auto)]
        cookie: u64,
        /// Raw override for `arg0` (`IMG_BASE`).
        #[arg(long, value_parser = parse_u64_auto)]
        arg0: Option<u64>,
        /// Raw override for `arg1` (`IMG_LEN`).
        #[arg(long, value_parser = parse_u64_auto)]
        arg1: Option<u64>,
        /// Raw override for `arg2` (`ENTRY_PC`, typed value only).
        #[arg(long, value_parser = parse_u64_auto)]
        arg2: Option<u64>,
        /// Explicit doorbell sequence (default: DOORBELL_COUNT + 1).
        #[arg(long, value_parser = parse_u64_auto)]
        seq: Option<u64>,
        /// Wait timeout in milliseconds (default: 2000).
        #[arg(long, default_value = "2000", value_parser = parse_u64_auto)]
        timeout: u64,
        /// Return immediately after ringing the doorbell without waiting for M-mode ACK.
        #[arg(long)]
        no_wait_ack: bool,
    },
}

#[derive(Subcommand, Debug)]
enum IpcCommand {
    /// Inspect IPC v2 (`0x5000..0x7FFF`) and M-to-S monitor (`0x4800..0x4FFF`) status read-only.
    Status {
        #[arg(long, default_value = "ghrd-bram")]
        bram_device: String,
        #[arg(long, default_value = "ingrid-mbox")]
        mbox_device: String,
    },
    /// Send a `USB_TX_DATA` event over a single-process Tokio IPC v2 session and verify `OP_EVT_USB_TX_DONE` + FNV-1a checksum.
    UsbTx {
        #[arg(long, default_value = "ghrd-bram")]
        bram_device: String,
        #[arg(long, default_value = "ingrid-mbox")]
        mbox_device: String,
        /// UTF-8 payload written to BRAM USB_TX_BUF (1..=896 bytes).
        #[arg(long, value_name = "TEXT")]
        data: String,
        /// Byte offset inside USB_TX_BUF (default: 0).
        #[arg(long, default_value = "0", value_parser = parse_u64_auto)]
        buf_offset: u64,
        /// Transfer cookie correlated in `OP_EVT_USB_TX_DONE` and `m2s_events` header.
        #[arg(long, default_value = "1", value_parser = parse_u64_auto)]
        cookie: u64,
        /// Timeout in milliseconds (default: 5000).
        #[arg(long, default_value = "5000", value_parser = parse_u64_auto)]
        timeout: u64,
    },
    /// Run a single-process bidirectional IPC v2 smoke check (PING, ECHO, GET_STATS, TEST_CALL_HPS, optional USB_TX_DATA).
    Smoke {
        #[arg(long, default_value = "ghrd-bram")]
        bram_device: String,
        #[arg(long, default_value = "ingrid-mbox")]
        mbox_device: String,
        /// Payload for the `ECHO` request.
        #[arg(long, default_value = "ingrid-smode-ipc-smoke")]
        echo: String,
        /// Optional UTF-8 payload to also exercise Mailbox -> M-monitor -> SSIP -> S-handler `USB_TX_DATA`.
        #[arg(long, value_name = "TEXT")]
        usb_tx_data: Option<String>,
        /// Byte offset inside USB_TX_BUF (default: 0).
        #[arg(long, default_value = "0", value_parser = parse_u64_auto)]
        buf_offset: u64,
        /// Transfer cookie for optional `--usb-tx-data` (default: 0x55534201).
        #[arg(long, default_value = "0x55534201", value_parser = parse_u64_auto)]
        cookie: u64,
        /// Timeout in milliseconds (default: 5000).
        #[arg(long, default_value = "5000", value_parser = parse_u64_auto)]
        timeout: u64,
    },
}

#[derive(Subcommand, Debug)]
enum BootCommand {
    Run {
        #[arg(long, value_name = "FILE")]
        payload: String,
        /// OpenSBI fw_jump.bin staged at --opensbi-addr (required when --mode opensbi).
        #[arg(long, value_name = "FILE")]
        opensbi: Option<String>,
        /// Flattened Device Tree (.dtb) staged at --dtb-addr (required when --mode opensbi).
        #[arg(long, value_name = "FILE")]
        dtb: Option<String>,
        /// Core DDR address for OpenSBI fw_jump.bin (default: 0x80000000).
        #[arg(long, value_parser = parse_u64_auto)]
        opensbi_addr: Option<u64>,
        /// Core DDR address for the DTB blob (default: 0x801F0000, 4 KiB aligned).
        #[arg(long, value_parser = parse_u64_auto)]
        dtb_addr: Option<u64>,
        /// Core DDR address for kernel.bin in --mode opensbi (default: 0x80200000).
        #[arg(long, value_parser = parse_u64_auto)]
        kernel_addr: Option<u64>,
        #[arg(long, value_parser = parse_u64_auto)]
        base: Option<u64>,
        #[arg(long, value_parser = parse_u64_auto)]
        entry: Option<u64>,
        #[arg(long, value_parser = parse_u64_auto)]
        seq: Option<u64>,
        #[arg(long, value_parser = parse_u64_auto)]
        timeout: Option<u64>,
        /// Result wait strategy: auto (IRQ with polling fallback), irq, or poll.
        #[arg(long, default_value = "auto", value_parser = parse_wait_mode)]
        wait_mode: WaitMode,
        /// Target boot mode: m (legacy M-mode, default), s (legacy S-mode M-monitor), or opensbi (triple-stage OpenSBI -> S-mode kernel).
        #[arg(long, default_value = "m", value_parser = parse_boot_mode)]
        mode: BootMode,
    },
}

#[derive(Subcommand, Debug)]
enum GhrdCommand {
    Status,
    Sysid,
    #[command(subcommand)]
    Bridge(BridgeCommand),
    #[command(subcommand)]
    Led(LedCommand),
}

#[derive(Subcommand, Debug)]
enum BridgeCommand {
    Enable,
}

#[derive(Subcommand, Debug)]
enum LedCommand {
    Get,
    Set {
        #[arg(long, value_parser = parse_led_value)]
        value: u8,
    },
}

#[derive(Subcommand, Debug)]
enum CoreCommand {
    Release,
    Status,
    /// Perform an HPS-requested repeatable warm core restart (preserves shared RAM).
    Restart {
        /// Hold the restarted core in reset (AUTO_RESUME=0) until 'core release'.
        #[arg(long, conflicts_with = "auto_resume")]
        hold: bool,
        /// Automatically resume the core after restart (AUTO_RESUME=1, default).
        #[arg(long, conflicts_with = "hold")]
        auto_resume: bool,
        /// Software poll timeout in milliseconds (default: 2000).
        #[arg(long, value_name = "MS", value_parser = parse_u64_auto)]
        timeout_ms: Option<u64>,
        /// Optional hardware drain watchdog timeout in clk_0 cycles (0 = infinite).
        #[arg(long, value_name = "CYCLES", value_parser = parse_u32_auto)]
        hw_timeout_cycles: Option<u32>,
    },
    /// Clear sticky restart error flags (ERR_TIMEOUT / ERR_OVERLAP) via W1C.
    RestartClear {
        /// Clear ERR_TIMEOUT (requires STALL_ACTIVE=0).
        #[arg(long)]
        timeout: bool,
        /// Clear ERR_OVERLAP.
        #[arg(long)]
        overlap: bool,
    },
    /// Inspect or configure the hardware drain watchdog timeout (clk_0 cycles).
    RestartTimeout {
        /// New timeout in clk_0 cycles (0 = infinite wait); omit to read current value.
        #[arg(long, value_name = "CYCLES", value_parser = parse_u32_auto)]
        cycles: Option<u32>,
    },
    /// Unified, idempotent DDR-safe warm core reset + DDR stage/verify + boot handoff.
    Reboot {
        /// Payload binary (or S-mode kernel.bin in --mode opensbi) to stage into DDR while held in reset.
        #[arg(long, value_name = "FILE", conflicts_with = "no_stage")]
        payload: Option<String>,
        /// OpenSBI fw_jump.bin staged at --opensbi-addr (required in --mode opensbi).
        #[arg(long, value_name = "FILE", conflicts_with = "no_stage")]
        opensbi: Option<String>,
        /// Flattened Device Tree (.dtb) staged at --dtb-addr (required in --mode opensbi).
        #[arg(long, value_name = "FILE", conflicts_with = "no_stage")]
        dtb: Option<String>,
        /// Core DDR address for OpenSBI fw_jump.bin (default: 0x80000000).
        #[arg(long, value_parser = parse_u64_auto)]
        opensbi_addr: Option<u64>,
        /// Core DDR address for the DTB blob (default: 0x801F0000, 4 KiB aligned).
        #[arg(long, value_parser = parse_u64_auto)]
        dtb_addr: Option<u64>,
        /// Core DDR address for kernel.bin in --mode opensbi (default: 0x80200000).
        #[arg(long, value_parser = parse_u64_auto)]
        kernel_addr: Option<u64>,
        /// Reuse an image already present in DDR for --mode m or --mode s (zero DDR writes; requires --img-len; unsupported with --mode opensbi).
        #[arg(long, conflicts_with = "payload")]
        no_stage: bool,
        /// Image byte length in DDR when using --no-stage.
        #[arg(long, value_name = "BYTES", value_parser = parse_u64_auto)]
        img_len: Option<u64>,
        /// Core DDR base address (default: 0x80000000).
        #[arg(long, value_parser = parse_u64_auto)]
        base: Option<u64>,
        /// Core DDR entry point (default: --base; must be 4-byte aligned inside image).
        #[arg(long = "entry-pc", alias = "entry", value_parser = parse_u64_auto)]
        entry_pc: Option<u64>,
        /// Target boot mode: m (legacy M-mode, default), s (legacy S-mode M-monitor), or opensbi (triple-stage OpenSBI -> S-mode kernel).
        #[arg(long, default_value = "m", value_parser = parse_boot_mode)]
        mode: BootMode,
        /// Wait strategy for CORE_READY and boot result: auto, irq, or poll.
        #[arg(long, default_value = "auto", value_parser = parse_wait_mode)]
        wait_mode: WaitMode,
        /// Explicit doorbell sequence (default: DOORBELL_COUNT + 1 after soft-reset).
        #[arg(long, value_parser = parse_u64_auto)]
        seq: Option<u64>,
        /// Timeout in milliseconds per bounded phase (default: 2000).
        #[arg(long = "timeout-ms", alias = "timeout", value_name = "MS", value_parser = parse_u64_auto)]
        timeout_ms: Option<u64>,
        /// Optional hardware drain watchdog timeout in clk_0 cycles (0 = infinite).
        #[arg(long, value_name = "CYCLES", value_parser = parse_u32_auto)]
        hw_timeout_cycles: Option<u32>,
        /// Require explicit /dev/mem (O_SYNC) mapping for DDR instead of UIO auto-discovery.
        #[arg(long)]
        dev_mem: bool,
    },
}


fn parse_u32_auto(raw: &str) -> Result<u32, String> {
    let value = parse_u64_auto(raw)?;
    u32::try_from(value).map_err(|_| format!("integer '{raw}' exceeds 32-bit unsigned range"))
}

fn parse_wait_mode(raw: &str) -> Result<WaitMode, String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "auto" => Ok(WaitMode::Auto),
        "irq" => Ok(WaitMode::Irq),
        "poll" => Ok(WaitMode::Poll),
        _ => Err("--wait-mode must be one of: auto, irq, poll".to_string()),
    }
}

fn parse_boot_mode(raw: &str) -> Result<BootMode, String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "m" | "machine" | "m-mode" => Ok(BootMode::Machine),
        "s" | "supervisor" | "s-mode" | "smode" => Ok(BootMode::Supervisor),
        "opensbi" | "sbi" => Ok(BootMode::OpenSbi),
        _ => Err("--mode must be one of: m, s, opensbi".to_string()),
    }
}

fn parse_event_id(raw: &str) -> Result<u32, String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "usb-tx-data" | "usb_tx_data" => Ok(u32::from(platform::M2S_EVENT_USB_TX_DATA)),
        "uart-rx" | "uart_rx" => Ok(u32::from(platform::M2S_EVENT_UART_RX)),
        _ => parse_u32_auto(raw),
    }
}


fn parse_u64_auto(raw: &str) -> Result<u64, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("expected a non-negative integer".to_string());
    }
    if let Some(hex) = trimmed.strip_prefix("0x").or_else(|| trimmed.strip_prefix("0X")) {
        u64::from_str_radix(hex, 16)
            .map_err(|_| format!("invalid integer '{raw}' (expected decimal or 0x hex)"))
    } else {
        trimmed
            .parse::<u64>()
            .map_err(|_| format!("invalid integer '{raw}' (expected decimal or 0x hex)"))
    }
}

fn parse_positive_usize(raw: &str) -> Result<usize, String> {
    let value = parse_u64_auto(raw)?;
    let value = usize::try_from(value).map_err(|_| format!("invalid count '{raw}'"))?;
    if value == 0 {
        return Err(format!("count '{raw}' must be positive"));
    }
    Ok(value)
}

fn parse_width(raw: &str) -> Result<AccessWidth, String> {
    let value = raw
        .trim()
        .parse::<u32>()
        .map_err(|_| "--width must be one of 8, 16, 32, 64".to_string())?;
    match value {
        8 => Ok(AccessWidth::W8),
        16 => Ok(AccessWidth::W16),
        32 => Ok(AccessWidth::W32),
        64 => Ok(AccessWidth::W64),
        _ => Err("--width must be one of 8, 16, 32, 64".to_string()),
    }
}

fn parse_led_value(raw: &str) -> Result<u8, String> {
    let value = parse_u64_auto(raw)?;
    if value > 127 {
        return Err(format!("LED value '{raw}' is outside 0..127"));
    }
    Ok(value as u8)
}

fn yes_no(value: bool) -> &'static str {
    if value { "yes" } else { "no" }
}

fn on_off(value: bool) -> &'static str {
    if value { "set" } else { "clear" }
}

fn print_mmio_line(width: AccessWidth, offset: u64, value: u64) {
    match width {
        AccessWidth::W8 => println!("0x{offset:08x}: 0x{value:02x}"),
        AccessWidth::W16 => println!("0x{offset:08x}: 0x{value:04x}"),
        AccessWidth::W32 => println!("0x{offset:08x}: 0x{value:08x}"),
        AccessWidth::W64 => println!("0x{offset:08x}: 0x{value:016x}"),
    }
}

fn report_error(err: &HpsError, device_name: Option<&str>) {
    let name = device_name.unwrap_or("device");
    match err {
        HpsError::Uio(UioError::DeviceNotFound)
        | HpsError::Mailbox(MailboxError::DeviceNotFound) => {
            eprintln!("Error: UIO device '{name}' not found");
        }
        HpsError::Uio(UioError::AmbiguousName)
        | HpsError::Mailbox(MailboxError::AmbiguousName) => {
            eprintln!("Error: multiple UIO devices match '{name}'; use a unique name");
        }
        HpsError::Uio(UioError::NoDevicesFound)
        | HpsError::Mailbox(MailboxError::NoDevicesFound) => {
            eprintln!("Error: no UIO devices found under class/uio");
        }
        HpsError::Uio(UioError::FileAccessError)
        | HpsError::Mailbox(MailboxError::FileAccessError) => {
            eprintln!("Error: cannot read UIO device metadata from sysfs");
        }
        HpsError::Uio(UioError::NoMaps) | HpsError::Mailbox(MailboxError::NoMaps) => {
            eprintln!("Error: device '{name}' has no memory maps");
        }
        HpsError::Uio(UioError::MapNotFound) => {
            eprintln!("Error: device '{name}' has no requested map");
        }
        HpsError::Mailbox(MailboxError::MapNotFound) => {
            eprintln!("Error: device '{name}' has no map 0");
        }
        HpsError::Uio(UioError::InvalidResourceLength)
        | HpsError::Mailbox(MailboxError::InvalidResourceLength) => {
            eprintln!("Error: UIO map is smaller than the declared resource span");
        }
        HpsError::Uio(UioError::MapWindowMismatch)
        | HpsError::Mailbox(MailboxError::MapWindowMismatch) => {
            eprintln!(
                "Error: device '{name}' is not mapped at the expected mailbox HPS window"
            );
        }
        HpsError::Uio(UioError::GhrdBramRangeMismatch)
        | HpsError::Mailbox(MailboxError::GhrdBramRangeMismatch) => {
            eprintln!(
                "Error: map does not match the reviewed GHRD BRAM window 0xff220000..0xff227fff"
            );
        }
        HpsError::Uio(UioError::DdrRangeMismatch)
        | HpsError::Ddr(DdrError::Uio(UioError::DdrRangeMismatch)) => {
            eprintln!(
                "Error: map does not match the Ingrid DDR3 carveout window 0x30000000..0x33ffffff"
            );
        }
        HpsError::Uio(UioError::CacheCtrlRangeMismatch)
        | HpsError::CacheCtrl(CacheCtrlError::Uio(UioError::CacheCtrlRangeMismatch)) => {
            eprintln!(
                "Error: map does not match the expected Ingrid cache/DDR control HPS window 0xff209000"
            );
        }
        HpsError::Ddr(DdrError::Uio(UioError::DeviceNotFound))
        | HpsError::CacheCtrl(CacheCtrlError::Uio(UioError::DeviceNotFound)) => {
            eprintln!("Error: UIO device '{name}' not found");
        }
        HpsError::Boot(BootError::StagingRefused(reason)) => {
            eprintln!("Error: {reason}");
        }
        HpsError::Boot(BootError::InvalidBootRange {
            base,
            entry,
            img_len,
            reason,
        }) => {
            eprintln!(
                "Error: invalid DDR boot range (base 0x{base:x}, entry 0x{entry:x}, len 0x{img_len:x}): {reason}"
            );
        }
        HpsError::Boot(BootError::Ddr(DdrError::ImageVerifyMismatch(offset))) => {
            eprintln!(
                "Error: staged DDR image readback mismatch at image byte offset 0x{offset:x}"
            );
        }
        HpsError::Boot(BootError::Ddr(DdrError::ImageEmpty)) => {
            eprintln!("Error: payload file is empty");
        }
        HpsError::Boot(BootError::Ddr(DdrError::ImageOutOfPayloadRegion)) => {
            eprintln!("Error: image is not fully inside the DDR payload region");
        }
        HpsError::Boot(BootError::Ddr(err)) => eprintln!("Error: {err}"),
        HpsError::Mailbox(MailboxError::MalformedData) => {
            eprintln!("Error: malformed UIO metadata under {name}");
        }
        HpsError::Uio(UioError::IrqTimeout) => {
            eprintln!("Error: timed out waiting for an interrupt on '{name}'");
        }
        HpsError::Uio(UioError::IrqNotAvailable)
        | HpsError::Wait(WaitError::Irq(UioError::IrqNotAvailable)) => {
            eprintln!(
                "Error: UIO device '{name}' has no interrupt attached (UIO_IRQ_NONE); ensure a matching DTB with an interrupts property is loaded"
            );
        }
        HpsError::Mailbox(MailboxError::HpsNotificationUnsupported)
        | HpsError::Wait(WaitError::HpsNotificationUnsupported) => {
            eprintln!(
                "Error: mailbox '{name}' does not support core-to-HPS notifications (CAPS bit 21 clear)"
            );
        }
        HpsError::Wait(WaitError::Timeout) => {
            eprintln!("Error: timed out waiting for the core result or notification");
        }
        HpsError::Wait(WaitError::StaleResult) => {
            eprintln!("Error: the core published a result for a different sequence");
        }
        HpsError::Wait(WaitError::DoorbellOverrun) => {
            eprintln!("Error: the mailbox reports sticky OVERRUN (a doorbell was refused while PENDING was set)");
        }
        HpsError::Wait(WaitError::AckError) => {
            eprintln!("Error: the mailbox reports sticky ACK_ERROR (an acknowledgement did not match PENDING_SEQ)");
        }
        HpsError::Boot(BootError::Bram(BramError::ImageVerifyMismatch(offset))) => {
            eprintln!(
                "Error: staged image readback mismatch at image byte offset 0x{offset:x}"
            );
        }
        HpsError::Boot(BootError::Bram(BramError::ImageEmpty)) => {
            eprintln!("Error: payload file is empty");
        }
        HpsError::Boot(BootError::Bram(BramError::ImageOutOfPayloadRegion)) => {
            eprintln!("Error: image is not fully inside the payload region");
        }
        HpsError::Boot(BootError::Handoff(handoff_error)) => {
            eprintln!("Error: cannot read the handoff record: {handoff_error}");
        }
        HpsError::Boot(BootError::PayloadTooLarge(size)) => {
            eprintln!("Error: payload file is larger than the payload region ({size} bytes)");
        }
        HpsError::Boot(BootError::PayloadRead(_kind, message)) => {
            eprintln!("Error: cannot read payload file: {message}");
        }
        HpsError::Boot(BootError::Mailbox(err)) => eprintln!("Error: {err}"),
        HpsError::Boot(BootError::Wait(err)) => eprintln!("Error: {err}"),
        HpsError::Boot(BootError::Bram(err)) => eprintln!("Error: {err}"),
        HpsError::Ipc(IpcError::UnsupportedVersion(version)) => {
            eprintln!(
                "Error: kernel IPC protocol version {version} is not supported; rebuild the kernel with IPC v2"
            );
        }
        HpsError::Ipc(IpcError::Uninitialized) => {
            eprintln!("Error: kernel IPC v2 header has not been published yet");
        }
        HpsError::Ipc(err) => eprintln!("Error: IPC failure: {err}"),
        _ => eprintln!("Error: {err}"),
    }
}

fn main() {
    tracing_subscriber::fmt()
        .with_writer(std::io::stderr)
        .with_max_level(tracing::Level::INFO)
        .with_target(false)
        .without_time()
        .init();

    let cli = Cli::parse();
    tracing::debug!(
        sysfs_root = ?cli.sysfs_root,
        dev_root = ?cli.dev_root,
        sim_socket = ?cli.sim_socket,
        "ingrid-hps boundary client dispatched"
    );

    let config = BoundaryConfig::resolve(cli.sysfs_root.as_deref(), cli.dev_root.as_deref());
    let hps = match BoundaryConfig::resolve_sim_socket(cli.sim_socket.as_deref()) {
        Some(socket_path) => match IngridHps::connect_sim(&socket_path) {
            Ok(hps) => hps,
            Err(err) => {
                eprintln!("Error: cannot connect to simulator socket '{socket_path}': {err}");
                std::process::exit(1);
            }
        },
        None => IngridHps::new(config),
    };

    let exit_code = match cli.command {
        Command::Uio(cmd) => run_uio(&hps, cmd),
        Command::Bram(cmd) => run_bram(&hps, cmd),
        Command::Ddr(cmd) => run_ddr(&hps, cmd),
        Command::Cache(cmd) => run_cache(&hps, cmd),
        Command::Mbox(cmd) => run_mbox(&hps, cmd),
        Command::Ipc(cmd) => run_ipc(&hps, cmd),
        Command::Boot(cmd) => run_boot(&hps, cmd),
        Command::Ghrd(cmd) => run_ghrd(&hps, cmd),
        Command::Core(cmd) => run_core(&hps, cmd),
    };
    std::process::exit(exit_code);
}

fn selector(device: String, map_index: usize) -> BramSelector {
    BramSelector { device, map_index }
}

fn ddr_selector(device: String, map_index: usize, dev_mem: bool) -> DdrSelector {
    DdrSelector {
        device,
        map_index,
        mode: if dev_mem {
            DdrAccessMode::DevMem
        } else {
            DdrAccessMode::Auto
        },
    }
}

fn run_ddr(hps: &IngridHps, cmd: DdrCommand) -> i32 {
    match cmd {
        DdrCommand::Info {
            device,
            map_index,
            dev_mem,
        } => {
            let sel = ddr_selector(device.clone(), map_index, dev_mem);
            match hps.ddr_info(&sel) {
                Ok(info) => {
                    println!("Transport: {}", info.transport.kind_name());
                    if let Some(path) = &info.dev_path {
                        println!("Device file: {path}");
                    }
                    match &info.transport {
                        DdrTransport::Uio {
                            device_name,
                            index,
                            map_index,
                            map_name,
                        } => {
                            println!("Device: {device_name} (uio{index}, map {map_index})");
                            if !map_name.is_empty() {
                                println!("Map name: {map_name}");
                            }
                        }
                        DdrTransport::Sim { device_name, index } => {
                            println!("Device: {device_name} (uio{index})");
                        }
                        DdrTransport::DevMem { path } => {
                            println!("Fallback: {path} (O_SYNC noncached mmap + dmb sy)");
                        }
                        DdrTransport::Custom => {}
                    }
                    println!(
                        "Core window: 0x{:08x}..0x{:08x}",
                        info.core_base, info.core_end
                    );
                    println!(
                        "HPS physical carveout: 0x{:08x}..0x{:08x}",
                        info.hps_phys_base, info.hps_phys_end
                    );
                    println!(
                        "Size: {} bytes ({} MiB); mapped: {} bytes",
                        info.size_bytes,
                        info.size_bytes / (1024 * 1024),
                        info.mmio_len
                    );
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
        DdrCommand::Read {
            device,
            map_index,
            dev_mem,
            offset,
            width,
            count,
        } => {
            let sel = ddr_selector(device.clone(), map_index, dev_mem);
            let width = width.unwrap_or(AccessWidth::W32);
            let count = count.unwrap_or(1);
            match hps.ddr_read(&sel, offset, width, count) {
                Ok(samples) => {
                    for sample in samples {
                        print_mmio_line(width, sample.offset, sample.value);
                    }
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
        DdrCommand::Write {
            device,
            map_index,
            dev_mem,
            offset,
            width,
            value,
        } => {
            let sel = ddr_selector(device.clone(), map_index, dev_mem);
            let width = width.unwrap_or(AccessWidth::W32);
            match hps.ddr_write(&sel, offset, width, value) {
                Ok(result) => {
                    print_mmio_line(result.width, result.offset, result.value);
                    println!(
                        "DDR write verified (core 0x{:08x}, hps phys 0x{:08x}, readback 0x{:x})",
                        result.core_addr, result.hps_phys_addr, result.readback
                    );
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
        DdrCommand::Verify {
            payload,
            base,
            device,
            map_index,
            dev_mem,
        } => {
            let sel = ddr_selector(device.clone(), map_index, dev_mem);
            let base = base.unwrap_or(platform::PAYLOAD_BASE);
            match hps.ddr_verify(&sel, &payload, base) {
                Ok(result) => {
                    println!(
                        "DDR verify OK: {} ({} bytes) matches core 0x{:08x} (HPS phys 0x{:08x})",
                        payload, result.len, result.base, result.hps_phys_base
                    );
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
    }
}

fn print_cache_status(status: &CacheStatus) {
    println!("STATUS: 0x{:016x}", status.raw);
    println!("  BUSY:            {}", yes_no(status.busy));
    println!("  DRAIN_DONE:      {}", yes_no(status.drain_done));
    println!("  INVAL_DONE:      {}", yes_no(status.inval_done));
    println!("  DDR_DIRTY:       {}", yes_no(status.ddr_dirty));
    println!("  DIRTY_BANK_MASK: 0x{:02x}", status.dirty_bank_mask);
    println!("  MAINT_EPOCH:     {}", status.maint_epoch);
    println!(
        "  ERRORS:          OVERLAP {}, TIMEOUT {}, PROTOCOL {}, UNMAPPED {}",
        on_off(status.err_overlap),
        on_off(status.err_timeout),
        on_off(status.err_protocol),
        on_off(status.err_unmapped),
    );
}

fn run_cache(hps: &IngridHps, cmd: CacheCommand) -> i32 {
    match cmd {
        CacheCommand::Info { device } => match hps.cache_info(&device) {
            Ok(info) => {
                println!("Device: {} (uio{})", info.device_name, info.index);
                println!("Device file: {}", info.dev_path);
                if let Some(plan) = &info.plan {
                    println!(
                        "Physical window: 0x{:x}..0x{:x}",
                        plan.physical_start,
                        plan.physical_end()
                    );
                }
                println!(
                    "ID: 0x{:016x} ({})",
                    info.id_raw,
                    if info.id_ok { "ok" } else { "MISMATCH" }
                );
                println!(
                    "CAPS: 0x{:016x} (version {}, expected {}: {})",
                    info.caps.raw,
                    info.caps.version,
                    info.expected_version,
                    if info.caps_ok { "ok" } else { "MISMATCH" }
                );
                println!(
                    "  HAS_CACHE_STORAGE: {}",
                    yes_no(info.caps.has_cache_storage)
                );
                println!("  UNIFIED_I_D:       {}", yes_no(info.caps.unified_i_d));
                println!("  HAS_DRAIN:         {}", yes_no(info.caps.has_drain));
                println!("  HAS_INVAL_ALL:     {}", yes_no(info.caps.has_inval_all));
                println!("  HAS_WRITEBACK:     {}", yes_no(info.caps.has_writeback));
                println!(
                    "  LINE_BYTES:        {} (log2={})",
                    info.caps.line_bytes(),
                    info.caps.line_log2
                );
                println!(
                    "  SIZE_KIB:          {} KiB; WAYS: {}",
                    info.caps.size_kib, info.caps.ways
                );
                println!(
                    "  DDR_WINDOW:        {} MiB (log2={})",
                    info.caps.ddr_window_bytes() / (1024 * 1024),
                    info.caps.ddr_window_log2
                );
                println!(
                    "DDR_CORE_BASE:     0x{:016x}",
                    info.window.ddr_core_base
                );
                println!("DDR_SPAN:          0x{:016x}", info.window.ddr_span);
                println!(
                    "DDR_HPS_PHYS_BASE: 0x{:016x}",
                    info.window.ddr_hps_phys_base
                );
                print_cache_status(&info.status);
                if info.id_ok && info.caps_ok { 0 } else { 1 }
            }
            Err(err) => {
                report_error(&err, Some(&device));
                1
            }
        },
        CacheCommand::Status { device } => match hps.cache_status(&device) {
            Ok(status) => {
                print_cache_status(&status);
                0
            }
            Err(err) => {
                report_error(&err, Some(&device));
                1
            }
        },
        CacheCommand::Drain {
            device,
            force,
            timeout,
        } => {
            let timeout_ms = timeout.unwrap_or(ingrid_hps::protocol::cache_ctrl::DEFAULT_TIMEOUT_MS);
            match hps.cache_drain(&device, force, timeout_ms) {
                Ok(out) => {
                    println!(
                        "Cache/DDR {} completed (epoch {} -> {})",
                        if force { "forced drain" } else { "drain" },
                        out.epoch_before,
                        out.epoch_after
                    );
                    print_cache_status(&out.status);
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
        CacheCommand::Invalidate { device, timeout } => {
            let timeout_ms = timeout.unwrap_or(ingrid_hps::protocol::cache_ctrl::DEFAULT_TIMEOUT_MS);
            match hps.cache_invalidate(&device, timeout_ms) {
                Ok(out) => {
                    println!(
                        "Cache invalidate-all completed (epoch {} -> {})",
                        out.epoch_before, out.epoch_after
                    );
                    print_cache_status(&out.status);
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
        CacheCommand::ClearErrors {
            device,
            overlap,
            timeout,
            protocol,
            unmapped,
            poll_timeout,
        } => {
            let mask = if !(overlap || timeout || protocol || unmapped) {
                CacheErrorMask::all()
            } else {
                CacheErrorMask {
                    overlap,
                    timeout,
                    protocol,
                    unmapped,
                }
            };
            let timeout_ms = poll_timeout.unwrap_or(200);
            match hps.cache_clear_errors(&device, mask, timeout_ms) {
                Ok(status) => {
                    println!("Cache error clear applied (mask 0x{:02x})", mask.to_raw());
                    print_cache_status(&status);
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
    }
}

fn run_uio(hps: &IngridHps, cmd: UioCommand) -> i32 {
    match cmd {
        UioCommand::List => match hps.uio_devices() {
            Ok(devices) => {
                println!("UIO devices:");
                for device in devices {
                    let suffix = if device.maps.len() == 1 { "" } else { "s" };
                    println!("  [{}] {} ({} map{})", device.index, device.name, device.maps.len(), suffix);
                }
                0
            }
            Err(err) => {
                report_error(&err, None);
                1
            }
        },
        UioCommand::Show { device } => match hps.find_uio_device(&device) {
            Ok(device) => {
                let dev_path = hps
                    .uio_dev_path(device.index)
                    .unwrap_or_else(|_| format!("/dev/uio{}", device.index));
                println!("Device: {}", device.name);
                println!("  Index:    {}", device.index);
                println!("  DevNode:  {}", device.dev_node);
                println!("  DevPath:  {dev_path}");
                println!("  Maps:     {}", device.maps.len());
                for map in device.maps {
                    println!();
                    println!("  Map {}:", map.index);
                    if !map.name.is_empty() {
                        println!("    Name:   {}", map.name);
                    }
                    println!("    Addr:   0x{:x} ({})", map.addr, map.addr);
                    println!("    Size:   0x{:x} ({} bytes)", map.size, map.size);
                    println!("    Offset: 0x{:x} ({} bytes)", map.offset, map.offset);
                }
                0
            }
            Err(err) => {
                report_error(&err, Some(&device));
                1
            }
        },
        UioCommand::Plan { device, map_index } => match hps.plan_uio(&device, map_index) {
            Ok(info) => {
                let plan = info.plan;
                let map = info.map;
                println!("=== Access Plan (DRY RUN) ===");
                println!();
                println!("Device:      {}", info.device.name);
                println!("Device file: /dev/uio{}", info.device.index);
                println!("Map index:   {}", plan.map_index);
                if !map.name.is_empty() {
                    println!("Map name:    {}", map.name);
                }
                println!();
                println!("Physical map base: 0x{:x}", plan.page_base);
                println!("Mappable range:    0x{:x}..0x{:x}", plan.physical_start, plan.physical_end());
                println!(
                    "Mappable size:     {} bytes ({} KiB)",
                    plan.mappable_length,
                    plan.mappable_length / 1024
                );
                println!("Page size:         {} bytes", plan.page_size);
                println!(
                    "mmap file offset:  0x{:x} (map index {} x page size {})",
                    plan.mmap_file_offset, plan.map_index, plan.page_size
                );
                println!(
                    "Sysfs map offset:  0x{:x} (device-memory offset within its page; not the mmap file offset)",
                    plan.sysfs_offset
                );
                println!(
                    "Mapped length:     {} bytes (mappable from device base: {} bytes)",
                    plan.mapped_length, plan.mappable_length
                );
                println!();
                println!("Planned operations:");
                println!("  1. Open the /dev/uioN device file (requires root or the uio group)");
                println!(
                    "  2. mmap PROT_READ|PROT_WRITE, length {} bytes (mmap rounds up to whole pages),",
                    plan.mapped_length
                );
                println!(
                    "     with offset 0x{:x} from the device file. The kernel's uio mmap uses the file",
                    plan.mmap_file_offset
                );
                println!(
                    "     offset as the map index, so map {} is selected by offset {} * page size.",
                    plan.map_index, plan.map_index
                );
                println!("     Do not pass the sysfs map `offset` value here.");
                println!(
                    "  3. Start device access at mapped offset 0x{:x}; exact resource size",
                    plan.sysfs_offset
                );
                println!("     must come from the component contract, not the possibly page-rounded map size.");
                println!(
                    "     Sysfs mappable range: 0x{:x}..0x{:x} ({} bytes)",
                    plan.physical_start,
                    plan.physical_end(),
                    plan.mappable_length
                );
                println!("  4. munmap and close on exit");
                println!();
                println!("NOTE: dry run only; no device access is performed.");
                0
            }
            Err(err) => {
                report_error(&err, Some(&device));
                1
            }
        },
        UioCommand::IrqInfo { device } => match hps.uio_irq_info(&device) {
            Ok(info) => {
                println!("Device: {} (uio{})", info.device_name, info.index);
                println!("  DevPath:      {}", info.dev_path);
                match info.event_count {
                    Some(count) => println!("  Event count:  {count}"),
                    None => println!("  Event count:  unavailable (no sysfs event attribute)"),
                }
                match info.irq_declared {
                    Some(true) => println!("  DT interrupt: declared"),
                    Some(false) => println!("  DT interrupt: none (UIO_IRQ_NONE expected)"),
                    None => println!("  DT interrupt: unknown (no device/of_node in sysfs)"),
                }
                0
            }
            Err(err) => {
                report_error(&err, Some(&device));
                1
            }
        },
        UioCommand::IrqWait { device, timeout, rearm } => {
            let timeout = timeout.map(Duration::from_millis);
            tracing::debug!(device = %device, ?timeout, rearm, "uio irq-wait");
            match hps.uio_irq_wait(&device, timeout, rearm) {
                Ok(result) => {
                    println!("Device: {} (uio{})", result.device_name, result.index);
                    println!("  DevPath:     {}", result.dev_path);
                    println!("  Rearmed:     {}", yes_no(result.rearmed));
                    println!("  IRQ count:   {}", result.count);
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    if matches!(err, HpsError::Uio(UioError::IrqTimeout)) { 2 } else { 1 }
                }
            }
        }
        UioCommand::IrqEnable { device } => print_irq_control(hps.uio_irq_enable(&device), &device),
        UioCommand::IrqDisable { device } => {
            print_irq_control(hps.uio_irq_disable(&device), &device)
        }
    }
}

fn print_irq_control(result: Result<UioIrqControlResult, HpsError>, device: &str) -> i32 {
    match result {
        Ok(result) => {
            println!("Device: {} (uio{})", result.device_name, result.index);
            println!("  DevPath:     {}", result.dev_path);
            println!(
                "  IRQ:         {}",
                if result.enabled { "enabled (wrote 1)" } else { "disabled (wrote 0)" }
            );
            0
        }
        Err(err) => {
            report_error(&err, Some(device));
            1
        }
    }
}

fn run_bram(hps: &IngridHps, cmd: BramCommand) -> i32 {
    match cmd {
        BramCommand::Info { device, map_index } => {
            let sel = selector(device.clone(), map_index);
            match hps.bram_info(&sel) {
                Ok(info) => {
                    println!("Device: {} (uio{})", info.device_name, info.index);
                    println!("Device file: {}", info.dev_path);
                    println!("Map index: {}", info.map_index);
                    if !info.map_name.is_empty() {
                        println!("Map name: {}", info.map_name);
                    }
                    println!(
                        "Physical range: 0x{:x}..0x{:x}",
                        info.physical_start, info.physical_end
                    );
                    println!(
                        "Size: {} bytes ({} KiB)",
                        info.mmio_len,
                        info.mmio_len / 1024
                    );
                    println!("Page size: {} bytes", info.page_size);
                    println!(
                        "mmap file offset: 0x{:x} (map index {} x page size)",
                        info.mmap_file_offset, info.map_index
                    );
                    println!("Sysfs map offset: 0x{:x}", info.sysfs_offset);
                    println!(
                        "Mapped length: {} bytes; declared resource length: {} bytes",
                        info.mapped_length, info.declared_resource_length
                    );
                    println!(
                        "GHRD BRAM range check: OK (0x{:x}..0x{:x})",
                        info.expected_window_start, info.expected_window_end
                    );
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
        BramCommand::Read { device, map_index, offset, width, count } => {
            let sel = selector(device.clone(), map_index);
            let width = width.unwrap_or(AccessWidth::W32);
            let count = count.unwrap_or(1);
            match hps.bram_read(&sel, offset, width, count) {
                Ok(samples) => {
                    for sample in samples {
                        print_mmio_line(width, sample.offset, sample.value);
                    }
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
        BramCommand::Write { device, map_index, offset, width, value } => {
            let sel = selector(device.clone(), map_index);
            let width = width.unwrap_or(AccessWidth::W32);
            match hps.bram_write(&sel, offset, width, value) {
                Ok(result) => {
                    print_mmio_line(result.width, result.offset, result.value);
                    println!("write verified (readback 0x{:x})", result.readback);
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
        BramCommand::Fill { device, map_index, offset, width, count, value } => {
            let sel = selector(device.clone(), map_index);
            let width = width.unwrap_or(AccessWidth::W32);
            match hps.bram_fill(&sel, offset, width, count, value) {
                Ok(result) => {
                    println!(
                        "Filled {} x {}-bit value(s) 0x{:x} starting at 0x{:x}; readback verified",
                        result.count,
                        result.width.bits(),
                        result.value,
                        result.offset
                    );
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
    }
}

fn run_mbox(hps: &IngridHps, cmd: MboxCommand) -> i32 {
    match cmd {
        MboxCommand::Info { device } => match hps.mbox_info(&device) {
            Ok(info) => {
                print_mbox_info(&hps, &info);
                if info.id_ok && info.caps_ok { 0 } else { 1 }
            }
            Err(err) => {
                report_error(&err, Some(&device));
                1
            }
        },
        MboxCommand::NotifyStatus { device } => match hps.mbox_hps_notify_status(&device) {
            Ok(status) => {
                println!("HPS_NOTIFY: 0x{:016x}", status.raw);
                println!("  PENDING: {}", yes_no(status.pending));
                println!("  NOTIFY_COUNT: {}", status.count);
                0
            }
            Err(err) => {
                report_error(&err, Some(&device));
                1
            }
        },
        MboxCommand::NotifyAck { device } => match hps.mbox_ack_hps_notify(&device) {
            Ok(still_pending) => {
                println!(
                    "HPS notification acknowledged; pending after readback: {}",
                    yes_no(still_pending)
                );
                0
            }
            Err(err) => {
                report_error(&err, Some(&device));
                1
            }
        },
        MboxCommand::NotifyWait {
            device,
            timeout,
            clear_first,
            no_ack,
        } => {
            let timeout = timeout.map(Duration::from_millis);
            match hps.mbox_wait_hps_notify(&device, timeout, clear_first, !no_ack) {
                Ok(event) => {
                    println!("HPS notification received on '{device}':");
                    println!(
                        "  PENDING before ack: {}",
                        yes_no(event.status_before_ack.pending)
                    );
                    println!("  NOTIFY_COUNT:       {}", event.status_before_ack.count);
                    println!(
                        "  PENDING after ack:  {}",
                        yes_no(event.pending_after_ack)
                    );
                    println!("  Waited on UIO IRQ:  {}", yes_no(event.waited_on_irq));
                    if let Some(count) = event.uio_irq_count {
                        println!("  UIO IRQ count:      {count}");
                    }
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    if matches!(
                        err,
                        HpsError::Wait(WaitError::Timeout) | HpsError::Uio(UioError::IrqTimeout)
                    ) {
                        2
                    } else {
                        1
                    }
                }
            }
        }
        MboxCommand::Status { device } => match hps.mbox_status(&device) {
            Ok(status) => {
                println!("IRQ_STATUS: 0x{:016x}", status.irq.raw);
                println!("  PENDING: {}", on_off(status.irq.pending));
                println!("  OVERRUN: {}", on_off(status.irq.overrun));
                println!("  ACK_ERROR: {}", on_off(status.irq.ack_error));
                println!("  PENDING_SEQ: {}", status.irq.pending_seq);
                println!("CORE_STATUS: 0x{:016x}", status.core.raw);
                println!("  CORE_READY: {}", yes_no(status.core.ready));
                println!("  CORE_BUSY: {}", yes_no(status.core.busy));
                println!(
                    "  LAST_RESULT: {} ({})",
                    status.core.result_name(),
                    status.core.result.code()
                );
                println!(
                    "  LAST_REASON: {} (0x{:x})",
                    status.core.reason_name(),
                    status.core.reason
                );
                println!("  LAST_SEQ: {}", status.core.seq);
                println!("DOORBELL_COUNT: {}", status.doorbell_count);
                match status.hps_notify {
                    Some(notify) => {
                        println!("HPS_NOTIFY: 0x{:016x}", notify.raw);
                        println!("  PENDING: {}", on_off(notify.pending));
                        println!("  NOTIFY_COUNT: {}", notify.count);
                    }
                    None => println!("HPS_NOTIFY: unsupported"),
                }
                0
            }
            Err(err) => {
                report_error(&err, Some(&device));
                1
            }
        },
        MboxCommand::SendEvent {
            device,
            bram_device,
            event_id,
            usb_tx_data,
            buf_offset,
            len,
            cookie,
            arg0,
            arg1,
            arg2,
            seq,
            timeout,
            no_wait_ack,
        } => {
            if let Some(text) = usb_tx_data {
                if event_id == u32::from(platform::M2S_EVENT_USB_TX_DATA)
                    && arg0.is_none()
                    && arg1.is_none()
                    && arg2.is_none()
                    && len.is_none()
                    && !no_wait_ack
                {
                    let bram_sel = selector(bram_device.clone(), 0);
                    return match hps.mbox_send_usb_tx_data(
                        &device,
                        &bram_sel,
                        buf_offset,
                        text.as_bytes(),
                        cookie,
                        seq,
                        timeout,
                    ) {
                        Ok(receipt) => {
                            println!("USB_TX_DATA event sent on '{device}':");
                            println!("  MBOX_SEQ:          {}", receipt.mbox_seq);
                            println!("  BUF_OFFSET:        0x{:x}", receipt.buf_offset);
                            println!("  LEN:               {} bytes", receipt.len);
                            println!("  COOKIE:            0x{:016x}", receipt.cookie);
                            println!(
                                "  EXPECTED_CHECKSUM: 0x{:016x}",
                                receipt.expected_checksum
                            );
                            0
                        }
                        Err(err) => {
                            report_error(&err, Some(&device));
                            1
                        }
                    };
                }
                let bram_sel = selector(bram_device.clone(), 0);
                if let Err(err) = hps
                    .open_m2s_queue(&bram_sel)
                    .and_then(|q| q.write_usb_tx_buf(buf_offset, text.as_bytes()).map_err(HpsError::Ipc))
                {
                    report_error(&err, Some(&bram_device));
                    return 1;
                }
                let eff_arg0 = arg0.unwrap_or(buf_offset);
                let eff_arg1 = arg1.unwrap_or_else(|| len.unwrap_or(text.len() as u64));
                let eff_arg2 = arg2.unwrap_or(cookie);
                return match hps.mbox_send_event(
                    &device,
                    event_id,
                    eff_arg0,
                    eff_arg1,
                    eff_arg2,
                    seq,
                    timeout,
                    !no_wait_ack,
                ) {
                    Ok(receipt) => {
                        println!("Mailbox event sent on '{device}':");
                        println!("  SEQ:      {}", receipt.seq);
                        println!("  EVENT_ID: 0x{:x}", receipt.event_id);
                        println!("  ARG0:     0x{:016x}", receipt.arg0);
                        println!("  ARG1:     0x{:016x}", receipt.arg1);
                        println!("  ARG2:     0x{:016x}", receipt.arg2);
                        0
                    }
                    Err(err) => {
                        report_error(&err, Some(&device));
                        1
                    }
                };
            }
            let eff_arg0 = arg0.unwrap_or(buf_offset);
            let eff_arg1 = arg1.unwrap_or_else(|| len.unwrap_or(0));
            let eff_arg2 = arg2.unwrap_or(cookie);
            match hps.mbox_send_event(
                &device,
                event_id,
                eff_arg0,
                eff_arg1,
                eff_arg2,
                seq,
                timeout,
                !no_wait_ack,
            ) {
                Ok(receipt) => {
                    println!("Mailbox event sent on '{device}':");
                    println!("  SEQ:      {}", receipt.seq);
                    println!("  EVENT_ID: 0x{:x}", receipt.event_id);
                    println!("  ARG0:     0x{:016x}", receipt.arg0);
                    println!("  ARG1:     0x{:016x}", receipt.arg1);
                    println!("  ARG2:     0x{:016x}", receipt.arg2);
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&device));
                    1
                }
            }
        }
    }
}

fn print_m2s_header(m2s: &M2sHeader) {
    println!(
        "M2S_EVENTS: magic 0x{:016x} ({}), version {}, slots {} x {} B",
        m2s.magic,
        if m2s.is_initialized() {
            "INGRM2S1 ok"
        } else {
            "uninitialized"
        },
        m2s.version,
        m2s.slot_count,
        m2s.slot_size
    );
    println!("  IPC_DOORBELL_EPOCH:   {}", m2s.ipc_doorbell_epoch);
    println!(
        "  PROD / CONS / PEND:   {} / {} / {}",
        m2s.prod_count,
        m2s.cons_count,
        m2s.pending_slots()
    );
    println!(
        "  OVERFLOW / MALFORMED: {} / {}",
        m2s.overflow_count, m2s.malformed_count
    );
    println!("  LAST_MBOX_SEQ:        {}", m2s.last_mbox_seq);
    println!("  USB_TX_DONE_COUNT:    {}", m2s.usb_tx_done_count);
    println!("  LAST_USB_TX_COOKIE:   0x{:016x}", m2s.last_usb_tx_cookie);
    println!("  LAST_USB_TX_LEN:      {}", m2s.last_usb_tx_len);
    println!(
        "  LAST_USB_TX_CHECKSUM: 0x{:016x}",
        m2s.last_usb_tx_checksum
    );
}

fn run_ipc(hps: &IngridHps, cmd: IpcCommand) -> i32 {
    match cmd {
        IpcCommand::Status {
            bram_device,
            mbox_device,
        } => {
            let bram_sel = selector(bram_device.clone(), 0);
            match hps.ipc_status(&bram_sel, &mbox_device) {
                Ok(snap) => {
                    let ver_str = match snap.version {
                        Some(KernelIpcVersion::V2) => "v2 (INGRIPC1 ok)",
                        Some(KernelIpcVersion::V1) => "v1 (legacy)",
                        None => "uninitialized",
                    };
                    println!(
                        "IPC: magic 0x{:016x}, version {} ({ver_str}), slots {} x {} B",
                        snap.header.magic,
                        snap.header.version,
                        snap.header.slot_count(),
                        snap.header.slot_size()
                    );
                    println!(
                        "  KERNEL_RX / TX / ERR: {} / {} / {}",
                        snap.counters.kernel_rx_count,
                        snap.counters.kernel_tx_count,
                        snap.counters.kernel_err_count
                    );
                    println!(
                        "  DROPPED_EVT / LATE_RSP: {} / {}",
                        snap.counters.dropped_events, snap.counters.late_rsp_count
                    );
                    print_m2s_header(&snap.m2s);
                    0
                }
                Err(err) => {
                    report_error(&err, Some(&bram_device));
                    1
                }
            }
        }
        IpcCommand::UsbTx {
            bram_device,
            mbox_device,
            data,
            buf_offset,
            cookie,
            timeout,
        } => {
            let bram_sel = selector(bram_device.clone(), 0);
            match hps.ipc_usb_tx(
                &bram_sel,
                &mbox_device,
                buf_offset,
                data.as_bytes(),
                cookie,
                timeout,
            ) {
                Ok(out) => {
                    let checksum_ok = out.done.checksum == out.receipt.expected_checksum
                        && out.done.len == out.receipt.len as u64
                        && out.done.transfer_cookie == out.receipt.cookie;
                    println!(
                        "IPC USB_TX_DATA {}: event_seq {}, mbox_seq {}, cookie 0x{:016x}, len {} bytes",
                        if checksum_ok { "OK" } else { "MISMATCH" },
                        out.done.event_seq,
                        out.done.mbox_seq,
                        out.done.transfer_cookie,
                        out.done.len
                    );
                    println!(
                        "  CHECKSUM: 0x{:016x} (expected 0x{:016x})",
                        out.done.checksum, out.receipt.expected_checksum
                    );
                    print_m2s_header(&out.m2s_after);
                    if checksum_ok { 0 } else { 1 }
                }
                Err(err) => {
                    report_error(&err, Some(&mbox_device));
                    1
                }
            }
        }
        IpcCommand::Smoke {
            bram_device,
            mbox_device,
            echo,
            usb_tx_data,
            buf_offset,
            cookie,
            timeout,
        } => {
            let bram_sel = selector(bram_device.clone(), 0);
            let usb_arg = usb_tx_data
                .as_ref()
                .map(|s| (buf_offset, s.as_bytes(), cookie));
            match hps.ipc_smoke(&bram_sel, &mbox_device, echo.as_bytes(), usb_arg, timeout) {
                Ok(out) => {
                    let echo_ok = out.echoed == echo.as_bytes();
                    println!("IPC smoke OK:");
                    println!("  PING uptime_ticks: {}", out.uptime_ticks);
                    println!(
                        "  ECHO ({}): {:?}",
                        if echo_ok { "match" } else { "MISMATCH" },
                        String::from_utf8_lossy(&out.echoed)
                    );
                    println!(
                        "  STATS: heartbeat {}, heap_used {}, heap_remaining {}, wfi_wakes {}",
                        out.stats.heartbeat_count,
                        out.stats.heap_used,
                        out.stats.heap_remaining,
                        out.stats.wfi_wakes
                    );
                    println!(
                        "  HOST_CALL_DONE: corr_id {}, outcome {}, data {:?}",
                        out.host_call.corr_id,
                        out.host_call.outcome,
                        String::from_utf8_lossy(&out.host_call.data)
                    );
                    let mut usb_ok = true;
                    if let Some(usb) = &out.usb_tx {
                        usb_ok = usb.done.checksum == usb.receipt.expected_checksum
                            && usb.done.len == usb.receipt.len as u64
                            && usb.done.transfer_cookie == usb.receipt.cookie;
                        println!(
                            "  USB_TX_DATA ({}): event_seq {}, cookie 0x{:016x}, len {}, checksum 0x{:016x}",
                            if usb_ok { "OK" } else { "MISMATCH" },
                            usb.done.event_seq,
                            usb.done.transfer_cookie,
                            usb.done.len,
                            usb.done.checksum
                        );
                    }
                    print_m2s_header(&out.m2s_after);
                    if echo_ok && usb_ok { 0 } else { 1 }
                }
                Err(err) => {
                    report_error(&err, Some(&mbox_device));
                    1
                }
            }
        }
    }
}

fn print_mbox_info(hps: &IngridHps, info: &MboxInfo) {
    println!("Device: {} (uio{})", info.device_name, info.index);
    println!("Device file: {}", info.dev_path);
    if hps.backend_name() == "linux" {
        println!(
            "Sysfs root: {}; device root: {}",
            hps.config().sysfs_root, hps.config().dev_root
        );
    } else {
        println!("Backend: {}", hps.backend_name());
    }
    if let Some(plan) = &info.plan {
        println!(
            "Physical window: 0x{:x}..0x{:x}",
            plan.physical_start,
            plan.physical_end()
        );
        println!(
            "Page size: {} bytes; mmap file offset: 0x{:x}",
            plan.page_size, plan.mmap_file_offset
        );
    }
    println!(
        "Declared register span: 0x{:x} bytes",
        info.declared_resource_length
    );
    println!(
        "ID: 0x{:016x} ({})",
        info.id_raw,
        if info.id_ok { "ok" } else { "MISMATCH" }
    );
    println!(
        "CAPS: 0x{:016x} (version {}, expected {}: {})",
        info.caps.raw,
        info.caps.version,
        info.expected_version,
        if info.caps_ok { "ok" } else { "MISMATCH" }
    );
    println!("  STAGE_SHADOW: {}", on_off(info.caps.stage_shadow));
    println!("  SEQ_ACK: {}", on_off(info.caps.seq_ack));
    println!("  OVERRUN flag: {}", on_off(info.caps.overrun_flag));
    println!("  ACK_ERROR flag: {}", on_off(info.caps.ack_error_flag));
    println!("  DOORBELL_COUNT: {}", on_off(info.caps.doorbell_count));
    println!("  HPS_NOTIFY: {}", on_off(info.caps.hps_notify));
}

fn run_boot(hps: &IngridHps, cmd: BootCommand) -> i32 {
    let BootCommand::Run {
        payload,
        opensbi,
        dtb,
        opensbi_addr,
        dtb_addr,
        kernel_addr,
        base,
        entry,
        seq,
        timeout,
        wait_mode,
        mode,
    } = cmd;
    let timeout_ms = timeout.unwrap_or(ingrid_hps::protocol::boot::DEFAULT_TIMEOUT_MS);
    let (resolved_base, resolved_entry, opensbi_cfg) = if mode == BootMode::OpenSbi {
        let Some(opensbi_path) = opensbi else {
            eprintln!("Error: --mode opensbi requires --opensbi <fw_jump.bin>");
            return 2;
        };
        let Some(dtb_path) = dtb else {
            eprintln!("Error: --mode opensbi requires --dtb <ingrid.dtb>");
            return 2;
        };
        let fw_addr = opensbi_addr.unwrap_or(OPENSBI_DEFAULT_FW_ADDR);
        let dtb_a = dtb_addr.unwrap_or(OPENSBI_DEFAULT_DTB_ADDR);
        let kern_addr = kernel_addr.or(base).unwrap_or(OPENSBI_DEFAULT_KERNEL_ADDR);
        let entry_pc = entry.unwrap_or(fw_addr);
        (
            fw_addr,
            entry_pc,
            Some(OpenSbiImages {
                opensbi_path,
                dtb_path,
                opensbi_addr: fw_addr,
                dtb_addr: dtb_a,
                kernel_addr: kern_addr,
            }),
        )
    } else {
        if opensbi.is_some() || dtb.is_some() {
            eprintln!("Error: --opensbi and --dtb are only valid with --mode opensbi");
            return 2;
        }
        let b = base.unwrap_or(platform::PAYLOAD_BASE);
        let e = entry.unwrap_or(b);
        (b, e, None)
    };
    let options = BootRunOptions {
        payload_path: payload.clone(),
        base: resolved_base,
        entry: resolved_entry,
        seq,
        timeout_ms,
        wait_mode,
        mode,
        opensbi: opensbi_cfg.clone(),
    };
    match hps.boot_run(&options) {
        Ok(outcome) => {
            if let Some(sbi) = &opensbi_cfg {
                println!(
                    "OpenSBI triple-stage: fw {} @ 0x{:x} ({} bytes), dtb {} @ 0x{:x}, kernel {} @ 0x{:x}",
                    sbi.opensbi_path,
                    sbi.opensbi_addr,
                    outcome.payload_len,
                    sbi.dtb_path,
                    sbi.dtb_addr,
                    payload,
                    sbi.kernel_addr
                );
            } else {
                println!("Payload: {} ({} bytes)", payload, outcome.payload_len);
            }
            println!(
                "Staging: base 0x{:x}, entry 0x{:x}, seq {}, mode {}, timeout {} ms",
                outcome.base,
                outcome.entry,
                outcome.seq,
                outcome.mode.name(),
                outcome.timeout_ms
            );
            if outcome.status.result == CoreResult::Rejected {
                println!(
                    "Core result: rejected (seq {}, reason {})",
                    outcome.status.seq,
                    outcome.status.reason_name()
                );
                let hint = match outcome.status.reason {
                    platform::BOOT_REASON_BAD_COMMAND => "REQ_META.cmd is not the BOOT command",
                    platform::BOOT_REASON_BAD_IMAGE => {
                        "the image is empty or outside the payload region"
                    }
                    platform::BOOT_REASON_BAD_ENTRY => {
                        "the entry is misaligned or outside the image"
                    }
                    platform::BOOT_REASON_UNEXPECTED => {
                        "a non-mailbox trap was taken by the bootloader"
                    }
                    platform::BOOT_REASON_ACK_MISMATCH => "the hardware reported ACK_ERROR",
                    platform::BOOT_REASON_INTERNAL => "internal bootloader error",
                    platform::BOOT_REASON_PAYLOAD_ACTIVE => {
                        "a payload is already running; restart the core before booting another image"
                    }
                    _ => "unknown reject reason",
                };
                println!(
                    "Error: the bootloader rejected the request: {} (0x{:x}): {}",
                    outcome.status.reason_name(),
                    outcome.status.reason,
                    hint
                );
                return 1;
            }

            println!(
                "Staged and verified {} bytes at 0x{:x}",
                outcome.payload_len, outcome.base
            );
            println!(
                "Request staged and verified: cmd BOOT, entry 0x{:x}, seq {}",
                outcome.entry, outcome.seq
            );
            println!(
                "Doorbell rung; waited up to {} ms (strategy: {})",
                outcome.timeout_ms,
                outcome.wait_strategy.name()
            );
            println!(
                "Core result: {} (seq {}, reason {})",
                outcome.status.result_name(),
                outcome.status.seq,
                outcome.status.reason_name()
            );

            if let Some(handoff) = outcome.handoff {
                println!(
                    "Handoff: magic 0x{:016x} seq {} state {} ({}) reason {} (0x{:x})",
                    handoff.magic,
                    handoff.seq,
                    handoff.state_name(),
                    handoff.state,
                    handoff.reason_name(),
                    handoff.reason
                );
                println!(
                    "Handoff: entry_pc 0x{:x} img_base 0x{:x} img_len {} mailbox_base 0x{:x}",
                    handoff.entry_pc,
                    handoff.img_base,
                    handoff.img_len,
                    handoff.mailbox_base
                );
            } else {
                println!("Error: the handoff record did not appear");
                return 1;
            }
            if let Some(evidence) = outcome.evidence {
                if evidence.published {
                    println!(
                        "Payload evidence: magic 0x{:016x} counter 0x{:x} -> 0x{:x} ({})",
                        evidence.second.magic,
                        evidence.first.counter,
                        evidence.second.counter,
                        if evidence.advancing { "advancing" } else { "unchanged" }
                    );
                } else {
                    println!(
                        "Payload evidence: result magic 0x{:016x}/0x{:016x} (expected 0x{:016x}); the payload has not published the result area",
                        evidence.first.magic,
                        evidence.second.magic,
                        platform::RESULT_MAGIC
                    );
                }
            } else {
                println!("Payload evidence: result area was not read");
                return 1;
            }
            0
        }
        Err(err) => {
            report_error(&err, Some("ingrid-mbox"));
            if let Ok(status) = hps.mbox_status("ingrid-mbox") {
                println!(
                    "  IRQ_STATUS: 0x{:016x} (pending {}, overrun {}, ack_error {}, pending_seq {})",
                    status.irq.raw,
                    on_off(status.irq.pending),
                    on_off(status.irq.overrun),
                    on_off(status.irq.ack_error),
                    status.irq.pending_seq
                );
                println!(
                    "  CORE_STATUS: 0x{:016x} (ready {}, busy {}, result {}, reason {}, seq {})",
                    status.core.raw,
                    yes_no(status.core.ready),
                    yes_no(status.core.busy),
                    status.core.result_name(),
                    status.core.reason_name(),
                    status.core.seq
                );
            }
            1
        }
    }
}

fn run_ghrd(hps: &IngridHps, cmd: GhrdCommand) -> i32 {
    match cmd {
        GhrdCommand::Status => match hps.ghrd_status() {
            Ok(outcome) => {
                println!(
                    "GHRD lightweight bridge: {}",
                    if outcome.bridge.enabled { "enabled" } else { "disabled" }
                );
                if !outcome.bridge.enabled {
                    println!("System ID: not read; run 'ghrd bridge enable' after loading the GHRD");
                    return 0;
                }
                if let Some(sysid) = outcome.sysid {
                    println!(
                        "System ID: 0x{:08x} (expected 0x{:08x})",
                        sysid.id, outcome.expected_sysid
                    );
                    println!("Timestamp: 0x{:08x}", sysid.timestamp);
                }
                if outcome.sysid_matches { 0 } else { 1 }
            }
            Err(err) => {
                report_error(&err, None);
                1
            }
        },
        GhrdCommand::Bridge(BridgeCommand::Enable) => match hps.enable_bridge() {
            Ok(outcome) => {
                println!(
                    "GHRD lightweight bridge enabled (reset 0x{:08x} -> 0x{:08x}, SYSID 0x{:08x})",
                    outcome.before, outcome.reset_readback, outcome.sysid.id
                );
                0
            }
            Err(err) => {
                report_error(&err, None);
                1
            }
        },
        GhrdCommand::Sysid => match hps.ghrd_sysid() {
            Ok(outcome) => {
                println!(
                    "System ID: 0x{:08x} (expected 0x{:08x})",
                    outcome.info.id, outcome.expected_sysid
                );
                println!("Timestamp: 0x{:08x}", outcome.info.timestamp);
                if outcome.matches { 0 } else { 1 }
            }
            Err(err) => {
                report_error(&err, None);
                1
            }
        },
        GhrdCommand::Led(LedCommand::Get) => match hps.led_get() {
            Ok(value) => {
                println!("LED PIO: 0x{:02x}", value);
                0
            }
            Err(err) => {
                report_error(&err, None);
                1
            }
        },
        GhrdCommand::Led(LedCommand::Set { value }) => match hps.led_set(value) {
            Ok(readback) => {
                println!("LED PIO: 0x{:02x}", readback.value);
                0
            }
            Err(err) => {
                report_error(&err, None);
                1
            }
        },
    }
}

fn print_restart_status(status: &RestartStatus) {
    println!(
        "CONTROL 0x{:08x}: CORE_RELEASE {}",
        status.control,
        yes_no(status.requested)
    );
    println!(
        "STATUS  0x{:08x}: HALTED {}, CORE_RELEASED {}, RESTART_CAPABLE {}",
        status.status,
        yes_no(status.halted),
        yes_no(status.released),
        yes_no(status.restart_capable)
    );
    if status.restart_capable {
        println!(
            "RESTART_STATUS 0x{:08x}: BUSY {}, DONE {}, CORE_HELD {}, STALL_ACTIVE {}, ERR_TIMEOUT {}, ERR_OVERLAP {}",
            status.restart_status_raw,
            yes_no(status.busy),
            yes_no(status.done),
            yes_no(status.core_held),
            yes_no(status.stall_active),
            yes_no(status.err_timeout),
            yes_no(status.err_overlap)
        );
        println!(
            "  FSM_STATE:   {} ({})",
            status.fsm_state.name(),
            status.fsm_state.code()
        );
        println!(
            "  LIVE_STAGE:  {} ({})",
            status.live_stage.name(),
            status.live_stage.code()
        );
        println!(
            "  FAULT_STAGE: {} ({})",
            status.fault_stage.name(),
            status.fault_stage.code()
        );
        println!("  RESTART_EPOCH:   {}", status.epoch);
        println!("  RESTART_TIMEOUT: {} cycles", status.timeout_cycles);
    }
}

fn run_core(hps: &IngridHps, cmd: CoreCommand) -> i32 {
    match cmd {
        CoreCommand::Release => match hps.core_release() {
            Ok(state) => {
                println!(
                    "CONTROL 0x{:08x}: CORE_RELEASE {}",
                    state.control, yes_no(state.requested)
                );
                println!(
                    "STATUS  0x{:08x}: HALTED {}, CORE_RELEASED {}",
                    state.status, yes_no(state.halted), yes_no(state.released)
                );
                if !state.requested || !state.released {
                    eprintln!(
                        "Error: {}",
                        GhrdError::CoreReleaseNotEffective {
                            requested: state.requested,
                            released: state.released
                        }
                    );
                    return 1;
                }
                0
            }
            Err(err) => {
                report_error(&err, None);
                1
            }
        },
        CoreCommand::Status => match hps.core_restart_status() {
            Ok(status) => {
                print_restart_status(&status);
                0
            }
            Err(err) => {
                report_error(&err, None);
                1
            }
        },
        CoreCommand::Restart {
            hold,
            auto_resume: _,
            timeout_ms,
            hw_timeout_cycles,
        } => {
            let options = CoreRestartOptions {
                auto_resume: !hold,
                hw_timeout_cycles,
                poll_timeout_ms: timeout_ms
                    .unwrap_or(ingrid_hps::ghrd::DEFAULT_RESTART_POLL_TIMEOUT_MS),
            };
            match hps.core_restart(&options) {
                Ok(outcome) => {
                    println!(
                        "Core restart completed (epoch {} -> {}, mode: {})",
                        outcome.epoch_before,
                        outcome.epoch_after,
                        if outcome.auto_resume {
                            "auto-resume"
                        } else {
                            "held in reset"
                        }
                    );
                    print_restart_status(&outcome.status);
                    0
                }
                Err(err) => {
                    report_error(&err, None);
                    1
                }
            }
        }
        CoreCommand::RestartClear { timeout, overlap } => {
            let (clear_timeout, clear_overlap) = if !timeout && !overlap {
                (true, true)
            } else {
                (timeout, overlap)
            };
            match hps.core_restart_clear_errors(clear_timeout, clear_overlap) {
                Ok(outcome) => {
                    println!(
                        "Restart error flags updated (cleared timeout: {}, cleared overlap: {})",
                        yes_no(outcome.cleared_timeout),
                        yes_no(outcome.cleared_overlap)
                    );
                    print_restart_status(&outcome.status);
                    0
                }
                Err(err) => {
                    report_error(&err, None);
                    1
                }
            }
        }
        CoreCommand::RestartTimeout { cycles } => match cycles {
            Some(cycles) => match hps.core_restart_set_timeout(cycles) {
                Ok(readback) => {
                    println!(
                        "RESTART_TIMEOUT set to {} cycles{}",
                        readback,
                        if readback == 0 {
                            " (watchdog disabled / infinite wait)"
                        } else {
                            ""
                        }
                    );
                    0
                }
                Err(err) => {
                    report_error(&err, None);
                    1
                }
            },
            None => match hps.core_restart_status() {
                Ok(status) => {
                    if !status.restart_capable {
                        report_error(&HpsError::Ghrd(GhrdError::RestartUnsupported), None);
                        return 1;
                    }
                    println!("RESTART_TIMEOUT: {} cycles", status.timeout_cycles);
                    0
                }
                Err(err) => {
                    report_error(&err, None);
                    1
                }
            },
        },
        CoreCommand::Reboot {
            payload,
            opensbi,
            dtb,
            opensbi_addr,
            dtb_addr,
            kernel_addr,
            no_stage,
            img_len,
            base,
            entry_pc,
            mode,
            wait_mode,
            seq,
            timeout_ms,
            hw_timeout_cycles,
            dev_mem,
        } => {
            let (source, resolved_base, resolved_entry, resolved_dtb_addr) = if no_stage {
                if mode == BootMode::OpenSbi {
                    eprintln!(
                        "Error: --no-stage is not supported with --mode opensbi \
                         (OpenSBI fw_jump mutates .data and patches the DTB in place; \
                         re-stage --opensbi, --dtb, and --payload instead)"
                    );
                    return 2;
                }
                let Some(len) = img_len else {
                    eprintln!("Error: --no-stage requires --img-len <BYTES>");
                    return 2;
                };
                let b = base.unwrap_or(platform::PAYLOAD_BASE);
                let e = entry_pc.unwrap_or(b);
                (RebootPayloadSource::ReuseDdr { img_len: len }, b, e, None)
            } else if mode == BootMode::OpenSbi {
                let Some(opensbi_path) = opensbi else {
                    eprintln!("Error: --mode opensbi requires --opensbi <fw_jump.bin>");
                    return 2;
                };
                let Some(dtb_path) = dtb else {
                    eprintln!("Error: --mode opensbi requires --dtb <ingrid.dtb>");
                    return 2;
                };
                let Some(kernel_path) = payload else {
                    eprintln!("Error: --mode opensbi requires --payload <kernel.bin>");
                    return 2;
                };
                let fw_addr = opensbi_addr.unwrap_or(OPENSBI_DEFAULT_FW_ADDR);
                let dtb_a = dtb_addr.unwrap_or(OPENSBI_DEFAULT_DTB_ADDR);
                let kern_addr = kernel_addr.or(base).unwrap_or(OPENSBI_DEFAULT_KERNEL_ADDR);
                let e = entry_pc.unwrap_or(fw_addr);
                (
                    RebootPayloadSource::StageOpenSbiFiles {
                        opensbi_path,
                        dtb_path,
                        kernel_path,
                        opensbi_addr: fw_addr,
                        dtb_addr: dtb_a,
                        kernel_addr: kern_addr,
                    },
                    fw_addr,
                    e,
                    Some(dtb_a),
                )
            } else if let Some(path) = payload {
                if opensbi.is_some() || dtb.is_some() {
                    eprintln!("Error: --opensbi and --dtb are only valid with --mode opensbi");
                    return 2;
                }
                let b = base.unwrap_or(platform::PAYLOAD_BASE);
                let e = entry_pc.unwrap_or(b);
                (RebootPayloadSource::StageFile(path), b, e, None)
            } else {
                eprintln!("Error: specify either --payload <FILE> or --no-stage --img-len <BYTES>");
                return 2;
            };
            let timeout_ms = timeout_ms.unwrap_or(ingrid_hps::protocol::boot::DEFAULT_TIMEOUT_MS);
            let ddr_sel = ddr_selector("ingrid-ddr".to_string(), 0, dev_mem);
            let opts = CoreRebootOptions {
                payload: source,
                base: resolved_base,
                entry: resolved_entry,
                mode,
                wait_mode,
                seq,
                timeout_ms,
                hw_timeout_cycles,
                ddr_selector: ddr_sel,
                dtb_addr: resolved_dtb_addr,
            };
            match hps.core_reboot(&opts) {
                Ok(report) => {
                    println!(
                        "Core reboot completed (epoch {} -> {}, mode: {}, DDR: {})",
                        report.restart.epoch_before,
                        report.restart.epoch_after,
                        report.mode.name(),
                        if report.staged_to_ddr {
                            format!(
                                "staged {} bytes at 0x{:x} (non-overlapping DDR preserved)",
                                report.payload_len, report.base
                            )
                        } else {
                            format!(
                                "reused {} bytes at 0x{:x} (zero DDR writes)",
                                report.payload_len, report.base
                            )
                        }
                    );
                    println!(
                        "Bootloader ready: CORE_READY {} (strategy: {})",
                        yes_no(report.ready_status.ready),
                        report.ready_wait_strategy.name()
                    );
                    println!(
                        "Boot handoff: entry 0x{:x}, seq {}, result {} (reason {}, strategy: {})",
                        report.entry,
                        report.boot.seq,
                        report.boot.status.result_name(),
                        report.boot.status.reason_name(),
                        report.boot.wait_strategy.name()
                    );
                    if report.boot.status.result == CoreResult::Rejected {
                        eprintln!(
                            "Error: bootloader rejected reboot handoff: {} (0x{:x})",
                            report.boot.status.reason_name(),
                            report.boot.status.reason
                        );
                        return 1;
                    }
                    if let Some(handoff) = report.boot.handoff {
                        println!(
                            "Handoff: magic 0x{:016x} seq {} state {} entry_pc 0x{:x} img_len {}",
                            handoff.magic,
                            handoff.seq,
                            handoff.state_name(),
                            handoff.entry_pc,
                            handoff.img_len
                        );
                    }
                    if let Some(evidence) = report.boot.evidence {
                        if evidence.published {
                            println!(
                                "Payload evidence: magic 0x{:016x} counter 0x{:x} -> 0x{:x} ({})",
                                evidence.second.magic,
                                evidence.first.counter,
                                evidence.second.counter,
                                if evidence.advancing {
                                    "advancing"
                                } else {
                                    "unchanged"
                                }
                            );
                        } else {
                            println!(
                                "Payload evidence: result magic 0x{:016x}/0x{:016x} (not yet published)",
                                evidence.first.magic, evidence.second.magic
                            );
                        }
                    }
                    0
                }
                Err(err) => {
                    report_error(&err, Some("ingrid-mbox"));
                    if matches!(
                        err,
                        HpsError::Ghrd(
                            GhrdError::RestartTimeout { .. } | GhrdError::RestartPollTimeout { .. }
                        ) | HpsError::Wait(WaitError::Timeout)
                            | HpsError::Boot(BootError::Wait(WaitError::Timeout))
                            | HpsError::Uio(UioError::IrqTimeout)
                    ) {
                        2
                    } else {
                        1
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ingrid_hps::BoundaryConfig;

    #[test]
    fn core_reboot_rejects_no_stage_in_opensbi_mode() {
        let hps = IngridHps::new(BoundaryConfig::default());
        let rc = run_core(
            &hps,
            CoreCommand::Reboot {
                payload: None,
                opensbi: None,
                dtb: None,
                opensbi_addr: None,
                dtb_addr: None,
                kernel_addr: None,
                no_stage: true,
                img_len: Some(135_656),
                base: None,
                entry_pc: None,
                mode: BootMode::OpenSbi,
                wait_mode: WaitMode::Poll,
                seq: None,
                timeout_ms: Some(1000),
                hw_timeout_cycles: None,
                dev_mem: false,
            },
        );
        assert_eq!(rc, 2);
    }
}
