//! High-level boundary facade: one coherent public API for the Ingrid HPS/FPGA
//! boundary. Linux UIO/`/dev/mem`/FPGA-manager mechanics stay behind this API;
//! the CLI is a thin first client that parses arguments and prints results.

use std::fs;
use std::io;
use std::thread;
use std::time::Duration;

use crate::config::BoundaryConfig;
use crate::error::{AccessError, BootError, BramError, HpsError, WaitError};
use crate::ghrd::{
    BridgeEnableOutcome, BridgeStatus, CoreControlState, CoreRestartOptions, CoreRestartOutcome,
    GhrdHardware, LedReadback, RestartClearOutcome, RestartStatus, SysIdInfo, GHRD_BRAM_ADDR,
    GHRD_BRAM_END, GHRD_SYSID,
};
use crate::irq::{IrqWaiter, UioIrqControlResult, UioIrqInfo, UioIrqWaitResult};
use crate::linux::{fpga_manager, uio};
use crate::linux::uio::UioIrq;
use crate::mapping::{find_map_by_index, plan_map, MapPlan, UioDevice, UioMap};
use crate::mmio::AccessWidth;
use crate::platform;
use crate::protocol::boot::{self, BootOptions, DEFAULT_TIMEOUT_MS as BOOT_DEFAULT_TIMEOUT_MS};
use crate::protocol::mailbox::{
    self, Caps, CoreResult, CoreStatus, HpsNotifyEvent, HpsNotifyStatus, IrqStatus, Mailbox,
    WaitMode, WaitStrategyUsed,
};
use crate::protocol::bram::{Bram, Handoff, ResultArea};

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

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BootRunOptions {
    pub payload_path: String,
    pub base: u64,
    pub entry: u64,
    pub seq: Option<u64>,
    pub timeout_ms: u64,
    pub wait_mode: WaitMode,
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
    pub wait_strategy: WaitStrategyUsed,
    pub status: CoreStatus,
    pub handoff: Option<Handoff>,
    pub evidence: Option<ResultEvidence>,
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
}

impl IngridHps {
    pub fn new(config: BoundaryConfig) -> Self {
        Self { config }
    }

    pub fn config(&self) -> &BoundaryConfig {
        &self.config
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
        Ok(uio::discover_io_devices(&self.config.sysfs_root)?)
    }

    pub fn find_uio_device(&self, name: &str) -> Result<UioDevice, HpsError> {
        let devices = self.uio_devices()?;
        let idx = uio::find_device_by_name(&devices, name)?;
        Ok(devices[idx].clone())
    }

    pub fn plan_uio(&self, name: &str, map_index: usize) -> Result<UioPlanInfo, HpsError> {
        let device = self.find_uio_device(name)?;
        let map = find_map_by_index(&device, map_index)?.clone();
        let plan = plan_map(&map, uio::page_size())?;
        Ok(UioPlanInfo { device, map, plan })
    }

    // ---------------------------------------------------------------------
    // UIO interrupt primitives (device discovered by sysfs name).
    // ---------------------------------------------------------------------

    fn uio_irq_target(&self, name: &str) -> Result<(UioDevice, String), HpsError> {
        let device = self.find_uio_device(name)?;
        let dev_path = uio::format_device_path(&self.config.dev_root, device.index)?;
        Ok((device, dev_path))
    }

    /// Opens the interrupt event source of a named UIO device. The handle is
    /// an [`IrqWaiter`] that protocol layers can hold across waits.
    pub fn open_uio_irq(&self, device: &str) -> Result<UioIrq, HpsError> {
        let found = self.find_uio_device(device)?;
        Ok(uio::open_irq_in(&self.config.dev_root, &found)?)
    }

    /// Optional sysfs IRQ metadata (event count, device-tree `interrupts`
    /// hint). Never fails merely because a device has no interrupt.
    pub fn uio_irq_info(&self, device: &str) -> Result<UioIrqInfo, HpsError> {
        let (found, dev_path) = self.uio_irq_target(device)?;
        let info = uio::irq_sysfs_info(&self.config.sysfs_root, &found)?;
        Ok(UioIrqInfo {
            device_name: found.name,
            index: found.index,
            dev_path,
            event_count: info.event_count,
            irq_declared: info.irq_declared,
        })
    }

    fn uio_irq_control(&self, device: &str, enable: bool) -> Result<UioIrqControlResult, HpsError> {
        let (found, dev_path) = self.uio_irq_target(device)?;
        let irq = UioIrq::open_path(&dev_path)?;
        tracing::debug!(device = %found.name, path = %dev_path, enable, "UIO irqcontrol");
        if enable {
            irq.enable_irq()?;
        } else {
            irq.disable_irq()?;
        }
        Ok(UioIrqControlResult {
            device_name: found.name,
            index: found.index,
            dev_path,
            enabled: enable,
        })
    }

    /// Enables (re-arms) the UIO interrupt: writes `1u32` to `/dev/uioN`.
    pub fn uio_irq_enable(&self, device: &str) -> Result<UioIrqControlResult, HpsError> {
        self.uio_irq_control(device, true)
    }

    /// Disables (masks) the UIO interrupt: writes `0u32` to `/dev/uioN`.
    pub fn uio_irq_disable(&self, device: &str) -> Result<UioIrqControlResult, HpsError> {
        self.uio_irq_control(device, false)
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
        let (found, dev_path) = self.uio_irq_target(device)?;
        let irq = UioIrq::open_path(&dev_path)?;
        if rearm_before_wait {
            irq.enable_irq()?;
        }
        tracing::debug!(device = %found.name, path = %dev_path, ?timeout, rearm_before_wait, "UIO irq wait");
        let count = irq.wait_irq(timeout)?;
        Ok(UioIrqWaitResult {
            device_name: found.name,
            index: found.index,
            dev_path,
            count,
            rearmed: rearm_before_wait,
        })
    }

    // ---------------------------------------------------------------------
    // BRAM playground primitives.
    // ---------------------------------------------------------------------

    fn open_bram(&self, selector: &BramSelector) -> Result<Bram, HpsError> {
        Bram::open(&self.config, &selector.device, selector.map_index)
            .map_err(HpsError::Uio)
    }

    pub fn bram_info(&self, selector: &BramSelector) -> Result<BramInfo, HpsError> {
        let bram = self.open_bram(selector)?;
        let plan = bram
            .plan
            .as_ref()
            .ok_or(HpsError::Access(AccessError::AccessOutOfBounds))?
            .clone();
        let dev_path = uio::format_device_path(&self.config.dev_root, bram.index)
            .map_err(HpsError::Uio)?;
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
    // Mailbox/boot protocol facade.
    // ---------------------------------------------------------------------

    fn open_mailbox(&self, device: &str) -> Result<Mailbox, HpsError> {
        Mailbox::open(&self.config, device).map_err(HpsError::Mailbox)
    }

    pub fn mbox_info(&self, device: &str) -> Result<MboxInfo, HpsError> {
        let mbox = self.open_mailbox(device)?;
        let id_raw = mbox.read_id_raw()?;
        let caps_raw = mbox.read_caps_raw()?;
        let caps = Caps::decode(caps_raw);
        let id_ok = id_raw == platform::MBOX_ID_VALUE;
        let expected_version = (platform::MBOX_CAPS_VALUE & 0xFFFF) as u16;
        let caps_ok = caps.version == expected_version;
        let dev_path = uio::format_device_path(&self.config.dev_root, mbox.index)
            .map_err(HpsError::Uio)?;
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

    pub fn boot_run(&self, options: &BootRunOptions) -> Result<BootRunOutcome, HpsError> {
        let mbox = self.open_mailbox(mailbox::DEVICE_NAME)?;
        let bram = Bram::open(&self.config, crate::protocol::bram::DEVICE_NAME, 0)?;
        mbox.id()?;

        let metadata = fs::metadata(&options.payload_path)
            .map_err(|err| HpsError::Boot(BootError::PayloadRead(err.kind(), err.to_string())))?;
        if metadata.len() > platform::PAYLOAD_SIZE {
            return Err(HpsError::Boot(BootError::PayloadTooLarge(
                platform::PAYLOAD_SIZE,
            )));
        }
        let payload = fs::read(&options.payload_path)
            .map_err(|err| HpsError::Boot(BootError::PayloadRead(err.kind(), err.to_string())))?;

        let seq = match options.seq {
            Some(seq) => seq,
            None => {
                let count = mbox.doorbell_count()?;
                count
                    .checked_add(1)
                    .ok_or(HpsError::Wait(WaitError::SequenceOutOfRange))?
            }
        };
        let boot_options = BootOptions {
            base: options.base,
            entry: options.entry,
            seq,
            timeout_ms: options.timeout_ms,
            cmd: platform::MBOX_CMD_BOOT,
        };
        // Open the UIO IRQ handle *before* ringing the doorbell so the kernel
        // listener event counter snapshots prior to any core response.
        let irq_handle = match options.wait_mode {
            WaitMode::Poll => None,
            WaitMode::Irq => Some(self.open_uio_irq(mailbox::DEVICE_NAME)?),
            WaitMode::Auto => self.open_uio_irq(mailbox::DEVICE_NAME).ok(),
        };
        let waiter: Option<&dyn IrqWaiter> = irq_handle.as_ref().map(|h| h as &dyn IrqWaiter);
        let (status, wait_strategy) = boot::execute_with_mode(
            &mbox,
            &bram,
            &payload,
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
            let first = bram.result_area()?;
            thread::sleep(Duration::from_millis(EVIDENCE_INTERVAL_MS));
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
            payload_len: payload.len(),
            base: options.base,
            entry: options.entry,
            seq,
            timeout_ms: options.timeout_ms,
            wait_strategy,
            status,
            handoff,
            evidence,
        })
    }

    // ---------------------------------------------------------------------
    // GHRD bridge/reset/bring-up controls behind the API.
    // ---------------------------------------------------------------------

    fn hardware(&self) -> GhrdHardware {
        GhrdHardware::new(&self.config.dev_mem_path)
    }

    pub fn ghrd_status(&self) -> Result<GhrdStatusOutcome, HpsError> {
        let hardware = self.hardware();
        let bridge = hardware.bridge_status()?;
        let mut sysid = None;
        let mut sysid_matches = false;
        if bridge.enabled {
            let info = hardware.sysid()?;
            sysid_matches = info.id == GHRD_SYSID;
            sysid = Some(info);
        }
        Ok(GhrdStatusOutcome {
            bridge,
            sysid,
            expected_sysid: GHRD_SYSID,
            sysid_matches,
        })
    }

    pub fn ghrd_sysid(&self) -> Result<SysIdOutcome, HpsError> {
        let info = self.hardware().sysid()?;
        Ok(SysIdOutcome {
            matches: info.id == GHRD_SYSID,
            expected_sysid: GHRD_SYSID,
            info,
        })
    }

    pub fn enable_bridge(&self) -> Result<BridgeEnableOutcome, HpsError> {
        Ok(self.hardware().enable_bridge()?)
    }

    pub fn led_get(&self) -> Result<u8, HpsError> {
        Ok(self.hardware().led_get()?)
    }

    pub fn led_set(&self, value: u8) -> Result<LedReadback, HpsError> {
        Ok(self.hardware().led_set(value)?)
    }

    pub fn core_release(&self) -> Result<CoreControlState, HpsError> {
        Ok(self.hardware().core_release()?)
    }

    pub fn core_status(&self) -> Result<CoreControlState, HpsError> {
        Ok(self.hardware().core_status()?)
    }

    pub fn core_restart_status(&self) -> Result<RestartStatus, HpsError> {
        Ok(self.hardware().core_restart_status()?)
    }

    pub fn core_restart(
        &self,
        options: &CoreRestartOptions,
    ) -> Result<CoreRestartOutcome, HpsError> {
        Ok(self.hardware().core_restart(options)?)
    }

    pub fn core_restart_clear_errors(
        &self,
        clear_timeout: bool,
        clear_overlap: bool,
    ) -> Result<RestartClearOutcome, HpsError> {
        Ok(self
            .hardware()
            .core_restart_clear_errors(clear_timeout, clear_overlap)?)
    }

    pub fn core_restart_set_timeout(&self, cycles: u32) -> Result<u32, HpsError> {
        Ok(self.hardware().core_restart_set_timeout(cycles)?)
    }

    // ---------------------------------------------------------------------
    // FPGA manager/Linux overlay adapter behind the API (not yet a CLI command).
    // ---------------------------------------------------------------------

    pub fn fpga_managers(&self) -> Result<Vec<FpgaManagerInfo>, HpsError> {
        let managers = fpga_manager::discover_fpga_managers(&self.config.sysfs_root)?;
        Ok(managers
            .into_iter()
            .map(|m| FpgaManagerInfo {
                index: m.index,
                name: m.name,
                state: m.state,
            })
            .collect())
    }

    pub fn overlay_endpoint_available(&self) -> Result<bool, HpsError> {
        Ok(fpga_manager::overlay_endpoint_available(&self.config.sysfs_root)?)
    }
}
