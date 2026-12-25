//! Internal Linux adapters. They are deliberately private crate modules so the
//! public API can hide UIO, `/dev/mem`, FPGA manager and bridge/reset mechanics.

pub mod dev_mem;
pub mod fpga_manager;
pub mod uio;
