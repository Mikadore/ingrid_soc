//! Reusable map planning and UIO metadata primitives.

use crate::error::UioError;

/// Page-aligned physical address and sysfs offset validation for UIO maps.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MapPlan {
    pub map_index: usize,
    /// Page-aligned physical address reported by sysfs `addr`.
    pub page_base: u64,
    /// Sysfs `offset`: device memory offset within its page.
    pub sysfs_offset: u64,
    /// Physical address of the first device byte (`page_base + sysfs_offset`).
    pub physical_start: u64,
    /// Length passed to mmap() (`map.size`, including sysfs_offset).
    pub mapped_length: u64,
    /// Bytes mappable beginning at `physical_start` (`map.size - offset`).
    pub mappable_length: u64,
    /// File offset passed to mmap() (`map_index * page_size`).
    pub mmap_file_offset: u64,
    pub page_size: u64,
}

impl MapPlan {
    pub fn physical_end(&self) -> u64 {
        self.physical_start + self.mappable_length - 1
    }
}

/// Sysfs UIO map metadata, sorted by sysfs index.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UioMap {
    pub index: usize,
    pub name: String,
    pub addr: u64,
    pub size: u64,
    pub offset: u64,
}

/// Discovered UIO device metadata.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UioDevice {
    pub name: String,
    pub index: usize,
    pub dev_node: String,
    pub maps: Vec<UioMap>,
}

/// The mmap() file offset for a UIO map.
///
/// The kernel's `uio_mmap()` uses the mmap offset in pages as the map index:
/// offset for map N is `N * page_size`. The sysfs `offset` attribute is the
/// device-memory offset within its page and must NOT be passed as the mmap
/// file offset.
pub fn mmap_file_offset_for_map(map_index: usize, page_size: u64) -> Result<u64, UioError> {
    if page_size == 0 {
        return Err(UioError::MalformedData);
    }
    let idx = map_index as u64;
    idx.checked_mul(page_size)
        .ok_or(UioError::MalformedData)
}

/// Validates a sysfs UIO map and computes the safe mapping/access layout.
pub fn plan_map(map: &UioMap, page_size: u64) -> Result<MapPlan, UioError> {
    if page_size == 0 {
        return Err(UioError::InvalidPageSize);
    }
    if map.size == 0 {
        return Err(UioError::InvalidMapSize);
    }
    if !map.addr.is_multiple_of(page_size) {
        return Err(UioError::MapAddrUnaligned);
    }
    if map.offset >= page_size {
        return Err(UioError::MapOffsetOutOfRange);
    }
    if map.offset >= map.size {
        return Err(UioError::MapOffsetOutOfRange);
    }
    let physical_start = map
        .addr
        .checked_add(map.offset)
        .ok_or(UioError::MalformedData)?;
    let mappable_length = map.size - map.offset;
    if mappable_length == 0 {
        return Err(UioError::InvalidMapSize);
    }
    physical_start
        .checked_add(mappable_length - 1)
        .ok_or(UioError::MalformedData)?;
    let mmap_file_offset = mmap_file_offset_for_map(map.index, page_size)?;
    Ok(MapPlan {
        map_index: map.index,
        page_base: map.addr,
        sysfs_offset: map.offset,
        physical_start,
        mapped_length: map.size,
        mappable_length,
        mmap_file_offset,
        page_size,
    })
}

pub fn find_map_by_index(device: &UioDevice, map_index: usize) -> Result<&UioMap, UioError> {
    if device.maps.is_empty() {
        return Err(UioError::NoMaps);
    }
    device
        .maps
        .iter()
        .find(|m| m.index == map_index)
        .ok_or(UioError::MapNotFound)
}
