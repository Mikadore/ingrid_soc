//! Error types shared by the public boundary API.

use std::fmt;
use std::io;

/// Hardware access failures reported by [`crate::mmio::Mmio`] before touching memory
/// or when a custom [`crate::mmio::MmioBackend`] transport fails.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AccessError {
    AccessOutOfBounds,
    AccessMisaligned,
    /// Underlying custom MMIO backend transport failed (for example, a
    /// Verilator simulator IPC error or broken socket).
    Transport(String),
}

impl fmt::Display for AccessError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            AccessError::AccessOutOfBounds => {
                f.write_str("access is outside the declared device region")
            }
            AccessError::AccessMisaligned => {
                f.write_str("access offset is not aligned for the requested width")
            }
            AccessError::Transport(message) => {
                write!(f, "MMIO backend transport error: {message}")
            }
        }
    }
}

impl std::error::Error for AccessError {}

/// UIO discovery, sysfs metadata, map planning, and mapping failures.
#[derive(Debug)]
pub enum UioError {
    NoDevicesFound,
    DeviceNotFound,
    AmbiguousName,
    NoMaps,
    MapNotFound,
    FileAccessError,
    MalformedData,
    InvalidPageSize,
    InvalidMapSize,
    InvalidResourceLength,
    MapOffsetOutOfRange,
    MapAddrUnaligned,
    PathTooLong,
    MapWindowMismatch,
    GhrdBramRangeMismatch,
    /// The interrupt wait deadline expired before an event arrived.
    IrqTimeout,
    /// The UIO node has no interrupt (`UIO_IRQ_NONE`): the kernel returned
    /// `EIO` from an IRQ read/write/poll.
    IrqNotAvailable,
    /// The UIO driver has no `irqcontrol` hook (`ENOSYS` on write).
    IrqControlUnsupported,
    /// `poll()` reported `POLLERR`/`POLLHUP`/`POLLNVAL` without readable data.
    IrqPollEvent { revents: i16 },
    /// EOF before the 4-byte interrupt count was read.
    IrqShortRead,
    /// The 4-byte irqcontrol value could not be written completely.
    IrqShortWrite,
    Io(io::Error),
}

fn poll_event_names(revents: i16) -> String {
    let mut names = Vec::new();
    if revents & libc::POLLERR != 0 {
        names.push("POLLERR");
    }
    if revents & libc::POLLHUP != 0 {
        names.push("POLLHUP");
    }
    if revents & libc::POLLNVAL != 0 {
        names.push("POLLNVAL");
    }
    if names.is_empty() {
        names.push("none");
    }
    names.join("|")
}

impl fmt::Display for UioError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            UioError::NoDevicesFound => f.write_str("no UIO devices found under class/uio"),
            UioError::DeviceNotFound => f.write_str("UIO device not found"),
            UioError::AmbiguousName => f.write_str("multiple UIO devices match the name"),
            UioError::NoMaps => f.write_str("device has no memory maps"),
            UioError::MapNotFound => f.write_str("map index not found"),
            UioError::FileAccessError => {
                f.write_str("cannot read UIO device metadata from sysfs")
            }
            UioError::MalformedData => f.write_str("malformed sysfs UIO attribute"),
            UioError::InvalidPageSize => f.write_str("invalid host page size"),
            UioError::InvalidMapSize => f.write_str("invalid UIO map size"),
            UioError::InvalidResourceLength => {
                f.write_str("declared resource length exceeds the mappable extent")
            }
            UioError::MapOffsetOutOfRange => f.write_str("sysfs map offset is out of range"),
            UioError::MapAddrUnaligned => f.write_str("sysfs map address is not page aligned"),
            UioError::PathTooLong => f.write_str("UIO device path is too long"),
            UioError::MapWindowMismatch => {
                f.write_str("device is not mapped at the expected mailbox HPS window")
            }
            UioError::GhrdBramRangeMismatch => f.write_str(
                "map does not match the reviewed GHRD BRAM window 0xff220000..0xff23ffff (131072 bytes)",
            ),
            UioError::IrqTimeout => f.write_str("timed out waiting for a UIO interrupt"),
            UioError::IrqNotAvailable => f.write_str(
                "UIO device has no interrupt attached (UIO_IRQ_NONE; kernel returned EIO)",
            ),
            UioError::IrqControlUnsupported => {
                f.write_str("UIO driver does not support irqcontrol writes (ENOSYS)")
            }
            UioError::IrqPollEvent { revents } => write!(
                f,
                "UIO interrupt poll reported {} (revents 0x{:x})",
                poll_event_names(*revents),
                revents
            ),
            UioError::IrqShortRead => {
                f.write_str("UIO interrupt read ended before the 4-byte event count")
            }
            UioError::IrqShortWrite => {
                f.write_str("UIO irqcontrol write did not accept all 4 bytes")
            }
            UioError::Io(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for UioError {}

impl From<io::Error> for UioError {
    fn from(err: io::Error) -> Self {
        UioError::Io(err)
    }
}

/// Mailbox open/protocol errors. The variants mirror the documented docs/19
/// contract and the legacy userspace library behavior.
#[derive(Debug)]
pub enum MailboxError {
    NoDevicesFound,
    DeviceNotFound,
    AmbiguousName,
    NoMaps,
    MapNotFound,
    FileAccessError,
    MalformedData,
    InvalidPageSize,
    InvalidMapSize,
    InvalidResourceLength,
    MapOffsetOutOfRange,
    MapAddrUnaligned,
    PathTooLong,
    MapWindowMismatch,
    GhrdBramRangeMismatch,
    Io(io::Error),
    Access(AccessError),
    NotIngridMbox,
    HpsNotificationUnsupported,
    StagingMismatch,
    SequenceOutOfRange,
}

impl fmt::Display for MailboxError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            MailboxError::NoDevicesFound => f.write_str("no UIO devices found under class/uio"),
            MailboxError::DeviceNotFound => f.write_str("UIO device not found"),
            MailboxError::AmbiguousName => f.write_str("multiple UIO devices match the name"),
            MailboxError::NoMaps => f.write_str("device has no memory maps"),
            MailboxError::MapNotFound => f.write_str("device has no map 0"),
            MailboxError::FileAccessError => {
                f.write_str("cannot read UIO device metadata from sysfs")
            }
            MailboxError::MalformedData => f.write_str("malformed sysfs UIO attribute"),
            MailboxError::InvalidPageSize => f.write_str("invalid host page size"),
            MailboxError::InvalidMapSize => f.write_str("invalid UIO map size"),
            MailboxError::InvalidResourceLength => {
                f.write_str("device map is smaller than the declared resource span")
            }
            MailboxError::MapOffsetOutOfRange => f.write_str("sysfs map offset is out of range"),
            MailboxError::MapAddrUnaligned => f.write_str("sysfs map address is not page aligned"),
            MailboxError::PathTooLong => f.write_str("UIO device path is too long"),
            MailboxError::MapWindowMismatch => {
                f.write_str("device is not mapped at the expected mailbox HPS window")
            }
            MailboxError::GhrdBramRangeMismatch => {
                f.write_str("map does not match the reviewed GHRD BRAM window")
            }
            MailboxError::Io(err) => write!(f, "{err}"),
            MailboxError::Access(err) => write!(f, "{err}"),
            MailboxError::NotIngridMbox => {
                f.write_str("the device is not the Ingrid mailbox (ID/CAPS mismatch)")
            }
            MailboxError::HpsNotificationUnsupported => f.write_str(
                "mailbox hardware does not support core-to-HPS notifications (CAPS bit 21 clear)",
            ),
            MailboxError::StagingMismatch => {
                f.write_str("the staging register readback did not match the request")
            }
            MailboxError::SequenceOutOfRange => {
                f.write_str("the request sequence does not fit the 32-bit mailbox fields")
            }
        }
    }
}

impl std::error::Error for MailboxError {}

impl From<UioError> for MailboxError {
    fn from(err: UioError) -> Self {
        match err {
            UioError::NoDevicesFound => MailboxError::NoDevicesFound,
            UioError::DeviceNotFound => MailboxError::DeviceNotFound,
            UioError::AmbiguousName => MailboxError::AmbiguousName,
            UioError::NoMaps => MailboxError::NoMaps,
            UioError::MapNotFound => MailboxError::MapNotFound,
            UioError::FileAccessError => MailboxError::FileAccessError,
            UioError::MalformedData => MailboxError::MalformedData,
            UioError::InvalidPageSize => MailboxError::InvalidPageSize,
            UioError::InvalidMapSize => MailboxError::InvalidMapSize,
            UioError::InvalidResourceLength => MailboxError::InvalidResourceLength,
            UioError::MapOffsetOutOfRange => MailboxError::MapOffsetOutOfRange,
            UioError::MapAddrUnaligned => MailboxError::MapAddrUnaligned,
            UioError::PathTooLong => MailboxError::PathTooLong,
            UioError::MapWindowMismatch => MailboxError::MapWindowMismatch,
            UioError::GhrdBramRangeMismatch => MailboxError::GhrdBramRangeMismatch,
            UioError::Io(err) => MailboxError::Io(err),
            // Interrupt errors are not produced by mailbox open/mapping; keep
            // their message if one is ever routed here.
            irq @ (UioError::IrqTimeout
            | UioError::IrqNotAvailable
            | UioError::IrqControlUnsupported
            | UioError::IrqPollEvent { .. }
            | UioError::IrqShortRead
            | UioError::IrqShortWrite) => MailboxError::Io(io::Error::other(irq.to_string())),
        }
    }
}

impl From<AccessError> for MailboxError {
    fn from(err: AccessError) -> Self {
        MailboxError::Access(err)
    }
}

/// Mailbox result-wait failures.
#[derive(Debug)]
pub enum WaitError {
    Timeout,
    StaleResult,
    DoorbellOverrun,
    AckError,
    SequenceOutOfRange,
    HpsNotificationUnsupported,
    NotIngridMbox,
    Irq(UioError),
    Access(AccessError),
}

impl fmt::Display for WaitError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            WaitError::Timeout => f.write_str("timed out waiting for the core result"),
            WaitError::StaleResult => {
                f.write_str("the core published a result for a different sequence")
            }
            WaitError::DoorbellOverrun => {
                f.write_str("the mailbox reports sticky OVERRUN (a doorbell was refused while PENDING was set)")
            }
            WaitError::AckError => {
                f.write_str("the mailbox reports sticky ACK_ERROR (an acknowledgement did not match PENDING_SEQ)")
            }
            WaitError::SequenceOutOfRange => {
                f.write_str("the request sequence does not fit the 32-bit mailbox fields")
            }
            WaitError::HpsNotificationUnsupported => f.write_str(
                "mailbox hardware does not support core-to-HPS notifications (CAPS bit 21 clear)",
            ),
            WaitError::NotIngridMbox => {
                f.write_str("the device is not the Ingrid mailbox (ID/CAPS mismatch)")
            }
            WaitError::Irq(err) => write!(f, "UIO interrupt wait failed: {err}"),
            WaitError::Access(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for WaitError {}

impl From<AccessError> for WaitError {
    fn from(err: AccessError) -> Self {
        WaitError::Access(err)
    }
}

impl From<UioError> for WaitError {
    fn from(err: UioError) -> Self {
        WaitError::Irq(err)
    }
}

/// BRAM staging protocols failures.
#[derive(Debug)]
pub enum BramError {
    ImageEmpty,
    ImageOutOfPayloadRegion,
    ImageVerifyMismatch(u64),
    WriteReadbackMismatch { actual: u64, expected: u64 },
    FillReadbackMismatch { offset: u64, actual: u64, expected: u64 },
    Access(AccessError),
}

impl fmt::Display for BramError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            BramError::ImageEmpty => f.write_str("payload image is empty"),
            BramError::ImageOutOfPayloadRegion => {
                f.write_str("image range is not fully inside the payload region")
            }
            BramError::ImageVerifyMismatch(offset) => write!(
                f,
                "staged image readback mismatch at image byte offset 0x{offset:x}"
            ),
            BramError::WriteReadbackMismatch { actual, expected } => write!(
                f,
                "readback 0x{actual:x} does not match written value 0x{expected:x}"
            ),
            BramError::FillReadbackMismatch {
                offset,
                actual,
                expected,
            } => write!(
                f,
                "readback 0x{actual:x} at offset 0x{offset:x} does not match written value 0x{expected:x}"
            ),
            BramError::Access(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for BramError {}

impl From<AccessError> for BramError {
    fn from(err: AccessError) -> Self {
        BramError::Access(err)
    }
}

impl From<UioError> for BramError {
    fn from(_err: UioError) -> Self {
        BramError::Access(AccessError::AccessOutOfBounds)
    }
}

/// Handoff wait failures.
#[derive(Debug)]
pub enum HandoffWaitError {
    Timeout,
    Access(AccessError),
}

impl fmt::Display for HandoffWaitError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            HandoffWaitError::Timeout => f.write_str("handoff record did not appear within the timeout"),
            HandoffWaitError::Access(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for HandoffWaitError {}

impl From<AccessError> for HandoffWaitError {
    fn from(err: AccessError) -> Self {
        HandoffWaitError::Access(err)
    }
}

/// Composable boot sequence errors.
#[derive(Debug)]
pub enum BootError {
    Mailbox(MailboxError),
    Wait(WaitError),
    Bram(BramError),
    Handoff(HandoffWaitError),
    PayloadTooLarge(u64),
    PayloadRead(io::ErrorKind, String),
}

impl fmt::Display for BootError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            BootError::Mailbox(err) => write!(f, "{err}"),
            BootError::Wait(err) => write!(f, "{err}"),
            BootError::Bram(err) => write!(f, "{err}"),
            BootError::Handoff(err) => write!(f, "{err}"),
            BootError::PayloadTooLarge(size) => write!(
                f,
                "payload file is larger than the payload region ({size} bytes)"
            ),
            BootError::PayloadRead(kind, message) => write!(
                f,
                "cannot read payload file ({kind:?}): {message}"
            ),
        }
    }
}

impl std::error::Error for BootError {}

impl From<MailboxError> for BootError {
    fn from(err: MailboxError) -> Self {
        BootError::Mailbox(err)
    }
}

impl From<WaitError> for BootError {
    fn from(err: WaitError) -> Self {
        BootError::Wait(err)
    }
}

impl From<BramError> for BootError {
    fn from(err: BramError) -> Self {
        BootError::Bram(err)
    }
}

impl From<HandoffWaitError> for BootError {
    fn from(err: HandoffWaitError) -> Self {
        BootError::Handoff(err)
    }
}

/// GHRD bridge / core bring-up controls failures.
#[derive(Debug)]
pub enum GhrdError {
    BridgeDisabled,
    OtherBridgesNotReset(u32),
    BridgeStillReset(u32),
    BridgeSysIdMismatch { actual: u32, expected: u32 },
    SysIdMismatch { actual: u32, expected: u32 },
    LedValueOutOfRange(u8),
    LedReadbackMismatch { actual: u32, expected: u32 },
    CoreReleaseNotEffective { requested: bool, released: bool },
    RestartUnsupported,
    RestartBusy,
    RestartOverlap,
    RestartTimeout { fault_stage: u8, stall_active: bool },
    RestartStalled { live_stage: u8 },
    RestartPendingError {
        err_timeout: bool,
        err_overlap: bool,
        stall_active: bool,
        fault_stage: u8,
    },
    RestartPollTimeout {
        busy: bool,
        stall_active: bool,
        live_stage: u8,
    },
    RestartEpochUnchanged { epoch: u32 },
    RestartAccess(AccessError),
    Io(io::Error),
    IoContext(String, io::Error),
}

impl GhrdError {
    pub fn message(&self) -> String {
        match self {
            GhrdError::BridgeDisabled => "GHRD lightweight bridge is disabled".to_string(),
            GhrdError::OtherBridgesNotReset(value) => format!(
                "another HPS/FPGA bridge is already out of reset (0x{value:08x}); refusing to replace the write-only L3 remap value"
            ),
            GhrdError::BridgeStillReset(v) => {
                format!("bridge reset readback still asserts reset (0x{v:08x})")
            }
            GhrdError::BridgeSysIdMismatch { actual, expected } => format!(
                "bridge is out of reset, but SYSID is 0x{actual:08x}, expected 0x{expected:08x}"
            ),
            GhrdError::SysIdMismatch { actual, expected } => format!(
                "loaded design ID 0x{actual:08x} does not match expected 0x{expected:08x}"
            ),
            GhrdError::LedValueOutOfRange(value) => {
                format!("LED value {value} is outside 0..127")
            }
            GhrdError::LedReadbackMismatch { actual, expected } => format!(
                "LED PIO readback 0x{actual:02x} did not match requested value 0x{expected:02x}"
            ),
            GhrdError::CoreReleaseNotEffective {
                requested,
                released,
            } => format!(
                "core release did not take effect (CONTROL.CORE_RELEASE {}, STATUS.CORE_RELEASED {}); load the reviewed GHRD and run 'ghrd bridge enable' first",
                yes_no(*requested),
                yes_no(*released)
            ),
            GhrdError::RestartUnsupported => {
                "ingrid_bringup hardware does not report RESTART_CAPABLE (STATUS bit 2 clear)".to_string()
            }
            GhrdError::RestartBusy => {
                "a core restart is already in progress (RESTART_STATUS.BUSY set)".to_string()
            }
            GhrdError::RestartOverlap => {
                "overlapping restart or core-release request was rejected by hardware (ERR_OVERLAP set)".to_string()
            }
            GhrdError::RestartTimeout {
                fault_stage,
                stall_active,
            } => format!(
                "core restart timed out in drain stage {fault_stage} (STALL_ACTIVE {})",
                yes_no(*stall_active)
            ),
            GhrdError::RestartStalled { live_stage } => format!(
                "cannot clear ERR_TIMEOUT while bus target remains stalled (STALL_ACTIVE yes, live stage {live_stage})"
            ),
            GhrdError::RestartPendingError {
                err_timeout,
                err_overlap,
                stall_active,
                fault_stage,
            } => format!(
                "unacknowledged restart error present (ERR_TIMEOUT {}, ERR_OVERLAP {}, STALL_ACTIVE {}, fault stage {fault_stage}); clear errors first",
                yes_no(*err_timeout),
                yes_no(*err_overlap),
                yes_no(*stall_active)
            ),
            GhrdError::RestartPollTimeout {
                busy,
                stall_active,
                live_stage,
            } => format!(
                "timed out polling core restart completion (BUSY {}, STALL_ACTIVE {}, live stage {live_stage})",
                yes_no(*busy),
                yes_no(*stall_active)
            ),
            GhrdError::RestartEpochUnchanged { epoch } => format!(
                "core restart reported DONE without advancing RESTART_EPOCH (still {epoch})"
            ),
            GhrdError::RestartAccess(err) => err.to_string(),
            GhrdError::Io(err) => format!("{err}"),
            GhrdError::IoContext(message, _err) => message.clone(),
        }
    }
}

impl From<AccessError> for GhrdError {
    fn from(err: AccessError) -> Self {
        GhrdError::RestartAccess(err)
    }
}

impl fmt::Display for GhrdError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message())
    }
}

impl std::error::Error for GhrdError {}

impl From<io::Error> for GhrdError {
    fn from(err: io::Error) -> Self {
        GhrdError::Io(err)
    }
}

fn yes_no(value: bool) -> &'static str {
    if value { "yes" } else { "no" }
}

/// FPGA manager adapter errors (documented, not hardware-verified).
#[derive(Debug)]
pub enum FpgaManagerError {
    ManagerNotFound(String),
    OverlayEndpointUnavailable(String),
    Io(io::Error),
}

impl fmt::Display for FpgaManagerError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            FpgaManagerError::ManagerNotFound(msg) => write!(f, "{msg}"),
            FpgaManagerError::OverlayEndpointUnavailable(msg) => write!(f, "{msg}"),
            FpgaManagerError::Io(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for FpgaManagerError {}

impl From<io::Error> for FpgaManagerError {
    fn from(err: io::Error) -> Self {
        FpgaManagerError::Io(err)
    }
}

/// Shared-BRAM bidirectional IPC v2 transport and async-driver failures.
#[derive(Debug)]
pub enum IpcError {
    /// The kernel IPC header magic has not been published yet.
    Uninitialized,
    /// The header magic is present but does not match `INGRIPC1`.
    InvalidMagic { actual: u64 },
    /// A recognizable header exists but its protocol version is not v2
    /// (for example, the legacy v1 kernel layout with `version = 1`).
    UnsupportedVersion(u64),
    /// The v2 header metadata does not match the generated IPC layout.
    InvalidHeader(String),
    /// A consumed slot carried an unexpected `ring_seq`.
    SequenceMismatch { expected: u32, actual: u32 },
    /// A consumed slot failed structural validation.
    InvalidSlot(String),
    /// The payload exceeds the 224-byte per-slot capacity.
    PayloadTooLarge { len: usize, max: usize },
    /// The target ring/slot is not free (non-blocking backpressure).
    QueueFull,
    /// The driver task is no longer running.
    DriverStopped,
    /// The kernel replied with a non-OK status for a typed request helper.
    RemoteStatus { opcode: u16, status: u16 },
    /// The request deadline expired before a matching response arrived.
    Timeout,
    /// Mailbox staging / doorbell failure while waking the core.
    Mailbox(MailboxError),
    /// Underlying MMIO access failure.
    Access(AccessError),
    /// UIO / interrupt waiter failure.
    Uio(UioError),
    /// Blocking mailbox wait failure.
    Wait(WaitError),
    /// Host I/O failure.
    Io(io::Error),
}

impl fmt::Display for IpcError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            IpcError::Uninitialized => {
                f.write_str("kernel IPC v2 header has not been published (magic missing)")
            }
            IpcError::InvalidMagic { actual } => write!(
                f,
                "unexpected kernel IPC header magic 0x{actual:016x} (expected 0x494e475249504331 \"INGRIPC1\")"
            ),
            IpcError::UnsupportedVersion(version) => {
                if *version == 1 {
                    f.write_str(
                        "kernel uses legacy IPC v1 (header version 1); this HPS driver requires IPC v2 (version 2)",
                    )
                } else {
                    write!(f, "unsupported kernel IPC version {version}; expected version 2")
                }
            }
            IpcError::InvalidHeader(message) => {
                write!(f, "invalid kernel IPC v2 header: {message}")
            }
            IpcError::SequenceMismatch { expected, actual } => write!(
                f,
                "slot ring_seq {actual} does not match expected sequence {expected}; slot was freed"
            ),
            IpcError::InvalidSlot(message) => write!(f, "invalid IPC slot: {message}"),
            IpcError::PayloadTooLarge { len, max } => write!(
                f,
                "IPC payload length {len} exceeds slot capacity {max}"
            ),
            IpcError::QueueFull => f.write_str("IPC ring slot is not free"),
            IpcError::DriverStopped => f.write_str("IPC driver task is no longer running"),
            IpcError::RemoteStatus { opcode, status } => write!(
                f,
                "kernel returned IPC status {status} for opcode 0x{opcode:04x}"
            ),
            IpcError::Timeout => f.write_str("timed out waiting for the IPC response"),
            IpcError::Mailbox(err) => write!(f, "{err}"),
            IpcError::Access(err) => write!(f, "{err}"),
            IpcError::Uio(err) => write!(f, "{err}"),
            IpcError::Wait(err) => write!(f, "{err}"),
            IpcError::Io(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for IpcError {}

impl From<AccessError> for IpcError {
    fn from(err: AccessError) -> Self {
        IpcError::Access(err)
    }
}

impl From<MailboxError> for IpcError {
    fn from(err: MailboxError) -> Self {
        IpcError::Mailbox(err)
    }
}

impl From<UioError> for IpcError {
    fn from(err: UioError) -> Self {
        IpcError::Uio(err)
    }
}

impl From<WaitError> for IpcError {
    fn from(err: WaitError) -> Self {
        IpcError::Wait(err)
    }
}

impl From<io::Error> for IpcError {
    fn from(err: io::Error) -> Self {
        IpcError::Io(err)
    }
}

/// Errors produced by hardware-access backends (e.g., simulator IPC transport
/// errors or explicit rejection of hardware-only operations in simulation).
#[derive(Debug)]
pub enum BackendError {
    /// Operation requires physical DE10-Nano HPS hardware (SoCFPGA bridges,
    /// SYSID/LED PIO, or Linux `fpga_manager`/configfs) that is intentionally
    /// not emulated by this backend.
    HardwareRequired {
        operation: &'static str,
        reason: String,
    },
    /// Protocol framing or unexpected-status failure on the simulator IPC link.
    SimProtocol(String),
    /// Socket I/O error communicating with the Verilator simulator.
    SimIo(io::Error),
}

impl fmt::Display for BackendError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            BackendError::HardwareRequired { operation, reason } => {
                write!(f, "'{operation}' requires physical DE10-Nano hardware: {reason}")
            }
            BackendError::SimProtocol(message) => {
                write!(f, "simulator IPC protocol error: {message}")
            }
            BackendError::SimIo(err) => {
                write!(f, "simulator IPC I/O error: {err}")
            }
        }
    }
}

impl std::error::Error for BackendError {}

impl From<io::Error> for BackendError {
    fn from(err: io::Error) -> Self {
        BackendError::SimIo(err)
    }
}

/// Unified library error for the high-level boundary facade and CLI.
#[derive(Debug)]
pub enum HpsError {
    Uio(UioError),
    Access(AccessError),
    Mailbox(MailboxError),
    Wait(WaitError),
    Bram(BramError),
    Boot(BootError),
    Ghrd(GhrdError),
    Fpga(FpgaManagerError),
    Backend(BackendError),
    Ipc(IpcError),
    Io(io::Error),
}

impl fmt::Display for HpsError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            HpsError::Uio(err) => write!(f, "{err}"),
            HpsError::Access(err) => write!(f, "{err}"),
            HpsError::Mailbox(err) => write!(f, "{err}"),
            HpsError::Wait(err) => write!(f, "{err}"),
            HpsError::Bram(err) => write!(f, "{err}"),
            HpsError::Boot(err) => write!(f, "{err}"),
            HpsError::Ghrd(err) => write!(f, "{err}"),
            HpsError::Fpga(err) => write!(f, "{err}"),
            HpsError::Backend(err) => write!(f, "{err}"),
            HpsError::Ipc(err) => write!(f, "{err}"),
            HpsError::Io(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for HpsError {}

impl From<UioError> for HpsError {
    fn from(err: UioError) -> Self {
        HpsError::Uio(err)
    }
}

impl From<AccessError> for HpsError {
    fn from(err: AccessError) -> Self {
        HpsError::Access(err)
    }
}

impl From<MailboxError> for HpsError {
    fn from(err: MailboxError) -> Self {
        HpsError::Mailbox(err)
    }
}

impl From<WaitError> for HpsError {
    fn from(err: WaitError) -> Self {
        HpsError::Wait(err)
    }
}

impl From<BramError> for HpsError {
    fn from(err: BramError) -> Self {
        HpsError::Bram(err)
    }
}

impl From<BootError> for HpsError {
    fn from(err: BootError) -> Self {
        HpsError::Boot(err)
    }
}

impl From<GhrdError> for HpsError {
    fn from(err: GhrdError) -> Self {
        HpsError::Ghrd(err)
    }
}

impl From<FpgaManagerError> for HpsError {
    fn from(err: FpgaManagerError) -> Self {
        HpsError::Fpga(err)
    }
}

impl From<BackendError> for HpsError {
    fn from(err: BackendError) -> Self {
        HpsError::Backend(err)
    }
}

impl From<IpcError> for HpsError {
    fn from(err: IpcError) -> Self {
        HpsError::Ipc(err)
    }
}

impl From<io::Error> for HpsError {
    fn from(err: io::Error) -> Self {
        HpsError::Io(err)
    }
}
