//! Shared 32 KiB BRAM protocol (handoff record, RESULT evidence, and IPC v2
//! window). Payload image staging now lives in [`crate::protocol::ddr::Ddr`]
//! (`0x8000_0000..0x83FF_FFFF`); BRAM remains uncached on-chip memory for the
//! bootloader (`0x0000..0x3FFF`), handoff (`0x4000`), result (`0x4040`), and
//! Tokio async IPC v2 (`0x5000..0x7FFF`).

use std::sync::Arc;
use std::time::Duration;

use crate::backend::{RealWaitClock, WaitClock};
use crate::config::BoundaryConfig;
use crate::error::{AccessError, HandoffWaitError, UioError};
use crate::ghrd::{GHRD_BRAM_ADDR, GHRD_BRAM_SIZE, GHRD_BRAM_UIO_NAME};
use crate::linux::uio::{self, MappedMap};
use crate::mapping::{find_map_by_index, plan_map, MapPlan};
use crate::mmio::Mmio;
use crate::platform;
use crate::protocol::mailbox::{
    boot_reason_name, handoff_state_name, HANDOFF_STATE_ACCEPTED, HANDOFF_STATE_REJECTED,
};

pub const DEVICE_NAME: &str = GHRD_BRAM_UIO_NAME;
pub const MAP_INDEX: usize = 0;
pub const HANDOFF_POLL_INTERVAL_MS: u64 = 1;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Handoff {
    pub magic: u64,
    pub seq: u64,
    pub state: u64,
    pub reason: u64,
    pub entry_pc: u64,
    pub img_base: u64,
    pub img_len: u64,
    pub mailbox_base: u64,
}

impl Handoff {
    pub fn is_accepted(&self) -> bool {
        self.state == HANDOFF_STATE_ACCEPTED
    }

    pub fn is_rejected(&self) -> bool {
        self.state == HANDOFF_STATE_REJECTED
    }

    pub fn state_name(&self) -> &'static str {
        handoff_state_name(self.state)
    }

    pub fn reason_name(&self) -> &'static str {
        boot_reason_name(self.reason)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ResultArea {
    pub magic: u64,
    pub counter: u64,
}

#[derive(Debug)]
pub struct Bram {
    _mapped: Option<MappedMap>,
    pub mmio: Mmio,
    pub index: usize,
    pub plan: Option<MapPlan>,
    pub device_name: String,
    pub map_name: String,
    clock: Arc<dyn WaitClock>,
}

impl Bram {
    pub fn open(
        config: &BoundaryConfig,
        device_name: &str,
        map_index: usize,
    ) -> Result<Self, UioError> {
        let devices = uio::discover_io_devices(&config.sysfs_root)?;
        let idx = uio::find_device_by_name(&devices, device_name)?;
        let device = &devices[idx];
        let map = find_map_by_index(device, map_index)?;
        let map_name = map.name.clone();
        let page_size = uio::page_size();
        let plan = plan_map(map, page_size)?;
        let expected_window = GHRD_BRAM_ADDR;
        let expected_size = GHRD_BRAM_SIZE;
        if plan.physical_start != expected_window || plan.mappable_length != expected_size {
            return Err(UioError::GhrdBramRangeMismatch);
        }
        let mapped = uio::open_map_in(
            &config.dev_root,
            device,
            map_index,
            page_size,
            platform::BRAM_SIZE,
        )?;
        let mmio = mapped.mmio();
        Ok(Self {
            _mapped: Some(mapped),
            mmio,
            index: device.index,
            plan: Some(plan),
            device_name: device_name.to_string(),
            map_name,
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
            map_name: String::new(),
            clock,
        }
    }

    pub(crate) fn from_backend_parts(
        mmio: Mmio,
        index: usize,
        plan: Option<MapPlan>,
        device_name: String,
        map_name: String,
        clock: Arc<dyn WaitClock>,
    ) -> Self {
        Self {
            _mapped: None,
            mmio,
            index,
            plan,
            device_name,
            map_name,
            clock,
        }
    }

    fn bram_offset(address: u64) -> Result<usize, AccessError> {
        if address < platform::BRAM_BASE || address > platform::BRAM_END {
            return Err(AccessError::AccessOutOfBounds);
        }
        usize::try_from(address - platform::BRAM_BASE)
            .map_err(|_| AccessError::AccessOutOfBounds)
    }

    fn add_offset(base: usize, delta: u64) -> Result<usize, AccessError> {
        let delta_usize =
            usize::try_from(delta).map_err(|_| AccessError::AccessOutOfBounds)?;
        base.checked_add(delta_usize)
            .ok_or(AccessError::AccessOutOfBounds)
    }

    /// Reads the bootloader-to-HPS HANDOFF record in BRAM (`0x4000`). It is
    /// coherent only after a magic+seq match; prefer [`Self::wait_handoff`].
    pub fn handoff(&self) -> Result<Handoff, AccessError> {
        let base = Self::bram_offset(platform::HANDOFF_BASE)?;
        Ok(Handoff {
            magic: self
                .mmio
                .read64(Self::add_offset(base, platform::HANDOFF_MAGIC_OFFSET)?)?,
            seq: self
                .mmio
                .read64(Self::add_offset(base, platform::HANDOFF_SEQ_OFFSET)?)?,
            state: self
                .mmio
                .read64(Self::add_offset(base, platform::HANDOFF_STATE_OFFSET)?)?,
            reason: self
                .mmio
                .read64(Self::add_offset(base, platform::HANDOFF_REASON_OFFSET)?)?,
            entry_pc: self
                .mmio
                .read64(Self::add_offset(base, platform::HANDOFF_ENTRY_PC_OFFSET)?)?,
            img_base: self
                .mmio
                .read64(Self::add_offset(base, platform::HANDOFF_IMG_BASE_OFFSET)?)?,
            img_len: self
                .mmio
                .read64(Self::add_offset(base, platform::HANDOFF_IMG_LEN_OFFSET)?)?,
            mailbox_base: self
                .mmio
                .read64(Self::add_offset(base, platform::HANDOFF_MAILBOX_BASE_OFFSET)?)?,
        })
    }

    /// Polls the BRAM handoff record with a real deadline until magic and seq
    /// match. At least one poll is always performed.
    pub fn wait_handoff(
        &self,
        seq: u64,
        timeout_ms: u64,
    ) -> Result<Handoff, HandoffWaitError> {
        let start_ns = self.clock.now_ns();
        let budget_ns = self
            .clock
            .scale_timeout_ns(Duration::from_millis(timeout_ms));
        let deadline_ns = start_ns.saturating_add(budget_ns);
        loop {
            let record = self.handoff().map_err(HandoffWaitError::Access)?;
            if record.magic == platform::HANDOFF_MAGIC && record.seq == seq {
                return Ok(record);
            }
            if self.clock.now_ns() >= deadline_ns {
                return Err(HandoffWaitError::Timeout);
            }
            self.clock
                .sleep_poll(Duration::from_millis(HANDOFF_POLL_INTERVAL_MS));
        }
    }

    /// Reads the RESULT evidence area in BRAM (`0x4040`). A magic mismatch
    /// means the payload has not published evidence there yet.
    pub fn result_area(&self) -> Result<ResultArea, AccessError> {
        let base = Self::bram_offset(platform::RESULT_BASE)?;
        Ok(ResultArea {
            magic: self
                .mmio
                .read64(Self::add_offset(base, platform::RESULT_MAGIC_OFFSET)?)?,
            counter: self
                .mmio
                .read64(Self::add_offset(base, platform::RESULT_COUNTER_OFFSET)?)?,
        })
    }
}
