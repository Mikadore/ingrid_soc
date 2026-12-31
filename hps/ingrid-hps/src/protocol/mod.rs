//! Composable protocols layered over reusable hardware primitives.
//! The mailbox implementation is isolated so its design can be revisited
//! without touching the public boundary facade or CLI.

pub mod boot;
pub mod bram;
pub mod cache_ctrl;
pub mod ddr;
pub mod ipc;
pub mod m2s;
pub mod mailbox;

pub use boot::{
    check_staging_ownership, execute as boot_execute,
    execute_opensbi_with_guard as boot_execute_opensbi_with_guard,
    execute_with_mode as boot_execute_with_mode,
    send_request_without_staging as boot_send_request_without_staging, stage_opensbi_segments,
    validate_boot_range, validate_ddr_segments, BootMode, BootOptions, DdrSegment,
    BOOT_FLAG_OPENSBI, OPENSBI_DEFAULT_DTB_ADDR, OPENSBI_DEFAULT_FW_ADDR,
    OPENSBI_DEFAULT_KERNEL_ADDR,
};
pub use bram::{Bram, Handoff, ResultArea};
pub use cache_ctrl::{
    CacheCaps, CacheCtrl, CacheErrorMask, CacheMaintOutcome, CacheStatus, CacheWindowInfo,
};
pub use ddr::{Ddr, DdrAccessMode, DdrSelector, DdrTransport};
pub use ipc::{
    HostCallDone, IpcCounters, IpcHeader, IpcMessage, IpcStatus, IpcTransport, KernelIpcVersion,
    KernelStats, MessageKind, UsbTxDoneEvent, OP_EVT_USB_TX_DONE,
};
pub use m2s::{
    fnv1a_64, m2s_event_name, validate_usb_tx_bounds, M2sEventQueue, M2sHeader, M2sSlot,
    FNV1A_64_OFFSET, FNV1A_64_PRIME,
};
pub use mailbox::{
    boot_reason_name, handoff_state_name, Caps, CoreResult, CoreStatus, HpsNotifyEvent,
    HpsNotifyStatus, IrqStatus, Mailbox, Staging, WaitMode, WaitStrategyUsed,
};
