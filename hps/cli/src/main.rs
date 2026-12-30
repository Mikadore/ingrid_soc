//! Thin first client of the `ingrid-hps` boundary library.
//!
//! Argument parsing is `clap`; diagnostics are routed through `tracing`.
//! All Linux UIO/`/dev/mem`/FPGA-manager mechanics and protocol behavior live
//! behind the library API, so this binary only parses arguments and prints
//! typed results returned by `IngridHps`.

use clap::{Parser, Subcommand};
use std::time::Duration;

use ingrid_hps::error::{
    BootError, BramError, GhrdError, HpsError, MailboxError, UioError, WaitError,
};
use ingrid_hps::platform;
use ingrid_hps::{
    AccessWidth, BootRunOptions, BoundaryConfig, BramSelector, CoreRestartOptions, CoreResult,
    IngridHps, MboxInfo, RestartStatus, UioIrqControlResult, WaitMode,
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

    /// GHRD BRAM playground commands.
    #[command(subcommand)]
    Bram(BramCommand),

    /// Ingrid mailbox inspection commands.
    #[command(subcommand)]
    Mbox(MboxCommand),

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
}

#[derive(Subcommand, Debug)]
enum BootCommand {
    Run {
        #[arg(long, value_name = "FILE")]
        payload: String,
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
        /// Bypass the active-payload guard and stage into BRAM even if a payload
        /// is already running. WARNING: overwriting BRAM while a payload/kernel
        /// is executing can corrupt its live code and data; run
        /// `ingrid-hps core restart` first for normal re-boots.
        #[arg(long)]
        force_restage: bool,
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
                "Error: map does not match the reviewed GHRD BRAM window 0xff220000..0xff23ffff"
            );
        }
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
        HpsError::Boot(BootError::PayloadActive(status)) => {
            eprintln!(
                "Error: refusing to stage payload into BRAM: a payload is already active \
                 (CORE_STATUS result={}, reason={}, seq={})",
                status.result_name(),
                status.reason_name(),
                status.seq
            );
            eprintln!(
                "Hint: run 'ingrid-hps core restart' first to return to the bootloader, \
                 or pass --force-restage to overwrite BRAM deliberately."
            );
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
        Command::Mbox(cmd) => run_mbox(&hps, cmd),
        Command::Boot(cmd) => run_boot(&hps, cmd),
        Command::Ghrd(cmd) => run_ghrd(&hps, cmd),
        Command::Core(cmd) => run_core(&hps, cmd),
    };
    std::process::exit(exit_code);
}

fn selector(device: String, map_index: usize) -> BramSelector {
    BramSelector { device, map_index }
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
        base,
        entry,
        seq,
        timeout,
        wait_mode,
        force_restage,
    } = cmd;
    let base = base.unwrap_or(platform::PAYLOAD_BASE);
    let entry = entry.unwrap_or(base);
    let timeout_ms = timeout.unwrap_or(ingrid_hps::protocol::boot::DEFAULT_TIMEOUT_MS);
    let options = BootRunOptions {
        payload_path: payload.clone(),
        base,
        entry,
        seq,
        timeout_ms,
        wait_mode,
        force_restage,
    };
    match hps.boot_run(&options) {
        Ok(outcome) => {
            println!("Payload: {} ({} bytes)", payload, outcome.payload_len);
            println!(
                "Staging: base 0x{:x}, entry 0x{:x}, seq {}, timeout {} ms",
                outcome.base, outcome.entry, outcome.seq, outcome.timeout_ms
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
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use clap::CommandFactory;
    use ingrid_hps::CoreStatus;

    #[test]
    fn boot_run_force_restage_flag_defaults_false_and_parses() {
        let cli_default =
            Cli::try_parse_from(["ingrid-hps", "boot", "run", "--payload", "kernel.bin"]).unwrap();
        match cli_default.command {
            Command::Boot(BootCommand::Run { force_restage, .. }) => assert!(!force_restage),
            other => panic!("unexpected command: {other:?}"),
        }

        let cli_forced = Cli::try_parse_from([
            "ingrid-hps",
            "boot",
            "run",
            "--payload",
            "kernel.bin",
            "--force-restage",
        ])
        .unwrap();
        match cli_forced.command {
            Command::Boot(BootCommand::Run { force_restage, .. }) => assert!(force_restage),
            other => panic!("unexpected command: {other:?}"),
        }
    }

    #[test]
    fn boot_run_help_warns_about_force_restage_and_recommends_core_restart() {
        let mut root = Cli::command();
        let boot_cmd = root.find_subcommand_mut("boot").unwrap();
        let run_cmd = boot_cmd.find_subcommand_mut("run").unwrap();
        let help = run_cmd.render_long_help().to_string();
        assert!(help.contains("--force-restage"), "{help}");
        assert!(help.contains("WARNING"), "{help}");
        assert!(help.contains("core restart"), "{help}");
    }

    #[test]
    fn payload_active_error_display_recommends_core_restart() {
        let raw = (1u64 << platform::MBOX_CORE_STATUS_SEQ_SHIFT)
            | (platform::MBOX_RESULT_ACCEPTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
            | (1u64 << platform::MBOX_CORE_STATUS_READY_BIT);
        let status = CoreStatus::decode(raw);
        let msg = HpsError::Boot(BootError::PayloadActive(status)).to_string();
        assert!(msg.contains("ingrid-hps core restart"), "{msg}");
        assert!(msg.contains("--force-restage"), "{msg}");
        assert!(msg.contains("result=accepted"), "{msg}");
    }
}
