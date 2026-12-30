//! Reusable Ingrid HPS/FPGA boundary library.
//!
//! One coherent public API spans hardware primitives (`Mmio`, map planning,
//! GHRD bridge/reset primitives) and composable protocols (`Mailbox`, `Bram`,
//! boot sequencing). Linux mechanisms (UIO discovery/mmap, `/dev/mem`,
//! FPGA-manager/overlay detection, bridge controls/resets, UIO interrupt
//! control/wait) stay behind this API.
//! The CLI is a thin first client of the facade and protocol types.

pub mod async_ipc;
pub mod backend;
pub mod config;
pub mod error;
pub mod ghrd;
pub mod hps;
pub mod irq;
mod linux;
pub mod mapping;
pub mod mmio;
#[allow(dead_code)]
pub mod platform {
    include!(concat!(env!("OUT_DIR"), "/ingrid_platform.rs"));
}
pub mod protocol;
pub mod sim;

#[cfg(test)]
mod tests;

pub use async_ipc::{
    spawn_ipc_driver, AsyncIpc, AsyncIpcClient, AsyncIpcOptions, AsyncIrqWaiter, BoxFuture,
    BuiltInHostHandler, HeartbeatEvent, HostRequestHandler, HostResponse, IpcEvent, IpcResponse,
    LinuxAsyncIrqWaiter, SimAsyncIrqWaiter,
};
pub use backend::{HardwareBackend, LinuxBackend, RealWaitClock, WaitClock};
pub use config::{
    BoundaryConfig, DEFAULT_DEV_MEM, DEFAULT_DEV_ROOT, DEFAULT_SYSFS_ROOT, ENV_DEV_MEM,
    ENV_DEV_ROOT, ENV_SIM_SOCKET, ENV_SYSFS_ROOT,
};
pub use error::{AccessError, BackendError, HpsError, IpcError};
pub use ghrd::{
    BridgeEnableOutcome, BridgeStatus, BringupBus, BringupControl, BringupFsmState,
    CoreControlState, CoreRestartOptions, CoreRestartOutcome, DrainStage, GhrdHardware,
    LedReadback, RestartClearOutcome, RestartStatus, SysIdInfo,
};
pub use hps::{
    BootRunOptions, BootRunOutcome, BramFillResult, BramInfo, BramSample, BramSelector,
    BramWriteResult, FpgaManagerInfo, GhrdStatusOutcome, IngridHps, MboxInfo, MboxStatus,
    ResultEvidence, SysIdOutcome, UioPlanInfo,
};
pub use irq::{IrqWaiter, UioIrqControlResult, UioIrqInfo, UioIrqWaitResult};
/// Opaque UIO interrupt handle; its file descriptor never leaves the library.
pub use linux::uio::UioIrq;
pub use mapping::{mmap_file_offset_for_map, plan_map, MapPlan, UioDevice, UioMap};
pub use mmio::{AccessWidth, Mmio, MmioBackend};
pub use protocol::{
    boot_execute, boot_execute_with_mode, boot_reason_name, handoff_state_name, BootOptions, Bram,
    Caps, CoreResult, CoreStatus, Handoff, HostCallDone, HpsNotifyEvent, HpsNotifyStatus, IrqStatus,
    IpcCounters, IpcHeader, IpcMessage, IpcStatus, IpcTransport, KernelIpcVersion, KernelStats,
    Mailbox, MessageKind, ResultArea, WaitMode, WaitStrategyUsed,
};
pub use sim::{
    SimBackend, SimClient, SimClockConfig, SimControl, SimIrqWaiter, SimSpace, SimStatus,
    SimWaitClock,
};
