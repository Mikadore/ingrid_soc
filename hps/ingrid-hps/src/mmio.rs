//! Reusable explicit MMIO hardware primitives.

use core::ptr;

#[cfg(not(any(target_arch = "arm", target_arch = "aarch64")))]
use std::sync::atomic::{compiler_fence, Ordering};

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

/// Explicit MMIO window over a mapped device region.
///
/// Accessors issue volatile loads/stores directly at the requested offset;
/// they never use ordinary slice copies for device access. Bounds are checked
/// against the caller-declared resource length and every access must satisfy
/// its natural alignment relative to the mapped device base.
///
/// 64-bit helpers are deliberately **not atomic**: they issue two ordered
/// 32-bit accesses little-endian (low word at offset, high at offset + 4).
/// Do not use them as a lock-free primitive.
#[derive(Clone, Copy, Debug)]
pub struct Mmio {
    base: *mut u8,
    len: usize,
}

impl Mmio {
    /// Constructs an MMIO view over a caller-owned/mapped region. The caller
    /// must keep the backing mapping alive for as long as copies of this view
    /// are used; the mapped owner (for example UIO `MappedMap`) enforces that.
    pub unsafe fn from_raw(base: *mut u8, len: usize) -> Self {
        Self { base, len }
    }

    pub fn len(&self) -> usize {
        self.len
    }

    pub fn is_empty(&self) -> bool {
        self.len == 0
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
        let end = offset
            .checked_add(length)
            .ok_or(AccessError::AccessOutOfBounds)?;
        if offset > self.len || end > self.len {
            return Err(AccessError::AccessOutOfBounds);
        }
        if offset % alignment != 0 {
            return Err(AccessError::AccessMisaligned);
        }
        let address = self.base as usize;
        if address % alignment != 0 {
            return Err(AccessError::AccessMisaligned);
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

    pub fn read8(&self, offset: usize) -> Result<u8, AccessError> {
        self.check_access(offset, 1, 1)?;
        let value = unsafe { ptr::read_volatile(self.base.add(offset)) };
        io_barrier();
        Ok(value)
    }

    pub fn read16(&self, offset: usize) -> Result<u16, AccessError> {
        self.check_access(offset, 2, 2)?;
        let value = unsafe {
            ptr::read_volatile(self.base.add(offset).cast::<u16>())
        };
        io_barrier();
        Ok(value)
    }

    pub fn read32(&self, offset: usize) -> Result<u32, AccessError> {
        self.check_access(offset, 4, 4)?;
        let value = unsafe {
            ptr::read_volatile(self.base.add(offset).cast::<u32>())
        };
        io_barrier();
        Ok(value)
    }

    pub fn read64(&self, offset: usize) -> Result<u64, AccessError> {
        // Two ordered 32-bit transactions: the lightweight HPS bridge is
        // 32-bit and a 64-bit register is not guaranteed atomic.
        self.check_access(offset, 8, 4)?;
        let lo = unsafe { ptr::read_volatile(self.base.add(offset).cast::<u32>()) };
        io_barrier();
        let hi = unsafe {
            ptr::read_volatile(self.base.add(offset + 4).cast::<u32>())
        };
        io_barrier();
        Ok((lo as u64) | ((hi as u64) << 32))
    }

    pub fn write8(&self, offset: usize, value: u8) -> Result<(), AccessError> {
        self.check_access(offset, 1, 1)?;
        unsafe { ptr::write_volatile(self.base.add(offset).cast::<u8>(), value) };
        io_barrier();
        Ok(())
    }

    pub fn write16(&self, offset: usize, value: u16) -> Result<(), AccessError> {
        self.check_access(offset, 2, 2)?;
        unsafe { ptr::write_volatile(self.base.add(offset).cast::<u16>(), value) };
        io_barrier();
        Ok(())
    }

    pub fn write32(&self, offset: usize, value: u32) -> Result<(), AccessError> {
        self.check_access(offset, 4, 4)?;
        unsafe { ptr::write_volatile(self.base.add(offset).cast::<u32>(), value) };
        io_barrier();
        Ok(())
    }

    pub fn write64(&self, offset: usize, value: u64) -> Result<(), AccessError> {
        // Two ordered 32-bit transactions; intermediate state is externally visible.
        self.check_access(offset, 8, 4)?;
        let lo = value as u32;
        let hi = (value >> 32) as u32;
        unsafe { ptr::write_volatile(self.base.add(offset).cast::<u32>(), lo) };
        io_barrier();
        unsafe {
            ptr::write_volatile(self.base.add(offset + 4).cast::<u32>(), hi)
        };
        io_barrier();
        Ok(())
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
}
