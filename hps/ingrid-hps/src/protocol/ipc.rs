//! Bidirectional HPS<->kernel shared-BRAM IPC protocol (v2).
//!
//! Wire layout (byte-for-byte compatible with `kernel/src/ipc_v2.zig`):
//! - shared 12 KiB BRAM window at `platform::IPC_BASE` (`0x5000`);
//! - 128-byte channel header (`magic = "INGRIPC1"`, `version = 2`) followed by
//!   four 8 x 256-byte rings: `h2f_req`, `f2h_rsp`, `f2h_req`, `h2f_rsp`;
//! - each 256-byte slot has a 32-byte header and up to 224 bytes of payload;
//! - slot handoff is a single 32-bit volatile `owner` access (`FREE = 0`,
//!   `READY = 1`) published last by the producer and cleared last by the
//!   consumer.
//!
//! [`IpcTransport`] owns the shared-BRAM [`Bram`] view, the [`Mailbox`]
//! doorbell path, and the per-ring cursor/sequence state for the HPS side.

use crate::mmio::io_barrier;
use crate::platform;
use crate::protocol::bram::Bram;
use crate::protocol::m2s::M2sEventQueue;
use crate::protocol::mailbox::Mailbox;
use crate::error::{AccessError, IpcError};

pub const IPC_MAGIC: u64 = 0x494E_4752_4950_4331; // "INGRIPC1"
pub const IPC_VERSION: u64 = 2;

pub const HEADER_SIZE: u64 = 128;
pub const SLOT_COUNT: usize = 8;
pub const SLOT_SIZE: usize = 256;
pub const SLOT_HEADER_SIZE: usize = 32;
pub const MAX_PAYLOAD_LEN: usize = SLOT_SIZE - SLOT_HEADER_SIZE;
pub const RING_BYTES: usize = SLOT_COUNT * SLOT_SIZE;

/// Legacy v1 header constants used only to recognize/report an old kernel.
pub const V1_HEADER_SIZE: u64 = 64;
pub const V1_REQ_RING_OFFSET: u64 = 0x0040;
pub const V1_RSP_RING_OFFSET: u64 = 0x0840;

/// Ring offsets relative to `platform::IPC_BASE`.
pub const H2F_REQ_OFFSET: u64 = HEADER_SIZE;
pub const F2H_RSP_OFFSET: u64 = H2F_REQ_OFFSET + RING_BYTES as u64;
pub const F2H_REQ_OFFSET: u64 = F2H_RSP_OFFSET + RING_BYTES as u64;
pub const H2F_RSP_OFFSET: u64 = F2H_REQ_OFFSET + RING_BYTES as u64;

/// Channel header field offsets relative to `platform::IPC_BASE`.
pub const HDR_MAGIC: u64 = 0x00;
pub const HDR_VERSION: u64 = 0x08;
pub const HDR_RING_SPEC: u64 = 0x10;
pub const HDR_H2F_REQ_OFFSET: u64 = 0x18;
pub const HDR_F2H_RSP_OFFSET: u64 = 0x20;
pub const HDR_F2H_REQ_OFFSET: u64 = 0x28;
pub const HDR_H2F_RSP_OFFSET: u64 = 0x30;
pub const HDR_KERNEL_RX_COUNT: u64 = 0x38;
pub const HDR_KERNEL_TX_COUNT: u64 = 0x40;
pub const HDR_KERNEL_ERR_COUNT: u64 = 0x48;
pub const HDR_DROPPED_EVENTS: u64 = 0x50;
pub const HDR_LATE_RSP_COUNT: u64 = 0x58;

/// Slot header field offsets relative to the slot base.
pub const SLOT_OWNER: u64 = 0x00;
pub const SLOT_FLAGS: u64 = 0x04;
pub const SLOT_RING_SEQ: u64 = 0x08;
pub const SLOT_CORR_ID: u64 = 0x0C;
pub const SLOT_OP_KIND: u64 = 0x10;
pub const SLOT_STATUS_LEN: u64 = 0x14;
pub const SLOT_RESERVED1: u64 = 0x18;
pub const SLOT_PAYLOAD: u64 = 0x20;

pub const OWNER_FREE: u32 = 0;
pub const OWNER_READY: u32 = 1;

pub const KIND_REQUEST: u8 = 1;
pub const KIND_RESPONSE: u8 = 2;
pub const KIND_EVENT: u8 = 3;

pub const STATUS_OK: u16 = 0;
pub const STATUS_BAD_SEQ: u16 = 1;
pub const STATUS_BAD_LEN: u16 = 2;
pub const STATUS_BAD_OP: u16 = 3;
pub const STATUS_BAD_KIND: u16 = 4;
pub const STATUS_BAD_PAYLOAD: u16 = 5;
pub const STATUS_BUSY: u16 = 6;
pub const STATUS_INTERNAL: u16 = 7;

pub const OP_PING: u16 = 0x0001;
pub const OP_ECHO: u16 = 0x0002;
pub const OP_GET_STATS: u16 = 0x0003;
pub const OP_TEST_CALL_HPS: u16 = 0x0004;

pub const OP_EVT_BOOT_READY: u16 = 0x0101;
pub const OP_EVT_HEARTBEAT: u16 = 0x0102;
pub const OP_EVT_HOST_CALL_DONE: u16 = 0x0103;
pub const OP_EVT_USB_TX_DONE: u16 = 0x8003;

pub const OP_HOST_ECHO: u16 = 0x0201;
pub const OP_HOST_GET_TIME: u16 = 0x0202;

pub const HOST_CALL_OK: u16 = 0;
pub const HOST_CALL_TIMEOUT: u16 = 1;
pub const HOST_CALL_REMOTE_ERR: u16 = 2;

/// Recognized kernel IPC header generation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KernelIpcVersion {
    /// Legacy v1 header (`version = 1`, two rings, 64-bit owners).
    V1,
    /// Bidirectional v2 header (`version = 2`, four rings, 32-bit owners).
    V2,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IpcHeader {
    pub magic: u64,
    pub version: u64,
    pub ring_spec: u64,
    pub h2f_req_offset: u64,
    pub f2h_rsp_offset: u64,
    pub f2h_req_offset: u64,
    pub h2f_rsp_offset: u64,
}

impl IpcHeader {
    pub fn slot_count(&self) -> u32 {
        (self.ring_spec & 0xFFFF_FFFF) as u32
    }

    pub fn slot_size(&self) -> u32 {
        (self.ring_spec >> 32) as u32
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct IpcCounters {
    pub kernel_rx_count: u64,
    pub kernel_tx_count: u64,
    pub kernel_err_count: u64,
    pub dropped_events: u64,
    pub late_rsp_count: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MessageKind {
    Request,
    Response,
    Event,
    Unknown(u8),
}

impl MessageKind {
    pub fn from_code(code: u8) -> Self {
        match code {
            KIND_REQUEST => MessageKind::Request,
            KIND_RESPONSE => MessageKind::Response,
            KIND_EVENT => MessageKind::Event,
            other => MessageKind::Unknown(other),
        }
    }

    pub fn code(self) -> u8 {
        match self {
            MessageKind::Request => KIND_REQUEST,
            MessageKind::Response => KIND_RESPONSE,
            MessageKind::Event => KIND_EVENT,
            MessageKind::Unknown(other) => other,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IpcStatus {
    Ok,
    BadSeq,
    BadLen,
    BadOp,
    BadKind,
    BadPayload,
    Busy,
    Internal,
    Unknown(u16),
}

impl IpcStatus {
    pub fn from_code(code: u16) -> Self {
        match code {
            STATUS_OK => IpcStatus::Ok,
            STATUS_BAD_SEQ => IpcStatus::BadSeq,
            STATUS_BAD_LEN => IpcStatus::BadLen,
            STATUS_BAD_OP => IpcStatus::BadOp,
            STATUS_BAD_KIND => IpcStatus::BadKind,
            STATUS_BAD_PAYLOAD => IpcStatus::BadPayload,
            STATUS_BUSY => IpcStatus::Busy,
            STATUS_INTERNAL => IpcStatus::Internal,
            other => IpcStatus::Unknown(other),
        }
    }

    pub fn code(self) -> u16 {
        match self {
            IpcStatus::Ok => STATUS_OK,
            IpcStatus::BadSeq => STATUS_BAD_SEQ,
            IpcStatus::BadLen => STATUS_BAD_LEN,
            IpcStatus::BadOp => STATUS_BAD_OP,
            IpcStatus::BadKind => STATUS_BAD_KIND,
            IpcStatus::BadPayload => STATUS_BAD_PAYLOAD,
            IpcStatus::Busy => STATUS_BUSY,
            IpcStatus::Internal => STATUS_INTERNAL,
            IpcStatus::Unknown(other) => other,
        }
    }

    pub fn is_ok(self) -> bool {
        matches!(self, IpcStatus::Ok)
    }

    pub fn name(self) -> &'static str {
        match self {
            IpcStatus::Ok => "OK",
            IpcStatus::BadSeq => "BAD_SEQ",
            IpcStatus::BadLen => "BAD_LEN",
            IpcStatus::BadOp => "BAD_OP",
            IpcStatus::BadKind => "BAD_KIND",
            IpcStatus::BadPayload => "BAD_PAYLOAD",
            IpcStatus::Busy => "BUSY",
            IpcStatus::Internal => "INTERNAL",
            IpcStatus::Unknown(_) => "UNKNOWN",
        }
    }
}

/// Decoded slot message popped from an inbound ring.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IpcMessage {
    pub ring_seq: u32,
    pub flags: u32,
    pub corr_id: u32,
    pub opcode: u16,
    pub kind: MessageKind,
    pub status: IpcStatus,
    pub payload: Vec<u8>,
    pub reserved1: u64,
}

/// Kernel `GET_STATS` reply payload (48 bytes, six little-endian `u64`s).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct KernelStats {
    pub uptime_ticks: u64,
    pub heartbeat_count: u64,
    pub heap_used: u64,
    pub heap_remaining: u64,
    pub wfi_wakes: u64,
    pub uart_rx_total: u64,
}

impl KernelStats {
    pub fn decode(payload: &[u8]) -> Option<Self> {
        if payload.len() < 48 {
            return None;
        }
        Some(Self {
            uptime_ticks: decode_u64(payload, 0)?,
            heartbeat_count: decode_u64(payload, 8)?,
            heap_used: decode_u64(payload, 16)?,
            heap_remaining: decode_u64(payload, 24)?,
            wfi_wakes: decode_u64(payload, 32)?,
            uart_rx_total: decode_u64(payload, 40)?,
        })
    }
}

/// Decoded `EVT_HOST_CALL_DONE` payload.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HostCallDone {
    pub corr_id: u32,
    pub outcome: u16,
    pub remote_status: u16,
    pub data: Vec<u8>,
}

impl HostCallDone {
    pub fn decode(payload: &[u8]) -> Option<Self> {
        if payload.len() < 12 {
            return None;
        }
        let corr_id = decode_u32(payload, 0)?;
        let outcome = decode_u16(payload, 4)?;
        let remote_status = decode_u16(payload, 6)?;
        let data_len = decode_u32(payload, 8)? as usize;
        let available = payload.len().saturating_sub(12);
        if data_len > available {
            return None;
        }
        Some(Self {
            corr_id,
            outcome,
            remote_status,
            data: payload[12..12 + data_len].to_vec(),
        })
    }
}

/// Decoded `OP_EVT_USB_TX_DONE` (`0x8003`, 32-byte little-endian payload)
/// emitted by the S-mode kernel after completing a `USB_TX_DATA` event.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct UsbTxDoneEvent {
    pub event_seq: u32,
    pub mbox_seq: u32,
    pub transfer_cookie: u64,
    pub len: u64,
    pub checksum: u64,
}

impl UsbTxDoneEvent {
    pub const WIRE_LEN: usize = 32;

    pub fn decode(payload: &[u8]) -> Option<Self> {
        if payload.len() < Self::WIRE_LEN {
            return None;
        }
        Some(Self {
            event_seq: decode_u32(payload, 0)?,
            mbox_seq: decode_u32(payload, 4)?,
            transfer_cookie: decode_u64(payload, 8)?,
            len: decode_u64(payload, 16)?,
            checksum: decode_u64(payload, 24)?,
        })
    }
}

pub fn decode_u16(bytes: &[u8], offset: usize) -> Option<u16> {
    Some(u16::from_le_bytes(
        bytes.get(offset..offset + 2)?.try_into().ok()?,
    ))
}

pub fn decode_u32(bytes: &[u8], offset: usize) -> Option<u32> {
    Some(u32::from_le_bytes(
        bytes.get(offset..offset + 4)?.try_into().ok()?,
    ))
}

pub fn decode_u64(bytes: &[u8], offset: usize) -> Option<u64> {
    Some(u64::from_le_bytes(
        bytes.get(offset..offset + 8)?.try_into().ok()?,
    ))
}

/// HPS-side typed view over the v2 shared-BRAM channel and mailbox doorbell.
#[derive(Debug)]
pub struct IpcTransport {
    pub bram: Bram,
    pub mailbox: Mailbox,

    h2f_req_tail: usize,
    h2f_req_next_seq: u32,
    f2h_rsp_head: usize,
    f2h_rsp_expected_seq: u32,
    f2h_req_head: usize,
    f2h_req_expected_seq: u32,
    h2f_rsp_tail: usize,
    h2f_rsp_next_seq: u32,
    doorbell_seq: u32,
}

impl IpcTransport {
    /// Wraps a shared BRAM view and mailbox without validating the header yet.
    pub fn new(bram: Bram, mailbox: Mailbox) -> Self {
        Self {
            bram,
            mailbox,
            h2f_req_tail: 0,
            h2f_req_next_seq: 1,
            f2h_rsp_head: 0,
            f2h_rsp_expected_seq: 1,
            f2h_req_head: 0,
            f2h_req_expected_seq: 1,
            h2f_rsp_tail: 0,
            h2f_rsp_next_seq: 1,
            doorbell_seq: 1,
        }
    }

    /// Wraps and validates a published IPC v2 kernel header.
    pub fn attach(bram: Bram, mailbox: Mailbox) -> Result<Self, IpcError> {
        let transport = Self::new(bram, mailbox);
        let _ = transport.validate_header()?;
        Ok(transport)
    }

    /// Reads raw header metadata without validating magic/version.
    pub fn read_header(&self) -> Result<IpcHeader, IpcError> {
        Ok(IpcHeader {
            magic: self.read_u64(HDR_MAGIC)?,
            version: self.read_u64(HDR_VERSION)?,
            ring_spec: self.read_u64(HDR_RING_SPEC)?,
            h2f_req_offset: self.read_u64(HDR_H2F_REQ_OFFSET)?,
            f2h_rsp_offset: self.read_u64(HDR_F2H_RSP_OFFSET)?,
            f2h_req_offset: self.read_u64(HDR_F2H_REQ_OFFSET)?,
            h2f_rsp_offset: self.read_u64(HDR_H2F_RSP_OFFSET)?,
        })
    }

    /// Distinguishes a legacy v1 kernel header from a v2 header (or reports
    /// that magic has not been published yet).
    pub fn probe_kernel_version(&self) -> Result<KernelIpcVersion, IpcError> {
        let magic = self.read_u64(HDR_MAGIC)?;
        if magic == 0 {
            return Err(IpcError::Uninitialized);
        }
        if magic != IPC_MAGIC {
            return Err(IpcError::InvalidMagic { actual: magic });
        }
        match self.read_u64(HDR_VERSION)? {
            1 => Ok(KernelIpcVersion::V1),
            2 => Ok(KernelIpcVersion::V2),
            other => Err(IpcError::UnsupportedVersion(other)),
        }
    }

    /// Validates magic, version, ring geometry, ring offsets, and that all
    /// four rings fit inside the generated 12 KiB IPC region.
    pub fn validate_header(&self) -> Result<IpcHeader, IpcError> {
        let header = self.read_header()?;
        if header.magic == 0 {
            return Err(IpcError::Uninitialized);
        }
        if header.magic != IPC_MAGIC {
            return Err(IpcError::InvalidMagic {
                actual: header.magic,
            });
        }
        if header.version != IPC_VERSION {
            return Err(IpcError::UnsupportedVersion(header.version));
        }
        let expected_ring_spec = SLOT_COUNT as u64 | ((SLOT_SIZE as u64) << 32);
        if header.ring_spec != expected_ring_spec {
            return Err(IpcError::InvalidHeader(format!(
                "ring_spec 0x{:016x} does not describe {} x {} B slots",
                header.ring_spec, SLOT_COUNT, SLOT_SIZE
            )));
        }
        let expected = [
            ("h2f_req", header.h2f_req_offset, H2F_REQ_OFFSET),
            ("f2h_rsp", header.f2h_rsp_offset, F2H_RSP_OFFSET),
            ("f2h_req", header.f2h_req_offset, F2H_REQ_OFFSET),
            ("h2f_rsp", header.h2f_rsp_offset, H2F_RSP_OFFSET),
        ];
        for (name, actual, wanted) in expected {
            if actual != wanted {
                return Err(IpcError::InvalidHeader(format!(
                    "{name} ring offset 0x{actual:x} != expected 0x{wanted:x}"
                )));
            }
            let end = actual
                .checked_add(RING_BYTES as u64)
                .ok_or_else(|| IpcError::InvalidHeader(format!("{name} ring offset overflow")))?;
            if actual < HEADER_SIZE || end > platform::IPC_SIZE {
                return Err(IpcError::InvalidHeader(format!(
                    "{name} ring [0x{actual:x}..0x{end:x}) is outside the {} B IPC window",
                    platform::IPC_SIZE
                )));
            }
        }
        Ok(header)
    }

    pub fn read_counters(&self) -> Result<IpcCounters, IpcError> {
        Ok(IpcCounters {
            kernel_rx_count: self.read_u64(HDR_KERNEL_RX_COUNT)?,
            kernel_tx_count: self.read_u64(HDR_KERNEL_TX_COUNT)?,
            kernel_err_count: self.read_u64(HDR_KERNEL_ERR_COUNT)?,
            dropped_events: self.read_u64(HDR_DROPPED_EVENTS)?,
            late_rsp_count: self.read_u64(HDR_LATE_RSP_COUNT)?,
        })
    }

    /// Non-blocking HPS -> Kernel request push onto `h2f_req`.
    /// Returns the assigned `ring_seq`, or `None` when the next slot is not
    /// FREE (backpressure; nothing was written).
    pub fn try_push_h2f_req(
        &mut self,
        opcode: u16,
        corr_id: u32,
        payload: &[u8],
    ) -> Result<Option<u32>, IpcError> {
        if corr_id == 0 {
            return Err(IpcError::InvalidSlot(
                "h2f_req Request requires a nonzero corr_id".to_string(),
            ));
        }
        self.push_ring(
            Ring::H2fReq,
            MessageKind::Request,
            opcode,
            corr_id,
            IpcStatus::Ok,
            payload,
        )
    }

    /// Non-blocking HPS -> Kernel response push onto `h2f_rsp`.
    pub fn try_push_h2f_rsp(
        &mut self,
        opcode: u16,
        corr_id: u32,
        status: IpcStatus,
        payload: &[u8],
    ) -> Result<Option<u32>, IpcError> {
        if corr_id == 0 {
            return Err(IpcError::InvalidSlot(
                "h2f_rsp Response requires a nonzero corr_id".to_string(),
            ));
        }
        self.push_ring(
            Ring::H2fRsp,
            MessageKind::Response,
            opcode,
            corr_id,
            status,
            payload,
        )
    }

    /// Non-blocking pop of the next Kernel -> HPS reply on `f2h_rsp`.
    pub fn try_pop_f2h_rsp(&mut self) -> Result<Option<IpcMessage>, IpcError> {
        self.pop_ring(Ring::F2hRsp)
    }

    /// Non-blocking pop of the next Kernel -> HPS event/request on `f2h_req`.
    pub fn try_pop_f2h_req(&mut self) -> Result<Option<IpcMessage>, IpcError> {
        self.pop_ring(Ring::F2hReq)
    }

    /// Rings the coalesced `CMD_IPC` doorbell only when the mailbox is idle
    /// (`IRQ_STATUS.PENDING == 0`). Returns `true` when a doorbell was rung.
    pub fn wake_core_if_idle(&mut self) -> Result<bool, IpcError> {
        let status = self.mailbox.irq_status()?;
        if status.pending {
            return Ok(false);
        }
        let seq = self.alloc_doorbell_seq();
        self.mailbox
            .stage_request(0, 0, 0, platform::MBOX_CMD_IPC, u64::from(seq))?;
        self.mailbox
            .verify_staging(0, 0, 0, platform::MBOX_CMD_IPC, u64::from(seq))?;
        self.mailbox.ring_doorbell()?;
        Ok(true)
    }

    /// Non-blocking typed mailbox event submission (`MBOX_CMD_EVENT = 3`)
    /// sharing the same doorbell sequence counter and `IRQ_STATUS.PENDING`
    /// serialization as `wake_core_if_idle`.
    ///
    /// Returns `Ok(Some(mbox_seq))` when the doorbell was rung, or `Ok(None)`
    /// when a previous doorbell is still pending (zero `OVERRUN`).
    pub fn try_send_mailbox_event(
        &mut self,
        event_id: u32,
        arg0: u64,
        arg1: u64,
        arg2: u64,
    ) -> Result<Option<u32>, IpcError> {
        let status = self.mailbox.irq_status()?;
        if status.pending {
            return Ok(None);
        }
        let seq = self.alloc_doorbell_seq();
        let sent = self
            .mailbox
            .try_send_event(event_id, arg0, arg1, arg2, u64::from(seq))?;
        if sent {
            Ok(Some(seq))
        } else {
            Ok(None)
        }
    }

    /// Returns a view over the BRAM `m2s_events` region (`0x4800..0x4FFF`)
    /// sharing this transport's BRAM mapping.
    pub fn m2s_queue(&self) -> M2sEventQueue {
        M2sEventQueue::from_bram(&self.bram)
    }

    fn alloc_doorbell_seq(&mut self) -> u32 {
        let seq = self.doorbell_seq;
        self.doorbell_seq = self.doorbell_seq.wrapping_add(1);
        if self.doorbell_seq == 0 {
            self.doorbell_seq = 1;
        }
        seq
    }

    /// Reads the next cursor/sequence state for diagnostics/tests.
    pub fn cursors(&self) -> IpcCursors {
        IpcCursors {
            h2f_req_tail: self.h2f_req_tail,
            h2f_req_next_seq: self.h2f_req_next_seq,
            f2h_rsp_head: self.f2h_rsp_head,
            f2h_rsp_expected_seq: self.f2h_rsp_expected_seq,
            f2h_req_head: self.f2h_req_head,
            f2h_req_expected_seq: self.f2h_req_expected_seq,
            h2f_rsp_tail: self.h2f_rsp_tail,
            h2f_rsp_next_seq: self.h2f_rsp_next_seq,
        }
    }

    fn ipc_offset(relative: u64, width: usize) -> Result<usize, AccessError> {
        if relative
            .checked_add(width as u64)
            .is_none_or(|end| end > platform::IPC_SIZE)
        {
            return Err(AccessError::AccessOutOfBounds);
        }
        let ram_base = platform::IPC_BASE
            .checked_sub(platform::BRAM_BASE)
            .ok_or(AccessError::AccessOutOfBounds)?;
        let absolute = ram_base
            .checked_add(relative)
            .ok_or(AccessError::AccessOutOfBounds)?;
        usize::try_from(absolute).map_err(|_| AccessError::AccessOutOfBounds)
    }

    fn read_u32(&self, relative: u64) -> Result<u32, AccessError> {
        self.bram.mmio.read32(Self::ipc_offset(relative, 4)?)
    }

    fn read_u64(&self, relative: u64) -> Result<u64, AccessError> {
        self.bram.mmio.read64(Self::ipc_offset(relative, 8)?)
    }

    fn write_u32(&self, relative: u64, value: u32) -> Result<(), AccessError> {
        self.bram.mmio.write32(Self::ipc_offset(relative, 4)?, value)
    }

    fn write_u64(&self, relative: u64, value: u64) -> Result<(), AccessError> {
        self.bram.mmio.write64(Self::ipc_offset(relative, 8)?, value)
    }

    fn read_payload(&self, relative: u64, payload: &mut [u8]) -> Result<(), AccessError> {
        let mut i = 0usize;
        while i + 4 <= payload.len() {
            let offset = Self::ipc_offset(relative + i as u64, 4)?;
            let word = self.bram.mmio.read32(offset)?;
            payload[i..i + 4].copy_from_slice(&word.to_le_bytes());
            i += 4;
        }
        while i < payload.len() {
            let offset = Self::ipc_offset(relative + i as u64, 1)?;
            payload[i] = self.bram.mmio.read8(offset)?;
            i += 1;
        }
        Ok(())
    }

    fn write_payload(&self, relative: u64, payload: &[u8]) -> Result<(), AccessError> {
        let mut i = 0usize;
        while i + 4 <= payload.len() {
            let word = u32::from_le_bytes(payload[i..i + 4].try_into().unwrap());
            let offset = Self::ipc_offset(relative + i as u64, 4)?;
            self.bram.mmio.write32(offset, word)?;
            i += 4;
        }
        while i < payload.len() {
            let offset = Self::ipc_offset(relative + i as u64, 1)?;
            self.bram.mmio.write8(offset, payload[i])?;
            i += 1;
        }
        Ok(())
    }

    fn push_ring(
        &mut self,
        ring: Ring,
        kind: MessageKind,
        opcode: u16,
        corr_id: u32,
        status: IpcStatus,
        payload: &[u8],
    ) -> Result<Option<u32>, IpcError> {
        if payload.len() > MAX_PAYLOAD_LEN {
            return Err(IpcError::PayloadTooLarge {
                len: payload.len(),
                max: MAX_PAYLOAD_LEN,
            });
        }
        let (ring_offset, tail, next_seq) = match ring {
            Ring::H2fReq => (
                H2F_REQ_OFFSET,
                self.h2f_req_tail,
                self.h2f_req_next_seq,
            ),
            Ring::H2fRsp => (
                H2F_RSP_OFFSET,
                self.h2f_rsp_tail,
                self.h2f_rsp_next_seq,
            ),
            Ring::F2hRsp | Ring::F2hReq => {
                return Err(IpcError::InvalidSlot(
                    "cannot push to a kernel-owned ring".to_string(),
                ));
            }
        };
        let slot = ring_offset + (tail as u64) * SLOT_SIZE as u64;
        let owner = self.read_u32(slot + SLOT_OWNER)?;
        if owner != OWNER_FREE {
            if owner == OWNER_READY {
                return Ok(None);
            }
            return Err(IpcError::InvalidSlot(format!(
                "slot owner {owner} is neither FREE nor READY"
            )));
        }

        // Write payload and all metadata first; publish owner READY last.
        if !payload.is_empty() {
            self.write_payload(slot + SLOT_PAYLOAD, payload)?;
        }
        self.write_u32(slot + SLOT_FLAGS, 0)?;
        self.write_u32(slot + SLOT_RING_SEQ, next_seq)?;
        self.write_u32(slot + SLOT_CORR_ID, corr_id)?;
        let op_kind = u32::from(opcode) | (u32::from(kind.code()) << 16);
        self.write_u32(slot + SLOT_OP_KIND, op_kind)?;
        let status_len = u32::from(status.code()) | ((payload.len() as u32) << 16);
        self.write_u32(slot + SLOT_STATUS_LEN, status_len)?;
        self.write_u64(slot + SLOT_RESERVED1, 0)?;
        io_barrier();
        self.write_u32(slot + SLOT_OWNER, OWNER_READY)?;

        let next_index = (tail + 1) % SLOT_COUNT;
        let wrapped_seq = next_seq.wrapping_add(1);
        match ring {
            Ring::H2fReq => {
                self.h2f_req_tail = next_index;
                self.h2f_req_next_seq = wrapped_seq;
            }
            Ring::H2fRsp => {
                self.h2f_rsp_tail = next_index;
                self.h2f_rsp_next_seq = wrapped_seq;
            }
            Ring::F2hRsp | Ring::F2hReq => unreachable!(),
        }
        Ok(Some(next_seq))
    }

    fn pop_ring(&mut self, ring: Ring) -> Result<Option<IpcMessage>, IpcError> {
        let (ring_offset, head, mut expected_seq) = match ring {
            Ring::F2hRsp => (
                F2H_RSP_OFFSET,
                self.f2h_rsp_head,
                self.f2h_rsp_expected_seq,
            ),
            Ring::F2hReq => (
                F2H_REQ_OFFSET,
                self.f2h_req_head,
                self.f2h_req_expected_seq,
            ),
            Ring::H2fReq | Ring::H2fRsp => {
                return Err(IpcError::InvalidSlot(
                    "cannot pop from an HPS-owned ring".to_string(),
                ));
            }
        };
        let slot = ring_offset + (head as u64) * SLOT_SIZE as u64;
        let owner = self.read_u32(slot + SLOT_OWNER)?;
        if owner != OWNER_READY {
            if owner == OWNER_FREE {
                return Ok(None);
            }
            return Err(IpcError::InvalidSlot(format!(
                "slot owner {owner} is neither FREE nor READY"
            )));
        }

        let flags = self.read_u32(slot + SLOT_FLAGS)?;
        let ring_seq = self.read_u32(slot + SLOT_RING_SEQ)?;
        let corr_id = self.read_u32(slot + SLOT_CORR_ID)?;
        let op_kind = self.read_u32(slot + SLOT_OP_KIND)?;
        let status_len = self.read_u32(slot + SLOT_STATUS_LEN)?;
        let reserved1 = self.read_u64(slot + SLOT_RESERVED1)?;

        let next_index = (head + 1) % SLOT_COUNT;
        match ring {
            Ring::F2hRsp => self.f2h_rsp_head = next_index,
            Ring::F2hReq => self.f2h_req_head = next_index,
            Ring::H2fReq | Ring::H2fRsp => unreachable!(),
        }

        let opcode = (op_kind & 0xFFFF) as u16;
        let kind = MessageKind::from_code(((op_kind >> 16) & 0xFF) as u8);
        let status = IpcStatus::from_code((status_len & 0xFFFF) as u16);
        let payload_len = (status_len >> 16) as u16;

        if ring_seq != expected_seq {
            let _ = self.write_u32(slot + SLOT_OWNER, OWNER_FREE);
            return Err(IpcError::SequenceMismatch {
                expected: expected_seq,
                actual: ring_seq,
            });
        }
        expected_seq = expected_seq.wrapping_add(1);
        match ring {
            Ring::F2hRsp => self.f2h_rsp_expected_seq = expected_seq,
            Ring::F2hReq => self.f2h_req_expected_seq = expected_seq,
            Ring::H2fReq | Ring::H2fRsp => unreachable!(),
        }

        let validation = if (payload_len as usize) > MAX_PAYLOAD_LEN {
            Err(IpcError::InvalidSlot(format!(
                "payload_len {payload_len} exceeds {MAX_PAYLOAD_LEN}"
            )))
        } else if matches!(kind, MessageKind::Unknown(_)) {
            Err(IpcError::InvalidSlot(format!(
                "unknown message kind {}",
                kind.code()
            )))
        } else if ring == Ring::F2hRsp && kind != MessageKind::Response {
            Err(IpcError::InvalidSlot(format!(
                "f2h_rsp slot kind {} is not Response",
                kind.code()
            )))
        } else if ring == Ring::F2hRsp && corr_id == 0 {
            Err(IpcError::InvalidSlot(
                "f2h_rsp Response requires nonzero corr_id".to_string(),
            ))
        } else if ring == Ring::F2hReq
            && kind == MessageKind::Event
            && corr_id != 0
        {
            Err(IpcError::InvalidSlot(
                "f2h_req Event requires corr_id == 0".to_string(),
            ))
        } else if ring == Ring::F2hReq
            && kind == MessageKind::Request
            && corr_id == 0
        {
            Err(IpcError::InvalidSlot(
                "f2h_req Request requires nonzero corr_id".to_string(),
            ))
        } else if ring == Ring::F2hReq
            && kind != MessageKind::Event
            && kind != MessageKind::Request
        {
            Err(IpcError::InvalidSlot(format!(
                "f2h_req slot kind {} is not Event/Request",
                kind.code()
            )))
        } else {
            Ok(())
        };
        if let Err(err) = validation {
            let _ = self.write_u32(slot + SLOT_OWNER, OWNER_FREE);
            return Err(err);
        }

        let mut payload = vec![0u8; payload_len as usize];
        if !payload.is_empty() {
            self.read_payload(slot + SLOT_PAYLOAD, &mut payload)?;
        }
        // Release the slot LAST after all reads completed.
        self.write_u32(slot + SLOT_OWNER, OWNER_FREE)?;
        Ok(Some(IpcMessage {
            ring_seq,
            flags,
            corr_id,
            opcode,
            kind,
            status,
            payload,
            reserved1,
        }))
    }
}

/// Cursor and sequence snapshot for diagnostics and unit tests.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IpcCursors {
    pub h2f_req_tail: usize,
    pub h2f_req_next_seq: u32,
    pub f2h_rsp_head: usize,
    pub f2h_rsp_expected_seq: u32,
    pub f2h_req_head: usize,
    pub f2h_req_expected_seq: u32,
    pub h2f_rsp_tail: usize,
    pub h2f_rsp_next_seq: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Ring {
    H2fReq,
    F2hRsp,
    F2hReq,
    H2fRsp,
}

#[cfg(test)]
pub(crate) mod test_support {
    use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
    use std::sync::{Arc, Mutex};
    use std::time::Duration;

    use tokio::sync::Notify;

    use crate::async_ipc::{AsyncIrqWaiter, BoxFuture};
    use crate::error::{AccessError, UioError};
    use crate::mmio::{Mmio, MmioBackend};
    use crate::platform;

    use super::*;

    pub(crate) const RAM_LEN: usize = platform::BRAM_SIZE as usize;
    pub(crate) const IPC_RAM_OFFSET: usize =
        (platform::IPC_BASE - platform::BRAM_BASE) as usize;

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub(crate) struct MemEvent {
        pub write: bool,
        pub offset: usize,
        pub width: usize,
        pub value: u64,
    }

    #[derive(Debug, Clone)]
    pub(crate) struct SharedMem {
        data: Arc<Mutex<Vec<u8>>>,
        events: Arc<Mutex<Vec<MemEvent>>>,
    }

    impl SharedMem {
        pub(crate) fn new(len: usize) -> Self {
            Self {
                data: Arc::new(Mutex::new(vec![0u8; len])),
                events: Arc::new(Mutex::new(Vec::new())),
            }
        }

        pub(crate) fn len(&self) -> usize {
            self.data.lock().unwrap().len()
        }

        pub(crate) fn mmio(&self) -> Mmio {
            Mmio::from_backend(Arc::new(self.clone()) as Arc<dyn MmioBackend + Send + Sync>)
        }

        pub(crate) fn clear_events(&self) {
            self.events.lock().unwrap().clear();
        }

        pub(crate) fn events(&self) -> Vec<MemEvent> {
            self.events.lock().unwrap().clone()
        }

        pub(crate) fn read_u8(&self, offset: usize) -> u8 {
            self.data.lock().unwrap()[offset]
        }

        pub(crate) fn write_u8(&self, offset: usize, value: u8) {
            self.data.lock().unwrap()[offset] = value;
        }

        pub(crate) fn read_u16(&self, offset: usize) -> u16 {
            let data = self.data.lock().unwrap();
            u16::from_le_bytes(data[offset..offset + 2].try_into().unwrap())
        }

        pub(crate) fn write_u16(&self, offset: usize, value: u16) {
            let mut data = self.data.lock().unwrap();
            data[offset..offset + 2].copy_from_slice(&value.to_le_bytes());
        }

        pub(crate) fn read_u32(&self, offset: usize) -> u32 {
            let data = self.data.lock().unwrap();
            u32::from_le_bytes(data[offset..offset + 4].try_into().unwrap())
        }

        pub(crate) fn write_u32(&self, offset: usize, value: u32) {
            let mut data = self.data.lock().unwrap();
            data[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
        }

        pub(crate) fn read_u64(&self, offset: usize) -> u64 {
            let lo = self.read_u32(offset) as u64;
            let hi = self.read_u32(offset + 4) as u64;
            lo | (hi << 32)
        }

        pub(crate) fn write_u64(&self, offset: usize, value: u64) {
            self.write_u32(offset, value as u32);
            self.write_u32(offset + 4, (value >> 32) as u32);
        }

        pub(crate) fn read_bytes(&self, offset: usize, len: usize) -> Vec<u8> {
            let data = self.data.lock().unwrap();
            data[offset..offset + len].to_vec()
        }

        pub(crate) fn write_bytes(&self, offset: usize, bytes: &[u8]) {
            let mut data = self.data.lock().unwrap();
            data[offset..offset + bytes.len()].copy_from_slice(bytes);
        }

        fn record(&self, event: MemEvent) {
            self.events.lock().unwrap().push(event);
        }
    }

    impl MmioBackend for SharedMem {
        fn len(&self) -> usize {
            self.data.lock().unwrap().len()
        }

        fn read8(&self, offset: usize) -> Result<u8, AccessError> {
            if offset + 1 > self.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            let value = self.read_u8(offset);
            self.record(MemEvent {
                write: false,
                offset,
                width: 1,
                value: u64::from(value),
            });
            Ok(value)
        }

        fn read16(&self, offset: usize) -> Result<u16, AccessError> {
            if offset + 2 > self.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            let value = self.read_u16(offset);
            self.record(MemEvent {
                write: false,
                offset,
                width: 2,
                value: u64::from(value),
            });
            Ok(value)
        }

        fn read32(&self, offset: usize) -> Result<u32, AccessError> {
            if offset + 4 > self.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            let value = self.read_u32(offset);
            self.record(MemEvent {
                write: false,
                offset,
                width: 4,
                value: u64::from(value),
            });
            Ok(value)
        }

        fn write8(&self, offset: usize, value: u8) -> Result<(), AccessError> {
            if offset + 1 > self.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            self.write_u8(offset, value);
            self.record(MemEvent {
                write: true,
                offset,
                width: 1,
                value: u64::from(value),
            });
            Ok(())
        }

        fn write16(&self, offset: usize, value: u16) -> Result<(), AccessError> {
            if offset + 2 > self.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            self.write_u16(offset, value);
            self.record(MemEvent {
                write: true,
                offset,
                width: 2,
                value: u64::from(value),
            });
            Ok(())
        }

        fn write32(&self, offset: usize, value: u32) -> Result<(), AccessError> {
            if offset + 4 > self.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            self.write_u32(offset, value);
            self.record(MemEvent {
                write: true,
                offset,
                width: 4,
                value: u64::from(value),
            });
            Ok(())
        }
    }

    pub(crate) fn write_v2_header(mem: &SharedMem) {
        let base = IPC_RAM_OFFSET;
        mem.write_u64(base + HDR_MAGIC as usize, IPC_MAGIC);
        mem.write_u64(base + HDR_VERSION as usize, IPC_VERSION);
        mem.write_u64(
            base + HDR_RING_SPEC as usize,
            SLOT_COUNT as u64 | ((SLOT_SIZE as u64) << 32),
        );
        mem.write_u64(base + HDR_H2F_REQ_OFFSET as usize, H2F_REQ_OFFSET);
        mem.write_u64(base + HDR_F2H_RSP_OFFSET as usize, F2H_RSP_OFFSET);
        mem.write_u64(base + HDR_F2H_REQ_OFFSET as usize, F2H_REQ_OFFSET);
        mem.write_u64(base + HDR_H2F_RSP_OFFSET as usize, H2F_RSP_OFFSET);
        mem.write_u64(base + HDR_KERNEL_RX_COUNT as usize, 0);
        mem.write_u64(base + HDR_KERNEL_TX_COUNT as usize, 0);
        mem.write_u64(base + HDR_KERNEL_ERR_COUNT as usize, 0);
        mem.write_u64(base + HDR_DROPPED_EVENTS as usize, 0);
        mem.write_u64(base + HDR_LATE_RSP_COUNT as usize, 0);
    }

    #[derive(Debug, Clone, PartialEq, Eq)]
    pub(crate) struct RawSlot {
        pub owner: u32,
        pub flags: u32,
        pub ring_seq: u32,
        pub corr_id: u32,
        pub opcode: u16,
        pub kind: u8,
        pub status: u16,
        pub payload_len: u16,
        pub reserved1: u64,
        pub payload: Vec<u8>,
    }

    fn slot_ram_offset(ring_offset: u64, slot_idx: usize) -> usize {
        IPC_RAM_OFFSET + ring_offset as usize + slot_idx * SLOT_SIZE
    }

    pub(crate) fn raw_read_slot(mem: &SharedMem, ring_offset: u64, slot_idx: usize) -> RawSlot {
        let base = slot_ram_offset(ring_offset, slot_idx);
        let owner = mem.read_u32(base + SLOT_OWNER as usize);
        let flags = mem.read_u32(base + SLOT_FLAGS as usize);
        let ring_seq = mem.read_u32(base + SLOT_RING_SEQ as usize);
        let corr_id = mem.read_u32(base + SLOT_CORR_ID as usize);
        let op_kind = mem.read_u32(base + SLOT_OP_KIND as usize);
        let status_len = mem.read_u32(base + SLOT_STATUS_LEN as usize);
        let reserved1 = mem.read_u64(base + SLOT_RESERVED1 as usize);
        let payload_len = (status_len >> 16) as u16;
        let payload_bytes = (payload_len as usize).min(MAX_PAYLOAD_LEN);
        let payload = mem.read_bytes(base + SLOT_PAYLOAD as usize, payload_bytes);
        RawSlot {
            owner,
            flags,
            ring_seq,
            corr_id,
            opcode: (op_kind & 0xFFFF) as u16,
            kind: ((op_kind >> 16) & 0xFF) as u8,
            status: (status_len & 0xFFFF) as u16,
            payload_len,
            reserved1,
            payload,
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub(crate) fn raw_write_slot(
        mem: &SharedMem,
        ring_offset: u64,
        slot_idx: usize,
        ring_seq: u32,
        corr_id: u32,
        opcode: u16,
        kind: u8,
        status: u16,
        payload: &[u8],
    ) {
        raw_write_slot_with_claimed_len(
            mem,
            ring_offset,
            slot_idx,
            ring_seq,
            corr_id,
            opcode,
            kind,
            status,
            payload.len() as u16,
            payload,
        );
    }

    #[allow(clippy::too_many_arguments)]
    pub(crate) fn raw_write_slot_with_claimed_len(
        mem: &SharedMem,
        ring_offset: u64,
        slot_idx: usize,
        ring_seq: u32,
        corr_id: u32,
        opcode: u16,
        kind: u8,
        status: u16,
        claimed_len: u16,
        payload: &[u8],
    ) {
        let base = slot_ram_offset(ring_offset, slot_idx);
        assert_eq!(mem.read_u32(base + SLOT_OWNER as usize), OWNER_FREE);
        mem.write_u32(base + SLOT_FLAGS as usize, 0);
        mem.write_u32(base + SLOT_RING_SEQ as usize, ring_seq);
        mem.write_u32(base + SLOT_CORR_ID as usize, corr_id);
        mem.write_u32(
            base + SLOT_OP_KIND as usize,
            u32::from(opcode) | (u32::from(kind) << 16),
        );
        mem.write_u32(
            base + SLOT_STATUS_LEN as usize,
            u32::from(status) | (u32::from(claimed_len) << 16),
        );
        mem.write_u64(base + SLOT_RESERVED1 as usize, 0);
        if !payload.is_empty() {
            assert!(payload.len() <= MAX_PAYLOAD_LEN);
            mem.write_bytes(base + SLOT_PAYLOAD as usize, payload);
        }
        mem.write_u32(base + SLOT_OWNER as usize, OWNER_READY);
    }

    pub(crate) fn raw_free_slot(mem: &SharedMem, ring_offset: u64, slot_idx: usize) {
        let base = slot_ram_offset(ring_offset, slot_idx);
        mem.write_u32(base + SLOT_OWNER as usize, OWNER_FREE);
    }

    pub(crate) fn raw_set_owner(
        mem: &SharedMem,
        ring_offset: u64,
        slot_idx: usize,
        owner: u32,
    ) {
        let base = slot_ram_offset(ring_offset, slot_idx);
        mem.write_u32(base + SLOT_OWNER as usize, owner);
    }

    pub(crate) fn slot_owner_offset(ring_offset: u64, slot_idx: usize) -> usize {
        slot_ram_offset(ring_offset, slot_idx) + SLOT_OWNER as usize
    }

    #[derive(Debug, Default)]
    struct MockMailboxState {
        regs: Vec<u8>,
        pending: bool,
        overrun: bool,
        ack_error: bool,
        pending_seq: u64,
        doorbell_count: u64,
        latched_cmd: u64,
        latched_seq: u64,
        hps_notify_pending: bool,
        hps_notify_count: u32,
    }

    #[derive(Debug, Clone)]
    pub(crate) struct MockMailbox {
        inner: Arc<Mutex<MockMailboxState>>,
    }

    impl MockMailbox {
        pub(crate) fn new() -> Self {
            let mut regs = vec![0u8; platform::MAILBOX_CORE_SPAN as usize];
            regs[0..8].copy_from_slice(&platform::MBOX_ID_VALUE.to_le_bytes());
            regs[8..16].copy_from_slice(&platform::MBOX_CAPS_VALUE.to_le_bytes());
            Self {
                inner: Arc::new(Mutex::new(MockMailboxState {
                    regs,
                    ..MockMailboxState::default()
                })),
            }
        }

        pub(crate) fn mmio(&self) -> Mmio {
            Mmio::from_backend(Arc::new(self.clone()) as Arc<dyn MmioBackend + Send + Sync>)
        }

        fn reg_u32(state: &MockMailboxState, offset: usize) -> u32 {
            u32::from_le_bytes(state.regs[offset..offset + 4].try_into().unwrap())
        }

        fn set_reg_u32(state: &mut MockMailboxState, offset: usize, value: u32) {
            state.regs[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
        }

        pub(crate) fn pending(&self) -> bool {
            self.inner.lock().unwrap().pending
        }

        pub(crate) fn overrun(&self) -> bool {
            self.inner.lock().unwrap().overrun
        }

        pub(crate) fn ack_error(&self) -> bool {
            self.inner.lock().unwrap().ack_error
        }

        pub(crate) fn doorbell_count(&self) -> u64 {
            self.inner.lock().unwrap().doorbell_count
        }

        pub(crate) fn kernel_ack_doorbell(&self) -> Option<(u64, u64)> {
            let mut state = self.inner.lock().unwrap();
            if !state.pending {
                return None;
            }
            state.pending = false;
            Some((state.latched_cmd, state.latched_seq))
        }

        pub(crate) fn kernel_notify_hps(&self) {
            let mut state = self.inner.lock().unwrap();
            state.hps_notify_pending = true;
            state.hps_notify_count = state.hps_notify_count.wrapping_add(1);
        }

        pub(crate) fn hps_notify_pending(&self) -> bool {
            self.inner.lock().unwrap().hps_notify_pending
        }

        pub(crate) fn hps_notify_count(&self) -> u32 {
            self.inner.lock().unwrap().hps_notify_count
        }
    }

    impl MmioBackend for MockMailbox {
        fn len(&self) -> usize {
            self.inner.lock().unwrap().regs.len()
        }

        fn read8(&self, offset: usize) -> Result<u8, AccessError> {
            let state = self.inner.lock().unwrap();
            if offset >= state.regs.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            Ok(state.regs[offset])
        }

        fn read16(&self, offset: usize) -> Result<u16, AccessError> {
            let word = self.read32(offset & !3)?;
            let shift = (offset & 3) * 8;
            Ok((word >> shift) as u16)
        }

        fn read32(&self, offset: usize) -> Result<u32, AccessError> {
            let state = self.inner.lock().unwrap();
            if offset + 4 > state.regs.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            let value = match offset {
                0x38 => {
                    let mut raw = 0u32;
                    if state.pending {
                        raw |= 1 << platform::MBOX_IRQ_PENDING_BIT;
                    }
                    if state.overrun {
                        raw |= 1 << platform::MBOX_IRQ_OVERRUN_BIT;
                    }
                    if state.ack_error {
                        raw |= 1 << platform::MBOX_IRQ_ACK_ERROR_BIT;
                    }
                    raw
                }
                0x3C => state.pending_seq as u32,
                0x50 => state.doorbell_count as u32,
                0x54 => (state.doorbell_count >> 32) as u32,
                0x58 => u32::from(state.hps_notify_pending),
                0x5C => state.hps_notify_count,
                _ => Self::reg_u32(&state, offset),
            };
            Ok(value)
        }

        fn write8(&self, offset: usize, value: u8) -> Result<(), AccessError> {
            let mut state = self.inner.lock().unwrap();
            if offset >= state.regs.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            state.regs[offset] = value;
            Ok(())
        }

        fn write16(&self, offset: usize, value: u16) -> Result<(), AccessError> {
            let mut state = self.inner.lock().unwrap();
            if offset + 2 > state.regs.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            state.regs[offset..offset + 2].copy_from_slice(&value.to_le_bytes());
            Ok(())
        }

        fn write32(&self, offset: usize, value: u32) -> Result<(), AccessError> {
            let mut state = self.inner.lock().unwrap();
            if offset + 4 > state.regs.len() {
                return Err(AccessError::AccessOutOfBounds);
            }
            match offset {
                0x30 if value != 0 => {
                    if state.pending {
                        state.overrun = true;
                    } else {
                        let req_meta_lo = Self::reg_u32(&state, 0x28);
                        let req_meta_hi = Self::reg_u32(&state, 0x2C);
                        let cmd = u64::from(req_meta_lo & 0xFF);
                        let seq = u64::from(req_meta_hi);
                        state.pending = true;
                        state.pending_seq = seq;
                        state.latched_cmd = cmd;
                        state.latched_seq = seq;
                        state.doorbell_count += 1;
                    }
                }
                0x40 | 0x44 => {
                    if offset == 0x44 {
                        let seq = u64::from(value);
                        if seq != state.pending_seq {
                            state.ack_error = true;
                        } else if state.pending {
                            state.pending = false;
                        }
                    }
                    Self::set_reg_u32(&mut state, offset, value);
                }
                0x58 => {
                    // Core->HPS notify set is emulated by `kernel_notify_hps`;
                    // HPS writes are W1C on bit 0.
                    if value & 1 != 0 {
                        state.hps_notify_pending = false;
                    }
                }
                _ => Self::set_reg_u32(&mut state, offset, value),
            }
            Ok(())
        }
    }

    #[derive(Debug, Default)]
    struct MockIrqState {
        notify: Notify,
        armed: AtomicBool,
        count: AtomicU32,
    }

    #[derive(Debug, Clone, Default)]
    pub(crate) struct MockAsyncIrqWaiter {
        inner: Arc<MockIrqState>,
    }

    impl MockAsyncIrqWaiter {
        pub(crate) fn new() -> Self {
            Self::default()
        }

        pub(crate) fn signal_irq(&self) {
            self.inner.count.fetch_add(1, Ordering::AcqRel);
            self.inner.notify.notify_one();
        }
    }

    impl AsyncIrqWaiter for MockAsyncIrqWaiter {
        fn enable(&self) -> Result<(), UioError> {
            self.inner.armed.store(true, Ordering::Release);
            Ok(())
        }

        fn disable(&self) -> Result<(), UioError> {
            self.inner.armed.store(false, Ordering::Release);
            Ok(())
        }

        fn wait_irq(&self, timeout: Duration) -> BoxFuture<'_, Result<u32, UioError>> {
            Box::pin(async move {
                if !self.inner.armed.load(Ordering::Acquire) {
                    self.inner.armed.store(true, Ordering::Release);
                }
                match tokio::time::timeout(timeout, self.inner.notify.notified()).await {
                    Ok(()) => {
                        self.inner.armed.store(false, Ordering::Release);
                        Ok(self.inner.count.load(Ordering::Acquire))
                    }
                    Err(_) => Err(UioError::IrqTimeout),
                }
            })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::test_support::*;
    use super::*;
    use crate::error::IpcError;
    use crate::protocol::bram::Bram;
    use crate::protocol::mailbox::Mailbox;

    fn fixture() -> (SharedMem, MockMailbox, IpcTransport) {
        let mem = SharedMem::new(RAM_LEN);
        write_v2_header(&mem);
        let mbox = MockMailbox::new();
        let bram = Bram::from_mmio(mem.mmio());
        let mailbox = Mailbox::from_mmio(mbox.mmio());
        let transport = IpcTransport::attach(bram, mailbox).expect("valid v2 header");
        (mem, mbox, transport)
    }

    #[test]
    fn attach_detects_uninitialized_v1_v2_and_bad_metadata() {
        let mem = SharedMem::new(RAM_LEN);
        let mbox = MockMailbox::new();
        let make = || {
            let bram = Bram::from_mmio(mem.mmio());
            let mailbox = Mailbox::from_mmio(mbox.mmio());
            IpcTransport::new(bram, mailbox)
        };

        // Fresh BRAM: magic is zero.
        let transport = make();
        assert!(matches!(
            transport.probe_kernel_version(),
            Err(IpcError::Uninitialized)
        ));
        assert!(matches!(
            IpcTransport::attach(
                Bram::from_mmio(mem.mmio()),
                Mailbox::from_mmio(mbox.mmio())
            ),
            Err(IpcError::Uninitialized)
        ));

        // Legacy v1 header: same magic, version 1, 64 B header.
        mem.write_u64(IPC_RAM_OFFSET, IPC_MAGIC);
        mem.write_u64(IPC_RAM_OFFSET + 8, 1);
        let transport = make();
        assert_eq!(transport.probe_kernel_version().unwrap(), KernelIpcVersion::V1);
        let err = IpcTransport::attach(
            Bram::from_mmio(mem.mmio()),
            Mailbox::from_mmio(mbox.mmio()),
        )
        .unwrap_err();
        assert!(matches!(err, IpcError::UnsupportedVersion(1)));
        assert!(err.to_string().contains("legacy IPC v1"));

        // Invalid magic is distinct from uninitialized.
        mem.write_u64(IPC_RAM_OFFSET, 0xDEAD_BEEF_CAFE_BABE);
        let err = make().probe_kernel_version().unwrap_err();
        assert!(matches!(err, IpcError::InvalidMagic { .. }));

        // Valid magic/version but wrong ring offset is rejected by attach.
        write_v2_header(&mem);
        mem.write_u64(IPC_RAM_OFFSET + HDR_F2H_REQ_OFFSET as usize, 0x9999);
        let err = IpcTransport::attach(
            Bram::from_mmio(mem.mmio()),
            Mailbox::from_mmio(mbox.mmio()),
        )
        .unwrap_err();
        assert!(matches!(err, IpcError::InvalidHeader(_)));

        // Restore the valid v2 geometry and confirm full validation + counters.
        write_v2_header(&mem);
        let transport = IpcTransport::attach(
            Bram::from_mmio(mem.mmio()),
            Mailbox::from_mmio(mbox.mmio()),
        )
        .unwrap();
        assert_eq!(transport.probe_kernel_version().unwrap(), KernelIpcVersion::V2);
        let header = transport.validate_header().unwrap();
        assert_eq!(header.magic, IPC_MAGIC);
        assert_eq!(header.version, IPC_VERSION);
        assert_eq!(header.slot_count(), 8);
        assert_eq!(header.slot_size(), 256);
        assert_eq!(
            transport.read_counters().unwrap(),
            IpcCounters::default()
        );
    }

    #[test]
    fn push_h2f_req_encodes_wire_fields_and_publishes_owner_last_32bit() {
        let (mem, _mbox, mut transport) = fixture();
        mem.clear_events();

        let seq = transport
            .try_push_h2f_req(OP_ECHO, 0x1234_5678, b"abcd")
            .unwrap();
        assert_eq!(seq, Some(1));

        let slot = raw_read_slot(&mem, H2F_REQ_OFFSET, 0);
        assert_eq!(slot.owner, OWNER_READY);
        assert_eq!(slot.flags, 0);
        assert_eq!(slot.ring_seq, 1);
        assert_eq!(slot.corr_id, 0x1234_5678);
        assert_eq!(slot.opcode, OP_ECHO);
        assert_eq!(slot.kind, KIND_REQUEST);
        assert_eq!(slot.status, STATUS_OK);
        assert_eq!(slot.payload_len, 4);
        assert_eq!(slot.reserved1, 0);
        assert_eq!(slot.payload, b"abcd");

        let events = mem.events();
        // Owner was checked with a 32-bit read first.
        assert_eq!(
            events.first().unwrap().offset,
            slot_owner_offset(H2F_REQ_OFFSET, 0)
        );
        assert!(!events[0].write);
        assert_eq!(events[0].width, 4);
        // Every write is 32-bit; owner READY is the very last access.
        let writes: Vec<_> = events.iter().filter(|event| event.write).collect();
        assert!(writes.iter().all(|event| event.width == 4));
        let last = events.last().unwrap();
        assert!(last.write);
        assert_eq!(last.width, 4);
        assert_eq!(last.offset, slot_owner_offset(H2F_REQ_OFFSET, 0));
        assert_eq!(last.value, u64::from(OWNER_READY));

        // Second push advances slot index and ring_seq; h2f_rsp has its own
        // cursor/sequence starting at 1 and Response kind/status encoding.
        assert_eq!(
            transport
                .try_push_h2f_req(OP_PING, 2, &[])
                .unwrap(),
            Some(2)
        );
        let slot1 = raw_read_slot(&mem, H2F_REQ_OFFSET, 1);
        assert_eq!(slot1.ring_seq, 2);
        assert_eq!(slot1.corr_id, 2);
        assert_eq!(slot1.payload_len, 0);

        assert_eq!(
            transport
                .try_push_h2f_rsp(OP_HOST_ECHO, 77, IpcStatus::Internal, b"xy")
                .unwrap(),
            Some(1)
        );
        let rsp = raw_read_slot(&mem, H2F_RSP_OFFSET, 0);
        assert_eq!(rsp.ring_seq, 1);
        assert_eq!(rsp.corr_id, 77);
        assert_eq!(rsp.opcode, OP_HOST_ECHO);
        assert_eq!(rsp.kind, KIND_RESPONSE);
        assert_eq!(rsp.status, STATUS_INTERNAL);
        assert_eq!(rsp.payload, b"xy");
    }

    #[test]
    fn push_backpressure_payload_limit_and_ring_wrap() {
        let (mem, _mbox, mut transport) = fixture();
        for i in 0..SLOT_COUNT {
            assert_eq!(
                transport
                    .try_push_h2f_req(OP_ECHO, (i + 1) as u32, b"x")
                    .unwrap(),
                Some((i + 1) as u32)
            );
        }
        // Ring is full: non-blocking push returns None without touching slot 0.
        let before = raw_read_slot(&mem, H2F_REQ_OFFSET, 0);
        assert_eq!(transport.try_push_h2f_req(OP_PING, 99, &[]).unwrap(), None);
        assert_eq!(raw_read_slot(&mem, H2F_REQ_OFFSET, 0), before);

        // Free slot 0 as the kernel consumer would; next push wraps to slot 0
        // and continues the monotonic ring_seq (9).
        raw_free_slot(&mem, H2F_REQ_OFFSET, 0);
        assert_eq!(
            transport.try_push_h2f_req(OP_PING, 100, &[]).unwrap(),
            Some(9)
        );
        let wrapped = raw_read_slot(&mem, H2F_REQ_OFFSET, 0);
        assert_eq!(wrapped.ring_seq, 9);
        assert_eq!(wrapped.corr_id, 100);

        // A slot in a non-FREE state is backpressure, not corruption; an
        // impossible owner value is rejected.
        let (mem2, _mbox2, mut transport2) = fixture();
        raw_set_owner(&mem2, H2F_REQ_OFFSET, 0, OWNER_READY);
        assert_eq!(transport2.try_push_h2f_req(OP_PING, 1, &[]).unwrap(), None);
        raw_set_owner(&mem2, H2F_REQ_OFFSET, 0, 7);
        assert!(matches!(
            transport2.try_push_h2f_req(OP_PING, 1, &[]),
            Err(IpcError::InvalidSlot(_))
        ));

        // Capacity and correlation validation happen before any slot write.
        raw_free_slot(&mem2, H2F_REQ_OFFSET, 0);
        let too_large = [0u8; MAX_PAYLOAD_LEN + 1];
        assert!(matches!(
            transport2.try_push_h2f_req(OP_ECHO, 1, &too_large),
            Err(IpcError::PayloadTooLarge { len: 225, max: 224 })
        ));
        assert!(matches!(
            transport2.try_push_h2f_req(OP_ECHO, 0, &[]),
            Err(IpcError::InvalidSlot(_))
        ));
        assert_eq!(raw_read_slot(&mem2, H2F_REQ_OFFSET, 0).owner, OWNER_FREE);
    }

    #[test]
    fn pop_f2h_rsp_decodes_and_frees_owner_last() {
        let (mem, _mbox, mut transport) = fixture();
        raw_write_slot(
            &mem,
            F2H_RSP_OFFSET,
            0,
            1,
            42,
            OP_ECHO,
            KIND_RESPONSE,
            STATUS_OK,
            b"hello",
        );
        mem.clear_events();
        let msg = transport.try_pop_f2h_rsp().unwrap().unwrap();
        assert_eq!(msg.ring_seq, 1);
        assert_eq!(msg.corr_id, 42);
        assert_eq!(msg.opcode, OP_ECHO);
        assert_eq!(msg.kind, MessageKind::Response);
        assert_eq!(msg.status, IpcStatus::Ok);
        assert_eq!(msg.payload, b"hello");

        let events = mem.events();
        // Owner was read as a 32-bit word, and owner FREE is written last.
        let first = events.first().unwrap();
        assert!(!first.write);
        assert_eq!(first.width, 4);
        assert_eq!(first.offset, slot_owner_offset(F2H_RSP_OFFSET, 0));
        let last = events.last().unwrap();
        assert!(last.write);
        assert_eq!(last.width, 4);
        assert_eq!(last.offset, slot_owner_offset(F2H_RSP_OFFSET, 0));
        assert_eq!(last.value, u64::from(OWNER_FREE));
        assert_eq!(raw_read_slot(&mem, F2H_RSP_OFFSET, 0).owner, OWNER_FREE);
        assert_eq!(transport.try_pop_f2h_rsp().unwrap(), None);

        // f2h_req carries Events (corr_id 0) and Requests (nonzero corr_id).
        raw_write_slot(
            &mem,
            F2H_REQ_OFFSET,
            0,
            1,
            0,
            OP_EVT_BOOT_READY,
            KIND_EVENT,
            STATUS_OK,
            &7u64.to_le_bytes(),
        );
        let event = transport.try_pop_f2h_req().unwrap().unwrap();
        assert_eq!(event.kind, MessageKind::Event);
        assert_eq!(event.opcode, OP_EVT_BOOT_READY);
        assert_eq!(event.corr_id, 0);
        assert_eq!(decode_u64(&event.payload, 0), Some(7));

        raw_write_slot(
            &mem,
            F2H_REQ_OFFSET,
            1,
            2,
            77,
            OP_HOST_ECHO,
            KIND_REQUEST,
            STATUS_OK,
            b"req",
        );
        let request = transport.try_pop_f2h_req().unwrap().unwrap();
        assert_eq!(request.kind, MessageKind::Request);
        assert_eq!(request.corr_id, 77);
        assert_eq!(request.payload, b"req");
    }

    #[test]
    fn strict_ring_seq_and_malformed_slots_are_freed_without_stalling_recovery() {
        let (mem, _mbox, mut transport) = fixture();

        // 1. Mismatched ring_seq frees the slot and does not advance expected.
        raw_write_slot(
            &mem,
            F2H_RSP_OFFSET,
            0,
            99,
            7,
            OP_PING,
            KIND_RESPONSE,
            STATUS_OK,
            &[],
        );
        assert!(matches!(
            transport.try_pop_f2h_rsp(),
            Err(IpcError::SequenceMismatch {
                expected: 1,
                actual: 99
            })
        ));
        assert_eq!(raw_read_slot(&mem, F2H_RSP_OFFSET, 0).owner, OWNER_FREE);
        assert_eq!(transport.cursors().f2h_rsp_expected_seq, 1);

        // 2. Matching seq advances expected, even when kind/corr validation fails.
        raw_write_slot(
            &mem,
            F2H_RSP_OFFSET,
            1,
            1,
            7,
            OP_PING,
            KIND_EVENT,
            STATUS_OK,
            &[],
        );
        assert!(matches!(
            transport.try_pop_f2h_rsp(),
            Err(IpcError::InvalidSlot(_))
        ));
        assert_eq!(raw_read_slot(&mem, F2H_RSP_OFFSET, 1).owner, OWNER_FREE);
        assert_eq!(transport.cursors().f2h_rsp_expected_seq, 2);

        raw_write_slot(
            &mem,
            F2H_RSP_OFFSET,
            2,
            2,
            0,
            OP_PING,
            KIND_RESPONSE,
            STATUS_OK,
            &[],
        );
        assert!(matches!(
            transport.try_pop_f2h_rsp(),
            Err(IpcError::InvalidSlot(_))
        ));
        assert_eq!(transport.cursors().f2h_rsp_expected_seq, 3);

        // 3. Option A recovery: a valid slot at the expected seq succeeds.
        raw_write_slot(
            &mem,
            F2H_RSP_OFFSET,
            3,
            3,
            8,
            OP_PING,
            KIND_RESPONSE,
            STATUS_OK,
            &[1, 2, 3],
        );
        let recovered = transport.try_pop_f2h_rsp().unwrap().unwrap();
        assert_eq!(recovered.ring_seq, 3);
        assert_eq!(recovered.corr_id, 8);

        // 4. Oversized claimed payload_len is rejected and still advances seq on
        // a matching ring_seq (slot freed so the channel recovers).
        raw_write_slot_with_claimed_len(
            &mem,
            F2H_REQ_OFFSET,
            0,
            1,
            1,
            OP_HOST_ECHO,
            KIND_REQUEST,
            STATUS_OK,
            225,
            &[],
        );
        assert!(matches!(
            transport.try_pop_f2h_req(),
            Err(IpcError::InvalidSlot(_))
        ));
        assert_eq!(raw_read_slot(&mem, F2H_REQ_OFFSET, 0).owner, OWNER_FREE);
        assert_eq!(transport.cursors().f2h_req_expected_seq, 2);

        // 5. Event with nonzero corr_id and Request with zero corr_id are both
        // rejected while consuming slots in sequence.
        raw_write_slot(
            &mem,
            F2H_REQ_OFFSET,
            1,
            2,
            9,
            OP_EVT_HEARTBEAT,
            KIND_EVENT,
            STATUS_OK,
            &[],
        );
        assert!(matches!(
            transport.try_pop_f2h_req(),
            Err(IpcError::InvalidSlot(_))
        ));
        raw_write_slot(
            &mem,
            F2H_REQ_OFFSET,
            2,
            3,
            0,
            OP_HOST_ECHO,
            KIND_REQUEST,
            STATUS_OK,
            &[],
        );
        assert!(matches!(
            transport.try_pop_f2h_req(),
            Err(IpcError::InvalidSlot(_))
        ));
        assert_eq!(transport.cursors().f2h_req_expected_seq, 4);

        // 6. Stray Response on f2h_req is rejected; valid Request recovers.
        raw_write_slot(
            &mem,
            F2H_REQ_OFFSET,
            3,
            4,
            5,
            OP_PING,
            KIND_RESPONSE,
            STATUS_OK,
            &[],
        );
        assert!(matches!(
            transport.try_pop_f2h_req(),
            Err(IpcError::InvalidSlot(_))
        ));
        raw_write_slot(
            &mem,
            F2H_REQ_OFFSET,
            4,
            5,
            6,
            OP_HOST_GET_TIME,
            KIND_REQUEST,
            STATUS_OK,
            &[],
        );
        let ok = transport.try_pop_f2h_req().unwrap().unwrap();
        assert_eq!(ok.ring_seq, 5);
        assert_eq!(ok.kind, MessageKind::Request);
        assert_eq!(ok.corr_id, 6);
    }

    #[test]
    fn wake_core_if_idle_coalesces_cmd_ipc_without_overrun() {
        let (_mem, mbox, mut transport) = fixture();
        assert_eq!(platform::MBOX_CMD_IPC, 2);
        assert!(!mbox.pending());
        assert!(!mbox.overrun());

        assert!(transport.wake_core_if_idle().unwrap());
        assert!(mbox.pending());
        assert_eq!(mbox.doorbell_count(), 1);
        assert!(!mbox.overrun());
        let staged = transport.mailbox.read_staging().unwrap();
        assert_eq!(staged.cmd, platform::MBOX_CMD_IPC);
        assert_eq!(staged.seq, 1);
        assert_eq!(staged.entry_pc, 0);
        assert_eq!(staged.img_base, 0);
        assert_eq!(staged.img_len, 0);

        // While PENDING is set, wake is coalesced: no staging write, no second
        // doorbell, and no sticky OVERRUN.
        for _ in 0..5 {
            assert!(!transport.wake_core_if_idle().unwrap());
        }
        assert_eq!(mbox.doorbell_count(), 1);
        assert!(!mbox.overrun());
        assert!(!mbox.ack_error());
        assert_eq!(
            transport.mailbox.read_staging().unwrap().seq,
            1
        );

        // Kernel acknowledges the latched sequence; the next wake rings again
        // with the next doorbell sequence.
        assert_eq!(
            mbox.kernel_ack_doorbell(),
            Some((platform::MBOX_CMD_IPC, 1))
        );
        assert!(transport.wake_core_if_idle().unwrap());
        assert_eq!(mbox.doorbell_count(), 2);
        assert!(!mbox.overrun());
        assert_eq!(
            transport.mailbox.read_staging().unwrap().seq,
            2
        );
        assert_eq!(
            mbox.kernel_ack_doorbell(),
            Some((platform::MBOX_CMD_IPC, 2))
        );
        assert!(!mbox.overrun());
        assert!(!mbox.ack_error());
    }

    #[test]
    fn payload_decoders_validate_lengths() {
        let stats = KernelStats {
            uptime_ticks: 1,
            heartbeat_count: 2,
            heap_used: 3,
            heap_remaining: 4,
            wfi_wakes: 5,
            uart_rx_total: 6,
        };
        let mut raw = Vec::new();
        for value in [
            stats.uptime_ticks,
            stats.heartbeat_count,
            stats.heap_used,
            stats.heap_remaining,
            stats.wfi_wakes,
            stats.uart_rx_total,
        ] {
            raw.extend_from_slice(&value.to_le_bytes());
        }
        assert_eq!(KernelStats::decode(&raw), Some(stats));
        assert_eq!(KernelStats::decode(&raw[..47]), None);

        let mut done_raw = Vec::new();
        done_raw.extend_from_slice(&55u32.to_le_bytes());
        done_raw.extend_from_slice(&HOST_CALL_OK.to_le_bytes());
        done_raw.extend_from_slice(&0u16.to_le_bytes());
        done_raw.extend_from_slice(&4u32.to_le_bytes());
        done_raw.extend_from_slice(b"data");
        let done = HostCallDone::decode(&done_raw).unwrap();
        assert_eq!(done.corr_id, 55);
        assert_eq!(done.outcome, HOST_CALL_OK);
        assert_eq!(done.data, b"data");
        assert!(HostCallDone::decode(&done_raw[..11]).is_none());
        // Claimed data_len larger than actual payload is rejected.
        let mut truncated = done_raw.clone();
        truncated.truncate(14);
        assert!(HostCallDone::decode(&truncated).is_none());
    }
}
