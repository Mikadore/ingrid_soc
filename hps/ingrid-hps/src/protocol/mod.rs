//! Composable protocols layered over reusable hardware primitives.
//! The mailbox implementation is isolated so its design can be revisited
//! without touching the public boundary facade or CLI.

pub mod boot;
pub mod bram;
pub mod mailbox;

pub use boot::{execute as boot_execute, BootOptions};
pub use bram::{Bram, Handoff, ResultArea};
pub use mailbox::{
    boot_reason_name, handoff_state_name, Caps, CoreResult, CoreStatus, IrqStatus, Mailbox,
    Staging,
};
