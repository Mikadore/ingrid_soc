//! Binary IPC client for the Verilator HPS fabric simulator (`sim/verilator/`).
//!
//! Wire format (all integers little-endian, framed over `AF_UNIX` `SOCK_STREAM`):
//! - Request: 32-byte header (`magic`, `version`, `opcode`, `space`,
//!   `width_or_len`, `arg0`, `arg1`) + optional payload (`width_or_len` bytes).
//! - Response: 24-byte header (`magic`, `status`, `reserved`, `data_len`,
//!   `extra`, `value`) + optional payload (`data_len` bytes).

use std::fmt;
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use crate::error::BackendError;

pub const SIM_MAGIC: u32 = 0x4953_494D; // "ISIM"
pub const SIM_PROTOCOL_VERSION: u16 = 1;
pub const REQUEST_HEADER_LEN: usize = 32;
pub const RESPONSE_HEADER_LEN: usize = 24;
pub const MAX_IPC_PAYLOAD_LEN: usize = 4 * 1024 * 1024;

/// Target HPS-facing address space for `READ` / `WRITE` opcodes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u32)]
pub enum SimSpace {
    Bram = 0,
    Mbox = 1,
    Bringup = 2,
    Ddr = 3,
    CacheCtrl = 4,
}

impl SimSpace {
    pub fn from_u32(raw: u32) -> Option<Self> {
        match raw {
            0 => Some(SimSpace::Bram),
            1 => Some(SimSpace::Mbox),
            2 => Some(SimSpace::Bringup),
            3 => Some(SimSpace::Ddr),
            4 => Some(SimSpace::CacheCtrl),
            _ => None,
        }
    }
}

/// Simulator IPC opcodes shared byte-for-byte with `sim/verilator/sim_protocol.hpp`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u16)]
pub enum SimOpcode {
    Ping = 1,
    Read = 2,
    Write = 3,
    StepNs = 4,
    GetTimeNs = 5,
    IrqOpen = 6,
    IrqSetEnable = 7,
    IrqWait = 8,
    IrqInfo = 9,
    SetIrqAvailable = 10,
    Reset = 11,
    LoadBram = 12,
    UartTakeTx = 13,
    UartPushRx = 14,
    DbgReadReg = 15,
    Shutdown = 16,
    LoadDdr = 17,
    ReadDdr = 18,
    SetDdrConfig = 19,
    GetDdrStats = 20,
    /// Spike tandem lockstep progress/mismatch counters (additive query).
    /// Always succeeds; baselines built without `INGRID_SIM_COSIM` report
    /// `active = false` and zero counters.
    GetCosimStats = 21,
}

impl SimOpcode {
    pub fn from_u16(raw: u16) -> Option<Self> {
        match raw {
            1 => Some(SimOpcode::Ping),
            2 => Some(SimOpcode::Read),
            3 => Some(SimOpcode::Write),
            4 => Some(SimOpcode::StepNs),
            5 => Some(SimOpcode::GetTimeNs),
            6 => Some(SimOpcode::IrqOpen),
            7 => Some(SimOpcode::IrqSetEnable),
            8 => Some(SimOpcode::IrqWait),
            9 => Some(SimOpcode::IrqInfo),
            10 => Some(SimOpcode::SetIrqAvailable),
            11 => Some(SimOpcode::Reset),
            12 => Some(SimOpcode::LoadBram),
            13 => Some(SimOpcode::UartTakeTx),
            14 => Some(SimOpcode::UartPushRx),
            15 => Some(SimOpcode::DbgReadReg),
            16 => Some(SimOpcode::Shutdown),
            17 => Some(SimOpcode::LoadDdr),
            18 => Some(SimOpcode::ReadDdr),
            19 => Some(SimOpcode::SetDdrConfig),
            20 => Some(SimOpcode::GetDdrStats),
            21 => Some(SimOpcode::GetCosimStats),
            _ => None,
        }
    }
}

/// Response status codes shared byte-for-byte with `sim/verilator/sim_protocol.hpp`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u16)]
pub enum SimStatus {
    Ok = 0,
    InvalidArg = 1,
    OutOfBounds = 2,
    IrqTimeout = 3,
    IrqNotAvailable = 4,
    InternalError = 5,
}

impl SimStatus {
    pub fn from_u16(raw: u16) -> Option<Self> {
        match raw {
            0 => Some(SimStatus::Ok),
            1 => Some(SimStatus::InvalidArg),
            2 => Some(SimStatus::OutOfBounds),
            3 => Some(SimStatus::IrqTimeout),
            4 => Some(SimStatus::IrqNotAvailable),
            5 => Some(SimStatus::InternalError),
            _ => None,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            SimStatus::Ok => "OK",
            SimStatus::InvalidArg => "INVALID_ARG",
            SimStatus::OutOfBounds => "OUT_OF_BOUNDS",
            SimStatus::IrqTimeout => "IRQ_TIMEOUT",
            SimStatus::IrqNotAvailable => "IRQ_NOT_AVAILABLE",
            SimStatus::InternalError => "INTERNAL_ERROR",
        }
    }
}

/// Fixed 32-byte little-endian request header.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RequestHeader {
    pub magic: u32,
    pub version: u16,
    pub opcode: u16,
    pub space: u32,
    pub width_or_len: u32,
    pub arg0: u64,
    pub arg1: u64,
}

impl RequestHeader {
    pub fn new(opcode: SimOpcode) -> Self {
        Self {
            magic: SIM_MAGIC,
            version: SIM_PROTOCOL_VERSION,
            opcode: opcode as u16,
            space: 0,
            width_or_len: 0,
            arg0: 0,
            arg1: 0,
        }
    }

    pub fn encode(&self) -> [u8; REQUEST_HEADER_LEN] {
        let mut buf = [0u8; REQUEST_HEADER_LEN];
        buf[0..4].copy_from_slice(&self.magic.to_le_bytes());
        buf[4..6].copy_from_slice(&self.version.to_le_bytes());
        buf[6..8].copy_from_slice(&self.opcode.to_le_bytes());
        buf[8..12].copy_from_slice(&self.space.to_le_bytes());
        buf[12..16].copy_from_slice(&self.width_or_len.to_le_bytes());
        buf[16..24].copy_from_slice(&self.arg0.to_le_bytes());
        buf[24..32].copy_from_slice(&self.arg1.to_le_bytes());
        buf
    }

    pub fn decode(buf: &[u8; REQUEST_HEADER_LEN]) -> Self {
        Self {
            magic: u32::from_le_bytes([buf[0], buf[1], buf[2], buf[3]]),
            version: u16::from_le_bytes([buf[4], buf[5]]),
            opcode: u16::from_le_bytes([buf[6], buf[7]]),
            space: u32::from_le_bytes([buf[8], buf[9], buf[10], buf[11]]),
            width_or_len: u32::from_le_bytes([buf[12], buf[13], buf[14], buf[15]]),
            arg0: u64::from_le_bytes([
                buf[16], buf[17], buf[18], buf[19], buf[20], buf[21], buf[22], buf[23],
            ]),
            arg1: u64::from_le_bytes([
                buf[24], buf[25], buf[26], buf[27], buf[28], buf[29], buf[30], buf[31],
            ]),
        }
    }
}

/// Fixed 24-byte little-endian response header.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ResponseHeader {
    pub magic: u32,
    pub status: u16,
    pub reserved: u16,
    pub data_len: u32,
    pub extra: u32,
    pub value: u64,
}

impl ResponseHeader {
    pub fn ok(value: u64, extra: u32, data_len: u32) -> Self {
        Self {
            magic: SIM_MAGIC,
            status: SimStatus::Ok as u16,
            reserved: 0,
            data_len,
            extra,
            value,
        }
    }

    pub fn error(status: SimStatus) -> Self {
        Self {
            magic: SIM_MAGIC,
            status: status as u16,
            reserved: 0,
            data_len: 0,
            extra: 0,
            value: 0,
        }
    }

    pub fn encode(&self) -> [u8; RESPONSE_HEADER_LEN] {
        let mut buf = [0u8; RESPONSE_HEADER_LEN];
        buf[0..4].copy_from_slice(&self.magic.to_le_bytes());
        buf[4..6].copy_from_slice(&self.status.to_le_bytes());
        buf[6..8].copy_from_slice(&self.reserved.to_le_bytes());
        buf[8..12].copy_from_slice(&self.data_len.to_le_bytes());
        buf[12..16].copy_from_slice(&self.extra.to_le_bytes());
        buf[16..24].copy_from_slice(&self.value.to_le_bytes());
        buf
    }

    pub fn decode(buf: &[u8; RESPONSE_HEADER_LEN]) -> Self {
        Self {
            magic: u32::from_le_bytes([buf[0], buf[1], buf[2], buf[3]]),
            status: u16::from_le_bytes([buf[4], buf[5]]),
            reserved: u16::from_le_bytes([buf[6], buf[7]]),
            data_len: u32::from_le_bytes([buf[8], buf[9], buf[10], buf[11]]),
            extra: u32::from_le_bytes([buf[12], buf[13], buf[14], buf[15]]),
            value: u64::from_le_bytes([
                buf[16], buf[17], buf[18], buf[19], buf[20], buf[21], buf[22], buf[23],
            ]),
        }
    }

    pub fn decoded_status(&self) -> Result<SimStatus, BackendError> {
        SimStatus::from_u16(self.status).ok_or_else(|| {
            BackendError::SimProtocol(format!("unknown simulator status code {}", self.status))
        })
    }
}

/// Result of `OP_PING`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SimPingInfo {
    pub time_ns: u64,
    pub irq_available: bool,
}

/// Result of `OP_IRQ_OPEN` / `OP_IRQ_INFO`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SimIrqSnapshot {
    pub count: u32,
    pub irq_available: bool,
}

/// Runtime DDR behavioral timing configuration (`OP_SET_DDR_CONFIG`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SimDdrConfig {
    pub wait_cycles: u32,
    pub read_latency: u32,
}

/// Core-side behavioral DDR transaction and protocol-violation counters
/// (`OP_GET_DDR_STATS`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SimDdrStats {
    pub core_reads: u32,
    pub core_writes: u32,
    pub violation_count: u32,
}

/// Spike tandem lockstep co-simulation counters (`OP_GET_COSIM_STATS`).
///
/// `active` is true only when the simulator was built with
/// `INGRID_SIM_COSIM=1`, `--cosim` was passed, and no architectural divergence
/// has been detected.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SimCosimStats {
    pub active: bool,
    pub committed_insns: u64,
    pub traps: u64,
    pub interrupts: u64,
    pub mmio_reads: u64,
    pub mismatches: u32,
}

/// Internal call error separating typed simulator statuses from transport failures.
#[derive(Debug)]
pub enum SimCallError {
    Status(SimStatus),
    Backend(BackendError),
}

impl SimCallError {
    pub fn into_backend_error(self, op_name: &str) -> BackendError {
        match self {
            SimCallError::Status(status) => BackendError::SimProtocol(format!(
                "simulator {op_name} returned status {}",
                status.name()
            )),
            SimCallError::Backend(err) => err,
        }
    }
}

impl From<BackendError> for SimCallError {
    fn from(err: BackendError) -> Self {
        SimCallError::Backend(err)
    }
}

struct SimClientInner {
    socket_path: PathBuf,
    stream: Mutex<UnixStream>,
}

impl fmt::Debug for SimClientInner {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SimClient")
            .field("socket_path", &self.socket_path)
            .finish()
    }
}

/// Thread-safe binary IPC client for the Verilator simulator over `AF_UNIX`.
///
/// Cloning a `SimClient` shares the same underlying `Mutex<UnixStream>`, so
/// BRAM, Mailbox, Bringup, IRQ waiter, and clock operations serialize cleanly
/// over a single connection.
#[derive(Debug, Clone)]
pub struct SimClient {
    inner: Arc<SimClientInner>,
}

impl SimClient {
    /// Connects to a running Verilator simulator listening on `socket_path`.
    pub fn connect(socket_path: impl AsRef<Path>) -> Result<Self, BackendError> {
        let path = socket_path.as_ref().to_path_buf();
        let stream = UnixStream::connect(&path)?;
        Ok(Self {
            inner: Arc::new(SimClientInner {
                socket_path: path,
                stream: Mutex::new(stream),
            }),
        })
    }

    /// Wraps an already-connected `UnixStream` (useful with `UnixStream::pair`
    /// in unit tests).
    pub fn from_stream(stream: UnixStream, label: impl Into<PathBuf>) -> Self {
        Self {
            inner: Arc::new(SimClientInner {
                socket_path: label.into(),
                stream: Mutex::new(stream),
            }),
        }
    }

    pub fn socket_path(&self) -> &Path {
        &self.inner.socket_path
    }

    fn exchange(
        &self,
        req: &RequestHeader,
        payload: &[u8],
    ) -> Result<(ResponseHeader, Vec<u8>), BackendError> {
        let mut stream = self.inner.stream.lock().map_err(|_| {
            BackendError::SimProtocol("simulator IPC stream mutex poisoned".to_string())
        })?;
        let header_bytes = req.encode();
        stream.write_all(&header_bytes)?;
        if !payload.is_empty() {
            stream.write_all(payload)?;
        }
        stream.flush()?;

        let mut resp_buf = [0u8; RESPONSE_HEADER_LEN];
        stream.read_exact(&mut resp_buf)?;
        let resp = ResponseHeader::decode(&resp_buf);
        if resp.magic != SIM_MAGIC {
            return Err(BackendError::SimProtocol(format!(
                "invalid response magic 0x{:08x} (expected 0x{:08x})",
                resp.magic, SIM_MAGIC
            )));
        }
        let data_len = resp.data_len as usize;
        if data_len > MAX_IPC_PAYLOAD_LEN {
            return Err(BackendError::SimProtocol(format!(
                "response payload length {data_len} exceeds safety limit {MAX_IPC_PAYLOAD_LEN}"
            )));
        }
        let mut data = vec![0u8; data_len];
        if data_len > 0 {
            stream.read_exact(&mut data)?;
        }
        Ok((resp, data))
    }

    fn expect_ok(
        &self,
        req: &RequestHeader,
        payload: &[u8],
    ) -> Result<(ResponseHeader, Vec<u8>), SimCallError> {
        let (resp, data) = self.exchange(req, payload)?;
        let status = resp.decoded_status()?;
        if status != SimStatus::Ok {
            return Err(SimCallError::Status(status));
        }
        Ok((resp, data))
    }

    pub fn ping(&self) -> Result<SimPingInfo, BackendError> {
        let req = RequestHeader::new(SimOpcode::Ping);
        let (resp, _) = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("PING"))?;
        Ok(SimPingInfo {
            time_ns: resp.value,
            irq_available: resp.extra != 0,
        })
    }

    pub fn read(
        &self,
        space: SimSpace,
        byte_offset: u64,
        width: u32,
    ) -> Result<u64, SimCallError> {
        let mut req = RequestHeader::new(SimOpcode::Read);
        req.space = space as u32;
        req.width_or_len = width;
        req.arg0 = byte_offset;
        let (resp, _) = self.expect_ok(&req, &[])?;
        Ok(resp.value)
    }

    pub fn write(
        &self,
        space: SimSpace,
        byte_offset: u64,
        width: u32,
        value: u64,
    ) -> Result<(), SimCallError> {
        let mut req = RequestHeader::new(SimOpcode::Write);
        req.space = space as u32;
        req.width_or_len = width;
        req.arg0 = byte_offset;
        req.arg1 = value;
        let _ = self.expect_ok(&req, &[])?;
        Ok(())
    }

    pub fn step_ns(&self, duration_ns: u64) -> Result<u64, BackendError> {
        let mut req = RequestHeader::new(SimOpcode::StepNs);
        req.arg0 = duration_ns;
        let (resp, _) = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("STEP_NS"))?;
        Ok(resp.value)
    }

    pub fn get_time_ns(&self) -> Result<u64, BackendError> {
        let req = RequestHeader::new(SimOpcode::GetTimeNs);
        let (resp, _) = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("GET_TIME_NS"))?;
        Ok(resp.value)
    }

    pub fn irq_open(&self) -> Result<SimIrqSnapshot, BackendError> {
        let req = RequestHeader::new(SimOpcode::IrqOpen);
        let (resp, _) = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("IRQ_OPEN"))?;
        Ok(SimIrqSnapshot {
            count: resp.value as u32,
            irq_available: resp.extra != 0,
        })
    }

    pub fn irq_set_enable(&self, enable: bool) -> Result<(), SimCallError> {
        let mut req = RequestHeader::new(SimOpcode::IrqSetEnable);
        req.space = if enable { 1 } else { 0 };
        let _ = self.expect_ok(&req, &[])?;
        Ok(())
    }

    pub fn irq_wait(&self, last_seen_count: u32, timeout_ns: u64) -> Result<u32, SimCallError> {
        let mut req = RequestHeader::new(SimOpcode::IrqWait);
        req.arg0 = u64::from(last_seen_count);
        req.arg1 = timeout_ns;
        let (resp, _) = self.expect_ok(&req, &[])?;
        Ok(resp.value as u32)
    }

    pub fn irq_info(&self) -> Result<SimIrqSnapshot, BackendError> {
        let req = RequestHeader::new(SimOpcode::IrqInfo);
        let (resp, _) = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("IRQ_INFO"))?;
        Ok(SimIrqSnapshot {
            count: resp.value as u32,
            irq_available: resp.extra != 0,
        })
    }

    pub fn set_irq_available(&self, available: bool) -> Result<(), BackendError> {
        let mut req = RequestHeader::new(SimOpcode::SetIrqAvailable);
        req.space = if available { 1 } else { 0 };
        let _ = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("SET_IRQ_AVAILABLE"))?;
        Ok(())
    }

    pub fn reset(&self, reload_bootloader: bool) -> Result<(), BackendError> {
        let mut req = RequestHeader::new(SimOpcode::Reset);
        req.space = if reload_bootloader { 1 } else { 0 };
        let _ = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("RESET"))?;
        Ok(())
    }

    pub fn load_bram(&self, byte_offset: u64, bytes: &[u8]) -> Result<(), BackendError> {
        let len = u32::try_from(bytes.len()).map_err(|_| {
            BackendError::SimProtocol("LOAD_BRAM payload exceeds u32 length".to_string())
        })?;
        let mut req = RequestHeader::new(SimOpcode::LoadBram);
        req.arg0 = byte_offset;
        req.width_or_len = len;
        let _ = self
            .expect_ok(&req, bytes)
            .map_err(|e| e.into_backend_error("LOAD_BRAM"))?;
        Ok(())
    }

    pub fn uart_take_tx(&self, max_bytes: u32) -> Result<Vec<u8>, BackendError> {
        let mut req = RequestHeader::new(SimOpcode::UartTakeTx);
        req.width_or_len = max_bytes;
        let (_resp, data) = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("UART_TAKE_TX"))?;
        Ok(data)
    }

    pub fn uart_push_rx(&self, bytes: &[u8]) -> Result<(), BackendError> {
        let len = u32::try_from(bytes.len()).map_err(|_| {
            BackendError::SimProtocol("UART_PUSH_RX payload exceeds u32 length".to_string())
        })?;
        let mut req = RequestHeader::new(SimOpcode::UartPushRx);
        req.width_or_len = len;
        let _ = self
            .expect_ok(&req, bytes)
            .map_err(|e| e.into_backend_error("UART_PUSH_RX"))?;
        Ok(())
    }

    pub fn dbg_read_reg(&self, reg_idx: u32) -> Result<u64, BackendError> {
        let mut req = RequestHeader::new(SimOpcode::DbgReadReg);
        req.space = reg_idx;
        let (resp, _) = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("DBG_READ_REG"))?;
        Ok(resp.value)
    }

    pub fn load_ddr(&self, byte_offset: u64, bytes: &[u8]) -> Result<(), SimCallError> {
        const CHUNK_BYTES: usize = 1024 * 1024;
        if bytes.is_empty() {
            let mut req = RequestHeader::new(SimOpcode::LoadDdr);
            req.arg0 = byte_offset;
            req.width_or_len = 0;
            let _ = self.expect_ok(&req, &[])?;
            return Ok(());
        }
        let mut pos = 0usize;
        while pos < bytes.len() {
            let chunk_len = (bytes.len() - pos).min(CHUNK_BYTES);
            let off = byte_offset
                .checked_add(pos as u64)
                .ok_or(SimCallError::Status(SimStatus::OutOfBounds))?;
            let mut req = RequestHeader::new(SimOpcode::LoadDdr);
            req.arg0 = off;
            req.width_or_len = chunk_len as u32;
            let _ = self.expect_ok(&req, &bytes[pos..pos + chunk_len])?;
            pos += chunk_len;
        }
        Ok(())
    }

    pub fn read_ddr(&self, byte_offset: u64, len: usize) -> Result<Vec<u8>, SimCallError> {
        const CHUNK_BYTES: usize = 1024 * 1024;
        if len == 0 {
            let mut req = RequestHeader::new(SimOpcode::ReadDdr);
            req.arg0 = byte_offset;
            req.width_or_len = 0;
            let _ = self.expect_ok(&req, &[])?;
            return Ok(Vec::new());
        }
        let mut out = Vec::with_capacity(len);
        let mut pos = 0usize;
        while pos < len {
            let chunk_len = (len - pos).min(CHUNK_BYTES);
            let off = byte_offset
                .checked_add(pos as u64)
                .ok_or(SimCallError::Status(SimStatus::OutOfBounds))?;
            let mut req = RequestHeader::new(SimOpcode::ReadDdr);
            req.arg0 = off;
            req.width_or_len = chunk_len as u32;
            let (_resp, data) = self.expect_ok(&req, &[])?;
            if data.len() != chunk_len {
                return Err(SimCallError::Backend(BackendError::SimProtocol(format!(
                    "READ_DDR returned {} bytes (expected {chunk_len})",
                    data.len()
                ))));
            }
            out.extend_from_slice(&data);
            pos += chunk_len;
        }
        Ok(out)
    }

    pub fn set_ddr_config(
        &self,
        wait_cycles: u32,
        read_latency: u32,
    ) -> Result<SimDdrConfig, BackendError> {
        let mut req = RequestHeader::new(SimOpcode::SetDdrConfig);
        req.arg0 = u64::from(wait_cycles);
        req.arg1 = u64::from(read_latency);
        let (resp, _) = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("SET_DDR_CONFIG"))?;
        Ok(SimDdrConfig {
            wait_cycles: (resp.value & 0xFFFF_FFFF) as u32,
            read_latency: (resp.value >> 32) as u32,
        })
    }

    pub fn get_ddr_stats(&self, reset_counters: bool) -> Result<SimDdrStats, BackendError> {
        let mut req = RequestHeader::new(SimOpcode::GetDdrStats);
        req.space = if reset_counters { 1 } else { 0 };
        let (resp, _) = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("GET_DDR_STATS"))?;
        Ok(SimDdrStats {
            core_reads: (resp.value & 0xFFFF_FFFF) as u32,
            core_writes: (resp.value >> 32) as u32,
            violation_count: resp.extra,
        })
    }

    /// Spike tandem lockstep counters; also available on baselines that were
    /// built without the co-simulation addon (`active = false`, zeros).
    pub fn get_cosim_stats(&self) -> Result<SimCosimStats, BackendError> {
        let req = RequestHeader::new(SimOpcode::GetCosimStats);
        let (resp, payload) = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("GET_COSIM_STATS"))?;
        let read_u64 = |offset: usize| -> u64 {
            payload
                .get(offset..offset + 8)
                .map(|bytes| u64::from_le_bytes(bytes.try_into().expect("8-byte slice")))
                .unwrap_or(0)
        };
        Ok(SimCosimStats {
            active: resp.reserved & 1 != 0,
            committed_insns: resp.value,
            traps: read_u64(0),
            interrupts: read_u64(8),
            mmio_reads: read_u64(16),
            mismatches: resp.extra,
        })
    }

    pub fn shutdown(&self) -> Result<(), BackendError> {
        let req = RequestHeader::new(SimOpcode::Shutdown);
        let _ = self
            .expect_ok(&req, &[])
            .map_err(|e| e.into_backend_error("SHUTDOWN"))?;
        Ok(())
    }
}
