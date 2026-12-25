//! Temporary Linux `/dev/mem` adapter for the reviewed GHRD physical registers.
//! Kept behind the public API; CLI commands call the library's bridge/reset
//! primitives rather than opening `/dev/mem` directly.

use std::fs::File;
use std::io;
use std::os::unix::io::AsRawFd;
use std::ptr;

use crate::mmio::io_barrier;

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
