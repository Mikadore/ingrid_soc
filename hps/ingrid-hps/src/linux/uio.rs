//! Linux UIO adapter: sysfs discovery, map planning, `/dev/uioN` mapping, and
//! `/dev/uioN` interrupt control/wait. Kept behind the public library API; the
//! CLI never talks to sysfs or device nodes directly and no raw file
//! descriptor leaves this module.

use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::io::AsRawFd;
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};

use crate::error::UioError;
use crate::irq::IrqWaiter;
use crate::mapping::{find_map_by_index, plan_map, UioDevice, UioMap};
use crate::mmio::{MappingBacking, Mmio};

pub const MAX_MAPS: usize = 64;

fn host_page_size() -> u64 {
    let size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
    if size <= 0 {
        4096
    } else {
        size as u64
    }
}

fn trim_sysfs(input: &str) -> &str {
    input.trim_matches(|c: char| matches!(c, ' ' | '\t' | '\r' | '\n'))
}

/// Parses one sysfs numeric attribute using the UIO hex convention (optional
/// `0x` prefix, hex digits). Exposed for fixture/experimental callers.
pub fn parse_hex_u64(raw: &str) -> Result<u64, UioError> {
    let mut s = trim_sysfs(raw);
    let bytes = s.as_bytes();
    if s.len() >= 2 && bytes[0] == b'0' && (bytes[1] == b'x' || bytes[1] == b'X') {
        s = &s[2..];
    }
    if s.is_empty() {
        return Err(UioError::MalformedData);
    }
    u64::from_str_radix(s, 16).map_err(|_| UioError::MalformedData)
}

fn read_sysfs(path: &Path) -> Result<String, UioError> {
    fs::read_to_string(path).map_err(|err| match err.kind() {
        std::io::ErrorKind::NotFound => UioError::FileAccessError,
        _ => UioError::FileAccessError,
    })
}

fn read_sysfs_if_exists(path: &Path, default: &str) -> Result<String, UioError> {
    match fs::read_to_string(path) {
        Ok(text) => Ok(text),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(default.to_string()),
        Err(_) => Err(UioError::FileAccessError),
    }
}

fn parse_uio_map(maps_dir: &Path, dir_name: &str, index: usize) -> Result<UioMap, UioError> {
    let map_dir = maps_dir.join(dir_name);
    let addr = parse_hex_u64(&read_sysfs(&map_dir.join("addr"))?)?;
    let size = parse_hex_u64(&read_sysfs(&map_dir.join("size"))?)?;
    let offset = parse_hex_u64(&read_sysfs(&map_dir.join("offset"))?)?;

    let raw_name = read_sysfs_if_exists(&map_dir.join("name"), "")?;
    let name = trim_sysfs(&raw_name).to_string();
    Ok(UioMap {
        index,
        name,
        addr,
        size,
        offset,
    })
}

fn parse_uio_device(sysfs_root: &Path, dir_name: &str, index: usize) -> Result<UioDevice, UioError> {
    let dev_dir = sysfs_root.join(dir_name);
    let name_raw = read_sysfs(&dev_dir.join("name"))?;
    let name = trim_sysfs(&name_raw).to_string();
    let dev_node = trim_sysfs(&read_sysfs_if_exists(&dev_dir.join("dev"), "")?).to_string();

    let mut maps = Vec::new();
    let maps_dir_path = dev_dir.join("maps");
    match fs::read_dir(&maps_dir_path) {
        Ok(entries) => {
            for entry in entries {
                let entry = entry.map_err(|_| UioError::FileAccessError)?;
                let file_name = entry.file_name().to_string_lossy().to_string();
                if !file_name.starts_with("map") {
                    continue;
                }
                let map_index = match file_name[3..].parse::<usize>() {
                    Ok(value) => value,
                    Err(_) => continue,
                };
                if map_index >= MAX_MAPS {
                    continue;
                }
                let map = parse_uio_map(&maps_dir_path, &file_name, map_index)?;
                maps.push(map);
            }
        }
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
        Err(_) => return Err(UioError::FileAccessError),
    }
    maps.sort_by_key(|map| map.index);

    Ok(UioDevice {
        name,
        index,
        dev_node,
        maps,
    })
}

/// Scans `<sysfs>/class/uio` for `uioN` device directories and parses metadata.
pub fn discover_io_devices(sysfs_root: &str) -> Result<Vec<UioDevice>, UioError> {
    let class_dir = Path::new(sysfs_root).join("class/uio");
    let entries = match fs::read_dir(&class_dir) {
        Ok(entries) => entries,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            return Err(UioError::NoDevicesFound)
        }
        Err(_) => return Err(UioError::FileAccessError),
    };

    let mut devices = Vec::new();
    for entry in entries {
        let entry = entry.map_err(|_| UioError::FileAccessError)?;
        let file_name = entry.file_name().to_string_lossy().to_string();
        if !file_name.starts_with("uio") {
            continue;
        }
        let index = match file_name[3..].parse::<usize>() {
            Ok(value) => value,
            Err(_) => continue,
        };
        let device = parse_uio_device(&class_dir, &file_name, index)?;
        devices.push(device);
    }
    if devices.is_empty() {
        return Err(UioError::NoDevicesFound);
    }
    devices.sort_by_key(|device| device.index);
    Ok(devices)
}

/// Returns the index of the single device whose sysfs name matches exactly.
pub fn find_device_by_name(devices: &[UioDevice], name: &str) -> Result<usize, UioError> {
    let mut found: Option<usize> = None;
    for (idx, device) in devices.iter().enumerate() {
        if device.name == name {
            if found.is_some() {
                return Err(UioError::AmbiguousName);
            }
            found = Some(idx);
        }
    }
    found.ok_or(UioError::DeviceNotFound)
}

pub fn format_device_path(dev_root: &str, index: usize) -> Result<String, UioError> {
    let path = if dev_root.ends_with('/') {
        format!("{dev_root}uio{index}")
    } else {
        format!("{dev_root}/uio{index}")
    };
    if path.len() > 4096 {
        return Err(UioError::PathTooLong);
    }
    Ok(path)
}

/// An open `/dev/uioN` file and its mapped region.
///
/// The mapping is owned through `Arc<MappingBacking>`; every `Mmio` view
/// returned by `mmio()` shares that owner, so dropping `MappedMap` while a
/// cloned view is still used keeps the mapping alive and unmap happens only
/// when the last owner is dropped.
#[derive(Debug)]
pub struct MappedMap {
    _backing: Arc<MappingBacking>,
    mmio: Mmio,
}

impl MappedMap {
    pub fn open_path(
        path: &str,
        map: &UioMap,
        page_size: u64,
        resource_length: u64,
    ) -> Result<Self, UioError> {
        let plan = plan_map(map, page_size)?;
        if resource_length == 0 || resource_length > plan.mappable_length {
            return Err(UioError::InvalidResourceLength);
        }
        let mapping_len = usize::try_from(plan.mapped_length)
            .map_err(|_| UioError::MalformedData)?;
        let device_offset = usize::try_from(plan.sysfs_offset)
            .map_err(|_| UioError::MapOffsetOutOfRange)?;
        let resource_len = usize::try_from(resource_length)
            .map_err(|_| UioError::MalformedData)?;

        let file = File::options()
            .read(true)
            .write(true)
            .open(path)
            .map_err(UioError::Io)?;
        let fd = file.as_raw_fd();
        let mapping = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                mapping_len,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                fd,
                plan.mmap_file_offset as libc::off_t,
            )
        };
        if mapping == libc::MAP_FAILED {
            return Err(UioError::Io(std::io::Error::last_os_error()));
        }
        let base = mapping as *mut u8;
        let backing = Arc::new(MappingBacking::new(file, base, mapping_len));
        let mmio_base = unsafe { base.add(device_offset) };
        let mmio = unsafe {
            Mmio::from_backed(mmio_base, resource_len, Arc::clone(&backing))
        };
        Ok(Self {
            _backing: backing,
            mmio,
        })
    }

    pub fn mmio(&self) -> Mmio {
        self.mmio.clone()
    }
}

pub fn open_map_in(
    dev_root: &str,
    device: &UioDevice,
    map_index: usize,
    page_size: u64,
    resource_length: u64,
) -> Result<MappedMap, UioError> {
    let map = find_map_by_index(device, map_index)?;
    let path_buf = format_device_path(dev_root, device.index)?;
    MappedMap::open_path(&path_buf, map, page_size, resource_length)
}

/// Resolves the host page size used for UIO mmap offsets.
pub fn page_size() -> u64 {
    host_page_size()
}

// -------------------------------------------------------------------------
// UIO interrupt control and wait (`uio_pdrv_genirq` userspace contract).
// -------------------------------------------------------------------------

/// Value written to `/dev/uioN` to enable (re-arm) the interrupt line.
const IRQ_ENABLE: u32 = 1;
/// Value written to `/dev/uioN` to disable (mask) the interrupt line.
const IRQ_DISABLE: u32 = 0;

/// Maps an OS error from an IRQ read/write on `/dev/uioN` to a typed error.
///
/// The UIO core returns `EIO` from `read()`/`write()`/`poll()` when the device
/// has no interrupt (`UIO_IRQ_NONE`, i.e. no `interrupts` property for a
/// `uio_pdrv_genirq` node) and `ENOSYS` from `write()` when the driver has no
/// `irqcontrol` hook. Other errors are preserved verbatim.
pub(crate) fn map_irq_io_error(err: io::Error) -> UioError {
    match err.raw_os_error() {
        Some(libc::EIO) => UioError::IrqNotAvailable,
        Some(libc::ENOSYS) => UioError::IrqControlUnsupported,
        _ => match err.kind() {
            io::ErrorKind::UnexpectedEof => UioError::IrqShortRead,
            io::ErrorKind::WriteZero => UioError::IrqShortWrite,
            _ => UioError::Io(err),
        },
    }
}

/// Remaining poll timeout in whole milliseconds, rounded up so a sub-ms
/// remainder never becomes a busy zero-timeout poll; `-1` waits forever.
fn poll_timeout_ms(deadline: Option<Instant>) -> libc::c_int {
    match deadline {
        None => -1,
        Some(deadline) => {
            let remaining = deadline.saturating_duration_since(Instant::now());
            let mut ms = remaining.as_millis();
            if Duration::from_millis(ms as u64) < remaining {
                ms += 1;
            }
            ms.min(libc::c_int::MAX as u128) as libc::c_int
        }
    }
}

/// An open UIO interrupt event source (`/dev/uioN` opened read/write).
///
/// Wraps a [`File`]; the file descriptor is never exposed. Operations follow
/// the Linux UIO userspace contract:
/// - writing a host-endian `u32` `1`/`0` enables/disables the line through
///   the driver's `irqcontrol` hook (`uio_pdrv_genirq` masks the line in its
///   handler, so userspace must re-enable after each event);
/// - `poll(POLLIN)` reports a new event since this file was opened or last
///   read, and `read()` of exactly 4 bytes returns the host-endian cumulative
///   interrupt count.
///
/// [`UioIrq::from_file`] accepts any file-like stream (pipe, socketpair,
/// FIFO) so protocol layers and tests can compose with interrupt waits without
/// depending on `/dev/uioN` paths.
#[derive(Debug)]
pub struct UioIrq {
    file: File,
}

impl UioIrq {
    /// Wraps an already-open UIO device (or stand-in stream).
    pub fn from_file(file: File) -> Self {
        Self { file }
    }

    /// Opens a UIO device node read/write in non-blocking mode for interrupt
    /// control and deadline-bounded waits.
    pub(crate) fn open_path(path: &str) -> Result<Self, UioError> {
        let file = File::options()
            .read(true)
            .write(true)
            .custom_flags(libc::O_NONBLOCK)
            .open(path)
            .map_err(UioError::Io)?;
        Ok(Self { file })
    }

    /// Crate-internal raw descriptor access for `AsyncFd` registration; the
    /// descriptor never leaves the library.
    pub(crate) fn raw_fd(&self) -> std::os::unix::io::RawFd {
        self.file.as_raw_fd()
    }

    /// Ensures the wrapped descriptor is non-blocking before registering it
    /// with an async reactor.
    pub(crate) fn ensure_nonblocking(&self) -> Result<(), UioError> {
        let fd = self.file.as_raw_fd();
        let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
        if flags < 0 {
            return Err(UioError::Io(io::Error::last_os_error()));
        }
        if flags & libc::O_NONBLOCK == 0 {
            let rc = unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) };
            if rc < 0 {
                return Err(UioError::Io(io::Error::last_os_error()));
            }
        }
        Ok(())
    }

    fn write_control(&self, value: u32) -> Result<(), UioError> {
        let bytes = value.to_ne_bytes();
        (&self.file).write_all(&bytes).map_err(map_irq_io_error)
    }

    /// Enables (re-arms) the interrupt: writes host-endian `1u32`.
    pub fn enable(&self) -> Result<(), UioError> {
        tracing::debug!("UIO irqcontrol: enable");
        self.write_control(IRQ_ENABLE)
    }

    /// Disables (masks) the interrupt: writes host-endian `0u32`.
    pub fn disable(&self) -> Result<(), UioError> {
        tracing::debug!("UIO irqcontrol: disable");
        self.write_control(IRQ_DISABLE)
    }

    /// Waits for an interrupt event and returns the cumulative event count.
    ///
    /// `None` waits indefinitely; `Some(Duration::ZERO)` is a non-blocking
    /// check. The deadline is monotonic (`Instant`), so `EINTR` retries do not
    /// extend the total wait. Expiry yields [`UioError::IrqTimeout`];
    /// `POLLERR`/`POLLHUP`/`POLLNVAL` without readable data yield
    /// [`UioError::IrqPollEvent`]; EOF before 4 bytes yields
    /// [`UioError::IrqShortRead`].
    pub fn wait(&self, timeout: Option<Duration>) -> Result<u32, UioError> {
        // An unrepresentable deadline is treated as an unbounded wait.
        let deadline = timeout.and_then(|t| Instant::now().checked_add(t));
        let fd = self.file.as_raw_fd();
        loop {
            let mut pfd = libc::pollfd {
                fd,
                events: libc::POLLIN,
                revents: 0,
            };
            let timeout_ms = poll_timeout_ms(deadline);
            // SAFETY: `pfd` is a valid single-element array for the call and
            // `fd` stays open for the lifetime of `self.file`.
            let rc = unsafe { libc::poll(&mut pfd, 1, timeout_ms) };
            if rc < 0 {
                let err = io::Error::last_os_error();
                if err.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(map_irq_io_error(err));
            }
            if rc == 0 {
                match deadline {
                    Some(deadline) if Instant::now() >= deadline => {
                        return Err(UioError::IrqTimeout);
                    }
                    _ => continue,
                }
            }
            let revents = pfd.revents;
            if revents & libc::POLLNVAL != 0 {
                return Err(UioError::IrqPollEvent { revents });
            }
            if revents & libc::POLLIN != 0 {
                if let Some(count) = self.read_count()? {
                    return Ok(count);
                }
                if let Some(deadline) = deadline {
                    if Instant::now() >= deadline {
                        return Err(UioError::IrqTimeout);
                    }
                }
                continue;
            }
            if revents & libc::POLLERR != 0 {
                // Linux `uio_poll()` returns `EPOLLERR` when the UIO device
                // has `UIO_IRQ_NONE`. Probe via `read_count()` so kernel `EIO`
                // maps cleanly to `UioError::IrqNotAvailable` instead of an
                // opaque poll-event error.
                if let Some(count) = self.read_count()? {
                    return Ok(count);
                }
                return Err(UioError::IrqPollEvent { revents });
            }
            if revents & libc::POLLHUP != 0 {
                return Err(UioError::IrqPollEvent { revents });
            }
            // Spurious wakeup without a relevant event: re-check the deadline.
            if let Some(deadline) = deadline {
                if Instant::now() >= deadline {
                    return Err(UioError::IrqTimeout);
                }
            }
        }
    }

    /// Reads exactly one 4-byte host-endian event count. Retries `EINTR` and
    /// short reads; returns `Ok(None)` if a non-blocking read yields
    /// `WouldBlock` before any byte is read so `wait()` can re-poll within its
    /// deadline; EOF before 4 bytes yields `IrqShortRead`.
    pub(crate) fn read_count(&self) -> Result<Option<u32>, UioError> {
        let mut buf = [0u8; 4];
        let mut filled = 0usize;
        while filled < buf.len() {
            match (&self.file).read(&mut buf[filled..]) {
                Ok(0) => return Err(UioError::IrqShortRead),
                Ok(n) => filled += n,
                Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
                Err(err) if err.kind() == io::ErrorKind::WouldBlock && filled == 0 => {
                    return Ok(None);
                }
                Err(err) => return Err(map_irq_io_error(err)),
            }
        }
        let count = u32::from_ne_bytes(buf);
        tracing::debug!(count, "UIO interrupt event");
        Ok(Some(count))
    }
}

impl IrqWaiter for UioIrq {
    fn enable_irq(&self) -> Result<(), UioError> {
        self.enable()
    }

    fn disable_irq(&self) -> Result<(), UioError> {
        self.disable()
    }

    fn wait_irq(&self, timeout: Option<Duration>) -> Result<u32, UioError> {
        self.wait(timeout)
    }
}

/// Opens the interrupt event source for a discovered device (by sysfs index,
/// never a guessed `/dev/uioN`).
pub fn open_irq_in(dev_root: &str, device: &UioDevice) -> Result<UioIrq, UioError> {
    let path = format_device_path(dev_root, device.index)?;
    UioIrq::open_path(&path)
}

/// Optional sysfs interrupt metadata for a UIO device.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IrqSysfsInfo {
    /// `/sys/class/uio/uioN/event` cumulative count, if the attribute exists.
    pub event_count: Option<u32>,
    /// Whether the bound device-tree node declares `interrupts` or
    /// `interrupts-extended`; `None` when no `device/of_node` is visible.
    pub irq_declared: Option<bool>,
}

/// Reads optional IRQ metadata without failing on IRQ-less devices.
///
/// The UIO class exposes `event` for every device (it stays `0` for
/// `UIO_IRQ_NONE`), so the device-tree `interrupts` property, when visible
/// through `device/of_node`, is used as a hint only. Missing attributes are
/// reported as `None`, never as errors.
pub fn irq_sysfs_info(sysfs_root: &str, device: &UioDevice) -> Result<IrqSysfsInfo, UioError> {
    let dev_dir = Path::new(sysfs_root)
        .join("class/uio")
        .join(format!("uio{}", device.index));
    let event_count = match fs::read_to_string(dev_dir.join("event")) {
        Ok(text) => Some(
            trim_sysfs(&text)
                .parse::<u32>()
                .map_err(|_| UioError::MalformedData)?,
        ),
        Err(err) if err.kind() == io::ErrorKind::NotFound => None,
        Err(_) => return Err(UioError::FileAccessError),
    };
    let of_node = dev_dir.join("device/of_node");
    let irq_declared = if of_node.is_dir() {
        Some(of_node.join("interrupts").exists() || of_node.join("interrupts-extended").exists())
    } else {
        None
    };
    Ok(IrqSysfsInfo {
        event_count,
        irq_declared,
    })
}

