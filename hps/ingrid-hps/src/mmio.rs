//! Reusable explicit MMIO hardware primitives.

use core::ptr;
use std::fmt;
use std::fs::File;
use std::sync::Arc;

#[cfg(not(any(target_arch = "arm", target_arch = "aarch64")))]
use std::sync::atomic::{Ordering, compiler_fence};

use crate::error::AccessError;

/// Access width selectable by high-level CLI/playground operations.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AccessWidth {
    W8,
    W16,
    W32,
    W64,
}

impl AccessWidth {
    pub fn bytes(self) -> usize {
        match self {
            AccessWidth::W8 => 1,
            AccessWidth::W16 => 2,
            AccessWidth::W32 => 4,
            AccessWidth::W64 => 8,
        }
    }

    /// Alignment required by the explicit accessors. 64-bit helpers require
    /// 4-byte alignment because they are two ordered 32-bit transactions.
    pub fn alignment(self) -> usize {
        match self {
            AccessWidth::W8 => 1,
            AccessWidth::W16 => 2,
            AccessWidth::W32 | AccessWidth::W64 => 4,
        }
    }

    pub fn bits(self) -> u32 {
        match self {
            AccessWidth::W8 => 8,
            AccessWidth::W16 => 16,
            AccessWidth::W32 => 32,
            AccessWidth::W64 => 64,
        }
    }

    pub fn max_value(self) -> u64 {
        match self {
            AccessWidth::W8 => 0xFF,
            AccessWidth::W16 => 0xFFFF,
            AccessWidth::W32 => 0xFFFF_FFFF,
            AccessWidth::W64 => u64::MAX,
        }
    }
}

/// Ordering barrier for MMIO. ARM/ARM64 get a real DMB SY; other hosts get a
/// compiler fence. All accessors use volatile operations so the compiler cannot
/// fuse, split, or elide the intended bus transactions.
#[inline]
pub fn io_barrier() {
    #[cfg(target_arch = "arm")]
    {
        unsafe {
            core::arch::asm!("dmb sy", options(nostack, preserves_flags));
        }
    }
    #[cfg(target_arch = "aarch64")]
    {
        unsafe {
            core::arch::asm!("dmb sy", options(nostack, preserves_flags));
        }
    }
    #[cfg(not(any(target_arch = "arm", target_arch = "aarch64")))]
    {
        compiler_fence(Ordering::SeqCst);
    }
}

/// Owns a live mmap-backed device region. Shared by `MappedMap` and every
/// `Mmio` view cloned from it, so an `Mmio` copy can never outlive the
/// mapping that backs it. `Drop` unmaps only when the last owner disappears.
pub(crate) struct MappingBacking {
    _file: File,
    ptr: *mut u8,
    len: usize,
}

impl MappingBacking {
    pub(crate) fn new(file: File, ptr: *mut u8, len: usize) -> Self {
        Self {
            _file: file,
            ptr,
            len,
        }
    }
}

// SAFETY: `MappingBacking` owns a process-wide mmap region and an open file
// descriptor; both may be used and unmapped from any thread. It performs no
// interior mutation through the raw pointer.
unsafe impl Send for MappingBacking {}
unsafe impl Sync for MappingBacking {}

impl fmt::Debug for MappingBacking {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("MappingBacking")
            .field("ptr", &self.ptr)
            .field("len", &self.len)
            .finish()
    }
}

impl Drop for MappingBacking {
    fn drop(&mut self) {
        if self.len != 0 {
            unsafe {
                libc::munmap(self.ptr as *mut libc::c_void, self.len);
            }
        }
    }
}

#[cfg(test)]
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct AccessEvent {
    pub base: usize,
    pub write: bool,
    pub offset: usize,
    pub width: usize,
    pub value: u64,
}

#[cfg(test)]
#[derive(Debug, Clone, Default)]
pub(crate) struct AccessLog {
    events: Arc<std::sync::Mutex<Vec<AccessEvent>>>,
}

#[cfg(test)]
impl AccessLog {
    pub(crate) fn new() -> Self {
        Self::default()
    }

    pub(crate) fn push(&self, event: AccessEvent) {
        self.events.lock().unwrap().push(event);
    }

    pub(crate) fn events(&self) -> Vec<AccessEvent> {
        self.events.lock().unwrap().clone()
    }
}

#[cfg(test)]
pub(crate) type WriteHook = Arc<dyn Fn(*mut u8, usize, usize, u64) -> bool + Send + Sync>;

/// Custom register/memory transport backing an [`Mmio`] window (for example,
/// the Verilator IPC simulation backend or unit-test stand-ins).
///
/// [`Mmio`] performs bounds checks, natural alignment checks, `io_barrier()`,
/// and non-atomic two-32-bit `read64`/`write64` splitting before invoking
/// these 8/16/32-bit primitives.
pub trait MmioBackend: fmt::Debug + Send + Sync {
    /// Declared region length in bytes.
    fn len(&self) -> usize;

    fn is_empty(&self) -> bool {
        self.len() == 0
    }

    fn read8(&self, offset: usize) -> Result<u8, AccessError>;
    fn read16(&self, offset: usize) -> Result<u16, AccessError>;
    fn read32(&self, offset: usize) -> Result<u32, AccessError>;
    fn write8(&self, offset: usize, value: u8) -> Result<(), AccessError>;
    fn write16(&self, offset: usize, value: u16) -> Result<(), AccessError>;
    fn write32(&self, offset: usize, value: u32) -> Result<(), AccessError>;

    /// Bulk byte write (used for DDR payload staging). Backends may override
    /// with a batched transport transfer (e.g. `OP_LOAD_DDR`); the default
    /// issues ordered 32-bit word stores followed by 8-bit tail stores.
    fn write_bytes(&self, offset: usize, bytes: &[u8]) -> Result<(), AccessError> {
        let mut i = 0usize;
        if offset % 4 == 0 {
            while i + 4 <= bytes.len() {
                let word = u32::from_le_bytes([
                    bytes[i],
                    bytes[i + 1],
                    bytes[i + 2],
                    bytes[i + 3],
                ]);
                self.write32(offset + i, word)?;
                i += 4;
            }
        }
        while i < bytes.len() {
            self.write8(offset + i, bytes[i])?;
            i += 1;
        }
        Ok(())
    }

    /// Bulk byte read (used for DDR readback verification). Backends may
    /// override with a batched transport transfer (e.g. `OP_READ_DDR`); the
    /// default issues ordered 32-bit word loads followed by 8-bit tail loads.
    fn read_bytes(&self, offset: usize, buf: &mut [u8]) -> Result<(), AccessError> {
        let mut i = 0usize;
        if offset % 4 == 0 {
            while i + 4 <= buf.len() {
                let word = self.read32(offset + i)?;
                buf[i..i + 4].copy_from_slice(&word.to_le_bytes());
                i += 4;
            }
        }
        while i < buf.len() {
            buf[i] = self.read8(offset + i)?;
            i += 1;
        }
        Ok(())
    }
}

#[derive(Clone)]
enum MmioInner {
    Mapped {
        base: *mut u8,
        len: usize,
        backing: Option<Arc<MappingBacking>>,
    },
    Custom(Arc<dyn MmioBackend + Send + Sync>),
}

/// Explicit MMIO window over a mapped device region or custom [`MmioBackend`].
///
/// Mapped views issue volatile loads/stores directly at the requested offset;
/// they never use ordinary slice copies for device access. Custom backends
/// (such as the Verilator IPC simulator) receive the exact validated 8/16/32-bit
/// bus transactions through the same frontend. Bounds are checked against the
/// declared resource length and every access must satisfy its natural alignment
/// relative to the device base.
///
/// Views created by the library's UIO mapping path carry shared ownership of
/// the live mapping, so cloning an `Mmio` view (including moving it out of a
/// `Bram`/`Mailbox`) keeps the mapping alive until the last view is dropped.
/// Views constructed with the unsafe `from_raw` constructor instead borrow a
/// caller-managed mapping; its safety contract requires that backing to
/// outlive the view and all its clones.
///
/// 64-bit helpers are deliberately **not atomic**: they issue two ordered
/// 32-bit accesses little-endian (low word at offset, high at offset + 4).
/// Do not use them as a lock-free primitive.
#[derive(Clone)]
pub struct Mmio {
    inner: MmioInner,
    #[cfg(test)]
    access_log: Option<AccessLog>,
    #[cfg(test)]
    write_hook: Option<WriteHook>,
}

// SAFETY: every mapped access is an explicit volatile load/store through a raw
// pointer into a mapping kept alive by the shared backing owner, and custom
// backends are already `Send + Sync`. Moving or sharing an `Mmio` view does
// not create Rust references to the device memory.
unsafe impl Send for Mmio {}
unsafe impl Sync for Mmio {}

impl fmt::Debug for Mmio {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match &self.inner {
            MmioInner::Mapped {
                base,
                len,
                backing,
            } => f
                .debug_struct("Mmio::Mapped")
                .field("base", base)
                .field("len", len)
                .field("mapped", &backing.is_some())
                .finish(),
            MmioInner::Custom(backend) => f
                .debug_struct("Mmio::Custom")
                .field("len", &backend.len())
                .field("backend", backend)
                .finish(),
        }
    }
}

impl Mmio {
    /// Constructs an MMIO view over a caller-owned/mapped region.
    ///
    /// # Safety
    ///
    /// `base` must point to a region that stays live and valid for volatile
    /// reads and writes over `len` bytes for as long as this value or any of
    /// its clones is used. The caller must also ensure `base` has at least
    /// the alignment required by each accessor (4 bytes for 32/64-bit
    /// accesses). Prefer `Bram::open`/`Mailbox::open` or a cloned view from a
    /// `MappedMap`, which keep the mapping alive automatically.
    pub unsafe fn from_raw(base: *mut u8, len: usize) -> Self {
        Self {
            inner: MmioInner::Mapped {
                base,
                len,
                backing: None,
            },
            #[cfg(test)]
            access_log: None,
            #[cfg(test)]
            write_hook: None,
        }
    }

    /// Constructs a view backed by a shared mapping owner.
    ///
    /// # Safety
    ///
    /// `base..base+len` must lie within the mapping owned by `backing` and
    /// satisfy the accessor alignment requirements relative to `base`.
    pub(crate) unsafe fn from_backed(
        base: *mut u8,
        len: usize,
        backing: Arc<MappingBacking>,
    ) -> Self {
        Self {
            inner: MmioInner::Mapped {
                base,
                len,
                backing: Some(backing),
            },
            #[cfg(test)]
            access_log: None,
            #[cfg(test)]
            write_hook: None,
        }
    }

    /// Constructs an MMIO view backed by a custom [`MmioBackend`] (such as the
    /// Verilator IPC simulator or an in-memory behavioral mock).
    pub fn from_backend(backend: Arc<dyn MmioBackend + Send + Sync>) -> Self {
        Self {
            inner: MmioInner::Custom(backend),
            #[cfg(test)]
            access_log: None,
            #[cfg(test)]
            write_hook: None,
        }
    }

    #[cfg(test)]
    pub(crate) fn from_raw_logged(base: *mut u8, len: usize, access_log: AccessLog) -> Self {
        let mut mmio = unsafe { Self::from_raw(base, len) };
        mmio.access_log = Some(access_log);
        mmio
    }

    #[cfg(test)]
    pub(crate) fn with_access_log(mut self, access_log: AccessLog) -> Self {
        self.access_log = Some(access_log);
        self
    }

    #[cfg(test)]
    pub(crate) fn with_write_hook(mut self, hook: WriteHook) -> Self {
        self.write_hook = Some(hook);
        self
    }

    pub fn len(&self) -> usize {
        match &self.inner {
            MmioInner::Mapped { len, .. } => *len,
            MmioInner::Custom(backend) => backend.len(),
        }
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Checks complete range and starting alignment without touching memory.
    pub fn validate_range(
        &self,
        offset: usize,
        length: usize,
        alignment: usize,
    ) -> Result<(), AccessError> {
        if alignment == 0 {
            return Err(AccessError::AccessMisaligned);
        }
        let len = self.len();
        let end = offset
            .checked_add(length)
            .ok_or(AccessError::AccessOutOfBounds)?;
        if offset > len || end > len {
            return Err(AccessError::AccessOutOfBounds);
        }
        if !offset.is_multiple_of(alignment) {
            return Err(AccessError::AccessMisaligned);
        }
        if let MmioInner::Mapped { base, .. } = &self.inner {
            let address = *base as usize;
            if !address.is_multiple_of(alignment) {
                return Err(AccessError::AccessMisaligned);
            }
        }
        Ok(())
    }

    fn check_access(
        &self,
        offset: usize,
        width: usize,
        alignment: usize,
    ) -> Result<(), AccessError> {
        self.validate_range(offset, width, alignment)
    }

    #[cfg(test)]
    fn log_base(&self) -> usize {
        match &self.inner {
            MmioInner::Mapped { base, .. } => *base as usize,
            MmioInner::Custom(_) => 0,
        }
    }

    #[cfg(test)]
    fn record(&self, write: bool, offset: usize, width: usize, value: u64) {
        if let Some(log) = &self.access_log {
            log.push(AccessEvent {
                base: self.log_base(),
                write,
                offset,
                width,
                value,
            });
        }
    }

    #[cfg(not(test))]
    #[inline(always)]
    fn record(&self, _write: bool, _offset: usize, _width: usize, _value: u64) {}

    fn read8_raw(&self, offset: usize) -> Result<u8, AccessError> {
        let value = match &self.inner {
            MmioInner::Mapped { base, .. } => unsafe { ptr::read_volatile(base.add(offset)) },
            MmioInner::Custom(backend) => backend.read8(offset)?,
        };
        io_barrier();
        self.record(false, offset, 1, u64::from(value));
        Ok(value)
    }

    fn read16_raw(&self, offset: usize) -> Result<u16, AccessError> {
        let value = match &self.inner {
            MmioInner::Mapped { base, .. } => unsafe {
                ptr::read_volatile(base.add(offset).cast::<u16>())
            },
            MmioInner::Custom(backend) => backend.read16(offset)?,
        };
        io_barrier();
        self.record(false, offset, 2, u64::from(value));
        Ok(value)
    }

    fn read32_raw(&self, offset: usize) -> Result<u32, AccessError> {
        let value = match &self.inner {
            MmioInner::Mapped { base, .. } => unsafe {
                ptr::read_volatile(base.add(offset).cast::<u32>())
            },
            MmioInner::Custom(backend) => backend.read32(offset)?,
        };
        io_barrier();
        self.record(false, offset, 4, u64::from(value));
        Ok(value)
    }

    fn write8_raw(&self, offset: usize, value: u8) -> Result<(), AccessError> {
        match &self.inner {
            MmioInner::Mapped { base, .. } => unsafe {
                ptr::write_volatile(base.add(offset).cast::<u8>(), value);
            },
            MmioInner::Custom(backend) => backend.write8(offset, value)?,
        }
        io_barrier();
        self.record(true, offset, 1, u64::from(value));
        Ok(())
    }

    fn write16_raw(&self, offset: usize, value: u16) -> Result<(), AccessError> {
        match &self.inner {
            MmioInner::Mapped { base, .. } => unsafe {
                ptr::write_volatile(base.add(offset).cast::<u16>(), value);
            },
            MmioInner::Custom(backend) => backend.write16(offset, value)?,
        }
        io_barrier();
        self.record(true, offset, 2, u64::from(value));
        Ok(())
    }

    fn write32_raw(&self, offset: usize, value: u32) -> Result<(), AccessError> {
        match &self.inner {
            MmioInner::Mapped { base, .. } => {
                #[cfg(test)]
                let handled = self
                    .write_hook
                    .as_ref()
                    .is_some_and(|hook| hook(*base, offset, 4, u64::from(value)));
                #[cfg(not(test))]
                let handled = false;
                if !handled {
                    unsafe { ptr::write_volatile(base.add(offset).cast::<u32>(), value) };
                }
            }
            MmioInner::Custom(backend) => backend.write32(offset, value)?,
        }
        io_barrier();
        self.record(true, offset, 4, u64::from(value));
        Ok(())
    }

    pub fn read8(&self, offset: usize) -> Result<u8, AccessError> {
        self.check_access(offset, 1, 1)?;
        self.read8_raw(offset)
    }

    pub fn read16(&self, offset: usize) -> Result<u16, AccessError> {
        self.check_access(offset, 2, 2)?;
        self.read16_raw(offset)
    }

    pub fn read32(&self, offset: usize) -> Result<u32, AccessError> {
        self.check_access(offset, 4, 4)?;
        self.read32_raw(offset)
    }

    pub fn read64(&self, offset: usize) -> Result<u64, AccessError> {
        // Two ordered 32-bit transactions: the lightweight HPS bridge is
        // 32-bit and a 64-bit register is not guaranteed atomic.
        self.check_access(offset, 8, 4)?;
        let lo = self.read32_raw(offset)?;
        let hi = self.read32_raw(offset + 4)?;
        Ok((lo as u64) | ((hi as u64) << 32))
    }

    pub fn write8(&self, offset: usize, value: u8) -> Result<(), AccessError> {
        self.check_access(offset, 1, 1)?;
        self.write8_raw(offset, value)
    }

    pub fn write16(&self, offset: usize, value: u16) -> Result<(), AccessError> {
        self.check_access(offset, 2, 2)?;
        self.write16_raw(offset, value)
    }

    pub fn write32(&self, offset: usize, value: u32) -> Result<(), AccessError> {
        self.check_access(offset, 4, 4)?;
        self.write32_raw(offset, value)
    }

    pub fn write64(&self, offset: usize, value: u64) -> Result<(), AccessError> {
        // Two ordered 32-bit transactions; intermediate state is externally visible.
        self.check_access(offset, 8, 4)?;
        let lo = value as u32;
        let hi = (value >> 32) as u32;
        self.write32_raw(offset, lo)?;
        self.write32_raw(offset + 4, hi)
    }

    pub fn read(&self, offset: usize, width: AccessWidth) -> Result<u64, AccessError> {
        match width {
            AccessWidth::W8 => self.read8(offset).map(u64::from),
            AccessWidth::W16 => self.read16(offset).map(u64::from),
            AccessWidth::W32 => self.read32(offset).map(u64::from),
            AccessWidth::W64 => self.read64(offset),
        }
    }

    pub fn write(&self, offset: usize, width: AccessWidth, value: u64) -> Result<(), AccessError> {
        match width {
            AccessWidth::W8 => self.write8(offset, value as u8),
            AccessWidth::W16 => self.write16(offset, value as u16),
            AccessWidth::W32 => self.write32(offset, value as u32),
            AccessWidth::W64 => self.write64(offset, value),
        }
    }

    /// Writes `bytes` starting at `offset` with explicit bounds checking,
    /// ordered volatile accesses (for mapped regions), and an `io_barrier()`.
    pub fn write_bytes(&self, offset: usize, bytes: &[u8]) -> Result<(), AccessError> {
        self.validate_range(offset, bytes.len(), 1)?;
        if bytes.is_empty() {
            return Ok(());
        }
        match &self.inner {
            MmioInner::Mapped { .. } => {
                let mut i = 0usize;
                if self.validate_range(offset, bytes.len(), 4).is_ok() {
                    while i + 4 <= bytes.len() {
                        let word = u32::from_le_bytes([
                            bytes[i],
                            bytes[i + 1],
                            bytes[i + 2],
                            bytes[i + 3],
                        ]);
                        self.write32_raw(offset + i, word)?;
                        i += 4;
                    }
                }
                while i < bytes.len() {
                    self.write8_raw(offset + i, bytes[i])?;
                    i += 1;
                }
                io_barrier();
                Ok(())
            }
            MmioInner::Custom(backend) => {
                backend.write_bytes(offset, bytes)?;
                io_barrier();
                Ok(())
            }
        }
    }

    /// Reads `buf.len()` bytes starting at `offset` with explicit bounds
    /// checking, ordered volatile accesses (for mapped regions), and an
    /// `io_barrier()`.
    pub fn read_bytes(&self, offset: usize, buf: &mut [u8]) -> Result<(), AccessError> {
        self.validate_range(offset, buf.len(), 1)?;
        if buf.is_empty() {
            return Ok(());
        }
        match &self.inner {
            MmioInner::Mapped { .. } => {
                let mut i = 0usize;
                if self.validate_range(offset, buf.len(), 4).is_ok() {
                    while i + 4 <= buf.len() {
                        let word = self.read32_raw(offset + i)?;
                        buf[i..i + 4].copy_from_slice(&word.to_le_bytes());
                        i += 4;
                    }
                }
                while i < buf.len() {
                    buf[i] = self.read8_raw(offset + i)?;
                    i += 1;
                }
                io_barrier();
                Ok(())
            }
            MmioInner::Custom(backend) => {
                backend.read_bytes(offset, buf)?;
                io_barrier();
                Ok(())
            }
        }
    }
}
