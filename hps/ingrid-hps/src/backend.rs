//! Shared hardware-access layer (HAL) traits and the real Linux backend.
//!
//! [`HardwareBackend`] decouples [`crate::IngridHps`] and the protocol layers
//! from how device memory, interrupts, bring-up registers, and monotonic
//! waiting are transported. [`LinuxBackend`] implements the production DE10-Nano
//! path (UIO sysfs/mmap, `/dev/uioN` interrupts, `/dev/mem` GHRD controls,
//! Linux `fpga_manager`), while [`crate::sim::SimBackend`] implements the same
//! contract over a Unix domain socket to the Verilator fabric simulator.

use std::fmt;
use std::sync::{Arc, OnceLock};
use std::thread;
use std::time::{Duration, Instant};

use crate::async_ipc::{AsyncIrqWaiter, LinuxAsyncIrqWaiter};
use crate::config::BoundaryConfig;
use crate::error::{HpsError, UioError};
use crate::ghrd::{
    BridgeEnableOutcome, BringupBus, GhrdHardware, LedReadback, GHRD_SYSID,
};
use crate::hps::{BramSelector, FpgaManagerInfo, GhrdStatusOutcome, SysIdOutcome};
use crate::irq::{IrqWaiter, UioIrqControlResult, UioIrqInfo, UioIrqWaitResult};
use crate::linux::{fpga_manager, uio};
use crate::linux::uio::UioIrq;
use crate::mapping::UioDevice;
use crate::protocol::bram::Bram;
use crate::protocol::cache_ctrl::CacheCtrl;
use crate::protocol::ddr::{Ddr, DdrSelector};
use crate::protocol::mailbox::Mailbox;

/// Monotonic time and wait primitive used by protocol poll loops, warm-restart
/// polling, and boot result-area evidence sampling.
pub trait WaitClock: fmt::Debug + Send + Sync {
    /// Returns the current monotonic timestamp in nanoseconds.
    fn now_ns(&self) -> u64;

    /// Converts a wall-clock timeout into a wait budget in nanoseconds for this
    /// clock. A zero duration remains zero; any non-zero duration remains at
    /// least 1 ns.
    fn scale_timeout_ns(&self, timeout: Duration) -> u64;

    /// Sleeps or advances time for one polling interval.
    fn sleep_poll(&self, interval: Duration);

    /// Sleeps or advances time between result-area evidence samples in
    /// `IngridHps::boot_run`.
    fn sleep_evidence(&self, interval: Duration);

    /// Optional simulation settle step right after `core_release` or
    /// `core_restart --auto-resume`, allowing CDC synchronizers and bootloader
    /// startup (`CORE_READY`) to settle before returning to the caller.
    /// Returns `true` when simulated time was advanced; real hardware is a
    /// no-op returning `false`.
    fn settle_after_core_release(&self) -> bool {
        false
    }

    /// Optional simulation settle step between `wait_handoff` and the first
    /// `RESULT` sample in `IngridHps::boot_run`, mirroring Linux IRQ/syscall
    /// turnaround so newly launched payloads reach their result loop before the
    /// first sample is read. Real hardware is a no-op.
    fn settle_before_evidence(&self) {}
}

static REAL_CLOCK_ORIGIN: OnceLock<Instant> = OnceLock::new();
static REAL_CLOCK_SHARED: OnceLock<Arc<dyn WaitClock>> = OnceLock::new();

/// Wall-clock [`WaitClock`] backed by `std::time::Instant` and
/// `std::thread::sleep` (unscaled timeouts).
#[derive(Debug, Default, Clone, Copy)]
pub struct RealWaitClock;

impl RealWaitClock {
    pub fn new() -> Self {
        Self
    }

    /// Returns a process-wide shared `Arc<dyn WaitClock>` backed by the real
    /// monotonic wall clock.
    pub fn shared() -> Arc<dyn WaitClock> {
        Arc::clone(REAL_CLOCK_SHARED.get_or_init(|| Arc::new(RealWaitClock)))
    }
}

impl WaitClock for RealWaitClock {
    fn now_ns(&self) -> u64 {
        let origin = REAL_CLOCK_ORIGIN.get_or_init(Instant::now);
        origin.elapsed().as_nanos().min(u64::MAX as u128) as u64
    }

    fn scale_timeout_ns(&self, timeout: Duration) -> u64 {
        timeout.as_nanos().min(u64::MAX as u128) as u64
    }

    fn sleep_poll(&self, interval: Duration) {
        thread::sleep(interval);
    }

    fn sleep_evidence(&self, interval: Duration) {
        thread::sleep(interval);
    }
}

/// Hardware-access backend injected into [`crate::IngridHps`].
pub trait HardwareBackend: fmt::Debug + Send + Sync {
    /// Human-readable backend identifier (`"linux"` or `"verilator-sim"`).
    fn name(&self) -> &'static str;

    /// Wait/polling clock associated with this backend.
    fn clock(&self) -> Arc<dyn WaitClock>;

    /// Page size used for UIO map planning.
    fn page_size(&self) -> u64;

    /// Display path for a UIO device index (for example `/dev/uio0` on Linux
    /// or `sim://uio0` in simulation).
    fn uio_dev_path(&self, index: usize) -> Result<String, HpsError>;

    /// Discovers UIO devices exposed by this backend.
    fn uio_devices(&self) -> Result<Vec<UioDevice>, HpsError>;

    /// Opens an interrupt event source for the named UIO device.
    fn open_irq(&self, device: &str) -> Result<Box<dyn IrqWaiter>, HpsError>;

    /// Opens an async interrupt waiter for Tokio IPC v2 (must be called inside
    /// a Tokio runtime context). Defaults to `IrqNotAvailable` for backends
    /// without async IRQ support so callers can fall back to polling.
    fn open_async_irq(&self, _device: &str) -> Result<Box<dyn AsyncIrqWaiter>, HpsError> {
        Err(HpsError::Uio(UioError::IrqNotAvailable))
    }

    /// Reads optional UIO interrupt metadata for the named device.
    fn uio_irq_info(&self, device: &str) -> Result<UioIrqInfo, HpsError>;

    /// Enables (re-arms) the interrupt on the named UIO device.
    fn uio_irq_enable(&self, device: &str) -> Result<UioIrqControlResult, HpsError>;

    /// Disables (masks) the interrupt on the named UIO device.
    fn uio_irq_disable(&self, device: &str) -> Result<UioIrqControlResult, HpsError>;

    /// Waits for an interrupt on the named UIO device.
    fn uio_irq_wait(
        &self,
        device: &str,
        timeout: Option<Duration>,
        rearm_before_wait: bool,
    ) -> Result<UioIrqWaitResult, HpsError>;

    /// Opens the shared BRAM region for the requested selector.
    fn open_bram(&self, selector: &BramSelector) -> Result<Bram, HpsError>;

    /// Opens the 64 MiB DDR3 main-memory carveout (`ingrid-ddr` UIO or
    /// `/dev/mem` `O_SYNC` fallback).
    fn open_ddr(&self, selector: &DdrSelector) -> Result<Ddr, HpsError>;

    /// Opens the `ingrid_cache_ctrl` control/status window (`ingrid-cache`).
    fn open_cache_ctrl(&self, device: &str) -> Result<CacheCtrl, HpsError>;

    /// Opens the Ingrid mailbox register window.
    fn open_mailbox(&self, device: &str) -> Result<Mailbox, HpsError>;

    /// Returns a register-level bus to the `ingrid_bringup` control block.
    fn bringup_bus(&self) -> Result<Box<dyn BringupBus>, HpsError>;

    /// Reads GHRD lightweight bridge status and optional SYSID (DE10-Nano only).
    fn ghrd_status(&self) -> Result<GhrdStatusOutcome, HpsError>;

    /// Reads GHRD SYSID (DE10-Nano only).
    fn ghrd_sysid(&self) -> Result<SysIdOutcome, HpsError>;

    /// Enables the GHRD lightweight bridge (DE10-Nano only).
    fn enable_bridge(&self) -> Result<BridgeEnableOutcome, HpsError>;

    /// Reads GHRD LED PIO state (DE10-Nano only).
    fn led_get(&self) -> Result<u8, HpsError>;

    /// Writes GHRD LED PIO state (DE10-Nano only).
    fn led_set(&self, value: u8) -> Result<LedReadback, HpsError>;

    /// Discovers Linux `fpga_manager` devices (DE10-Nano Linux only).
    fn fpga_managers(&self) -> Result<Vec<FpgaManagerInfo>, HpsError>;

    /// Checks whether Linux configfs DT overlays are available (DE10-Nano Linux only).
    fn overlay_endpoint_available(&self) -> Result<bool, HpsError>;
}

/// Production Linux HPS backend using sysfs UIO discovery, `/dev/uioN` mmap
/// and interrupts, `/dev/mem` GHRD controls, and Linux `fpga_manager`.
#[derive(Debug, Clone)]
pub struct LinuxBackend {
    config: BoundaryConfig,
}

impl LinuxBackend {
    pub fn new(config: BoundaryConfig) -> Self {
        Self { config }
    }

    pub fn config(&self) -> &BoundaryConfig {
        &self.config
    }

    fn find_uio_device(&self, name: &str) -> Result<UioDevice, HpsError> {
        let devices = uio::discover_io_devices(&self.config.sysfs_root)?;
        let idx = uio::find_device_by_name(&devices, name)?;
        Ok(devices[idx].clone())
    }

    fn uio_irq_target(&self, name: &str) -> Result<(UioDevice, String), HpsError> {
        let device = self.find_uio_device(name)?;
        let dev_path = uio::format_device_path(&self.config.dev_root, device.index)?;
        Ok((device, dev_path))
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

    fn hardware(&self) -> GhrdHardware {
        GhrdHardware::new(&self.config.dev_mem_path)
    }
}

impl HardwareBackend for LinuxBackend {
    fn name(&self) -> &'static str {
        "linux"
    }

    fn clock(&self) -> Arc<dyn WaitClock> {
        RealWaitClock::shared()
    }

    fn page_size(&self) -> u64 {
        uio::page_size()
    }

    fn uio_dev_path(&self, index: usize) -> Result<String, HpsError> {
        Ok(uio::format_device_path(&self.config.dev_root, index)?)
    }

    fn uio_devices(&self) -> Result<Vec<UioDevice>, HpsError> {
        Ok(uio::discover_io_devices(&self.config.sysfs_root)?)
    }

    fn open_irq(&self, device: &str) -> Result<Box<dyn IrqWaiter>, HpsError> {
        let found = self.find_uio_device(device)?;
        let irq = uio::open_irq_in(&self.config.dev_root, &found)?;
        Ok(Box::new(irq))
    }

    fn open_async_irq(&self, device: &str) -> Result<Box<dyn AsyncIrqWaiter>, HpsError> {
        Ok(Box::new(LinuxAsyncIrqWaiter::open(&self.config, device)?))
    }

    fn uio_irq_info(&self, device: &str) -> Result<UioIrqInfo, HpsError> {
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

    fn uio_irq_enable(&self, device: &str) -> Result<UioIrqControlResult, HpsError> {
        self.uio_irq_control(device, true)
    }

    fn uio_irq_disable(&self, device: &str) -> Result<UioIrqControlResult, HpsError> {
        self.uio_irq_control(device, false)
    }

    fn uio_irq_wait(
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
        tracing::debug!(
            device = %found.name,
            path = %dev_path,
            ?timeout,
            rearm_before_wait,
            "UIO irq wait"
        );
        let count = irq.wait_irq(timeout)?;
        Ok(UioIrqWaitResult {
            device_name: found.name,
            index: found.index,
            dev_path,
            count,
            rearmed: rearm_before_wait,
        })
    }

    fn open_bram(&self, selector: &BramSelector) -> Result<Bram, HpsError> {
        Bram::open(&self.config, &selector.device, selector.map_index).map_err(HpsError::Uio)
    }

    fn open_ddr(&self, selector: &DdrSelector) -> Result<Ddr, HpsError> {
        Ddr::open(&self.config, selector).map_err(HpsError::Ddr)
    }

    fn open_cache_ctrl(&self, device: &str) -> Result<CacheCtrl, HpsError> {
        CacheCtrl::open(&self.config, device).map_err(HpsError::CacheCtrl)
    }

    fn open_mailbox(&self, device: &str) -> Result<Mailbox, HpsError> {
        Mailbox::open(&self.config, device).map_err(HpsError::Mailbox)
    }

    fn bringup_bus(&self) -> Result<Box<dyn BringupBus>, HpsError> {
        Ok(Box::new(self.hardware()))
    }

    fn ghrd_status(&self) -> Result<GhrdStatusOutcome, HpsError> {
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

    fn ghrd_sysid(&self) -> Result<SysIdOutcome, HpsError> {
        let info = self.hardware().sysid()?;
        Ok(SysIdOutcome {
            matches: info.id == GHRD_SYSID,
            expected_sysid: GHRD_SYSID,
            info,
        })
    }

    fn enable_bridge(&self) -> Result<BridgeEnableOutcome, HpsError> {
        Ok(self.hardware().enable_bridge()?)
    }

    fn led_get(&self) -> Result<u8, HpsError> {
        Ok(self.hardware().led_get()?)
    }

    fn led_set(&self, value: u8) -> Result<LedReadback, HpsError> {
        Ok(self.hardware().led_set(value)?)
    }

    fn fpga_managers(&self) -> Result<Vec<FpgaManagerInfo>, HpsError> {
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

    fn overlay_endpoint_available(&self) -> Result<bool, HpsError> {
        Ok(fpga_manager::overlay_endpoint_available(
            &self.config.sysfs_root,
        )?)
    }
}
