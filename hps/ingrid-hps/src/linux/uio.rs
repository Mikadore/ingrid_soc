//! Linux UIO adapter: sysfs discovery, map planning, and `/dev/uioN` mapping.
//! Kept behind the public library API; the CLI never talks to sysfs directly.

use std::fs::{self, File};
use std::os::unix::io::AsRawFd;
use std::path::Path;
use std::sync::Arc;

use crate::error::UioError;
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

