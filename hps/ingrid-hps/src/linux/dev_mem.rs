//! Temporary Linux `/dev/mem` adapter for the reviewed GHRD physical registers.
//! Kept behind the public API; CLI commands call the library's bridge/reset
//! primitives rather than opening `/dev/mem` directly.

use std::fs::File;
use std::io;
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::io::AsRawFd;
use std::ptr;
use std::sync::Arc;

use crate::mmio::{io_barrier, MappingBacking, Mmio};

#[derive(Debug, Clone)]
pub struct DevMem {
    path: String,
}

impl DevMem {
    pub fn new(path: impl Into<String>) -> Self {
        Self { path: path.into() }
    }


    fn page_size() -> usize {
        let size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
        if size <= 0 {
            4096
        } else {
            size as usize
        }
    }

    fn open(&self, read: bool, write: bool) -> Result<File, io::Error> {
        File::options()
            .read(read)
            .write(write)
            .open(&self.path)
    }

    fn open_sync(&self, read: bool, write: bool) -> Result<File, io::Error> {
        File::options()
            .read(read)
            .write(write)
            .custom_flags(libc::O_SYNC)
            .open(&self.path)
    }

    /// Maps a page-aligned multi-page physical region via `/dev/mem` opened
    /// with `O_SYNC` (non-cached on ARMv7 Linux) and returns a shared-lifetime
    /// [`Mmio`] view carrying explicit `io_barrier()` (`dmb sy` on ARM/ARM64)
    /// ordering on every access.
    pub fn map_region(&self, physical_base: u64, length: usize) -> Result<Mmio, io::Error> {
        if length == 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "physical mapping length must be positive",
            ));
        }
        let page_size = Self::page_size();
        if !physical_base.is_multiple_of(page_size as u64) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!(
                    "physical base 0x{physical_base:x} is not aligned to host page size {page_size}"
                ),
            ));
        }
        let map_len = length
            .checked_add(page_size - 1)
            .map(|n| (n / page_size) * page_size)
            .ok_or_else(|| {
                io::Error::new(io::ErrorKind::InvalidInput, "mapping length overflow")
            })?;
        let offset = libc::off_t::try_from(physical_base).map_err(|_| {
            io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("physical base 0x{physical_base:x} exceeds off_t range"),
            )
        })?;

        let file = self.open_sync(true, true)?;
        let mapping = unsafe {
            libc::mmap(
                ptr::null_mut(),
                map_len,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                file.as_raw_fd(),
                offset,
            )
        };
        if mapping == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        let base = mapping as *mut u8;
        let backing = Arc::new(MappingBacking::new(file, base, map_len));
        io_barrier();
        Ok(unsafe { Mmio::from_backed(base, length, backing) })
    }

    fn map_page(&self, address: u64, read_only: bool) -> Result<(File, *mut u8, usize), io::Error> {
        if address % 4 != 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "physical register address is not 4-byte aligned",
            ));
        }
        let page_size = Self::page_size();
        let page_mask = (page_size as u64) - 1;
        let page_base = address & !page_mask;
        let page_offset = (address - page_base) as usize;
        if page_offset >= page_size || page_offset + 4 > page_size {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "physical register address exceeds mapped page",
            ));
        }
        let file = self.open(true, !read_only)?;
        let mapping = unsafe {
            libc::mmap(
                ptr::null_mut(),
                page_size,
                if read_only {
                    libc::PROT_READ
                } else {
                    libc::PROT_READ | libc::PROT_WRITE
                },
                libc::MAP_SHARED,
                file.as_raw_fd(),
                page_base as libc::off_t,
            )
        };
        if mapping == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        let base = mapping as *mut u8;
        Ok((file, base, page_size))
    }

    /// Reads one aligned 32-bit physical register. The caller holds no root
    /// requirement in fixtures; on a board `/dev/mem` usually requires root.
    pub fn read32(&self, address: u64) -> Result<u32, io::Error> {
        let (file, mapping, page_size) = self.map_page(address, true)?;
        let page_mask = (page_size as u64) - 1;
        let page_offset = (address - (address & !page_mask)) as usize;
        let value = unsafe {
            ptr::read_volatile(mapping.add(page_offset).cast::<u32>() as *const u32)
        };
        io_barrier();
        unsafe {
            libc::munmap(mapping as *mut libc::c_void, page_size);
        }
        drop(file);
        Ok(value)
    }

    pub fn write32(&self, address: u64, value: u32) -> Result<(), io::Error> {
        let (file, mapping, page_size) = self.map_page(address, false)?;
        let page_mask = (page_size as u64) - 1;
        let page_offset = (address - (address & !page_mask)) as usize;
        unsafe {
            ptr::write_volatile(mapping.add(page_offset).cast::<u32>(), value);
        }
        io_barrier();
        unsafe {
            libc::munmap(mapping as *mut libc::c_void, page_size);
        }
        drop(file);
        Ok(())
    }
}
