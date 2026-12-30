//! Shared BRAM staging/handoff/result protocol (docs/19 §3, §6.5, §9).
//! Mailbox coupling is intentionally absent: this module owns only BRAM
//! image staging, readback verification, handoff records and result evidence.

use std::sync::Arc;
use std::time::Duration;

use crate::backend::{RealWaitClock, WaitClock};
use crate::config::BoundaryConfig;
use crate::error::{AccessError, BramError, HandoffWaitError, UioError};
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
pub const PAYLOAD_VERIFY_INTERVAL_MS: u64 = 1;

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
            platform::RAM_SIZE,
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


    /// Validates that [base, base + len) lies inside the payload region without
    /// wrapping, before any device access. Matches bootloader accept rule for
    /// a non-empty image (docs/19 §6.3).
    pub fn validate_payload_range(base: u64, len: u64) -> Result<(), BramError> {
        if len == 0 {
            return Err(BramError::ImageEmpty);
        }
        if base < platform::PAYLOAD_BASE {
            return Err(BramError::ImageOutOfPayloadRegion);
        }
        if base > platform::PAYLOAD_END {
            return Err(BramError::ImageOutOfPayloadRegion);
        }
        let available = platform::PAYLOAD_END - base;
        if len > available {
            return Err(BramError::ImageOutOfPayloadRegion);
        }
        Ok(())
    }

    fn ram_offset(address: u64) -> Result<usize, AccessError> {
        if address < platform::RAM_BASE || address > platform::RAM_END {
            return Err(AccessError::AccessOutOfBounds);
        }
        usize::try_from(address - platform::RAM_BASE)
            .map_err(|_| AccessError::AccessOutOfBounds)
    }

    fn add_offset(base: usize, delta: u64) -> Result<usize, AccessError> {
        let delta_usize =
            usize::try_from(delta).map_err(|_| AccessError::AccessOutOfBounds)?;
        base.checked_add(delta_usize)
            .ok_or(AccessError::AccessOutOfBounds)
    }

    /// Writes payload bytes at `base` and verifies the readback through the same
    /// mapping. On mismatch returns `ImageVerifyMismatch(offset)` for the first
    /// differing byte inside the image.
    pub fn load_image(&self, bytes: &[u8], base: u64) -> Result<(), BramError> {
        Self::validate_payload_range(base, bytes.len() as u64)?;
        let offset = Self::ram_offset(base)?;
        write_image_bytes(&self.mmio, offset, bytes)?;
        verify_image_bytes(&self.mmio, offset, bytes)
    }

    /// Verifies an already staged image without writing.
    pub fn verify_image(&self, bytes: &[u8], base: u64) -> Result<(), BramError> {
        Self::validate_payload_range(base, bytes.len() as u64)?;
        let offset = Self::ram_offset(base)?;
        verify_image_bytes(&self.mmio, offset, bytes)
    }

    /// Reads `buf.len()` bytes at payload-relative offset, bounded by payload
    /// region.
    pub fn read_payload(&self, offset: u64, buf: &mut [u8]) -> Result<(), AccessError> {
        let len = buf.len() as u64;
        if offset > platform::PAYLOAD_SIZE || len > platform::PAYLOAD_SIZE - offset {
            return Err(AccessError::AccessOutOfBounds);
        }
        let start = Self::ram_offset(platform::PAYLOAD_BASE + offset)?;
        for i in 0..buf.len() {
            buf[i] = self.mmio.read8(
                start.checked_add(i).ok_or(AccessError::AccessOutOfBounds)?,
            )?;
        }
        Ok(())
    }

    /// Reads a little-endian 64-bit value at payload-relative offset (4-byte
    /// aligned) as two ordered 32-bit accesses.
    pub fn peek64(&self, offset: u64) -> Result<u64, AccessError> {
        if offset > platform::PAYLOAD_SIZE
            || 8 > platform::PAYLOAD_SIZE - offset
        {
            return Err(AccessError::AccessOutOfBounds);
        }
        if offset % 4 != 0 {
            return Err(AccessError::AccessMisaligned);
        }
        Ok(self.mmio.read64(
            Self::ram_offset(platform::PAYLOAD_BASE + offset)?,
        )?)
    }

    /// Reads the bootloader-to-HPS HANDOFF record. It is coherent only after a
    /// magic+seq match; prefer `wait_handoff`.
    pub fn handoff(&self) -> Result<Handoff, AccessError> {
        let base = Self::ram_offset(platform::HANDOFF_BASE)?;
        Ok(Handoff {
            magic: self.mmio.read64(Self::add_offset(base, platform::HANDOFF_MAGIC_OFFSET)?)?,
            seq: self.mmio.read64(Self::add_offset(base, platform::HANDOFF_SEQ_OFFSET)?)?,
            state: self.mmio.read64(Self::add_offset(base, platform::HANDOFF_STATE_OFFSET)?)?,
            reason: self.mmio.read64(Self::add_offset(base, platform::HANDOFF_REASON_OFFSET)?)?,
            entry_pc: self.mmio.read64(
                Self::add_offset(base, platform::HANDOFF_ENTRY_PC_OFFSET)?,
            )?,
            img_base: self.mmio.read64(
                Self::add_offset(base, platform::HANDOFF_IMG_BASE_OFFSET)?,
            )?,
            img_len: self.mmio.read64(
                Self::add_offset(base, platform::HANDOFF_IMG_LEN_OFFSET)?,
            )?,
            mailbox_base: self.mmio.read64(
                Self::add_offset(base, platform::HANDOFF_MAILBOX_BASE_OFFSET)?,
            )?,
        })
    }

    /// Polls the handoff record with a real deadline until magic and seq match.
    /// At least one poll is always performed.
    pub fn wait_handoff(
        &self,
        seq: u64,
        timeout_ms: u64,
    ) -> Result<Handoff, HandoffWaitError> {
        let start_ns = self.clock.now_ns();
        let budget_ns = self.clock.scale_timeout_ns(Duration::from_millis(timeout_ms));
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
                .sleep_poll(Duration::from_millis(PAYLOAD_VERIFY_INTERVAL_MS));
        }
    }

    /// Reads the example RESULT area convention. A magic mismatch means the
    /// payload has not published evidence there.
    pub fn result_area(&self) -> Result<ResultArea, AccessError> {
        let base = Self::ram_offset(platform::RESULT_BASE)?;
        Ok(ResultArea {
            magic: self.mmio.read64(
                Self::add_offset(base, platform::RESULT_MAGIC_OFFSET)?,
            )?,
            counter: self.mmio.read64(
                Self::add_offset(base, platform::RESULT_COUNTER_OFFSET)?,
            )?,
        })
    }
}

fn write_image_bytes(mmio: &Mmio, offset: usize, bytes: &[u8]) -> Result<(), AccessError> {
    let mut i = 0usize;
    if mmio.validate_range(offset, bytes.len(), 4).is_ok() {
        while i + 4 <= bytes.len() {
            let word = u32::from_le_bytes([
                bytes[i],
                bytes[i + 1],
                bytes[i + 2],
                bytes[i + 3],
            ]);
            mmio.write32(offset + i, word)?;
            i += 4;
        }
    }
    // Tail bytes, or the whole image when it cannot be word-addressed. Byte
    // enables keep every access inside the staged range.
    while i < bytes.len() {
        mmio.write8(offset + i, bytes[i])?;
        i += 1;
    }
    Ok(())
}

fn verify_image_bytes(
    mmio: &Mmio,
    offset: usize,
    bytes: &[u8],
) -> Result<(), BramError> {
    let mut i = 0usize;
    if mmio.validate_range(offset, bytes.len(), 4).is_ok() {
        while i + 4 <= bytes.len() {
            let expected = u32::from_le_bytes([
                bytes[i],
                bytes[i + 1],
                bytes[i + 2],
                bytes[i + 3],
            ]);
            let actual = mmio.read32(offset + i)?;
            if actual != expected {
                // Locate the first differing byte for a precise diagnostic.
                for j in 0..4 {
                    let read_back = mmio.read8(offset + i + j)?;
                    if read_back != bytes[i + j] {
                        return Err(BramError::ImageVerifyMismatch((i + j) as u64));
                    }
                }
                return Err(BramError::ImageVerifyMismatch(i as u64));
            }
            i += 4;
        }
    }
    while i < bytes.len() {
        let read_back = mmio.read8(offset + i)?;
        if read_back != bytes[i] {
            return Err(BramError::ImageVerifyMismatch(i as u64));
        }
        i += 1;
    }
    Ok(())
}
