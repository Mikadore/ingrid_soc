//! Cache and DDR3 control block protocol (`ingrid_cache_ctrl`, HPS LW
//! `0xFF20_9000` / UIO `ingrid-cache`, core `0x0002_0300`).
//!
//! Register offsets, masks, shifts, and expected identity/capability constants
//! are sourced exclusively from the generated `platform` module.
//!
//! Honest capability reporting: with `ingrid_cache_l1_v0` (16 KiB direct-mapped
//! write-through unified L1), `CAPS` reports `HAS_CACHE_STORAGE = 1`,
//! `HAS_WRITEBACK = 0`, `SIZE_KIB = 16`, `WAYS = 1`, `UNIFIED_I_D = 1`,
//! `HAS_DRAIN = 1`, `HAS_INVAL_ALL = 1`, `LINE_LOG2 = 5` (32 B),
//! `DDR_WINDOW_LOG2 = 26` (64 MiB).

use std::sync::Arc;
use std::time::Duration;

use crate::backend::{RealWaitClock, WaitClock};
use crate::config::BoundaryConfig;
use crate::error::{AccessError, CacheCtrlError, UioError};
use crate::linux::uio::{self, MappedMap};
use crate::mapping::{find_map_by_index, plan_map, MapPlan};
use crate::mmio::Mmio;
use crate::platform;

pub const DEVICE_NAME: &str = "ingrid-cache";
pub const MAP_INDEX: usize = 0;
pub const DEFAULT_TIMEOUT_MS: u64 = 2000;
pub const POLL_INTERVAL_MS: u64 = 1;

/// Decoded `CACHE_CTRL.CAPS` register (`+0x08`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CacheCaps {
    pub raw: u64,
    pub version: u16,
    pub has_cache_storage: bool,
    pub unified_i_d: bool,
    pub has_drain: bool,
    pub has_inval_all: bool,
    pub has_writeback: bool,
    pub line_log2: u8,
    pub size_kib: u16,
    pub ways: u8,
    pub ddr_window_log2: u8,
}

impl CacheCaps {
    pub fn decode(raw: u64) -> Self {
        Self {
            raw,
            version: ((raw >> platform::CACHE_CTRL_CAPS_VERSION_SHIFT)
                & platform::CACHE_CTRL_CAPS_VERSION_MASK) as u16,
            has_cache_storage: (raw & platform::CACHE_CTRL_CAPS_HAS_CACHE_STORAGE_MASK) != 0,
            unified_i_d: (raw & platform::CACHE_CTRL_CAPS_UNIFIED_I_D_MASK) != 0,
            has_drain: (raw & platform::CACHE_CTRL_CAPS_HAS_DRAIN_MASK) != 0,
            has_inval_all: (raw & platform::CACHE_CTRL_CAPS_HAS_INVAL_ALL_MASK) != 0,
            has_writeback: (raw & platform::CACHE_CTRL_CAPS_HAS_WRITEBACK_MASK) != 0,
            line_log2: ((raw >> platform::CACHE_CTRL_CAPS_LINE_LOG2_SHIFT)
                & platform::CACHE_CTRL_CAPS_LINE_LOG2_MASK) as u8,
            size_kib: ((raw >> platform::CACHE_CTRL_CAPS_SIZE_KIB_SHIFT)
                & platform::CACHE_CTRL_CAPS_SIZE_KIB_MASK) as u16,
            ways: ((raw >> platform::CACHE_CTRL_CAPS_WAYS_SHIFT)
                & platform::CACHE_CTRL_CAPS_WAYS_MASK) as u8,
            ddr_window_log2: ((raw >> platform::CACHE_CTRL_CAPS_DDR_WINDOW_LOG2_SHIFT)
                & platform::CACHE_CTRL_CAPS_DDR_WINDOW_LOG2_MASK) as u8,
        }
    }

    pub fn line_bytes(&self) -> u64 {
        1u64.checked_shl(u32::from(self.line_log2)).unwrap_or(0)
    }

    pub fn ddr_window_bytes(&self) -> u64 {
        1u64.checked_shl(u32::from(self.ddr_window_log2))
            .unwrap_or(0)
    }
}

/// Decoded `CACHE_CTRL.STATUS` register (`+0x18`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CacheStatus {
    pub raw: u64,
    pub busy: bool,
    pub drain_done: bool,
    pub inval_done: bool,
    pub ddr_dirty: bool,
    pub err_overlap: bool,
    pub err_timeout: bool,
    pub err_protocol: bool,
    pub err_unmapped: bool,
    pub dirty_bank_mask: u8,
    pub maint_epoch: u32,
}

impl CacheStatus {
    pub fn decode(raw: u64) -> Self {
        Self {
            raw,
            busy: (raw & platform::CACHE_CTRL_STATUS_BUSY_MASK) != 0,
            drain_done: (raw & platform::CACHE_CTRL_STATUS_DRAIN_DONE_MASK) != 0,
            inval_done: (raw & platform::CACHE_CTRL_STATUS_INVAL_DONE_MASK) != 0,
            ddr_dirty: (raw & platform::CACHE_CTRL_STATUS_DDR_DIRTY_MASK) != 0,
            err_overlap: (raw & platform::CACHE_CTRL_STATUS_ERR_OVERLAP_MASK) != 0,
            err_timeout: (raw & platform::CACHE_CTRL_STATUS_ERR_TIMEOUT_MASK) != 0,
            err_protocol: (raw & platform::CACHE_CTRL_STATUS_ERR_PROTOCOL_MASK) != 0,
            err_unmapped: (raw & platform::CACHE_CTRL_STATUS_ERR_UNMAPPED_MASK) != 0,
            dirty_bank_mask: ((raw >> platform::CACHE_CTRL_STATUS_DIRTY_BANK_MASK_SHIFT)
                & platform::CACHE_CTRL_STATUS_DIRTY_BANK_MASK_MASK)
                as u8,
            maint_epoch: ((raw >> platform::CACHE_CTRL_STATUS_MAINT_EPOCH_SHIFT)
                & platform::CACHE_CTRL_STATUS_MAINT_EPOCH_MASK) as u32,
        }
    }

    pub fn has_errors(&self) -> bool {
        self.err_overlap || self.err_timeout || self.err_protocol || self.err_unmapped
    }
}

/// Hardware-reported DDR window constants (`+0x28`, `+0x30`, `+0x38`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CacheWindowInfo {
    pub ddr_core_base: u64,
    pub ddr_span: u64,
    pub ddr_hps_phys_base: u64,
}

/// Sticky error bit mask for `CACHE_CTRL.ERR_CLEAR` (W1C, bits `[7:4]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct CacheErrorMask {
    pub overlap: bool,
    pub timeout: bool,
    pub protocol: bool,
    pub unmapped: bool,
}

impl CacheErrorMask {
    pub const fn all() -> Self {
        Self {
            overlap: true,
            timeout: true,
            protocol: true,
            unmapped: true,
        }
    }

    pub const fn is_empty(self) -> bool {
        !(self.overlap || self.timeout || self.protocol || self.unmapped)
    }

    pub const fn to_raw(self) -> u32 {
        let mut raw = 0u32;
        if self.overlap {
            raw |= platform::CACHE_CTRL_ERR_CLEAR_ERR_OVERLAP_MASK as u32;
        }
        if self.timeout {
            raw |= platform::CACHE_CTRL_ERR_CLEAR_ERR_TIMEOUT_MASK as u32;
        }
        if self.protocol {
            raw |= platform::CACHE_CTRL_ERR_CLEAR_ERR_PROTOCOL_MASK as u32;
        }
        if self.unmapped {
            raw |= platform::CACHE_CTRL_ERR_CLEAR_ERR_UNMAPPED_MASK as u32;
        }
        raw
    }
}

/// Completed cache/DDR maintenance outcome.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CacheMaintOutcome {
    pub epoch_before: u32,
    pub epoch_after: u32,
    pub status: CacheStatus,
}

#[derive(Debug)]
pub struct CacheCtrl {
    _mapped: Option<MappedMap>,
    pub mmio: Mmio,
    pub index: usize,
    pub plan: Option<MapPlan>,
    pub device_name: String,
    clock: Arc<dyn WaitClock>,
}

impl CacheCtrl {
    /// Opens `ingrid-cache` by sysfs name, map 0, verifying the HPS physical
    /// window (`0xFF20_9000`) and mapping `CACHE_CTRL_CORE_SPAN` bytes.
    pub fn open(config: &BoundaryConfig, device_name: &str) -> Result<Self, CacheCtrlError> {
        let devices = uio::discover_io_devices(&config.sysfs_root)?;
        let idx = uio::find_device_by_name(&devices, device_name)?;
        let device = &devices[idx];
        let map = find_map_by_index(device, MAP_INDEX)?;
        let page_size = uio::page_size();
        let plan = plan_map(map, page_size)?;
        if plan.physical_start != platform::CACHE_CTRL_HPS_PHYS_BASE {
            return Err(CacheCtrlError::Uio(UioError::CacheCtrlRangeMismatch));
        }
        let mapped = uio::open_map_in(
            &config.dev_root,
            device,
            MAP_INDEX,
            page_size,
            platform::CACHE_CTRL_CORE_SPAN,
        )?;
        let mmio = mapped.mmio();
        Ok(Self {
            _mapped: Some(mapped),
            mmio,
            index: device.index,
            plan: Some(plan),
            device_name: device_name.to_string(),
            clock: RealWaitClock::shared(),
        })
    }

    pub fn from_mmio(mmio: Mmio) -> Self {
        Self::from_mmio_with_clock(mmio, RealWaitClock::shared())
    }

    pub fn from_mmio_with_clock(mmio: Mmio, clock: Arc<dyn WaitClock>) -> Self {
        Self {
            _mapped: None,
            mmio,
            index: 0,
            plan: None,
            device_name: DEVICE_NAME.to_string(),
            clock,
        }
    }

    pub(crate) fn from_backend_parts(
        mmio: Mmio,
        index: usize,
        plan: Option<MapPlan>,
        device_name: String,
        clock: Arc<dyn WaitClock>,
    ) -> Self {
        Self {
            _mapped: None,
            mmio,
            index,
            plan,
            device_name,
            clock,
        }
    }

    pub fn read_id_raw(&self) -> Result<u64, AccessError> {
        self.mmio.read64(platform::CACHE_CTRL_ID as usize)
    }

    pub fn read_caps_raw(&self) -> Result<u64, AccessError> {
        self.mmio.read64(platform::CACHE_CTRL_CAPS as usize)
    }

    /// Reads `ID` and rejects anything that is not `"INGRCACH"`.
    pub fn id(&self) -> Result<u64, CacheCtrlError> {
        let raw = self.read_id_raw()?;
        if raw != platform::CACHE_CTRL_ID_VALUE {
            return Err(CacheCtrlError::NotIngridCacheCtrl);
        }
        Ok(raw)
    }

    /// Verifies `ID` and `CAPS.VERSION`, returning decoded capabilities.
    pub fn caps(&self) -> Result<CacheCaps, CacheCtrlError> {
        self.id()?;
        let caps = CacheCaps::decode(self.read_caps_raw()?);
        if caps.version != platform::CACHE_CTRL_VERSION {
            return Err(CacheCtrlError::NotIngridCacheCtrl);
        }
        Ok(caps)
    }

    /// Reads `STATUS` (`+0x18`), double-checking across the two 32-bit LW
    /// halves to guard against torn reads if the CDC shadow updates mid-read.
    pub fn status(&self) -> Result<CacheStatus, AccessError> {
        let mut raw = self.mmio.read64(platform::CACHE_CTRL_STATUS as usize)?;
        for _ in 0..4 {
            let confirm = self.mmio.read64(platform::CACHE_CTRL_STATUS as usize)?;
            if confirm == raw {
                return Ok(CacheStatus::decode(confirm));
            }
            raw = confirm;
        }
        Ok(CacheStatus::decode(raw))
    }

    /// Reads the hardware-published DDR core base, span, and HPS physical base.
    pub fn ddr_window(&self) -> Result<CacheWindowInfo, AccessError> {
        Ok(CacheWindowInfo {
            ddr_core_base: self
                .mmio
                .read64(platform::CACHE_CTRL_DDR_CORE_BASE as usize)?,
            ddr_span: self.mmio.read64(platform::CACHE_CTRL_DDR_SPAN as usize)?,
            ddr_hps_phys_base: self
                .mmio
                .read64(platform::CACHE_CTRL_DDR_HPS_PHYS_BASE as usize)?,
        })
    }

    /// Writes `ERR_CLEAR` (W1C) and polls until the cleared bits drop (or the
    /// bounded CDC settle deadline expires), returning the observed status.
    pub fn clear_errors(
        &self,
        mask: CacheErrorMask,
        timeout_ms: u64,
    ) -> Result<CacheStatus, CacheCtrlError> {
        self.id()?;
        let raw_mask = mask.to_raw();
        if raw_mask == 0 {
            return Ok(self.status()?);
        }
        self.mmio
            .write32(platform::CACHE_CTRL_ERR_CLEAR as usize, raw_mask)?;
        let start_ns = self.clock.now_ns();
        let budget_ns = self
            .clock
            .scale_timeout_ns(Duration::from_millis(timeout_ms));
        let deadline_ns = start_ns.saturating_add(budget_ns);
        loop {
            let st = self.status()?;
            if (st.raw & u64::from(raw_mask)) == 0 || self.clock.now_ns() >= deadline_ns {
                return Ok(st);
            }
            self.clock
                .sleep_poll(Duration::from_millis(POLL_INTERVAL_MS));
        }
    }

    /// Issues `CMD.DRAIN` (or `CMD.DRAIN | CMD.DRAIN_FORCE` when `force=true`)
    /// and polls until completion.
    pub fn drain(
        &self,
        force: bool,
        timeout_ms: u64,
    ) -> Result<CacheMaintOutcome, CacheCtrlError> {
        let caps = self.caps()?;
        if !caps.has_drain {
            return Err(CacheCtrlError::UnsupportedCommand("DRAIN"));
        }
        let mut cmd = platform::CACHE_CTRL_CMD_DRAIN_MASK as u32;
        if force {
            cmd |= platform::CACHE_CTRL_CMD_DRAIN_FORCE_MASK as u32;
        }
        self.issue_and_wait(cmd, true, false, timeout_ms)
    }

    /// Issues `CMD.INVAL_ALL` and polls until completion.
    pub fn invalidate_all(&self, timeout_ms: u64) -> Result<CacheMaintOutcome, CacheCtrlError> {
        let caps = self.caps()?;
        if !caps.has_inval_all {
            return Err(CacheCtrlError::UnsupportedCommand("INVAL_ALL"));
        }
        let cmd = platform::CACHE_CTRL_CMD_INVAL_ALL_MASK as u32;
        self.issue_and_wait(cmd, false, true, timeout_ms)
    }

    /// Issues `CMD.DRAIN` (+ optional `DRAIN_FORCE`) together with `CMD.INVAL_ALL`
    /// and polls until both complete.
    pub fn drain_and_invalidate(
        &self,
        force: bool,
        timeout_ms: u64,
    ) -> Result<CacheMaintOutcome, CacheCtrlError> {
        let caps = self.caps()?;
        if !caps.has_drain {
            return Err(CacheCtrlError::UnsupportedCommand("DRAIN"));
        }
        if !caps.has_inval_all {
            return Err(CacheCtrlError::UnsupportedCommand("INVAL_ALL"));
        }
        let mut cmd = (platform::CACHE_CTRL_CMD_DRAIN_MASK
            | platform::CACHE_CTRL_CMD_INVAL_ALL_MASK) as u32;
        if force {
            cmd |= platform::CACHE_CTRL_CMD_DRAIN_FORCE_MASK as u32;
        }
        self.issue_and_wait(cmd, true, true, timeout_ms)
    }

    fn issue_and_wait(
        &self,
        cmd_bits: u32,
        expect_drain: bool,
        expect_inval: bool,
        timeout_ms: u64,
    ) -> Result<CacheMaintOutcome, CacheCtrlError> {
        let before = self.status()?;
        if before.busy {
            return Err(CacheCtrlError::Busy);
        }
        let epoch_before = before.maint_epoch;
        self.mmio
            .write32(platform::CACHE_CTRL_CMD as usize, cmd_bits)?;

        let start_ns = self.clock.now_ns();
        let budget_ns = self
            .clock
            .scale_timeout_ns(Duration::from_millis(timeout_ms));
        let deadline_ns = start_ns.saturating_add(budget_ns);
        loop {
            let st = self.status()?;
            if !before.err_timeout && st.err_timeout {
                return Err(CacheCtrlError::HardwareTimeout);
            }
            if !before.err_overlap && st.err_overlap {
                return Err(CacheCtrlError::Overlap);
            }
            let done_ok = (!expect_drain || st.drain_done) && (!expect_inval || st.inval_done);
            if !st.busy && done_ok && st.maint_epoch != epoch_before {
                return Ok(CacheMaintOutcome {
                    epoch_before,
                    epoch_after: st.maint_epoch,
                    status: st,
                });
            }
            if self.clock.now_ns() >= deadline_ns {
                return Err(CacheCtrlError::PollTimeout {
                    busy: st.busy,
                    maint_epoch: st.maint_epoch,
                });
            }
            self.clock
                .sleep_poll(Duration::from_millis(POLL_INTERVAL_MS));
        }
    }
}
