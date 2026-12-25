//! Reviewed GHRD bridge/reset/status/controls hardware primitives.
//!
//! These constants are GHRD-only bring-up facts recorded in the repository
//! evidence (docs/08, docs/12, docs/15, docs/19, platform/ghrd). They are not
//! the future Ingrid platform map and must not be used as invented QSys/HPS
//! parameters. The Linux `/dev/mem` adapter is private; callers use these
//! primitives through the library API.

use crate::error::GhrdError;
use crate::linux::dev_mem::DevMem;
use crate::mapping::MapPlan;

pub const GHRD_SYSID_ADDR: u64 = 0xff201000;
pub const GHRD_LED_PIO_ADDR: u64 = 0xff203000;
pub const GHRD_LW_BRIDGE_RESET_ADDR: u64 = 0xffd0501c;
pub const GHRD_LW_BRIDGE_RESET_MASK: u32 = 1 << 1;
pub const GHRD_OTHER_BRIDGES_RESET_MASK: u32 = (1 << 0) | (1 << 2);
pub const GHRD_L3_REMAP_ADDR: u64 = 0xff800000;
pub const GHRD_L3_REMAP_ENABLED: u32 = 0x11;
pub const GHRD_SYSID: u32 = 0x494e4752;
pub const GHRD_LED_MASK: u32 = 0x7f;

/// Reviewed GHRD onchip_memory2_0.s1 map behind mm_bridge_0.m0.
pub const GHRD_BRAM_ADDR: u64 = 0xff220000;
pub const GHRD_BRAM_SIZE: u64 = 0x20000;
pub const GHRD_BRAM_END: u64 = GHRD_BRAM_ADDR + GHRD_BRAM_SIZE - 1;
pub const GHRD_BRAM_UIO_NAME: &str = "ghrd-bram";

/// Ingrid bring-up control/status block (`ingrid_bringup`, docs/15 and
/// docs/19). CONTROL bit 0 is the sticky write-one-to-set CORE_RELEASE;
/// STATUS bit 1 is synchronized CORE_RELEASED; STATUS bit 0 HALTED is inactive
/// under the trap core.
pub const CORE_CONTROL_ADDR: u64 = 0xff207000;
pub const CORE_STATUS_ADDR: u64 = 0xff207004;
pub const CORE_RELEASE_BIT: u32 = 0;
pub const CORE_HALTED_BIT: u32 = 0;
pub const CORE_RELEASED_BIT: u32 = 1;

pub fn ghrd_lw_bridge_enabled(reset_register: u32) -> bool {
    reset_register & GHRD_LW_BRIDGE_RESET_MASK == 0
}

pub fn ghrd_lw_bridge_deassert_value(reset_register: u32) -> u32 {
    reset_register & !GHRD_LW_BRIDGE_RESET_MASK
}

pub fn ghrd_other_bridges_are_reset(reset_register: u32) -> bool {
    reset_register & GHRD_OTHER_BRIDGES_RESET_MASK == GHRD_OTHER_BRIDGES_RESET_MASK
}

pub fn core_release_requested(control: u32) -> bool {
    control & (1u32 << CORE_RELEASE_BIT) != 0
}

pub fn core_release_write_value() -> u32 {
    1u32 << CORE_RELEASE_BIT
}

pub fn core_status_halted(status: u32) -> bool {
    status & (1u32 << CORE_HALTED_BIT) != 0
}

pub fn core_status_released(status: u32) -> bool {
    status & (1u32 << CORE_RELEASED_BIT) != 0
}

/// Checks that a UIO map is exactly the reviewed GHRD BRAM window.
pub fn matches_ghrd_bram_plan(plan: &MapPlan) -> bool {
    plan.physical_start == GHRD_BRAM_ADDR
        && plan.mappable_length == GHRD_BRAM_SIZE
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BridgeStatus {
    pub reset_register: u32,
    pub enabled: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SysIdInfo {
    pub id: u32,
    pub timestamp: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BridgeEnableOutcome {
    pub before: u32,
    pub reset_readback: u32,
    pub sysid: SysIdInfo,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CoreControlState {
    pub control: u32,
    pub status: u32,
    pub requested: bool,
    pub halted: bool,
    pub released: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct LedReadback {
    pub raw: u32,
    pub value: u8,
}

pub struct GhrdHardware {
    dev_mem: DevMem,
}

impl GhrdHardware {
    pub fn new(dev_mem_path: impl Into<String>) -> Self {
        Self {
            dev_mem: DevMem::new(dev_mem_path),
        }
    }

    fn read32(&self, address: u64, label: &str) -> Result<u32, GhrdError> {
        let value = self
            .dev_mem
            .read32(address)
            .map_err(|err| GhrdError::IoContext(format!("cannot read {label}: {err}"), err))?;
        Ok(value)
    }

    fn write32(&self, address: u64, value: u32, label: &str) -> Result<(), GhrdError> {
        self.dev_mem
            .write32(address, value)
            .map_err(|err| GhrdError::IoContext(format!("cannot write {label}: {err}"), err))
    }

    /// Reads the bridge reset register and reports whether the lightweight
    /// bridge is enabled.
    pub fn bridge_status(&self) -> Result<BridgeStatus, GhrdError> {
        let reset_register = self.read32(
            GHRD_LW_BRIDGE_RESET_ADDR,
            "the SoCFPGA bridge reset register",
        )?;
        Ok(BridgeStatus {
            reset_register,
            enabled: ghrd_lw_bridge_enabled(reset_register),
        })
    }

    /// Reads the GHRD system ID and timestamp. Refuses when the lightweight
    /// bridge reset still asserts reset.
    pub fn sysid(&self) -> Result<SysIdInfo, GhrdError> {
        let reset_register = self.read32(
            GHRD_LW_BRIDGE_RESET_ADDR,
            "the SoCFPGA bridge reset register",
        )?;
        if !ghrd_lw_bridge_enabled(reset_register) {
            return Err(GhrdError::BridgeDisabled);
        }
        let id = self.read32(GHRD_SYSID_ADDR, "the GHRD system ID")?;
        let timestamp = self.read32(GHRD_SYSID_ADDR + 4, "the GHRD system ID timestamp")?;
        Ok(SysIdInfo { id, timestamp })
    }

    /// Enables the GHRD lightweight bridge with the in-tree SoCFPGA bridge
    /// driver's sequence: refuse if another HPS/FPGA bridge is out of reset,
    /// deassert the lightweight bridge bit, write the write-only L3 remap
    /// value, verify reset readback, then require matching GHRD SYSID.
    pub fn enable_bridge(&self) -> Result<BridgeEnableOutcome, GhrdError> {
        let before = self.read32(
            GHRD_LW_BRIDGE_RESET_ADDR,
            "the SoCFPGA bridge reset register",
        )?;
        if !ghrd_other_bridges_are_reset(before) {
            return Err(GhrdError::OtherBridgesNotReset(before));
        }
        let after = ghrd_lw_bridge_deassert_value(before);
        self.write32(
            GHRD_LW_BRIDGE_RESET_ADDR,
            after,
            "the SoCFPGA bridge reset register",
        )?;
        self.write32(
            GHRD_L3_REMAP_ADDR,
            GHRD_L3_REMAP_ENABLED,
            "the SoCFPGA L3 remap register",
        )?;
        let reset_readback = self.read32(
            GHRD_LW_BRIDGE_RESET_ADDR,
            "the SoCFPGA bridge reset register",
        )?;
        if !ghrd_lw_bridge_enabled(reset_readback) {
            return Err(GhrdError::BridgeStillReset(reset_readback));
        }
        let id = self.read32(GHRD_SYSID_ADDR, "the GHRD system ID")?;
        let timestamp = self.read32(GHRD_SYSID_ADDR + 4, "the GHRD system ID timestamp")?;
        let sysid = SysIdInfo { id, timestamp };
        if sysid.id != GHRD_SYSID {
            return Err(GhrdError::BridgeSysIdMismatch {
                actual: sysid.id,
                expected: GHRD_SYSID,
            });
        }
        Ok(BridgeEnableOutcome {
            before,
            reset_readback,
            sysid,
        })
    }

    fn confirm_ghrd_sysid(&self) -> Result<SysIdInfo, GhrdError> {
        let info = self.sysid()?;
        if info.id != GHRD_SYSID {
            return Err(GhrdError::SysIdMismatch {
                actual: info.id,
                expected: GHRD_SYSID,
            });
        }
        Ok(info)
    }

    pub fn led_get(&self) -> Result<u8, GhrdError> {
        self.confirm_ghrd_sysid()?;
        let raw = self.read32(GHRD_LED_PIO_ADDR, "the GHRD LED PIO")?;
        Ok((raw & GHRD_LED_MASK) as u8)
    }

    pub fn led_set(&self, value: u8) -> Result<LedReadback, GhrdError> {
        if value as u32 > GHRD_LED_MASK {
            return Err(GhrdError::LedValueOutOfRange(value));
        }
        self.confirm_ghrd_sysid()?;
        self.write32(GHRD_LED_PIO_ADDR, value as u32, "the GHRD LED PIO")?;
        let readback = self.read32(GHRD_LED_PIO_ADDR, "the GHRD LED PIO readback")?;
        let masked = readback & GHRD_LED_MASK;
        if masked != value as u32 {
            return Err(GhrdError::LedReadbackMismatch {
                actual: masked,
                expected: value as u32,
            });
        }
        Ok(LedReadback {
            raw: readback,
            value: (masked as u8),
        })
    }

    /// Sets the sticky CORE_RELEASE (write-one-to-set) unless already latched,
    /// then reads CONTROL and STATUS back. Read failures return GhrdError with
    /// context; the caller checks requested/released flags.
    pub fn core_release(&self) -> Result<CoreControlState, GhrdError> {
        let control_before = self.read32(CORE_CONTROL_ADDR, "the bring-up CONTROL register")?;
        if !core_release_requested(control_before) {
            self.write32(
                CORE_CONTROL_ADDR,
                core_release_write_value(),
                "the bring-up CONTROL register",
            )?;
        }
        let control = self.read32(CORE_CONTROL_ADDR, "the bring-up CONTROL register")?;
        let status = self.read32(CORE_STATUS_ADDR, "the bring-up STATUS register")?;
        Ok(CoreControlState {
            control,
            status,
            requested: core_release_requested(control),
            halted: core_status_halted(status),
            released: core_status_released(status),
        })
    }

    /// Reads CONTROL and STATUS and decodes the bits. Read-only.
    pub fn core_status(&self) -> Result<CoreControlState, GhrdError> {
        let control = self.read32(CORE_CONTROL_ADDR, "the bring-up CONTROL register")?;
        let status = self.read32(CORE_STATUS_ADDR, "the bring-up STATUS register")?;
        Ok(CoreControlState {
            control,
            status,
            requested: core_release_requested(control),
            halted: core_status_halted(status),
            released: core_status_released(status),
        })
    }
}
