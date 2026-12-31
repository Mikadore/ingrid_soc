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
    LinuxAsyncIrqWaiter, PollOnlyAsyncIrqWaiter, SimAsyncIrqWaiter, UsbTxSendReceipt,
};
pub use backend::{HardwareBackend, LinuxBackend, RealWaitClock, WaitClock};
pub use config::{
    BoundaryConfig, DEFAULT_DEV_MEM, DEFAULT_DEV_ROOT, DEFAULT_SYSFS_ROOT, ENV_DEV_MEM,
    ENV_DEV_ROOT, ENV_SIM_SOCKET, ENV_SYSFS_ROOT,
};
pub use error::{
    AccessError, BackendError, CacheCtrlError, DdrError, HpsError, IpcError, StagingGuardReason,
};
pub use ghrd::{
    BridgeEnableOutcome, BridgeStatus, BringupBus, BringupControl, BringupFsmState,
    CoreControlState, CoreRestartOptions, CoreRestartOutcome, DrainStage, GhrdHardware,
    LedReadback, RestartClearOutcome, RestartStatus, SysIdInfo,
};
pub use hps::{
    BootRunOptions, BootRunOutcome, BramFillResult, BramInfo, BramSample, BramSelector,
    BramWriteResult, CacheCtrlInfo, CoreRebootOptions, CoreRebootReport, DdrInfo, DdrSample,
    DdrVerifyResult, DdrWriteResult, FpgaManagerInfo, GhrdStatusOutcome, IngridHps,
    IpcSmokeOutcome, IpcStatusSnapshot, IpcUsbTxOutcome, MboxEventReceipt, MboxInfo, MboxStatus,
    OpenSbiImages, RebootPayloadSource, ResultEvidence, SysIdOutcome, UioPlanInfo,
};
pub use irq::{IrqWaiter, UioIrqControlResult, UioIrqInfo, UioIrqWaitResult};
/// Opaque UIO interrupt handle; its file descriptor never leaves the library.
pub use linux::uio::UioIrq;
pub use mapping::{mmap_file_offset_for_map, plan_map, MapPlan, UioDevice, UioMap};
pub use mmio::{AccessWidth, Mmio, MmioBackend};
pub use protocol::{
    boot_execute, boot_execute_opensbi_with_guard, boot_execute_with_mode,
    boot_send_request_without_staging, boot_reason_name, check_staging_ownership, fnv1a_64,
    handoff_state_name, m2s_event_name, stage_opensbi_segments, validate_boot_range,
    validate_ddr_segments, validate_usb_tx_bounds, BootMode, BootOptions, Bram, CacheCaps,
    CacheCtrl, CacheErrorMask, CacheMaintOutcome, CacheStatus, CacheWindowInfo, Caps, CoreResult,
    CoreStatus, Ddr, DdrAccessMode, DdrSegment, DdrSelector, DdrTransport, Handoff, HostCallDone,
    HpsNotifyEvent, HpsNotifyStatus, IpcCounters, IpcHeader, IpcMessage, IpcStatus, IpcTransport,
    IrqStatus, KernelIpcVersion, KernelStats, M2sEventQueue, M2sHeader, M2sSlot, Mailbox,
    MessageKind, ResultArea, UsbTxDoneEvent, WaitMode, WaitStrategyUsed, BOOT_FLAG_OPENSBI,
    FNV1A_64_OFFSET, FNV1A_64_PRIME, OPENSBI_DEFAULT_DTB_ADDR, OPENSBI_DEFAULT_FW_ADDR,
    OPENSBI_DEFAULT_KERNEL_ADDR, OP_EVT_USB_TX_DONE,
};
pub use sim::{
    SimBackend, SimClient, SimClockConfig, SimControl, SimDdrConfig, SimDdrStats, SimIrqWaiter,
    SimSpace, SimStatus, SimWaitClock,
};
