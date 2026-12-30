//! Tokio async single-owner driver for the bidirectional IPC v2 channel.
//!
//! One driver task owns [`IpcTransport`], the [`AsyncIrqWaiter`], the pending
//! request correlation table, and the inbound event sender. Callers submit
//! outbound requests over a bounded typed command channel and receive a
//! `oneshot` response correlated by `corr_id`; inbound kernel events arrive on
//! a bounded Tokio channel; inbound kernel requests are dispatched through
//! [`HostRequestHandler`] with built-in `HOST_ECHO` and `HOST_GET_TIME`
//! handling.
//!
//! Two [`AsyncIrqWaiter`] implementations are provided:
//! - [`LinuxAsyncIrqWaiter`]: real `/dev/uioN` readiness through
//!   `tokio::io::unix::AsyncFd` while keeping the file descriptor owned and
//!   opaque inside the crate's [`crate::UioIrq`];
//! - [`SimAsyncIrqWaiter`]: the Verilator `SimBackend` adapter that wraps
//!   blocking `SimIrqWaiter`/`SimWaitClock` RPCs in bounded `spawn_blocking`
//!   chunks and cancels cleanly when outbound commands arrive.

use std::collections::{HashMap, VecDeque};
use std::fmt;
use std::future::Future;
use std::io;
use std::os::unix::io::{AsRawFd, RawFd};
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use tokio::sync::mpsc;
use tokio::sync::oneshot;
use tokio::task::JoinHandle;
use tokio::time::Instant;

use crate::config::BoundaryConfig;
use crate::error::{IpcError, MailboxError, UioError};
use crate::irq::IrqWaiter;
use crate::linux::uio::{self, UioIrq};
use crate::platform;
use crate::protocol::ipc::{
    decode_u32, decode_u64, HostCallDone, IpcStatus, IpcTransport, KernelStats, MessageKind,
    UsbTxDoneEvent, MAX_PAYLOAD_LEN, OP_ECHO, OP_EVT_BOOT_READY, OP_EVT_HEARTBEAT,
    OP_EVT_HOST_CALL_DONE, OP_EVT_USB_TX_DONE, OP_GET_STATS, OP_HOST_ECHO, OP_HOST_GET_TIME,
    OP_PING, OP_TEST_CALL_HPS,
};
use crate::protocol::m2s::validate_usb_tx_bounds;
use crate::sim::{SimBackend, SimClockConfig, SimClient, SimIrqWaiter, SimWaitClock};

pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// Async interrupt-event source consumed by the IPC driver task.
pub trait AsyncIrqWaiter: fmt::Debug + Send + Sync {
    /// Enables (re-arms) interrupt delivery.
    fn enable(&self) -> Result<(), UioError>;
    /// Disables (masks) interrupt delivery.
    fn disable(&self) -> Result<(), UioError>;
    /// Waits up to `timeout` for the next event, returning the cumulative
    /// event count. A bounded timeout expiry is reported as
    /// [`UioError::IrqTimeout`] so the driver can poll rings and retry.
    fn wait_irq(&self, timeout: Duration) -> BoxFuture<'_, Result<u32, UioError>>;
}

impl AsyncIrqWaiter for Box<dyn AsyncIrqWaiter> {
    fn enable(&self) -> Result<(), UioError> {
        (**self).enable()
    }

    fn disable(&self) -> Result<(), UioError> {
        (**self).disable()
    }

    fn wait_irq(&self, timeout: Duration) -> BoxFuture<'_, Result<u32, UioError>> {
        (**self).wait_irq(timeout)
    }
}

/// Polling-only [`AsyncIrqWaiter`] fallback used when `/dev/uioN` has no
/// interrupt line (`UIO_IRQ_NONE`); always reports `IrqNotAvailable` so the
/// driver transitions cleanly to periodic polling.
#[derive(Debug, Default, Clone, Copy)]
pub struct PollOnlyAsyncIrqWaiter;

impl AsyncIrqWaiter for PollOnlyAsyncIrqWaiter {
    fn enable(&self) -> Result<(), UioError> {
        Err(UioError::IrqNotAvailable)
    }

    fn disable(&self) -> Result<(), UioError> {
        Ok(())
    }

    fn wait_irq(&self, _timeout: Duration) -> BoxFuture<'_, Result<u32, UioError>> {
        Box::pin(async { Err(UioError::IrqNotAvailable) })
    }
}

// ---------------------------------------------------------------------------
// Linux /dev/uioN AsyncFd adapter
// ---------------------------------------------------------------------------

#[derive(Debug)]
struct UioIrqAsync {
    irq: UioIrq,
}

impl AsRawFd for UioIrqAsync {
    fn as_raw_fd(&self) -> RawFd {
        self.irq.raw_fd()
    }
}

/// Real Linux UIO interrupt source using `tokio::io::unix::AsyncFd`.
#[derive(Debug)]
pub struct LinuxAsyncIrqWaiter {
    fd: tokio::io::unix::AsyncFd<UioIrqAsync>,
    armed: AtomicBool,
}

impl LinuxAsyncIrqWaiter {
    /// Opens `/dev/uioN` for `device_name` (resolved through sysfs, never a
    /// guessed index) and registers its non-blocking descriptor with Tokio.
    ///
    /// Must be called within a Tokio runtime context (`AsyncFd` requires the
    /// runtime reactor).
    pub fn open(config: &BoundaryConfig, device_name: &str) -> Result<Self, UioError> {
        let devices = uio::discover_io_devices(&config.sysfs_root)?;
        let idx = uio::find_device_by_name(&devices, device_name)?;
        let irq = uio::open_irq_in(&config.dev_root, &devices[idx])?;
        Self::new(irq)
    }

    /// Registers an existing [`UioIrq`] (or file-backed stand-in) with Tokio.
    pub fn new(irq: UioIrq) -> Result<Self, UioError> {
        irq.ensure_nonblocking()?;
        let inner = UioIrqAsync { irq };
        // SAFETY: `inner.as_raw_fd()` stays open and refers to the same file
        // description for the entire lifetime of the AsyncFd because UioIrq
        // owns the File and never changes its descriptor.
        let fd = unsafe { tokio::io::unix::AsyncFd::register(inner) }.map_err(|err| {
            let (_, cause) = err.into_parts();
            UioError::Io(cause)
        })?;
        Ok(Self {
            fd,
            armed: AtomicBool::new(false),
        })
    }

    async fn wait_ready(&self, timeout: Duration) -> Result<u32, UioError> {
        if timeout.is_zero() {
            // Non-blocking probe: enable is not needed for an already pending
            // event; `read_count` returns WouldBlock when none is waiting.
            return match self.fd.get_ref().irq.read_count()? {
                Some(count) => {
                    self.armed.store(false, Ordering::Release);
                    Ok(count)
                }
                None => Err(UioError::IrqTimeout),
            };
        }
        if !self.armed.load(Ordering::Acquire) {
            self.enable()?;
        }
        let wait = async {
            loop {
                let mut guard = self.fd.readable().await.map_err(UioError::Io)?;
                let mut detail: Option<UioError> = None;
                let outcome = guard.try_io(|inner| match inner.get_ref().irq.read_count() {
                    Ok(Some(count)) => Ok(count),
                    Ok(None) => Err(io::Error::from(io::ErrorKind::WouldBlock)),
                    Err(err) => {
                        let io_err = io::Error::other(err.to_string());
                        detail = Some(err);
                        Err(io_err)
                    }
                });
                match outcome {
                    Ok(Ok(count)) => return Ok(count),
                    Ok(Err(err)) => {
                        return Err(detail.unwrap_or(UioError::Io(err)));
                    }
                    Err(_would_block) => continue,
                }
            }
        };
        let count = tokio::time::timeout(timeout, wait)
            .await
            .map_err(|_| UioError::IrqTimeout)??;
        self.armed.store(false, Ordering::Release);
        Ok(count)
    }
}

impl AsyncIrqWaiter for LinuxAsyncIrqWaiter {
    fn enable(&self) -> Result<(), UioError> {
        self.fd.get_ref().irq.enable()?;
        self.armed.store(true, Ordering::Release);
        Ok(())
    }

    fn disable(&self) -> Result<(), UioError> {
        self.armed.store(false, Ordering::Release);
        self.fd.get_ref().irq.disable()
    }

    fn wait_irq(&self, timeout: Duration) -> BoxFuture<'_, Result<u32, UioError>> {
        Box::pin(self.wait_ready(timeout))
    }
}

// ---------------------------------------------------------------------------
// Verilator SimBackend adapter
// ---------------------------------------------------------------------------

struct CancelOnDrop(Arc<AtomicBool>);

impl Drop for CancelOnDrop {
    fn drop(&mut self) {
        self.0.store(true, Ordering::Release);
    }
}

/// Default simulated-time slice per blocking `OP_IRQ_WAIT` RPC. This bounds
/// how long the simulator's `SimClient` mutex is held while advancing time,
/// so outbound commands queued on other tasks are not stalled.
pub const DEFAULT_SIM_IRQ_CHUNK_NS: u64 = 25_000;

/// Async interrupt waiter for the Verilator fabric simulator.
#[derive(Debug)]
pub struct SimAsyncIrqWaiter {
    client: SimClient,
    config: SimClockConfig,
    clock: Arc<SimWaitClock>,
    irq: Arc<SimIrqWaiter>,
    armed: Arc<AtomicBool>,
    chunk_ns: u64,
}

impl SimAsyncIrqWaiter {
    /// Opens the simulator mailbox IRQ snapshot and prepares bounded async
    /// waits using the backend's clock configuration.
    pub fn from_backend(backend: &SimBackend) -> Result<Self, UioError> {
        Self::new(backend.client().clone(), backend.clock_config())
    }

    /// Opens an IRQ snapshot over `client` with `config`.
    pub fn new(client: SimClient, config: SimClockConfig) -> Result<Self, UioError> {
        let irq = SimIrqWaiter::open_mbox(client.clone())?;
        let mut waiter = Self {
            client: client.clone(),
            config,
            clock: Arc::new(SimWaitClock::new(client, config)),
            irq: Arc::new(irq),
            armed: Arc::new(AtomicBool::new(false)),
            chunk_ns: DEFAULT_SIM_IRQ_CHUNK_NS,
        };
        waiter.rebuild_clock();
        Ok(waiter)
    }

    /// Wraps an already-created [`SimIrqWaiter`] (for tests/custom setups).
    pub fn from_irq_waiter(
        irq: SimIrqWaiter,
        client: SimClient,
        config: SimClockConfig,
    ) -> Self {
        let mut waiter = Self {
            client: client.clone(),
            config,
            clock: Arc::new(SimWaitClock::new(client, config)),
            irq: Arc::new(irq),
            armed: Arc::new(AtomicBool::new(false)),
            chunk_ns: DEFAULT_SIM_IRQ_CHUNK_NS,
        };
        waiter.rebuild_clock();
        waiter
    }

    fn rebuild_clock(&mut self) {
        let mut config = self.config;
        config.poll_step_ns = self.chunk_ns;
        self.clock = Arc::new(SimWaitClock::new(self.client.clone(), config));
    }

    /// Overrides the simulated-time wait chunk (clamped to at least 1 us).
    pub fn with_chunk_ns(mut self, chunk_ns: u64) -> Self {
        self.chunk_ns = chunk_ns.max(1_000);
        self.rebuild_clock();
        self
    }

    pub fn clock_config(&self) -> SimClockConfig {
        self.config
    }

    pub fn chunk_ns(&self) -> u64 {
        self.chunk_ns
    }

    async fn step_fallback(&self) -> Result<u32, UioError> {
        let clock = Arc::clone(&self.clock);
        let cancel = Arc::new(AtomicBool::new(false));
        let _cancel_guard = CancelOnDrop(cancel.clone());
        let task_cancel = cancel.clone();
        let task = tokio::task::spawn_blocking(move || {
            if task_cancel.load(Ordering::Acquire) {
                return;
            }
            crate::backend::WaitClock::sleep_poll(&*clock, Duration::ZERO);
        });
        match task.await {
            Ok(()) => Err(UioError::IrqTimeout),
            Err(join_err) => Err(UioError::Io(io::Error::other(format!(
                "simulator fallback step task failed: {join_err}"
            )))),
        }
    }
}

impl AsyncIrqWaiter for SimAsyncIrqWaiter {
    fn enable(&self) -> Result<(), UioError> {
        self.irq.enable_irq()?;
        self.armed.store(true, Ordering::Release);
        Ok(())
    }

    fn disable(&self) -> Result<(), UioError> {
        self.armed.store(false, Ordering::Release);
        self.irq.disable_irq()
    }

    fn wait_irq(&self, timeout: Duration) -> BoxFuture<'_, Result<u32, UioError>> {
        Box::pin(async move {
            if !self.armed.load(Ordering::Acquire) {
                match self.irq.enable_irq() {
                    Ok(()) => self.armed.store(true, Ordering::Release),
                    Err(UioError::IrqNotAvailable | UioError::IrqControlUnsupported) => {
                        // IRQ-less simulator configuration: advance simulated
                        // time so kernel timers/heartbeats continue to run.
                        return self.step_fallback().await;
                    }
                    Err(err) => return Err(err),
                }
            }

            let requested_ns = if timeout.is_zero() {
                0
            } else {
                timeout.as_nanos().min(u64::MAX as u128) as u64
            };
            let chunk_ns = if requested_ns == 0 {
                self.chunk_ns
            } else {
                requested_ns.min(self.chunk_ns)
            };

            let irq = Arc::clone(&self.irq);
            let armed = Arc::clone(&self.armed);
            let clock = Arc::clone(&self.clock);
            let cancel = Arc::new(AtomicBool::new(false));
            let _cancel_guard = CancelOnDrop(cancel.clone());
            let task_cancel = cancel.clone();
            let join = tokio::task::spawn_blocking(move || {
                if task_cancel.load(Ordering::Acquire) {
                    return Ok(None);
                }
                match irq.wait_irq(Some(Duration::from_nanos(chunk_ns))) {
                    Ok(count) => {
                        // Record delivery even if the awaiting future was
                        // cancelled: the simulator masks the IRQ on delivery.
                        armed.store(false, Ordering::Release);
                        Ok(Some(count))
                    }
                    Err(UioError::IrqTimeout) => Err(UioError::IrqTimeout),
                    Err(UioError::IrqNotAvailable | UioError::IrqControlUnsupported) => {
                        armed.store(false, Ordering::Release);
                        crate::backend::WaitClock::sleep_poll(&*clock, Duration::ZERO);
                        Ok(None)
                    }
                    Err(err) => Err(err),
                }
            });

            match join.await {
                Ok(Ok(Some(count))) => Ok(count),
                Ok(Ok(None)) => Err(UioError::IrqTimeout),
                Ok(Err(UioError::IrqNotAvailable | UioError::IrqControlUnsupported)) => {
                    Err(UioError::IrqTimeout)
                }
                Ok(Err(err)) => Err(err),
                Err(join_err) => Err(UioError::Io(io::Error::other(format!(
                    "simulator IRQ wait task failed: {join_err}"
                )))),
            }
        })
    }
}

// ---------------------------------------------------------------------------
// Host request handling / wire event types
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HostResponse {
    pub status: IpcStatus,
    pub payload: Vec<u8>,
}

impl HostResponse {
    pub fn ok(payload: impl Into<Vec<u8>>) -> Self {
        Self {
            status: IpcStatus::Ok,
            payload: payload.into(),
        }
    }

    pub fn error(status: IpcStatus) -> Self {
        Self {
            status,
            payload: Vec::new(),
        }
    }
}

/// Handler for inbound Kernel -> HPS requests (`HOST_ECHO`, `HOST_GET_TIME`,
/// and any future host-service opcodes).
pub trait HostRequestHandler: Send + Sync {
    fn handle(&self, opcode: u16, corr_id: u32, payload: &[u8]) -> HostResponse;
}

impl<F> HostRequestHandler for F
where
    F: Fn(u16, &[u8]) -> HostResponse + Send + Sync,
{
    fn handle(&self, opcode: u16, _corr_id: u32, payload: &[u8]) -> HostResponse {
        self(opcode, payload)
    }
}

/// Built-in host request handler implementing `HOST_ECHO` (echoes payload)
/// and `HOST_GET_TIME` (little-endian `u64` host time in nanoseconds).
#[derive(Debug, Default, Clone, Copy)]
pub struct BuiltInHostHandler;

fn host_time_ns() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos()
        .min(u128::from(u64::MAX)) as u64
}

impl HostRequestHandler for BuiltInHostHandler {
    fn handle(&self, opcode: u16, _corr_id: u32, payload: &[u8]) -> HostResponse {
        match opcode {
            OP_HOST_ECHO => HostResponse::ok(payload.to_vec()),
            OP_HOST_GET_TIME => HostResponse::ok(host_time_ns().to_le_bytes().to_vec()),
            _ => HostResponse::error(IpcStatus::BadOp),
        }
    }
}

/// Inbound Kernel -> HPS event delivered on the bounded event channel.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IpcEvent {
    pub ring_seq: u32,
    pub opcode: u16,
    pub payload: Vec<u8>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HeartbeatEvent {
    pub uptime_ticks: u64,
    pub heartbeat_count: u64,
}

impl IpcEvent {
    pub fn is_boot_ready(&self) -> bool {
        self.opcode == OP_EVT_BOOT_READY
    }

    pub fn is_heartbeat(&self) -> bool {
        self.opcode == OP_EVT_HEARTBEAT
    }

    pub fn is_host_call_done(&self) -> bool {
        self.opcode == OP_EVT_HOST_CALL_DONE
    }

    pub fn is_usb_tx_done(&self) -> bool {
        self.opcode == OP_EVT_USB_TX_DONE
    }

    pub fn boot_ready_uptime(&self) -> Option<u64> {
        if self.opcode != OP_EVT_BOOT_READY {
            return None;
        }
        decode_u64(&self.payload, 0)
    }

    pub fn heartbeat(&self) -> Option<HeartbeatEvent> {
        if self.opcode != OP_EVT_HEARTBEAT {
            return None;
        }
        Some(HeartbeatEvent {
            uptime_ticks: decode_u64(&self.payload, 0)?,
            heartbeat_count: decode_u64(&self.payload, 8)?,
        })
    }

    pub fn host_call_done(&self) -> Option<HostCallDone> {
        if self.opcode != OP_EVT_HOST_CALL_DONE {
            return None;
        }
        HostCallDone::decode(&self.payload)
    }

    pub fn usb_tx_done(&self) -> Option<UsbTxDoneEvent> {
        if self.opcode != OP_EVT_USB_TX_DONE {
            return None;
        }
        UsbTxDoneEvent::decode(&self.payload)
    }
}

/// Receipt returned once a `USB_TX_DATA` buffer write and `MBOX_CMD_EVENT`
/// doorbell have been serialized and dispatched to the M-mode monitor.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct UsbTxSendReceipt {
    pub mbox_seq: u32,
    pub buf_offset: u64,
    pub len: usize,
    pub cookie: u64,
    pub expected_checksum: u64,
}

/// Correlated reply to an HPS -> Kernel request.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IpcResponse {
    pub opcode: u16,
    pub status: IpcStatus,
    pub payload: Vec<u8>,
    pub ring_seq: u32,
}

impl IpcResponse {
    fn require_ok(&self) -> Result<(), IpcError> {
        if self.status == IpcStatus::Ok {
            Ok(())
        } else {
            Err(IpcError::RemoteStatus {
                opcode: self.opcode,
                status: self.status.code(),
            })
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AsyncIpcOptions {
    pub default_request_timeout: Duration,
    pub irq_wait_slice: Duration,
    pub poll_interval: Duration,
    pub command_channel_capacity: usize,
    pub event_channel_capacity: usize,
}

impl Default for AsyncIpcOptions {
    fn default() -> Self {
        Self {
            default_request_timeout: Duration::from_millis(2000),
            irq_wait_slice: Duration::from_millis(100),
            poll_interval: Duration::from_millis(10),
            command_channel_capacity: 32,
            event_channel_capacity: 64,
        }
    }
}

// ---------------------------------------------------------------------------
// Single-owner Tokio driver
// ---------------------------------------------------------------------------

enum Command {
    Request {
        opcode: u16,
        payload: Vec<u8>,
        timeout: Option<Duration>,
        reply: oneshot::Sender<Result<IpcResponse, IpcError>>,
    },
    SendMailboxEvent {
        event_id: u32,
        arg0: u64,
        arg1: u64,
        arg2: u64,
        timeout: Option<Duration>,
        reply: oneshot::Sender<Result<u32, IpcError>>,
    },
    SendUsbTxData {
        buf_offset: u64,
        data: Vec<u8>,
        cookie: u64,
        timeout: Option<Duration>,
        reply: oneshot::Sender<Result<UsbTxSendReceipt, IpcError>>,
    },
    Shutdown {
        reply: oneshot::Sender<()>,
    },
}

enum OutgoingMailboxEvent {
    Raw {
        event_id: u32,
        arg0: u64,
        arg1: u64,
        arg2: u64,
        deadline: Instant,
        reply: oneshot::Sender<Result<u32, IpcError>>,
    },
    UsbTx {
        buf_offset: u64,
        data: Vec<u8>,
        cookie: u64,
        deadline: Instant,
        reply: oneshot::Sender<Result<UsbTxSendReceipt, IpcError>>,
    },
}

impl OutgoingMailboxEvent {
    fn deadline(&self) -> Instant {
        match self {
            OutgoingMailboxEvent::Raw { deadline, .. }
            | OutgoingMailboxEvent::UsbTx { deadline, .. } => *deadline,
        }
    }

    fn fail(self, err: IpcError) {
        match self {
            OutgoingMailboxEvent::Raw { reply, .. } => {
                let _ = reply.send(Err(err));
            }
            OutgoingMailboxEvent::UsbTx { reply, .. } => {
                let _ = reply.send(Err(err));
            }
        }
    }
}

struct PendingRequest {
    opcode: u16,
    payload: Vec<u8>,
    reply: Option<oneshot::Sender<Result<IpcResponse, IpcError>>>,
    deadline: Instant,
    sent: bool,
}

struct OutgoingResponse {
    opcode: u16,
    corr_id: u32,
    status: IpcStatus,
    payload: Vec<u8>,
}

enum Wake {
    Command(Option<Command>),
    Irq(Result<u32, UioError>),
    Deadline,
    PollTick,
}

async fn wait_for_wake<W: AsyncIrqWaiter>(
    command_rx: &mut mpsc::Receiver<Command>,
    waiter: &Arc<W>,
    irq_slice: Duration,
    irq_enabled: bool,
    deadline: Option<Instant>,
    poll_interval: Duration,
) -> Wake {
    let mut command_fut = Box::pin(command_rx.recv());
    let mut irq_fut = if irq_enabled {
        Some(waiter.wait_irq(irq_slice))
    } else {
        None
    };
    let mut deadline_fut = deadline.map(|d| Box::pin(tokio::time::sleep_until(d)));
    let mut poll_fut = if !irq_enabled {
        Some(Box::pin(tokio::time::sleep(poll_interval)))
    } else {
        None
    };
    std::future::poll_fn(move |cx| {
        if let std::task::Poll::Ready(command) = command_fut.as_mut().poll(cx) {
            return std::task::Poll::Ready(Wake::Command(command));
        }
        if let Some(future) = irq_fut.as_mut() {
            if let std::task::Poll::Ready(result) = future.as_mut().poll(cx) {
                return std::task::Poll::Ready(Wake::Irq(result));
            }
        }
        if let Some(future) = deadline_fut.as_mut() {
            if let std::task::Poll::Ready(()) = future.as_mut().poll(cx) {
                return std::task::Poll::Ready(Wake::Deadline);
            }
        }
        if let Some(future) = poll_fut.as_mut() {
            if let std::task::Poll::Ready(()) = future.as_mut().poll(cx) {
                return std::task::Poll::Ready(Wake::PollTick);
            }
        }
        std::task::Poll::Pending
    })
    .await
}

struct Driver<W: AsyncIrqWaiter> {
    transport: IpcTransport,
    waiter: Arc<W>,
    handler: Arc<dyn HostRequestHandler>,
    event_tx: mpsc::Sender<IpcEvent>,
    options: AsyncIpcOptions,
    pending: HashMap<u32, PendingRequest>,
    outgoing_reqs: VecDeque<u32>,
    outgoing_resps: VecDeque<OutgoingResponse>,
    outgoing_mbox_events: VecDeque<OutgoingMailboxEvent>,
    need_ipc_wake: bool,
    last_doorbell_cmd: u64,
    next_corr_id: u32,
    irq_unavailable: bool,
    notify_supported: bool,
}

impl<W: AsyncIrqWaiter> Driver<W> {
    fn alloc_corr_id(&mut self) -> u32 {
        let id = self.next_corr_id;
        self.next_corr_id = self.next_corr_id.wrapping_add(1);
        if self.next_corr_id == 0 {
            self.next_corr_id = 1;
        }
        id
    }

    fn handle_command(&mut self, command: Command) -> bool {
        match command {
            Command::Request {
                opcode,
                payload,
                timeout,
                reply,
            } => {
                if payload.len() > MAX_PAYLOAD_LEN {
                    let _ = reply.send(Err(IpcError::PayloadTooLarge {
                        len: payload.len(),
                        max: MAX_PAYLOAD_LEN,
                    }));
                    return false;
                }
                let corr_id = self.alloc_corr_id();
                let budget = timeout.unwrap_or(self.options.default_request_timeout);
                let deadline = Instant::now() + budget;
                self.pending.insert(
                    corr_id,
                    PendingRequest {
                        opcode,
                        payload,
                        reply: Some(reply),
                        deadline,
                        sent: false,
                    },
                );
                self.outgoing_reqs.push_back(corr_id);
                false
            }
            Command::SendMailboxEvent {
                event_id,
                arg0,
                arg1,
                arg2,
                timeout,
                reply,
            } => {
                if u64::from(event_id) > platform::MBOX_REQ_META_FLAGS_MASK {
                    let _ = reply.send(Err(IpcError::Mailbox(MailboxError::FlagsOutOfRange)));
                    return false;
                }
                let budget = timeout.unwrap_or(self.options.default_request_timeout);
                let deadline = Instant::now() + budget;
                self.outgoing_mbox_events.push_back(OutgoingMailboxEvent::Raw {
                    event_id,
                    arg0,
                    arg1,
                    arg2,
                    deadline,
                    reply,
                });
                false
            }
            Command::SendUsbTxData {
                buf_offset,
                data,
                cookie,
                timeout,
                reply,
            } => {
                if !validate_usb_tx_bounds(buf_offset, data.len() as u64) {
                    let _ = reply.send(Err(IpcError::InvalidUsbTxRange {
                        buf_offset,
                        len: data.len(),
                        max: platform::M2S_USB_TX_BUF_SIZE as usize,
                    }));
                    return false;
                }
                let budget = timeout.unwrap_or(self.options.default_request_timeout);
                let deadline = Instant::now() + budget;
                self.outgoing_mbox_events.push_back(OutgoingMailboxEvent::UsbTx {
                    buf_offset,
                    data,
                    cookie,
                    deadline,
                    reply,
                });
                false
            }
            Command::Shutdown { reply } => {
                let _ = reply.send(());
                true
            }
        }
    }

    fn earliest_deadline(&self) -> Option<Instant> {
        let req_min = self.pending.values().map(|entry| entry.deadline).min();
        let ev_min = self
            .outgoing_mbox_events
            .iter()
            .map(OutgoingMailboxEvent::deadline)
            .min();
        match (req_min, ev_min) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (a, b) => a.or(b),
        }
    }

    fn expire_deadlines(&mut self, progressed: &mut bool) {
        let now = Instant::now();
        let expired: Vec<u32> = self
            .pending
            .iter()
            .filter(|(_, entry)| entry.deadline <= now)
            .map(|(corr_id, _)| *corr_id)
            .collect();
        for corr_id in expired {
            if let Some(entry) = self.pending.remove(&corr_id) {
                if let Some(reply) = entry.reply {
                    let _ = reply.send(Err(IpcError::Timeout));
                }
                *progressed = true;
            }
        }
        let mut remaining = VecDeque::with_capacity(self.outgoing_mbox_events.len());
        while let Some(ev) = self.outgoing_mbox_events.pop_front() {
            if ev.deadline() <= now {
                ev.fail(IpcError::Timeout);
                *progressed = true;
            } else {
                remaining.push_back(ev);
            }
        }
        self.outgoing_mbox_events = remaining;
    }

    fn poll_responses(&mut self, progressed: &mut bool) -> Result<bool, IpcError> {
        let mut freed_rsp = false;
        for _ in 0..crate::protocol::ipc::SLOT_COUNT {
            match self.transport.try_pop_f2h_rsp() {
                Ok(Some(message)) => {
                    *progressed = true;
                    freed_rsp = true;
                    if let Some(entry) = self.pending.remove(&message.corr_id) {
                        if let Some(reply) = entry.reply {
                            let _ = reply.send(Ok(IpcResponse {
                                opcode: message.opcode,
                                status: message.status,
                                payload: message.payload,
                                ring_seq: message.ring_seq,
                            }));
                        }
                    } else {
                        tracing::debug!(
                            corr_id = message.corr_id,
                            opcode = message.opcode,
                            "discarding late/uncorrelated IPC response"
                        );
                    }
                }
                Ok(None) => break,
                Err(err @ (IpcError::SequenceMismatch { .. } | IpcError::InvalidSlot(_))) => {
                    tracing::warn!(error = %err, "discarding malformed IPC response slot");
                    *progressed = true;
                    freed_rsp = true;
                }
                Err(err) => return Err(err),
            }
        }
        Ok(freed_rsp)
    }

    fn poll_requests(&mut self, progressed: &mut bool) -> Result<(), IpcError> {
        for _ in 0..crate::protocol::ipc::SLOT_COUNT {
            match self.transport.try_pop_f2h_req() {
                Ok(Some(message)) => {
                    *progressed = true;
                    match message.kind {
                        MessageKind::Event => {
                            let event = IpcEvent {
                                ring_seq: message.ring_seq,
                                opcode: message.opcode,
                                payload: message.payload,
                            };
                            match self.event_tx.try_send(event) {
                                Ok(()) => {}
                                Err(mpsc::error::TrySendError::Full(event)) => {
                                    tracing::warn!(
                                        opcode = event.opcode,
                                        "IPC event channel full; dropping inbound event"
                                    );
                                }
                                Err(mpsc::error::TrySendError::Closed(_)) => {}
                            }
                        }
                        MessageKind::Request => {
                            let response = self
                                .handler
                                .handle(message.opcode, message.corr_id, &message.payload);
                            let (status, payload) =
                                if response.payload.len() > MAX_PAYLOAD_LEN {
                                    tracing::warn!(
                                        opcode = message.opcode,
                                        len = response.payload.len(),
                                        "host request response exceeds slot capacity; replying INTERNAL"
                                    );
                                    (IpcStatus::Internal, Vec::new())
                                } else {
                                    (response.status, response.payload)
                                };
                            self.outgoing_resps.push_back(OutgoingResponse {
                                opcode: message.opcode,
                                corr_id: message.corr_id,
                                status,
                                payload,
                            });
                        }
                        MessageKind::Response | MessageKind::Unknown(_) => {
                            // Transport validation rejects these before returning.
                        }
                    }
                }
                Ok(None) => break,
                Err(err @ (IpcError::SequenceMismatch { .. } | IpcError::InvalidSlot(_))) => {
                    tracing::warn!(error = %err, "discarding malformed IPC request/event slot");
                    *progressed = true;
                }
                Err(err) => return Err(err),
            }
        }
        Ok(())
    }

    fn flush_outgoing(&mut self, progressed: &mut bool) -> Result<bool, IpcError> {
        let mut pushed_to_core = false;
        while let Some(&corr_id) = self.outgoing_reqs.front() {
            let Some(entry) = self.pending.get(&corr_id) else {
                self.outgoing_reqs.pop_front();
                continue;
            };
            if entry.sent {
                self.outgoing_reqs.pop_front();
                continue;
            }
            let opcode = entry.opcode;
            let payload = entry.payload.clone();
            match self
                .transport
                .try_push_h2f_req(opcode, corr_id, &payload)?
            {
                Some(_seq) => {
                    self.outgoing_reqs.pop_front();
                    if let Some(entry) = self.pending.get_mut(&corr_id) {
                        entry.sent = true;
                    }
                    *progressed = true;
                    pushed_to_core = true;
                }
                None => break,
            }
        }
        while let Some(response) = self.outgoing_resps.front() {
            match self.transport.try_push_h2f_rsp(
                response.opcode,
                response.corr_id,
                response.status,
                &response.payload,
            )? {
                Some(_seq) => {
                    self.outgoing_resps.pop_front();
                    *progressed = true;
                    pushed_to_core = true;
                }
                None => break,
            }
        }
        Ok(pushed_to_core)
    }

    fn acknowledge_notify(&mut self, progressed: &mut bool) -> Result<(), IpcError> {
        if !self.notify_supported {
            return Ok(());
        }
        match self.transport.mailbox.acknowledge_hps_notify() {
            Ok(still_pending) => {
                if still_pending {
                    *progressed = true;
                }
            }
            Err(MailboxError::HpsNotificationUnsupported) => {
                self.notify_supported = false;
            }
            Err(err) => return Err(err.into()),
        }
        Ok(())
    }

    fn flush_mailbox_events(&mut self, progressed: &mut bool) -> Result<bool, IpcError> {
        if self.outgoing_mbox_events.is_empty() {
            return Ok(false);
        }
        if self.transport.mailbox.irq_status()?.pending {
            return Ok(false);
        }
        let front = self.outgoing_mbox_events.pop_front().unwrap();
        match front {
            OutgoingMailboxEvent::Raw {
                event_id,
                arg0,
                arg1,
                arg2,
                reply,
                ..
            } => match self
                .transport
                .try_send_mailbox_event(event_id, arg0, arg1, arg2)
            {
                Ok(Some(mbox_seq)) => {
                    let _ = reply.send(Ok(mbox_seq));
                    *progressed = true;
                    Ok(true)
                }
                Ok(None) => {
                    // Race fallback: doorbell became pending; re-queue at front.
                    let _ = reply.send(Err(IpcError::QueueFull));
                    Ok(false)
                }
                Err(err) => {
                    let _ = reply.send(Err(err));
                    *progressed = true;
                    Ok(false)
                }
            },
            OutgoingMailboxEvent::UsbTx {
                buf_offset,
                data,
                cookie,
                reply,
                ..
            } => {
                let m2s = self.transport.m2s_queue();
                let expected_checksum = match m2s.write_usb_tx_buf(buf_offset, &data) {
                    Ok(sum) => sum,
                    Err(err) => {
                        let _ = reply.send(Err(err));
                        *progressed = true;
                        return Ok(false);
                    }
                };
                match self.transport.try_send_mailbox_event(
                    u32::from(platform::M2S_EVENT_USB_TX_DATA),
                    buf_offset,
                    data.len() as u64,
                    cookie,
                ) {
                    Ok(Some(mbox_seq)) => {
                        let _ = reply.send(Ok(UsbTxSendReceipt {
                            mbox_seq,
                            buf_offset,
                            len: data.len(),
                            cookie,
                            expected_checksum,
                        }));
                        *progressed = true;
                        Ok(true)
                    }
                    Ok(None) => {
                        let _ = reply.send(Err(IpcError::QueueFull));
                        Ok(false)
                    }
                    Err(err) => {
                        let _ = reply.send(Err(err));
                        *progressed = true;
                        Ok(false)
                    }
                }
            }
        }
    }

    fn tick(&mut self) -> Result<bool, IpcError> {
        let mut progressed = false;
        // W1C HPS_NOTIFY *before* polling the shared-BRAM rings so any core
        // publication arriving concurrently or afterward either appears in the
        // polls below or leaves HPS_NOTIFY.PENDING asserted for UIO re-arm.
        self.acknowledge_notify(&mut progressed)?;
        let freed_rsp = self.poll_responses(&mut progressed)?;
        self.poll_requests(&mut progressed)?;
        let pushed_to_core = self.flush_outgoing(&mut progressed)?;
        self.expire_deadlines(&mut progressed);
        let has_sent_pending = self.pending.values().any(|entry| entry.sent);
        if pushed_to_core || (freed_rsp && has_sent_pending) {
            self.need_ipc_wake = true;
        }
        // Serialize the single hardware mailbox doorbell cleanly:
        // dispatch one queued typed CMD_EVENT when idle, otherwise satisfy
        // any coalesced CMD_IPC wake when idle (zero OVERRUN, true coalescing).
        let sent_event = self.flush_mailbox_events(&mut progressed)?;
        if sent_event {
            self.last_doorbell_cmd = platform::MBOX_CMD_EVENT;
        } else if self.need_ipc_wake {
            let pending = self.transport.mailbox.irq_status()?.pending;
            if !pending {
                if self.transport.wake_core_if_idle()? {
                    self.last_doorbell_cmd = platform::MBOX_CMD_IPC;
                    self.need_ipc_wake = false;
                    progressed = true;
                }
            } else if self.last_doorbell_cmd == platform::MBOX_CMD_IPC {
                // An in-flight CMD_IPC doorbell is already pending in hardware
                // and will wake the core for all slots already published.
                self.need_ipc_wake = false;
            }
        }
        Ok(progressed)
    }

    fn fail_all_pending(&mut self) {
        for (_, entry) in self.pending.drain() {
            if let Some(reply) = entry.reply {
                let _ = reply.send(Err(IpcError::DriverStopped));
            }
        }
        while let Some(ev) = self.outgoing_mbox_events.pop_front() {
            ev.fail(IpcError::DriverStopped);
        }
    }

    fn finish(&mut self) {
        self.fail_all_pending();
        if let Err(err) = self.waiter.disable() {
            tracing::debug!(error = %err, "failed to disable UIO IRQ during shutdown");
        }
        if self.notify_supported {
            let _ = self.transport.mailbox.acknowledge_hps_notify();
        }
    }

    async fn run(mut self, mut command_rx: mpsc::Receiver<Command>) {
        loop {
            loop {
                match command_rx.try_recv() {
                    Ok(command) => {
                        if self.handle_command(command) {
                            self.finish();
                            return;
                        }
                    }
                    Err(mpsc::error::TryRecvError::Empty) => break,
                    Err(mpsc::error::TryRecvError::Disconnected) => {
                        self.finish();
                        return;
                    }
                }
            }

            match self.tick() {
                Ok(true) => {
                    // Keep the runtime fair when the channel is busy.
                    tokio::task::yield_now().await;
                    continue;
                }
                Ok(false) => {}
                Err(err) => {
                    tracing::error!(error = %err, "IPC driver stopped on transport error");
                    self.finish();
                    return;
                }
            }

            let next_deadline = self.earliest_deadline();
            let irq_enabled = !self.irq_unavailable;
            let doorbell_retry_needed =
                !self.outgoing_mbox_events.is_empty() || self.need_ipc_wake;
            let irq_slice = if doorbell_retry_needed {
                self.options.irq_wait_slice.min(self.options.poll_interval)
            } else {
                self.options.irq_wait_slice
            };
            let wake = wait_for_wake(
                &mut command_rx,
                &self.waiter,
                irq_slice,
                irq_enabled,
                next_deadline,
                self.options.poll_interval,
            )
            .await;

            match wake {
                Wake::Command(Some(command)) => {
                    if self.handle_command(command) {
                        self.finish();
                        return;
                    }
                }
                Wake::Command(None) => {
                    self.finish();
                    return;
                }
                Wake::Irq(Ok(count)) => {
                    tracing::trace!(count, "IPC driver observed UIO interrupt");
                }
                Wake::Irq(Err(UioError::IrqTimeout)) => {}
                Wake::Irq(Err(UioError::IrqNotAvailable | UioError::IrqControlUnsupported)) => {
                    tracing::info!("async IPC IRQ unavailable; using periodic polling");
                    self.irq_unavailable = true;
                }
                Wake::Irq(Err(err)) => {
                    tracing::warn!(error = %err, "async IPC IRQ wait failed; using periodic polling");
                    self.irq_unavailable = true;
                }
                Wake::Deadline => {}
                Wake::PollTick => {}
            }
        }
    }
}

#[derive(Debug, Clone)]
pub struct AsyncIpcClient {
    command_tx: mpsc::Sender<Command>,
}

impl AsyncIpcClient {
    pub async fn request(
        &self,
        opcode: u16,
        payload: &[u8],
        timeout: Option<Duration>,
    ) -> Result<IpcResponse, IpcError> {
        let (reply_tx, reply_rx) = oneshot::channel();
        self.command_tx
            .send(Command::Request {
                opcode,
                payload: payload.to_vec(),
                timeout,
                reply: reply_tx,
            })
            .await
            .map_err(|_| IpcError::DriverStopped)?;
        reply_rx.await.map_err(|_| IpcError::DriverStopped)?
    }

    pub async fn ping(&self) -> Result<u64, IpcError> {
        let response = self.request(OP_PING, &[], None).await?;
        response.require_ok()?;
        decode_u64(&response.payload, 0).ok_or_else(|| {
            IpcError::InvalidSlot("PING reply payload shorter than 8 bytes".to_string())
        })
    }

    pub async fn echo(&self, payload: &[u8]) -> Result<Vec<u8>, IpcError> {
        let response = self.request(OP_ECHO, payload, None).await?;
        response.require_ok()?;
        Ok(response.payload)
    }

    pub async fn get_stats(&self) -> Result<KernelStats, IpcError> {
        let response = self.request(OP_GET_STATS, &[], None).await?;
        response.require_ok()?;
        KernelStats::decode(&response.payload).ok_or_else(|| {
            IpcError::InvalidSlot("GET_STATS reply payload shorter than 48 bytes".to_string())
        })
    }

    /// Issues `TEST_CALL_HPS` (payload `timeout_ms u32 LE || tag`) and returns
    /// the kernel-assigned host-call correlation ID.
    pub async fn test_call_hps(&self, timeout_ms: u32, tag: &[u8]) -> Result<u32, IpcError> {
        let mut payload = Vec::with_capacity(4 + tag.len());
        payload.extend_from_slice(&timeout_ms.to_le_bytes());
        payload.extend_from_slice(tag);
        let response = self
            .request(OP_TEST_CALL_HPS, &payload, None)
            .await?;
        response.require_ok()?;
        decode_u32(&response.payload, 0).ok_or_else(|| {
            IpcError::InvalidSlot(
                "TEST_CALL_HPS reply payload shorter than 4 bytes".to_string(),
            )
        })
    }

    /// Serializes and sends a raw typed `MBOX_CMD_EVENT` doorbell through the
    /// single-owner IPC driver (waits for `IRQ_STATUS.PENDING == 0` so it
    /// never collides with `CMD_IPC` wakeups or causes `OVERRUN`).
    ///
    /// Does not filter `event_id` beyond the 24-bit wire width so negative
    /// tests can exercise M-mode monitor `malformed_count` rejection.
    pub async fn send_mailbox_event(
        &self,
        event_id: u32,
        arg0: u64,
        arg1: u64,
        arg2: u64,
        timeout: Option<Duration>,
    ) -> Result<u32, IpcError> {
        let (reply_tx, reply_rx) = oneshot::channel();
        self.command_tx
            .send(Command::SendMailboxEvent {
                event_id,
                arg0,
                arg1,
                arg2,
                timeout,
                reply: reply_tx,
            })
            .await
            .map_err(|_| IpcError::DriverStopped)?;
        reply_rx.await.map_err(|_| IpcError::DriverStopped)?
    }

    /// Stages `data` into uncached BRAM `USB_TX_BUF` at `buf_offset` (verified
    /// byte-for-byte inside the single-owner driver) and rings a serialized
    /// `MBOX_CMD_EVENT(M2S_EVENT_USB_TX_DATA)` doorbell with `cookie`.
    pub async fn send_usb_tx_data(
        &self,
        buf_offset: u64,
        data: &[u8],
        cookie: u64,
        timeout: Option<Duration>,
    ) -> Result<UsbTxSendReceipt, IpcError> {
        let (reply_tx, reply_rx) = oneshot::channel();
        self.command_tx
            .send(Command::SendUsbTxData {
                buf_offset,
                data: data.to_vec(),
                cookie,
                timeout,
                reply: reply_tx,
            })
            .await
            .map_err(|_| IpcError::DriverStopped)?;
        reply_rx.await.map_err(|_| IpcError::DriverStopped)?
    }
}

/// Handle to a spawned IPC driver task and its inbound event receiver.
pub struct AsyncIpc {
    client: AsyncIpcClient,
    events: mpsc::Receiver<IpcEvent>,
    command_tx: mpsc::Sender<Command>,
    join: Option<JoinHandle<()>>,
}

impl fmt::Debug for AsyncIpc {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AsyncIpc")
            .field("client", &self.client)
            .field("driving", &self.join.is_some())
            .finish()
    }
}

impl AsyncIpc {
    pub fn client(&self) -> AsyncIpcClient {
        self.client.clone()
    }

    pub fn events(&self) -> &mpsc::Receiver<IpcEvent> {
        &self.events
    }

    pub fn events_mut(&mut self) -> &mut mpsc::Receiver<IpcEvent> {
        &mut self.events
    }

    pub async fn next_event(&mut self) -> Option<IpcEvent> {
        self.events.recv().await
    }

    pub fn try_next_event(&mut self) -> Result<IpcEvent, mpsc::error::TryRecvError> {
        self.events.try_recv()
    }

    /// Sends a graceful shutdown command and waits for the driver task to
    /// finish (failing any remaining pending requests with `DriverStopped`).
    pub async fn shutdown(mut self) {
        let (reply_tx, reply_rx) = oneshot::channel();
        if self.command_tx.send(Command::Shutdown { reply: reply_tx }).await.is_ok() {
            let _ = reply_rx.await;
        }
        if let Some(join) = self.join.take() {
            let _ = join.await;
        }
    }
}

impl Drop for AsyncIpc {
    fn drop(&mut self) {
        if let Some(join) = self.join.take() {
            join.abort();
        }
    }
}

/// Spawns the single-owner Tokio IPC driver task.
///
/// Must be called within a Tokio runtime context. The waiter is kept inside
/// the driver task; the returned handle exposes the client and event stream.
pub fn spawn_ipc_driver<W>(
    transport: IpcTransport,
    waiter: W,
    handler: Arc<dyn HostRequestHandler>,
    options: AsyncIpcOptions,
) -> AsyncIpc
where
    W: AsyncIrqWaiter + 'static,
{
    let command_capacity = options.command_channel_capacity.max(1);
    let event_capacity = options.event_channel_capacity.max(1);
    let (command_tx, command_rx) = mpsc::channel(command_capacity);
    let (event_tx, events) = mpsc::channel(event_capacity);
    let driver = Driver {
        transport,
        waiter: Arc::new(waiter),
        handler,
        event_tx,
        options,
        pending: HashMap::new(),
        outgoing_reqs: VecDeque::new(),
        outgoing_resps: VecDeque::new(),
        outgoing_mbox_events: VecDeque::new(),
        need_ipc_wake: false,
        last_doorbell_cmd: 0,
        next_corr_id: 1,
        irq_unavailable: false,
        notify_supported: true,
    };
    let join = tokio::spawn(driver.run(command_rx));
    let client = AsyncIpcClient {
        command_tx: command_tx.clone(),
    };
    AsyncIpc {
        client,
        events,
        command_tx,
        join: Some(join),
    }
}



#[cfg(test)]
mod tests {
    use super::*;
    use crate::platform;
    use crate::protocol::bram::Bram;
    use crate::protocol::ipc::test_support::*;
    use crate::protocol::ipc::{
        HostCallDone, KernelStats, F2H_REQ_OFFSET, F2H_RSP_OFFSET, H2F_REQ_OFFSET,
        H2F_RSP_OFFSET, HOST_CALL_OK, IPC_MAGIC, KIND_EVENT, KIND_REQUEST, KIND_RESPONSE,
        OWNER_FREE, OWNER_READY, STATUS_BAD_OP, STATUS_OK,
    };
    use crate::protocol::mailbox::Mailbox;

    fn test_options() -> AsyncIpcOptions {
        AsyncIpcOptions {
            default_request_timeout: Duration::from_millis(200),
            irq_wait_slice: Duration::from_millis(5),
            poll_interval: Duration::from_millis(2),
            command_channel_capacity: 8,
            event_channel_capacity: 8,
        }
    }

    fn block_on<F: Future>(future: F) -> F::Output {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("build current-thread Tokio runtime")
            .block_on(future)
    }

    struct Harness {
        mem: SharedMem,
        mailbox: MockMailbox,
        waiter: MockAsyncIrqWaiter,
        ipc: AsyncIpc,
    }

    impl Harness {
        fn spawn(options: AsyncIpcOptions) -> Self {
            let mem = SharedMem::new(RAM_LEN);
            write_v2_header(&mem);
            let mailbox = MockMailbox::new();
            let waiter = MockAsyncIrqWaiter::new();
            let bram = Bram::from_mmio(mem.mmio());
            let mailbox_handle = Mailbox::from_mmio(mailbox.mmio());
            let transport = IpcTransport::attach(bram, mailbox_handle).expect("v2 attach");
            let ipc = spawn_ipc_driver(
                transport,
                waiter.clone(),
                Arc::new(BuiltInHostHandler),
                options,
            );
            Self {
                mem,
                mailbox,
                waiter,
                ipc,
            }
        }

        async fn wait_until<F: Fn() -> bool>(&self, condition: F, what: &str) {
            tokio::time::timeout(Duration::from_secs(2), async {
                while !condition() {
                    tokio::task::yield_now().await;
                }
            })
            .await
            .unwrap_or_else(|_| panic!("timed out waiting for {what}"));
        }

        async fn wait_slot_owner(&self, ring_offset: u64, slot: usize, owner: u32) {
            let mem = self.mem.clone();
            self.wait_until(
                move || {
                    raw_read_slot(&mem, ring_offset, slot).owner == owner
                },
                "slot owner transition",
            )
            .await;
        }

        async fn take_hps_push(&self, ring_offset: u64, slot: usize) -> RawSlot {
            self.wait_slot_owner(ring_offset, slot, OWNER_READY).await;
            let message = raw_read_slot(&self.mem, ring_offset, slot);
            raw_free_slot(&self.mem, ring_offset, slot);
            message
        }

        async fn wait_doorbell(&self) -> (u64, u64) {
            let mailbox = self.mailbox.clone();
            tokio::time::timeout(Duration::from_secs(2), async {
                loop {
                    if let Some(event) = mailbox.kernel_ack_doorbell() {
                        return event;
                    }
                    tokio::task::yield_now().await;
                }
            })
            .await
            .expect("timed out waiting for CMD_IPC doorbell")
        }

        fn inject_rsp(
            &self,
            slot: usize,
            seq: u32,
            corr_id: u32,
            opcode: u16,
            status: u16,
            payload: &[u8],
        ) {
            raw_write_slot(
                &self.mem,
                F2H_RSP_OFFSET,
                slot,
                seq,
                corr_id,
                opcode,
                KIND_RESPONSE,
                status,
                payload,
            );
            self.waiter.signal_irq();
        }

        fn inject_event(&self, slot: usize, seq: u32, opcode: u16, payload: &[u8]) {
            raw_write_slot(
                &self.mem,
                F2H_REQ_OFFSET,
                slot,
                seq,
                0,
                opcode,
                KIND_EVENT,
                STATUS_OK,
                payload,
            );
            self.waiter.signal_irq();
        }

        fn inject_request(
            &self,
            slot: usize,
            seq: u32,
            corr_id: u32,
            opcode: u16,
            payload: &[u8],
        ) {
            raw_write_slot(
                &self.mem,
                F2H_REQ_OFFSET,
                slot,
                seq,
                corr_id,
                opcode,
                KIND_REQUEST,
                STATUS_OK,
                payload,
            );
            self.waiter.signal_irq();
        }
    }

    fn encode_stats(stats: &KernelStats) -> Vec<u8> {
        let mut raw = Vec::with_capacity(48);
        for value in [
            stats.uptime_ticks,
            stats.heartbeat_count,
            stats.heap_used,
            stats.heap_remaining,
            stats.wfi_wakes,
            stats.uart_rx_total,
        ] {
            raw.extend_from_slice(&value.to_le_bytes());
        }
        raw
    }

    #[test]
    fn driver_flow1_ping_echo_get_stats_and_coalesced_doorbell() {
        block_on(async {
            let h = Harness::spawn(test_options());
            let client = h.ipc.client();

            // PING: request pushed with corr_id, doorbell CMD_IPC rung once.
            let ping_client = client.clone();
            let ping_task = tokio::spawn(async move { ping_client.ping().await });
            assert_eq!(
                h.wait_doorbell().await,
                (platform::MBOX_CMD_IPC, 1)
            );
            let ping_req = h.take_hps_push(H2F_REQ_OFFSET, 0).await;
            assert_eq!(ping_req.ring_seq, 1);
            assert_eq!(ping_req.opcode, OP_PING);
            assert_eq!(ping_req.kind, KIND_REQUEST);
            assert_ne!(ping_req.corr_id, 0);
            assert_eq!(ping_req.payload_len, 0);

            let uptime = 0x1122_3344_5566_7788u64;
            h.inject_rsp(
                0,
                1,
                ping_req.corr_id,
                OP_PING,
                STATUS_OK,
                &uptime.to_le_bytes(),
            );
            let got_uptime = tokio::time::timeout(Duration::from_secs(1), ping_task)
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            assert_eq!(got_uptime, uptime);

            // ECHO and GET_STATS are submitted while ECHO's doorbell remains
            // pending: wake_core_if_idle coalesces the burst without extra
            // doorbells or sticky OVERRUN.
            let echo_client = client.clone();
            let echo_task = tokio::spawn(async move { echo_client.echo(b"hello-v2").await });
            h.wait_slot_owner(H2F_REQ_OFFSET, 1, OWNER_READY).await;
            assert_eq!(h.mailbox.doorbell_count(), 2);

            let stats = KernelStats {
                uptime_ticks: 10,
                heartbeat_count: 2,
                heap_used: 64,
                heap_remaining: 1000,
                wfi_wakes: 5,
                uart_rx_total: 3,
            };
            let stats_client = client.clone();
            let stats_task =
                tokio::spawn(async move { stats_client.get_stats().await });
            h.wait_slot_owner(H2F_REQ_OFFSET, 2, OWNER_READY).await;
            let echo_req = h.take_hps_push(H2F_REQ_OFFSET, 1).await;
            assert_eq!(echo_req.ring_seq, 2);
            assert_eq!(echo_req.opcode, OP_ECHO);
            assert_eq!(echo_req.payload, b"hello-v2");

            // Submit one more request while pending is still set.
            let storm_client = client.clone();
            let storm_task =
                tokio::spawn(async move { storm_client.echo(b"burst").await });
            h.wait_slot_owner(H2F_REQ_OFFSET, 3, OWNER_READY).await;
            // All three slots were pushed; only the ECHO burst's single
            // doorbell was needed while PENDING was set.
            assert_eq!(h.mailbox.doorbell_count(), 2);
            assert!(!h.mailbox.overrun());
            assert_eq!(
                h.mailbox.kernel_ack_doorbell(),
                Some((platform::MBOX_CMD_IPC, 2))
            );
            let stats_req = h.take_hps_push(H2F_REQ_OFFSET, 2).await;
            let storm_req = h.take_hps_push(H2F_REQ_OFFSET, 3).await;
            assert_eq!(stats_req.ring_seq, 3);
            assert_eq!(storm_req.ring_seq, 4);

            // f2h_rsp cursor already consumed seq 1 at slot 0 for PING; the
            // next three responses use slots 1..3 with seqs 2..4.
            h.inject_rsp(
                1,
                2,
                echo_req.corr_id,
                OP_ECHO,
                STATUS_OK,
                b"hello-v2",
            );
            assert_eq!(
                tokio::time::timeout(Duration::from_secs(1), echo_task)
                    .await
                    .unwrap()
                    .unwrap()
                    .unwrap(),
                b"hello-v2"
            );
            h.inject_rsp(
                2,
                3,
                stats_req.corr_id,
                OP_GET_STATS,
                STATUS_OK,
                &encode_stats(&stats),
            );
            assert_eq!(
                tokio::time::timeout(Duration::from_secs(1), stats_task)
                    .await
                    .unwrap()
                    .unwrap()
                    .unwrap(),
                stats
            );
            h.inject_rsp(
                3,
                4,
                storm_req.corr_id,
                OP_ECHO,
                STATUS_OK,
                b"burst",
            );
            assert_eq!(
                tokio::time::timeout(Duration::from_secs(1), storm_task)
                    .await
                    .unwrap()
                    .unwrap()
                    .unwrap(),
                b"burst"
            );
            assert!(!h.mailbox.overrun());
            h.ipc.shutdown().await;
        });
    }

    #[test]
    fn driver_flow2_events_and_flow3_host_requests_replies_and_host_call_done() {
        block_on(async {
            let mut h = Harness::spawn(test_options());

            // Kernel-to-HPS notify level is acknowledged (W1C + readback) by
            // the driver before waiting again.
            h.mailbox.kernel_notify_hps();
            assert!(h.mailbox.hps_notify_pending());
            h.waiter.signal_irq();
            let mailbox = h.mailbox.clone();
            h.wait_until(
                move || !mailbox.hps_notify_pending(),
                "HPS_NOTIFY acknowledgement",
            )
            .await;
            assert_eq!(h.mailbox.hps_notify_count(), 1);

            // EVT_BOOT_READY and EVT_HEARTBEAT on the bounded event channel.
            let boot_uptime = 1234u64;
            h.inject_event(
                0,
                1,
                OP_EVT_BOOT_READY,
                &boot_uptime.to_le_bytes(),
            );
            let event = tokio::time::timeout(Duration::from_secs(1), h.ipc.next_event())
                .await
                .unwrap()
                .unwrap();
            assert!(event.is_boot_ready());
            assert_eq!(event.boot_ready_uptime(), Some(boot_uptime));

            let mut heartbeat = Vec::new();
            heartbeat.extend_from_slice(&5678u64.to_le_bytes());
            heartbeat.extend_from_slice(&9u64.to_le_bytes());
            h.inject_event(1, 2, OP_EVT_HEARTBEAT, &heartbeat);
            let event = tokio::time::timeout(Duration::from_secs(1), h.ipc.next_event())
                .await
                .unwrap()
                .unwrap();
            assert_eq!(
                event.heartbeat(),
                Some(HeartbeatEvent {
                    uptime_ticks: 5678,
                    heartbeat_count: 9,
                })
            );

            // HOST_ECHO -> built-in handler -> h2f_rsp + CMD_IPC doorbell.
            h.inject_request(2, 3, 77, OP_HOST_ECHO, b"ping-host");
            assert_eq!(h.wait_doorbell().await, (platform::MBOX_CMD_IPC, 1));
            let echo_reply = h.take_hps_push(H2F_RSP_OFFSET, 0).await;
            assert_eq!(echo_reply.ring_seq, 1);
            assert_eq!(echo_reply.corr_id, 77);
            assert_eq!(echo_reply.opcode, OP_HOST_ECHO);
            assert_eq!(echo_reply.kind, KIND_RESPONSE);
            assert_eq!(echo_reply.status, STATUS_OK);
            assert_eq!(echo_reply.payload, b"ping-host");

            // HOST_GET_TIME returns 8-byte little-endian host_time_ns.
            h.inject_request(3, 4, 78, OP_HOST_GET_TIME, &[]);
            assert_eq!(h.wait_doorbell().await, (platform::MBOX_CMD_IPC, 2));
            let time_reply = h.take_hps_push(H2F_RSP_OFFSET, 1).await;
            assert_eq!(time_reply.ring_seq, 2);
            assert_eq!(time_reply.corr_id, 78);
            assert_eq!(time_reply.opcode, OP_HOST_GET_TIME);
            assert_eq!(time_reply.status, STATUS_OK);
            assert_eq!(time_reply.payload.len(), 8);
            assert!(decode_u64(&time_reply.payload, 0).unwrap() > 0);

            // Unknown host request opcode gets BAD_OP with empty payload.
            h.inject_request(4, 5, 79, 0x9999, &[]);
            assert_eq!(h.wait_doorbell().await, (platform::MBOX_CMD_IPC, 3));
            let bad_reply = h.take_hps_push(H2F_RSP_OFFSET, 2).await;
            assert_eq!(bad_reply.ring_seq, 3);
            assert_eq!(bad_reply.corr_id, 79);
            assert_eq!(bad_reply.status, STATUS_BAD_OP);
            assert!(bad_reply.payload.is_empty());

            // EVT_HOST_CALL_DONE decode (TEST_CALL_HPS flow completion event).
            let mut done = Vec::new();
            done.extend_from_slice(&77u32.to_le_bytes());
            done.extend_from_slice(&HOST_CALL_OK.to_le_bytes());
            done.extend_from_slice(&0u16.to_le_bytes());
            done.extend_from_slice(&4u32.to_le_bytes());
            done.extend_from_slice(b"done");
            h.inject_event(5, 6, OP_EVT_HOST_CALL_DONE, &done);
            let event = tokio::time::timeout(Duration::from_secs(1), h.ipc.next_event())
                .await
                .unwrap()
                .unwrap();
            assert!(event.is_host_call_done());
            assert_eq!(
                event.host_call_done(),
                Some(HostCallDone {
                    corr_id: 77,
                    outcome: HOST_CALL_OK,
                    remote_status: 0,
                    data: b"done".to_vec(),
                })
            );
            h.ipc.shutdown().await;
        });
    }

    #[test]
    fn driver_out_of_order_replies_timeouts_late_response_discard_and_recovery() {
        block_on(async {
            let h = Harness::spawn(test_options());
            let client = h.ipc.client();

            // Two concurrent requests; driver coalesces their doorbell.
            let client_a = client.clone();
            let task_a = tokio::spawn(async move { client_a.echo(b"one").await });
            let client_b = client.clone();
            let task_b = tokio::spawn(async move { client_b.echo(b"two").await });
            h.wait_slot_owner(H2F_REQ_OFFSET, 0, OWNER_READY).await;
            h.wait_slot_owner(H2F_REQ_OFFSET, 1, OWNER_READY).await;
            assert_eq!(h.mailbox.doorbell_count(), 1);
            assert!(!h.mailbox.overrun());
            assert_eq!(h.wait_doorbell().await, (platform::MBOX_CMD_IPC, 1));
            let req_a = h.take_hps_push(H2F_REQ_OFFSET, 0).await;
            let req_b = h.take_hps_push(H2F_REQ_OFFSET, 1).await;
            assert_eq!(req_a.ring_seq, 1);
            assert_eq!(req_b.ring_seq, 2);
            assert_ne!(req_a.corr_id, req_b.corr_id);

            // Reply out of order: corr_b first (f2h_rsp seq 1), corr_a second
            // (f2h_rsp seq 2). Each oneshot must receive its own payload.
            h.inject_rsp(0, 1, req_b.corr_id, OP_ECHO, STATUS_OK, b"two");
            h.inject_rsp(1, 2, req_a.corr_id, OP_ECHO, STATUS_OK, b"one");
            let result_b = tokio::time::timeout(Duration::from_secs(1), task_b)
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            let result_a = tokio::time::timeout(Duration::from_secs(1), task_a)
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            assert_eq!(result_b, b"two");
            assert_eq!(result_a, b"one");

            // Requester timeout removes the pending entry.
            let timeout_client = client.clone();
            let timeout_task = tokio::spawn(async move {
                timeout_client
                    .request(OP_ECHO, b"slow", Some(Duration::from_millis(40)))
                    .await
            });
            h.wait_slot_owner(H2F_REQ_OFFSET, 2, OWNER_READY).await;
            assert_eq!(h.wait_doorbell().await, (platform::MBOX_CMD_IPC, 2));
            let timeout_req = h.take_hps_push(H2F_REQ_OFFSET, 2).await;
            assert_eq!(timeout_req.ring_seq, 3);
            let timed_out = tokio::time::timeout(Duration::from_secs(1), timeout_task)
                .await
                .unwrap()
                .unwrap();
            assert!(matches!(timed_out, Err(IpcError::Timeout)), "{timed_out:?}");

            // A late response for the expired correlation ID is still popped
            // (validating/advancing f2h_rsp seq), discarded, and does not
            // poison the following request.
            h.inject_rsp(
                2,
                3,
                timeout_req.corr_id,
                OP_ECHO,
                STATUS_OK,
                b"late",
            );
            h.wait_slot_owner(F2H_RSP_OFFSET, 2, OWNER_FREE).await;

            // Malformed out-of-sequence response slot is discarded/freed and
            // expected seq stays 4 (responses seq 1,2,3-late advanced it).
            assert_eq!(h.mem.read_u32(IPC_RAM_OFFSET), IPC_MAGIC as u32);
            raw_write_slot(
                &h.mem,
                F2H_RSP_OFFSET,
                3,
                99,
                4242,
                OP_ECHO,
                KIND_RESPONSE,
                STATUS_OK,
                &[],
            );
            h.waiter.signal_irq();
            h.wait_slot_owner(F2H_RSP_OFFSET, 3, OWNER_FREE).await;

            // The next valid response uses next slot (4) with seq 4 (the
            // mismatch did not advance expected seq).
            let next_client = client.clone();
            let next_task = tokio::spawn(async move { next_client.echo(b"ok").await });
            h.wait_slot_owner(H2F_REQ_OFFSET, 3, OWNER_READY).await;
            assert_eq!(h.wait_doorbell().await, (platform::MBOX_CMD_IPC, 3));
            let next_req = h.take_hps_push(H2F_REQ_OFFSET, 3).await;
            assert_eq!(next_req.ring_seq, 4);
            h.inject_rsp(4, 4, next_req.corr_id, OP_ECHO, STATUS_OK, b"ok");
            let recovered = tokio::time::timeout(Duration::from_secs(1), next_task)
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            assert_eq!(recovered, b"ok");

            // A non-OK reply is returned as an IpcResponse status; typed
            // helpers surface RemoteStatus.
            let err_client = client.clone();
            let err_task = tokio::spawn(async move { err_client.echo(b"bad").await });
            h.wait_slot_owner(H2F_REQ_OFFSET, 4, OWNER_READY).await;
            assert_eq!(h.wait_doorbell().await, (platform::MBOX_CMD_IPC, 4));
            let err_req = h.take_hps_push(H2F_REQ_OFFSET, 4).await;
            assert_eq!(err_req.ring_seq, 5);
            h.inject_rsp(
                5,
                5,
                err_req.corr_id,
                OP_ECHO,
                STATUS_BAD_OP,
                b"",
            );
            let err = tokio::time::timeout(Duration::from_secs(1), err_task)
                .await
                .unwrap()
                .unwrap()
                .unwrap_err();
            assert!(matches!(
                err,
                IpcError::RemoteStatus {
                    opcode: OP_ECHO,
                    status: STATUS_BAD_OP
                }
            ));
            assert!(!h.mailbox.overrun());
            assert!(!h.mailbox.ack_error());
            h.ipc.shutdown().await;
        });
    }

    #[test]
    fn driver_bounded_event_channel_drops_when_full_without_blocking() {
        block_on(async {
            let mut options = test_options();
            options.event_channel_capacity = 1;
            let mut h = Harness::spawn(options);

            // Inject two events in one drain pass: channel capacity is 1, so
            // the second try_send is dropped rather than blocking ring drain.
            h.inject_event(0, 1, OP_EVT_BOOT_READY, &1u64.to_le_bytes());
            h.inject_event(1, 2, OP_EVT_BOOT_READY, &2u64.to_le_bytes());
            h.wait_slot_owner(F2H_REQ_OFFSET, 0, OWNER_FREE).await;
            h.wait_slot_owner(F2H_REQ_OFFSET, 1, OWNER_FREE).await;

            let first = tokio::time::timeout(Duration::from_secs(1), h.ipc.next_event())
                .await
                .unwrap()
                .unwrap();
            assert_eq!(first.boot_ready_uptime(), Some(1));
            // Allow any stray dispatch to settle, then confirm no second event
            // was buffered.
            tokio::task::yield_now().await;
            assert!(matches!(
                h.ipc.try_next_event(),
                Err(mpsc::error::TryRecvError::Empty)
            ));
            // The driver remains healthy and dispatches later events.
            h.inject_event(2, 3, OP_EVT_BOOT_READY, &3u64.to_le_bytes());
            let third = tokio::time::timeout(Duration::from_secs(1), h.ipc.next_event())
                .await
                .unwrap()
                .unwrap();
            assert_eq!(third.boot_ready_uptime(), Some(3));
            h.ipc.shutdown().await;
        });
    }

    #[test]
    fn linux_async_irq_waiter_uses_asyncfd_readiness_and_timeouts() {
        use std::fs::File;
        use std::io::Write;
        use std::os::unix::io::FromRawFd;

        block_on(async {
            let mut fds = [0 as libc::c_int; 2];
            let rc = unsafe {
                libc::socketpair(
                    libc::AF_UNIX,
                    libc::SOCK_STREAM | libc::SOCK_CLOEXEC,
                    0,
                    fds.as_mut_ptr(),
                )
            };
            assert_eq!(rc, 0);
            let lib_file = unsafe { File::from_raw_fd(fds[0]) };
            let mut peer = unsafe { File::from_raw_fd(fds[1]) };
            let irq = UioIrq::from_file(lib_file);
            let waiter = LinuxAsyncIrqWaiter::new(irq).expect("register AsyncFd");

            // Non-blocking probe with no pending event.
            assert!(matches!(
                waiter.wait_irq(Duration::ZERO).await,
                Err(UioError::IrqTimeout)
            ));

            // Event already ready.
            peer.write_all(&5u32.to_ne_bytes()).unwrap();
            assert_eq!(
                waiter.wait_irq(Duration::from_secs(1)).await.unwrap(),
                5
            );

            // Delayed event wakes the Tokio reactor.
            let writer = std::thread::spawn(move || {
                std::thread::sleep(Duration::from_millis(25));
                peer.write_all(&9u32.to_ne_bytes()).unwrap();
                peer
            });
            assert_eq!(
                waiter.wait_irq(Duration::from_secs(2)).await.unwrap(),
                9
            );
            let _peer = writer.join().unwrap();

            // Timeout without an event.
            assert!(matches!(
                waiter.wait_irq(Duration::from_millis(20)).await,
                Err(UioError::IrqTimeout)
            ));
            waiter.disable().unwrap();
        });
    }

    #[test]
    fn driver_serializes_usb_tx_data_events_and_ipc_wakes_without_overrun() {
        block_on(async {
            let mut h = Harness::spawn(test_options());
            let client = h.ipc.client();

            // Enqueue a USB_TX_DATA event and a concurrent PING request; the
            // single-owner driver must serialize the single hardware doorbell
            // with zero OVERRUN and deliver both.
            let payload = b"serialized-usb-tx-payload";
            let expected_sum = crate::protocol::m2s::fnv1a_64(payload);
            let usb_client = client.clone();
            let usb_task = tokio::spawn(async move {
                usb_client
                    .send_usb_tx_data(16, payload, 0xCAFE_1234, Some(Duration::from_secs(1)))
                    .await
            });
            let ping_client = client.clone();
            let ping_task = tokio::spawn(async move { ping_client.ping().await });

            // First doorbell arrives: either CMD_EVENT or CMD_IPC depending on
            // task scheduling; ACK it and expect the second without OVERRUN.
            let first = h.wait_doorbell().await;
            assert!(!h.mailbox.overrun());
            let second = h.wait_doorbell().await;
            assert!(!h.mailbox.overrun());
            let cmds = [first.0, second.0];
            assert!(
                cmds.contains(&platform::MBOX_CMD_EVENT)
                    && cmds.contains(&platform::MBOX_CMD_IPC),
                "expected both CMD_EVENT and CMD_IPC doorbells, got {cmds:?}"
            );

            let receipt = tokio::time::timeout(Duration::from_secs(1), usb_task)
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            assert_eq!(receipt.buf_offset, 16);
            assert_eq!(receipt.len, payload.len());
            assert_eq!(receipt.cookie, 0xCAFE_1234);
            assert_eq!(receipt.expected_checksum, expected_sum);

            // Verify USB_TX_BUF bytes in shared BRAM match staged payload.
            let m2s = crate::protocol::m2s::M2sEventQueue::new(h.mem.mmio());
            assert_eq!(m2s.read_usb_tx_buf(16, payload.len()).unwrap(), payload);

            // Complete PING reply and inject OP_EVT_USB_TX_DONE event.
            let ping_req = h.take_hps_push(H2F_REQ_OFFSET, 0).await;
            h.inject_rsp(
                0,
                1,
                ping_req.corr_id,
                OP_PING,
                STATUS_OK,
                &999u64.to_le_bytes(),
            );
            assert_eq!(
                tokio::time::timeout(Duration::from_secs(1), ping_task)
                    .await
                    .unwrap()
                    .unwrap()
                    .unwrap(),
                999
            );

            let mut done_wire = Vec::with_capacity(32);
            done_wire.extend_from_slice(&7u32.to_le_bytes());
            done_wire.extend_from_slice(&receipt.mbox_seq.to_le_bytes());
            done_wire.extend_from_slice(&0xCAFE_1234u64.to_le_bytes());
            done_wire.extend_from_slice(&(payload.len() as u64).to_le_bytes());
            done_wire.extend_from_slice(&expected_sum.to_le_bytes());
            h.inject_event(0, 1, OP_EVT_USB_TX_DONE, &done_wire);

            let evt = tokio::time::timeout(Duration::from_secs(1), h.ipc.next_event())
                .await
                .unwrap()
                .unwrap();
            assert!(evt.is_usb_tx_done());
            assert_eq!(
                evt.usb_tx_done(),
                Some(UsbTxDoneEvent {
                    event_seq: 7,
                    mbox_seq: receipt.mbox_seq,
                    transfer_cookie: 0xCAFE_1234,
                    len: payload.len() as u64,
                    checksum: expected_sum,
                })
            );
            assert!(!h.mailbox.overrun());
            h.ipc.shutdown().await;
        });
    }
}
