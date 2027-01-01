//! Pure-Rust Verilator IPC simulation backend (`std::os::unix::net::UnixStream`).
//!
//! Connects [`crate::IngridHps`] directly to the compiled Verilator fabric
//! harness (`build/sim/verilator-hps/ingrid_fabric_sim`) over a Unix domain
//! socket using the shared binary protocol (`sim/verilator/sim_protocol.hpp`),
//! so the exact same Rust protocol code (`Bram`, `Mailbox`, `BringupControl`,
//! `boot::execute_with_mode`, and `ingrid-hps` CLI) runs against real RTL
//! (Spade RV64IM core + `ingrid_bringup` + `ingrid_mailbox` + `ingrid_uart` +
//! `ingrid_clint` + dual-port shared BRAM) and real linked Zig firmware.
//!
//! Hard DE10-Nano HPS registers (SoCFPGA bridges, L3 remap, SYSID, LED PIO)
//! and Linux `fpga_manager`/configfs are deliberately **not** faked and return
//! [`crate::error::BackendError::HardwareRequired`].

pub mod backend;
pub mod protocol;

pub use backend::{
    SimBackend, SimBringupBus, SimClockConfig, SimControl, SimIrqWaiter, SimMmioBackend,
    SimWaitClock,
};
pub use protocol::{
    RequestHeader, ResponseHeader, SimCallError, SimClient, SimCosimStats, SimDdrConfig,
    SimDdrStats, SimIrqSnapshot, SimOpcode, SimPingInfo, SimSpace, SimStatus, MAX_IPC_PAYLOAD_LEN,
    REQUEST_HEADER_LEN, RESPONSE_HEADER_LEN, SIM_MAGIC, SIM_PROTOCOL_VERSION,
};
