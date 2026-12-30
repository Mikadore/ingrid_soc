//! Interrupt event-source abstraction and typed UIO IRQ results.
//!
//! [`IrqWaiter`] is the composition point for protocol layers: IRQ-driven
//! mailbox waits accept any `IrqWaiter` (a real `/dev/uioN` handle from
//! [`crate::IngridHps::open_uio_irq`], or a test stand-in from
//! [`crate::UioIrq::from_file`]) without coupling to device paths.
//!
//! Hardware status: `ingrid-mbox` is wired to Cyclone V `hps_0.f2h_irq0[3]`
//! (GIC SPI 43 / GIC ID 75, active-high level) in `soc_system.qsys` and the
//! incremental DT patch (`image/kernel-de10-nano-uio-mbox-irq.patch`), while
//! `ghrd-bram` remains `UIO_IRQ_NONE`. Older DTBs or IRQ-less nodes report
//! [`crate::error::UioError::IrqNotAvailable`], and `WaitMode::Auto` falls
//! back cleanly to polling. Live DE10-Nano hardware IRQ delivery remains
//! unverified until tested on board.

use std::time::Duration;

use crate::error::UioError;

/// A source of interrupt events with enable/disable control.
pub trait IrqWaiter {
    /// Enables (re-arms) interrupt delivery.
    fn enable_irq(&self) -> Result<(), UioError>;
    /// Disables (masks) interrupt delivery.
    fn disable_irq(&self) -> Result<(), UioError>;
    /// Waits for the next event; returns the cumulative event count.
    /// `None` waits indefinitely; `Some(Duration::ZERO)` does not block.
    fn wait_irq(&self, timeout: Option<Duration>) -> Result<u32, UioError>;
}

impl IrqWaiter for Box<dyn IrqWaiter> {
    fn enable_irq(&self) -> Result<(), UioError> {
        (**self).enable_irq()
    }

    fn disable_irq(&self) -> Result<(), UioError> {
        (**self).disable_irq()
    }

    fn wait_irq(&self, timeout: Option<Duration>) -> Result<u32, UioError> {
        (**self).wait_irq(timeout)
    }
}

/// Result of a UIO interrupt wait through the facade.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UioIrqWaitResult {
    pub device_name: String,
    pub index: usize,
    pub dev_path: String,
    /// Cumulative interrupt count reported by the kernel.
    pub count: u32,
    /// Whether the interrupt was re-armed (`1u32` written) before waiting.
    pub rearmed: bool,
}

/// Result of a UIO interrupt enable/disable through the facade.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UioIrqControlResult {
    pub device_name: String,
    pub index: usize,
    pub dev_path: String,
    pub enabled: bool,
}

/// Optional sysfs interrupt metadata for a discovered UIO device.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UioIrqInfo {
    pub device_name: String,
    pub index: usize,
    pub dev_path: String,
    /// `/sys/class/uio/uioN/event` count, if the attribute exists.
    pub event_count: Option<u32>,
    /// Device-tree `interrupts` hint; `None` when not visible in sysfs.
    pub irq_declared: Option<bool>,
}
