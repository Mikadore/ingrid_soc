//! Shared DDR3 main memory protocol (`0x8000_0000..0x83FF_FFFF` core <->
//! `0x3000_0000..0x33FF_FFFF` HPS physical carveout, 64 MiB).
//!
//! Cyclone V `f2sdram` is **not** ARM-cache-coherent, so HPS accesses to the
//! reserved DDR3 carveout must bypass ARM caches:
//! - Primary Linux path: UIO `ingrid-ddr` (`uio_pdrv_genirq` `UIO_MEM_PHYS`
//!   mmap -> `pgprot_noncached`) backed by `/reserved-memory` `no-map`.
//! - Fallback Linux path: explicit `/dev/mem` opened with `O_SYNC` and mapped
//!   multi-page with explicit ARM `dmb sy` barriers inside [`Mmio`].
//! - Simulation path: [`crate::sim::SimBackend`] maps the same 64 MiB backing
//!   store via `SimSpace::Ddr` + bulk `LoadDdr`/`ReadDdr`.

use crate::config::BoundaryConfig;
use crate::error::{AccessError, DdrError, UioError};
use crate::linux::dev_mem::DevMem;
use crate::linux::uio::{self, MappedMap};
use crate::mapping::{find_map_by_index, plan_map, MapPlan};
use crate::mmio::{io_barrier, Mmio};
use crate::platform;

pub const DEVICE_NAME: &str = "ingrid-ddr";
pub const MAP_INDEX: usize = 0;

/// Chunk size used during readback verification so multi-MiB payloads verify
/// cleanly with bounded stack/heap overhead.
const VERIFY_CHUNK_BYTES: usize = 64 * 1024;

/// How [`Ddr::open`] selects between Linux UIO (`ingrid-ddr`) and `/dev/mem`
/// (`O_SYNC`) fallback.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum DdrAccessMode {
    /// Try UIO (`ingrid-ddr`) first; if no matching UIO device exists, fall
    /// back to `/dev/mem` (`O_SYNC`). A mismatched UIO window is never ignored.
    #[default]
    Auto,
    /// Require UIO (`ingrid-ddr`) only.
    UioOnly,
    /// Explicitly open `/dev/mem` (`O_SYNC`) at `platform::DDR_HPS_PHYS_BASE`.
    DevMem,
}

/// Selector for opening the Ingrid DDR3 carveout.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DdrSelector {
    pub device: String,
    pub map_index: usize,
    pub mode: DdrAccessMode,
}

impl Default for DdrSelector {
    fn default() -> Self {
        Self {
            device: DEVICE_NAME.to_string(),
            map_index: MAP_INDEX,
            mode: DdrAccessMode::Auto,
        }
    }
}

/// Underlying transport that backs an opened [`Ddr`] handle.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DdrTransport {
    Uio {
        device_name: String,
        index: usize,
        map_index: usize,
        map_name: String,
    },
    DevMem {
        path: String,
    },
    Sim {
        device_name: String,
        index: usize,
    },
    Custom,
}

impl DdrTransport {
    pub fn kind_name(&self) -> &'static str {
        match self {
            DdrTransport::Uio { .. } => "uio",
            DdrTransport::DevMem { .. } => "dev-mem (O_SYNC)",
            DdrTransport::Sim { .. } => "verilator-sim",
            DdrTransport::Custom => "custom",
        }
    }
}

#[derive(Debug)]
pub struct Ddr {
    _mapped: Option<MappedMap>,
    pub mmio: Mmio,
    pub plan: Option<MapPlan>,
    pub transport: DdrTransport,
}

impl Ddr {
    /// Opens the 64 MiB DDR3 carveout according to [`DdrSelector`].
    pub fn open(config: &BoundaryConfig, selector: &DdrSelector) -> Result<Self, DdrError> {
        match selector.mode {
            DdrAccessMode::UioOnly => Self::open_uio(config, &selector.device, selector.map_index),
            DdrAccessMode::DevMem => Self::open_dev_mem(config),
            DdrAccessMode::Auto => match Self::open_uio(config, &selector.device, selector.map_index)
            {
                Ok(ddr) => Ok(ddr),
                Err(DdrError::Uio(UioError::NoDevicesFound | UioError::DeviceNotFound)) => {
                    tracing::debug!(
                        device = %selector.device,
                        dev_mem = %config.dev_mem_path,
                        "UIO DDR device absent; falling back to /dev/mem (O_SYNC)"
                    );
                    Self::open_dev_mem(config)
                }
                Err(err) => Err(err),
            },
        }
    }

    /// Opens the 64 MiB DDR3 carveout strictly via Linux UIO (`ingrid-ddr`).
    pub fn open_uio(
        config: &BoundaryConfig,
        device_name: &str,
        map_index: usize,
    ) -> Result<Self, DdrError> {
        let devices = uio::discover_io_devices(&config.sysfs_root)?;
        let idx = uio::find_device_by_name(&devices, device_name)?;
        let device = &devices[idx];
        let map = find_map_by_index(device, map_index)?;
        let map_name = map.name.clone();
        let page_size = uio::page_size();
        let plan = plan_map(map, page_size)?;
        if plan.physical_start != platform::DDR_HPS_PHYS_BASE
            || plan.mappable_length != platform::DDR_SIZE
        {
            return Err(DdrError::Uio(UioError::DdrRangeMismatch));
        }
        let mapped = uio::open_map_in(
            &config.dev_root,
            device,
            map_index,
            page_size,
            platform::DDR_SIZE,
        )?;
        let mmio = mapped.mmio();
        Ok(Self {
            _mapped: Some(mapped),
            mmio,
            plan: Some(plan),
            transport: DdrTransport::Uio {
                device_name: device_name.to_string(),
                index: device.index,
                map_index,
                map_name,
            },
        })
    }

    /// Opens the 64 MiB DDR3 carveout directly via `/dev/mem` (`O_SYNC`,
    /// multi-page non-cached mmap + ARM `dmb sy` barriers).
    pub fn open_dev_mem(config: &BoundaryConfig) -> Result<Self, DdrError> {
        let size = usize::try_from(platform::DDR_SIZE).map_err(|_| DdrError::AddressOutOfRange {
            address: platform::DDR_HPS_PHYS_BASE,
            len: platform::DDR_SIZE,
        })?;
        Self::open_dev_mem_region(&config.dev_mem_path, platform::DDR_HPS_PHYS_BASE, size)
    }

    /// Maps an arbitrary page-aligned physical region via `/dev/mem` (`O_SYNC`).
    /// Used internally by [`Self::open_dev_mem`] and unit-test fixtures.
    pub(crate) fn open_dev_mem_region(
        dev_mem_path: &str,
        physical_base: u64,
        length: usize,
    ) -> Result<Self, DdrError> {
        let dev_mem = DevMem::new(dev_mem_path);
        let mmio = dev_mem
            .map_region(physical_base, length)
            .map_err(|source| DdrError::DevMemOpen {
                path: dev_mem_path.to_string(),
                source,
            })?;
        Ok(Self {
            _mapped: None,
            mmio,
            plan: None,
            transport: DdrTransport::DevMem {
                path: dev_mem_path.to_string(),
            },
        })
    }

    /// Wraps an existing MMIO window (unit tests / custom backends).
    pub fn from_mmio(mmio: Mmio) -> Self {
        Self {
            _mapped: None,
            mmio,
            plan: None,
            transport: DdrTransport::Custom,
        }
    }

    pub(crate) fn from_backend_parts(
        mmio: Mmio,
        plan: Option<MapPlan>,
        transport: DdrTransport,
    ) -> Self {
        Self {
            _mapped: None,
            mmio,
            plan,
            transport,
        }
    }

    /// Validates that `[offset, offset + len)` lies within `[0, DDR_SIZE)`.
    pub fn validate_offset_range(offset: u64, len: u64) -> Result<(), DdrError> {
        if len == 0 {
            if offset >= platform::DDR_SIZE {
                return Err(DdrError::AddressOutOfRange {
                    address: offset,
                    len,
                });
            }
            return Ok(());
        }
        if offset > platform::DDR_SIZE || len > platform::DDR_SIZE - offset {
            return Err(DdrError::AddressOutOfRange {
                address: offset,
                len,
            });
        }
        Ok(())
    }

    /// Translates a core DDR address range `[core_addr, core_addr + len)` into
    /// a zero-based DDR byte offset (`0 <= offset < DDR_SIZE`).
    pub fn core_to_offset(core_addr: u64, len: u64) -> Result<u64, DdrError> {
        if len == 0
            || core_addr < platform::DDR_CORE_BASE
            || core_addr > platform::DDR_CORE_END
            || len > platform::DDR_CORE_END - core_addr
        {
            return Err(DdrError::AddressOutOfRange {
                address: core_addr,
                len,
            });
        }
        Ok(core_addr - platform::DDR_CORE_BASE)
    }

    /// Translates a core DDR address range `[core_addr, core_addr + len)` into
    /// the corresponding HPS physical SDRAM address (`0x3000_0000..0x33FF_FFFF`).
    pub fn core_to_hps_phys(core_addr: u64, len: u64) -> Result<u64, DdrError> {
        let offset = Self::core_to_offset(core_addr, len)?;
        Ok(platform::DDR_HPS_PHYS_BASE + offset)
    }

    /// Translates an HPS physical SDRAM address range `[hps_phys, hps_phys + len)`
    /// into the corresponding core DDR address (`0x8000_0000..0x83FF_FFFF`).
    pub fn hps_phys_to_core(hps_phys: u64, len: u64) -> Result<u64, DdrError> {
        if len == 0
            || hps_phys < platform::DDR_HPS_PHYS_BASE
            || hps_phys > platform::DDR_HPS_PHYS_END
            || len > platform::DDR_HPS_PHYS_END - hps_phys
        {
            return Err(DdrError::AddressOutOfRange {
                address: hps_phys,
                len,
            });
        }
        Ok(platform::DDR_CORE_BASE + (hps_phys - platform::DDR_HPS_PHYS_BASE))
    }

    /// Validates that `[base, base + len)` lies inside the DDR payload region
    /// (`platform::PAYLOAD_BASE..platform::PAYLOAD_END`) without wrapping,
    /// returning the DDR-relative byte offset.
    pub fn validate_payload_range(base: u64, len: u64) -> Result<u64, DdrError> {
        if len == 0 {
            return Err(DdrError::ImageEmpty);
        }
        if base < platform::PAYLOAD_BASE || base > platform::PAYLOAD_END {
            return Err(DdrError::ImageOutOfPayloadRegion);
        }
        let available = platform::PAYLOAD_END - base;
        if len > available {
            return Err(DdrError::ImageOutOfPayloadRegion);
        }
        Self::core_to_offset(base, len).map_err(|_| DdrError::ImageOutOfPayloadRegion)
    }

    fn offset_usize(offset: u64) -> Result<usize, AccessError> {
        usize::try_from(offset).map_err(|_| AccessError::AccessOutOfBounds)
    }

    /// Stages payload bytes into DDR at core address `core_base`, issues a
    /// memory barrier, and verifies byte-for-byte readback through the same
    /// uncached mapping.
    pub fn load_image(&self, bytes: &[u8], core_base: u64) -> Result<(), DdrError> {
        let offset = Self::validate_payload_range(core_base, bytes.len() as u64)?;
        let offset_usize = Self::offset_usize(offset)?;
        self.mmio.write_bytes(offset_usize, bytes)?;
        io_barrier();
        self.verify_offset_bytes(offset_usize, bytes)
    }

    /// Verifies an already staged payload image in DDR without writing.
    pub fn verify_image(&self, bytes: &[u8], core_base: u64) -> Result<(), DdrError> {
        let offset = Self::validate_payload_range(core_base, bytes.len() as u64)?;
        let offset_usize = Self::offset_usize(offset)?;
        self.verify_offset_bytes(offset_usize, bytes)
    }

    fn verify_offset_bytes(&self, offset: usize, bytes: &[u8]) -> Result<(), DdrError> {
        let chunk_cap = bytes.len().min(VERIFY_CHUNK_BYTES);
        let mut readback = vec![0u8; chunk_cap];
        let mut pos = 0usize;
        while pos < bytes.len() {
            let chunk_len = (bytes.len() - pos).min(VERIFY_CHUNK_BYTES);
            let slice = &mut readback[..chunk_len];
            self.mmio.read_bytes(
                offset
                    .checked_add(pos)
                    .ok_or(AccessError::AccessOutOfBounds)?,
                slice,
            )?;
            let expected = &bytes[pos..pos + chunk_len];
            if slice != expected {
                for (j, (&actual, &want)) in slice.iter().zip(expected.iter()).enumerate() {
                    if actual != want {
                        return Err(DdrError::ImageVerifyMismatch((pos + j) as u64));
                    }
                }
            }
            pos += chunk_len;
        }
        Ok(())
    }

    /// Reads `buf.len()` bytes starting at payload-relative offset `offset`.
    pub fn read_payload(&self, offset: u64, buf: &mut [u8]) -> Result<(), AccessError> {
        let len = buf.len() as u64;
        if offset > platform::PAYLOAD_SIZE || len > platform::PAYLOAD_SIZE - offset {
            return Err(AccessError::AccessOutOfBounds);
        }
        let ddr_off = platform::PAYLOAD_BASE
            .checked_sub(platform::DDR_CORE_BASE)
            .and_then(|base_off| base_off.checked_add(offset))
            .ok_or(AccessError::AccessOutOfBounds)?;
        let start = Self::offset_usize(ddr_off)?;
        self.mmio.read_bytes(start, buf)
    }

    /// Reads a little-endian 64-bit word at payload-relative offset `offset`
    /// (4-byte aligned) as two ordered 32-bit accesses.
    pub fn peek64(&self, offset: u64) -> Result<u64, AccessError> {
        if offset > platform::PAYLOAD_SIZE || 8 > platform::PAYLOAD_SIZE - offset {
            return Err(AccessError::AccessOutOfBounds);
        }
        if offset % 4 != 0 {
            return Err(AccessError::AccessMisaligned);
        }
        let ddr_off = platform::PAYLOAD_BASE
            .checked_sub(platform::DDR_CORE_BASE)
            .and_then(|base_off| base_off.checked_add(offset))
            .ok_or(AccessError::AccessOutOfBounds)?;
        self.mmio.read64(Self::offset_usize(ddr_off)?)
    }
}
