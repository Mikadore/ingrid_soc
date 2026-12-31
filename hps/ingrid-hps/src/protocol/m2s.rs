//! Resident M-mode monitor -> S-mode kernel event queue (`m2s_events`) and
//! uncached BRAM `USB_TX_BUF` helpers (`0x4800..0x4FFF`).
//!
//! Strict SPSC ownership contract:
//! - `m2s_events` slots (`0x4880..0x4C7F`, 16 x 64 B) are produced ONLY by the
//!   resident M-mode BRAM monitor and consumed ONLY by the S-mode Zig kernel.
//! - HPS inspects the 128-byte header (`0x4800..0x487F`) and slots read-only
//!   for diagnostics/verification, and stages raw payload bytes into the
//!   896-byte uncached `USB_TX_BUF` (`0x4C80..0x4FFF`) before ringing a typed
//!   `MBOX_CMD_EVENT(M2S_EVENT_USB_TX_DATA)` doorbell.
//! - All offsets and limits come from the generated `platform` module
//!   (`build.py` / `pybuild.mapgen`), never hand-duplicated.

use crate::error::{AccessError, IpcError};
use crate::mmio::{io_barrier, Mmio};
use crate::platform;
use crate::protocol::bram::Bram;

pub const FNV1A_64_OFFSET: u64 = 0xcbf2_9ce4_8422_2325;
pub const FNV1A_64_PRIME: u64 = 0x0000_0100_0000_01b3;

/// Computes the exact FNV-1a 64-bit checksum used by the S-mode kernel's
/// `USB_TX_DATA` handler (`offset = 0xcbf29ce484222325`, `prime = 0x100000001b3`).
pub fn fnv1a_64(bytes: &[u8]) -> u64 {
    let mut hash = FNV1A_64_OFFSET;
    for &b in bytes {
        hash ^= u64::from(b);
        hash = hash.wrapping_mul(FNV1A_64_PRIME);
    }
    hash
}

/// Validates a `(buf_offset, len)` pair against `M2S_USB_TX_BUF_SIZE` (896 B)
/// using overflow-safe arithmetic (`1 <= len <= 896 && buf_offset <= 896 - len`).
pub fn validate_usb_tx_bounds(buf_offset: u64, len: u64) -> bool {
    (1..=platform::M2S_USB_TX_BUF_SIZE).contains(&len) && buf_offset <= platform::M2S_USB_TX_BUF_SIZE - len
}

/// Human-readable name for a typed `m2s_events` event ID.
pub fn m2s_event_name(event_id: u16) -> &'static str {
    match event_id {
        platform::M2S_EVENT_USB_TX_DATA => "USB_TX_DATA",
        platform::M2S_EVENT_UART_RX => "UART_RX",
        _ => "UNKNOWN",
    }
}

/// Decoded 128-byte M-to-S event queue header (`0x4800..0x487F`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct M2sHeader {
    pub magic: u64,
    pub version: u64,
    pub slot_count: u64,
    pub slot_size: u64,
    pub ipc_doorbell_epoch: u64,
    pub prod_count: u64,
    pub cons_count: u64,
    pub overflow_count: u64,
    pub malformed_count: u64,
    pub last_mbox_seq: u64,
    pub usb_tx_done_count: u64,
    pub last_usb_tx_cookie: u64,
    pub last_usb_tx_len: u64,
    pub last_usb_tx_checksum: u64,
}

impl M2sHeader {
    pub fn is_initialized(&self) -> bool {
        self.magic == platform::M2S_EVENTS_MAGIC && self.version == platform::M2S_EVENTS_VERSION
    }

    pub fn pending_slots(&self) -> u64 {
        self.prod_count.saturating_sub(self.cons_count)
    }

    pub fn validate(&self) -> Result<(), IpcError> {
        if self.magic == 0 {
            return Err(IpcError::InvalidHeader(
                "m2s_events header is uninitialized (magic == 0; boot with --mode s first)"
                    .to_string(),
            ));
        }
        if self.magic != platform::M2S_EVENTS_MAGIC {
            return Err(IpcError::InvalidHeader(format!(
                "m2s_events magic 0x{:016x} != expected 0x{:016x} (\"INGRM2S1\")",
                self.magic,
                platform::M2S_EVENTS_MAGIC
            )));
        }
        if self.version != platform::M2S_EVENTS_VERSION {
            return Err(IpcError::InvalidHeader(format!(
                "m2s_events version {} != expected {}",
                self.version,
                platform::M2S_EVENTS_VERSION
            )));
        }
        if self.slot_count != platform::M2S_EVENTS_SLOT_COUNT
            || self.slot_size != platform::M2S_EVENTS_SLOT_SIZE
        {
            return Err(IpcError::InvalidHeader(format!(
                "m2s_events geometry {}x{} B != expected {}x{} B",
                self.slot_count,
                self.slot_size,
                platform::M2S_EVENTS_SLOT_COUNT,
                platform::M2S_EVENTS_SLOT_SIZE
            )));
        }
        Ok(())
    }
}

/// Decoded 64-byte M-to-S event ring slot (`0x4880 + index * 64`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct M2sSlot {
    pub index: usize,
    pub owner: u32,
    pub event_id: u16,
    pub flags: u16,
    pub event_seq: u32,
    pub mbox_seq: u32,
    pub arg0: u64,
    pub arg1: u64,
    pub arg2: u64,
    pub timestamp_ticks: u64,
    pub inline_data: [u8; 16],
}

impl M2sSlot {
    pub fn is_ready(&self) -> bool {
        self.owner == platform::M2S_OWNER_READY
    }

    pub fn event_name(&self) -> &'static str {
        m2s_event_name(self.event_id)
    }
}

/// HPS-side view over the BRAM `m2s_events` region (`0x4800..0x4FFF`).
#[derive(Debug, Clone)]
pub struct M2sEventQueue {
    mmio: Mmio,
}

impl M2sEventQueue {
    /// Wraps a BRAM MMIO window (full 32 KiB BRAM starting at `platform::BRAM_BASE`).
    pub fn new(mmio: Mmio) -> Self {
        Self { mmio }
    }

    /// Creates a shared view backed by an existing [`Bram`] mapping.
    pub fn from_bram(bram: &Bram) -> Self {
        Self {
            mmio: bram.mmio.clone(),
        }
    }

    fn region_offset(relative: u64, width: usize) -> Result<usize, AccessError> {
        if relative
            .checked_add(width as u64)
            .is_none_or(|end| end > platform::M2S_EVENTS_SIZE)
        {
            return Err(AccessError::AccessOutOfBounds);
        }
        let base = platform::M2S_EVENTS_BASE
            .checked_sub(platform::BRAM_BASE)
            .ok_or(AccessError::AccessOutOfBounds)?;
        let abs = base
            .checked_add(relative)
            .ok_or(AccessError::AccessOutOfBounds)?;
        usize::try_from(abs).map_err(|_| AccessError::AccessOutOfBounds)
    }

    fn read_u32(&self, relative: u64) -> Result<u32, AccessError> {
        self.mmio.read32(Self::region_offset(relative, 4)?)
    }

    fn read_u64(&self, relative: u64) -> Result<u64, AccessError> {
        self.mmio.read64(Self::region_offset(relative, 8)?)
    }

    /// Reads all 14 64-bit header fields from `0x4800..0x486F` without validating magic.
    pub fn read_header(&self) -> Result<M2sHeader, AccessError> {
        Ok(M2sHeader {
            magic: self.read_u64(platform::M2S_HDR_MAGIC)?,
            version: self.read_u64(platform::M2S_HDR_VERSION)?,
            slot_count: self.read_u64(platform::M2S_HDR_SLOT_COUNT)?,
            slot_size: self.read_u64(platform::M2S_HDR_SLOT_SIZE)?,
            ipc_doorbell_epoch: self.read_u64(platform::M2S_HDR_IPC_DOORBELL_EPOCH)?,
            prod_count: self.read_u64(platform::M2S_HDR_PROD_COUNT)?,
            cons_count: self.read_u64(platform::M2S_HDR_CONS_COUNT)?,
            overflow_count: self.read_u64(platform::M2S_HDR_OVERFLOW_COUNT)?,
            malformed_count: self.read_u64(platform::M2S_HDR_MALFORMED_COUNT)?,
            last_mbox_seq: self.read_u64(platform::M2S_HDR_LAST_MBOX_SEQ)?,
            usb_tx_done_count: self.read_u64(platform::M2S_HDR_USB_TX_DONE_COUNT)?,
            last_usb_tx_cookie: self.read_u64(platform::M2S_HDR_LAST_USB_TX_COOKIE)?,
            last_usb_tx_len: self.read_u64(platform::M2S_HDR_LAST_USB_TX_LEN)?,
            last_usb_tx_checksum: self.read_u64(platform::M2S_HDR_LAST_USB_TX_CHECKSUM)?,
        })
    }

    /// Reads and validates the `INGRM2S1` v1 header.
    pub fn validate_header(&self) -> Result<M2sHeader, IpcError> {
        let header = self.read_header()?;
        header.validate()?;
        Ok(header)
    }

    /// Reads a single 64-byte slot (`0..16`) for inspection/diagnostics.
    pub fn read_slot(&self, index: usize) -> Result<M2sSlot, AccessError> {
        if (index as u64) >= platform::M2S_EVENTS_SLOT_COUNT {
            return Err(AccessError::AccessOutOfBounds);
        }
        let slot_base =
            platform::M2S_EVENTS_SLOTS_OFFSET + (index as u64) * platform::M2S_EVENTS_SLOT_SIZE;
        let owner = self.read_u32(slot_base + platform::M2S_SLOT_OWNER)?;
        let id_flags = self.read_u32(slot_base + platform::M2S_SLOT_EVENT_ID)?;
        let event_id = (id_flags & 0xFFFF) as u16;
        let flags = (id_flags >> 16) as u16;
        let event_seq = self.read_u32(slot_base + platform::M2S_SLOT_EVENT_SEQ)?;
        let mbox_seq = self.read_u32(slot_base + platform::M2S_SLOT_MBOX_SEQ)?;
        let arg0 = self.read_u64(slot_base + platform::M2S_SLOT_ARG0)?;
        let arg1 = self.read_u64(slot_base + platform::M2S_SLOT_ARG1)?;
        let arg2 = self.read_u64(slot_base + platform::M2S_SLOT_ARG2)?;
        let timestamp_ticks = self.read_u64(slot_base + platform::M2S_SLOT_TIMESTAMP)?;
        let mut inline_data = [0u8; 16];
        let inline_off =
            Self::region_offset(slot_base + platform::M2S_SLOT_INLINE_DATA, inline_data.len())?;
        self.mmio.read_bytes(inline_off, &mut inline_data)?;
        Ok(M2sSlot {
            index,
            owner,
            event_id,
            flags,
            event_seq,
            mbox_seq,
            arg0,
            arg1,
            arg2,
            timestamp_ticks,
            inline_data,
        })
    }

    /// Reads all 16 M-to-S slots for diagnostics.
    pub fn read_all_slots(&self) -> Result<Vec<M2sSlot>, AccessError> {
        let count = platform::M2S_EVENTS_SLOT_COUNT as usize;
        let mut slots = Vec::with_capacity(count);
        for index in 0..count {
            slots.push(self.read_slot(index)?);
        }
        Ok(slots)
    }

    /// Stages `data` into the uncached BRAM `USB_TX_BUF` (`0x4C80..0x4FFF`) at
    /// `buf_offset`, enforces strict bounds (`1 <= len <= 896`,
    /// `buf_offset <= 896 - len`), executes an explicit memory barrier, and
    /// verifies byte-for-byte readback before returning the expected FNV-1a
    /// 64-bit checksum.
    pub fn write_usb_tx_buf(&self, buf_offset: u64, data: &[u8]) -> Result<u64, IpcError> {
        if !validate_usb_tx_bounds(buf_offset, data.len() as u64) {
            return Err(IpcError::InvalidUsbTxRange {
                buf_offset,
                len: data.len(),
                max: platform::M2S_USB_TX_BUF_SIZE as usize,
            });
        }
        let rel = platform::M2S_USB_TX_BUF_OFFSET
            .checked_add(buf_offset)
            .ok_or(AccessError::AccessOutOfBounds)?;
        let abs = Self::region_offset(rel, data.len())?;
        self.mmio.write_bytes(abs, data)?;
        io_barrier();
        let mut readback = vec![0u8; data.len()];
        self.mmio.read_bytes(abs, &mut readback)?;
        if readback != data {
            return Err(IpcError::InvalidSlot(format!(
                "USB_TX_BUF readback mismatch at buf_offset 0x{buf_offset:x} (len {})",
                data.len()
            )));
        }
        Ok(fnv1a_64(data))
    }

    /// Reads `len` bytes from `USB_TX_BUF` starting at `buf_offset`.
    pub fn read_usb_tx_buf(&self, buf_offset: u64, len: usize) -> Result<Vec<u8>, IpcError> {
        if !validate_usb_tx_bounds(buf_offset, len as u64) {
            return Err(IpcError::InvalidUsbTxRange {
                buf_offset,
                len,
                max: platform::M2S_USB_TX_BUF_SIZE as usize,
            });
        }
        let rel = platform::M2S_USB_TX_BUF_OFFSET
            .checked_add(buf_offset)
            .ok_or(AccessError::AccessOutOfBounds)?;
        let abs = Self::region_offset(rel, len)?;
        let mut buf = vec![0u8; len];
        self.mmio.read_bytes(abs, &mut buf)?;
        Ok(buf)
    }
}
