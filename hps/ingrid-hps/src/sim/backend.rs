//! Verilator simulation backend implementing [`HardwareBackend`], [`MmioBackend`],
//! [`WaitClock`], [`IrqWaiter`], and [`BringupBus`].

use std::io;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use crate::async_ipc::{AsyncIrqWaiter, SimAsyncIrqWaiter};
use crate::backend::{HardwareBackend, WaitClock};
use crate::error::{
    AccessError, BackendError, CacheCtrlError, DdrError, GhrdError, HpsError, MailboxError,
    UioError,
};
use crate::ghrd::{
    BridgeEnableOutcome, BringupBus, LedReadback, GHRD_BRAM_ADDR, GHRD_BRAM_SIZE,
    GHRD_BRAM_UIO_NAME,
};
use crate::hps::{BramSelector, FpgaManagerInfo, GhrdStatusOutcome, SysIdOutcome};
use crate::irq::{IrqWaiter, UioIrqControlResult, UioIrqInfo, UioIrqWaitResult};
use crate::mapping::{find_map_by_index, plan_map, UioDevice, UioMap};
use crate::mmio::{Mmio, MmioBackend};
use crate::platform;
use crate::protocol::bram::Bram;
use crate::protocol::cache_ctrl::{self, CacheCtrl};
use crate::protocol::ddr::{self, Ddr, DdrAccessMode, DdrSelector, DdrTransport};
use crate::protocol::mailbox::{self, Mailbox};
use crate::sim::protocol::{
    SimCallError, SimClient, SimCosimStats, SimDdrConfig, SimDdrStats, SimPingInfo, SimSpace,
    SimStatus,
};

const SIM_PAGE_SIZE: u64 = 4096;
const SIM_BRAM_INDEX: usize = 0;
const SIM_MBOX_INDEX: usize = 1;
const SIM_CACHE_CTRL_INDEX: usize = 2;
const SIM_DDR_INDEX: usize = 3;

/// Clock-advancement and timeout-scaling policy for [`SimBackend`].
///
/// Wall-clock polling intervals and multi-second timeouts are mapped into
/// deterministic simulated-time steps via `OP_STEP_NS` so integration tests
/// and interactive CLI sessions finish promptly while executing the exact
/// same protocol loops and timeout checks as real DE10-Nano hardware.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SimClockConfig {
    /// Simulated nanoseconds stepped per polling loop iteration (`wait_handoff`,
    /// `wait_result`, `core_restart`). Default: `10_000` ns (10 us = 500 cycles @ 50 MHz).
    pub poll_step_ns: u64,
    /// Simulated nanoseconds stepped for `boot_run` RESULT evidence checks.
    /// Default: `100_000` ns (100 us = 5,000 cycles @ 50 MHz).
    pub evidence_step_ns: u64,
    /// Divisor converting wall-clock timeouts into simulated time budgets.
    /// Default: `50` (2000 ms -> 40 ms sim time = 2M cycles @ 50 MHz).
    pub timeout_scale_div: u64,
    /// Simulated nanoseconds stepped after `core_release` or
    /// `core_restart --auto-resume` so CDC synchronizers and bootloader
    /// startup (`CORE_READY`) settle before returning to the caller.
    /// Default: `100_000` ns (100 us = 5,000 cycles @ 50 MHz). Set to `0` to disable.
    pub post_release_step_ns: u64,
}

impl Default for SimClockConfig {
    fn default() -> Self {
        Self {
            poll_step_ns: 10_000,
            evidence_step_ns: 100_000,
            timeout_scale_div: 50,
            post_release_step_ns: 100_000,
        }
    }
}

/// Deterministic simulated [`WaitClock`] backed by `OP_GET_TIME_NS` / `OP_STEP_NS`.
#[derive(Debug)]
pub struct SimWaitClock {
    client: SimClient,
    config: SimClockConfig,
    last_time_ns: AtomicU64,
    disconnected: AtomicBool,
}

impl SimWaitClock {
    pub fn new(client: SimClient, config: SimClockConfig) -> Self {
        Self {
            client,
            config,
            last_time_ns: AtomicU64::new(0),
            disconnected: AtomicBool::new(false),
        }
    }

    pub fn config(&self) -> SimClockConfig {
        self.config
    }

    fn step_sim(&self, duration_ns: u64) {
        if duration_ns == 0 || self.disconnected.load(Ordering::Acquire) {
            return;
        }
        match self.client.step_ns(duration_ns) {
            Ok(new_ns) => {
                self.last_time_ns.store(new_ns, Ordering::Release);
            }
            Err(err) => {
                tracing::warn!(error = %err, "simulator STEP_NS failed; ending wait loops");
                self.disconnected.store(true, Ordering::Release);
            }
        }
    }
}

impl WaitClock for SimWaitClock {
    fn now_ns(&self) -> u64 {
        if self.disconnected.load(Ordering::Acquire) {
            return u64::MAX;
        }
        match self.client.get_time_ns() {
            Ok(ns) => {
                self.last_time_ns.store(ns, Ordering::Release);
                ns
            }
            Err(err) => {
                tracing::warn!(error = %err, "simulator GET_TIME_NS failed; ending wait loops");
                self.disconnected.store(true, Ordering::Release);
                u64::MAX
            }
        }
    }

    fn scale_timeout_ns(&self, timeout: Duration) -> u64 {
        if timeout.is_zero() {
            return 0;
        }
        let div = u128::from(self.config.timeout_scale_div.max(1));
        let scaled = (timeout.as_nanos() / div).max(1);
        scaled.min(u64::MAX as u128) as u64
    }

    fn sleep_poll(&self, _interval: Duration) {
        self.step_sim(self.config.poll_step_ns);
    }

    fn sleep_evidence(&self, _interval: Duration) {
        self.step_sim(self.config.evidence_step_ns);
    }

    fn settle_after_core_release(&self) -> bool {
        if self.config.post_release_step_ns > 0 {
            self.step_sim(self.config.post_release_step_ns);
            true
        } else {
            false
        }
    }

    fn settle_before_evidence(&self) {
        if self.config.evidence_step_ns > 0 {
            self.step_sim(self.config.evidence_step_ns);
        }
    }
}

/// [`MmioBackend`] forwarding validated 8/16/32-bit reads and writes over
/// `SimClient` to a selected simulator address space (`BRAM`, `MBOX`, or `BRINGUP`).
#[derive(Debug)]
pub struct SimMmioBackend {
    client: SimClient,
    space: SimSpace,
    len: usize,
}

impl SimMmioBackend {
    pub fn new(client: SimClient, space: SimSpace, len: usize) -> Self {
        Self { client, space, len }
    }

    fn map_err(err: SimCallError, op: &str) -> AccessError {
        match err {
            SimCallError::Status(SimStatus::OutOfBounds) => AccessError::AccessOutOfBounds,
            SimCallError::Status(SimStatus::InvalidArg) => AccessError::AccessMisaligned,
            other => AccessError::Transport(other.into_backend_error(op).to_string()),
        }
    }
}

impl MmioBackend for SimMmioBackend {
    fn len(&self) -> usize {
        self.len
    }

    fn read8(&self, offset: usize) -> Result<u8, AccessError> {
        let value = self
            .client
            .read(self.space, offset as u64, 1)
            .map_err(|e| Self::map_err(e, "READ(8)"))?;
        Ok(value as u8)
    }

    fn read16(&self, offset: usize) -> Result<u16, AccessError> {
        let value = self
            .client
            .read(self.space, offset as u64, 2)
            .map_err(|e| Self::map_err(e, "READ(16)"))?;
        Ok(value as u16)
    }

    fn read32(&self, offset: usize) -> Result<u32, AccessError> {
        let value = self
            .client
            .read(self.space, offset as u64, 4)
            .map_err(|e| Self::map_err(e, "READ(32)"))?;
        Ok(value as u32)
    }

    fn write8(&self, offset: usize, value: u8) -> Result<(), AccessError> {
        self.client
            .write(self.space, offset as u64, 1, u64::from(value))
            .map_err(|e| Self::map_err(e, "WRITE(8)"))
    }

    fn write16(&self, offset: usize, value: u16) -> Result<(), AccessError> {
        self.client
            .write(self.space, offset as u64, 2, u64::from(value))
            .map_err(|e| Self::map_err(e, "WRITE(16)"))
    }

    fn write32(&self, offset: usize, value: u32) -> Result<(), AccessError> {
        self.client
            .write(self.space, offset as u64, 4, u64::from(value))
            .map_err(|e| Self::map_err(e, "WRITE(32)"))
    }

    fn write_bytes(&self, offset: usize, bytes: &[u8]) -> Result<(), AccessError> {
        if self.space == SimSpace::Ddr {
            return self
                .client
                .load_ddr(offset as u64, bytes)
                .map_err(|e| Self::map_err(e, "LOAD_DDR"));
        }
        let mut i = 0usize;
        if offset % 4 == 0 {
            while i + 4 <= bytes.len() {
                let word = u32::from_le_bytes([
                    bytes[i],
                    bytes[i + 1],
                    bytes[i + 2],
                    bytes[i + 3],
                ]);
                self.write32(offset + i, word)?;
                i += 4;
            }
        }
        while i < bytes.len() {
            self.write8(offset + i, bytes[i])?;
            i += 1;
        }
        Ok(())
    }

    fn read_bytes(&self, offset: usize, buf: &mut [u8]) -> Result<(), AccessError> {
        if self.space == SimSpace::Ddr {
            let data = self
                .client
                .read_ddr(offset as u64, buf.len())
                .map_err(|e| Self::map_err(e, "READ_DDR"))?;
            buf.copy_from_slice(&data);
            return Ok(());
        }
        let mut i = 0usize;
        if offset % 4 == 0 {
            while i + 4 <= buf.len() {
                let word = self.read32(offset + i)?;
                buf[i..i + 4].copy_from_slice(&word.to_le_bytes());
                i += 4;
            }
        }
        while i < buf.len() {
            buf[i] = self.read8(offset + i)?;
            i += 1;
        }
        Ok(())
    }
}

/// [`BringupBus`] routing `ingrid_bringup` register reads/writes to
/// `SimSpace::Bringup` (`space = 2`).
#[derive(Debug)]
pub struct SimBringupBus {
    client: SimClient,
}

impl SimBringupBus {
    pub fn new(client: SimClient) -> Self {
        Self { client }
    }

    fn validate_offset(offset: u64) -> Result<(), GhrdError> {
        if offset % 4 != 0 {
            return Err(GhrdError::RestartAccess(AccessError::AccessMisaligned));
        }
        let end = offset
            .checked_add(4)
            .ok_or(GhrdError::RestartAccess(AccessError::AccessOutOfBounds))?;
        if end > platform::BRINGUP_HPS_SPAN {
            return Err(GhrdError::RestartAccess(AccessError::AccessOutOfBounds));
        }
        Ok(())
    }

    fn map_err(err: SimCallError, op: &str) -> GhrdError {
        match err {
            SimCallError::Status(SimStatus::OutOfBounds) => {
                GhrdError::RestartAccess(AccessError::AccessOutOfBounds)
            }
            SimCallError::Status(SimStatus::InvalidArg) => {
                GhrdError::RestartAccess(AccessError::AccessMisaligned)
            }
            SimCallError::Backend(BackendError::SimIo(io_err)) => GhrdError::Io(io_err),
            other => GhrdError::Io(io::Error::other(other.into_backend_error(op).to_string())),
        }
    }
}

impl BringupBus for SimBringupBus {
    fn read_reg(&self, offset: u64) -> Result<u32, GhrdError> {
        Self::validate_offset(offset)?;
        let value = self
            .client
            .read(SimSpace::Bringup, offset, 4)
            .map_err(|e| Self::map_err(e, "BRINGUP READ"))?;
        Ok(value as u32)
    }

    fn write_reg(&self, offset: u64, value: u32) -> Result<(), GhrdError> {
        Self::validate_offset(offset)?;
        self.client
            .write(SimSpace::Bringup, offset, 4, u64::from(value))
            .map_err(|e| Self::map_err(e, "BRINGUP WRITE"))
    }
}

/// [`IrqWaiter`] modeling Linux `uio_pdrv_genirq` over the Verilator simulator
/// (`OP_IRQ_OPEN` / `OP_IRQ_SET_ENABLE` / `OP_IRQ_WAIT`).
#[derive(Debug)]
pub struct SimIrqWaiter {
    client: SimClient,
    supports_irq: bool,
    last_seen_count: AtomicU32,
}

impl SimIrqWaiter {
    /// Opens an IRQ handle for `ingrid-mbox`, snapshotting the current
    /// interrupt counter via `OP_IRQ_OPEN` so only subsequent interrupts wake it.
    pub fn open_mbox(client: SimClient) -> Result<Self, UioError> {
        let snap = client
            .irq_open()
            .map_err(|err| UioError::Io(io::Error::other(err.to_string())))?;
        Ok(Self {
            client,
            supports_irq: true,
            last_seen_count: AtomicU32::new(snap.count),
        })
    }

    /// Constructs a handle for an IRQ-less virtual UIO device (`ghrd-bram`,
    /// matching Linux `UIO_IRQ_NONE`).
    pub fn unavailable(client: SimClient) -> Self {
        Self {
            client,
            supports_irq: false,
            last_seen_count: AtomicU32::new(0),
        }
    }

    fn map_irq_err(err: SimCallError, op: &str) -> UioError {
        match err {
            SimCallError::Status(SimStatus::IrqTimeout) => UioError::IrqTimeout,
            SimCallError::Status(SimStatus::IrqNotAvailable) => UioError::IrqNotAvailable,
            SimCallError::Backend(BackendError::SimIo(io_err)) => UioError::Io(io_err),
            other => UioError::Io(io::Error::other(other.into_backend_error(op).to_string())),
        }
    }
}

impl IrqWaiter for SimIrqWaiter {
    fn enable_irq(&self) -> Result<(), UioError> {
        if !self.supports_irq {
            return Err(UioError::IrqNotAvailable);
        }
        self.client
            .irq_set_enable(true)
            .map_err(|e| Self::map_irq_err(e, "IRQ_SET_ENABLE(1)"))
    }

    fn disable_irq(&self) -> Result<(), UioError> {
        if !self.supports_irq {
            return Err(UioError::IrqNotAvailable);
        }
        self.client
            .irq_set_enable(false)
            .map_err(|e| Self::map_irq_err(e, "IRQ_SET_ENABLE(0)"))
    }

    fn wait_irq(&self, timeout: Option<Duration>) -> Result<u32, UioError> {
        if !self.supports_irq {
            return Err(UioError::IrqNotAvailable);
        }
        let last_seen = self.last_seen_count.load(Ordering::Acquire);
        let timeout_ns = match timeout {
            None => u64::MAX,
            Some(dur) => dur.as_nanos().min((u64::MAX - 1) as u128) as u64,
        };
        let new_count = self
            .client
            .irq_wait(last_seen, timeout_ns)
            .map_err(|e| Self::map_irq_err(e, "IRQ_WAIT"))?;
        self.last_seen_count.store(new_count, Ordering::Release);
        Ok(new_count)
    }
}

/// Out-of-band simulator harness controls (clock stepping, UART serial bridge,
/// IRQ availability fault injection, reset, BRAM preload, debug registers, and
/// clean server shutdown).
#[derive(Debug, Clone)]
pub struct SimControl {
    client: SimClient,
}

impl SimControl {
    pub fn new(client: SimClient) -> Self {
        Self { client }
    }

    pub fn ping(&self) -> Result<SimPingInfo, BackendError> {
        self.client.ping()
    }

    pub fn time_ns(&self) -> Result<u64, BackendError> {
        self.client.get_time_ns()
    }

    pub fn step_ns(&self, duration_ns: u64) -> Result<u64, BackendError> {
        self.client.step_ns(duration_ns)
    }

    /// Toggles simulated `UIO_IRQ_NONE` (`false` causes IRQ ops to return
    /// `UioError::IrqNotAvailable`).
    pub fn set_irq_available(&self, available: bool) -> Result<(), BackendError> {
        self.client.set_irq_available(available)
    }

    /// Asserts hard `base_reset`; `reload_bootloader = true` reloads the
    /// simulator's `--bootloader` binary into BRAM.
    pub fn reset(&self, reload_bootloader: bool) -> Result<(), BackendError> {
        self.client.reset(reload_bootloader)
    }

    /// Bulk-loads bytes directly into simulated shared BRAM at `byte_offset`.
    pub fn load_bram(&self, byte_offset: u64, bytes: &[u8]) -> Result<(), BackendError> {
        self.client.load_bram(byte_offset, bytes)
    }

    /// Bulk-loads bytes directly into the shared 64 MiB behavioral DDR model.
    pub fn load_ddr(&self, byte_offset: u64, bytes: &[u8]) -> Result<(), BackendError> {
        self.client
            .load_ddr(byte_offset, bytes)
            .map_err(|e| e.into_backend_error("LOAD_DDR"))
    }

    /// Bulk-reads bytes from the shared 64 MiB behavioral DDR model.
    pub fn read_ddr(&self, byte_offset: u64, len: usize) -> Result<Vec<u8>, BackendError> {
        self.client
            .read_ddr(byte_offset, len)
            .map_err(|e| e.into_backend_error("READ_DDR"))
    }

    /// Configures behavioral DDR waitrequest stall cycles and read latency at runtime.
    pub fn set_ddr_config(
        &self,
        wait_cycles: u32,
        read_latency: u32,
    ) -> Result<SimDdrConfig, BackendError> {
        self.client.set_ddr_config(wait_cycles, read_latency)
    }

    /// Reads (and optionally resets) behavioral core-side DDR read/write and
    /// protocol-violation counters.
    pub fn ddr_stats(&self, reset_counters: bool) -> Result<SimDdrStats, BackendError> {
        self.client.get_ddr_stats(reset_counters)
    }

    /// Spike tandem lockstep counters (zeros / `active = false` on baselines
    /// built without the `hps-sim-cosim` addon).
    pub fn cosim_stats(&self) -> Result<SimCosimStats, BackendError> {
        self.client.get_cosim_stats()
    }

    /// Drains UART TX bytes captured from the DUT (`max_bytes = 0` takes all).
    pub fn uart_take_tx(&self, max_bytes: u32) -> Result<Vec<u8>, BackendError> {
        self.client.uart_take_tx(max_bytes)
    }

    /// Queues bytes to be serialized into the DUT's `uart_rx` line.
    pub fn uart_push_rx(&self, bytes: &[u8]) -> Result<(), BackendError> {
        self.client.uart_push_rx(bytes)
    }

    /// Reads architectural register `x0..x31` via the RTL debug port.
    pub fn dbg_read_reg(&self, reg_idx: u32) -> Result<u64, BackendError> {
        self.client.dbg_read_reg(reg_idx)
    }

    /// Requests clean simulator server shutdown.
    pub fn shutdown(&self) -> Result<(), BackendError> {
        self.client.shutdown()
    }
}

/// Pure-Rust Verilator simulation [`HardwareBackend`] over a Unix domain socket.
#[derive(Debug, Clone)]
pub struct SimBackend {
    client: SimClient,
    clock: Arc<SimWaitClock>,
}

impl SimBackend {
    /// Connects to a running Verilator simulator at `socket_path` using the
    /// default [`SimClockConfig`] and verifies the connection with `OP_PING`.
    pub fn connect(socket_path: impl AsRef<Path>) -> Result<Self, BackendError> {
        Self::connect_with_clock(socket_path, SimClockConfig::default())
    }

    /// Connects to a running Verilator simulator with an explicit [`SimClockConfig`].
    pub fn connect_with_clock(
        socket_path: impl AsRef<Path>,
        clock_config: SimClockConfig,
    ) -> Result<Self, BackendError> {
        let client = SimClient::connect(socket_path)?;
        let _ = client.ping()?;
        Ok(Self::from_client(client, clock_config))
    }

    /// Wraps an already-connected [`SimClient`] (for unit tests and custom setups).
    pub fn from_client(client: SimClient, clock_config: SimClockConfig) -> Self {
        let clock = Arc::new(SimWaitClock::new(client.clone(), clock_config));
        Self { client, clock }
    }

    pub fn client(&self) -> &SimClient {
        &self.client
    }

    pub fn control(&self) -> SimControl {
        SimControl::new(self.client.clone())
    }

    pub fn clock_config(&self) -> SimClockConfig {
        self.clock.config()
    }

    fn virtual_uio_devices(&self) -> Vec<UioDevice> {
        vec![
            UioDevice {
                name: GHRD_BRAM_UIO_NAME.to_string(),
                index: SIM_BRAM_INDEX,
                dev_node: format!("253:{SIM_BRAM_INDEX}"),
                maps: vec![UioMap {
                    index: 0,
                    name: "bram".to_string(),
                    addr: GHRD_BRAM_ADDR,
                    size: GHRD_BRAM_SIZE,
                    offset: 0,
                }],
            },
            UioDevice {
                name: mailbox::DEVICE_NAME.to_string(),
                index: SIM_MBOX_INDEX,
                dev_node: format!("253:{SIM_MBOX_INDEX}"),
                maps: vec![UioMap {
                    index: 0,
                    name: "mbox".to_string(),
                    addr: platform::MAILBOX_HPS_PHYS_BASE,
                    size: platform::MAILBOX_CORE_SPAN,
                    offset: 0,
                }],
            },
            UioDevice {
                name: cache_ctrl::DEVICE_NAME.to_string(),
                index: SIM_CACHE_CTRL_INDEX,
                dev_node: format!("253:{SIM_CACHE_CTRL_INDEX}"),
                maps: vec![UioMap {
                    index: 0,
                    name: "cache-ctrl".to_string(),
                    addr: platform::CACHE_CTRL_HPS_PHYS_BASE,
                    size: platform::CACHE_CTRL_CORE_SPAN,
                    offset: 0,
                }],
            },
            UioDevice {
                name: ddr::DEVICE_NAME.to_string(),
                index: SIM_DDR_INDEX,
                dev_node: format!("253:{SIM_DDR_INDEX}"),
                maps: vec![UioMap {
                    index: 0,
                    name: "ddr".to_string(),
                    addr: platform::DDR_HPS_PHYS_BASE,
                    size: platform::DDR_SIZE,
                    offset: 0,
                }],
            },
        ]
    }

    fn find_virtual_device(&self, name: &str) -> Result<UioDevice, UioError> {
        let devices = self.virtual_uio_devices();
        devices
            .into_iter()
            .find(|dev| dev.name == name)
            .ok_or(UioError::DeviceNotFound)
    }

    fn open_sim_irq(&self, device: &UioDevice) -> Result<SimIrqWaiter, UioError> {
        if device.name == mailbox::DEVICE_NAME {
            SimIrqWaiter::open_mbox(self.client.clone())
        } else {
            Ok(SimIrqWaiter::unavailable(self.client.clone()))
        }
    }

    fn ghrd_hw_only(operation: &'static str) -> HpsError {
        HpsError::Backend(BackendError::HardwareRequired {
            operation,
            reason: "hard HPS SoCFPGA lightweight bridge, L3 remap, SYSID, and LED PIO registers \
                     require physical DE10-Nano hardware and are not emulated by the Verilator \
                     fabric simulator"
                .to_string(),
        })
    }

    fn fpga_manager_hw_only(operation: &'static str) -> HpsError {
        HpsError::Backend(BackendError::HardwareRequired {
            operation,
            reason: "Linux fpga_manager and device-tree configfs overlay interfaces require a \
                     DE10-Nano Linux kernel and are not emulated by the Verilator fabric simulator"
                .to_string(),
        })
    }
}

impl HardwareBackend for SimBackend {
    fn name(&self) -> &'static str {
        "verilator-sim"
    }

    fn clock(&self) -> Arc<dyn WaitClock> {
        Arc::clone(&self.clock) as Arc<dyn WaitClock>
    }

    fn page_size(&self) -> u64 {
        SIM_PAGE_SIZE
    }

    fn uio_dev_path(&self, index: usize) -> Result<String, HpsError> {
        Ok(format!("sim://uio{index}"))
    }

    fn uio_devices(&self) -> Result<Vec<UioDevice>, HpsError> {
        Ok(self.virtual_uio_devices())
    }

    fn open_irq(&self, device: &str) -> Result<Box<dyn IrqWaiter>, HpsError> {
        let found = self.find_virtual_device(device)?;
        let waiter = self.open_sim_irq(&found)?;
        Ok(Box::new(waiter))
    }

    fn open_async_irq(&self, device: &str) -> Result<Box<dyn AsyncIrqWaiter>, HpsError> {
        let found = self.find_virtual_device(device)?;
        if found.name != mailbox::DEVICE_NAME {
            return Err(HpsError::Uio(UioError::IrqNotAvailable));
        }
        Ok(Box::new(SimAsyncIrqWaiter::from_backend(self)?))
    }

    fn uio_irq_info(&self, device: &str) -> Result<UioIrqInfo, HpsError> {
        let found = self.find_virtual_device(device)?;
        let dev_path = self.uio_dev_path(found.index)?;
        if found.name == mailbox::DEVICE_NAME {
            let snap = self.client.irq_info()?;
            Ok(UioIrqInfo {
                device_name: found.name,
                index: found.index,
                dev_path,
                event_count: Some(snap.count),
                irq_declared: Some(snap.irq_available),
            })
        } else {
            Ok(UioIrqInfo {
                device_name: found.name,
                index: found.index,
                dev_path,
                event_count: Some(0),
                irq_declared: Some(false),
            })
        }
    }

    fn uio_irq_enable(&self, device: &str) -> Result<UioIrqControlResult, HpsError> {
        let found = self.find_virtual_device(device)?;
        let dev_path = self.uio_dev_path(found.index)?;
        let irq = self.open_sim_irq(&found)?;
        irq.enable_irq()?;
        Ok(UioIrqControlResult {
            device_name: found.name,
            index: found.index,
            dev_path,
            enabled: true,
        })
    }

    fn uio_irq_disable(&self, device: &str) -> Result<UioIrqControlResult, HpsError> {
        let found = self.find_virtual_device(device)?;
        let dev_path = self.uio_dev_path(found.index)?;
        let irq = self.open_sim_irq(&found)?;
        irq.disable_irq()?;
        Ok(UioIrqControlResult {
            device_name: found.name,
            index: found.index,
            dev_path,
            enabled: false,
        })
    }

    fn uio_irq_wait(
        &self,
        device: &str,
        timeout: Option<Duration>,
        rearm_before_wait: bool,
    ) -> Result<UioIrqWaitResult, HpsError> {
        let found = self.find_virtual_device(device)?;
        let dev_path = self.uio_dev_path(found.index)?;
        let irq = self.open_sim_irq(&found)?;
        if rearm_before_wait {
            irq.enable_irq()?;
        }
        let sim_timeout = timeout.map(|d| Duration::from_nanos(self.clock.scale_timeout_ns(d)));
        let count = irq.wait_irq(sim_timeout)?;
        Ok(UioIrqWaitResult {
            device_name: found.name,
            index: found.index,
            dev_path,
            count,
            rearmed: rearm_before_wait,
        })
    }

    fn open_bram(&self, selector: &BramSelector) -> Result<Bram, HpsError> {
        let device = self.find_virtual_device(&selector.device)?;
        let map = find_map_by_index(&device, selector.map_index)?;
        let map_name = map.name.clone();
        let plan = plan_map(map, SIM_PAGE_SIZE)?;
        if plan.physical_start != GHRD_BRAM_ADDR || plan.mappable_length != GHRD_BRAM_SIZE {
            return Err(HpsError::Uio(UioError::GhrdBramRangeMismatch));
        }
        let backend = Arc::new(SimMmioBackend::new(
            self.client.clone(),
            SimSpace::Bram,
            platform::BRAM_SIZE as usize,
        ));
        let mmio = Mmio::from_backend(backend);
        Ok(Bram::from_backend_parts(
            mmio,
            device.index,
            Some(plan),
            device.name,
            map_name,
            self.clock(),
        ))
    }

    fn open_ddr(&self, selector: &DdrSelector) -> Result<Ddr, HpsError> {
        if selector.mode == DdrAccessMode::DevMem {
            return Err(HpsError::Backend(BackendError::HardwareRequired {
                operation: "ddr --dev-mem",
                reason: "explicit Linux /dev/mem O_SYNC mapping requires DE10-Nano hardware; \
                         omit --dev-mem to access simulated DDR3 via SimBackend"
                    .to_string(),
            }));
        }
        let device = self
            .find_virtual_device(&selector.device)
            .map_err(DdrError::from)?;
        let map = find_map_by_index(&device, selector.map_index).map_err(DdrError::from)?;
        let plan = plan_map(map, SIM_PAGE_SIZE).map_err(DdrError::from)?;
        if plan.physical_start != platform::DDR_HPS_PHYS_BASE
            || plan.mappable_length != platform::DDR_SIZE
        {
            return Err(HpsError::Ddr(DdrError::Uio(UioError::DdrRangeMismatch)));
        }
        let backend = Arc::new(SimMmioBackend::new(
            self.client.clone(),
            SimSpace::Ddr,
            platform::DDR_SIZE as usize,
        ));
        let mmio = Mmio::from_backend(backend);
        Ok(Ddr::from_backend_parts(
            mmio,
            Some(plan),
            DdrTransport::Sim {
                device_name: device.name,
                index: device.index,
            },
        ))
    }

    fn open_cache_ctrl(&self, device_name: &str) -> Result<CacheCtrl, HpsError> {
        let device = self
            .find_virtual_device(device_name)
            .map_err(CacheCtrlError::from)?;
        let map =
            find_map_by_index(&device, cache_ctrl::MAP_INDEX).map_err(CacheCtrlError::from)?;
        let plan = plan_map(map, SIM_PAGE_SIZE).map_err(CacheCtrlError::from)?;
        if plan.physical_start != platform::CACHE_CTRL_HPS_PHYS_BASE {
            return Err(HpsError::CacheCtrl(CacheCtrlError::Uio(
                UioError::CacheCtrlRangeMismatch,
            )));
        }
        let backend = Arc::new(SimMmioBackend::new(
            self.client.clone(),
            SimSpace::CacheCtrl,
            platform::CACHE_CTRL_CORE_SPAN as usize,
        ));
        let mmio = Mmio::from_backend(backend);
        Ok(CacheCtrl::from_backend_parts(
            mmio,
            device.index,
            Some(plan),
            device.name,
            self.clock(),
        ))
    }

    fn open_mailbox(&self, device_name: &str) -> Result<Mailbox, HpsError> {
        let device = self
            .find_virtual_device(device_name)
            .map_err(MailboxError::from)?;
        let map = find_map_by_index(&device, mailbox::MAP_INDEX).map_err(MailboxError::from)?;
        let plan = plan_map(map, SIM_PAGE_SIZE).map_err(MailboxError::from)?;
        if plan.physical_start != platform::MAILBOX_HPS_PHYS_BASE {
            return Err(HpsError::Mailbox(MailboxError::MapWindowMismatch));
        }
        let backend = Arc::new(SimMmioBackend::new(
            self.client.clone(),
            SimSpace::Mbox,
            platform::MAILBOX_CORE_SPAN as usize,
        ));
        let mmio = Mmio::from_backend(backend);
        Ok(Mailbox::from_backend_parts(
            mmio,
            device.index,
            Some(plan),
            device.name,
            self.clock(),
        ))
    }

    fn bringup_bus(&self) -> Result<Box<dyn BringupBus>, HpsError> {
        Ok(Box::new(SimBringupBus::new(self.client.clone())))
    }

    fn ghrd_status(&self) -> Result<GhrdStatusOutcome, HpsError> {
        Err(Self::ghrd_hw_only("ghrd status"))
    }

    fn ghrd_sysid(&self) -> Result<SysIdOutcome, HpsError> {
        Err(Self::ghrd_hw_only("ghrd sysid"))
    }

    fn enable_bridge(&self) -> Result<BridgeEnableOutcome, HpsError> {
        Err(Self::ghrd_hw_only("ghrd bridge enable"))
    }

    fn led_get(&self) -> Result<u8, HpsError> {
        Err(Self::ghrd_hw_only("ghrd led get"))
    }

    fn led_set(&self, _value: u8) -> Result<LedReadback, HpsError> {
        Err(Self::ghrd_hw_only("ghrd led set"))
    }

    fn fpga_managers(&self) -> Result<Vec<FpgaManagerInfo>, HpsError> {
        Err(Self::fpga_manager_hw_only("fpga_managers"))
    }

    fn overlay_endpoint_available(&self) -> Result<bool, HpsError> {
        Err(Self::fpga_manager_hw_only("overlay_endpoint_available"))
    }
}
