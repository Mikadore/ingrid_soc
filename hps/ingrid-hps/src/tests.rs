//! Hardware-independent behavioral tests for the HPS library.
//!
//! These replace the behavioral coverage that lived in the old Zig HPS
//! fixtures: UIO discovery/map planning and temp-file mmap, MMIO bounds and
//! layout, BRAM staging/handoff/result decoding, mailbox register/sequence/
//! error behavior, boot ordering, and the high-level `IngridHps` fixture
//! flows. No real `/dev/uioN` or `/dev/mem` is required.

use std::fs::{self, File, OpenOptions};
use std::os::unix::fs::FileExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use crate::config::BoundaryConfig;
use crate::error::{
    AccessError, BootError, BramError, GhrdError, HandoffWaitError, HpsError, MailboxError,
    UioError, WaitError,
};
use crate::ghrd::{
    CORE_CONTROL_ADDR, CORE_HALTED_BIT, CORE_RELEASE_BIT, CORE_RELEASED_BIT, CORE_STATUS_ADDR,
    GHRD_BRAM_ADDR, GHRD_BRAM_SIZE, GHRD_LW_BRIDGE_RESET_MASK, GHRD_OTHER_BRIDGES_RESET_MASK,
    GHRD_SYSID, GhrdHardware, core_release_requested, core_release_write_value, core_status_halted,
    core_status_released, ghrd_lw_bridge_deassert_value, ghrd_lw_bridge_enabled,
    ghrd_other_bridges_are_reset, matches_ghrd_bram_plan,
};
use crate::hps::{BootRunOptions, BramSelector, IngridHps};
use crate::linux::uio::{
    MappedMap, discover_io_devices, find_device_by_name, format_device_path, open_map_in,
    page_size, parse_hex_u64,
};
use crate::mapping::{
    MapPlan, UioDevice, UioMap, find_map_by_index, mmap_file_offset_for_map, plan_map,
};
use crate::mmio::{AccessLog, Mmio};
use crate::platform;
use crate::protocol::boot::{self, BootOptions};
use crate::protocol::bram::{self as bram_protocol, Bram};
use crate::protocol::mailbox::{
    self as mailbox_protocol, Caps, CoreResult, CoreStatus, IrqStatus, Mailbox, boot_reason_name,
    handoff_state_name,
};

static FIXTURE_COUNTER: AtomicU64 = AtomicU64::new(0);

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(label: &str) -> Self {
        let pid = std::process::id();
        loop {
            let id = FIXTURE_COUNTER.fetch_add(1, Ordering::Relaxed);
            let path = std::env::temp_dir().join(format!("ingrid-hps-test-{label}-{pid}-{id}"));
            match fs::create_dir(&path) {
                Ok(()) => return Self { path },
                Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(err) => panic!("cannot create test fixture dir {}: {err}", path.display()),
            }
        }
    }

    fn path(&self) -> &Path {
        &self.path
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.path);
    }
}

struct FixtureMap {
    index: usize,
    name: &'static str,
    addr: u64,
    size: u64,
    offset: u64,
}

struct Fixture {
    temp: TempDir,
    sysfs_root: PathBuf,
    dev_root: PathBuf,
}

impl Fixture {
    fn new(label: &str) -> Self {
        let temp = TempDir::new(label);
        let sysfs_root = temp.path().join("sysfs");
        let dev_root = temp.path().join("dev");
        fs::create_dir_all(sysfs_root.join("class/uio")).unwrap();
        fs::create_dir_all(&dev_root).unwrap();
        Self {
            temp,
            sysfs_root,
            dev_root,
        }
    }

    fn sysfs(&self) -> &str {
        self.sysfs_root.to_str().unwrap()
    }

    fn dev(&self) -> &str {
        self.dev_root.to_str().unwrap()
    }

    fn config(&self) -> BoundaryConfig {
        BoundaryConfig::new(
            self.sysfs(),
            self.dev(),
            self.temp.path().join("missing-dev-mem").to_str().unwrap(),
        )
    }

    fn dev_file(&self, index: usize) -> PathBuf {
        self.dev_root.join(format!("uio{index}"))
    }

    fn add_device(&self, index: usize, name: &str, maps: &[FixtureMap], file_len: u64) {
        let dev_dir = self.sysfs_root.join(format!("class/uio/uio{index}"));
        fs::create_dir_all(&dev_dir).unwrap();
        fs::write(dev_dir.join("name"), format!("{name}\n")).unwrap();
        fs::write(dev_dir.join("dev"), format!("253:{index}\n")).unwrap();
        for map in maps {
            let map_dir = dev_dir.join(format!("maps/map{}", map.index));
            fs::create_dir_all(&map_dir).unwrap();
            fs::write(map_dir.join("addr"), format!("0x{:x}\n", map.addr)).unwrap();
            fs::write(map_dir.join("size"), format!("0x{:x}\n", map.size)).unwrap();
            fs::write(map_dir.join("offset"), format!("0x{:x}\n", map.offset)).unwrap();
            if !map.name.is_empty() {
                fs::write(map_dir.join("name"), format!("{}\n", map.name)).unwrap();
            }
        }
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(true)
            .open(self.dev_file(index))
            .unwrap();
        file.set_len(file_len).unwrap();
    }

    fn write_file(&self, index: usize, offset: u64, bytes: &[u8]) {
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .open(self.dev_file(index))
            .unwrap();
        file.write_all_at(bytes, offset).unwrap();
    }

    fn read_file(&self, index: usize, offset: u64, len: usize) -> Vec<u8> {
        let file = File::open(self.dev_file(index)).unwrap();
        let mut buf = vec![0u8; len];
        file.read_exact_at(&mut buf, offset).unwrap();
        buf
    }

    fn read_u64(&self, index: usize, offset: u64) -> u64 {
        let bytes = self.read_file(index, offset, 8);
        u64::from_le_bytes(bytes.try_into().unwrap())
    }

    fn write_u64(&self, index: usize, offset: u64, value: u64) {
        self.write_file(index, offset, &value.to_le_bytes());
    }

    fn add_mbox_device(&self, index: usize) {
        self.add_device(
            index,
            mailbox_protocol::DEVICE_NAME,
            &[FixtureMap {
                index: 0,
                name: "mbox",
                addr: platform::MAILBOX_HPS_PHYS_BASE,
                size: platform::MAILBOX_HPS_SPAN,
                offset: 0,
            }],
            0x1000,
        );
    }

    fn add_bram_device(&self, index: usize) {
        self.add_device(
            index,
            bram_protocol::DEVICE_NAME,
            &[FixtureMap {
                index: 0,
                name: "bram",
                addr: GHRD_BRAM_ADDR,
                size: GHRD_BRAM_SIZE,
                offset: 0,
            }],
            GHRD_BRAM_SIZE,
        );
    }

    fn populate_identity(&self, index: usize) {
        self.write_u64(index, platform::MBOX_ID, platform::MBOX_ID_VALUE);
        self.write_u64(index, platform::MBOX_CAPS, platform::MBOX_CAPS_VALUE);
    }

    fn populate_handoff(&self, index: usize, seq: u64, state: u64, reason: u64, entry: u64) {
        self.write_u64(
            index,
            platform::HANDOFF_BASE + platform::HANDOFF_MAGIC_OFFSET,
            platform::HANDOFF_MAGIC,
        );
        self.write_u64(
            index,
            platform::HANDOFF_BASE + platform::HANDOFF_SEQ_OFFSET,
            seq,
        );
        self.write_u64(
            index,
            platform::HANDOFF_BASE + platform::HANDOFF_STATE_OFFSET,
            state,
        );
        self.write_u64(
            index,
            platform::HANDOFF_BASE + platform::HANDOFF_REASON_OFFSET,
            reason,
        );
        self.write_u64(
            index,
            platform::HANDOFF_BASE + platform::HANDOFF_ENTRY_PC_OFFSET,
            entry,
        );
        self.write_u64(
            index,
            platform::HANDOFF_BASE + platform::HANDOFF_IMG_BASE_OFFSET,
            platform::PAYLOAD_BASE,
        );
        self.write_u64(
            index,
            platform::HANDOFF_BASE + platform::HANDOFF_IMG_LEN_OFFSET,
            16,
        );
        self.write_u64(
            index,
            platform::HANDOFF_BASE + platform::HANDOFF_MAILBOX_BASE_OFFSET,
            platform::MAILBOX_BASE,
        );
    }
}

#[repr(align(8))]
struct Aligned<const N: usize>([u8; N]);

fn mmio_from_buffer(buffer: &mut [u32]) -> Mmio {
    let len = buffer.len() * 4;
    let ptr = buffer.as_mut_ptr().cast::<u8>();
    unsafe { Mmio::from_raw(ptr, len) }
}

fn mmio_from_buffer_logged(buffer: &mut [u32], log: &AccessLog) -> Mmio {
    let len = buffer.len() * 4;
    let ptr = buffer.as_mut_ptr().cast::<u8>();
    Mmio::from_raw_logged(ptr, len, log.clone())
}

fn fake_mbox_window() -> (Vec<u32>, Mmio) {
    let len = platform::MAILBOX_CORE_SPAN as usize;
    let mut words = vec![0u32; len / 4];
    let ptr = words.as_mut_ptr().cast::<u8>();
    let mmio = unsafe { Mmio::from_raw(ptr, len) };
    (words, mmio)
}

fn empty_uio_device(name: &str, index: usize, maps: Vec<UioMap>) -> UioDevice {
    UioDevice {
        name: name.to_string(),
        index,
        dev_node: format!("253:{index}"),
        maps,
    }
}

// ---------------------------------------------------------------------------
// Platform contract constants
// ---------------------------------------------------------------------------

#[test]
fn platform_constants_match_the_docs19_contract() {
    assert_eq!(platform::RAM_BASE, 0);
    assert_eq!(platform::RAM_SIZE, 0x20000);
    assert_eq!(platform::RAM_END, 0x20000);
    assert_eq!(platform::BOOT_STACK_TOP, 0x4000);
    assert_eq!(platform::HANDOFF_BASE, 0x4000);
    assert_eq!(platform::RESULT_BASE, 0x4040);
    assert_eq!(platform::PAYLOAD_BASE, 0x8000);
    assert_eq!(platform::PAYLOAD_SIZE, 0x18000);
    assert_eq!(platform::PAYLOAD_END, 0x20000);
    assert_eq!(platform::MAILBOX_BASE, 0x20000);
    assert_eq!(platform::MAILBOX_CORE_SPAN, 0x100);
    assert_eq!(platform::MAILBOX_HPS_PHYS_BASE, 0xff208000);
    assert_eq!(platform::MAILBOX_HPS_SPAN, 0x1000);
    assert_eq!(platform::MBOX_ID_VALUE, 0x494e47524d424f58);
    assert_eq!(platform::HANDOFF_MAGIC, 0x494e47524944484f);
    assert_eq!(platform::RESULT_MAGIC, 0x494e475249444f4b);
    assert_eq!(platform::MBOX_ID, 0x00);
    assert_eq!(platform::MBOX_CAPS, 0x08);
    assert_eq!(platform::MBOX_ENTRY_PC, 0x10);
    assert_eq!(platform::MBOX_IMG_BASE, 0x18);
    assert_eq!(platform::MBOX_IMG_LEN, 0x20);
    assert_eq!(platform::MBOX_REQ_META, 0x28);
    assert_eq!(platform::MBOX_DOORBELL, 0x30);
    assert_eq!(platform::MBOX_IRQ_STATUS, 0x38);
    assert_eq!(platform::MBOX_ACK, 0x40);
    assert_eq!(platform::MBOX_CORE_STATUS, 0x48);
    assert_eq!(platform::MBOX_DOORBELL_COUNT, 0x50);
    assert_eq!(platform::BOOT_REASON_PAYLOAD_ACTIVE, 6);
    assert_eq!(platform::UART_BASE, 0x20100);
    assert_eq!(platform::UART_CORE_SPAN, 0x100);
}

// ---------------------------------------------------------------------------
// UIO discovery, planning, and mapping
// ---------------------------------------------------------------------------

#[test]
fn discover_uio_errors_for_missing_empty_and_missing_name() {
    let fixture = Fixture::new("uio-errors");
    assert!(matches!(
        discover_io_devices(fixture.sysfs()),
        Err(UioError::NoDevicesFound)
    ));

    fs::create_dir_all(fixture.sysfs_root.join("class/uio")).unwrap();
    assert!(matches!(
        discover_io_devices(fixture.sysfs()),
        Err(UioError::NoDevicesFound)
    ));

    fs::create_dir_all(fixture.sysfs_root.join("class/uio/uio0")).unwrap();
    assert!(matches!(
        discover_io_devices(fixture.sysfs()),
        Err(UioError::FileAccessError)
    ));
}

#[test]
fn uio_discovery_parses_sorted_maps_and_ignores_noise() {
    let fixture = Fixture::new("uio-parse");
    fixture.add_device(
        0,
        "test-device",
        &[
            FixtureMap {
                index: 0,
                name: "ctrl",
                addr: 0xff200000,
                size: 0x10000,
                offset: 0,
            },
            FixtureMap {
                index: 2,
                name: "",
                addr: 0xff210000,
                size: 0x1000,
                offset: 0,
            },
        ],
        0x20000,
    );
    fs::create_dir_all(fixture.sysfs_root.join("class/uio/not-uio")).unwrap();
    fixture.add_device(1, "second-device", &[], 0);

    let devices = discover_io_devices(fixture.sysfs()).unwrap();
    assert_eq!(devices.len(), 2);
    let first = &devices[0];
    assert_eq!(first.name, "test-device");
    assert_eq!(first.index, 0);
    assert_eq!(first.dev_node, "253:0");
    assert_eq!(first.maps.len(), 2);
    assert_eq!(first.maps[0].index, 0);
    assert_eq!(first.maps[0].addr, 0xff200000);
    assert_eq!(first.maps[0].size, 0x10000);
    assert_eq!(first.maps[0].offset, 0);
    assert_eq!(first.maps[0].name, "ctrl");
    assert_eq!(first.maps[1].index, 2);
    assert_eq!(first.maps[1].addr, 0xff210000);
    assert_eq!(first.maps[1].name, "");
    assert_eq!(devices[1].name, "second-device");
    assert_eq!(devices[1].index, 1);

    assert_eq!(find_device_by_name(&devices, "second-device").unwrap(), 1);
    assert!(matches!(
        find_device_by_name(&devices, "unknown"),
        Err(UioError::DeviceNotFound)
    ));

    fixture.add_device(2, "test-device", &[], 0);
    let duplicate = discover_io_devices(fixture.sysfs()).unwrap();
    assert!(matches!(
        find_device_by_name(&duplicate, "test-device"),
        Err(UioError::AmbiguousName)
    ));
}

#[test]
fn malformed_uio_attributes_report_malformed_data() {
    for (label, field, value) in [
        ("addr", "addr", "not-hex\n"),
        ("size", "size", "wat\n"),
        ("offset", "offset", "0xnope\n"),
    ] {
        let fixture = Fixture::new(label);
        let dir = fixture.sysfs_root.join("class/uio/uio0/maps/map0");
        fs::create_dir_all(&dir).unwrap();
        fs::write(fixture.sysfs_root.join("class/uio/uio0/name"), "bad\n").unwrap();
        fs::write(
            dir.join("addr"),
            if field == "addr" {
                value
            } else {
                "0xff220000\n"
            },
        )
        .unwrap();
        fs::write(
            dir.join("size"),
            if field == "size" { value } else { "0x1000\n" },
        )
        .unwrap();
        fs::write(
            dir.join("offset"),
            if field == "offset" { value } else { "0x0\n" },
        )
        .unwrap();
        assert!(
            matches!(
                discover_io_devices(fixture.sysfs()),
                Err(UioError::MalformedData)
            ),
            "{label}"
        );
    }
}

#[test]
fn map_planning_and_path_helpers_match_the_uio_contract() {
    let page: u64 = page_size();
    assert!(page != 0);
    assert_eq!(parse_hex_u64("0xff200000\n").unwrap(), 0xff200000);
    assert_eq!(parse_hex_u64("ff200000\n").unwrap(), 0xff200000);
    assert_eq!(parse_hex_u64("0x0\n").unwrap(), 0);
    assert!(matches!(
        parse_hex_u64("not-hex"),
        Err(UioError::MalformedData)
    ));
    assert!(matches!(parse_hex_u64(""), Err(UioError::MalformedData)));

    assert_eq!(mmap_file_offset_for_map(0, 4096).unwrap(), 0);
    assert_eq!(mmap_file_offset_for_map(1, 4096).unwrap(), 4096);
    assert_eq!(mmap_file_offset_for_map(2, 4096).unwrap(), 2 * 4096);
    assert_eq!(mmap_file_offset_for_map(8, 8192).unwrap(), 8 * 8192);
    assert!(matches!(
        mmap_file_offset_for_map(1, 0),
        Err(UioError::MalformedData)
    ));
    assert!(matches!(
        mmap_file_offset_for_map(usize::MAX, 4096),
        Err(UioError::MalformedData)
    ));

    let map = UioMap {
        index: 2,
        name: "regs".to_string(),
        addr: 0xff220000,
        size: 0x4000,
        offset: 0x120,
    };
    let plan = plan_map(&map, 4096).unwrap();
    assert_eq!(plan.map_index, 2);
    assert_eq!(plan.page_base, 0xff220000);
    assert_eq!(plan.sysfs_offset, 0x120);
    assert_eq!(plan.physical_start, 0xff220120);
    assert_eq!(plan.mapped_length, 0x4000);
    assert_eq!(plan.mappable_length, 0x4000 - 0x120);
    assert_eq!(plan.physical_end(), 0xff220120 + 0x4000 - 0x120 - 1);
    assert_eq!(plan.mmap_file_offset, 2 * 4096);

    let base = UioMap {
        index: 0,
        name: String::new(),
        addr: 0xff220000,
        size: 0x2000,
        offset: 0,
    };
    assert!(matches!(plan_map(&base, 0), Err(UioError::InvalidPageSize)));
    let mut bad = base.clone();
    bad.size = 0;
    assert!(matches!(
        plan_map(&bad, 4096),
        Err(UioError::InvalidMapSize)
    ));
    bad = base.clone();
    bad.addr = 0xff220001;
    assert!(matches!(
        plan_map(&bad, 4096),
        Err(UioError::MapAddrUnaligned)
    ));
    bad = base.clone();
    bad.offset = 4096;
    assert!(matches!(
        plan_map(&bad, 4096),
        Err(UioError::MapOffsetOutOfRange)
    ));
    bad = base.clone();
    bad.size = 0x1000;
    bad.offset = 0x1000;
    assert!(matches!(
        plan_map(&bad, 4096),
        Err(UioError::MapOffsetOutOfRange)
    ));
    bad = base.clone();
    bad.index = usize::MAX;
    assert!(matches!(plan_map(&bad, 4096), Err(UioError::MalformedData)));

    assert_eq!(format_device_path("/dev", 3).unwrap(), "/dev/uio3");
    assert_eq!(format_device_path("/tmp/dev/", 0).unwrap(), "/tmp/dev/uio0");
    assert!(matches!(
        format_device_path(&"/".repeat(4100), 0),
        Err(UioError::PathTooLong)
    ));
}

#[test]
fn map_lookup_handles_sparse_maps_and_missing_maps() {
    let map0 = UioMap {
        index: 0,
        name: String::new(),
        addr: 0xff220000,
        size: 0x1000,
        offset: 0,
    };
    let map2 = UioMap {
        index: 2,
        name: String::new(),
        addr: 0xff230000,
        size: 0x1000,
        offset: 0,
    };
    let device = empty_uio_device("d", 0, vec![map0, map2]);
    assert_eq!(find_map_by_index(&device, 2).unwrap().addr, 0xff230000);
    assert!(matches!(
        find_map_by_index(&device, 1),
        Err(UioError::MapNotFound)
    ));
    let mapless = empty_uio_device("d", 0, vec![]);
    assert!(matches!(
        find_map_by_index(&mapless, 0),
        Err(UioError::NoMaps)
    ));
}

// ---------------------------------------------------------------------------
// MMIO bounds/alignment/layout and mapping lifetime
// ---------------------------------------------------------------------------

#[test]
fn mmio_bounds_and_alignment_checks_happen_before_access() {
    let mut storage = Aligned([0u8; 32]);
    let ptr = storage.0.as_mut_ptr();
    let mmio = unsafe { Mmio::from_raw(ptr, storage.0.len()) };

    mmio.write32(28, 0x11223344).unwrap();
    assert_eq!(mmio.read32(28).unwrap(), 0x11223344);
    assert_eq!(mmio.read32(29), Err(AccessError::AccessOutOfBounds));
    assert_eq!(mmio.write32(29, 0), Err(AccessError::AccessOutOfBounds));
    assert_eq!(mmio.read8(32), Err(AccessError::AccessOutOfBounds));
    assert_eq!(mmio.read32(1), Err(AccessError::AccessMisaligned));
    assert_eq!(mmio.write32(2, 0), Err(AccessError::AccessMisaligned));
    assert_eq!(mmio.read16(1), Err(AccessError::AccessMisaligned));
    assert_eq!(mmio.write16(3, 0), Err(AccessError::AccessMisaligned));
    mmio.validate_range(4, 24, 4).unwrap();
    assert_eq!(
        mmio.validate_range(28, 8, 4),
        Err(AccessError::AccessOutOfBounds)
    );
    assert_eq!(
        mmio.validate_range(1, 4, 4),
        Err(AccessError::AccessMisaligned)
    );
    assert_eq!(
        mmio.validate_range(0, 4, 0),
        Err(AccessError::AccessMisaligned)
    );
    assert_eq!(mmio.read64(2), Err(AccessError::AccessMisaligned));
    assert_eq!(mmio.write64(6, 0), Err(AccessError::AccessMisaligned));
    assert_eq!(mmio.read64(28), Err(AccessError::AccessOutOfBounds));
    mmio.write8(31, 0xaa).unwrap();
    assert_eq!(mmio.read8(31).unwrap(), 0xaa);
}

#[test]
fn mmio_accessors_use_little_endian_ordered_bus_words() {
    let mut storage = Aligned([0u8; 16]);
    let ptr = storage.0.as_mut_ptr();
    let mmio = unsafe { Mmio::from_raw(ptr, storage.0.len()) };

    mmio.write8(0, 0x12).unwrap();
    mmio.write16(2, 0x3456).unwrap();
    mmio.write32(4, 0x789abcde).unwrap();
    mmio.write64(8, 0x0123456789abcdef).unwrap();
    assert_eq!(mmio.read8(0).unwrap(), 0x12);
    assert_eq!(mmio.read16(2).unwrap(), 0x3456);
    assert_eq!(mmio.read32(4).unwrap(), 0x789abcde);
    assert_eq!(mmio.read64(8).unwrap(), 0x0123456789abcdef);

    assert_eq!(mmio.read32(8).unwrap(), 0x89abcdef);
    assert_eq!(mmio.read32(12).unwrap(), 0x01234567);
    assert_eq!(
        &storage.0[8..16],
        &[0xef, 0xcd, 0xab, 0x89, 0x67, 0x45, 0x23, 0x01]
    );
}

#[test]
fn mmio_clone_keeps_the_mapping_alive_after_owner_drop() {
    let page = page_size();
    let fixture = Fixture::new("mmap-lifetime");
    fixture.add_device(
        3,
        "mapped",
        &[FixtureMap {
            index: 0,
            name: "fixture",
            addr: 0xff220000,
            size: page * 2,
            offset: 0,
        }],
        page * 2,
    );
    let map = UioMap {
        index: 0,
        name: "fixture".to_string(),
        addr: 0xff220000,
        size: page * 2,
        offset: 0,
    };
    let path = fixture.dev_file(3);
    let mapped = MappedMap::open_path(path.to_str().unwrap(), &map, page, 16).unwrap();
    let mmio = mapped.mmio();
    let clone = mmio.clone();
    // The owner is gone; both cloned views still carry the live mapping.
    drop(mapped);
    clone.write32(0, 0x11223344).unwrap();
    assert_eq!(mmio.read32(0).unwrap(), 0x11223344);
    clone.write32(4, 0xaabbccdd).unwrap();
    drop(mmio);
    // Last view still alive after the other clone dropped.
    assert_eq!(clone.read32(4).unwrap(), 0xaabbccdd);
    drop(clone);
    assert_eq!(
        fixture.read_file(3, 0, 8),
        [0x44, 0x33, 0x22, 0x11, 0xdd, 0xcc, 0xbb, 0xaa]
    );
}

#[test]
fn mapped_map_uses_map_index_offset_and_sysfs_offset() {
    let page = page_size();
    let fixture = Fixture::new("mmap-open");
    fixture.add_device(
        0,
        "mapped",
        &[], // custom path below
        0,
    );
    let map = UioMap {
        index: 1,
        name: "fixture".to_string(),
        addr: 0xff220000,
        size: page * 2,
        offset: 0x120,
    };
    let path = fixture.temp.path().join("uio0");
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(true)
        .open(&path)
        .unwrap();
    file.set_len(page * 3).unwrap();
    file.write_all_at(&[0x44, 0x33, 0x22, 0x11], page + map.offset)
        .unwrap();

    let mapped = MappedMap::open_path(path.to_str().unwrap(), &map, page, 16).unwrap();
    let mmio = mapped.mmio();
    assert_eq!(mmio.len(), 16);
    assert_eq!(mmio.read32(0).unwrap(), 0x11223344);
    assert_eq!(mmio.read32(16), Err(AccessError::AccessOutOfBounds));
    mmio.write32(4, 0xaabbccdd).unwrap();
    assert_eq!(mmio.read32(4).unwrap(), 0xaabbccdd);
    drop(mapped);
    drop(mmio);

    let mut readback = [0u8; 4];
    file.read_exact_at(&mut readback, page + map.offset + 4)
        .unwrap();
    assert_eq!(readback, [0xdd, 0xcc, 0xbb, 0xaa]);
}

#[test]
fn mapped_map_validation_failures_do_not_open_the_path() {
    let page = page_size();
    let mut bad = UioMap {
        index: 0,
        name: String::new(),
        addr: 0xff220000,
        size: 0x2000,
        offset: page,
    };
    assert!(matches!(
        MappedMap::open_path("/definitely/not/a/uio/device", &bad, page, 0x1000),
        Err(UioError::MapOffsetOutOfRange)
    ));
    bad = UioMap {
        index: 0,
        name: String::new(),
        addr: 0xff220000,
        size: 0x2000,
        offset: 0,
    };
    match MappedMap::open_path("/definitely/not/a/uio/device", &bad, page, 0x1000) {
        Err(UioError::Io(err)) => assert_eq!(err.kind(), std::io::ErrorKind::NotFound),
        other => panic!("expected Io NotFound, got {other:?}"),
    }
    assert!(matches!(
        MappedMap::open_path("/definitely/not/a/uio/device", &bad, page, 0x3000),
        Err(UioError::InvalidResourceLength)
    ));
}

#[test]
fn open_map_in_reports_missing_maps_and_missing_device_files() {
    let page = page_size();
    let map = UioMap {
        index: 0,
        name: String::new(),
        addr: 0xff220000,
        size: 0x2000,
        offset: 0,
    };
    let device = empty_uio_device("ghrd-bram", 7, vec![map]);
    assert!(matches!(
        open_map_in("/tmp", &device, 3, page, 0x1000),
        Err(UioError::MapNotFound)
    ));
    match open_map_in("/definitely/not/a/dev/root", &device, 0, page, 0x1000) {
        Err(UioError::Io(err)) => assert_eq!(err.kind(), std::io::ErrorKind::NotFound),
        other => panic!("expected Io NotFound, got {other:?}"),
    }
}

// ---------------------------------------------------------------------------
// BRAM protocol (staging, verification, handoff, result)
// ---------------------------------------------------------------------------

#[test]
fn payload_range_validation_rejects_before_after_overflow_and_zero() {
    assert!(Bram::validate_payload_range(platform::PAYLOAD_BASE, 1).is_ok());
    assert!(Bram::validate_payload_range(platform::PAYLOAD_END - 1, 1).is_ok());
    assert!(Bram::validate_payload_range(platform::PAYLOAD_BASE, platform::PAYLOAD_SIZE).is_ok());

    assert!(matches!(
        Bram::validate_payload_range(platform::PAYLOAD_BASE, 0),
        Err(BramError::ImageEmpty)
    ));
    for (base, len) in [
        (platform::PAYLOAD_BASE - 1, 1),
        (platform::PAYLOAD_END, 1),
        (platform::PAYLOAD_END + 1, 1),
        (platform::PAYLOAD_END - 4, 8),
        (platform::PAYLOAD_BASE, platform::PAYLOAD_SIZE + 1),
        (platform::PAYLOAD_BASE, u64::MAX),
    ] {
        assert!(
            matches!(
                Bram::validate_payload_range(base, len),
                Err(BramError::ImageOutOfPayloadRegion)
            ),
            "base={base:#x} len={len}"
        );
    }
}

#[test]
fn load_image_stages_words_and_tail_bytes_then_verifies() {
    let mut ram_words = vec![0xAAAAAAAAu32; (platform::RAM_SIZE / 4) as usize];
    let mmio = mmio_from_buffer(&mut ram_words);
    let bram = Bram::from_mmio(mmio.clone());
    let image = [0x11u8, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88, 0x99, 0xFE];
    bram.load_image(&image, platform::PAYLOAD_BASE).unwrap();

    let start = (platform::PAYLOAD_BASE - platform::RAM_BASE) as usize;
    assert_eq!(fixture_slice(&ram_words, start / 4, image.len()), image);
    assert_eq!(ram_byte(&ram_words, start + image.len()), 0xAA);
    assert_eq!(ram_byte(&ram_words, start - 1), 0xAA);
    assert_eq!(mmio.read32(start).unwrap(), 0x44332211);

    // Unaligned base works byte-by-byte without touching neighbors.
    ram_words.fill(0xAAAAAAAA);
    let unaligned = platform::PAYLOAD_BASE + 2;
    bram.load_image(&image, unaligned).unwrap();
    let ustart = (unaligned - platform::RAM_BASE) as usize;
    let mut staged = Vec::with_capacity(image.len());
    for index in 0..image.len() {
        staged.push(ram_byte(&ram_words, ustart + index));
    }
    assert_eq!(staged, image);
    assert_eq!(ram_byte(&ram_words, ustart - 1), 0xAA);
    assert_eq!(ram_byte(&ram_words, ustart + image.len()), 0xAA);
}

#[test]
fn load_image_records_all_writes_before_readback_verification() {
    let mut ram_words = vec![0u32; (platform::RAM_SIZE / 4) as usize];
    let log = AccessLog::new();
    let mmio = mmio_from_buffer_logged(&mut ram_words, &log);
    let bram = Bram::from_mmio(mmio);
    let image = [1u8, 2, 3, 4, 5, 6, 7, 8, 9];
    bram.load_image(&image, platform::PAYLOAD_BASE).unwrap();

    let events = log.events();
    assert!(!events.is_empty());
    let first_read = events.iter().position(|event| !event.write).unwrap();
    assert!(events[..first_read].iter().all(|event| event.write));
    assert!(events[first_read..].iter().all(|event| !event.write));
    assert_eq!(
        events
            .iter()
            .filter(|event| event.write)
            .map(|event| (event.offset, event.width))
            .collect::<Vec<_>>(),
        vec![
            (platform::PAYLOAD_BASE as usize, 4),
            (platform::PAYLOAD_BASE as usize + 4, 4),
            (platform::PAYLOAD_BASE as usize + 8, 1),
        ]
    );
    assert_eq!(
        events
            .iter()
            .filter(|event| !event.write)
            .map(|event| (event.offset, event.width))
            .collect::<Vec<_>>(),
        vec![
            (platform::PAYLOAD_BASE as usize, 4),
            (platform::PAYLOAD_BASE as usize + 4, 4),
            (platform::PAYLOAD_BASE as usize + 8, 1),
        ]
    );
}

#[test]
fn load_image_rejects_out_of_region_staging_before_writing_anything() {
    let mut ram_words = vec![0xAAAAAAAAu32; (platform::RAM_SIZE / 4) as usize];
    let mmio = mmio_from_buffer(&mut ram_words);
    let bram = Bram::from_mmio(mmio);
    let image = [1u8, 2, 3, 4];

    for (base, len) in [
        (platform::PAYLOAD_END - 1, 2usize),
        (platform::PAYLOAD_END, 1),
        (platform::PAYLOAD_END + 1, 1),
        (platform::PAYLOAD_BASE - 1, 1),
    ] {
        assert!(
            matches!(
                bram.load_image(&image[..len], base),
                Err(BramError::ImageOutOfPayloadRegion)
            ),
            "base={base:#x} len={len}"
        );
    }
    assert!(matches!(
        bram.load_image(&[], platform::PAYLOAD_BASE),
        Err(BramError::ImageEmpty)
    ));
    assert!(matches!(
        bram.load_image(&image, u64::MAX),
        Err(BramError::ImageOutOfPayloadRegion)
    ));
    let oversize = vec![0x5Au8; (platform::PAYLOAD_SIZE + 1) as usize];
    assert!(matches!(
        bram.load_image(&oversize, platform::PAYLOAD_BASE),
        Err(BramError::ImageOutOfPayloadRegion)
    ));
    assert!(ram_words.iter().all(|word| *word == 0xAAAAAAAA));
}

#[test]
fn verify_image_reports_the_first_mismatching_byte() {
    let mut ram_words = vec![0u32; (platform::RAM_SIZE / 4) as usize];
    let mmio = mmio_from_buffer(&mut ram_words);
    let bram = Bram::from_mmio(mmio.clone());
    let image = [1u8, 2, 3, 4, 5, 6, 7, 8];
    bram.load_image(&image, platform::PAYLOAD_BASE).unwrap();
    bram.verify_image(&image, platform::PAYLOAD_BASE).unwrap();

    let start = (platform::PAYLOAD_BASE - platform::RAM_BASE) as usize;
    mmio.write8(start + 5, 0xFF).unwrap();
    assert!(matches!(
        bram.verify_image(&image, platform::PAYLOAD_BASE),
        Err(BramError::ImageVerifyMismatch(5))
    ));
}

#[test]
fn handoff_and_result_area_decode_from_fake_mmio() {
    let mut words = vec![0u32; 0x5000 / 4];
    let mmio = mmio_from_buffer(&mut words);
    let bram = Bram::from_mmio(mmio.clone());
    let blank = bram.handoff().unwrap();
    assert_eq!(blank.magic, 0);
    assert!(!blank.is_accepted());
    assert_eq!(bram.result_area().unwrap().magic, 0);

    let h = platform::HANDOFF_BASE as usize;
    mmio.write64(
        h + platform::HANDOFF_MAGIC_OFFSET as usize,
        platform::HANDOFF_MAGIC,
    )
    .unwrap();
    mmio.write64(h + platform::HANDOFF_SEQ_OFFSET as usize, 0x99)
        .unwrap();
    mmio.write64(
        h + platform::HANDOFF_STATE_OFFSET as usize,
        mailbox_protocol::HANDOFF_STATE_ACCEPTED,
    )
    .unwrap();
    mmio.write64(
        h + platform::HANDOFF_REASON_OFFSET as usize,
        platform::BOOT_REASON_NONE,
    )
    .unwrap();
    mmio.write64(h + platform::HANDOFF_ENTRY_PC_OFFSET as usize, 0x8000)
        .unwrap();
    mmio.write64(h + platform::HANDOFF_IMG_BASE_OFFSET as usize, 0x8000)
        .unwrap();
    mmio.write64(h + platform::HANDOFF_IMG_LEN_OFFSET as usize, 16)
        .unwrap();
    mmio.write64(
        h + platform::HANDOFF_MAILBOX_BASE_OFFSET as usize,
        platform::MAILBOX_BASE,
    )
    .unwrap();

    let record = bram.handoff().unwrap();
    assert_eq!(record.magic, platform::HANDOFF_MAGIC);
    assert_eq!(record.seq, 0x99);
    assert!(record.is_accepted());
    assert!(!record.is_rejected());
    assert_eq!(record.state_name(), "accepted");
    assert_eq!(record.reason_name(), "none");
    assert_eq!(record.entry_pc, 0x8000);
    assert_eq!(record.img_base, 0x8000);
    assert_eq!(record.img_len, 16);
    assert_eq!(record.mailbox_base, platform::MAILBOX_BASE);

    mmio.write64(
        (platform::RESULT_BASE + platform::RESULT_MAGIC_OFFSET) as usize,
        platform::RESULT_MAGIC,
    )
    .unwrap();
    mmio.write64(
        (platform::RESULT_BASE + platform::RESULT_COUNTER_OFFSET) as usize,
        1,
    )
    .unwrap();
    let evidence = bram.result_area().unwrap();
    assert_eq!(evidence.magic, platform::RESULT_MAGIC);
    assert_eq!(evidence.counter, 1);
}

#[test]
fn read_payload_and_peek64_stay_inside_the_payload_region() {
    let mut ram_words = vec![0u32; (platform::RAM_SIZE / 4) as usize];
    let mmio = mmio_from_buffer(&mut ram_words);
    let bram = Bram::from_mmio(mmio);
    let image = [0x93u8, 0x00, 0x10, 0x00, 0x73, 0x00, 0x10, 0x00];
    bram.load_image(&image, platform::PAYLOAD_BASE).unwrap();

    let mut out = [0u8; 8];
    bram.read_payload(0, &mut out).unwrap();
    assert_eq!(out, image);
    assert_eq!(bram.peek64(0).unwrap(), u64::from_le_bytes(image));
    assert_eq!(
        bram.read_payload(platform::PAYLOAD_SIZE - 3, &mut out),
        Err(AccessError::AccessOutOfBounds)
    );
    assert_eq!(
        bram.peek64(platform::PAYLOAD_SIZE - 4),
        Err(AccessError::AccessOutOfBounds)
    );
    assert_eq!(bram.peek64(2), Err(AccessError::AccessMisaligned));
}

#[test]
fn wait_handoff_waits_for_magic_and_matching_sequence() {
    let mut words = vec![0u32; 0x5000 / 4];
    let mmio = mmio_from_buffer(&mut words);
    let bram = Bram::from_mmio(mmio.clone());
    let h = platform::HANDOFF_BASE as usize;
    mmio.write64(
        h + platform::HANDOFF_MAGIC_OFFSET as usize,
        platform::HANDOFF_MAGIC,
    )
    .unwrap();
    mmio.write64(h + platform::HANDOFF_SEQ_OFFSET as usize, 5)
        .unwrap();

    assert!(matches!(
        bram.wait_handoff(9, 1),
        Err(HandoffWaitError::Timeout)
    ));
    mmio.write64(h + platform::HANDOFF_SEQ_OFFSET as usize, 9)
        .unwrap();
    let record = bram.wait_handoff(9, 100).unwrap();
    assert_eq!(record.seq, 9);
}

#[test]
fn bram_open_stages_an_image_end_to_end_through_a_mapped_fixture() {
    let fixture = Fixture::new("bram-open");
    fixture.add_bram_device(4);
    let bram = Bram::open(&fixture.config(), bram_protocol::DEVICE_NAME, 0).unwrap();
    assert_eq!(bram.index, 4);
    assert_eq!(bram.mmio.len(), platform::RAM_SIZE as usize);
    let plan = bram.plan.as_ref().unwrap();
    assert_eq!(plan.physical_start, GHRD_BRAM_ADDR);
    assert_eq!(plan.mappable_length, GHRD_BRAM_SIZE);

    let image = [
        0x93u8, 0x00, 0x10, 0x00, 0x73, 0x00, 0x10, 0x00, 0, 0, 0, 0, 0x6F, 0x00,
    ];
    bram.load_image(&image, platform::PAYLOAD_BASE).unwrap();
    assert_eq!(
        fixture.read_file(4, platform::PAYLOAD_BASE, image.len()),
        image
    );
    let mut read_back = [0u8; 14];
    bram.read_payload(0, &mut read_back).unwrap();
    assert_eq!(read_back, image);

    // Cloned MMIO view outlives the Bram owner and still keeps the mapping.
    let view = bram.mmio.clone();
    drop(bram);
    assert_eq!(
        view.read32(platform::PAYLOAD_BASE as usize).unwrap(),
        0x00100093
    );
}

#[test]
fn bram_open_refuses_wrong_window_and_missing_device() {
    let fixture = Fixture::new("bram-open-errors");
    fixture.add_device(
        0,
        bram_protocol::DEVICE_NAME,
        &[FixtureMap {
            index: 0,
            name: "bram",
            addr: 0xff200000,
            size: GHRD_BRAM_SIZE,
            offset: 0,
        }],
        GHRD_BRAM_SIZE,
    );
    assert!(matches!(
        Bram::open(&fixture.config(), bram_protocol::DEVICE_NAME, 0),
        Err(UioError::GhrdBramRangeMismatch)
    ));
    assert!(matches!(
        Bram::open(&fixture.config(), "not-the-bram", 0),
        Err(UioError::DeviceNotFound)
    ));
}

// ---------------------------------------------------------------------------
// Mailbox protocol and sequencing
// ---------------------------------------------------------------------------

#[test]
fn write_staging_stores_ordered_halves_and_read_staging_assembles() {
    let (words, mmio) = fake_mbox_window();
    let mbox = Mailbox::from_mmio(mmio.clone());
    mbox.write_staging(0x8004, 0x8000, 0x18000, platform::MBOX_CMD_BOOT, 0x11223344)
        .unwrap();

    assert_eq!(
        mmio.read32(platform::MBOX_ENTRY_PC as usize).unwrap(),
        0x00008004
    );
    assert_eq!(
        mmio.read32(platform::MBOX_ENTRY_PC as usize + 4).unwrap(),
        0
    );
    assert_eq!(
        mmio.read32(platform::MBOX_IMG_BASE as usize).unwrap(),
        0x00008000
    );
    assert_eq!(
        mmio.read32(platform::MBOX_IMG_BASE as usize + 4).unwrap(),
        0
    );
    assert_eq!(
        mmio.read32(platform::MBOX_IMG_LEN as usize).unwrap(),
        0x00018000
    );
    assert_eq!(mmio.read32(platform::MBOX_IMG_LEN as usize + 4).unwrap(), 0);
    assert_eq!(
        mmio.read32(platform::MBOX_REQ_META as usize).unwrap(),
        0x00000001
    );
    assert_eq!(
        mmio.read32(platform::MBOX_REQ_META as usize + 4).unwrap(),
        0x11223344
    );

    let staged = mbox.read_staging().unwrap();
    assert_eq!(staged.entry_pc, 0x8004);
    assert_eq!(staged.img_base, 0x8000);
    assert_eq!(staged.img_len, 0x18000);
    assert_eq!(staged.cmd, platform::MBOX_CMD_BOOT);
    assert_eq!(staged.seq, 0x11223344);

    assert!(matches!(
        mbox.stage_request(0, 0, 0, platform::MBOX_CMD_BOOT, 1u64 << 32),
        Err(MailboxError::SequenceOutOfRange)
    ));
    assert_eq!(
        mmio.read32(platform::MBOX_REQ_META as usize + 4).unwrap(),
        0x11223344
    );
    drop(words);
}

#[test]
fn verify_staging_detects_readback_mismatch() {
    let (_words, mmio) = fake_mbox_window();
    let mbox = Mailbox::from_mmio(mmio.clone());
    mbox.stage_request(0x8000, 0x8000, 16, platform::MBOX_CMD_BOOT, 3)
        .unwrap();
    mbox.verify_staging(0x8000, 0x8000, 16, platform::MBOX_CMD_BOOT, 3)
        .unwrap();
    mmio.write32(platform::MBOX_IMG_LEN as usize + 4, 0xDEAD)
        .unwrap();
    assert!(matches!(
        mbox.verify_staging(0x8000, 0x8000, 16, platform::MBOX_CMD_BOOT, 3),
        Err(MailboxError::StagingMismatch)
    ));
}

#[test]
fn mailbox_id_and_caps_reject_non_ingrid_or_wrong_version() {
    let (_words, mmio) = fake_mbox_window();
    let mbox = Mailbox::from_mmio(mmio.clone());
    assert!(matches!(mbox.id(), Err(MailboxError::NotIngridMbox)));

    mmio.write64(platform::MBOX_ID as usize, platform::MBOX_ID_VALUE)
        .unwrap();
    assert_eq!(mbox.id().unwrap(), platform::MBOX_ID_VALUE);
    assert!(matches!(mbox.caps(), Err(MailboxError::NotIngridMbox)));

    mmio.write64(platform::MBOX_CAPS as usize, platform::MBOX_CAPS_VALUE)
        .unwrap();
    let caps = mbox.caps().unwrap();
    assert_eq!(caps.version, 1);
    assert!(caps.stage_shadow);
    assert!(caps.seq_ack);
    assert!(caps.overrun_flag);
    assert!(caps.ack_error_flag);
    assert!(caps.doorbell_count);
    assert_eq!(caps.raw, platform::MBOX_CAPS_VALUE);

    mmio.write64(
        platform::MBOX_CAPS as usize,
        platform::MBOX_CAPS_VALUE ^ 0x0002,
    )
    .unwrap();
    assert!(matches!(mbox.caps(), Err(MailboxError::NotIngridMbox)));
}

#[test]
fn irq_and_core_status_decode_all_documented_fields() {
    let (_words, mmio) = fake_mbox_window();
    let mbox = Mailbox::from_mmio(mmio.clone());

    let irq_raw = (0xCAFEu64 << platform::MBOX_IRQ_PENDING_SEQ_SHIFT)
        | (1u64 << platform::MBOX_IRQ_PENDING_BIT)
        | (1u64 << platform::MBOX_IRQ_OVERRUN_BIT);
    mmio.write64(platform::MBOX_IRQ_STATUS as usize, irq_raw)
        .unwrap();
    let irq = mbox.irq_status().unwrap();
    assert!(irq.pending);
    assert!(irq.overrun);
    assert!(!irq.ack_error);
    assert_eq!(irq.pending_seq, 0xCAFE);

    let status_raw = (1u64 << platform::MBOX_CORE_STATUS_READY_BIT)
        | (1u64 << platform::MBOX_CORE_STATUS_BUSY_BIT)
        | (platform::MBOX_RESULT_ACCEPTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
        | (platform::BOOT_REASON_UNEXPECTED << platform::MBOX_CORE_STATUS_REASON_SHIFT)
        | (0x42u64 << platform::MBOX_CORE_STATUS_SEQ_SHIFT);
    mmio.write64(platform::MBOX_CORE_STATUS as usize, status_raw)
        .unwrap();
    let status = mbox.core_status().unwrap();
    assert!(status.ready);
    assert!(status.busy);
    assert_eq!(status.result, CoreResult::Accepted);
    assert_eq!(status.reason, platform::BOOT_REASON_UNEXPECTED);
    assert_eq!(status.seq, 0x42);
    assert_eq!(status.result_name(), "accepted");
    assert_eq!(status.reason_name(), "unexpected");
    assert_eq!(
        boot_reason_name(platform::BOOT_REASON_BAD_ENTRY),
        "bad_entry"
    );
    assert_eq!(
        boot_reason_name(platform::BOOT_REASON_PAYLOAD_ACTIVE),
        "payload_active"
    );
    assert_eq!(boot_reason_name(platform::BOOT_REASON_INTERNAL), "internal");
    assert_eq!(boot_reason_name(0x7f), "unknown");
    assert_eq!(handoff_state_name(1), "accepted");
    assert_eq!(handoff_state_name(2), "rejected");
    assert_eq!(handoff_state_name(9), "unknown");

    mmio.write64(
        platform::MBOX_CORE_STATUS as usize,
        0x3u64 << platform::MBOX_CORE_STATUS_RESULT_SHIFT,
    )
    .unwrap();
    let weird = mbox.core_status().unwrap();
    assert_eq!(weird.result, CoreResult::Unknown(3));
    assert_eq!(weird.result_name(), "unknown");
    assert_eq!(Caps::decode(0).version, 0);
    assert_eq!(IrqStatus::decode(0).pending, false);
    assert_eq!(CoreStatus::decode(0).result, CoreResult::None);
}

#[test]
fn wait_result_handles_results_stale_sequences_timeouts_and_diagnostics() {
    let (_words, mmio) = fake_mbox_window();
    let mbox = Mailbox::from_mmio(mmio.clone());

    assert!(matches!(mbox.wait_result(1, 1), Err(WaitError::Timeout)));

    let accepted = (1u64 << platform::MBOX_CORE_STATUS_SEQ_SHIFT)
        | (platform::MBOX_RESULT_ACCEPTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
        | (1u64 << platform::MBOX_CORE_STATUS_READY_BIT);
    mmio.write64(platform::MBOX_CORE_STATUS as usize, accepted)
        .unwrap();
    let status = mbox.wait_result(1, 100).unwrap();
    assert_eq!(status.result, CoreResult::Accepted);
    assert_eq!(status.seq, 1);
    assert!(status.ready);

    assert!(matches!(
        mbox.wait_result(2, 100),
        Err(WaitError::StaleResult)
    ));

    // Previous result still visible while next request is pending: not stale.
    let pending_next =
        (2u64 << platform::MBOX_IRQ_PENDING_SEQ_SHIFT) | (1u64 << platform::MBOX_IRQ_PENDING_BIT);
    mmio.write64(platform::MBOX_IRQ_STATUS as usize, pending_next)
        .unwrap();
    assert!(matches!(mbox.wait_result(2, 1), Err(WaitError::Timeout)));

    // Request completed and ACKed between status and IRQ reads; pending_seq
    // still identifies it, so it is not stale.
    mmio.write64(
        platform::MBOX_IRQ_STATUS as usize,
        2u64 << platform::MBOX_IRQ_PENDING_SEQ_SHIFT,
    )
    .unwrap();
    assert!(matches!(mbox.wait_result(2, 1), Err(WaitError::Timeout)));

    assert!(matches!(
        mbox.wait_result(3, 100),
        Err(WaitError::StaleResult)
    ));

    mmio.write64(platform::MBOX_CORE_STATUS as usize, 0)
        .unwrap();
    mmio.write64(
        platform::MBOX_IRQ_STATUS as usize,
        1u64 << platform::MBOX_IRQ_OVERRUN_BIT,
    )
    .unwrap();
    assert!(matches!(
        mbox.wait_result(1, 1),
        Err(WaitError::DoorbellOverrun)
    ));

    mmio.write64(
        platform::MBOX_IRQ_STATUS as usize,
        1u64 << platform::MBOX_IRQ_ACK_ERROR_BIT,
    )
    .unwrap();
    assert!(matches!(mbox.wait_result(1, 1), Err(WaitError::AckError)));

    assert!(matches!(
        mbox.wait_result(1u64 << 32, 1),
        Err(WaitError::SequenceOutOfRange)
    ));
}

#[test]
fn mailbox_open_maps_fixture_verifies_identity_and_rejects_bad_windows() {
    let fixture = Fixture::new("mbox-open");
    fixture.add_mbox_device(6);
    fixture.populate_identity(6);
    let mbox = Mailbox::open(&fixture.config(), mailbox_protocol::DEVICE_NAME).unwrap();
    assert_eq!(mbox.index, 6);
    assert_eq!(mbox.mmio.len(), platform::MAILBOX_CORE_SPAN as usize);
    assert_eq!(mbox.id().unwrap(), platform::MBOX_ID_VALUE);
    assert_eq!(mbox.caps().unwrap().version, 1);
    let plan = mbox.plan.as_ref().unwrap();
    assert_eq!(plan.physical_start, platform::MAILBOX_HPS_PHYS_BASE);
    assert_eq!(plan.mmap_file_offset, 0);
    assert_eq!(plan.sysfs_offset, 0);

    // Cloned view (or the whole mailbox) can be dropped while the view lives.
    let view = mbox.mmio.clone();
    drop(mbox);
    assert_eq!(
        view.read64(platform::MBOX_ID as usize).unwrap(),
        platform::MBOX_ID_VALUE
    );

    let wrong = Fixture::new("mbox-window");
    wrong.add_device(
        0,
        mailbox_protocol::DEVICE_NAME,
        &[FixtureMap {
            index: 0,
            name: "mbox",
            addr: 0xff200000,
            size: platform::MAILBOX_HPS_SPAN,
            offset: 0,
        }],
        0x1000,
    );
    assert!(matches!(
        Mailbox::open(&wrong.config(), mailbox_protocol::DEVICE_NAME),
        Err(MailboxError::MapWindowMismatch)
    ));

    assert!(matches!(
        Mailbox::open(&fixture.config(), "not-the-mailbox"),
        Err(MailboxError::DeviceNotFound)
    ));

    let tiny = Fixture::new("mbox-tiny");
    tiny.add_device(
        0,
        mailbox_protocol::DEVICE_NAME,
        &[FixtureMap {
            index: 0,
            name: "mbox",
            addr: platform::MAILBOX_HPS_PHYS_BASE,
            size: 0x80,
            offset: 0,
        }],
        0x1000,
    );
    assert!(matches!(
        Mailbox::open(&tiny.config(), mailbox_protocol::DEVICE_NAME),
        Err(MailboxError::InvalidResourceLength)
    ));
}

// ---------------------------------------------------------------------------
// Boot staging, handoff, doorbell ordering, and fixture facade flows
// ---------------------------------------------------------------------------

#[test]
fn boot_orders_identity_image_staging_readback_doorbell_then_polling() {
    let mut mbox_words = vec![0u32; (platform::MAILBOX_CORE_SPAN / 4) as usize];
    let mut ram_words = vec![0u32; (platform::RAM_SIZE / 4) as usize];
    for word in &mut ram_words {
        *word = 0xAAAAAAAA;
    }
    let mbox_base = mbox_words.as_mut_ptr() as usize;
    let ram_base = ram_words.as_mut_ptr() as usize;

    // Pre-populate contract registers before attaching the recording views.
    {
        let setup = mmio_from_buffer(&mut mbox_words);
        setup
            .write64(platform::MBOX_ID as usize, platform::MBOX_ID_VALUE)
            .unwrap();
        let accepted = (5u64 << platform::MBOX_CORE_STATUS_SEQ_SHIFT)
            | (platform::MBOX_RESULT_ACCEPTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
            | (1u64 << platform::MBOX_CORE_STATUS_READY_BIT);
        setup
            .write64(platform::MBOX_CORE_STATUS as usize, accepted)
            .unwrap();
    }

    let log = AccessLog::new();
    let mailbox_mmio = mmio_from_buffer_logged(&mut mbox_words, &log);
    let bram_mmio = mmio_from_buffer_logged(&mut ram_words, &log);
    let mailbox = Mailbox::from_mmio(mailbox_mmio);
    let bram = Bram::from_mmio(bram_mmio);

    let image = [0x13u8, 0x05, 0x00, 0x00, 0x6F, 0x00, 0x00, 0x00, 0xAA];
    let status = boot::execute(
        &mailbox,
        &bram,
        &image,
        &BootOptions {
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE + 4,
            seq: 5,
            timeout_ms: 100,
            cmd: platform::MBOX_CMD_BOOT,
        },
    )
    .unwrap();
    assert_eq!(status.result, CoreResult::Accepted);
    assert_eq!(status.seq, 5);

    // Image committed, fields staged, doorbell value present.
    assert_eq!(
        fixture_slice(&ram_words, (platform::PAYLOAD_BASE / 4) as usize, 9),
        image
    );
    let staged = mailbox.read_staging().unwrap();
    assert_eq!(staged.entry_pc, platform::PAYLOAD_BASE + 4);
    assert_eq!(staged.img_base, platform::PAYLOAD_BASE);
    assert_eq!(staged.img_len, image.len() as u64);
    assert_eq!(staged.cmd, platform::MBOX_CMD_BOOT);
    assert_eq!(staged.seq, 5);
    assert_eq!(
        mailbox
            .mmio
            .read32(platform::MBOX_DOORBELL as usize)
            .unwrap(),
        1
    );

    let events = log.events();
    // 1. Identity is read first, before any device write.
    assert_eq!(events[0].base, mbox_base);
    assert!(!events[0].write);
    assert_eq!(events[0].offset, platform::MBOX_ID as usize);
    assert_eq!(events[0].width, 4);
    assert_eq!(events[0].value, platform::MBOX_ID_VALUE & 0xFFFF_FFFF);
    assert_eq!(events[1].base, mbox_base);
    assert!(!events[1].write);
    assert_eq!(events[1].offset, platform::MBOX_ID as usize + 4);
    let first_write = events.iter().position(|event| event.write).unwrap();
    assert!(first_write > 1);
    assert!(
        events[..first_write]
            .iter()
            .all(|event| event.base == mbox_base && !event.write)
    );

    // 2. All BRAM image writes + readback verification precede staging writes.
    let first_staging_write = events
        .iter()
        .position(|event| {
            event.write
                && event.base == mbox_base
                && event.offset == platform::MBOX_ENTRY_PC as usize
        })
        .unwrap();
    let bram_events: Vec<_> = events
        .iter()
        .filter(|event| event.base == ram_base)
        .collect();
    assert!(!bram_events.is_empty());
    assert!(
        events
            .iter()
            .enumerate()
            .filter(|(_, event)| event.base == ram_base)
            .all(|(index, _)| index < first_staging_write)
    );
    let bram_first_read = bram_events.iter().position(|event| !event.write).unwrap();
    assert!(
        bram_events[..bram_first_read]
            .iter()
            .all(|event| event.write)
    );
    assert!(
        bram_events[bram_first_read..]
            .iter()
            .all(|event| !event.write)
    );

    // 3. Staging writes are ordered low/high 32-bit halves for each field,
    //    followed by readback of every staged field, then the single doorbell.
    let staging_writes: Vec<_> = events
        .iter()
        .filter(|event| {
            event.write
                && event.base == mbox_base
                && event.offset >= platform::MBOX_ENTRY_PC as usize
                && event.offset < platform::MBOX_DOORBELL as usize
        })
        .map(|event| (event.offset, event.width))
        .collect();
    assert_eq!(
        staging_writes,
        vec![
            (0x10, 4),
            (0x14, 4),
            (0x18, 4),
            (0x1c, 4),
            (0x20, 4),
            (0x24, 4),
            (0x28, 4),
            (0x2c, 4),
        ]
    );
    let doorbell_indices: Vec<_> = events
        .iter()
        .enumerate()
        .filter(|(_, event)| {
            event.write
                && event.base == mbox_base
                && event.offset == platform::MBOX_DOORBELL as usize
        })
        .map(|(index, _)| index)
        .collect();
    assert_eq!(doorbell_indices.len(), 1);
    let doorbell = doorbell_indices[0];
    assert_eq!(events[doorbell].width, 4);
    assert_eq!(events[doorbell].value, 1);
    assert_eq!(doorbell, first_staging_write + 16);
    // The 8 reads immediately before the doorbell are the staging readback.
    let readback_offsets: Vec<_> = events[first_staging_write + 8..doorbell]
        .iter()
        .map(|event| (event.write, event.offset, event.width))
        .collect();
    assert_eq!(
        readback_offsets,
        vec![
            (false, 0x10, 4),
            (false, 0x14, 4),
            (false, 0x18, 4),
            (false, 0x1c, 4),
            (false, 0x20, 4),
            (false, 0x24, 4),
            (false, 0x28, 4),
            (false, 0x2c, 4),
        ]
    );
    // 4. Everything after the doorbell is read-only polling of CORE_STATUS.
    assert!(
        events[doorbell + 1..]
            .iter()
            .all(|event| !event.write && event.base == mbox_base)
    );
    assert_eq!(
        events[doorbell + 1].offset,
        platform::MBOX_CORE_STATUS as usize
    );
}

#[test]
fn boot_refuses_bad_mailbox_before_touching_ram_or_staging() {
    let mut ram_words = vec![0xAAAAAAAAu32; (platform::RAM_SIZE / 4) as usize];
    let mut mbox_words = vec![0u32; (platform::MAILBOX_CORE_SPAN / 4) as usize];
    let mbox_ptr = mbox_words.as_mut_ptr().cast::<u8>();
    let ram_ptr = ram_words.as_mut_ptr().cast::<u8>();
    let mailbox = Mailbox::from_mmio(unsafe {
        Mmio::from_raw(mbox_ptr, platform::MAILBOX_CORE_SPAN as usize)
    });
    let bram = Bram::from_mmio(unsafe { Mmio::from_raw(ram_ptr, platform::RAM_SIZE as usize) });
    let image = [1u8, 2, 3, 4];
    assert!(matches!(
        boot::execute(
            &mailbox,
            &bram,
            &image,
            &BootOptions {
                base: platform::PAYLOAD_BASE,
                entry: platform::PAYLOAD_BASE,
                seq: 1,
                timeout_ms: 10,
                cmd: platform::MBOX_CMD_BOOT,
            }
        ),
        Err(BootError::Mailbox(MailboxError::NotIngridMbox))
    ));
    assert!(ram_words.iter().all(|word| *word == 0xAAAAAAAA));
    assert_eq!(
        mailbox
            .mmio
            .read64(platform::MBOX_ENTRY_PC as usize)
            .unwrap(),
        0
    );
}

#[test]
fn ingrid_hps_boot_run_stages_and_accepts_a_fixture_handoff() {
    let fixture = Fixture::new("hps-boot-run");
    fixture.add_mbox_device(0);
    fixture.add_bram_device(2);
    fixture.populate_identity(0);
    let accepted = (5u64 << platform::MBOX_CORE_STATUS_SEQ_SHIFT)
        | (platform::MBOX_RESULT_ACCEPTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
        | (1u64 << platform::MBOX_CORE_STATUS_READY_BIT);
    fixture.write_u64(0, platform::MBOX_CORE_STATUS, accepted);
    fixture.populate_handoff(
        2,
        5,
        mailbox_protocol::HANDOFF_STATE_ACCEPTED,
        platform::BOOT_REASON_NONE,
        platform::PAYLOAD_BASE + 4,
    );
    fixture.write_u64(
        2,
        platform::RESULT_BASE + platform::RESULT_MAGIC_OFFSET,
        platform::RESULT_MAGIC,
    );
    fixture.write_u64(
        2,
        platform::RESULT_BASE + platform::RESULT_COUNTER_OFFSET,
        7,
    );
    let payload = [0x13u8, 0x05, 0x00, 0x00, 0x6F, 0x00, 0x00, 0x00];
    let payload_path = fixture.temp.path().join("payload.bin");
    fs::write(&payload_path, payload).unwrap();

    let hps = IngridHps::new(fixture.config());
    let outcome = hps
        .boot_run(&BootRunOptions {
            payload_path: payload_path.to_str().unwrap().to_string(),
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE + 4,
            seq: Some(5),
            timeout_ms: 100,
        })
        .unwrap();
    assert_eq!(outcome.payload_len, payload.len());
    assert_eq!(outcome.status.result, CoreResult::Accepted);
    assert_eq!(outcome.status.seq, 5);
    let handoff = outcome.handoff.unwrap();
    assert_eq!(handoff.seq, 5);
    assert!(handoff.is_accepted());
    assert_eq!(handoff.entry_pc, platform::PAYLOAD_BASE + 4);
    let evidence = outcome.evidence.unwrap();
    assert!(evidence.published);
    assert!(!evidence.advancing);
    assert_eq!(evidence.second.counter, 7);

    assert_eq!(
        fixture.read_file(2, platform::PAYLOAD_BASE, payload.len()),
        payload
    );
    assert_eq!(
        fixture.read_u64(0, platform::MBOX_ENTRY_PC),
        platform::PAYLOAD_BASE + 4
    );
    assert_eq!(
        fixture.read_u64(0, platform::MBOX_IMG_BASE),
        platform::PAYLOAD_BASE
    );
    assert_eq!(
        fixture.read_u64(0, platform::MBOX_IMG_LEN),
        payload.len() as u64
    );
    assert_eq!(
        fixture.read_u64(0, platform::MBOX_REQ_META),
        (5u64 << 32) | platform::MBOX_CMD_BOOT
    );
    assert_eq!(
        fixture.read_file(0, platform::MBOX_DOORBELL, 4),
        [1, 0, 0, 0]
    );
}

#[test]
fn ingrid_hps_boot_run_handles_rejection_timeout_and_bad_inputs() {
    let fixture = Fixture::new("hps-boot-errors");
    fixture.add_mbox_device(0);
    fixture.add_bram_device(1);
    fixture.populate_identity(0);
    let payload = [1u8, 2, 3, 4];
    let payload_path = fixture.temp.path().join("payload.bin");
    fs::write(&payload_path, payload).unwrap();
    let hps = IngridHps::new(fixture.config());

    // Rejected: no handoff/evidence wait, still staged and doorbelled.
    let rejected = (6u64 << platform::MBOX_CORE_STATUS_SEQ_SHIFT)
        | (platform::MBOX_RESULT_REJECTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
        | (1u64 << platform::MBOX_CORE_STATUS_READY_BIT)
        | (platform::BOOT_REASON_BAD_IMAGE << platform::MBOX_CORE_STATUS_REASON_SHIFT);
    fixture.write_u64(0, platform::MBOX_CORE_STATUS, rejected);
    let outcome = hps
        .boot_run(&BootRunOptions {
            payload_path: payload_path.to_str().unwrap().to_string(),
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            seq: Some(6),
            timeout_ms: 100,
        })
        .unwrap();
    assert_eq!(outcome.status.result, CoreResult::Rejected);
    assert_eq!(outcome.status.reason, platform::BOOT_REASON_BAD_IMAGE);
    assert!(outcome.handoff.is_none());
    assert!(outcome.evidence.is_none());
    assert_eq!(fixture.read_file(1, platform::PAYLOAD_BASE, 4), payload);
    assert_eq!(
        fixture.read_file(0, platform::MBOX_DOORBELL, 4),
        [1, 0, 0, 0]
    );

    // Timeout with no core result.
    fixture.write_u64(0, platform::MBOX_CORE_STATUS, 0);
    assert!(matches!(
        hps.boot_run(&BootRunOptions {
            payload_path: payload_path.to_str().unwrap().to_string(),
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            seq: Some(7),
            timeout_ms: 1,
        }),
        Err(HpsError::Boot(BootError::Wait(WaitError::Timeout)))
    ));

    // Missing and oversized payload errors happen before staging.
    assert!(matches!(
        hps.boot_run(&BootRunOptions {
            payload_path: "/definitely/not/a/payload".to_string(),
            seq: Some(8),
            ..BootRunOptions::default()
        }),
        Err(HpsError::Boot(BootError::PayloadRead(_, _)))
    ));
    let oversized_path = fixture.temp.path().join("oversized.bin");
    File::create(&oversized_path)
        .unwrap()
        .set_len(platform::PAYLOAD_SIZE + 1)
        .unwrap();
    assert!(matches!(
        hps.boot_run(&BootRunOptions {
            payload_path: oversized_path.to_str().unwrap().to_string(),
            seq: Some(9),
            ..BootRunOptions::default()
        }),
        Err(HpsError::Boot(BootError::PayloadTooLarge(_)))
    ));

    // Empty payload reaches BRAM validation after ID verification.
    let empty_path = fixture.temp.path().join("empty.bin");
    fs::write(&empty_path, []).unwrap();
    assert!(matches!(
        hps.boot_run(&BootRunOptions {
            payload_path: empty_path.to_str().unwrap().to_string(),
            seq: Some(10),
            ..BootRunOptions::default()
        }),
        Err(HpsError::Boot(BootError::Bram(BramError::ImageEmpty)))
    ));
}

#[test]
fn ingrid_hps_boot_run_refuses_wrong_mailbox_identity_before_writes() {
    let fixture = Fixture::new("hps-boot-badid");
    fixture.add_mbox_device(0);
    fixture.add_bram_device(1);
    fixture.write_u64(0, platform::MBOX_ID, 0xDEADBEEF);
    let payload_path = fixture.temp.path().join("payload.bin");
    fs::write(&payload_path, [1u8, 2, 3, 4]).unwrap();
    let hps = IngridHps::new(fixture.config());
    assert!(matches!(
        hps.boot_run(&BootRunOptions {
            payload_path: payload_path.to_str().unwrap().to_string(),
            seq: Some(1),
            ..BootRunOptions::default()
        }),
        Err(HpsError::Mailbox(MailboxError::NotIngridMbox))
    ));
    assert_eq!(
        fixture.read_file(1, platform::PAYLOAD_BASE, 4),
        vec![0, 0, 0, 0]
    );
    assert_eq!(fixture.read_u64(0, platform::MBOX_ENTRY_PC), 0);
}

#[test]
fn ingrid_hps_facade_reports_uio_and_mailbox_info_from_fixture() {
    let fixture = Fixture::new("hps-facade");
    fixture.add_mbox_device(4);
    fixture.add_bram_device(2);
    fixture.populate_identity(4);
    let hps = IngridHps::new(fixture.config());

    let devices = hps.uio_devices().unwrap();
    assert_eq!(devices.len(), 2);
    let device = hps.find_uio_device(mailbox_protocol::DEVICE_NAME).unwrap();
    assert_eq!(device.index, 4);
    let plan = hps.plan_uio(mailbox_protocol::DEVICE_NAME, 0).unwrap();
    assert_eq!(plan.plan.physical_start, platform::MAILBOX_HPS_PHYS_BASE);
    assert_eq!(plan.plan.sysfs_offset, 0);

    let selector = BramSelector::default();
    let bram_info = hps.bram_info(&selector).unwrap();
    assert_eq!(bram_info.index, 2);
    assert_eq!(bram_info.physical_start, GHRD_BRAM_ADDR);
    assert_eq!(bram_info.mmio_len, platform::RAM_SIZE as usize);

    let mbox_info = hps.mbox_info(mailbox_protocol::DEVICE_NAME).unwrap();
    assert_eq!(mbox_info.index, 4);
    assert!(mbox_info.id_ok);
    assert!(mbox_info.caps_ok);
    assert_eq!(
        mbox_info.declared_resource_length,
        platform::MAILBOX_CORE_SPAN as usize
    );
    let status = hps.mbox_status(mailbox_protocol::DEVICE_NAME).unwrap();
    assert_eq!(status.doorbell_count, 0);
    assert_eq!(status.core.result, CoreResult::None);
}

#[test]
fn ingrid_hps_bram_playground_bounds_and_readback_errors() {
    let fixture = Fixture::new("hps-bram-playground");
    fixture.add_bram_device(0);
    let selector = BramSelector::default();
    let hps = IngridHps::new(fixture.config());

    let written = hps
        .bram_write(&selector, 0x100, crate::AccessWidth::W32, 0x11223344)
        .unwrap();
    assert_eq!(written.readback, 0x11223344);
    let samples = hps
        .bram_read(&selector, 0x100, crate::AccessWidth::W32, 2)
        .unwrap();
    assert_eq!(samples.len(), 2);
    assert_eq!(samples[0].value, 0x11223344);
    assert_eq!(samples[1].value, 0);
    assert!(matches!(
        hps.bram_write(&selector, 0x100, crate::AccessWidth::W8, 0x100),
        Err(HpsError::Io(_))
    ));
    assert!(matches!(
        hps.bram_read(
            &selector,
            platform::RAM_SIZE - 2,
            crate::AccessWidth::W32,
            1
        ),
        Err(HpsError::Access(AccessError::AccessOutOfBounds))
    ));
    assert!(matches!(
        hps.bram_fill(
            &selector,
            platform::RAM_SIZE - 4,
            crate::AccessWidth::W32,
            2,
            0x55
        ),
        Err(HpsError::Access(AccessError::AccessOutOfBounds))
    ));
    // Rejected fill did not write its in-range first element either.
    assert_eq!(
        hps.bram_read(
            &selector,
            platform::RAM_SIZE - 4,
            crate::AccessWidth::W32,
            1
        )
        .unwrap()[0]
            .value,
        0
    );
    let filled = hps
        .bram_fill(&selector, 0x200, crate::AccessWidth::W16, 3, 0x1234)
        .unwrap();
    assert_eq!(filled.count, 3);
}

#[test]
fn ghrd_pure_helpers_and_missing_dev_mem_errors() {
    let reset = (1u32 << 0) | (1u32 << 1) | (1u32 << 2);
    assert!(ghrd_lw_bridge_enabled(reset & !GHRD_LW_BRIDGE_RESET_MASK));
    assert!(!ghrd_lw_bridge_enabled(reset));
    assert_eq!(
        ghrd_lw_bridge_deassert_value(reset),
        reset & !GHRD_LW_BRIDGE_RESET_MASK
    );
    assert!(ghrd_other_bridges_are_reset(reset));
    assert!(!ghrd_other_bridges_are_reset(reset & !(1u32 << 0)));
    assert_eq!(GHRD_OTHER_BRIDGES_RESET_MASK, (1u32 << 0) | (1u32 << 2));
    assert!(core_release_requested(1u32 << CORE_RELEASE_BIT));
    assert_eq!(core_release_write_value(), 1u32 << CORE_RELEASE_BIT);
    assert!(core_status_halted(1u32 << CORE_HALTED_BIT));
    assert!(core_status_released(1u32 << CORE_RELEASED_BIT));
    assert_eq!(GHRD_SYSID, 0x494e4752);
    assert_eq!(CORE_CONTROL_ADDR, 0xff207000);
    assert_eq!(CORE_STATUS_ADDR, 0xff207004);

    let plan = MapPlan {
        map_index: 0,
        page_base: GHRD_BRAM_ADDR,
        sysfs_offset: 0,
        physical_start: GHRD_BRAM_ADDR,
        mapped_length: GHRD_BRAM_SIZE,
        mappable_length: GHRD_BRAM_SIZE,
        mmap_file_offset: 0,
        page_size: 4096,
    };
    assert!(matches_ghrd_bram_plan(&plan));
    let mut wrong = plan.clone();
    wrong.physical_start += 1;
    assert!(!matches_ghrd_bram_plan(&wrong));
    let mut wrong = plan;
    wrong.mappable_length -= 1;
    assert!(!matches_ghrd_bram_plan(&wrong));

    let hardware = GhrdHardware::new("/definitely/not/a/dev/mem");
    match hardware.bridge_status() {
        Err(GhrdError::IoContext(message, _)) => {
            assert!(message.contains("SoCFPGA bridge reset register"));
        }
        other => panic!("expected IoContext, got {other:?}"),
    }
    assert!(matches!(
        hardware.led_set(128),
        Err(GhrdError::LedValueOutOfRange(128))
    ));

    let fixture = Fixture::new("hps-ghrd-missing");
    let hps = IngridHps::new(fixture.config());
    assert!(matches!(
        hps.ghrd_status(),
        Err(HpsError::Ghrd(GhrdError::IoContext(_, _)))
    ));
    assert!(matches!(
        hps.core_release(),
        Err(HpsError::Ghrd(GhrdError::IoContext(_, _)))
    ));
    assert!(matches!(
        hps.core_status(),
        Err(HpsError::Ghrd(GhrdError::IoContext(_, _)))
    ));
}

#[test]
fn fpga_manager_adapter_reports_fixture_state_honestly() {
    let fixture = Fixture::new("fpga-manager");
    let hps = IngridHps::new(fixture.config());
    assert!(matches!(hps.fpga_managers(), Err(HpsError::Fpga(_))));
    assert!(matches!(
        hps.overlay_endpoint_available(),
        Err(HpsError::Fpga(_))
    ));

    let fpga_dir = fixture.sysfs_root.join("class/fpga_manager/fpga0");
    fs::create_dir_all(&fpga_dir).unwrap();
    fs::write(fpga_dir.join("name"), "socfpga\n").unwrap();
    fs::write(fpga_dir.join("state"), "operating\n").unwrap();
    let managers = hps.fpga_managers().unwrap();
    assert_eq!(managers.len(), 1);
    assert_eq!(managers[0].index, 0);
    assert_eq!(managers[0].name, "socfpga");
    assert_eq!(managers[0].state, "operating");

    let overlay = fixture
        .sysfs_root
        .join("kernel/config/device-tree/overlays");
    fs::create_dir_all(&overlay).unwrap();
    assert!(hps.overlay_endpoint_available().unwrap());
}

fn ram_byte(words: &[u32], byte_index: usize) -> u8 {
    words[byte_index / 4].to_le_bytes()[byte_index % 4]
}

fn fixture_slice(words: &[u32], start_word: usize, len: usize) -> Vec<u8> {
    let mut bytes = Vec::with_capacity(len);
    for word in words.iter().skip(start_word) {
        for byte in word.to_le_bytes() {
            bytes.push(byte);
            if bytes.len() == len {
                return bytes;
            }
        }
    }
    bytes
}

// ---------------------------------------------------------------------------
// UIO interrupt control/wait (pipe/socketpair/FIFO stand-ins for /dev/uioN)
// ---------------------------------------------------------------------------

mod uio_irq {
    use std::ffi::CString;
    use std::fs::{self, File, OpenOptions};
    use std::io::{Read, Write};
    use std::os::unix::fs::OpenOptionsExt;
    use std::os::unix::io::FromRawFd;
    use std::path::Path;
    use std::thread;
    use std::time::{Duration, Instant};

    use super::Fixture;
    use crate::error::{HpsError, UioError};
    use crate::hps::IngridHps;
    use crate::irq::IrqWaiter;
    use crate::linux::uio::{map_irq_io_error, UioIrq};

    /// Bidirectional stream: (library side, test "kernel" side).
    fn socketpair() -> (File, File) {
        let mut fds = [0 as libc::c_int; 2];
        let rc = unsafe {
            libc::socketpair(
                libc::AF_UNIX,
                libc::SOCK_STREAM | libc::SOCK_CLOEXEC,
                0,
                fds.as_mut_ptr(),
            )
        };
        assert_eq!(rc, 0, "socketpair failed: {}", std::io::Error::last_os_error());
        unsafe { (File::from_raw_fd(fds[0]), File::from_raw_fd(fds[1])) }
    }

    /// Unidirectional pipe: (read end, write end).
    fn pipe() -> (File, File) {
        let mut fds = [0 as libc::c_int; 2];
        let rc = unsafe { libc::pipe2(fds.as_mut_ptr(), libc::O_CLOEXEC) };
        assert_eq!(rc, 0, "pipe failed: {}", std::io::Error::last_os_error());
        unsafe { (File::from_raw_fd(fds[0]), File::from_raw_fd(fds[1])) }
    }

    fn set_nonblocking(file: &File) {
        use std::os::unix::io::AsRawFd;
        let fd = file.as_raw_fd();
        unsafe {
            let flags = libc::fcntl(fd, libc::F_GETFL);
            assert!(flags >= 0);
            assert_eq!(libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK), 0);
        }
    }

    fn read_word(peer: &mut File) -> [u8; 4] {
        let mut buf = [0u8; 4];
        peer.read_exact(&mut buf).unwrap();
        buf
    }

    fn assert_nothing_pending(peer: &mut File) {
        set_nonblocking(peer);
        let mut buf = [0u8; 1];
        let err = peer.read(&mut buf).unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::WouldBlock);
    }

    fn mkfifo(path: &Path) {
        let c_path = CString::new(path.to_str().unwrap()).unwrap();
        let rc = unsafe { libc::mkfifo(c_path.as_ptr(), 0o600) };
        assert_eq!(rc, 0, "mkfifo failed: {}", std::io::Error::last_os_error());
    }

    /// Adds a sysfs UIO device whose `/dev/uioN` is a FIFO, and returns a
    /// non-blocking read/write "kernel side" handle that keeps it alive.
    fn add_fifo_device(fixture: &Fixture, index: usize, name: &str, event: Option<&str>) -> File {
        let dev_dir = fixture.sysfs_root.join(format!("class/uio/uio{index}"));
        fs::create_dir_all(&dev_dir).unwrap();
        fs::write(dev_dir.join("name"), format!("{name}\n")).unwrap();
        fs::write(dev_dir.join("dev"), format!("253:{index}\n")).unwrap();
        if let Some(event) = event {
            fs::write(dev_dir.join("event"), event).unwrap();
        }
        let path = fixture.dev_file(index);
        mkfifo(&path);
        OpenOptions::new()
            .read(true)
            .write(true)
            .custom_flags(libc::O_NONBLOCK)
            .open(&path)
            .unwrap()
    }

    #[test]
    fn enable_and_disable_write_exact_native_endian_words() {
        let (lib, mut peer) = socketpair();
        let irq = UioIrq::from_file(lib);
        irq.enable().unwrap();
        assert_eq!(read_word(&mut peer), 1u32.to_ne_bytes());
        irq.disable().unwrap();
        assert_eq!(read_word(&mut peer), 0u32.to_ne_bytes());
        // The trait forwards to the same writes.
        irq.enable_irq().unwrap();
        irq.disable_irq().unwrap();
        assert_eq!(read_word(&mut peer), 1u32.to_ne_bytes());
        assert_eq!(read_word(&mut peer), 0u32.to_ne_bytes());
        assert_nothing_pending(&mut peer);
    }

    #[test]
    fn wait_returns_native_endian_count_when_ready() {
        let (lib, mut peer) = socketpair();
        let irq = UioIrq::from_file(lib);
        peer.write_all(&0x0102_0304u32.to_ne_bytes()).unwrap();
        assert_eq!(irq.wait(Some(Duration::from_millis(500))).unwrap(), 0x0102_0304);
        // A zero timeout is a non-blocking check that still sees ready data.
        peer.write_all(&7u32.to_ne_bytes()).unwrap();
        assert_eq!(irq.wait_irq(Some(Duration::ZERO)).unwrap(), 7);
        // Unbounded wait with data already present.
        peer.write_all(&u32::MAX.to_ne_bytes()).unwrap();
        assert_eq!(irq.wait(None).unwrap(), u32::MAX);
    }

    #[test]
    fn wait_times_out_without_events() {
        let (lib, _peer) = socketpair();
        let irq = UioIrq::from_file(lib);
        let start = Instant::now();
        assert!(matches!(irq.wait(Some(Duration::ZERO)), Err(UioError::IrqTimeout)));
        assert!(start.elapsed() < Duration::from_millis(200));

        let start = Instant::now();
        assert!(matches!(
            irq.wait(Some(Duration::from_millis(20))),
            Err(UioError::IrqTimeout)
        ));
        let elapsed = start.elapsed();
        assert!(elapsed >= Duration::from_millis(20), "returned early: {elapsed:?}");
        assert!(elapsed < Duration::from_secs(2), "deadline overrun: {elapsed:?}");
    }

    #[test]
    fn wait_receives_delayed_interrupt_before_deadline() {
        let (lib, mut peer) = socketpair();
        let irq = UioIrq::from_file(lib);
        let sender = thread::spawn(move || {
            thread::sleep(Duration::from_millis(30));
            peer.write_all(&42u32.to_ne_bytes()).unwrap();
            peer
        });
        let start = Instant::now();
        let count = irq.wait(Some(Duration::from_secs(5))).unwrap();
        assert_eq!(count, 42);
        assert!(start.elapsed() >= Duration::from_millis(25));
        drop(sender.join().unwrap());
    }

    #[test]
    fn wait_reports_hangup_and_short_reads() {
        // Pipe read end with the writer closed and no data: POLLHUP only.
        let (read_end, write_end) = pipe();
        drop(write_end);
        let irq = UioIrq::from_file(read_end);
        match irq.wait(Some(Duration::from_millis(500))) {
            Err(UioError::IrqPollEvent { revents }) => {
                assert_ne!(revents & libc::POLLHUP, 0);
                let message = UioError::IrqPollEvent { revents }.to_string();
                assert!(message.contains("POLLHUP"), "{message}");
            }
            other => panic!("expected POLLHUP, got {other:?}"),
        }

        // Peer writes half a count then closes: EOF before 4 bytes.
        let (lib, mut peer) = socketpair();
        peer.write_all(&[0xAA, 0xBB]).unwrap();
        drop(peer);
        let irq = UioIrq::from_file(lib);
        assert!(matches!(
            irq.wait(Some(Duration::from_millis(500))),
            Err(UioError::IrqShortRead)
        ));

        // Peer closed with nothing written: EOF is an error, not a count.
        let (lib, peer) = socketpair();
        drop(peer);
        let irq = UioIrq::from_file(lib);
        assert!(matches!(
            irq.wait(Some(Duration::from_millis(500))),
            Err(UioError::IrqShortRead | UioError::IrqPollEvent { .. })
        ));
    }

    #[test]
    fn irq_none_and_missing_irqcontrol_errors_map_to_typed_errors() {
        let eio = std::io::Error::from_raw_os_error(libc::EIO);
        assert!(matches!(map_irq_io_error(eio), UioError::IrqNotAvailable));
        let enosys = std::io::Error::from_raw_os_error(libc::ENOSYS);
        assert!(matches!(map_irq_io_error(enosys), UioError::IrqControlUnsupported));
        let eof = std::io::Error::from(std::io::ErrorKind::UnexpectedEof);
        assert!(matches!(map_irq_io_error(eof), UioError::IrqShortRead));
        let other = std::io::Error::from_raw_os_error(libc::EACCES);
        match map_irq_io_error(other) {
            UioError::Io(err) => assert_eq!(err.raw_os_error(), Some(libc::EACCES)),
            err => panic!("expected preserved OS error, got {err:?}"),
        }
        assert!(UioError::IrqNotAvailable.to_string().contains("UIO_IRQ_NONE"));
    }

    #[test]
    fn writing_to_a_closed_peer_is_an_error_not_a_panic() {
        let (read_end, write_end) = pipe();
        drop(read_end);
        // Rust ignores SIGPIPE in test binaries, so the write returns EPIPE.
        let irq = UioIrq::from_file(write_end);
        match irq.enable() {
            Err(UioError::Io(err)) => assert_eq!(err.kind(), std::io::ErrorKind::BrokenPipe),
            other => panic!("expected EPIPE, got {other:?}"),
        }
    }

    #[test]
    fn facade_discovers_irq_device_by_name_and_rearms_before_wait() {
        let fixture = Fixture::new("uio-irq-facade");
        // Index 5 is deliberately not 0: the device is found by sysfs name.
        let mut kernel = add_fifo_device(&fixture, 5, "irq-test", Some("3\n"));
        super::Fixture::add_device(&fixture, 1, "other-device", &[], 0);
        let hps = IngridHps::new(fixture.config());

        // Pending event count queued before the wait; rearm writes after it.
        kernel.write_all(&9u32.to_ne_bytes()).unwrap();
        let result = hps
            .uio_irq_wait("irq-test", Some(Duration::from_millis(500)), true)
            .unwrap();
        assert_eq!(result.device_name, "irq-test");
        assert_eq!(result.index, 5);
        assert_eq!(result.dev_path, fixture.dev_file(5).to_str().unwrap());
        assert_eq!(result.count, 9);
        assert!(result.rearmed);
        assert_eq!(read_word(&mut kernel), 1u32.to_ne_bytes());
        assert_nothing_pending(&mut kernel);

        // Without rearm nothing is written; a timeout is a typed error.
        kernel.write_all(&10u32.to_ne_bytes()).unwrap();
        let result = hps
            .uio_irq_wait("irq-test", Some(Duration::ZERO), false)
            .unwrap();
        assert_eq!(result.count, 10);
        assert!(!result.rearmed);
        assert_nothing_pending(&mut kernel);
        assert!(matches!(
            hps.uio_irq_wait("irq-test", Some(Duration::from_millis(20)), false),
            Err(HpsError::Uio(UioError::IrqTimeout))
        ));

        let enabled = hps.uio_irq_enable("irq-test").unwrap();
        assert!(enabled.enabled);
        assert_eq!(read_word(&mut kernel), 1u32.to_ne_bytes());
        let disabled = hps.uio_irq_disable("irq-test").unwrap();
        assert!(!disabled.enabled);
        assert_eq!(disabled.index, 5);
        assert_eq!(read_word(&mut kernel), 0u32.to_ne_bytes());

        // Handle-based composition through the IrqWaiter trait.
        let waiter = hps.open_uio_irq("irq-test").unwrap();
        fn wait_once(w: &impl IrqWaiter) -> u32 {
            w.enable_irq().unwrap();
            w.wait_irq(Some(Duration::from_millis(500))).unwrap()
        }
        kernel.write_all(&11u32.to_ne_bytes()).unwrap();
        assert_eq!(wait_once(&waiter), 11);
        assert_eq!(read_word(&mut kernel), 1u32.to_ne_bytes());

        let info = hps.uio_irq_info("irq-test").unwrap();
        assert_eq!(info.event_count, Some(3));
        assert_eq!(info.irq_declared, None);
        assert!(matches!(
            hps.uio_irq_wait("missing", Some(Duration::ZERO), true),
            Err(HpsError::Uio(UioError::DeviceNotFound))
        ));
    }

    #[test]
    fn irq_info_never_fails_discovery_on_irq_less_devices() {
        let fixture = Fixture::new("uio-irq-info");
        super::Fixture::add_device(&fixture, 0, "ghrd-bram", &[], 0);
        super::Fixture::add_device(&fixture, 2, "ingrid-mbox", &[], 0);
        let hps = IngridHps::new(fixture.config());

        // No event attribute, no of_node: all metadata optional.
        let info = hps.uio_irq_info("ghrd-bram").unwrap();
        assert_eq!(info.event_count, None);
        assert_eq!(info.irq_declared, None);

        // An of_node without `interrupts` reports "not declared".
        let dev_dir = fixture.sysfs_root.join("class/uio/uio2");
        fs::write(dev_dir.join("event"), "0\n").unwrap();
        fs::create_dir_all(dev_dir.join("device/of_node")).unwrap();
        let info = hps.uio_irq_info("ingrid-mbox").unwrap();
        assert_eq!(info.event_count, Some(0));
        assert_eq!(info.irq_declared, Some(false));
        fs::write(dev_dir.join("device/of_node/interrupts"), [0u8; 12]).unwrap();
        assert_eq!(hps.uio_irq_info("ingrid-mbox").unwrap().irq_declared, Some(true));

        fs::write(dev_dir.join("event"), "garbage\n").unwrap();
        assert!(matches!(
            hps.uio_irq_info("ingrid-mbox"),
            Err(HpsError::Uio(UioError::MalformedData))
        ));
        // Existing discovery is unaffected.
        assert_eq!(hps.uio_devices().unwrap().len(), 2);
    }
}
