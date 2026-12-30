//! Composable protocols layered over reusable hardware primitives.
//! The mailbox implementation is isolated so its design can be revisited
//! without touching the public boundary facade or CLI.

pub mod boot;
pub mod bram;
pub mod ipc;
pub mod mailbox;

pub use boot::{execute as boot_execute, execute_with_mode as boot_execute_with_mode, BootOptions};
pub use bram::{Bram, Handoff, ResultArea};
pub use ipc::{
    HostCallDone, IpcCounters, IpcHeader, IpcMessage, IpcStatus, IpcTransport, KernelIpcVersion,
    KernelStats, MessageKind,
};
pub use mailbox::{
    boot_reason_name, handoff_state_name, Caps, CoreResult, CoreStatus, HpsNotifyEvent,
    HpsNotifyStatus, IrqStatus, Mailbox, Staging, WaitMode, WaitStrategyUsed,
};
