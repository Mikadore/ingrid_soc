//! High-level boundary facade: one coherent public API for the Ingrid HPS/FPGA
//! boundary. Linux UIO/`/dev/mem`/FPGA-manager mechanics stay behind this API;
//! the CLI is a thin first client that parses arguments and prints results.

use std::fs;
use std::io;
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use crate::async_ipc::{
    spawn_ipc_driver, AsyncIpcOptions, BuiltInHostHandler, PollOnlyAsyncIrqWaiter,
    UsbTxSendReceipt,
};
use crate::backend::{HardwareBackend, LinuxBackend};
use crate::config::BoundaryConfig;
use crate::error::{
    AccessError, BootError, BramError, DdrError, GhrdError, HpsError, IpcError, UioError, WaitError,
};
use crate::ghrd::{
    BridgeEnableOutcome, BridgeStatus, BringupBus, BringupControl, CoreControlState,
    CoreRestartOptions, CoreRestartOutcome, LedReadback, RestartClearOutcome, RestartStatus,
    SysIdInfo, GHRD_BRAM_ADDR, GHRD_BRAM_END,
};
use crate::irq::{IrqWaiter, UioIrqControlResult, UioIrqInfo, UioIrqWaitResult};
use crate::linux::uio;
use crate::mapping::{find_map_by_index, plan_map, MapPlan, UioDevice, UioMap};
use crate::mmio::AccessWidth;
use crate::platform;
use crate::protocol::boot::{self, BootMode, BootOptions, DEFAULT_TIMEOUT_MS as BOOT_DEFAULT_TIMEOUT_MS};
use crate::protocol::bram::{Bram, Handoff, ResultArea};
use crate::protocol::cache_ctrl::{
    CacheCaps, CacheCtrl, CacheErrorMask, CacheMaintOutcome, CacheStatus, CacheWindowInfo,
};
use crate::protocol::ddr::{Ddr, DdrSelector, DdrTransport};
use crate::protocol::ipc::{
    HostCallDone, IpcCounters, IpcHeader, IpcTransport, KernelIpcVersion, KernelStats,
    UsbTxDoneEvent, HOST_CALL_OK,
};
use crate::protocol::m2s::{M2sEventQueue, M2sHeader};
use crate::protocol::mailbox::{
    self, Caps, CoreResult, CoreStatus, HpsNotifyEvent, HpsNotifyStatus, IrqStatus, Mailbox,
    WaitMode, WaitStrategyUsed,
};
use crate::sim::SimBackend;

pub const EVIDENCE_INTERVAL_MS: u64 = 50;

#[derive(Debug, Clone)]
pub struct BramSelector {
    pub device: String,
    pub map_index: usize,
}

impl Default for BramSelector {
    fn default() -> Self {
        Self {
            device: crate::protocol::bram::DEVICE_NAME.to_string(),
            map_index: 0,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UioPlanInfo {
    pub device: UioDevice,
    pub map: UioMap,
    pub plan: MapPlan,
}

#[derive(Debug, Clone)]
pub struct BramInfo {
    pub device_name: String,
    pub index: usize,
    pub dev_path: String,
    pub map_index: usize,
    pub map_name: String,
    pub physical_start: u64,
    pub physical_end: u64,
    pub mmio_len: usize,
    pub page_size: u64,
    pub mmap_file_offset: u64,
    pub sysfs_offset: u64,
    pub mapped_length: u64,
    pub declared_resource_length: usize,
    pub expected_window_start: u64,
    pub expected_window_end: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BramSample {
    pub offset: u64,
    pub value: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BramWriteResult {
    pub offset: u64,
    pub width: AccessWidth,
    pub value: u64,
    pub readback: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BramFillResult {
    pub offset: u64,
    pub width: AccessWidth,
    pub count: usize,
    pub value: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DdrInfo {
    pub transport: DdrTransport,
    pub dev_path: Option<String>,
    pub plan: Option<MapPlan>,
    pub core_base: u64,
    pub core_end: u64,
    pub hps_phys_base: u64,
    pub hps_phys_end: u64,
    pub size_bytes: u64,
    pub mmio_len: usize,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DdrSample {
    pub offset: u64,
    pub core_addr: u64,
    pub hps_phys_addr: u64,
    pub value: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DdrWriteResult {
    pub offset: u64,
    pub core_addr: u64,
    pub hps_phys_addr: u64,
    pub width: AccessWidth,
    pub value: u64,
    pub readback: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DdrVerifyResult {
    pub base: u64,
    pub hps_phys_base: u64,
    pub len: usize,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CacheCtrlInfo {
    pub device_name: String,
    pub index: usize,
    pub dev_path: String,
    pub plan: Option<MapPlan>,
    pub declared_resource_length: usize,
    pub id_raw: u64,
    pub id_ok: bool,
    pub caps: CacheCaps,
    pub caps_ok: bool,
    pub expected_version: u16,
    pub window: CacheWindowInfo,
    pub status: CacheStatus,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MboxInfo {
    pub device_name: String,
    pub index: usize,
    pub dev_path: String,
    pub plan: Option<MapPlan>,
    pub declared_resource_length: usize,
    pub id_raw: u64,
    pub id_ok: bool,
    pub caps: Caps,
    pub caps_ok: bool,
    pub expected_version: u16,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MboxStatus {
    pub irq: IrqStatus,
    pub core: CoreStatus,
    pub doorbell_count: u64,
    pub hps_notify: Option<HpsNotifyStatus>,
}

/// Multi-segment OpenSBI boot inputs staged into DDR3 for `BootMode::OpenSbi`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OpenSbiImages {
    pub opensbi_path: String,
    pub dtb_path: String,
    pub opensbi_addr: u64,
    pub dtb_addr: u64,
    pub kernel_addr: u64,
}

impl OpenSbiImages {
    pub fn new(opensbi_path: impl Into<String>, dtb_path: impl Into<String>) -> Self {
        Self {
            opensbi_path: opensbi_path.into(),
            dtb_path: dtb_path.into(),
            opensbi_addr: boot::OPENSBI_DEFAULT_FW_ADDR,
            dtb_addr: boot::OPENSBI_DEFAULT_DTB_ADDR,
            kernel_addr: boot::OPENSBI_DEFAULT_KERNEL_ADDR,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BootRunOptions {
    pub payload_path: String,
    pub base: u64,
    pub entry: u64,
    pub seq: Option<u64>,
    pub timeout_ms: u64,
    pub wait_mode: WaitMode,
    pub mode: BootMode,
    /// Multi-segment OpenSBI firmware + DTB inputs (required when `mode == BootMode::OpenSbi`).
    pub opensbi: Option<OpenSbiImages>,
}

impl Default for BootRunOptions {
    fn default() -> Self {
        Self {
            payload_path: String::new(),
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            seq: None,
            timeout_ms: BOOT_DEFAULT_TIMEOUT_MS,
            wait_mode: WaitMode::Auto,
            mode: BootMode::Machine,
            opensbi: None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResultEvidence {
    pub first: ResultArea,
    pub second: ResultArea,
    pub published: bool,
    pub advancing: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BootRunOutcome {
    pub payload_len: usize,
    pub base: u64,
    pub entry: u64,
    pub seq: u64,
    pub timeout_ms: u64,
    pub mode: BootMode,
    pub wait_strategy: WaitStrategyUsed,
    pub status: CoreStatus,
    pub handoff: Option<Handoff>,
    pub evidence: Option<ResultEvidence>,
}

/// Receipt for a stateless `MBOX_CMD_EVENT` submission via [`IngridHps::mbox_send_event`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MboxEventReceipt {
    pub seq: u64,
    pub event_id: u32,
    pub arg0: u64,
    pub arg1: u64,
    pub arg2: u64,
}

/// Read-only snapshot of both IPC v2 (`0x5000..0x7FFF`) and M-to-S monitor
/// event queue (`0x4800..0x4FFF`) metadata/counters.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IpcStatusSnapshot {
    pub version: Option<KernelIpcVersion>,
    pub header: IpcHeader,
    pub counters: IpcCounters,
    pub m2s: M2sHeader,
}

/// Outcome of a single-process `USB_TX_DATA` send + S-mode `OP_EVT_USB_TX_DONE` verification.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IpcUsbTxOutcome {
    pub receipt: UsbTxSendReceipt,
    pub done: UsbTxDoneEvent,
    pub m2s_after: M2sHeader,
}

/// Source of the DDR payload image for [`IngridHps::core_reboot`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RebootPayloadSource {
    /// Read payload bytes from `path` on the HPS filesystem and stage + verify
    /// `[base, base + len)` in DDR while the core is held in reset.
    StageFile(String),
    /// Stage + verify in-memory payload bytes into DDR while held in reset.
    StageBytes(Vec<u8>),
    /// Reuse an image already present in DDR (`--no-stage`): perform ZERO DDR
    /// writes, verify DDR readability at `[base, base + img_len)`, and boot
    /// directly from preserved DDR. Supported for `BootMode::Machine` and
    /// `BootMode::Supervisor` only (rejected for `BootMode::OpenSbi` because
    /// upstream OpenSBI `fw_jump` mutates `.data` and patches the DTB in place).
    ReuseDdr { img_len: u64 },
    /// Triple-stage OpenSBI boot from files: stage `fw_jump.bin` @ `opensbi_addr`
    /// (`0x8000_0000`), `ingrid.dtb` @ `dtb_addr` (`0x801F_0000`), and `kernel.bin`
    /// @ `kernel_addr` (`0x8020_0000`) while the core is held in reset.
    StageOpenSbiFiles {
        opensbi_path: String,
        dtb_path: String,
        kernel_path: String,
        opensbi_addr: u64,
        dtb_addr: u64,
        kernel_addr: u64,
    },
    /// Triple-stage OpenSBI boot from in-memory byte buffers.
    StageOpenSbiBytes {
        opensbi_bytes: Vec<u8>,
        dtb_bytes: Vec<u8>,
        kernel_bytes: Vec<u8>,
        opensbi_addr: u64,
        dtb_addr: u64,
        kernel_addr: u64,
    },
}

/// Options for the unified, idempotent [`IngridHps::core_reboot`] workflow.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CoreRebootOptions {
    pub payload: RebootPayloadSource,
    pub base: u64,
    pub entry: u64,
    pub mode: BootMode,
    pub wait_mode: WaitMode,
    pub seq: Option<u64>,
    pub timeout_ms: u64,
    pub hw_timeout_cycles: Option<u32>,
    pub ddr_selector: DdrSelector,
    /// Optional explicit DTB address when `mode == BootMode::OpenSbi`.
    pub dtb_addr: Option<u64>,
}

impl Default for CoreRebootOptions {
    fn default() -> Self {
        Self {
            payload: RebootPayloadSource::ReuseDdr { img_len: 0 },
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            mode: BootMode::Machine,
            wait_mode: WaitMode::Auto,
            seq: None,
            timeout_ms: BOOT_DEFAULT_TIMEOUT_MS,
            hw_timeout_cycles: None,
            ddr_selector: DdrSelector::default(),
            dtb_addr: None,
        }
    }
}

/// Structured outcome of a completed [`IngridHps::core_reboot`] run.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CoreRebootReport {
    pub restart: CoreRestartOutcome,
    pub staged_to_ddr: bool,
    pub ddr_preserved_outside_image: bool,
    pub payload_len: u64,
    pub base: u64,
    pub entry: u64,
    pub mode: BootMode,
    pub ready_status: CoreStatus,
    pub ready_wait_strategy: WaitStrategyUsed,
    pub boot: BootRunOutcome,
}

/// Outcome of a single-process bidirectional IPC v2 + S-mode `USB_TX_DATA` smoke run.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IpcSmokeOutcome {
    pub uptime_ticks: u64,
    pub echoed: Vec<u8>,
    pub stats: KernelStats,
    pub host_call: HostCallDone,
    pub usb_tx: Option<IpcUsbTxOutcome>,
    pub m2s_after: M2sHeader,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GhrdStatusOutcome {
    pub bridge: BridgeStatus,
    pub sysid: Option<SysIdInfo>,
    pub expected_sysid: u32,
    pub sysid_matches: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SysIdOutcome {
    pub info: SysIdInfo,
    pub expected_sysid: u32,
    pub matches: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FpgaManagerInfo {
    pub index: usize,
    pub name: String,
    pub state: String,
}

#[derive(Debug, Clone)]
pub struct IngridHps {
    config: BoundaryConfig,
    backend: Arc<dyn HardwareBackend>,
}

impl IngridHps {
    /// Constructs a facade backed by the real Linux HPS backend
    /// (`LinuxBackend`: sysfs UIO, `/dev/uioN`, `/dev/mem`, `fpga_manager`).
    pub fn new(config: BoundaryConfig) -> Self {
        let backend: Arc<dyn HardwareBackend> = Arc::new(LinuxBackend::new(config.clone()));
        Self { config, backend }
    }

    /// Constructs a facade using an injected [`HardwareBackend`] (for example
    /// [`crate::sim::SimBackend`] or a custom test backend).
    pub fn with_backend(config: BoundaryConfig, backend: Arc<dyn HardwareBackend>) -> Self {
        Self { config, backend }
    }

    /// Constructs a facade backed by an existing [`SimBackend`].
    pub fn with_sim_backend(sim: Arc<SimBackend>) -> Self {
        Self::with_backend(BoundaryConfig::default(), sim)
    }

    /// Connects to a Verilator fabric simulator over `socket_path` and returns
    /// an [`IngridHps`] facade backed by [`SimBackend`].
    pub fn connect_sim(socket_path: impl AsRef<Path>) -> Result<Self, HpsError> {
        let sim = SimBackend::connect(socket_path)?;
        Ok(Self::with_sim_backend(Arc::new(sim)))
    }

    pub fn config(&self) -> &BoundaryConfig {
        &self.config
    }

    pub fn backend_name(&self) -> &'static str {
        self.backend.name()
    }

    pub fn uio_dev_path(&self, index: usize) -> Result<String, HpsError> {
        self.backend.uio_dev_path(index)
    }

    /// The configuration used by this boundary facade. Keeps Linux roots
    /// injectable while hiding the kernel adapters behind the API.
    pub fn with_roots(sysfs_root: Option<&str>, dev_root: Option<&str>) -> Self {
        Self::new(BoundaryConfig::resolve(sysfs_root, dev_root))
    }

    // ---------------------------------------------------------------------
    // UIO discovery/planning primitives exposed as typed data.
    // ---------------------------------------------------------------------

    pub fn uio_devices(&self) -> Result<Vec<UioDevice>, HpsError> {
        self.backend.uio_devices()
    }

    pub fn find_uio_device(&self, name: &str) -> Result<UioDevice, HpsError> {
        let devices = self.uio_devices()?;
        let idx = uio::find_device_by_name(&devices, name)?;
        Ok(devices[idx].clone())
    }

    pub fn plan_uio(&self, name: &str, map_index: usize) -> Result<UioPlanInfo, HpsError> {
        let device = self.find_uio_device(name)?;
        let map = find_map_by_index(&device, map_index)?.clone();
        let plan = plan_map(&map, self.backend.page_size())?;
        Ok(UioPlanInfo { device, map, plan })
    }

    // ---------------------------------------------------------------------
    // UIO interrupt primitives (device discovered by sysfs name).
    // ---------------------------------------------------------------------

    /// Opens the interrupt event source of a named UIO device. The handle is
    /// an [`IrqWaiter`] that protocol layers can hold across waits.
    pub fn open_uio_irq(&self, device: &str) -> Result<Box<dyn IrqWaiter>, HpsError> {
        self.backend.open_irq(device)
    }

    /// Optional sysfs IRQ metadata (event count, device-tree `interrupts`
    /// hint). Never fails merely because a device has no interrupt.
    pub fn uio_irq_info(&self, device: &str) -> Result<UioIrqInfo, HpsError> {
        self.backend.uio_irq_info(device)
    }

    /// Enables (re-arms) the UIO interrupt: writes `1u32` to `/dev/uioN`.
    pub fn uio_irq_enable(&self, device: &str) -> Result<UioIrqControlResult, HpsError> {
        self.backend.uio_irq_enable(device)
    }

    /// Disables (masks) the UIO interrupt: writes `0u32` to `/dev/uioN`.
    pub fn uio_irq_disable(&self, device: &str) -> Result<UioIrqControlResult, HpsError> {
        self.backend.uio_irq_disable(device)
    }

    /// Waits for a UIO interrupt on a named device.
    ///
    /// A fresh `/dev/uioN` open only reports events that occur after the open,
    /// so `rearm_before_wait` enables the line on the same file before waiting.
    pub fn uio_irq_wait(
        &self,
        device: &str,
        timeout: Option<Duration>,
        rearm_before_wait: bool,
    ) -> Result<UioIrqWaitResult, HpsError> {
        self.backend
            .uio_irq_wait(device, timeout, rearm_before_wait)
    }

    // ---------------------------------------------------------------------
    // BRAM playground primitives.
    // ---------------------------------------------------------------------

    pub fn open_bram(&self, selector: &BramSelector) -> Result<Bram, HpsError> {
        self.backend.open_bram(selector)
    }

    pub fn bram_info(&self, selector: &BramSelector) -> Result<BramInfo, HpsError> {
        let bram = self.open_bram(selector)?;
        let plan = bram
            .plan
            .as_ref()
            .ok_or(HpsError::Access(AccessError::AccessOutOfBounds))?
            .clone();
        let dev_path = self.backend.uio_dev_path(bram.index)?;
        Ok(BramInfo {
            device_name: bram.device_name.clone(),
            index: bram.index,
            dev_path,
            map_index: plan.map_index,
            map_name: bram.map_name.clone(),
            physical_start: plan.physical_start,
            physical_end: plan.physical_end(),
            mmio_len: bram.mmio.len(),
            page_size: plan.page_size,
            mmap_file_offset: plan.mmap_file_offset,
            sysfs_offset: plan.sysfs_offset,
            mapped_length: plan.mapped_length,
            declared_resource_length: bram.mmio.len(),
            expected_window_start: GHRD_BRAM_ADDR,
            expected_window_end: GHRD_BRAM_END,
        })
    }

    pub fn bram_read(
        &self,
        selector: &BramSelector,
        offset: u64,
        width: AccessWidth,
        count: usize,
    ) -> Result<Vec<BramSample>, HpsError> {
        let bram = self.open_bram(selector)?;
        let mmio = &bram.mmio;
        let stride = width.bytes() as u64;
        let mut samples = Vec::with_capacity(count);
        for i in 0..count {
            let delta = (i as u64)
                .checked_mul(stride)
                .ok_or(AccessError::AccessOutOfBounds)?;
            let item_offset = offset
                .checked_add(delta)
                .ok_or(AccessError::AccessOutOfBounds)?;
            let item_offset_usize = usize::try_from(item_offset)
                .map_err(|_| AccessError::AccessOutOfBounds)?;
            let value = mmio.read(item_offset_usize, width)?;
            samples.push(BramSample {
                offset: item_offset,
                value,
            });
        }
        Ok(samples)
    }

    pub fn bram_write(
        &self,
        selector: &BramSelector,
        offset: u64,
        width: AccessWidth,
        value: u64,
    ) -> Result<BramWriteResult, HpsError> {
        if value > width.max_value() {
            return Err(HpsError::Io(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("value 0x{value:x} does not fit {}-bit access", width.bits()),
            )));
        }
        let bram = self.open_bram(selector)?;
        let mmio = &bram.mmio;
        let offset_usize = usize::try_from(offset)
            .map_err(|_| AccessError::AccessOutOfBounds)?;
        mmio.write(offset_usize, width, value)?;
        let readback = mmio.read(offset_usize, width)?;
        if readback != value {
            return Err(HpsError::Bram(BramError::WriteReadbackMismatch {
                actual: readback,
                expected: value,
            }));
        }
        Ok(BramWriteResult {
            offset,
            width,
            value,
            readback,
        })
    }

    pub fn bram_fill(
        &self,
        selector: &BramSelector,
        offset: u64,
        width: AccessWidth,
        count: usize,
        value: u64,
    ) -> Result<BramFillResult, HpsError> {
        if value > width.max_value() {
            return Err(HpsError::Io(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("value 0x{value:x} does not fit {}-bit access", width.bits()),
            )));
        }
        let bram = self.open_bram(selector)?;
        let mmio = &bram.mmio;
        let start = usize::try_from(offset).map_err(|_| AccessError::AccessOutOfBounds)?;
        let total_bytes = count
            .checked_mul(width.bytes())
            .ok_or(AccessError::AccessOutOfBounds)?;
        mmio.validate_range(start, total_bytes, width.alignment())?;
        let stride = width.bytes() as u64;
        for i in 0..count {
            let delta = (i as u64)
                .checked_mul(stride)
                .ok_or(AccessError::AccessOutOfBounds)?;
            let item_offset = offset
                .checked_add(delta)
                .ok_or(AccessError::AccessOutOfBounds)?;
            let item_offset_usize = usize::try_from(item_offset)
                .map_err(|_| AccessError::AccessOutOfBounds)?;
            mmio.write(item_offset_usize, width, value)?;
            let readback = mmio.read(item_offset_usize, width)?;
            if readback != value {
                return Err(HpsError::Bram(BramError::FillReadbackMismatch {
                    offset: item_offset,
                    actual: readback,
                    expected: value,
                }));
            }
        }
        Ok(BramFillResult {
            offset,
            width,
            count,
            value,
        })
    }

    // ---------------------------------------------------------------------
    // DDR3 main-memory (`0x8000_0000..0x83FF_FFFF` <-> `0x3000_0000..0x33FF_FFFF`)
    // and `ingrid_cache_ctrl` (`0xFF20_9000`) primitives.
    // ---------------------------------------------------------------------

    pub fn open_ddr(&self, selector: &DdrSelector) -> Result<Ddr, HpsError> {
        self.backend.open_ddr(selector)
    }

    pub fn ddr_info(&self, selector: &DdrSelector) -> Result<DdrInfo, HpsError> {
        let ddr = self.open_ddr(selector)?;
        let dev_path = match &ddr.transport {
            DdrTransport::Uio { index, .. } | DdrTransport::Sim { index, .. } => {
                Some(self.backend.uio_dev_path(*index)?)
            }
            DdrTransport::DevMem { path } => Some(path.clone()),
            DdrTransport::Custom => None,
        };
        Ok(DdrInfo {
            transport: ddr.transport,
            dev_path,
            plan: ddr.plan,
            core_base: platform::DDR_CORE_BASE,
            core_end: platform::DDR_CORE_END - 1,
            hps_phys_base: platform::DDR_HPS_PHYS_BASE,
            hps_phys_end: platform::DDR_HPS_PHYS_END - 1,
            size_bytes: platform::DDR_SIZE,
            mmio_len: ddr.mmio.len(),
        })
    }

    pub fn ddr_read(
        &self,
        selector: &DdrSelector,
        offset: u64,
        width: AccessWidth,
        count: usize,
    ) -> Result<Vec<DdrSample>, HpsError> {
        let ddr = self.open_ddr(selector)?;
        let mmio = &ddr.mmio;
        let stride = width.bytes() as u64;
        let mut samples = Vec::with_capacity(count);
        for i in 0..count {
            let delta = (i as u64)
                .checked_mul(stride)
                .ok_or(AccessError::AccessOutOfBounds)?;
            let item_offset = offset
                .checked_add(delta)
                .ok_or(AccessError::AccessOutOfBounds)?;
            Ddr::validate_offset_range(item_offset, stride)?;
            let item_offset_usize =
                usize::try_from(item_offset).map_err(|_| AccessError::AccessOutOfBounds)?;
            let value = mmio.read(item_offset_usize, width)?;
            samples.push(DdrSample {
                offset: item_offset,
                core_addr: platform::DDR_CORE_BASE + item_offset,
                hps_phys_addr: platform::DDR_HPS_PHYS_BASE + item_offset,
                value,
            });
        }
        Ok(samples)
    }

    pub fn ddr_write(
        &self,
        selector: &DdrSelector,
        offset: u64,
        width: AccessWidth,
        value: u64,
    ) -> Result<DdrWriteResult, HpsError> {
        if value > width.max_value() {
            return Err(HpsError::Io(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("value 0x{value:x} does not fit {}-bit access", width.bits()),
            )));
        }
        Ddr::validate_offset_range(offset, width.bytes() as u64)?;
        let ddr = self.open_ddr(selector)?;
        let mmio = &ddr.mmio;
        let offset_usize = usize::try_from(offset).map_err(|_| AccessError::AccessOutOfBounds)?;
        mmio.write(offset_usize, width, value)?;
        let readback = mmio.read(offset_usize, width)?;
        if readback != value {
            return Err(HpsError::Ddr(DdrError::WriteReadbackMismatch {
                actual: readback,
                expected: value,
            }));
        }
        Ok(DdrWriteResult {
            offset,
            core_addr: platform::DDR_CORE_BASE + offset,
            hps_phys_addr: platform::DDR_HPS_PHYS_BASE + offset,
            width,
            value,
            readback,
        })
    }

    pub fn ddr_verify(
        &self,
        selector: &DdrSelector,
        payload_path: &str,
        base: u64,
    ) -> Result<DdrVerifyResult, HpsError> {
        let metadata = fs::metadata(payload_path)
            .map_err(|err| HpsError::Boot(BootError::PayloadRead(err.kind(), err.to_string())))?;
        if metadata.len() > platform::PAYLOAD_SIZE {
            return Err(HpsError::Boot(BootError::PayloadTooLarge(
                platform::PAYLOAD_SIZE,
            )));
        }
        let payload = fs::read(payload_path)
            .map_err(|err| HpsError::Boot(BootError::PayloadRead(err.kind(), err.to_string())))?;
        let ddr = self.open_ddr(selector)?;
        ddr.verify_image(&payload, base)?;
        let hps_phys_base = Ddr::core_to_hps_phys(base, payload.len() as u64)?;
        Ok(DdrVerifyResult {
            base,
            hps_phys_base,
            len: payload.len(),
        })
    }

    pub fn open_cache_ctrl(&self, device: &str) -> Result<CacheCtrl, HpsError> {
        self.backend.open_cache_ctrl(device)
    }

    pub fn cache_info(&self, device: &str) -> Result<CacheCtrlInfo, HpsError> {
        let cache = self.open_cache_ctrl(device)?;
        let id_raw = cache.read_id_raw()?;
        let caps_raw = cache.read_caps_raw()?;
        let caps = CacheCaps::decode(caps_raw);
        let id_ok = id_raw == platform::CACHE_CTRL_ID_VALUE;
        let expected_version = platform::CACHE_CTRL_VERSION;
        let caps_ok = caps.version == expected_version;
        let window = cache.ddr_window()?;
        let status = cache.status()?;
        let dev_path = self.backend.uio_dev_path(cache.index)?;
        Ok(CacheCtrlInfo {
            device_name: device.to_string(),
            index: cache.index,
            dev_path,
            plan: cache.plan,
            declared_resource_length: cache.mmio.len(),
            id_raw,
            id_ok,
            caps,
            caps_ok,
            expected_version,
            window,
            status,
        })
    }

    pub fn cache_status(&self, device: &str) -> Result<CacheStatus, HpsError> {
        let cache = self.open_cache_ctrl(device)?;
        cache.id()?;
        Ok(cache.status()?)
    }

    pub fn cache_drain(
        &self,
        device: &str,
        force: bool,
        timeout_ms: u64,
    ) -> Result<CacheMaintOutcome, HpsError> {
        let cache = self.open_cache_ctrl(device)?;
        Ok(cache.drain(force, timeout_ms)?)
    }

    pub fn cache_invalidate(
        &self,
        device: &str,
        timeout_ms: u64,
    ) -> Result<CacheMaintOutcome, HpsError> {
        let cache = self.open_cache_ctrl(device)?;
        Ok(cache.invalidate_all(timeout_ms)?)
    }

    pub fn cache_drain_and_invalidate(
        &self,
        device: &str,
        force: bool,
        timeout_ms: u64,
    ) -> Result<CacheMaintOutcome, HpsError> {
        let cache = self.open_cache_ctrl(device)?;
        Ok(cache.drain_and_invalidate(force, timeout_ms)?)
    }

    pub fn cache_clear_errors(
        &self,
        device: &str,
        mask: CacheErrorMask,
        timeout_ms: u64,
    ) -> Result<CacheStatus, HpsError> {
        let cache = self.open_cache_ctrl(device)?;
        Ok(cache.clear_errors(mask, timeout_ms)?)
    }

    // ---------------------------------------------------------------------
    // Mailbox/boot protocol facade.
    // ---------------------------------------------------------------------

    pub fn open_mailbox(&self, device: &str) -> Result<Mailbox, HpsError> {
        self.backend.open_mailbox(device)
    }

    pub fn mbox_info(&self, device: &str) -> Result<MboxInfo, HpsError> {
        let mbox = self.open_mailbox(device)?;
        let id_raw = mbox.read_id_raw()?;
        let caps_raw = mbox.read_caps_raw()?;
        let caps = Caps::decode(caps_raw);
        let id_ok = id_raw == platform::MBOX_ID_VALUE;
        let expected_version = (platform::MBOX_CAPS_VALUE & 0xFFFF) as u16;
        let caps_ok = caps.version == expected_version;
        let dev_path = self.backend.uio_dev_path(mbox.index)?;
        Ok(MboxInfo {
            device_name: device.to_string(),
            index: mbox.index,
            dev_path,
            plan: mbox.plan.clone(),
            declared_resource_length: mbox.mmio.len(),
            id_raw,
            id_ok,
            caps,
            caps_ok,
            expected_version,
        })
    }

    pub fn mbox_status(&self, device: &str) -> Result<MboxStatus, HpsError> {
        let mbox = self.open_mailbox(device)?;
        mbox.id()?;
        let irq = mbox.irq_status()?;
        let core = mbox.core_status()?;
        let doorbell_count = mbox.doorbell_count()?;
        let hps_notify = match mbox.hps_notify_status() {
            Ok(status) => Some(status),
            Err(crate::error::MailboxError::HpsNotificationUnsupported) => None,
            Err(err) => return Err(HpsError::Mailbox(err)),
        };
        Ok(MboxStatus {
            irq,
            core,
            doorbell_count,
            hps_notify,
        })
    }

    /// Reads the full core-to-HPS notification status (`PENDING` + monotonic `COUNT`).
    pub fn mbox_hps_notify_status(&self, device: &str) -> Result<HpsNotifyStatus, HpsError> {
        Ok(self.open_mailbox(device)?.hps_notify_status()?)
    }

    /// Checks whether the core-to-HPS notification level is asserted.
    pub fn mbox_hps_notify_pending(&self, device: &str) -> Result<bool, HpsError> {
        Ok(self.open_mailbox(device)?.hps_notify_pending()?)
    }

    /// Clears (W1C) the core-to-HPS notification source and performs an MMIO
    /// readback before rearming UIO; returns whether the level is still high.
    pub fn mbox_ack_hps_notify(&self, device: &str) -> Result<bool, HpsError> {
        Ok(self.open_mailbox(device)?.acknowledge_hps_notify()?)
    }

    /// Waits via UIO for a core-to-HPS mailbox notification event, using the
    /// race-free ack/rearm/readback protocol.
    pub fn mbox_wait_hps_notify(
        &self,
        device: &str,
        timeout: Option<Duration>,
        clear_stale_first: bool,
        ack_on_receive: bool,
    ) -> Result<HpsNotifyEvent, HpsError> {
        let mbox = self.open_mailbox(device)?;
        let irq = self.open_uio_irq(device)?;
        Ok(mbox.wait_hps_notify(&irq, timeout, clear_stale_first, ack_on_receive)?)
    }

    fn sample_bringup_for_boot_guard(&self) -> Result<Option<RestartStatus>, HpsError> {
        match self.core_restart_status() {
            Ok(status) => Ok(Some(status)),
            Err(HpsError::Ghrd(GhrdError::IoContext(_, ref io_err)))
                if matches!(
                    io_err.kind(),
                    io::ErrorKind::NotFound | io::ErrorKind::PermissionDenied
                ) =>
            {
                tracing::debug!(
                    error = %io_err,
                    "bringup /dev/mem unavailable; enforcing mailbox ownership guard only"
                );
                Ok(None)
            }
            Err(err) => Err(err),
        }
    }

    fn read_ddr_file(path: &str) -> Result<Vec<u8>, HpsError> {
        let metadata = fs::metadata(path)
            .map_err(|err| HpsError::Boot(BootError::PayloadRead(err.kind(), err.to_string())))?;
        if metadata.len() > platform::PAYLOAD_SIZE {
            return Err(HpsError::Boot(BootError::PayloadTooLarge(
                platform::PAYLOAD_SIZE,
            )));
        }
        fs::read(path)
            .map_err(|err| HpsError::Boot(BootError::PayloadRead(err.kind(), err.to_string())))
    }

    pub fn boot_run(&self, options: &BootRunOptions) -> Result<BootRunOutcome, HpsError> {
        let mbox = self.open_mailbox(mailbox::DEVICE_NAME)?;
        mbox.id()?;

        // Enforce DDR ownership guard before reading/staging payload memory.
        let bringup = self.sample_bringup_for_boot_guard()?;
        boot::check_staging_ownership(&mbox, bringup.as_ref())?;

        let payload = Self::read_ddr_file(&options.payload_path)?;
        let bram = self.open_bram(&BramSelector::default())?;
        let ddr = self.open_ddr(&DdrSelector::default())?;

        let seq = match options.seq {
            Some(seq) => seq,
            None => {
                let count = mbox.doorbell_count()?;
                count
                    .checked_add(1)
                    .ok_or(HpsError::Wait(WaitError::SequenceOutOfRange))?
            }
        };
        // Open the UIO IRQ handle *before* ringing the doorbell so the kernel
        // listener event counter snapshots prior to any core response.
        let irq_handle = match options.wait_mode {
            WaitMode::Poll => None,
            WaitMode::Irq => Some(self.open_uio_irq(mailbox::DEVICE_NAME)?),
            WaitMode::Auto => self.open_uio_irq(mailbox::DEVICE_NAME).ok(),
        };
        let waiter: Option<&dyn IrqWaiter> = irq_handle.as_deref();

        let (staged_len, staged_base, staged_entry, status, wait_strategy) =
            if options.mode == BootMode::OpenSbi {
                let Some(sbi) = &options.opensbi else {
                    return Err(HpsError::Boot(BootError::InvalidBootRange {
                        base: options.base,
                        entry: options.entry,
                        img_len: payload.len() as u64,
                        reason: "BootMode::OpenSbi requires OpenSbiImages (--opensbi and --dtb)",
                    }));
                };
                let fw_bytes = Self::read_ddr_file(&sbi.opensbi_path)?;
                let dtb_bytes = Self::read_ddr_file(&sbi.dtb_path)?;
                let boot_options = BootOptions {
                    base: sbi.opensbi_addr,
                    entry: options.entry,
                    seq,
                    timeout_ms: options.timeout_ms,
                    cmd: platform::MBOX_CMD_BOOT,
                    mode: BootMode::OpenSbi,
                    dtb_addr: Some(sbi.dtb_addr),
                };
                let (status, wait_strategy) = boot::execute_opensbi_with_guard(
                    &mbox,
                    &ddr,
                    &fw_bytes,
                    sbi.opensbi_addr,
                    &dtb_bytes,
                    sbi.dtb_addr,
                    &payload,
                    sbi.kernel_addr,
                    &boot_options,
                    options.wait_mode,
                    waiter,
                    bringup.as_ref(),
                )?;
                (
                    fw_bytes.len(),
                    sbi.opensbi_addr,
                    options.entry,
                    status,
                    wait_strategy,
                )
            } else {
                let boot_options = BootOptions {
                    base: options.base,
                    entry: options.entry,
                    seq,
                    timeout_ms: options.timeout_ms,
                    cmd: platform::MBOX_CMD_BOOT,
                    mode: options.mode,
                    dtb_addr: None,
                };
                let (status, wait_strategy) = boot::execute_with_guard(
                    &mbox,
                    &ddr,
                    &payload,
                    &boot_options,
                    options.wait_mode,
                    waiter,
                    bringup.as_ref(),
                )?;
                (
                    payload.len(),
                    options.base,
                    options.entry,
                    status,
                    wait_strategy,
                )
            };
        let mut handoff = None;
        let mut evidence = None;
        if status.result != CoreResult::Rejected {
            let record = bram
                .wait_handoff(seq, options.timeout_ms)
                .map_err(|err| HpsError::Boot(BootError::Handoff(err)))?;
            let clock = self.backend.clock();
            clock.settle_before_evidence();
            let first = bram.result_area()?;
            clock.sleep_evidence(Duration::from_millis(EVIDENCE_INTERVAL_MS));
            let second = bram.result_area()?;
            let published = first.magic == platform::RESULT_MAGIC
                && second.magic == platform::RESULT_MAGIC;
            let advancing = second.counter != first.counter;
            handoff = Some(record);
            evidence = Some(ResultEvidence {
                first,
                second,
                published,
                advancing,
            });
        }
        Ok(BootRunOutcome {
            payload_len: staged_len,
            base: staged_base,
            entry: staged_entry,
            seq,
            timeout_ms: options.timeout_ms,
            mode: options.mode,
            wait_strategy,
            status,
            handoff,
            evidence,
        })
    }

    /// Opens the M-to-S monitor event queue & `USB_TX_BUF` BRAM region (`0x4800..0x4FFF`).
    pub fn open_m2s_queue(&self, selector: &BramSelector) -> Result<M2sEventQueue, HpsError> {
        let bram = self.open_bram(selector)?;
        Ok(M2sEventQueue::from_bram(&bram))
    }

    /// Reads the `m2s_events` 128-byte header (`0x4800..0x487F`) read-only.
    pub fn m2s_status(&self, selector: &BramSelector) -> Result<M2sHeader, HpsError> {
        Ok(self.open_m2s_queue(selector)?.read_header()?)
    }

    /// Statelessly sends a typed `MBOX_CMD_EVENT` doorbell (waits for idle so
    /// independent CLI invocations never trigger `OVERRUN`, and optionally
    /// waits for M-mode monitor acknowledgement).
    #[allow(clippy::too_many_arguments)]
    pub fn mbox_send_event(
        &self,
        device: &str,
        event_id: u32,
        arg0: u64,
        arg1: u64,
        arg2: u64,
        seq: Option<u64>,
        timeout_ms: u64,
        wait_for_ack: bool,
    ) -> Result<MboxEventReceipt, HpsError> {
        let mbox = self.open_mailbox(device)?;
        mbox.id()?;
        let seq = match seq {
            Some(seq) => seq,
            None => {
                let count = mbox.doorbell_count()?;
                count
                    .checked_add(1)
                    .ok_or(HpsError::Wait(WaitError::SequenceOutOfRange))?
            }
        };
        mbox.send_event(event_id, arg0, arg1, arg2, seq, timeout_ms, wait_for_ack)?;
        Ok(MboxEventReceipt {
            seq,
            event_id,
            arg0,
            arg1,
            arg2,
        })
    }

    /// Stages `data` into uncached BRAM `USB_TX_BUF` at `buf_offset` (verified
    /// byte-for-byte), then rings `MBOX_CMD_EVENT(M2S_EVENT_USB_TX_DATA)` and
    /// waits for M-mode monitor acknowledgement.
    #[allow(clippy::too_many_arguments)]
    pub fn mbox_send_usb_tx_data(
        &self,
        mbox_device: &str,
        bram_selector: &BramSelector,
        buf_offset: u64,
        data: &[u8],
        cookie: u64,
        seq: Option<u64>,
        timeout_ms: u64,
    ) -> Result<UsbTxSendReceipt, HpsError> {
        let m2s = self.open_m2s_queue(bram_selector)?;
        let expected_checksum = m2s.write_usb_tx_buf(buf_offset, data)?;
        let receipt = self.mbox_send_event(
            mbox_device,
            u32::from(platform::M2S_EVENT_USB_TX_DATA),
            buf_offset,
            data.len() as u64,
            cookie,
            seq,
            timeout_ms,
            true,
        )?;
        Ok(UsbTxSendReceipt {
            mbox_seq: receipt.seq as u32,
            buf_offset,
            len: data.len(),
            cookie,
            expected_checksum,
        })
    }

    /// Read-only stateless snapshot of the BRAM IPC v2 channel (`0x5000..0x7FFF`)
    /// and M-to-S monitor queue (`0x4800..0x4FFF`).
    pub fn ipc_status(
        &self,
        bram_selector: &BramSelector,
        mbox_device: &str,
    ) -> Result<IpcStatusSnapshot, HpsError> {
        let bram = self.open_bram(bram_selector)?;
        let mbox = self.open_mailbox(mbox_device)?;
        let transport = IpcTransport::new(bram, mbox);
        let version = match transport.probe_kernel_version() {
            Ok(ver) => Some(ver),
            Err(IpcError::Uninitialized) => None,
            Err(err) => return Err(HpsError::Ipc(err)),
        };
        let header = transport.read_header()?;
        let counters = transport.read_counters()?;
        let m2s = transport.m2s_queue().read_header()?;
        Ok(IpcStatusSnapshot {
            version,
            header,
            counters,
            m2s,
        })
    }

    fn attach_ipc_v2_ready(
        &self,
        bram_selector: &BramSelector,
        mbox_device: &str,
        timeout_ms: u64,
    ) -> Result<IpcTransport, HpsError> {
        let bram = self.open_bram(bram_selector)?;
        let mbox = self.open_mailbox(mbox_device)?;
        let transport = IpcTransport::new(bram, mbox);
        let clock = self.backend.clock();
        let start = clock.now_ns();
        let budget = clock.scale_timeout_ns(Duration::from_millis(timeout_ms));
        let deadline = start.saturating_add(budget);
        loop {
            match transport.probe_kernel_version() {
                Ok(KernelIpcVersion::V2) => {
                    transport.validate_header()?;
                    return Ok(transport);
                }
                Ok(KernelIpcVersion::V1) => {
                    return Err(HpsError::Ipc(IpcError::UnsupportedVersion(1)));
                }
                Err(IpcError::Uninitialized) => {
                    if clock.now_ns() >= deadline {
                        return Err(HpsError::Ipc(IpcError::Uninitialized));
                    }
                    clock.sleep_poll(Duration::from_millis(1));
                }
                Err(err) => return Err(HpsError::Ipc(err)),
            }
        }
    }

    /// Single-process Tokio IPC v2 session that stages `data` into `USB_TX_BUF`,
    /// dispatches `MBOX_CMD_EVENT(USB_TX_DATA)` through the M-mode monitor ->
    /// `SSIP` -> S-mode kernel handler, and verifies both the matching
    /// `OP_EVT_USB_TX_DONE` IPC v2 event and the `m2s_events` header counters
    /// (including exact FNV-1a 64-bit checksum).
    pub fn ipc_usb_tx(
        &self,
        bram_selector: &BramSelector,
        mbox_device: &str,
        buf_offset: u64,
        data: &[u8],
        cookie: u64,
        timeout_ms: u64,
    ) -> Result<IpcUsbTxOutcome, HpsError> {
        let transport = self.attach_ipc_v2_ready(bram_selector, mbox_device, timeout_ms)?;
        let m2s = transport.m2s_queue();
        m2s.validate_header()?;
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .map_err(HpsError::Io)?;
        let timeout = Duration::from_millis(timeout_ms);
        let options = AsyncIpcOptions {
            default_request_timeout: timeout,
            irq_wait_slice: Duration::from_millis(50),
            poll_interval: Duration::from_millis(1),
            command_channel_capacity: 16,
            event_channel_capacity: 64,
        };
        let (receipt, done) = runtime.block_on(async {
            let waiter: Box<dyn crate::async_ipc::AsyncIrqWaiter> =
                match self.backend.open_async_irq(mbox_device) {
                    Ok(waiter) => waiter,
                    Err(HpsError::Uio(
                        UioError::IrqNotAvailable | UioError::IrqControlUnsupported,
                    )) => Box::new(PollOnlyAsyncIrqWaiter),
                    Err(err) => return Err(err),
                };
            let mut ipc =
                spawn_ipc_driver(transport, waiter, Arc::new(BuiltInHostHandler), options);
            let client = ipc.client();
            let receipt = client
                .send_usb_tx_data(buf_offset, data, cookie, Some(timeout))
                .await?;
            let done_evt = tokio::time::timeout(timeout, async {
                loop {
                    let Some(evt) = ipc.next_event().await else {
                        return Err(IpcError::DriverStopped);
                    };
                    if let Some(done) = evt.usb_tx_done()
                        && done.mbox_seq == receipt.mbox_seq
                        && done.transfer_cookie == cookie
                    {
                        return Ok(done);
                    }
                }
            })
            .await
            .map_err(|_| HpsError::Ipc(IpcError::Timeout))?
            .map_err(HpsError::Ipc)?;
            ipc.shutdown().await;
            Ok((receipt, done_evt))
        })?;
        let m2s_after = m2s.read_header()?;
        Ok(IpcUsbTxOutcome {
            receipt,
            done,
            m2s_after,
        })
    }

    /// Single-process bidirectional IPC v2 smoke run (`PING`, `ECHO`,
    /// `GET_STATS`, `TEST_CALL_HPS -> HOST_ECHO -> EVT_HOST_CALL_DONE`, plus
    /// optional `USB_TX_DATA` dispatch and verification). Runnable identically
    /// on DE10-Nano over SSH and against `--sim-socket`.
    pub fn ipc_smoke(
        &self,
        bram_selector: &BramSelector,
        mbox_device: &str,
        echo_payload: &[u8],
        usb_tx: Option<(u64, &[u8], u64)>,
        timeout_ms: u64,
    ) -> Result<IpcSmokeOutcome, HpsError> {
        let transport = self.attach_ipc_v2_ready(bram_selector, mbox_device, timeout_ms)?;
        let m2s = transport.m2s_queue();
        if usb_tx.is_some() {
            m2s.validate_header()?;
        }
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .map_err(HpsError::Io)?;
        let timeout = Duration::from_millis(timeout_ms);
        let options = AsyncIpcOptions {
            default_request_timeout: timeout,
            irq_wait_slice: Duration::from_millis(50),
            poll_interval: Duration::from_millis(1),
            command_channel_capacity: 16,
            event_channel_capacity: 64,
        };
        let (uptime_ticks, echoed, stats, host_call, usb_tx_pair) = runtime.block_on(async {
            let waiter: Box<dyn crate::async_ipc::AsyncIrqWaiter> =
                match self.backend.open_async_irq(mbox_device) {
                    Ok(waiter) => waiter,
                    Err(HpsError::Uio(
                        UioError::IrqNotAvailable | UioError::IrqControlUnsupported,
                    )) => Box::new(PollOnlyAsyncIrqWaiter),
                    Err(err) => return Err(err),
                };
            let mut ipc =
                spawn_ipc_driver(transport, waiter, Arc::new(BuiltInHostHandler), options);
            let client = ipc.client();

            let uptime = tokio::time::timeout(timeout, client.ping())
                .await
                .map_err(|_| HpsError::Ipc(IpcError::Timeout))?
                .map_err(HpsError::Ipc)?;
            let echoed = tokio::time::timeout(timeout, client.echo(echo_payload))
                .await
                .map_err(|_| HpsError::Ipc(IpcError::Timeout))?
                .map_err(HpsError::Ipc)?;
            let stats = tokio::time::timeout(timeout, client.get_stats())
                .await
                .map_err(|_| HpsError::Ipc(IpcError::Timeout))?
                .map_err(HpsError::Ipc)?;

            let tag = b"cli-smoke-host-call";
            let corr = tokio::time::timeout(timeout, client.test_call_hps(500, tag))
                .await
                .map_err(|_| HpsError::Ipc(IpcError::Timeout))?
                .map_err(HpsError::Ipc)?;
            let host_call = tokio::time::timeout(timeout, async {
                loop {
                    let Some(evt) = ipc.next_event().await else {
                        return Err(IpcError::DriverStopped);
                    };
                    if let Some(done) = evt.host_call_done()
                        && done.corr_id == corr
                    {
                        return Ok(done);
                    }
                }
            })
            .await
            .map_err(|_| HpsError::Ipc(IpcError::Timeout))?
            .map_err(HpsError::Ipc)?;
            if host_call.outcome != HOST_CALL_OK {
                return Err(HpsError::Ipc(IpcError::RemoteStatus {
                    opcode: crate::protocol::ipc::OP_EVT_HOST_CALL_DONE,
                    status: host_call.outcome,
                }));
            }

            let usb_pair = if let Some((buf_offset, data, cookie)) = usb_tx {
                let receipt = client
                    .send_usb_tx_data(buf_offset, data, cookie, Some(timeout))
                    .await?;
                let done = tokio::time::timeout(timeout, async {
                    loop {
                        let Some(evt) = ipc.next_event().await else {
                            return Err(IpcError::DriverStopped);
                        };
                        if let Some(done) = evt.usb_tx_done()
                            && done.mbox_seq == receipt.mbox_seq
                            && done.transfer_cookie == cookie
                        {
                            return Ok(done);
                        }
                    }
                })
                .await
                .map_err(|_| HpsError::Ipc(IpcError::Timeout))?
                .map_err(HpsError::Ipc)?;
                Some((receipt, done))
            } else {
                None
            };

            ipc.shutdown().await;
            Ok((uptime, echoed, stats, host_call, usb_pair))
        })?;
        let m2s_after = m2s.read_header()?;
        let usb_tx = usb_tx_pair.map(|(receipt, done)| IpcUsbTxOutcome {
            receipt,
            done,
            m2s_after,
        });
        Ok(IpcSmokeOutcome {
            uptime_ticks,
            echoed,
            stats,
            host_call,
            usb_tx,
            m2s_after,
        })
    }

    /// Low-level doorbell-only boot request (does not write DDR or run the
    /// active-payload ownership guard), preserving explicit testing of
    /// `BOOT_REASON_PAYLOAD_ACTIVE` rejection by a running payload.
    pub fn boot_send_doorbell_only(
        &self,
        base: u64,
        entry: u64,
        img_len: u64,
        seq: Option<u64>,
        timeout_ms: u64,
        wait_mode: WaitMode,
    ) -> Result<(CoreStatus, WaitStrategyUsed), HpsError> {
        let mbox = self.open_mailbox(mailbox::DEVICE_NAME)?;
        mbox.id()?;
        let seq = match seq {
            Some(seq) => seq,
            None => {
                let count = mbox.doorbell_count()?;
                count
                    .checked_add(1)
                    .ok_or(HpsError::Wait(WaitError::SequenceOutOfRange))?
            }
        };
        let boot_options = BootOptions {
            base,
            entry,
            seq,
            timeout_ms,
            cmd: platform::MBOX_CMD_BOOT,
            mode: BootMode::Machine,
            dtb_addr: None,
        };
        let irq_handle = match wait_mode {
            WaitMode::Poll => None,
            WaitMode::Irq => Some(self.open_uio_irq(mailbox::DEVICE_NAME)?),
            WaitMode::Auto => self.open_uio_irq(mailbox::DEVICE_NAME).ok(),
        };
        let waiter: Option<&dyn IrqWaiter> = irq_handle.as_deref();
        Ok(boot::send_request_without_staging(
            &mbox,
            img_len,
            &boot_options,
            wait_mode,
            waiter,
        )?)
    }

    // ---------------------------------------------------------------------
    // GHRD bridge/reset/bring-up controls behind the API.
    // ---------------------------------------------------------------------

    fn bringup_control(&self) -> Result<BringupControl<Box<dyn BringupBus>>, HpsError> {
        let bus = self.backend.bringup_bus()?;
        Ok(BringupControl::with_clock(bus, self.backend.clock()))
    }

    pub fn ghrd_status(&self) -> Result<GhrdStatusOutcome, HpsError> {
        self.backend.ghrd_status()
    }

    pub fn ghrd_sysid(&self) -> Result<SysIdOutcome, HpsError> {
        self.backend.ghrd_sysid()
    }

    pub fn enable_bridge(&self) -> Result<BridgeEnableOutcome, HpsError> {
        self.backend.enable_bridge()
    }

    pub fn led_get(&self) -> Result<u8, HpsError> {
        self.backend.led_get()
    }

    pub fn led_set(&self, value: u8) -> Result<LedReadback, HpsError> {
        self.backend.led_set(value)
    }

    pub fn core_release(&self) -> Result<CoreControlState, HpsError> {
        Ok(self.bringup_control()?.core_release()?)
    }

    pub fn core_status(&self) -> Result<CoreControlState, HpsError> {
        Ok(self.bringup_control()?.core_status()?)
    }

    pub fn core_restart_status(&self) -> Result<RestartStatus, HpsError> {
        Ok(self.bringup_control()?.restart_status()?)
    }

    pub fn core_restart(
        &self,
        options: &CoreRestartOptions,
    ) -> Result<CoreRestartOutcome, HpsError> {
        Ok(self.bringup_control()?.core_restart(options)?)
    }

    pub fn core_restart_clear_errors(
        &self,
        clear_timeout: bool,
        clear_overlap: bool,
    ) -> Result<RestartClearOutcome, HpsError> {
        Ok(self
            .bringup_control()?
            .clear_restart_errors(clear_timeout, clear_overlap)?)
    }

    pub fn core_restart_set_timeout(&self, cycles: u32) -> Result<u32, HpsError> {
        Ok(self
            .bringup_control()?
            .set_restart_timeout_cycles(cycles)?)
    }

    /// Unified, idempotent HPS-controlled core reset & DDR reboot:
    /// 1. Pre-validates payload file/bytes and DDR boot range (`InvalidBootRange`)
    ///    and verifies mailbox identity & IRQ capabilities *before* touching any
    ///    reset or memory register (zero side effects on bad arguments).
    /// 2. Executes a DDR-safe warm core reset into `--hold` (`AUTO_RESUME=0`),
    ///    draining low-bus slaves + Cyclone V DDR banks + `ingrid_cache_l1_v0`,
    ///    soft-resetting core/UART/CLINT/`cache_ctrl`/mailbox, and surfacing
    ///    typed [`crate::DrainStage`] timeouts while leaving the core safely
    ///    held/parked on error.
    /// 3. While the core is held in reset (zero concurrent core DDR traffic):
    ///    stages & byte-for-byte verifies `[base, base+len)` in DDR (leaving
    ///    all non-overlapping DDR preserved), OR for `ReuseDdr` (`--no-stage`)
    ///    performs zero DDR writes and validates DDR readability.
    /// 4. Opens the mailbox UIO IRQ handle, releases the core (`core_release`),
    ///    and waits with a bounded deadline for bootloader `CORE_READY`.
    /// 5. Stages & rings the mailbox `CMD_BOOT` request (`BootMode::Machine` or
    ///    `BootMode::Supervisor`), waits for the sequence-matched boot result,
    ///    and collects the BRAM `HANDOFF` record + `RESULT` evidence.
    pub fn core_reboot(&self, options: &CoreRebootOptions) -> Result<CoreRebootReport, HpsError> {
        enum ResolvedStaging {
            Single(Vec<u8>),
            OpenSbi {
                fw_bytes: Vec<u8>,
                fw_addr: u64,
                dtb_bytes: Vec<u8>,
                dtb_addr: u64,
                kernel_bytes: Vec<u8>,
                kernel_addr: u64,
            },
            Reuse,
        }

        // 1. Pre-resolve payload(s) and pre-validate DDR boot ranges BEFORE resetting.
        let (staging, boot_base, boot_entry, img_len, dtb_addr): (
            ResolvedStaging,
            u64,
            u64,
            u64,
            Option<u64>,
        ) = match &options.payload {
            RebootPayloadSource::StageFile(path) => {
                let bytes = Self::read_ddr_file(path)?;
                let len = bytes.len() as u64;
                boot::validate_boot_range(options.base, options.entry, len)?;
                (
                    ResolvedStaging::Single(bytes),
                    options.base,
                    options.entry,
                    len,
                    options.dtb_addr,
                )
            }
            RebootPayloadSource::StageBytes(bytes) => {
                let len = bytes.len() as u64;
                boot::validate_boot_range(options.base, options.entry, len)?;
                (
                    ResolvedStaging::Single(bytes.clone()),
                    options.base,
                    options.entry,
                    len,
                    options.dtb_addr,
                )
            }
            RebootPayloadSource::ReuseDdr { img_len } => {
                if options.mode == BootMode::OpenSbi {
                    return Err(HpsError::Boot(BootError::InvalidBootRange {
                        base: options.base,
                        entry: options.entry,
                        img_len: *img_len,
                        reason: "BootMode::OpenSbi cannot use ReuseDdr (--no-stage); upstream OpenSBI fw_jump mutates .data and patches the DTB in place and must be re-staged",
                    }));
                }
                boot::validate_boot_range(options.base, options.entry, *img_len)?;
                (
                    ResolvedStaging::Reuse,
                    options.base,
                    options.entry,
                    *img_len,
                    options.dtb_addr,
                )
            }
            RebootPayloadSource::StageOpenSbiFiles {
                opensbi_path,
                dtb_path,
                kernel_path,
                opensbi_addr,
                dtb_addr,
                kernel_addr,
            } => {
                let fw_bytes = Self::read_ddr_file(opensbi_path)?;
                let dtb_bytes = Self::read_ddr_file(dtb_path)?;
                let kernel_bytes = Self::read_ddr_file(kernel_path)?;
                let fw_len = fw_bytes.len() as u64;
                let entry = options.entry;
                boot::validate_boot_range(*opensbi_addr, entry, fw_len)?;
                BootMode::opensbi_flags_for_dtb(*dtb_addr)?;
                if (*kernel_addr & 0x3) != 0 {
                    return Err(HpsError::Boot(BootError::InvalidBootRange {
                        base: *kernel_addr,
                        entry: *kernel_addr,
                        img_len: kernel_bytes.len() as u64,
                        reason: "OpenSBI kernel staging address must be 4-byte aligned",
                    }));
                }
                boot::validate_ddr_segments(&[
                    boot::DdrSegment {
                        name: "opensbi",
                        addr: *opensbi_addr,
                        bytes: &fw_bytes,
                    },
                    boot::DdrSegment {
                        name: "dtb",
                        addr: *dtb_addr,
                        bytes: &dtb_bytes,
                    },
                    boot::DdrSegment {
                        name: "kernel",
                        addr: *kernel_addr,
                        bytes: &kernel_bytes,
                    },
                ])?;
                (
                    ResolvedStaging::OpenSbi {
                        fw_bytes,
                        fw_addr: *opensbi_addr,
                        dtb_bytes,
                        dtb_addr: *dtb_addr,
                        kernel_bytes,
                        kernel_addr: *kernel_addr,
                    },
                    *opensbi_addr,
                    entry,
                    fw_len,
                    Some(*dtb_addr),
                )
            }
            RebootPayloadSource::StageOpenSbiBytes {
                opensbi_bytes,
                dtb_bytes,
                kernel_bytes,
                opensbi_addr,
                dtb_addr,
                kernel_addr,
            } => {
                let fw_len = opensbi_bytes.len() as u64;
                let entry = options.entry;
                boot::validate_boot_range(*opensbi_addr, entry, fw_len)?;
                BootMode::opensbi_flags_for_dtb(*dtb_addr)?;
                if (*kernel_addr & 0x3) != 0 {
                    return Err(HpsError::Boot(BootError::InvalidBootRange {
                        base: *kernel_addr,
                        entry: *kernel_addr,
                        img_len: kernel_bytes.len() as u64,
                        reason: "OpenSBI kernel staging address must be 4-byte aligned",
                    }));
                }
                boot::validate_ddr_segments(&[
                    boot::DdrSegment {
                        name: "opensbi",
                        addr: *opensbi_addr,
                        bytes: opensbi_bytes,
                    },
                    boot::DdrSegment {
                        name: "dtb",
                        addr: *dtb_addr,
                        bytes: dtb_bytes,
                    },
                    boot::DdrSegment {
                        name: "kernel",
                        addr: *kernel_addr,
                        bytes: kernel_bytes,
                    },
                ])?;
                (
                    ResolvedStaging::OpenSbi {
                        fw_bytes: opensbi_bytes.clone(),
                        fw_addr: *opensbi_addr,
                        dtb_bytes: dtb_bytes.clone(),
                        dtb_addr: *dtb_addr,
                        kernel_bytes: kernel_bytes.clone(),
                        kernel_addr: *kernel_addr,
                    },
                    *opensbi_addr,
                    entry,
                    fw_len,
                    Some(*dtb_addr),
                )
            }
        };

        // Verify device access, mailbox identity, and IRQ mode BEFORE resetting.
        let mbox = self.open_mailbox(mailbox::DEVICE_NAME)?;
        mbox.id()?;
        if options.wait_mode == WaitMode::Irq && !mbox.caps()?.hps_notify {
            return Err(HpsError::Boot(BootError::Wait(
                WaitError::HpsNotificationUnsupported,
            )));
        }
        let bram = self.open_bram(&BramSelector::default())?;
        let ddr = self.open_ddr(&options.ddr_selector)?;

        // 2. DDR-safe warm reset into --hold (AUTO_RESUME=0).
        let restart = self.core_restart(&CoreRestartOptions {
            auto_resume: false,
            hw_timeout_cycles: options.hw_timeout_cycles,
            poll_timeout_ms: options.timeout_ms,
        })?;

        // 3. Stage or validate DDR while core is held in reset (zero core DDR traffic).
        let staged_to_ddr = match staging {
            ResolvedStaging::Single(bytes) => {
                ddr.load_image(&bytes, boot_base).map_err(BootError::Ddr)?;
                true
            }
            ResolvedStaging::OpenSbi {
                fw_bytes,
                fw_addr,
                dtb_bytes,
                dtb_addr,
                kernel_bytes,
                kernel_addr,
            } => {
                boot::stage_opensbi_segments(
                    &ddr,
                    &fw_bytes,
                    fw_addr,
                    &dtb_bytes,
                    dtb_addr,
                    &kernel_bytes,
                    kernel_addr,
                )?;
                true
            }
            ResolvedStaging::Reuse => {
                // Zero DDR writes: confirm entry & range endpoints are readable.
                let base_off = boot_base - platform::PAYLOAD_BASE;
                let entry_off = boot_entry - platform::PAYLOAD_BASE;
                let mut probe = [0u8; 4];
                let entry_probe_len = (boot_base + img_len - boot_entry).min(4) as usize;
                ddr.read_payload(entry_off, &mut probe[..entry_probe_len])
                    .map_err(|err| BootError::Ddr(DdrError::Access(err)))?;
                let mut edge = [0u8; 1];
                ddr.read_payload(base_off, &mut edge)
                    .map_err(|err| BootError::Ddr(DdrError::Access(err)))?;
                ddr.read_payload(base_off + img_len - 1, &mut edge)
                    .map_err(|err| BootError::Ddr(DdrError::Access(err)))?;
                false
            }
        };

        // 4. Open UIO IRQ handle BEFORE releasing core so bootloader's
        //    `publishReady()` (`CORE_READY` + `HPS_NOTIFY`) is never missed.
        let irq_handle = match options.wait_mode {
            WaitMode::Poll => None,
            WaitMode::Irq => Some(self.open_uio_irq(mailbox::DEVICE_NAME)?),
            WaitMode::Auto => self.open_uio_irq(mailbox::DEVICE_NAME).ok(),
        };
        let waiter: Option<&dyn IrqWaiter> = irq_handle.as_deref();

        let rel = self.core_release()?;
        if !rel.requested || !rel.released {
            return Err(HpsError::Ghrd(GhrdError::CoreReleaseNotEffective {
                requested: rel.requested,
                released: rel.released,
            }));
        }

        let (ready_status, ready_wait_strategy) =
            mbox.wait_ready_with_mode(options.timeout_ms, options.wait_mode, waiter)?;

        // 5. Execute normal mailbox boot handshake & wait for acknowledgement.
        let seq = match options.seq {
            Some(seq) => seq,
            None => {
                let count = mbox.doorbell_count()?;
                count
                    .checked_add(1)
                    .ok_or(HpsError::Wait(WaitError::SequenceOutOfRange))?
            }
        };
        let effective_mode = match &options.payload {
            RebootPayloadSource::StageOpenSbiFiles { .. }
            | RebootPayloadSource::StageOpenSbiBytes { .. } => BootMode::OpenSbi,
            _ => options.mode,
        };
        let boot_options = BootOptions {
            base: boot_base,
            entry: boot_entry,
            seq,
            timeout_ms: options.timeout_ms,
            cmd: platform::MBOX_CMD_BOOT,
            mode: effective_mode,
            dtb_addr,
        };
        let (status, wait_strategy) = boot::send_request_without_staging(
            &mbox,
            img_len,
            &boot_options,
            options.wait_mode,
            waiter,
        )?;
        let mut handoff = None;
        let mut evidence = None;
        if status.result != CoreResult::Rejected {
            let record = bram
                .wait_handoff(seq, options.timeout_ms)
                .map_err(|err| HpsError::Boot(BootError::Handoff(err)))?;
            let clock = self.backend.clock();
            clock.settle_before_evidence();
            let first = bram.result_area()?;
            clock.sleep_evidence(Duration::from_millis(EVIDENCE_INTERVAL_MS));
            let second = bram.result_area()?;
            let published = first.magic == platform::RESULT_MAGIC
                && second.magic == platform::RESULT_MAGIC;
            let advancing = second.counter != first.counter;
            handoff = Some(record);
            evidence = Some(ResultEvidence {
                first,
                second,
                published,
                advancing,
            });
        }
        let boot = BootRunOutcome {
            payload_len: usize::try_from(img_len).unwrap_or(usize::MAX),
            base: boot_base,
            entry: boot_entry,
            seq,
            timeout_ms: options.timeout_ms,
            mode: effective_mode,
            wait_strategy,
            status,
            handoff,
            evidence,
        };
        Ok(CoreRebootReport {
            restart,
            staged_to_ddr,
            ddr_preserved_outside_image: true,
            payload_len: img_len,
            base: boot_base,
            entry: boot_entry,
            mode: effective_mode,
            ready_status,
            ready_wait_strategy,
            boot,
        })
    }

    // ---------------------------------------------------------------------
    // FPGA manager/Linux overlay adapter behind the API (not yet a CLI command).
    // ---------------------------------------------------------------------

    pub fn fpga_managers(&self) -> Result<Vec<FpgaManagerInfo>, HpsError> {
        self.backend.fpga_managers()
    }

    pub fn overlay_endpoint_available(&self) -> Result<bool, HpsError> {
        self.backend.overlay_endpoint_available()
    }
}
