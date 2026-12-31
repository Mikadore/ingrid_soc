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
    AccessError, BootError, CacheCtrlError, DdrError, GhrdError, HandoffWaitError, HpsError,
    MailboxError, StagingGuardReason, UioError, WaitError,
};
use crate::ghrd::{
    CORE_CONTROL_ADDR, CORE_HALTED_BIT, CORE_RELEASE_BIT, CORE_RELEASED_BIT, CORE_STATUS_ADDR,
    GHRD_BRAM_ADDR, GHRD_BRAM_SIZE, GHRD_LW_BRIDGE_RESET_MASK, GHRD_OTHER_BRIDGES_RESET_MASK,
    GHRD_SYSID, DrainStage, GhrdHardware, RestartStatus, core_release_requested,
    core_release_write_value, core_status_halted, core_status_released,
    ghrd_lw_bridge_deassert_value, ghrd_lw_bridge_enabled, ghrd_other_bridges_are_reset,
    matches_ghrd_bram_plan,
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
use crate::protocol::cache_ctrl::{
    self as cache_ctrl_protocol, CacheCaps, CacheCtrl, CacheErrorMask, CacheStatus,
};
use crate::protocol::ddr::{self as ddr_protocol, Ddr, DdrAccessMode, DdrSelector, DdrTransport};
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

    fn add_ddr_device(&self, index: usize) {
        self.add_device(
            index,
            ddr_protocol::DEVICE_NAME,
            &[FixtureMap {
                index: 0,
                name: "ddr",
                addr: platform::DDR_HPS_PHYS_BASE,
                size: platform::DDR_SIZE,
                offset: 0,
            }],
            platform::DDR_SIZE,
        );
    }

    fn add_cache_ctrl_device(&self, index: usize) {
        self.add_device(
            index,
            cache_ctrl_protocol::DEVICE_NAME,
            &[FixtureMap {
                index: 0,
                name: "cache-ctrl",
                addr: platform::CACHE_CTRL_HPS_PHYS_BASE,
                size: platform::CACHE_CTRL_HPS_SPAN,
                offset: 0,
            }],
            platform::CACHE_CTRL_HPS_SPAN,
        );
        self.write_u64(index, platform::CACHE_CTRL_ID, platform::CACHE_CTRL_ID_VALUE);
        self.write_u64(
            index,
            platform::CACHE_CTRL_CAPS,
            platform::CACHE_CTRL_CAPS_VALUE,
        );
        self.write_u64(
            index,
            platform::CACHE_CTRL_DDR_CORE_BASE,
            platform::DDR_CORE_BASE,
        );
        self.write_u64(index, platform::CACHE_CTRL_DDR_SPAN, platform::DDR_SIZE);
        self.write_u64(
            index,
            platform::CACHE_CTRL_DDR_HPS_PHYS_BASE,
            platform::DDR_HPS_PHYS_BASE,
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
    assert_eq!(platform::BRAM_BASE, 0);
    assert_eq!(platform::BRAM_SIZE, 0x8000);
    assert_eq!(platform::BRAM_END, 0x8000);
    assert_eq!(platform::BRAM_HPS_PHYS_BASE, 0xff220000);
    assert_eq!(platform::RAM_BASE, 0);
    assert_eq!(platform::RAM_SIZE, 0x8000);
    assert_eq!(platform::RAM_END, 0x8000);
    assert_eq!(platform::BOOT_STACK_TOP, 0x4000);
    assert_eq!(platform::HANDOFF_BASE, 0x4000);
    assert_eq!(platform::RESULT_BASE, 0x4040);
    assert_eq!(platform::IPC_BASE, 0x5000);
    assert_eq!(platform::IPC_END, 0x8000);
    assert_eq!(platform::DDR_CORE_BASE, 0x8000_0000);
    assert_eq!(platform::DDR_SIZE, 0x0400_0000);
    assert_eq!(platform::DDR_CORE_END, 0x8400_0000);
    assert_eq!(platform::DDR_HPS_PHYS_BASE, 0x3000_0000);
    assert_eq!(platform::DDR_HPS_PHYS_END, 0x3400_0000);
    assert_eq!(platform::PAYLOAD_BASE, 0x8000_0000);
    assert_eq!(platform::PAYLOAD_SIZE, 0x0400_0000);
    assert_eq!(platform::PAYLOAD_END, 0x8400_0000);
    assert_eq!(platform::MAILBOX_BASE, 0x20000);
    assert_eq!(platform::MAILBOX_CORE_SPAN, 0x100);
    assert_eq!(platform::MAILBOX_HPS_PHYS_BASE, 0xff208000);
    assert_eq!(platform::MAILBOX_HPS_SPAN, 0x1000);
    assert_eq!(platform::CACHE_CTRL_BASE, 0x20300);
    assert_eq!(platform::CACHE_CTRL_HPS_PHYS_BASE, 0xff209000);
    assert_eq!(platform::CACHE_CTRL_ID_VALUE, 0x494e475243414348);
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
    assert_eq!(platform::BRINGUP_DRAIN_STAGE_BARRIER_CACHE_CTRL, 7);
    assert_eq!(platform::BRINGUP_DRAIN_STAGE_DRAIN_DDR, 8);
    assert_eq!(platform::BRINGUP_DRAIN_STAGE_INVAL_CACHE, 9);
    assert_eq!(platform::BRINGUP_DRAIN_STAGE_HOLD_RESET, 10);
    assert_eq!(platform::BRINGUP_DRAIN_STAGE_BARRIER_PLIC, 11);
    assert_eq!(platform::BRINGUP_DRAIN_STAGE_BARRIER_HDMI, 12);
    assert_eq!(
        DrainStage::decode(platform::BRINGUP_DRAIN_STAGE_BARRIER_HDMI),
        DrainStage::BarrierHdmi
    );
    assert_eq!(DrainStage::BarrierHdmi.code(), 12);
    assert_eq!(DrainStage::BarrierHdmi.name(), "barrier_hdmi");
    assert_eq!(platform::HDMI_CTRL_BASE, 0x20400);
    assert_eq!(platform::HDMI_FONT_BASE, 0x24000);
    assert_eq!(platform::HDMI_FONT_SPAN, 0x1000);
    assert_eq!(platform::HDMI_FB_BASE, 0x28000);
    assert_eq!(platform::HDMI_ID_VALUE, 0x494e475248444d49);
    assert_ne!(platform::HDMI_CAPS_VALUE & (1 << 20), 0);
    assert_eq!(platform::PLIC_IRQ_HDMI, 3);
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
// DDR3 & BRAM protocols (staging, verification, translation, handoff, result)
// ---------------------------------------------------------------------------

#[test]
fn ddr_translation_and_payload_range_validation_reject_bounds_and_zero() {
    assert_eq!(
        Ddr::core_to_offset(platform::DDR_CORE_BASE, 1).unwrap(),
        0
    );
    assert_eq!(
        Ddr::core_to_hps_phys(platform::DDR_CORE_BASE, 4).unwrap(),
        platform::DDR_HPS_PHYS_BASE
    );
    assert_eq!(
        Ddr::core_to_hps_phys(platform::DDR_CORE_BASE + 0x1234, 8).unwrap(),
        platform::DDR_HPS_PHYS_BASE + 0x1234
    );
    assert_eq!(
        Ddr::hps_phys_to_core(platform::DDR_HPS_PHYS_BASE + 0x1234, 8).unwrap(),
        platform::DDR_CORE_BASE + 0x1234
    );
    assert!(matches!(
        Ddr::core_to_hps_phys(platform::DDR_CORE_BASE - 4, 4),
        Err(DdrError::AddressOutOfRange { .. })
    ));
    assert!(matches!(
        Ddr::core_to_hps_phys(platform::DDR_CORE_END - 4, 8),
        Err(DdrError::AddressOutOfRange { .. })
    ));
    assert!(matches!(
        Ddr::hps_phys_to_core(platform::DDR_HPS_PHYS_BASE - 4, 4),
        Err(DdrError::AddressOutOfRange { .. })
    ));
    assert!(matches!(
        Ddr::hps_phys_to_core(platform::DDR_HPS_PHYS_END, 1),
        Err(DdrError::AddressOutOfRange { .. })
    ));

    assert_eq!(Ddr::validate_payload_range(platform::PAYLOAD_BASE, 1).unwrap(), 0);
    assert_eq!(
        Ddr::validate_payload_range(platform::PAYLOAD_END - 1, 1).unwrap(),
        platform::DDR_SIZE - 1
    );
    assert_eq!(
        Ddr::validate_payload_range(platform::PAYLOAD_BASE, platform::PAYLOAD_SIZE).unwrap(),
        0
    );

    assert!(matches!(
        Ddr::validate_payload_range(platform::PAYLOAD_BASE, 0),
        Err(DdrError::ImageEmpty)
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
                Ddr::validate_payload_range(base, len),
                Err(DdrError::ImageOutOfPayloadRegion)
            ),
            "base={base:#x} len={len}"
        );
    }
}

#[test]
fn load_image_stages_words_and_tail_bytes_then_verifies() {
    let mut ddr_words = vec![0xAAAAAAAAu32; 4096 / 4];
    let mmio = mmio_from_buffer(&mut ddr_words);
    let ddr = Ddr::from_mmio(mmio.clone());
    let image = [0x11u8, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88, 0x99, 0xFE];
    ddr.load_image(&image, platform::PAYLOAD_BASE + 0x100)
        .unwrap();

    let start = 0x100usize;
    assert_eq!(fixture_slice(&ddr_words, start / 4, image.len()), image);
    assert_eq!(ram_byte(&ddr_words, start + image.len()), 0xAA);
    assert_eq!(ram_byte(&ddr_words, start - 1), 0xAA);
    assert_eq!(mmio.read32(start).unwrap(), 0x44332211);

    // Unaligned base works byte-by-byte without touching neighbors.
    ddr_words.fill(0xAAAAAAAA);
    let unaligned = platform::PAYLOAD_BASE + 0x102;
    ddr.load_image(&image, unaligned).unwrap();
    let ustart = 0x102usize;
    let mut staged = Vec::with_capacity(image.len());
    for index in 0..image.len() {
        staged.push(ram_byte(&ddr_words, ustart + index));
    }
    assert_eq!(staged, image);
    assert_eq!(ram_byte(&ddr_words, ustart - 1), 0xAA);
    assert_eq!(ram_byte(&ddr_words, ustart + image.len()), 0xAA);
}

#[test]
fn load_image_records_all_writes_before_readback_verification() {
    let mut ddr_words = vec![0u32; 1024 / 4];
    let log = AccessLog::new();
    let mmio = mmio_from_buffer_logged(&mut ddr_words, &log);
    let ddr = Ddr::from_mmio(mmio);
    let image = [1u8, 2, 3, 4, 5, 6, 7, 8, 9];
    ddr.load_image(&image, platform::PAYLOAD_BASE).unwrap();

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
        vec![(0, 4), (4, 4), (8, 1)]
    );
    assert_eq!(
        events
            .iter()
            .filter(|event| !event.write)
            .map(|event| (event.offset, event.width))
            .collect::<Vec<_>>(),
        vec![(0, 4), (4, 4), (8, 1)]
    );
}

#[test]
fn load_image_rejects_out_of_region_staging_before_writing_anything() {
    let mut ddr_words = vec![0xAAAAAAAAu32; 1024 / 4];
    let mmio = mmio_from_buffer(&mut ddr_words);
    let ddr = Ddr::from_mmio(mmio);
    let image = [1u8, 2, 3, 4];

    for (base, len) in [
        (platform::PAYLOAD_END - 1, 2usize),
        (platform::PAYLOAD_END, 1),
        (platform::PAYLOAD_END + 1, 1),
        (platform::PAYLOAD_BASE - 1, 1),
    ] {
        assert!(
            matches!(
                ddr.load_image(&image[..len], base),
                Err(DdrError::ImageOutOfPayloadRegion)
            ),
            "base={base:#x} len={len}"
        );
    }
    assert!(matches!(
        ddr.load_image(&[], platform::PAYLOAD_BASE),
        Err(DdrError::ImageEmpty)
    ));
    assert!(matches!(
        ddr.load_image(&image, u64::MAX),
        Err(DdrError::ImageOutOfPayloadRegion)
    ));
    assert!(ddr_words.iter().all(|word| *word == 0xAAAAAAAA));
}

#[test]
fn verify_image_reports_the_first_mismatching_byte() {
    let mut ddr_words = vec![0u32; 1024 / 4];
    let mmio = mmio_from_buffer(&mut ddr_words);
    let ddr = Ddr::from_mmio(mmio.clone());
    let image = [1u8, 2, 3, 4, 5, 6, 7, 8];
    ddr.load_image(&image, platform::PAYLOAD_BASE).unwrap();
    ddr.verify_image(&image, platform::PAYLOAD_BASE).unwrap();

    mmio.write8(5, 0xFF).unwrap();
    assert!(matches!(
        ddr.verify_image(&image, platform::PAYLOAD_BASE),
        Err(DdrError::ImageVerifyMismatch(5))
    ));
}

#[test]
fn handoff_and_result_area_decode_from_fake_mmio() {
    let mut words = vec![0u32; (platform::BRAM_SIZE / 4) as usize];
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
    mmio.write64(
        h + platform::HANDOFF_ENTRY_PC_OFFSET as usize,
        platform::PAYLOAD_BASE,
    )
    .unwrap();
    mmio.write64(
        h + platform::HANDOFF_IMG_BASE_OFFSET as usize,
        platform::PAYLOAD_BASE,
    )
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
    assert_eq!(record.entry_pc, platform::PAYLOAD_BASE);
    assert_eq!(record.img_base, platform::PAYLOAD_BASE);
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
    let mut ddr_words = vec![0u32; 1024 / 4];
    let mmio = mmio_from_buffer(&mut ddr_words);
    let ddr = Ddr::from_mmio(mmio);
    let image = [0x93u8, 0x00, 0x10, 0x00, 0x73, 0x00, 0x10, 0x00];
    ddr.load_image(&image, platform::PAYLOAD_BASE).unwrap();

    let mut out = [0u8; 8];
    ddr.read_payload(0, &mut out).unwrap();
    assert_eq!(out, image);
    assert_eq!(ddr.peek64(0).unwrap(), u64::from_le_bytes(image));
    assert_eq!(
        ddr.read_payload(platform::PAYLOAD_SIZE - 3, &mut out),
        Err(AccessError::AccessOutOfBounds)
    );
    assert_eq!(
        ddr.peek64(platform::PAYLOAD_SIZE - 4),
        Err(AccessError::AccessOutOfBounds)
    );
    assert_eq!(ddr.peek64(2), Err(AccessError::AccessMisaligned));
}

#[test]
fn wait_handoff_waits_for_magic_and_matching_sequence() {
    let mut words = vec![0u32; (platform::BRAM_SIZE / 4) as usize];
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
fn bram_and_ddr_open_map_fixtures_and_dev_mem_fallback() {
    let fixture = Fixture::new("bram-ddr-open");
    fixture.add_bram_device(4);
    fixture.add_ddr_device(5);

    let bram = Bram::open(&fixture.config(), bram_protocol::DEVICE_NAME, 0).unwrap();
    assert_eq!(bram.index, 4);
    assert_eq!(bram.mmio.len(), platform::BRAM_SIZE as usize);
    let plan = bram.plan.as_ref().unwrap();
    assert_eq!(plan.physical_start, GHRD_BRAM_ADDR);
    assert_eq!(plan.mappable_length, GHRD_BRAM_SIZE);

    let ddr = Ddr::open(&fixture.config(), &DdrSelector::default()).unwrap();
    assert_eq!(ddr.mmio.len(), platform::DDR_SIZE as usize);
    assert!(matches!(ddr.transport, DdrTransport::Uio { index: 5, .. }));
    let ddr_plan = ddr.plan.as_ref().unwrap();
    assert_eq!(ddr_plan.physical_start, platform::DDR_HPS_PHYS_BASE);
    assert_eq!(ddr_plan.mappable_length, platform::DDR_SIZE);

    let image = [
        0x93u8, 0x00, 0x10, 0x00, 0x73, 0x00, 0x10, 0x00, 0, 0, 0, 0, 0x6F, 0x00,
    ];
    ddr.load_image(&image, platform::PAYLOAD_BASE + 0x400)
        .unwrap();
    assert_eq!(fixture.read_file(5, 0x400, image.len()), image);
    let mut read_back = [0u8; 14];
    ddr.read_payload(0x400, &mut read_back).unwrap();
    assert_eq!(read_back, image);

    // Cloned MMIO view outlives the Ddr owner and still keeps the mapping.
    let view = ddr.mmio.clone();
    drop(ddr);
    assert_eq!(view.read32(0x400).unwrap(), 0x00100093);

    // Multi-page O_SYNC /dev/mem fallback maps and persists through a file backing.
    let dev_mem_file = fixture.temp.path().join("fake-dev-mem");
    let page = page_size() as usize;
    let f = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(true)
        .open(&dev_mem_file)
        .unwrap();
    f.set_len((page * 4) as u64).unwrap();
    let ddr_dm = Ddr::open_dev_mem_region(
        dev_mem_file.to_str().unwrap(),
        page as u64,
        page * 2,
    )
    .unwrap();
    assert!(matches!(ddr_dm.transport, DdrTransport::DevMem { .. }));
    ddr_dm.mmio.write64(0x100, 0xDEAD_BEEF_CAFE_BABE).unwrap();
    assert_eq!(ddr_dm.mmio.read64(0x100).unwrap(), 0xDEAD_BEEF_CAFE_BABE);
    drop(ddr_dm);
    let mut persisted = [0u8; 8];
    f.read_exact_at(&mut persisted, (page + 0x100) as u64)
        .unwrap();
    assert_eq!(u64::from_le_bytes(persisted), 0xDEAD_BEEF_CAFE_BABE);
}

#[test]
fn bram_and_ddr_open_refuse_wrong_window_and_missing_device() {
    let fixture = Fixture::new("bram-ddr-open-errors");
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
    fixture.add_device(
        1,
        ddr_protocol::DEVICE_NAME,
        &[FixtureMap {
            index: 0,
            name: "ddr",
            addr: 0x2000_0000,
            size: platform::DDR_SIZE,
            offset: 0,
        }],
        platform::DDR_SIZE,
    );
    assert!(matches!(
        Bram::open(&fixture.config(), bram_protocol::DEVICE_NAME, 0),
        Err(UioError::GhrdBramRangeMismatch)
    ));
    assert!(matches!(
        Bram::open(&fixture.config(), "not-the-bram", 0),
        Err(UioError::DeviceNotFound)
    ));
    // Mismatched DDR UIO window must fail loudly (never silently fall back).
    assert!(matches!(
        Ddr::open(&fixture.config(), &DdrSelector::default()),
        Err(DdrError::Uio(UioError::DdrRangeMismatch))
    ));
    assert!(matches!(
        Ddr::open(
            &fixture.config(),
            &DdrSelector {
                device: "missing-ddr".to_string(),
                map_index: 0,
                mode: DdrAccessMode::UioOnly,
            },
        ),
        Err(DdrError::Uio(UioError::DeviceNotFound))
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
    assert!(caps.hps_notify);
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
    assert!(!IrqStatus::decode(0).pending);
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
    let mut ddr_words = vec![0xAAAAAAAAu32; 4096 / 4];
    let mbox_base = mbox_words.as_mut_ptr() as usize;
    let ddr_base = ddr_words.as_mut_ptr() as usize;

    // Pre-populate contract registers: bootloader idle & CORE_READY before boot.
    {
        let setup = mmio_from_buffer(&mut mbox_words);
        setup
            .write64(platform::MBOX_ID as usize, platform::MBOX_ID_VALUE)
            .unwrap();
        let ready = 1u64 << platform::MBOX_CORE_STATUS_READY_BIT;
        setup
            .write64(platform::MBOX_CORE_STATUS as usize, ready)
            .unwrap();
    }

    // Publish CORE_STATUS = Accepted(5) when DOORBELL is written (simulating bootloader).
    let doorbell_hook: crate::mmio::WriteHook = std::sync::Arc::new(|base, offset, _w, val| {
        if offset == platform::MBOX_DOORBELL as usize {
            unsafe {
                core::ptr::write_volatile(base.add(offset).cast::<u32>(), val as u32);
                let accepted = (5u64 << platform::MBOX_CORE_STATUS_SEQ_SHIFT)
                    | (platform::MBOX_RESULT_ACCEPTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
                    | (1u64 << platform::MBOX_CORE_STATUS_READY_BIT);
                let cs = base.add(platform::MBOX_CORE_STATUS as usize).cast::<u32>();
                core::ptr::write_volatile(cs, accepted as u32);
                core::ptr::write_volatile(cs.add(1), (accepted >> 32) as u32);
            }
            true
        } else {
            false
        }
    });

    let log = AccessLog::new();
    let mailbox_mmio = mmio_from_buffer_logged(&mut mbox_words, &log).with_write_hook(doorbell_hook);
    let ddr_mmio = mmio_from_buffer_logged(&mut ddr_words, &log);
    let mailbox = Mailbox::from_mmio(mailbox_mmio);
    let ddr = Ddr::from_mmio(ddr_mmio);

    let image = [0x13u8, 0x05, 0x00, 0x00, 0x6F, 0x00, 0x00, 0x00, 0xAA];
    let status = boot::execute(
        &mailbox,
        &ddr,
        &image,
        &BootOptions {
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE + 4,
            seq: 5,
            timeout_ms: 100,
            cmd: platform::MBOX_CMD_BOOT,
            ..BootOptions::default()
        },
    )
    .unwrap();
    assert_eq!(status.result, CoreResult::Accepted);
    assert_eq!(status.seq, 5);

    // Image committed to DDR offset 0, fields staged, doorbell value present.
    assert_eq!(fixture_slice(&ddr_words, 0, 9), image);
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
    // 1. Identity + ownership guard reads happen first, before any device write.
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

    // 2. All DDR image writes + readback verification precede staging writes.
    let first_staging_write = events
        .iter()
        .position(|event| {
            event.write
                && event.base == mbox_base
                && event.offset == platform::MBOX_ENTRY_PC as usize
        })
        .unwrap();
    let ddr_events: Vec<_> = events
        .iter()
        .filter(|event| event.base == ddr_base)
        .collect();
    assert!(!ddr_events.is_empty());
    assert!(
        events
            .iter()
            .enumerate()
            .filter(|(_, event)| event.base == ddr_base)
            .all(|(index, _)| index < first_staging_write)
    );
    let ddr_first_read = ddr_events.iter().position(|event| !event.write).unwrap();
    assert!(
        ddr_events[..ddr_first_read]
            .iter()
            .all(|event| event.write)
    );
    assert!(
        ddr_events[ddr_first_read..]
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
    let mut ddr_words = vec![0xAAAAAAAAu32; 1024 / 4];
    let mut mbox_words = vec![0u32; (platform::MAILBOX_CORE_SPAN / 4) as usize];
    let mbox_ptr = mbox_words.as_mut_ptr().cast::<u8>();
    let ddr_ptr = ddr_words.as_mut_ptr().cast::<u8>();
    let mailbox = Mailbox::from_mmio(unsafe {
        Mmio::from_raw(mbox_ptr, platform::MAILBOX_CORE_SPAN as usize)
    });
    let ddr = Ddr::from_mmio(unsafe { Mmio::from_raw(ddr_ptr, 1024) });
    let image = [1u8, 2, 3, 4];
    assert!(matches!(
        boot::execute(
            &mailbox,
            &ddr,
            &image,
            &BootOptions {
                base: platform::PAYLOAD_BASE,
                entry: platform::PAYLOAD_BASE,
                seq: 1,
                timeout_ms: 10,
                cmd: platform::MBOX_CMD_BOOT,
                ..BootOptions::default()
            }
        ),
        Err(BootError::Mailbox(MailboxError::NotIngridMbox))
    ));
    assert!(ddr_words.iter().all(|word| *word == 0xAAAAAAAA));
    assert_eq!(
        mailbox
            .mmio
            .read64(platform::MBOX_ENTRY_PC as usize)
            .unwrap(),
        0
    );
}

#[test]
fn boot_execute_irq_mode_fails_fast_before_touching_bram_or_doorbell() {
    let mut mbox_words = vec![0u32; (platform::MAILBOX_CORE_SPAN / 4) as usize];
    let mut ddr_words = vec![0xAAAAAAAAu32; 1024 / 4];
    let mbox_ptr = mbox_words.as_mut_ptr().cast::<u8>();
    let ddr_ptr = ddr_words.as_mut_ptr().cast::<u8>();
    let mailbox = Mailbox::from_mmio(unsafe {
        Mmio::from_raw(mbox_ptr, platform::MAILBOX_CORE_SPAN as usize)
    });
    let ddr = Ddr::from_mmio(unsafe { Mmio::from_raw(ddr_ptr, 1024) });
    // Legacy bitstream: valid ID, valid CAPS without HPS_NOTIFY bit 21.
    mailbox
        .mmio
        .write64(platform::MBOX_ID as usize, platform::MBOX_ID_VALUE)
        .unwrap();
    let legacy_caps = platform::MBOX_CAPS_VALUE & !(1u64 << platform::MBOX_CAPS_HPS_NOTIFY_BIT);
    mailbox
        .mmio
        .write64(platform::MBOX_CAPS as usize, legacy_caps)
        .unwrap();

    struct DummyWaiter;
    impl crate::IrqWaiter for DummyWaiter {
        fn enable_irq(&self) -> Result<(), UioError> {
            Ok(())
        }
        fn disable_irq(&self) -> Result<(), UioError> {
            Ok(())
        }
        fn wait_irq(&self, _timeout: Option<std::time::Duration>) -> Result<u32, UioError> {
            Err(UioError::IrqTimeout)
        }
    }

    let image = [0x13u8, 0x00, 0x00, 0x00];
    let opts = BootOptions {
        base: platform::PAYLOAD_BASE,
        entry: platform::PAYLOAD_BASE,
        seq: 1,
        timeout_ms: 10,
        cmd: platform::MBOX_CMD_BOOT,
        ..BootOptions::default()
    };

    // Case 1: legacy bitstream (CAPS.hps_notify == 0) with WaitMode::Irq.
    let err = boot::execute_with_mode(
        &mailbox,
        &ddr,
        &image,
        &opts,
        crate::WaitMode::Irq,
        Some(&DummyWaiter),
    )
    .unwrap_err();
    assert!(matches!(
        err,
        BootError::Wait(WaitError::HpsNotificationUnsupported)
    ));
    assert!(ddr_words.iter().all(|w| *w == 0xAAAAAAAA));
    assert_eq!(
        mailbox.mmio.read64(platform::MBOX_ENTRY_PC as usize).unwrap(),
        0
    );
    assert_eq!(
        mailbox.mmio.read32(platform::MBOX_DOORBELL as usize).unwrap(),
        0
    );

    // Case 2: modern bitstream (CAPS.hps_notify == 1) but missing UIO waiter.
    mailbox
        .mmio
        .write64(platform::MBOX_CAPS as usize, platform::MBOX_CAPS_VALUE)
        .unwrap();
    let err = boot::execute_with_mode(
        &mailbox,
        &ddr,
        &image,
        &opts,
        crate::WaitMode::Irq,
        None,
    )
    .unwrap_err();
    assert!(matches!(
        err,
        BootError::Wait(WaitError::Irq(UioError::IrqNotAvailable))
    ));
    assert!(ddr_words.iter().all(|w| *w == 0xAAAAAAAA));
    assert_eq!(
        mailbox.mmio.read64(platform::MBOX_ENTRY_PC as usize).unwrap(),
        0
    );
    assert_eq!(
        mailbox.mmio.read32(platform::MBOX_DOORBELL as usize).unwrap(),
        0
    );
}

#[test]
fn boot_ownership_guard_blocks_all_unsafe_states_before_writing_ddr() {
    let mut mbox_words = vec![0u32; (platform::MAILBOX_CORE_SPAN / 4) as usize];
    let mut ddr_words = vec![0x5555_5555u32; 1024 / 4];
    let mbox_mmio = mmio_from_buffer(&mut mbox_words);
    let ddr_mmio = mmio_from_buffer(&mut ddr_words);
    mbox_mmio
        .write64(platform::MBOX_ID as usize, platform::MBOX_ID_VALUE)
        .unwrap();
    mbox_mmio
        .write64(platform::MBOX_CAPS as usize, platform::MBOX_CAPS_VALUE)
        .unwrap();
    let mailbox = Mailbox::from_mmio(mbox_mmio.clone());
    let ddr = Ddr::from_mmio(ddr_mmio);
    let image = [0x13u8, 0x00, 0x00, 0x00];
    let opts = BootOptions::default();

    // 1. Bringup held in reset / restarting / pending error.
    let rs_held = RestartStatus::decode(
        0,
        platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK | platform::BRINGUP_STATUS_CORE_HELD_MASK,
        platform::BRINGUP_RESTART_STATUS_CORE_HELD_MASK,
        0,
        0,
    );
    assert!(matches!(
        boot::check_staging_ownership(&mailbox, Some(&rs_held)),
        Err(BootError::StagingRefused(StagingGuardReason::CoreHeldInReset))
    ));
    let rs_busy = RestartStatus::decode(
        1,
        platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK
            | platform::BRINGUP_STATUS_CORE_RELEASED_MASK
            | platform::BRINGUP_STATUS_RESTART_BUSY_MASK,
        platform::BRINGUP_RESTART_STATUS_BUSY_MASK,
        0,
        0,
    );
    assert!(matches!(
        boot::check_staging_ownership(&mailbox, Some(&rs_busy)),
        Err(BootError::StagingRefused(StagingGuardReason::RestartBusy))
    ));
    let rs_err = RestartStatus::decode(
        1,
        platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK
            | platform::BRINGUP_STATUS_CORE_RELEASED_MASK
            | platform::BRINGUP_STATUS_RESTART_ERR_TIMEOUT_MASK,
        platform::BRINGUP_RESTART_STATUS_ERR_TIMEOUT_MASK,
        0,
        0,
    );
    assert!(matches!(
        boot::check_staging_ownership(&mailbox, Some(&rs_err)),
        Err(BootError::StagingRefused(
            StagingGuardReason::RestartErrorPending {
                err_timeout: true,
                err_overlap: false,
            }
        ))
    ));

    // 2. Mailbox !ready.
    mbox_mmio
        .write64(platform::MBOX_CORE_STATUS as usize, 0)
        .unwrap();
    assert!(matches!(
        boot::execute(&mailbox, &ddr, &image, &opts),
        Err(BootError::StagingRefused(StagingGuardReason::BootloaderNotReady))
    ));

    // 3. Mailbox core busy.
    mbox_mmio
        .write64(
            platform::MBOX_CORE_STATUS as usize,
            (1u64 << platform::MBOX_CORE_STATUS_READY_BIT)
                | (1u64 << platform::MBOX_CORE_STATUS_BUSY_BIT),
        )
        .unwrap();
    assert!(matches!(
        boot::execute(&mailbox, &ddr, &image, &opts),
        Err(BootError::StagingRefused(StagingGuardReason::CoreBusy))
    ));

    // 4. Mailbox irq.pending.
    mbox_mmio
        .write64(
            platform::MBOX_CORE_STATUS as usize,
            1u64 << platform::MBOX_CORE_STATUS_READY_BIT,
        )
        .unwrap();
    mbox_mmio
        .write64(
            platform::MBOX_IRQ_STATUS as usize,
            (9u64 << platform::MBOX_IRQ_PENDING_SEQ_SHIFT)
                | (1u64 << platform::MBOX_IRQ_PENDING_BIT),
        )
        .unwrap();
    assert!(matches!(
        boot::execute(&mailbox, &ddr, &image, &opts),
        Err(BootError::StagingRefused(
            StagingGuardReason::DoorbellPending { pending_seq: 9 }
        ))
    ));
    mbox_mmio
        .write64(platform::MBOX_IRQ_STATUS as usize, 0)
        .unwrap();

    // 5. Previously accepted payload active in DDR -> clear error mentioning 'core restart'.
    let active = (1u64 << platform::MBOX_CORE_STATUS_READY_BIT)
        | (platform::MBOX_RESULT_ACCEPTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
        | (7u64 << platform::MBOX_CORE_STATUS_SEQ_SHIFT);
    mbox_mmio
        .write64(platform::MBOX_CORE_STATUS as usize, active)
        .unwrap();
    let err = boot::execute(&mailbox, &ddr, &image, &opts).unwrap_err();
    assert!(matches!(
        err,
        BootError::StagingRefused(StagingGuardReason::PayloadActive { seq: 7 })
    ));
    assert!(
        err.to_string().contains("core restart"),
        "expected error to instruct 'core restart', got: {err}"
    );
    // DDR remained 100% untouched across all refused attempts.
    assert!(ddr_words.iter().all(|w| *w == 0x5555_5555));

    // 6. Explicit low-level doorbell-only test path bypasses staging for PAYLOAD_ACTIVE.
    let active_reject = (1u64 << platform::MBOX_CORE_STATUS_READY_BIT)
        | (platform::MBOX_RESULT_REJECTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
        | (platform::BOOT_REASON_PAYLOAD_ACTIVE << platform::MBOX_CORE_STATUS_REASON_SHIFT)
        | (8u64 << platform::MBOX_CORE_STATUS_SEQ_SHIFT);
    let reject_hook: crate::mmio::WriteHook = std::sync::Arc::new(move |base, offset, _w, val| {
        if offset == platform::MBOX_DOORBELL as usize {
            unsafe {
                core::ptr::write_volatile(base.add(offset).cast::<u32>(), val as u32);
                let cs = base.add(platform::MBOX_CORE_STATUS as usize).cast::<u32>();
                core::ptr::write_volatile(cs, active_reject as u32);
                core::ptr::write_volatile(cs.add(1), (active_reject >> 32) as u32);
            }
            true
        } else {
            false
        }
    });
    let mbox_low = Mailbox::from_mmio(mbox_mmio.with_write_hook(reject_hook));
    let (st, _) = boot::send_request_without_staging(
        &mbox_low,
        image.len() as u64,
        &BootOptions {
            seq: 8,
            ..Default::default()
        },
        crate::WaitMode::Poll,
        None,
    )
    .unwrap();
    assert_eq!(st.result, CoreResult::Rejected);
    assert_eq!(st.reason, platform::BOOT_REASON_PAYLOAD_ACTIVE);
    assert!(ddr_words.iter().all(|w| *w == 0x5555_5555));
}

#[test]
fn ingrid_hps_boot_run_stages_ddr_and_accepts_a_fixture_handoff() {
    let fixture = Fixture::new("hps-boot-run");
    fixture.add_mbox_device(0);
    fixture.add_bram_device(2);
    fixture.add_ddr_device(3);
    fixture.populate_identity(0);
    // Bootloader starts READY with no active payload.
    fixture.write_u64(
        0,
        platform::MBOX_CORE_STATUS,
        1u64 << platform::MBOX_CORE_STATUS_READY_BIT,
    );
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

    // Background thread watches the fixture doorbell byte and publishes Accepted(5).
    let mbox_path = fixture.dev_file(0);
    let responder = std::thread::spawn(move || {
        let f = OpenOptions::new().read(true).write(true).open(&mbox_path).unwrap();
        let mut db = [0u8; 4];
        for _ in 0..2000 {
            f.read_exact_at(&mut db, platform::MBOX_DOORBELL).unwrap();
            if db[0] != 0 {
                let accepted = (5u64 << platform::MBOX_CORE_STATUS_SEQ_SHIFT)
                    | (platform::MBOX_RESULT_ACCEPTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
                    | (1u64 << platform::MBOX_CORE_STATUS_READY_BIT);
                f.write_all_at(&accepted.to_le_bytes(), platform::MBOX_CORE_STATUS)
                    .unwrap();
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(1));
        }
    });

    let hps = IngridHps::new(fixture.config());
    let outcome = hps
        .boot_run(&BootRunOptions {
            payload_path: payload_path.to_str().unwrap().to_string(),
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE + 4,
            seq: Some(5),
            timeout_ms: 500,
            wait_mode: crate::WaitMode::Auto,
            ..BootRunOptions::default()
        })
        .unwrap();
    responder.join().unwrap();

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

    // Payload was staged in DDR (index 3, offset 0), not BRAM.
    assert_eq!(fixture.read_file(3, 0, payload.len()), payload);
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

    // Subsequent boot_run while CORE_STATUS.result == Accepted is refused by ownership guard.
    assert!(matches!(
        hps.boot_run(&BootRunOptions {
            payload_path: payload_path.to_str().unwrap().to_string(),
            seq: Some(6),
            ..BootRunOptions::default()
        }),
        Err(HpsError::Boot(BootError::StagingRefused(
            StagingGuardReason::PayloadActive { seq: 5 }
        )))
    ));
}

#[test]
fn ingrid_hps_boot_run_handles_rejection_timeout_and_bad_inputs() {
    let fixture = Fixture::new("hps-boot-errors");
    fixture.add_mbox_device(0);
    fixture.add_bram_device(1);
    fixture.add_ddr_device(2);
    fixture.populate_identity(0);
    let payload = [1u8, 2, 3, 4];
    let payload_path = fixture.temp.path().join("payload.bin");
    fs::write(&payload_path, payload).unwrap();
    let hps = IngridHps::new(fixture.config());

    // Rejected: bootloader READY (prior rejected result allows retry), stages DDR and rings doorbell.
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
            wait_mode: crate::WaitMode::Auto,
            ..BootRunOptions::default()
        })
        .unwrap();
    assert_eq!(outcome.status.result, CoreResult::Rejected);
    assert_eq!(outcome.status.reason, platform::BOOT_REASON_BAD_IMAGE);
    assert!(outcome.handoff.is_none());
    assert!(outcome.evidence.is_none());
    assert_eq!(fixture.read_file(2, 0, 4), payload);
    assert_eq!(
        fixture.read_file(0, platform::MBOX_DOORBELL, 4),
        [1, 0, 0, 0]
    );

    // Timeout when bootloader is READY (no result published yet).
    fixture.write_u64(
        0,
        platform::MBOX_CORE_STATUS,
        1u64 << platform::MBOX_CORE_STATUS_READY_BIT,
    );
    assert!(matches!(
        hps.boot_run(&BootRunOptions {
            payload_path: payload_path.to_str().unwrap().to_string(),
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            seq: Some(7),
            timeout_ms: 1,
            wait_mode: crate::WaitMode::Auto,
            ..BootRunOptions::default()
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

    // Empty payload reaches DDR validation after ID & ownership verification.
    let empty_path = fixture.temp.path().join("empty.bin");
    fs::write(&empty_path, []).unwrap();
    assert!(matches!(
        hps.boot_run(&BootRunOptions {
            payload_path: empty_path.to_str().unwrap().to_string(),
            seq: Some(10),
            ..BootRunOptions::default()
        }),
        Err(HpsError::Boot(BootError::Ddr(DdrError::ImageEmpty)))
    ));
}

#[test]
fn ingrid_hps_boot_run_refuses_wrong_mailbox_identity_before_writes() {
    let fixture = Fixture::new("hps-boot-badid");
    fixture.add_mbox_device(0);
    fixture.add_bram_device(1);
    fixture.add_ddr_device(2);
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
    assert_eq!(fixture.read_file(2, 0, 4), vec![0, 0, 0, 0]);
    assert_eq!(fixture.read_u64(0, platform::MBOX_ENTRY_PC), 0);
}

#[test]
fn ingrid_hps_facade_reports_uio_ddr_cache_and_mailbox_info_from_fixture() {
    let fixture = Fixture::new("hps-facade");
    fixture.add_mbox_device(4);
    fixture.add_bram_device(2);
    fixture.add_ddr_device(3);
    fixture.add_cache_ctrl_device(5);
    fixture.populate_identity(4);
    let hps = IngridHps::new(fixture.config());

    let devices = hps.uio_devices().unwrap();
    assert_eq!(devices.len(), 4);
    let device = hps.find_uio_device(mailbox_protocol::DEVICE_NAME).unwrap();
    assert_eq!(device.index, 4);
    let plan = hps.plan_uio(mailbox_protocol::DEVICE_NAME, 0).unwrap();
    assert_eq!(plan.plan.physical_start, platform::MAILBOX_HPS_PHYS_BASE);
    assert_eq!(plan.plan.sysfs_offset, 0);

    let selector = BramSelector::default();
    let bram_info = hps.bram_info(&selector).unwrap();
    assert_eq!(bram_info.index, 2);
    assert_eq!(bram_info.physical_start, GHRD_BRAM_ADDR);
    assert_eq!(bram_info.mmio_len, platform::BRAM_SIZE as usize);

    let ddr_info = hps.ddr_info(&DdrSelector::default()).unwrap();
    assert_eq!(ddr_info.core_base, platform::DDR_CORE_BASE);
    assert_eq!(ddr_info.hps_phys_base, platform::DDR_HPS_PHYS_BASE);
    assert_eq!(ddr_info.size_bytes, platform::DDR_SIZE);
    assert_eq!(ddr_info.mmio_len, platform::DDR_SIZE as usize);

    let cache_info = hps.cache_info(cache_ctrl_protocol::DEVICE_NAME).unwrap();
    assert_eq!(cache_info.index, 5);
    assert!(cache_info.id_ok);
    assert!(cache_info.caps_ok);
    assert!(cache_info.caps.has_cache_storage);
    assert_eq!(cache_info.caps.size_kib, 16);
    assert_eq!(cache_info.caps.ways, 1);
    assert!(cache_info.caps.unified_i_d);
    assert!(cache_info.caps.has_drain);
    assert!(cache_info.caps.has_inval_all);
    assert!(!cache_info.caps.has_writeback);
    assert_eq!(cache_info.caps.line_bytes(), 32);
    assert_eq!(cache_info.caps.ddr_window_bytes(), platform::DDR_SIZE);
    assert_eq!(cache_info.window.ddr_core_base, platform::DDR_CORE_BASE);
    assert_eq!(cache_info.window.ddr_span, platform::DDR_SIZE);
    assert_eq!(
        cache_info.window.ddr_hps_phys_base,
        platform::DDR_HPS_PHYS_BASE
    );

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
fn cache_ctrl_protocol_commands_status_and_error_clear() {
    let mut words = vec![0u32; (platform::CACHE_CTRL_CORE_SPAN / 4) as usize];
    {
        let setup = mmio_from_buffer(&mut words);
        setup
            .write64(platform::CACHE_CTRL_ID as usize, platform::CACHE_CTRL_ID_VALUE)
            .unwrap();
        setup
            .write64(
                platform::CACHE_CTRL_CAPS as usize,
                platform::CACHE_CTRL_CAPS_VALUE,
            )
            .unwrap();
        setup
            .write64(
                platform::CACHE_CTRL_DDR_CORE_BASE as usize,
                platform::DDR_CORE_BASE,
            )
            .unwrap();
        setup
            .write64(platform::CACHE_CTRL_DDR_SPAN as usize, platform::DDR_SIZE)
            .unwrap();
        setup
            .write64(
                platform::CACHE_CTRL_DDR_HPS_PHYS_BASE as usize,
                platform::DDR_HPS_PHYS_BASE,
            )
            .unwrap();
        let init_status = platform::CACHE_CTRL_STATUS_DDR_DIRTY_MASK
            | (0xA5u64 << platform::CACHE_CTRL_STATUS_DIRTY_BANK_MASK_SHIFT)
            | platform::CACHE_CTRL_STATUS_ERR_UNMAPPED_MASK;
        setup
            .write64(platform::CACHE_CTRL_STATUS as usize, init_status)
            .unwrap();
    }

    let hw_hook: crate::mmio::WriteHook = std::sync::Arc::new(|base, offset, _w, val| {
        unsafe {
            let st_ptr = base.add(platform::CACHE_CTRL_STATUS as usize).cast::<u32>();
            let lo = core::ptr::read_volatile(st_ptr);
            let hi = core::ptr::read_volatile(st_ptr.add(1));
            let mut st = u64::from(lo) | (u64::from(hi) << 32);
            if offset == platform::CACHE_CTRL_CMD as usize {
                let mut new_lo = st as u32;
                new_lo &= !(platform::CACHE_CTRL_STATUS_BUSY_MASK as u32);
                if (val & (platform::CACHE_CTRL_CMD_DRAIN_MASK | platform::CACHE_CTRL_CMD_DRAIN_FORCE_MASK)) != 0 {
                    new_lo |= platform::CACHE_CTRL_STATUS_DRAIN_DONE_MASK as u32;
                    new_lo &= !(platform::CACHE_CTRL_STATUS_DDR_DIRTY_MASK as u32);
                    new_lo &= !((platform::CACHE_CTRL_STATUS_DIRTY_BANK_MASK_MASK
                        << platform::CACHE_CTRL_STATUS_DIRTY_BANK_MASK_SHIFT)
                        as u32);
                }
                if (val & platform::CACHE_CTRL_CMD_INVAL_ALL_MASK) != 0 {
                    new_lo |= platform::CACHE_CTRL_STATUS_INVAL_DONE_MASK as u32;
                }
                let next_epoch = hi.wrapping_add(1);
                core::ptr::write_volatile(st_ptr, new_lo);
                core::ptr::write_volatile(st_ptr.add(1), next_epoch);
                return true;
            }
            if offset == platform::CACHE_CTRL_ERR_CLEAR as usize {
                st &= !(val & 0xF0);
                core::ptr::write_volatile(st_ptr, st as u32);
                return true;
            }
        }
        false
    });

    let mmio = mmio_from_buffer(&mut words).with_write_hook(hw_hook);
    let cache = CacheCtrl::from_mmio(mmio.clone());

    assert_eq!(cache.id().unwrap(), platform::CACHE_CTRL_ID_VALUE);
    let caps = cache.caps().unwrap();
    assert!(caps.has_cache_storage);
    assert_eq!(caps.size_kib, 16);
    assert_eq!(caps.ways, 1);
    assert!(caps.has_drain && caps.has_inval_all && caps.unified_i_d);
    assert_eq!(caps.line_bytes(), 32);
    assert_eq!(caps.ddr_window_bytes(), platform::DDR_SIZE);
    assert_eq!(CacheCaps::decode(platform::CACHE_CTRL_CAPS_VALUE), caps);

    let st0 = cache.status().unwrap();
    assert!(st0.ddr_dirty);
    assert_eq!(st0.dirty_bank_mask, 0xA5);
    assert!(st0.err_unmapped && st0.has_errors());

    let cleared = cache
        .clear_errors(
            CacheErrorMask {
                unmapped: true,
                ..Default::default()
            },
            100,
        )
        .unwrap();
    assert!(!cleared.err_unmapped && !cleared.has_errors());

    let d1 = cache.drain(false, 100).unwrap();
    assert_eq!(d1.epoch_before, 0);
    assert_eq!(d1.epoch_after, 1);
    assert!(d1.status.drain_done);
    assert!(!d1.status.ddr_dirty);
    assert_eq!(d1.status.dirty_bank_mask, 0);

    let d2 = cache.drain(true, 100).unwrap();
    assert_eq!(d2.epoch_after, 2);

    let inv = cache.invalidate_all(100).unwrap();
    assert_eq!(inv.epoch_after, 3);
    assert!(inv.status.inval_done);

    // Busy check rejects overlapping command before writing CMD.
    mmio.write64(
        platform::CACHE_CTRL_STATUS as usize,
        platform::CACHE_CTRL_STATUS_BUSY_MASK,
    )
    .unwrap();
    assert!(matches!(cache.drain(false, 10), Err(CacheCtrlError::Busy)));
    assert!(CacheStatus::decode(platform::CACHE_CTRL_STATUS_BUSY_MASK).busy);

    // Bad ID fails identity check.
    mmio.write64(platform::CACHE_CTRL_ID as usize, 0xBAD0_CACE)
        .unwrap();
    assert!(matches!(cache.id(), Err(CacheCtrlError::NotIngridCacheCtrl)));
}

#[test]
fn bringup_four_bit_drain_stage_decodes_all_ddr_and_cache_stages() {
    let cases = [
        (0u32, DrainStage::Idle, "idle"),
        (1, DrainStage::QuiesceCmd, "quiesce_cmd"),
        (2, DrainStage::WaitCoreRd, "wait_core_rd"),
        (3, DrainStage::BarrierBram, "barrier_bram"),
        (4, DrainStage::BarrierMbox, "barrier_mbox"),
        (5, DrainStage::BarrierUart, "barrier_uart"),
        (6, DrainStage::BarrierClint, "barrier_clint"),
        (7, DrainStage::BarrierCacheCtrl, "barrier_cache_ctrl"),
        (8, DrainStage::DrainDdr, "drain_ddr"),
        (9, DrainStage::InvalCache, "inval_cache"),
        (10, DrainStage::HoldReset, "hold_reset"),
        (11, DrainStage::BarrierPlic, "barrier_plic"),
        (12, DrainStage::BarrierHdmi, "barrier_hdmi"),
        (13, DrainStage::Unknown(13), "unknown"),
        (15, DrainStage::Unknown(15), "unknown"),
    ];
    for (raw, expected, name) in cases {
        let decoded = DrainStage::decode(raw);
        assert_eq!(decoded, expected);
        assert_eq!(decoded.code(), raw as u8);
        assert_eq!(decoded.name(), name);
    }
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

// ---------------------------------------------------------------------------
// Goal 1: Mailbox HPS_NOTIFY, race-free UIO IRQ waiting, and fallback tests
// ---------------------------------------------------------------------------

mod mbox_hps_irq {
    use std::cell::RefCell;
    use std::io::Write;
    use std::os::unix::io::FromRawFd;
    use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
    use std::sync::Arc;
    use std::thread;
    use std::time::Duration;

    use super::{mmio_from_buffer, mmio_from_buffer_logged, AccessLog};
    use crate::error::{MailboxError, UioError, WaitError};
    use crate::irq::IrqWaiter;
    use crate::linux::uio::UioIrq;
    use crate::platform;
    use crate::protocol::boot::{self, BootOptions};
    use crate::protocol::ddr::Ddr;
    use crate::protocol::mailbox::{
        CoreResult, HpsNotifyStatus, Mailbox, WaitMode, WaitStrategyUsed,
    };

    fn socketpair() -> (std::fs::File, std::fs::File) {
        let mut fds = [0 as libc::c_int; 2];
        let rc = unsafe {
            libc::socketpair(
                libc::AF_UNIX,
                libc::SOCK_STREAM | libc::SOCK_CLOEXEC,
                0,
                fds.as_mut_ptr(),
            )
        };
        assert_eq!(rc, 0);
        unsafe {
            (
                std::fs::File::from_raw_fd(fds[0]),
                std::fs::File::from_raw_fd(fds[1]),
            )
        }
    }

    fn init_mbox_words() -> Vec<u32> {
        let mut words = vec![0u32; (platform::MAILBOX_CORE_SPAN / 4) as usize];
        let mmio = mmio_from_buffer(&mut words);
        mmio.write64(platform::MBOX_ID as usize, platform::MBOX_ID_VALUE)
            .unwrap();
        mmio.write64(platform::MBOX_CAPS as usize, platform::MBOX_CAPS_VALUE)
            .unwrap();
        words
    }

    fn encoded_accepted(seq: u64) -> u64 {
        (seq << platform::MBOX_CORE_STATUS_SEQ_SHIFT)
            | (platform::MBOX_RESULT_ACCEPTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
            | (1u64 << platform::MBOX_CORE_STATUS_READY_BIT)
    }

    type EnableHook = RefCell<Box<dyn FnMut(u32) -> Result<(), UioError>>>;
    type WaitHook = RefCell<Box<dyn FnMut(u32, Option<Duration>) -> Result<u32, UioError>>>;

    /// Scriptable `IrqWaiter` that lets each test inject exact race
    /// interleavings around `enable_irq()` and `wait_irq()` against a shared
    /// mailbox MMIO buffer.
    struct ScriptedWaiter {
        enable_calls: AtomicU32,
        wait_calls: AtomicU32,
        on_enable: EnableHook,
        on_wait: WaitHook,
    }

    impl ScriptedWaiter {
        fn new(
            on_enable: impl FnMut(u32) -> Result<(), UioError> + 'static,
            on_wait: impl FnMut(u32, Option<Duration>) -> Result<u32, UioError> + 'static,
        ) -> Self {
            Self {
                enable_calls: AtomicU32::new(0),
                wait_calls: AtomicU32::new(0),
                on_enable: RefCell::new(Box::new(on_enable)),
                on_wait: RefCell::new(Box::new(on_wait)),
            }
        }
    }

    impl IrqWaiter for ScriptedWaiter {
        fn enable_irq(&self) -> Result<(), UioError> {
            let n = self.enable_calls.fetch_add(1, Ordering::SeqCst) + 1;
            (self.on_enable.borrow_mut())(n)
        }

        fn disable_irq(&self) -> Result<(), UioError> {
            Ok(())
        }

        fn wait_irq(&self, timeout: Option<Duration>) -> Result<u32, UioError> {
            let n = self.wait_calls.fetch_add(1, Ordering::SeqCst) + 1;
            (self.on_wait.borrow_mut())(n, timeout)
        }
    }

    #[test]
    fn hps_notify_checks_capability_decodes_count_and_reads_back() {
        let mut words = init_mbox_words();
        let log = AccessLog::new();
        let mmio = mmio_from_buffer_logged(&mut words, &log);
        let mbox = Mailbox::from_mmio(mmio.clone());

        // Clear CAPS bit 21: all HPS_NOTIFY operations refuse cleanly.
        mmio.write64(
            platform::MBOX_CAPS as usize,
            platform::MBOX_CAPS_VALUE & !(1u64 << platform::MBOX_CAPS_HPS_NOTIFY_BIT),
        )
        .unwrap();
        assert!(matches!(
            mbox.hps_notify_status(),
            Err(MailboxError::HpsNotificationUnsupported)
        ));
        assert!(matches!(
            mbox.hps_notify_pending(),
            Err(MailboxError::HpsNotificationUnsupported)
        ));
        assert!(matches!(
            mbox.acknowledge_hps_notify(),
            Err(MailboxError::HpsNotificationUnsupported)
        ));

        // Restore CAPS bit 21; populate PENDING=1, NOTIFY_COUNT=0x1234_5678.
        mmio.write64(platform::MBOX_CAPS as usize, platform::MBOX_CAPS_VALUE)
            .unwrap();
        let raw = (0x1234_5678u64 << platform::MBOX_HPS_NOTIFY_COUNT_SHIFT) | 1u64;
        mmio.write64(platform::MBOX_HPS_NOTIFY as usize, raw)
            .unwrap();
        let st = mbox.hps_notify_status().unwrap();
        assert_eq!(st, HpsNotifyStatus { raw, pending: true, count: 0x1234_5678 });
        assert!(mbox.hps_notify_pending().unwrap());

        // Plain fixture memory does not W1C-clear bit 0, so readback stays true;
        // verify the exact write32 -> read32 readback sequence on HPS_NOTIFY.
        assert!(mbox.acknowledge_hps_notify().unwrap());
        let events = log.events();
        let tail = &events[events.len() - 2..];
        assert!(tail[0].write && tail[0].width == 4 && tail[0].value == 1);
        assert!(!tail[1].write && tail[1].width == 4);
        assert_eq!(tail[0].offset, platform::MBOX_HPS_NOTIFY as usize);
        assert_eq!(tail[1].offset, platform::MBOX_HPS_NOTIFY as usize);
    }

    #[test]
    fn wait_result_irq_handles_all_race_interleavings() {
        // Race 1: Result already published before wait starts -> returns
        // immediately after ack + state check without touching enable_irq/wait_irq.
        {
            let mut words = init_mbox_words();
            let mmio = mmio_from_buffer(&mut words);
            mmio.write64(platform::MBOX_CORE_STATUS as usize, encoded_accepted(1))
                .unwrap();
            let mbox = Mailbox::from_mmio(mmio);
            let waiter = ScriptedWaiter::new(
                |_| panic!("enable_irq must not be called when result is already present"),
                |_, _| panic!("wait_irq must not be called when result is already present"),
            );
            let status = mbox.wait_result_irq(1, 100, &waiter).unwrap();
            assert_eq!(status.result, CoreResult::Accepted);
            assert_eq!(status.seq, 1);
        }

        // Race 2: Simultaneous set/clear during acknowledge_hps_notify() ->
        // readback sees still_pending=true (plain RAM stays 1), loops without
        // sleeping or calling enable_irq, and observes result published concurrently.
        {
            let mut words = init_mbox_words();
            let mmio = mmio_from_buffer(&mut words);
            let bg_ptr = words.as_mut_ptr() as usize;
            let bg_len = words.len() * 4;
            let producer = thread::spawn(move || {
                thread::sleep(Duration::from_millis(5));
                let bg = unsafe { crate::Mmio::from_raw(bg_ptr as *mut u8, bg_len) };
                bg.write64(platform::MBOX_CORE_STATUS as usize, encoded_accepted(2))
                    .unwrap();
            });
            let mbox = Mailbox::from_mmio(mmio);
            let waiter = ScriptedWaiter::new(
                |_| panic!("should loop immediately while still_pending readback is true"),
                |_, _| panic!("should not block while still_pending readback is true"),
            );
            let status = mbox.wait_result_irq(2, 500, &waiter).unwrap();
            assert_eq!(status.seq, 2);
            producer.join().unwrap();
        }

        // Races 3, 4, 6 & 7 with genuine W1C hardware emulation on HPS_NOTIFY:
        //   - Iteration 1: W1C clears HPS_NOTIFY to 0 -> enable_irq(1) ->
        //     spurious stale kernel event (count 10) wakes wait_irq(1) while
        //     CORE_STATUS is still 0 -> loops cleanly without false result!
        //   - Iteration 2: Event arrives AFTER ack and BEFORE enable_irq(2)
        //     (simulated by publishing CORE_STATUS + HPS_NOTIFY=1 inside
        //     enable_irq(2)), so GIC level immediately triggers count 11 in
        //     wait_irq(2) -> next iteration observes accepted result!
        {
            let mut words = init_mbox_words();
            let w1c_hook: crate::mmio::WriteHook = Arc::new(|base, offset, _w, val| {
                if offset == platform::MBOX_HPS_NOTIFY as usize {
                    if val & 1 != 0 {
                        unsafe {
                            let p = base.add(offset).cast::<u32>();
                            let cur = core::ptr::read_volatile(p);
                            core::ptr::write_volatile(p, cur & !1u32);
                        }
                    }
                    true
                } else {
                    false
                }
            });
            let mmio = mmio_from_buffer(&mut words).with_write_hook(Arc::clone(&w1c_hook));
            // Start with stale HPS_NOTIFY pending=1 from an earlier event.
            words[platform::MBOX_HPS_NOTIFY as usize / 4] = 1;
            let mbox = Mailbox::from_mmio(mmio.clone());

            let mmio_enable = mmio.clone();
            let waiter = ScriptedWaiter::new(
                move |call| {
                    if call == 2 {
                        // Race 3: core publishes state right between ack and
                        // enable_irq(), and GIC level wakes wait_irq(2).
                        mmio_enable
                            .write64(platform::MBOX_CORE_STATUS as usize, encoded_accepted(3))
                            .unwrap();
                    }
                    Ok(())
                },
                |call, _| Ok(9 + call),
            );
            let status = mbox.wait_result_irq(3, 200, &waiter).unwrap();
            assert_eq!(status.seq, 3);
            assert_eq!(status.result, CoreResult::Accepted);
            assert_eq!(waiter.enable_calls.load(Ordering::SeqCst), 2);
            assert_eq!(waiter.wait_calls.load(Ordering::SeqCst), 2);
            assert_eq!(words[platform::MBOX_HPS_NOTIFY as usize / 4], 0);

            // Also verify clear_stale_first + ack_on_receive in wait_hps_notify
            // with genuine W1C hardware: stale bit 0 is cleared before waiting,
            // then a new event arrives and is acknowledged to 0 on return.
            let mut words_ev = init_mbox_words();
            words_ev[platform::MBOX_HPS_NOTIFY as usize / 4] = 1;
            let words_ev_ptr = words_ev.as_mut_ptr() as usize;
            let mmio_ev = mmio_from_buffer(&mut words_ev).with_write_hook(Arc::clone(&w1c_hook));
            let mbox_ev = Mailbox::from_mmio(mmio_ev);
            let ev_waiter = ScriptedWaiter::new(
                move |_| {
                    // Hardware sets PENDING=1, COUNT=5 while waiting.
                    unsafe {
                        let p = (words_ev_ptr as *mut u32)
                            .add(platform::MBOX_HPS_NOTIFY as usize / 4);
                        core::ptr::write_volatile(p, 1);
                        core::ptr::write_volatile(p.add(1), 5);
                    }
                    Ok(())
                },
                |_, _| Ok(77),
            );
            let ev = mbox_ev
                .wait_hps_notify(&ev_waiter, Some(Duration::from_millis(100)), true, true)
                .unwrap();
            assert!(ev.waited_on_irq);
            assert_eq!(ev.uio_irq_count, Some(77));
            assert!(ev.status_before_ack.pending);
            assert_eq!(ev.status_before_ack.count, 5);
            assert!(!ev.pending_after_ack);
            assert_eq!(words_ev[platform::MBOX_HPS_NOTIFY as usize / 4], 0);

            // Race 4 + 7: Timeout on wait_result_irq when no result arrives,
            // AND boundary completion right as wait_irq returns IrqTimeout.
            let mut words2 = init_mbox_words();
            let mmio2 = mmio_from_buffer(&mut words2).with_write_hook(Arc::clone(&w1c_hook));
            let mbox2 = Mailbox::from_mmio(mmio2.clone());
            let mmio2_wait = mmio2.clone();
            let boundary_waiter = ScriptedWaiter::new(
                |_| Ok(()),
                move |_, _| {
                    mmio2_wait
                        .write64(platform::MBOX_CORE_STATUS as usize, encoded_accepted(8))
                        .unwrap();
                    Err(UioError::IrqTimeout)
                },
            );
            let st8 = mbox2.wait_result_irq(8, 100, &boundary_waiter).unwrap();
            assert_eq!(st8.seq, 8);

            // WaitMode::Auto falls back cleanly to PolledFallback when
            // waiter.enable_irq() returns IrqNotAvailable or IrqControlUnsupported,
            // while WaitMode::Irq explicitly refuses without polling!
            let mut words3 = init_mbox_words();
            let mmio3 = mmio_from_buffer(&mut words3).with_write_hook(Arc::clone(&w1c_hook));
            let mbox3 = Mailbox::from_mmio(mmio3.clone());
            let mmio3_bg = mmio3.clone();
            let eio_waiter = ScriptedWaiter::new(
                move |_| {
                    // Result becomes ready shortly after Auto falls back to poll.
                    mmio3_bg
                        .write64(platform::MBOX_CORE_STATUS as usize, encoded_accepted(12))
                        .unwrap();
                    Err(UioError::IrqNotAvailable)
                },
                |_, _| unreachable!(),
            );
            let (st12, strat12) = mbox3
                .wait_result_with_mode(12, 100, WaitMode::Auto, Some(&eio_waiter))
                .unwrap();
            assert_eq!(st12.seq, 12);
            assert_eq!(strat12, WaitStrategyUsed::PolledFallback);

            // Explicit Irq mode refuses on IrqNotAvailable without falling back.
            let mut words4 = init_mbox_words();
            let mmio4 = mmio_from_buffer(&mut words4).with_write_hook(w1c_hook);
            let mbox4 = Mailbox::from_mmio(mmio4);
            let no_irq_waiter =
                ScriptedWaiter::new(|_| Err(UioError::IrqNotAvailable), |_, _| unreachable!());
            assert!(matches!(
                mbox4.wait_result_with_mode(13, 100, WaitMode::Irq, Some(&no_irq_waiter)),
                Err(WaitError::Irq(UioError::IrqNotAvailable))
            ));
            let no_ctrl_waiter = ScriptedWaiter::new(
                |_| Err(UioError::IrqControlUnsupported),
                |_, _| unreachable!(),
            );
            assert!(matches!(
                mbox4.wait_result_with_mode(13, 100, WaitMode::Irq, Some(&no_ctrl_waiter)),
                Err(WaitError::Irq(UioError::IrqControlUnsupported))
            ));
        }

        // Race 5 & 6 with real UioIrq socketpair: delayed core notification +
        // spurious stale kernel event filtering in wait_hps_notify().
        {
            let mut words = init_mbox_words();
            let mmio = mmio_from_buffer(&mut words);
            let mbox = Mailbox::from_mmio(mmio.clone());
            let (lib_fd, mut kernel_fd) = socketpair();
            let uio_irq = UioIrq::from_file(lib_fd);

            // Inject a stale kernel event count (10) while HPS_NOTIFY.PENDING == 0.
            kernel_fd.write_all(&10u32.to_ne_bytes()).unwrap();
            let ptr_addr = words.as_mut_ptr() as usize;
            let len_bytes = words.len() * 4;
            let fired = Arc::new(AtomicBool::new(false));
            let fired_bg = Arc::clone(&fired);

            let sender = thread::spawn(move || {
                thread::sleep(Duration::from_millis(20));
                let bg = unsafe { crate::Mmio::from_raw(ptr_addr as *mut u8, len_bytes) };
                let notify_val = (3u64 << platform::MBOX_HPS_NOTIFY_COUNT_SHIFT) | 1u64;
                bg.write64(platform::MBOX_HPS_NOTIFY as usize, notify_val)
                    .unwrap();
                fired_bg.store(true, Ordering::SeqCst);
                kernel_fd.write_all(&11u32.to_ne_bytes()).unwrap();
                kernel_fd
            });

            let event = mbox
                .wait_hps_notify(&uio_irq, Some(Duration::from_secs(2)), false, false)
                .unwrap();
            assert!(fired.load(Ordering::SeqCst), "must ignore stale event 10");
            assert!(event.waited_on_irq);
            assert_eq!(event.uio_irq_count, Some(11));
            assert!(event.status_before_ack.pending);
            assert_eq!(event.status_before_ack.count, 3);
            assert!(event.pending_after_ack);
            drop(sender.join().unwrap());
        }

        // Race 7: Boundary completion right as wait_irq reports IrqTimeout ->
        // final state re-check catches the published notification!
        {
            let mut words = init_mbox_words();
            let mmio = mmio_from_buffer(&mut words);
            let mbox = Mailbox::from_mmio(mmio.clone());
            let mmio_for_wait = mmio.clone();
            let waiter = ScriptedWaiter::new(
                |_| Ok(()),
                move |_, _| {
                    // Notification arrives right at poll expiry.
                    mmio_for_wait
                        .write64(
                            platform::MBOX_HPS_NOTIFY as usize,
                            (9u64 << platform::MBOX_HPS_NOTIFY_COUNT_SHIFT) | 1u64,
                        )
                        .unwrap();
                    Err(UioError::IrqTimeout)
                },
            );
            let event = mbox
                .wait_hps_notify(&waiter, Some(Duration::from_millis(50)), false, false)
                .unwrap();
            assert_eq!(event.status_before_ack.count, 9);
            assert!(event.status_before_ack.pending);
        }
    }

    #[test]
    fn wait_result_with_mode_handles_auto_fallback_irq_refusal_and_poll() {
        let mut words = init_mbox_words();
        let mmio = mmio_from_buffer(&mut words);
        mmio.write64(platform::MBOX_CORE_STATUS as usize, encoded_accepted(7))
            .unwrap();
        let mbox = Mailbox::from_mmio(mmio.clone());

        // Poll mode never touches the waiter.
        let panic_waiter = ScriptedWaiter::new(
            |_| panic!("poll mode must not call enable_irq"),
            |_, _| panic!("poll mode must not call wait_irq"),
        );
        let (st, used) = mbox
            .wait_result_with_mode(7, 50, WaitMode::Poll, Some(&panic_waiter))
            .unwrap();
        assert_eq!(st.seq, 7);
        assert_eq!(used, WaitStrategyUsed::Poll);

        // Auto mode with CAPS bit 21 clear falls back to PolledFallback;
        // explicit Irq mode refuses with HpsNotificationUnsupported.
        mmio.write64(
            platform::MBOX_CAPS as usize,
            platform::MBOX_CAPS_VALUE & !(1u64 << platform::MBOX_CAPS_HPS_NOTIFY_BIT),
        )
        .unwrap();
        let (st, used) = mbox
            .wait_result_with_mode(7, 50, WaitMode::Auto, Some(&panic_waiter))
            .unwrap();
        assert_eq!(st.seq, 7);
        assert_eq!(used, WaitStrategyUsed::PolledFallback);
        assert!(matches!(
            mbox.wait_result_with_mode(7, 50, WaitMode::Irq, Some(&panic_waiter)),
            Err(WaitError::HpsNotificationUnsupported)
        ));

        // Explicit Irq mode without waiter refuses with IrqNotAvailable.
        mmio.write64(platform::MBOX_CAPS as usize, platform::MBOX_CAPS_VALUE)
            .unwrap();
        assert!(matches!(
            mbox.wait_result_with_mode(7, 50, WaitMode::Irq, None),
            Err(WaitError::Irq(UioError::IrqNotAvailable))
        ));

        // Auto mode without waiter falls back to PolledFallback.
        let (st, used) = mbox
            .wait_result_with_mode(7, 50, WaitMode::Auto, None)
            .unwrap();
        assert_eq!(st.seq, 7);
        assert_eq!(used, WaitStrategyUsed::PolledFallback);

        // wait_hps_notify propagates IrqNotAvailable and IrqControlUnsupported.
        let no_irq = ScriptedWaiter::new(|_| Err(UioError::IrqNotAvailable), |_, _| unreachable!());
        assert!(matches!(
            mbox.wait_hps_notify(&no_irq, Some(Duration::from_millis(20)), false, true),
            Err(WaitError::Irq(UioError::IrqNotAvailable))
        ));
        let no_ctrl =
            ScriptedWaiter::new(|_| Err(UioError::IrqControlUnsupported), |_, _| unreachable!());
        assert!(matches!(
            mbox.wait_hps_notify(&no_ctrl, Some(Duration::from_millis(20)), false, true),
            Err(WaitError::Irq(UioError::IrqControlUnsupported))
        ));
    }

    #[test]
    fn wait_ready_irq_returns_when_core_ready_is_published() {
        let mut words = init_mbox_words();
        let mmio = mmio_from_buffer(&mut words);
        mmio.write64(
            platform::MBOX_CORE_STATUS as usize,
            1u64 << platform::MBOX_CORE_STATUS_READY_BIT,
        )
        .unwrap();
        let mbox = Mailbox::from_mmio(mmio);
        let waiter = ScriptedWaiter::new(|_| Ok(()), |_, _| Ok(1));
        let status = mbox.wait_ready_irq(50, &waiter).unwrap();
        assert!(status.ready);
    }

    #[test]
    fn boot_execute_with_mode_orders_doorbell_before_hps_notify_ack() {
        let mut mbox_words = init_mbox_words();
        let mut ddr_words = vec![0u32; 1024 / 4];
        {
            let setup = mmio_from_buffer(&mut mbox_words);
            setup
                .write64(
                    platform::MBOX_CORE_STATUS as usize,
                    1u64 << platform::MBOX_CORE_STATUS_READY_BIT,
                )
                .unwrap();
        }
        let doorbell_hook: crate::mmio::WriteHook = Arc::new(|base, offset, _w, val| {
            if offset == platform::MBOX_DOORBELL as usize {
                unsafe {
                    core::ptr::write_volatile(base.add(offset).cast::<u32>(), val as u32);
                    let accepted = encoded_accepted(4);
                    let cs = base.add(platform::MBOX_CORE_STATUS as usize).cast::<u32>();
                    core::ptr::write_volatile(cs, accepted as u32);
                    core::ptr::write_volatile(cs.add(1), (accepted >> 32) as u32);
                }
                true
            } else {
                false
            }
        });
        let log = AccessLog::new();
        let mbox =
            Mailbox::from_mmio(mmio_from_buffer_logged(&mut mbox_words, &log).with_write_hook(doorbell_hook));
        let ddr = Ddr::from_mmio(mmio_from_buffer_logged(&mut ddr_words, &log));
        let waiter = ScriptedWaiter::new(|_| Ok(()), |_, _| Ok(1));
        let (status, strategy) = boot::execute_with_mode(
            &mbox,
            &ddr,
            &[0x13, 0x00, 0x00, 0x00],
            &BootOptions {
                base: platform::PAYLOAD_BASE,
                entry: platform::PAYLOAD_BASE,
                seq: 4,
                timeout_ms: 100,
                cmd: platform::MBOX_CMD_BOOT,
                ..BootOptions::default()
            },
            WaitMode::Irq,
            Some(&waiter),
        )
        .unwrap();
        assert_eq!(status.seq, 4);
        assert_eq!(strategy, WaitStrategyUsed::Irq);

        let events = log.events();
        let doorbell_idx = events
            .iter()
            .position(|e| e.write && e.offset == platform::MBOX_DOORBELL as usize)
            .unwrap();
        let first_notify_idx = events
            .iter()
            .position(|e| e.offset == platform::MBOX_HPS_NOTIFY as usize)
            .unwrap();
        assert!(
            first_notify_idx > doorbell_idx,
            "HPS_NOTIFY ack must occur strictly after DOORBELL"
        );
    }
}

// ---------------------------------------------------------------------------
// Goal 2: ingrid_bringup repeatable warm core restart tests
// ---------------------------------------------------------------------------

mod bringup_restart {
    use std::cell::RefCell;

    use super::mmio_from_buffer;
    use crate::error::GhrdError;
    use crate::ghrd::{
        BringupBus, BringupControl, BringupFsmState, CoreRestartOptions, DrainStage,
    };
    use crate::platform;

    /// Behavioral model of the `ingrid_bringup` register file and restart FSM
    /// matching the finalized Goal 2 contract (#14).
    struct FakeBringupHw {
        state: RefCell<HwState>,
    }

    struct HwState {
        restart_capable: bool,
        control: u32,
        released: bool,
        core_held: bool,
        busy: bool,
        done: bool,
        err_timeout: bool,
        err_overlap: bool,
        stall_active: bool,
        fsm_state: BringupFsmState,
        fault_stage: DrainStage,
        live_stage: DrainStage,
        epoch: u32,
        timeout_cycles: u32,
        /// Next restart behavior injected by tests.
        script: RestartScript,
    }

    #[derive(Clone, Copy)]
    enum RestartScript {
        CompleteImmediately,
        TimeoutAt(DrainStage),
        StayBusyForever(DrainStage),
        DoneWithoutEpochAdvance,
    }

    impl FakeBringupHw {
        fn new(restart_capable: bool) -> Self {
            Self {
                state: RefCell::new(HwState {
                    restart_capable,
                    control: 1,
                    released: true,
                    core_held: false,
                    busy: false,
                    done: false,
                    err_timeout: false,
                    err_overlap: false,
                    stall_active: false,
                    fsm_state: BringupFsmState::Idle,
                    fault_stage: DrainStage::Idle,
                    live_stage: DrainStage::Idle,
                    epoch: 0,
                    timeout_cycles: platform::BRINGUP_DEFAULT_TIMEOUT_CYCLES,
                    script: RestartScript::CompleteImmediately,
                }),
            }
        }

        fn set_script(&self, script: RestartScript) {
            self.state.borrow_mut().script = script;
        }

        fn simulate_late_unstall(&self) {
            let mut st = self.state.borrow_mut();
            assert_eq!(st.fsm_state, BringupFsmState::Timeout);
            st.stall_active = false;
            st.fsm_state = BringupFsmState::Parked;
            st.live_stage = DrainStage::HoldReset;
        }
    }

    impl BringupBus for &FakeBringupHw {
        fn read_reg(&self, offset: u64) -> Result<u32, GhrdError> {
            let st = self.state.borrow();
            let val = match offset {
                platform::BRINGUP_CONTROL => st.control,
                platform::BRINGUP_STATUS => {
                    let mut s = 0u32;
                    if st.released {
                        s |= platform::BRINGUP_STATUS_CORE_RELEASED_MASK;
                    }
                    if st.restart_capable {
                        s |= platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK;
                        if st.busy {
                            s |= platform::BRINGUP_STATUS_RESTART_BUSY_MASK;
                        }
                        if st.done {
                            s |= platform::BRINGUP_STATUS_RESTART_DONE_MASK;
                        }
                        if st.err_timeout {
                            s |= platform::BRINGUP_STATUS_RESTART_ERR_TIMEOUT_MASK;
                        }
                        if st.err_overlap {
                            s |= platform::BRINGUP_STATUS_RESTART_ERR_OVERLAP_MASK;
                        }
                        if st.stall_active {
                            s |= platform::BRINGUP_STATUS_RESTART_STALL_ACTIVE_MASK;
                        }
                        if st.core_held {
                            s |= platform::BRINGUP_STATUS_CORE_HELD_MASK;
                        }
                        s |= (st.fsm_state.code() as u32) << platform::BRINGUP_STATUS_FSM_STATE_SHIFT;
                        s |= (st.live_stage.code() as u32) << platform::BRINGUP_STATUS_DRAIN_STAGE_SHIFT;
                    }
                    s
                }
                platform::BRINGUP_RESTART_STATUS => {
                    let mut r = 0u32;
                    if st.busy {
                        r |= platform::BRINGUP_RESTART_STATUS_BUSY_MASK;
                    }
                    if st.done {
                        r |= platform::BRINGUP_RESTART_STATUS_DONE_MASK;
                    }
                    if st.err_timeout {
                        r |= platform::BRINGUP_RESTART_STATUS_ERR_TIMEOUT_MASK;
                    }
                    if st.err_overlap {
                        r |= platform::BRINGUP_RESTART_STATUS_ERR_OVERLAP_MASK;
                    }
                    if st.stall_active {
                        r |= platform::BRINGUP_RESTART_STATUS_STALL_ACTIVE_MASK;
                    }
                    if st.core_held {
                        r |= platform::BRINGUP_RESTART_STATUS_CORE_HELD_MASK;
                    }
                    r |= (st.fault_stage.code() as u32)
                        << platform::BRINGUP_RESTART_STATUS_FAULT_STAGE_SHIFT;
                    r |= (st.live_stage.code() as u32)
                        << platform::BRINGUP_RESTART_STATUS_LIVE_STAGE_SHIFT;
                    r
                }
                platform::BRINGUP_RESTART_TIMEOUT => st.timeout_cycles,
                platform::BRINGUP_RESTART_EPOCH => st.epoch,
                _ => 0,
            };
            Ok(val)
        }

        fn write_reg(&self, offset: u64, value: u32) -> Result<(), GhrdError> {
            let mut st = self.state.borrow_mut();
            match offset {
                platform::BRINGUP_CONTROL => {
                    if value & platform::BRINGUP_CONTROL_CORE_RELEASE_MASK != 0 {
                        if st.busy || st.fsm_state == BringupFsmState::Parked || st.err_timeout {
                            st.err_overlap = true;
                        } else {
                            st.control = 1;
                            st.released = true;
                            st.core_held = false;
                        }
                    }
                }
                platform::BRINGUP_RESTART_TIMEOUT => {
                    st.timeout_cycles = value;
                }
                platform::BRINGUP_RESTART_STATUS => {
                    if value & platform::BRINGUP_RESTART_STATUS_ERR_OVERLAP_MASK != 0 {
                        st.err_overlap = false;
                    }
                    if value & platform::BRINGUP_RESTART_STATUS_ERR_TIMEOUT_MASK != 0
                        && !st.stall_active
                    {
                        st.err_timeout = false;
                        st.fault_stage = DrainStage::Idle;
                    }
                }
                platform::BRINGUP_RESTART_CTRL => {
                    if value & platform::BRINGUP_RESTART_CTRL_RESTART_REQ_MASK == 0 {
                        return Ok(());
                    }
                    if st.busy || st.err_timeout {
                        st.err_overlap = true;
                        return Ok(());
                    }
                    let auto_resume =
                        (value & platform::BRINGUP_RESTART_CTRL_AUTO_RESUME_MASK) != 0;
                    match st.script {
                        RestartScript::CompleteImmediately => {
                            st.busy = false;
                            st.done = true;
                            st.epoch = st.epoch.wrapping_add(1);
                            st.fsm_state = BringupFsmState::Idle;
                            st.live_stage = DrainStage::Idle;
                            st.control = if auto_resume { 1 } else { 0 };
                            st.released = auto_resume;
                            st.core_held = !auto_resume;
                        }
                        RestartScript::TimeoutAt(stage) => {
                            st.busy = false;
                            st.done = false;
                            st.err_timeout = true;
                            st.stall_active = true;
                            st.fsm_state = BringupFsmState::Timeout;
                            st.fault_stage = stage;
                            st.live_stage = stage;
                        }
                        RestartScript::StayBusyForever(stage) => {
                            st.busy = true;
                            st.done = false;
                            st.stall_active = true;
                            st.fsm_state = BringupFsmState::Drain;
                            st.live_stage = stage;
                        }
                        RestartScript::DoneWithoutEpochAdvance => {
                            st.busy = false;
                            st.done = true;
                            st.fsm_state = BringupFsmState::Idle;
                        }
                    }
                }
                _ => {}
            }
            Ok(())
        }
    }

    #[test]
    fn bringup_restart_rejects_non_capable_hardware() {
        let hw = FakeBringupHw::new(false);
        let ctrl = BringupControl::new(&hw);
        let st = ctrl.restart_status().unwrap();
        assert!(!st.restart_capable);
        assert!(matches!(
            ctrl.core_restart(&CoreRestartOptions::default()),
            Err(GhrdError::RestartUnsupported)
        ));
        assert!(matches!(
            ctrl.clear_restart_errors(true, true),
            Err(GhrdError::RestartUnsupported)
        ));
        assert!(matches!(
            ctrl.set_restart_timeout_cycles(1000),
            Err(GhrdError::RestartUnsupported)
        ));
        assert!(matches!(
            ctrl.restart_epoch(),
            Err(GhrdError::RestartUnsupported)
        ));
    }

    #[test]
    fn bringup_restart_auto_resume_and_hold_then_release() {
        let hw = FakeBringupHw::new(true);
        let ctrl = BringupControl::new(&hw);

        // Auto-resume restart advances epoch 0 -> 1 and leaves core running.
        let r1 = ctrl
            .core_restart(&CoreRestartOptions {
                auto_resume: true,
                hw_timeout_cycles: Some(250_000),
                poll_timeout_ms: 100,
            })
            .unwrap();
        assert_eq!(r1.epoch_before, 0);
        assert_eq!(r1.epoch_after, 1);
        assert!(r1.status.done && !r1.status.busy);
        assert!(r1.status.released && !r1.status.core_held);
        assert_eq!(r1.status.timeout_cycles, 250_000);

        // Restart-and-hold (AUTO_RESUME=0) advances epoch 1 -> 2 and parks core.
        let r2 = ctrl
            .core_restart(&CoreRestartOptions {
                auto_resume: false,
                hw_timeout_cycles: None,
                poll_timeout_ms: 100,
            })
            .unwrap();
        assert_eq!(r2.epoch_before, 1);
        assert_eq!(r2.epoch_after, 2);
        assert!(r2.status.core_held && !r2.status.released && !r2.status.requested);

        // core_release() resumes the held core cleanly.
        let released = ctrl.core_release().unwrap();
        assert!(released.requested && released.released);
        let st = ctrl.restart_status().unwrap();
        assert!(!st.core_held && st.released);
    }

    #[test]
    fn bringup_restart_timeout_stall_and_late_unstall_recovery() {
        let hw = FakeBringupHw::new(true);
        let ctrl = BringupControl::new(&hw);

        // 1. Trigger drain timeout at BARRIER_UART with STALL_ACTIVE=1.
        hw.set_script(RestartScript::TimeoutAt(DrainStage::BarrierUart));
        match ctrl.core_restart(&CoreRestartOptions::default()) {
            Err(GhrdError::RestartTimeout {
                fault_stage,
                stall_active,
            }) => {
                assert_eq!(fault_stage, DrainStage::BarrierUart);
                assert!(stall_active);
            }
            other => panic!("expected RestartTimeout, got {other:?}"),
        }

        // 2. While stalled, clearing ERR_TIMEOUT is refused; new restart &
        //    core_release are refused.
        assert!(matches!(
            ctrl.clear_restart_errors(true, false),
            Err(GhrdError::RestartStalled { .. })
        ));
        assert!(matches!(
            ctrl.core_restart(&CoreRestartOptions::default()),
            Err(GhrdError::RestartPendingError {
                err_timeout: true,
                stall_active: true,
                ..
            })
        ));
        assert!(matches!(
            ctrl.core_release(),
            Err(GhrdError::RestartTimeout {
                stall_active: true,
                ..
            })
        ));

        // 3. Slow target unstalls -> S_TIMEOUT_PARKED.
        hw.simulate_late_unstall();
        let parked = ctrl.restart_status().unwrap();
        assert!(parked.is_timeout_parked());
        assert!(!parked.stall_active && parked.err_timeout);

        // 4. HPS clears ERR_TIMEOUT -> S_PARKED_READY.
        let cleared = ctrl.clear_restart_errors(true, false).unwrap();
        assert!(cleared.cleared_timeout);
        assert!(cleared.status.is_parked_ready());

        // 5. core_release() still rejected while parked mid-handshake.
        assert!(matches!(ctrl.core_release(), Err(GhrdError::RestartOverlap)));

        // 6. Retry core_restart succeeds immediately and advances epoch.
        hw.set_script(RestartScript::CompleteImmediately);
        let recovered = ctrl.core_restart(&CoreRestartOptions::default()).unwrap();
        assert_eq!(recovered.epoch_before, 0);
        assert_eq!(recovered.epoch_after, 1);
        assert_eq!(recovered.status.fsm_state, BringupFsmState::Idle);
    }

    #[test]
    fn bringup_restart_poll_timeout_and_epoch_unchanged_and_mmio_bus() {
        let hw = FakeBringupHw::new(true);
        let ctrl = BringupControl::new(&hw);

        // Infinite HW wait (timeout=0) with permanently stalled target ->
        // surfaces RestartPollTimeout instead of falsely claiming completion.
        hw.set_script(RestartScript::StayBusyForever(DrainStage::BarrierBram));
        assert!(matches!(
            ctrl.core_restart(&CoreRestartOptions {
                auto_resume: true,
                hw_timeout_cycles: Some(0),
                poll_timeout_ms: 5,
            }),
            Err(GhrdError::RestartPollTimeout {
                busy: true,
                stall_active: true,
                live_stage,
            }) if live_stage == DrainStage::BarrierBram
        ));
        assert!(matches!(ctrl.core_release(), Err(GhrdError::RestartBusy)));

        // DONE without epoch increment is caught as RestartEpochUnchanged.
        let hw2 = FakeBringupHw::new(true);
        hw2.set_script(RestartScript::DoneWithoutEpochAdvance);
        let ctrl2 = BringupControl::new(&hw2);
        assert!(matches!(
            ctrl2.core_restart(&CoreRestartOptions::default()),
            Err(GhrdError::RestartEpochUnchanged { epoch: 0 })
        ));

        // Direct MMIO adapter decodes registers from exact generated offsets.
        let mut words = vec![0u32; (platform::BRINGUP_HPS_SPAN / 4) as usize];
        let mmio = mmio_from_buffer(&mut words);
        mmio.write32(platform::BRINGUP_CONTROL as usize, 1).unwrap();
        mmio.write32(
            platform::BRINGUP_STATUS as usize,
            platform::BRINGUP_STATUS_CORE_RELEASED_MASK
                | platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK,
        )
        .unwrap();
        mmio.write32(platform::BRINGUP_RESTART_EPOCH as usize, 42)
            .unwrap();
        mmio.write32(
            platform::BRINGUP_RESTART_TIMEOUT as usize,
            platform::BRINGUP_DEFAULT_TIMEOUT_CYCLES,
        )
        .unwrap();
        let mmio_ctrl = BringupControl::from_mmio(mmio);
        assert_eq!(mmio_ctrl.restart_epoch().unwrap(), 42);
        assert_eq!(
            mmio_ctrl.restart_timeout_cycles().unwrap(),
            platform::BRINGUP_DEFAULT_TIMEOUT_CYCLES
        );
    }
}

// ---------------------------------------------------------------------------
// Shared HAL: custom MmioBackend, deterministic WaitClock, and SimBackend IPC
// ---------------------------------------------------------------------------

mod hal_and_sim {
    use std::io::{Read, Write};
    use std::os::unix::net::{UnixListener, UnixStream};
    use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
    use std::sync::{Arc, Mutex};
    use std::thread;
    use std::time::Duration;

    use super::TempDir;
    use crate::backend::WaitClock;
    use crate::config::BoundaryConfig;
    use crate::error::{
        AccessError, BackendError, GhrdError, HandoffWaitError, HpsError, MailboxError, UioError,
        WaitError,
    };
    use crate::ghrd::{
        BringupControl, CoreRestartOptions, GHRD_BRAM_ADDR, GHRD_BRAM_SIZE, GHRD_BRAM_UIO_NAME,
    };
    use crate::hps::{BramSelector, IngridHps};
    use crate::mmio::{AccessLog, AccessWidth, Mmio, MmioBackend};
    use crate::platform;
    use crate::protocol::bram::Bram;
    use crate::protocol::cache_ctrl;
    use crate::protocol::ddr::{self, DdrAccessMode, DdrSelector};
    use crate::protocol::mailbox::{self, CoreResult, Mailbox, WaitMode, WaitStrategyUsed};
    use crate::sim::{
        RequestHeader, ResponseHeader, SimBackend, SimClient, SimClockConfig, SimOpcode, SimSpace,
        SimStatus, REQUEST_HEADER_LEN, RESPONSE_HEADER_LEN, SIM_MAGIC, SIM_PROTOCOL_VERSION,
    };

    #[derive(Debug)]
    struct VecMmioBackend {
        bytes: Mutex<Vec<u8>>,
        fail_next: AtomicBool,
    }

    impl VecMmioBackend {
        fn new(len: usize) -> Self {
            Self {
                bytes: Mutex::new(vec![0u8; len]),
                fail_next: AtomicBool::new(false),
            }
        }

        fn check_fault(&self) -> Result<(), AccessError> {
            if self.fail_next.swap(false, Ordering::SeqCst) {
                return Err(AccessError::Transport("injected transport fault".to_string()));
            }
            Ok(())
        }
    }

    impl MmioBackend for VecMmioBackend {
        fn len(&self) -> usize {
            self.bytes.lock().unwrap().len()
        }

        fn read8(&self, offset: usize) -> Result<u8, AccessError> {
            self.check_fault()?;
            Ok(self.bytes.lock().unwrap()[offset])
        }

        fn read16(&self, offset: usize) -> Result<u16, AccessError> {
            self.check_fault()?;
            let guard = self.bytes.lock().unwrap();
            Ok(u16::from_le_bytes([guard[offset], guard[offset + 1]]))
        }

        fn read32(&self, offset: usize) -> Result<u32, AccessError> {
            self.check_fault()?;
            let guard = self.bytes.lock().unwrap();
            Ok(u32::from_le_bytes([
                guard[offset],
                guard[offset + 1],
                guard[offset + 2],
                guard[offset + 3],
            ]))
        }

        fn write8(&self, offset: usize, value: u8) -> Result<(), AccessError> {
            self.check_fault()?;
            self.bytes.lock().unwrap()[offset] = value;
            Ok(())
        }

        fn write16(&self, offset: usize, value: u16) -> Result<(), AccessError> {
            self.check_fault()?;
            let mut guard = self.bytes.lock().unwrap();
            guard[offset..offset + 2].copy_from_slice(&value.to_le_bytes());
            Ok(())
        }

        fn write32(&self, offset: usize, value: u32) -> Result<(), AccessError> {
            self.check_fault()?;
            let mut guard = self.bytes.lock().unwrap();
            guard[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
            Ok(())
        }
    }

    #[derive(Debug)]
    struct FakeClock {
        now_ns: AtomicU64,
        poll_step_ns: u64,
        scale_div: u64,
        poll_sleeps: AtomicU64,
    }

    impl FakeClock {
        fn new(poll_step_ns: u64, scale_div: u64) -> Self {
            Self {
                now_ns: AtomicU64::new(0),
                poll_step_ns,
                scale_div,
                poll_sleeps: AtomicU64::new(0),
            }
        }
    }

    impl WaitClock for FakeClock {
        fn now_ns(&self) -> u64 {
            self.now_ns.load(Ordering::SeqCst)
        }

        fn scale_timeout_ns(&self, timeout: Duration) -> u64 {
            if timeout.is_zero() {
                return 0;
            }
            let div = u128::from(self.scale_div.max(1));
            (timeout.as_nanos() / div).max(1).min(u64::MAX as u128) as u64
        }

        fn sleep_poll(&self, _interval: Duration) {
            self.poll_sleeps.fetch_add(1, Ordering::SeqCst);
            self.now_ns.fetch_add(self.poll_step_ns, Ordering::SeqCst);
        }

        fn sleep_evidence(&self, _interval: Duration) {
            self.now_ns.fetch_add(100_000, Ordering::SeqCst);
        }
    }

    #[test]
    fn custom_mmio_backend_enforces_bounds_alignment_two_32bit_split_and_faults() {
        let backend = Arc::new(VecMmioBackend::new(32));
        let log = AccessLog::new();
        let mmio = Mmio::from_backend(Arc::clone(&backend) as Arc<dyn MmioBackend + Send + Sync>)
            .with_access_log(log.clone());

        assert_eq!(mmio.len(), 32);
        assert!(!mmio.is_empty());

        // Bounds and alignment checks happen in the shared Mmio frontend.
        assert_eq!(mmio.read32(29), Err(AccessError::AccessOutOfBounds));
        assert_eq!(mmio.write32(2, 0), Err(AccessError::AccessMisaligned));
        assert_eq!(mmio.read16(1), Err(AccessError::AccessMisaligned));
        assert_eq!(mmio.read64(2), Err(AccessError::AccessMisaligned));
        assert_eq!(mmio.write64(28, 0), Err(AccessError::AccessOutOfBounds));

        // 8/16/32/64-bit roundtrip.
        mmio.write8(1, 0x5A).unwrap();
        mmio.write16(2, 0xBEEF).unwrap();
        mmio.write32(4, 0x1234_5678).unwrap();
        mmio.write64(8, 0xFEDC_BA98_7654_3210).unwrap();

        assert_eq!(mmio.read8(1).unwrap(), 0x5A);
        assert_eq!(mmio.read16(2).unwrap(), 0xBEEF);
        assert_eq!(mmio.read32(4).unwrap(), 0x1234_5678);
        assert_eq!(mmio.read64(8).unwrap(), 0xFEDC_BA98_7654_3210);

        // Verify write64 issued two ordered 32-bit writes: low at 8, high at 12.
        let events = log.events();
        let write64_events: Vec<_> = events
            .iter()
            .filter(|e| e.write && (e.offset == 8 || e.offset == 12))
            .collect();
        assert_eq!(write64_events.len(), 2);
        assert_eq!(write64_events[0].offset, 8);
        assert_eq!(write64_events[0].width, 4);
        assert_eq!(write64_events[0].value, 0x7654_3210);
        assert_eq!(write64_events[1].offset, 12);
        assert_eq!(write64_events[1].width, 4);
        assert_eq!(write64_events[1].value, 0xFEDC_BA98);

        // Backend transport errors propagate cleanly without panicking.
        backend.fail_next.store(true, Ordering::SeqCst);
        assert!(matches!(mmio.read32(0), Err(AccessError::Transport(_))));
    }

    #[test]
    fn deterministic_wait_clock_drives_bram_mailbox_and_bringup_timeouts_without_sleeping() {
        // 10_000 ns poll step, 50x timeout scaling: 1 ms timeout => 20_000 ns => 2 poll sleeps.
        let clock = Arc::new(FakeClock::new(10_000, 50));

        // Bram::wait_handoff expires purely via FakeClock.
        let bram_mmio = Mmio::from_backend(Arc::new(VecMmioBackend::new(platform::RAM_SIZE as usize)));
        let bram = Bram::from_mmio_with_clock(bram_mmio, Arc::clone(&clock) as Arc<dyn WaitClock>);
        assert!(matches!(
            bram.wait_handoff(1, 1),
            Err(HandoffWaitError::Timeout)
        ));
        assert_eq!(clock.poll_sleeps.load(Ordering::SeqCst), 2);
        assert_eq!(clock.now_ns.load(Ordering::SeqCst), 20_000);

        // Mailbox::wait_result expires purely via FakeClock.
        let mbox_mmio =
            Mmio::from_backend(Arc::new(VecMmioBackend::new(platform::MAILBOX_CORE_SPAN as usize)));
        let mbox =
            Mailbox::from_mmio_with_clock(mbox_mmio, Arc::clone(&clock) as Arc<dyn WaitClock>);
        assert!(matches!(mbox.wait_result(1, 1), Err(WaitError::Timeout)));
        assert_eq!(clock.poll_sleeps.load(Ordering::SeqCst), 4);
        assert_eq!(clock.now_ns.load(Ordering::SeqCst), 40_000);

        // BringupControl::core_restart poll timeout expires via FakeClock.
        let bringup_mmio = Mmio::from_backend(Arc::new(VecMmioBackend::new(
            platform::BRINGUP_HPS_SPAN as usize,
        )));
        bringup_mmio
            .write32(
                platform::BRINGUP_STATUS as usize,
                platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK,
            )
            .unwrap();
        let ctrl =
            BringupControl::with_clock(bringup_mmio, Arc::clone(&clock) as Arc<dyn WaitClock>);
        assert!(matches!(
            ctrl.core_restart(&CoreRestartOptions {
                auto_resume: true,
                hw_timeout_cycles: None,
                poll_timeout_ms: 1,
            }),
            Err(GhrdError::RestartPollTimeout { .. })
        ));
        assert_eq!(clock.poll_sleeps.load(Ordering::SeqCst), 6);
    }

    #[test]
    fn sim_ipc_headers_encode_and_decode_exact_little_endian_wire_format() {
        let mut req = RequestHeader::new(SimOpcode::Write);
        req.space = SimSpace::Bringup as u32;
        req.width_or_len = 4;
        req.arg0 = 0x18;
        req.arg1 = 0xDEAD_BEEF_CAFE_BABE;
        let bytes = req.encode();
        assert_eq!(bytes.len(), REQUEST_HEADER_LEN);
        assert_eq!(&bytes[0..4], &SIM_MAGIC.to_le_bytes());
        assert_eq!(&bytes[4..6], &SIM_PROTOCOL_VERSION.to_le_bytes());
        assert_eq!(&bytes[6..8], &(SimOpcode::Write as u16).to_le_bytes());
        assert_eq!(&bytes[8..12], &2u32.to_le_bytes());
        assert_eq!(&bytes[12..16], &4u32.to_le_bytes());
        assert_eq!(&bytes[16..24], &0x18u64.to_le_bytes());
        assert_eq!(&bytes[24..32], &0xDEAD_BEEF_CAFE_BABEu64.to_le_bytes());
        assert_eq!(RequestHeader::decode(&bytes), req);

        let resp = ResponseHeader::ok(0x1234_5678_9ABC_DEF0, 1, 8);
        let rbytes = resp.encode();
        assert_eq!(rbytes.len(), RESPONSE_HEADER_LEN);
        assert_eq!(&rbytes[0..4], &SIM_MAGIC.to_le_bytes());
        assert_eq!(&rbytes[4..6], &(SimStatus::Ok as u16).to_le_bytes());
        assert_eq!(&rbytes[6..8], &0u16.to_le_bytes());
        assert_eq!(&rbytes[8..12], &8u32.to_le_bytes());
        assert_eq!(&rbytes[12..16], &1u32.to_le_bytes());
        assert_eq!(&rbytes[16..24], &0x1234_5678_9ABC_DEF0u64.to_le_bytes());
        assert_eq!(ResponseHeader::decode(&rbytes), resp);
    }

    struct MockSimState {
        bram: Vec<u8>,
        ddr: Vec<u8>,
        mbox: Vec<u8>,
        bringup: Vec<u8>,
        cache_ctrl: Vec<u8>,
        ddr_wait_cycles: u32,
        ddr_read_latency: u32,
        time_ns: u64,
        irq_available: bool,
        irq_enabled: bool,
        irq_count: u32,
        uart_tx: Vec<u8>,
        uart_rx: Vec<u8>,
        regs: [u64; 32],
        reset_count: u32,
    }

    impl MockSimState {
        fn new() -> Self {
            let mut mbox = vec![0u8; platform::MAILBOX_CORE_SPAN as usize];
            mbox[platform::MBOX_ID as usize..platform::MBOX_ID as usize + 8]
                .copy_from_slice(&platform::MBOX_ID_VALUE.to_le_bytes());
            mbox[platform::MBOX_CAPS as usize..platform::MBOX_CAPS as usize + 8]
                .copy_from_slice(&platform::MBOX_CAPS_VALUE.to_le_bytes());

            let mut cache_ctrl = vec![0u8; platform::CACHE_CTRL_CORE_SPAN as usize];
            cache_ctrl[platform::CACHE_CTRL_ID as usize..platform::CACHE_CTRL_ID as usize + 8]
                .copy_from_slice(&platform::CACHE_CTRL_ID_VALUE.to_le_bytes());
            cache_ctrl[platform::CACHE_CTRL_CAPS as usize..platform::CACHE_CTRL_CAPS as usize + 8]
                .copy_from_slice(&platform::CACHE_CTRL_CAPS_VALUE.to_le_bytes());
            cache_ctrl[platform::CACHE_CTRL_DDR_CORE_BASE as usize
                ..platform::CACHE_CTRL_DDR_CORE_BASE as usize + 8]
                .copy_from_slice(&platform::DDR_CORE_BASE.to_le_bytes());
            cache_ctrl[platform::CACHE_CTRL_DDR_SPAN as usize
                ..platform::CACHE_CTRL_DDR_SPAN as usize + 8]
                .copy_from_slice(&platform::DDR_SIZE.to_le_bytes());
            cache_ctrl[platform::CACHE_CTRL_DDR_HPS_PHYS_BASE as usize
                ..platform::CACHE_CTRL_DDR_HPS_PHYS_BASE as usize + 8]
                .copy_from_slice(&platform::DDR_HPS_PHYS_BASE.to_le_bytes());

            let mut bringup = vec![0u8; platform::BRINGUP_HPS_SPAN as usize];
            let status_init = platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK
                | platform::BRINGUP_STATUS_CORE_HELD_MASK;
            bringup[platform::BRINGUP_STATUS as usize..platform::BRINGUP_STATUS as usize + 4]
                .copy_from_slice(&status_init.to_le_bytes());
            bringup[platform::BRINGUP_RESTART_TIMEOUT as usize
                ..platform::BRINGUP_RESTART_TIMEOUT as usize + 4]
                .copy_from_slice(&platform::BRINGUP_DEFAULT_TIMEOUT_CYCLES.to_le_bytes());

            let mut regs = [0u64; 32];
            regs[10] = 0x4000;

            Self {
                bram: vec![0u8; platform::BRAM_SIZE as usize],
                ddr: vec![0u8; 256 * 1024],
                mbox,
                bringup,
                cache_ctrl,
                ddr_wait_cycles: 0,
                ddr_read_latency: 1,
                time_ns: 100,
                irq_available: true,
                irq_enabled: false,
                irq_count: 0,
                uart_tx: b"INGRID\r\n".to_vec(),
                uart_rx: Vec::new(),
                regs,
                reset_count: 0,
            }
        }

        fn mem_mut(&mut self, space: u32) -> Option<&mut [u8]> {
            match SimSpace::from_u32(space)? {
                SimSpace::Bram => Some(&mut self.bram),
                SimSpace::Mbox => Some(&mut self.mbox),
                SimSpace::Bringup => Some(&mut self.bringup),
                SimSpace::Ddr => Some(&mut self.ddr),
                SimSpace::CacheCtrl => Some(&mut self.cache_ctrl),
            }
        }

        fn handle(&mut self, req: RequestHeader, payload: &[u8]) -> (ResponseHeader, Vec<u8>, bool) {
            let Some(op) = SimOpcode::from_u16(req.opcode) else {
                return (ResponseHeader::error(SimStatus::InvalidArg), Vec::new(), false);
            };
            match op {
                SimOpcode::Ping => (
                    ResponseHeader::ok(self.time_ns, u32::from(self.irq_available), 0),
                    Vec::new(),
                    false,
                ),
                SimOpcode::Read => {
                    let width = req.width_or_len as usize;
                    let off = req.arg0 as usize;
                    if !matches!(width, 1 | 2 | 4) || !off.is_multiple_of(width) {
                        return (ResponseHeader::error(SimStatus::InvalidArg), Vec::new(), false);
                    }
                    let Some(mem) = self.mem_mut(req.space) else {
                        return (ResponseHeader::error(SimStatus::InvalidArg), Vec::new(), false);
                    };
                    if off + width > mem.len() {
                        return (ResponseHeader::error(SimStatus::OutOfBounds), Vec::new(), false);
                    }
                    let mut val = 0u64;
                    for i in 0..width {
                        val |= u64::from(mem[off + i]) << (8 * i);
                    }
                    self.time_ns += 20;
                    (ResponseHeader::ok(val, 0, 0), Vec::new(), false)
                }
                SimOpcode::Write => {
                    let width = req.width_or_len as usize;
                    let off = req.arg0 as usize;
                    if !matches!(width, 1 | 2 | 4) || !off.is_multiple_of(width) {
                        return (ResponseHeader::error(SimStatus::InvalidArg), Vec::new(), false);
                    }
                    let Some(mem) = self.mem_mut(req.space) else {
                        return (ResponseHeader::error(SimStatus::InvalidArg), Vec::new(), false);
                    };
                    if off + width > mem.len() {
                        return (ResponseHeader::error(SimStatus::OutOfBounds), Vec::new(), false);
                    }
                    for i in 0..width {
                        mem[off + i] = ((req.arg1 >> (8 * i)) & 0xFF) as u8;
                    }
                    // Minimal behavioral hooks for mock bringup & mailbox.
                    if req.space == SimSpace::Bringup as u32
                        && off == platform::BRINGUP_CONTROL as usize
                        && (req.arg1 & 1) != 0
                    {
                        let status = platform::BRINGUP_STATUS_CORE_RELEASED_MASK
                            | platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK;
                        self.bringup[4..8].copy_from_slice(&status.to_le_bytes());
                        let ready = 1u64 << platform::MBOX_CORE_STATUS_READY_BIT;
                        self.mbox[platform::MBOX_CORE_STATUS as usize
                            ..platform::MBOX_CORE_STATUS as usize + 8]
                            .copy_from_slice(&ready.to_le_bytes());
                    }
                    if req.space == SimSpace::Mbox as u32
                        && off == platform::MBOX_DOORBELL as usize
                        && (req.arg1 & 1) != 0
                    {
                        // Simulate accepted response + level IRQ immediately on next wait.
                        let req_meta = u64::from_le_bytes(
                            self.mbox[platform::MBOX_REQ_META as usize
                                ..platform::MBOX_REQ_META as usize + 8]
                                .try_into()
                                .unwrap(),
                        );
                        let seq = req_meta >> platform::MBOX_REQ_META_SEQ_SHIFT;
                        let accepted = (1u64 << platform::MBOX_CORE_STATUS_READY_BIT)
                            | (platform::MBOX_RESULT_ACCEPTED
                                << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
                            | (seq << platform::MBOX_CORE_STATUS_SEQ_SHIFT);
                        self.mbox[platform::MBOX_CORE_STATUS as usize
                            ..platform::MBOX_CORE_STATUS as usize + 8]
                            .copy_from_slice(&accepted.to_le_bytes());
                        let db_off = platform::MBOX_DOORBELL_COUNT as usize;
                        let prev = u64::from_le_bytes(
                            self.mbox[db_off..db_off + 8].try_into().unwrap(),
                        );
                        self.mbox[db_off..db_off + 8].copy_from_slice(&(prev + 1).to_le_bytes());
                        if self.irq_available {
                            self.irq_count += 1;
                        }
                    }
                    if req.space == SimSpace::Mbox as u32
                        && off == platform::MBOX_HPS_NOTIFY as usize
                        && (req.arg1 & 1) != 0
                    {
                        self.mbox[off] &= !1;
                    }
                    if req.space == SimSpace::CacheCtrl as u32
                        && off == platform::CACHE_CTRL_CMD as usize
                    {
                        let st_off = platform::CACHE_CTRL_STATUS as usize;
                        let mut st = u64::from_le_bytes(
                            self.cache_ctrl[st_off..st_off + 8].try_into().unwrap(),
                        );
                        let epoch = (st >> 32).wrapping_add(1);
                        let mut lo = (st as u32) & !(platform::CACHE_CTRL_STATUS_BUSY_MASK as u32);
                        if (req.arg1 & 0x5) != 0 {
                            lo |= platform::CACHE_CTRL_STATUS_DRAIN_DONE_MASK as u32;
                        }
                        if (req.arg1 & 0x2) != 0 {
                            lo |= platform::CACHE_CTRL_STATUS_INVAL_DONE_MASK as u32;
                        }
                        st = u64::from(lo) | (epoch << 32);
                        self.cache_ctrl[st_off..st_off + 8].copy_from_slice(&st.to_le_bytes());
                    }
                    self.time_ns += 20;
                    (ResponseHeader::ok(0, 0, 0), Vec::new(), false)
                }
                SimOpcode::StepNs => {
                    self.time_ns = self.time_ns.saturating_add(req.arg0);
                    (ResponseHeader::ok(self.time_ns, 0, 0), Vec::new(), false)
                }
                SimOpcode::GetTimeNs => {
                    (ResponseHeader::ok(self.time_ns, 0, 0), Vec::new(), false)
                }
                SimOpcode::IrqOpen | SimOpcode::IrqInfo => (
                    ResponseHeader::ok(
                        u64::from(self.irq_count),
                        u32::from(self.irq_available),
                        0,
                    ),
                    Vec::new(),
                    false,
                ),
                SimOpcode::IrqSetEnable => {
                    if !self.irq_available {
                        return (
                            ResponseHeader::error(SimStatus::IrqNotAvailable),
                            Vec::new(),
                            false,
                        );
                    }
                    self.irq_enabled = req.space != 0;
                    (ResponseHeader::ok(0, 0, 0), Vec::new(), false)
                }
                SimOpcode::IrqWait => {
                    if !self.irq_available {
                        return (
                            ResponseHeader::error(SimStatus::IrqNotAvailable),
                            Vec::new(),
                            false,
                        );
                    }
                    let last_seen = req.arg0 as u32;
                    if self.irq_count != last_seen {
                        self.irq_enabled = false;
                        (
                            ResponseHeader::ok(u64::from(self.irq_count), 0, 0),
                            Vec::new(),
                            false,
                        )
                    } else {
                        let step = req.arg1.min(100_000);
                        self.time_ns = self.time_ns.saturating_add(step);
                        (ResponseHeader::error(SimStatus::IrqTimeout), Vec::new(), false)
                    }
                }
                SimOpcode::SetIrqAvailable => {
                    self.irq_available = req.space != 0;
                    (ResponseHeader::ok(0, 0, 0), Vec::new(), false)
                }
                SimOpcode::Reset => {
                    self.reset_count += 1;
                    (ResponseHeader::ok(0, 0, 0), Vec::new(), false)
                }
                SimOpcode::LoadBram => {
                    let off = req.arg0 as usize;
                    if off + payload.len() > self.bram.len() {
                        return (ResponseHeader::error(SimStatus::OutOfBounds), Vec::new(), false);
                    }
                    self.bram[off..off + payload.len()].copy_from_slice(payload);
                    (ResponseHeader::ok(0, 0, 0), Vec::new(), false)
                }
                SimOpcode::UartTakeTx => {
                    let max = req.width_or_len as usize;
                    let take = if max == 0 || max >= self.uart_tx.len() {
                        std::mem::take(&mut self.uart_tx)
                    } else {
                        self.uart_tx.drain(..max).collect()
                    };
                    (
                        ResponseHeader::ok(0, 0, take.len() as u32),
                        take,
                        false,
                    )
                }
                SimOpcode::UartPushRx => {
                    self.uart_rx.extend_from_slice(payload);
                    (ResponseHeader::ok(0, 0, 0), Vec::new(), false)
                }
                SimOpcode::DbgReadReg => {
                    if req.space >= 32 {
                        return (ResponseHeader::error(SimStatus::OutOfBounds), Vec::new(), false);
                    }
                    (
                        ResponseHeader::ok(self.regs[req.space as usize], 0, 0),
                        Vec::new(),
                        false,
                    )
                }
                SimOpcode::LoadDdr => {
                    let off = req.arg0 as usize;
                    if off + payload.len() > self.ddr.len() {
                        return (ResponseHeader::error(SimStatus::OutOfBounds), Vec::new(), false);
                    }
                    self.ddr[off..off + payload.len()].copy_from_slice(payload);
                    (ResponseHeader::ok(payload.len() as u64, 0, 0), Vec::new(), false)
                }
                SimOpcode::ReadDdr => {
                    let off = req.arg0 as usize;
                    let len = req.width_or_len as usize;
                    if off + len > self.ddr.len() {
                        return (ResponseHeader::error(SimStatus::OutOfBounds), Vec::new(), false);
                    }
                    let slice = self.ddr[off..off + len].to_vec();
                    (
                        ResponseHeader::ok(len as u64, 0, len as u32),
                        slice,
                        false,
                    )
                }
                SimOpcode::SetDdrConfig => {
                    self.ddr_wait_cycles = req.arg0 as u32;
                    self.ddr_read_latency = req.arg1 as u32;
                    let packed = u64::from(self.ddr_wait_cycles)
                        | (u64::from(self.ddr_read_latency) << 32);
                    (ResponseHeader::ok(packed, 0, 0), Vec::new(), false)
                }
                SimOpcode::GetDdrStats => (ResponseHeader::ok((3u64 << 32) | 7u64, 0, 0), Vec::new(), false),
                SimOpcode::Shutdown => (ResponseHeader::ok(0, 0, 0), Vec::new(), true),
            }
        }
    }

    fn serve_connection(mut stream: UnixStream, state: &Arc<Mutex<MockSimState>>) -> bool {
        loop {
            let mut hbuf = [0u8; REQUEST_HEADER_LEN];
            if stream.read_exact(&mut hbuf).is_err() {
                return false;
            }
            let req = RequestHeader::decode(&hbuf);
            assert_eq!(req.magic, SIM_MAGIC);
            assert_eq!(req.version, SIM_PROTOCOL_VERSION);
            let mut payload = Vec::new();
            if matches!(
                SimOpcode::from_u16(req.opcode),
                Some(SimOpcode::LoadBram | SimOpcode::UartPushRx | SimOpcode::LoadDdr)
            ) && req.width_or_len > 0
            {
                payload.resize(req.width_or_len as usize, 0);
                stream.read_exact(&mut payload).unwrap();
            }
            let (resp, out, shutdown) = state.lock().unwrap().handle(req, &payload);
            stream.write_all(&resp.encode()).unwrap();
            if !out.is_empty() {
                stream.write_all(&out).unwrap();
            }
            stream.flush().unwrap();
            if shutdown {
                return true;
            }
        }
    }

    #[test]
    fn sim_backend_socket_roundtrip_covers_hal_irq_control_and_hw_boundaries() {
        let dir = TempDir::new("sim-mock-sock");
        let sock_path = dir.path().join("sim.sock");
        let listener = UnixListener::bind(&sock_path).unwrap();
        let state = Arc::new(Mutex::new(MockSimState::new()));
        let state_srv = Arc::clone(&state);

        let server = thread::spawn(move || {
            for incoming in listener.incoming() {
                let stream = incoming.unwrap();
                if serve_connection(stream, &state_srv) {
                    break;
                }
            }
        });

        let sim = Arc::new(SimBackend::connect(&sock_path).unwrap());
        let ctrl = sim.control();
        let hps = IngridHps::with_sim_backend(Arc::clone(&sim));
        assert_eq!(hps.backend_name(), "verilator-sim");

        // UIO discovery & planning (BRAM 32 KiB, MBOX, CACHE_CTRL, DDR 64 MiB).
        let devs = hps.uio_devices().unwrap();
        assert_eq!(devs.len(), 4);
        assert_eq!(devs[0].name, GHRD_BRAM_UIO_NAME);
        assert_eq!(devs[1].name, mailbox::DEVICE_NAME);
        assert_eq!(devs[2].name, cache_ctrl::DEVICE_NAME);
        assert_eq!(devs[3].name, ddr::DEVICE_NAME);
        let bram_plan = hps.plan_uio(GHRD_BRAM_UIO_NAME, 0).unwrap();
        assert_eq!(bram_plan.plan.physical_start, GHRD_BRAM_ADDR);
        assert_eq!(bram_plan.plan.mappable_length, GHRD_BRAM_SIZE);
        let mbox_plan = hps.plan_uio(mailbox::DEVICE_NAME, 0).unwrap();
        assert_eq!(mbox_plan.plan.physical_start, platform::MAILBOX_HPS_PHYS_BASE);
        assert_eq!(mbox_plan.plan.mappable_length, platform::MAILBOX_CORE_SPAN);
        let cache_plan = hps.plan_uio(cache_ctrl::DEVICE_NAME, 0).unwrap();
        assert_eq!(
            cache_plan.plan.physical_start,
            platform::CACHE_CTRL_HPS_PHYS_BASE
        );
        let ddr_plan = hps.plan_uio(ddr::DEVICE_NAME, 0).unwrap();
        assert_eq!(ddr_plan.plan.physical_start, platform::DDR_HPS_PHYS_BASE);
        assert_eq!(ddr_plan.plan.mappable_length, platform::DDR_SIZE);

        // Window & unknown device rejections match Linux semantics.
        assert!(matches!(
            hps.open_bram(&BramSelector {
                device: "missing".to_string(),
                map_index: 0,
            }),
            Err(HpsError::Uio(UioError::DeviceNotFound))
        ));
        assert!(matches!(
            hps.open_bram(&BramSelector {
                device: GHRD_BRAM_UIO_NAME.to_string(),
                map_index: 1,
            }),
            Err(HpsError::Uio(UioError::MapNotFound))
        ));
        assert!(matches!(
            hps.open_bram(&BramSelector {
                device: mailbox::DEVICE_NAME.to_string(),
                map_index: 0,
            }),
            Err(HpsError::Uio(UioError::GhrdBramRangeMismatch))
        ));
        assert!(matches!(
            hps.open_mailbox(GHRD_BRAM_UIO_NAME),
            Err(HpsError::Mailbox(MailboxError::MapWindowMismatch))
        ));
        assert!(matches!(
            hps.open_ddr(&DdrSelector {
                mode: DdrAccessMode::DevMem,
                ..Default::default()
            }),
            Err(HpsError::Backend(BackendError::HardwareRequired { .. }))
        ));

        // BRAM 8/16/32/64-bit read/write over IPC inside 32 KiB window.
        let sel = BramSelector::default();
        hps.bram_write(&sel, 0x4200, AccessWidth::W8, 0xAB).unwrap();
        hps.bram_write(&sel, 0x4202, AccessWidth::W16, 0xCDEF)
            .unwrap();
        hps.bram_write(&sel, 0x4204, AccessWidth::W32, 0x1122_3344)
            .unwrap();
        hps.bram_write(&sel, 0x4208, AccessWidth::W64, 0x0123_4567_89AB_CDEF)
            .unwrap();
        assert_eq!(
            hps.bram_read(&sel, 0x4208, AccessWidth::W64, 1).unwrap()[0].value,
            0x0123_4567_89AB_CDEF
        );

        // DDR 8/16/32/64-bit + bulk LoadDdr/ReadDdr + DDR timing config + CacheCtrl.
        let ddr_sel = DdrSelector::default();
        hps.ddr_write(&ddr_sel, 0x100, AccessWidth::W64, 0xFEED_FACE_CAFE_BABE)
            .unwrap();
        assert_eq!(
            hps.ddr_read(&ddr_sel, 0x100, AccessWidth::W64, 1).unwrap()[0].value,
            0xFEED_FACE_CAFE_BABE
        );
        let cfg_out = ctrl.set_ddr_config(3, 5).unwrap();
        assert_eq!(cfg_out.wait_cycles, 3);
        assert_eq!(cfg_out.read_latency, 5);
        let stats = ctrl.ddr_stats(false).unwrap();
        assert_eq!(stats.core_reads, 7);
        assert_eq!(stats.core_writes, 3);
        assert_eq!(stats.violation_count, 0);

        let cache_info = hps.cache_info(cache_ctrl::DEVICE_NAME).unwrap();
        assert!(cache_info.id_ok && cache_info.caps_ok && cache_info.caps.has_cache_storage);
        assert_eq!(cache_info.caps.size_kib, 16);
        assert_eq!(cache_info.caps.ways, 1);
        let drained = hps
            .cache_drain(cache_ctrl::DEVICE_NAME, false, 100)
            .unwrap();
        assert_eq!(drained.epoch_after, 1);
        assert!(drained.status.drain_done);
        let inv = hps
            .cache_invalidate(cache_ctrl::DEVICE_NAME, 100)
            .unwrap();
        assert_eq!(inv.epoch_after, 2);
        assert!(inv.status.inval_done);

        // Bringup release + mailbox status + IRQ info/timeout/UIO_IRQ_NONE.
        let st_before = hps.core_restart_status().unwrap();
        assert!(!st_before.released && st_before.restart_capable);
        let released = hps.core_release().unwrap();
        assert!(released.requested && released.released);
        let mbox_st = hps.mbox_status(mailbox::DEVICE_NAME).unwrap();
        assert!(mbox_st.core.ready);

        // ghrd-bram has no IRQ; ingrid-mbox does.
        let bram_irq_info = hps.uio_irq_info(GHRD_BRAM_UIO_NAME).unwrap();
        assert_eq!(bram_irq_info.irq_declared, Some(false));
        assert!(matches!(
            hps.uio_irq_enable(GHRD_BRAM_UIO_NAME),
            Err(HpsError::Uio(UioError::IrqNotAvailable))
        ));
        let mbox_irq_info = hps.uio_irq_info(mailbox::DEVICE_NAME).unwrap();
        assert_eq!(mbox_irq_info.irq_declared, Some(true));
        assert!(matches!(
            hps.uio_irq_wait(mailbox::DEVICE_NAME, Some(Duration::from_millis(10)), true),
            Err(HpsError::Uio(UioError::IrqTimeout))
        ));

        // Boot execute over mock IPC with WaitMode::Irq (stages DDR), then toggle UIO_IRQ_NONE.
        let mbox = hps.open_mailbox(mailbox::DEVICE_NAME).unwrap();
        let ddr = hps.open_ddr(&ddr_sel).unwrap();
        let irq = hps.open_uio_irq(mailbox::DEVICE_NAME).unwrap();
        let (boot_st, strategy) = crate::protocol::boot::execute_with_mode(
            &mbox,
            &ddr,
            &[0x13, 0x00, 0x00, 0x00],
            &crate::BootOptions {
                seq: 1,
                ..Default::default()
            },
            WaitMode::Irq,
            Some(&*irq),
        )
        .unwrap();
        assert_eq!(boot_st.result, CoreResult::Accepted);
        assert_eq!(strategy, WaitStrategyUsed::Irq);
        assert_eq!(ctrl.read_ddr(0, 4).unwrap(), &[0x13, 0x00, 0x00, 0x00]);

        ctrl.set_irq_available(false).unwrap();
        assert_eq!(
            hps.uio_irq_info(mailbox::DEVICE_NAME).unwrap().irq_declared,
            Some(false)
        );
        assert!(matches!(
            hps.uio_irq_enable(mailbox::DEVICE_NAME),
            Err(HpsError::Uio(UioError::IrqNotAvailable))
        ));
        ctrl.set_irq_available(true).unwrap();

        // SimControl operations (UART, LOAD_BRAM, LOAD_DDR, DBG_READ_REG, STEP_NS, RESET).
        ctrl.load_bram(0x4100, &[1, 2, 3, 4]).unwrap();
        assert_eq!(
            hps.bram_read(&sel, 0x4100, AccessWidth::W32, 1).unwrap()[0].value,
            0x0403_0201
        );
        ctrl.load_ddr(0x200, &[0xAA, 0xBB, 0xCC, 0xDD]).unwrap();
        assert_eq!(ctrl.read_ddr(0x200, 4).unwrap(), &[0xAA, 0xBB, 0xCC, 0xDD]);
        assert_eq!(ctrl.uart_take_tx(6).unwrap(), b"INGRID");
        assert_eq!(ctrl.uart_take_tx(0).unwrap(), b"\r\n");
        ctrl.uart_push_rx(b"hi").unwrap();
        assert_eq!(state.lock().unwrap().uart_rx, b"hi");
        assert_eq!(ctrl.dbg_read_reg(10).unwrap(), 0x4000);
        let t0 = ctrl.time_ns().unwrap();
        let t1 = ctrl.step_ns(500).unwrap();
        assert_eq!(t1, t0 + 500);
        ctrl.reset(true).unwrap();
        assert_eq!(state.lock().unwrap().reset_count, 1);

        // Hard DE10-Nano HPS/Linux operations MUST explicitly fail with HardwareRequired.
        assert!(matches!(
            hps.ghrd_status(),
            Err(HpsError::Backend(BackendError::HardwareRequired { .. }))
        ));
        assert!(matches!(
            hps.ghrd_sysid(),
            Err(HpsError::Backend(BackendError::HardwareRequired { .. }))
        ));
        assert!(matches!(
            hps.enable_bridge(),
            Err(HpsError::Backend(BackendError::HardwareRequired { .. }))
        ));
        assert!(matches!(
            hps.led_get(),
            Err(HpsError::Backend(BackendError::HardwareRequired { .. }))
        ));
        assert!(matches!(
            hps.led_set(1),
            Err(HpsError::Backend(BackendError::HardwareRequired { .. }))
        ));
        assert!(matches!(
            hps.fpga_managers(),
            Err(HpsError::Backend(BackendError::HardwareRequired { .. }))
        ));
        assert!(matches!(
            hps.overlay_endpoint_available(),
            Err(HpsError::Backend(BackendError::HardwareRequired { .. }))
        ));

        // Verify BoundaryConfig::resolve_sim_socket precedence.
        assert_eq!(
            BoundaryConfig::resolve_sim_socket(Some("/tmp/cli.sock")).as_deref(),
            Some("/tmp/cli.sock")
        );
        assert_eq!(BoundaryConfig::resolve_sim_socket(Some("   ")), None);

        // Clean shutdown stops the server thread.
        ctrl.shutdown().unwrap();
        server.join().unwrap();

        // Also check SimClockConfig scaling defaults.
        let cfg = SimClockConfig::default();
        assert_eq!(cfg.poll_step_ns, 10_000);
        assert_eq!(cfg.evidence_step_ns, 100_000);
        assert_eq!(cfg.timeout_scale_div, 50);
        let (a, _b) = UnixStream::pair().unwrap();
        let clock = crate::sim::SimWaitClock::new(SimClient::from_stream(a, "pair"), cfg);
        assert_eq!(clock.scale_timeout_ns(Duration::ZERO), 0);
        assert_eq!(clock.scale_timeout_ns(Duration::from_millis(2000)), 40_000_000);
        assert_eq!(clock.scale_timeout_ns(Duration::from_nanos(1)), 1);
    }
}

#[test]
fn smode_boot_flags_cmd_event_staging_and_m2s_event_queue_helpers() {
    use crate::error::IpcError;
    use crate::protocol::boot::BootMode;
    use crate::protocol::ipc::UsbTxDoneEvent;
    use crate::protocol::m2s::{
        fnv1a_64, validate_usb_tx_bounds, M2sEventQueue, FNV1A_64_OFFSET,
    };

    // FNV-1a 64-bit standard vectors.
    assert_eq!(fnv1a_64(b""), FNV1A_64_OFFSET);
    assert_eq!(fnv1a_64(b"foobar"), 0x8594_4171_f739_67e8);

    // BootMode REQ_META[31:8] flags encoding.
    assert_eq!(BootMode::Machine.flags(), 0);
    assert_eq!(BootMode::Supervisor.flags(), platform::BOOT_FLAG_SMODE as u32);

    // Mailbox staging with 24-bit flags and CMD_EVENT wire format.
    let mut mbox_words = vec![0u32; (platform::MAILBOX_CORE_SPAN / 4) as usize];
    let mbox_mmio = mmio_from_buffer(&mut mbox_words);
    mbox_mmio
        .write64(platform::MBOX_ID as usize, platform::MBOX_ID_VALUE)
        .unwrap();
    mbox_mmio
        .write64(platform::MBOX_CAPS as usize, platform::MBOX_CAPS_VALUE)
        .unwrap();
    let mbox = Mailbox::from_mmio(mbox_mmio.clone());

    mbox.write_staging_with_flags(
        platform::PAYLOAD_BASE,
        platform::PAYLOAD_BASE,
        0x4000,
        platform::MBOX_CMD_BOOT,
        BootMode::Supervisor.flags(),
        7,
    )
    .unwrap();
    let staged = mbox.read_staging().unwrap();
    assert_eq!(staged.cmd, platform::MBOX_CMD_BOOT);
    assert_eq!(staged.flags, platform::BOOT_FLAG_SMODE as u32);
    assert_eq!(staged.seq, 7);
    assert!(matches!(
        mbox.write_staging_with_flags(0, 0, 0, platform::MBOX_CMD_EVENT, 0x0100_0000, 1),
        Err(MailboxError::FlagsOutOfRange)
    ));

    // try_send_event respects IRQ_STATUS.PENDING == 1 without modifying staging.
    mbox_mmio
        .write64(
            platform::MBOX_IRQ_STATUS as usize,
            1u64 << platform::MBOX_IRQ_PENDING_BIT,
        )
        .unwrap();
    assert!(!mbox
        .try_send_event(u32::from(platform::M2S_EVENT_USB_TX_DATA), 16, 32, 0x99, 8)
        .unwrap());
    assert_eq!(mbox.read_staging().unwrap().seq, 7);

    // When PENDING == 0, try_send_event encodes IMG_BASE=arg0, IMG_LEN=arg1, ENTRY_PC=arg2.
    mbox_mmio
        .write64(platform::MBOX_IRQ_STATUS as usize, 0)
        .unwrap();
    assert!(mbox
        .try_send_event(u32::from(platform::M2S_EVENT_USB_TX_DATA), 16, 32, 0x99, 8)
        .unwrap());
    let ev_staged = mbox.read_staging().unwrap();
    assert_eq!(ev_staged.cmd, platform::MBOX_CMD_EVENT);
    assert_eq!(ev_staged.flags, u32::from(platform::M2S_EVENT_USB_TX_DATA));
    assert_eq!(ev_staged.seq, 8);
    assert_eq!(ev_staged.img_base, 16);
    assert_eq!(ev_staged.img_len, 32);
    assert_eq!(ev_staged.entry_pc, 0x99);

    // M2sEventQueue header/slot decoding and USB_TX_BUF bounds + readback verification.
    let mut bram_words = vec![0u32; (platform::BRAM_SIZE / 4) as usize];
    let bram_mmio = mmio_from_buffer(&mut bram_words);
    let m2s_base = platform::M2S_EVENTS_BASE as usize;
    bram_mmio
        .write64(m2s_base + platform::M2S_HDR_MAGIC as usize, platform::M2S_EVENTS_MAGIC)
        .unwrap();
    bram_mmio
        .write64(m2s_base + platform::M2S_HDR_VERSION as usize, platform::M2S_EVENTS_VERSION)
        .unwrap();
    bram_mmio
        .write64(
            m2s_base + platform::M2S_HDR_SLOT_COUNT as usize,
            platform::M2S_EVENTS_SLOT_COUNT,
        )
        .unwrap();
    bram_mmio
        .write64(
            m2s_base + platform::M2S_HDR_SLOT_SIZE as usize,
            platform::M2S_EVENTS_SLOT_SIZE,
        )
        .unwrap();
    bram_mmio
        .write64(m2s_base + platform::M2S_HDR_PROD_COUNT as usize, 5)
        .unwrap();
    bram_mmio
        .write64(m2s_base + platform::M2S_HDR_CONS_COUNT as usize, 3)
        .unwrap();
    bram_mmio
        .write64(m2s_base + platform::M2S_HDR_MALFORMED_COUNT as usize, 2)
        .unwrap();

    let queue = M2sEventQueue::new(bram_mmio.clone());
    let hdr = queue.validate_header().unwrap();
    assert!(hdr.is_initialized());
    assert_eq!(hdr.pending_slots(), 2);
    assert_eq!(hdr.malformed_count, 2);

    assert!(validate_usb_tx_bounds(0, 1));
    assert!(validate_usb_tx_bounds(0, platform::M2S_USB_TX_BUF_SIZE));
    assert!(!validate_usb_tx_bounds(0, 0));
    assert!(!validate_usb_tx_bounds(1, platform::M2S_USB_TX_BUF_SIZE));
    assert!(!validate_usb_tx_bounds(u64::MAX - 4, 8));

    let msg = b"ingrid-smode-usb-tx-unit-test";
    let sum = queue.write_usb_tx_buf(128, msg).unwrap();
    assert_eq!(sum, fnv1a_64(msg));
    assert_eq!(queue.read_usb_tx_buf(128, msg.len()).unwrap(), msg);
    assert!(matches!(
        queue.write_usb_tx_buf(platform::M2S_USB_TX_BUF_SIZE, b"x"),
        Err(IpcError::InvalidUsbTxRange { .. })
    ));

    // Decode slot 0 and OP_EVT_USB_TX_DONE wire payload.
    let slot0 = m2s_base + platform::M2S_EVENTS_SLOTS_OFFSET as usize;
    bram_mmio.write32(slot0, platform::M2S_OWNER_READY).unwrap();
    bram_mmio
        .write32(slot0 + 4, u32::from(platform::M2S_EVENT_USB_TX_DATA))
        .unwrap();
    bram_mmio.write32(slot0 + 8, 42).unwrap();
    bram_mmio.write32(slot0 + 12, 9).unwrap();
    bram_mmio.write64(slot0 + 16, 128).unwrap();
    bram_mmio.write64(slot0 + 24, msg.len() as u64).unwrap();
    bram_mmio.write64(slot0 + 32, 0xABCD).unwrap();
    let decoded_slot = queue.read_slot(0).unwrap();
    assert!(decoded_slot.is_ready());
    assert_eq!(decoded_slot.event_name(), "USB_TX_DATA");
    assert_eq!(decoded_slot.event_seq, 42);
    assert_eq!(decoded_slot.mbox_seq, 9);
    assert_eq!(decoded_slot.arg0, 128);
    assert_eq!(decoded_slot.arg1, msg.len() as u64);
    assert_eq!(decoded_slot.arg2, 0xABCD);

    let mut wire = Vec::new();
    wire.extend_from_slice(&42u32.to_le_bytes());
    wire.extend_from_slice(&9u32.to_le_bytes());
    wire.extend_from_slice(&0xABCDu64.to_le_bytes());
    wire.extend_from_slice(&(msg.len() as u64).to_le_bytes());
    wire.extend_from_slice(&sum.to_le_bytes());
    assert_eq!(
        UsbTxDoneEvent::decode(&wire),
        Some(UsbTxDoneEvent {
            event_seq: 42,
            mbox_seq: 9,
            transfer_cookie: 0xABCD,
            len: msg.len() as u64,
            checksum: sum,
        })
    );
    assert_eq!(UsbTxDoneEvent::decode(&wire[..31]), None);
}

// ---------------------------------------------------------------------------
// Unified HPS-Controlled Core Reset & DDR Reboot fake-register unit tests
// ---------------------------------------------------------------------------

mod core_reboot_unit {
    use std::sync::{Arc, Mutex};
    use std::time::Duration;

    use crate::backend::{HardwareBackend, WaitClock};
    use crate::error::{
        AccessError, BackendError, BootError, GhrdError, HpsError, UioError, WaitError,
    };
    use crate::ghrd::{
        BridgeEnableOutcome, BringupBus, DrainStage, LedReadback,
    };
    use crate::hps::{
        BramSelector, CoreRebootOptions, FpgaManagerInfo, GhrdStatusOutcome, IngridHps,
        RebootPayloadSource, SysIdOutcome,
    };
    use crate::irq::{IrqWaiter, UioIrqControlResult, UioIrqInfo, UioIrqWaitResult};
    use crate::mapping::UioDevice;
    use crate::mmio::{Mmio, MmioBackend};
    use crate::platform;
    use crate::protocol::boot::BootMode;
    use crate::protocol::bram::Bram;
    use crate::protocol::cache_ctrl::CacheCtrl;
    use crate::protocol::ddr::{Ddr, DdrSelector, DdrTransport};
    use crate::protocol::mailbox::{
        CoreResult, Mailbox, WaitMode, WaitStrategyUsed, HANDOFF_STATE_ACCEPTED,
    };

    #[derive(Debug, Clone, PartialEq, Eq)]
    enum RebootStep {
        RestartHold,
        DdrWrite(usize, usize),
        CoreRelease,
        Doorbell(u64, u32, u64),
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    enum RebootFault {
        None,
        HwTimeoutAt(DrainStage),
        StayBusyAt(DrainStage),
        NeverReady,
        RejectBoot(u64),
    }

    #[derive(Debug)]
    struct MockRebootState {
        now_ns: u64,
        epoch: u32,
        timeout_cycles: u32,
        released: bool,
        core_held: bool,
        restart_busy: bool,
        restart_done: bool,
        err_timeout: bool,
        stall_active: bool,
        fault_stage: DrainStage,
        live_stage: DrainStage,
        fault: RebootFault,
        ddr: Vec<u8>,
        bram: Vec<u8>,
        mbox: Vec<u8>,
        doorbell_count: u64,
        core_ready: bool,
        core_result: u64,
        core_reason: u64,
        core_seq: u64,
        ddr_write_count: usize,
        steps: Vec<RebootStep>,
    }

    impl MockRebootState {
        fn new(ddr_len: usize) -> Self {
            let mut mbox = vec![0u8; platform::MAILBOX_CORE_SPAN as usize];
            mbox[0..8].copy_from_slice(&platform::MBOX_ID_VALUE.to_le_bytes());
            mbox[8..16].copy_from_slice(&platform::MBOX_CAPS_VALUE.to_le_bytes());
            Self {
                now_ns: 0,
                epoch: 0,
                timeout_cycles: platform::BRINGUP_DEFAULT_TIMEOUT_CYCLES,
                released: true,
                core_held: false,
                restart_busy: false,
                restart_done: false,
                err_timeout: false,
                stall_active: false,
                fault_stage: DrainStage::Idle,
                live_stage: DrainStage::Idle,
                fault: RebootFault::None,
                ddr: vec![0u8; ddr_len],
                bram: vec![0u8; platform::BRAM_SIZE as usize],
                mbox,
                doorbell_count: 5,
                core_ready: true,
                core_result: platform::MBOX_RESULT_ACCEPTED,
                core_reason: 0,
                core_seq: 5,
                ddr_write_count: 0,
                steps: Vec::new(),
            }
        }

        fn core_status_word(&self) -> u64 {
            let mut v = 0u64;
            if self.core_ready {
                v |= 1u64 << platform::MBOX_CORE_STATUS_READY_BIT;
            }
            v |= (self.core_result & platform::MBOX_CORE_STATUS_RESULT_MASK)
                << platform::MBOX_CORE_STATUS_RESULT_SHIFT;
            v |= (self.core_reason & platform::MBOX_CORE_STATUS_REASON_MASK)
                << platform::MBOX_CORE_STATUS_REASON_SHIFT;
            v |= self.core_seq << platform::MBOX_CORE_STATUS_SEQ_SHIFT;
            v
        }

        fn write_bram_u64(&mut self, offset: u64, val: u64) {
            let o = offset as usize;
            self.bram[o..o + 8].copy_from_slice(&val.to_le_bytes());
        }

        fn read_mbox_u64(&self, offset: u64) -> u64 {
            let o = offset as usize;
            u64::from_le_bytes(self.mbox[o..o + 8].try_into().unwrap())
        }
    }

    #[derive(Debug, Clone)]
    struct MockClock(Arc<Mutex<MockRebootState>>);
    impl WaitClock for MockClock {
        fn now_ns(&self) -> u64 {
            self.0.lock().unwrap().now_ns
        }
        fn scale_timeout_ns(&self, timeout: Duration) -> u64 {
            timeout.as_nanos().min(u64::MAX as u128) as u64
        }
        fn sleep_poll(&self, interval: Duration) {
            let mut st = self.0.lock().unwrap();
            st.now_ns = st
                .now_ns
                .saturating_add(interval.as_nanos().min(u64::MAX as u128) as u64);
        }
        fn sleep_evidence(&self, interval: Duration) {
            let mut st = self.0.lock().unwrap();
            st.now_ns = st
                .now_ns
                .saturating_add(interval.as_nanos().min(u64::MAX as u128) as u64);
            // Simulate advancing payload counter between evidence reads.
            let c_off = (platform::RESULT_BASE + platform::RESULT_COUNTER_OFFSET) as usize;
            let cur = u64::from_le_bytes(st.bram[c_off..c_off + 8].try_into().unwrap());
            st.bram[c_off..c_off + 8].copy_from_slice(&(cur + 1).to_le_bytes());
        }
    }

    #[derive(Debug)]
    struct MockBringup(Arc<Mutex<MockRebootState>>);
    impl BringupBus for MockBringup {
        fn read_reg(&self, offset: u64) -> Result<u32, GhrdError> {
            let st = self.0.lock().unwrap();
            Ok(match offset {
                platform::BRINGUP_CONTROL => u32::from(st.released),
                platform::BRINGUP_STATUS => {
                    let mut v = platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK;
                    if st.released {
                        v |= platform::BRINGUP_STATUS_CORE_RELEASED_MASK;
                    }
                    if st.restart_busy {
                        v |= platform::BRINGUP_STATUS_RESTART_BUSY_MASK;
                    }
                    if st.restart_done {
                        v |= platform::BRINGUP_STATUS_RESTART_DONE_MASK;
                    }
                    if st.err_timeout {
                        v |= platform::BRINGUP_STATUS_RESTART_ERR_TIMEOUT_MASK;
                    }
                    if st.stall_active {
                        v |= platform::BRINGUP_STATUS_RESTART_STALL_ACTIVE_MASK;
                    }
                    if st.core_held {
                        v |= platform::BRINGUP_STATUS_CORE_HELD_MASK;
                    }
                    v |= u32::from(st.live_stage.code()) << platform::BRINGUP_STATUS_DRAIN_STAGE_SHIFT;
                    v
                }
                platform::BRINGUP_RESTART_STATUS => {
                    let mut v = 0u32;
                    if st.restart_busy {
                        v |= platform::BRINGUP_RESTART_STATUS_BUSY_MASK;
                    }
                    if st.restart_done {
                        v |= platform::BRINGUP_RESTART_STATUS_DONE_MASK;
                    }
                    if st.err_timeout {
                        v |= platform::BRINGUP_RESTART_STATUS_ERR_TIMEOUT_MASK;
                    }
                    if st.stall_active {
                        v |= platform::BRINGUP_RESTART_STATUS_STALL_ACTIVE_MASK;
                    }
                    if st.core_held {
                        v |= platform::BRINGUP_RESTART_STATUS_CORE_HELD_MASK;
                    }
                    v |= u32::from(st.fault_stage.code())
                        << platform::BRINGUP_RESTART_STATUS_FAULT_STAGE_SHIFT;
                    v |= u32::from(st.live_stage.code())
                        << platform::BRINGUP_RESTART_STATUS_LIVE_STAGE_SHIFT;
                    v
                }
                platform::BRINGUP_RESTART_TIMEOUT => st.timeout_cycles,
                platform::BRINGUP_RESTART_EPOCH => st.epoch,
                _ => 0,
            })
        }

        fn write_reg(&self, offset: u64, value: u32) -> Result<(), GhrdError> {
            let mut st = self.0.lock().unwrap();
            match offset {
                platform::BRINGUP_RESTART_TIMEOUT => st.timeout_cycles = value,
                platform::BRINGUP_RESTART_CTRL
                    if (value & platform::BRINGUP_RESTART_CTRL_RESTART_REQ_MASK) != 0 =>
                {
                    let auto_resume =
                        (value & platform::BRINGUP_RESTART_CTRL_AUTO_RESUME_MASK) != 0;
                    assert!(!auto_resume, "core_reboot must warm-reset into --hold");
                    st.steps.push(RebootStep::RestartHold);
                    match st.fault {
                        RebootFault::HwTimeoutAt(stage) => {
                            st.err_timeout = true;
                            st.stall_active = false;
                            st.core_held = true;
                            st.fault_stage = stage;
                            st.live_stage = stage;
                            st.restart_busy = false;
                            st.restart_done = false;
                        }
                        RebootFault::StayBusyAt(stage) => {
                            st.restart_busy = true;
                            st.stall_active = true;
                            st.live_stage = stage;
                            st.restart_done = false;
                        }
                        _ => {
                            // Soft-reset mailbox & park core in reset; preserve DDR.
                            st.epoch += 1;
                            st.released = false;
                            st.core_held = true;
                            st.restart_busy = false;
                            st.restart_done = true;
                            st.doorbell_count = 0;
                            st.core_ready = false;
                            st.core_result = platform::MBOX_RESULT_NONE;
                            st.core_reason = 0;
                            st.core_seq = 0;
                        }
                    }
                }
                platform::BRINGUP_CONTROL
                    if (value & platform::BRINGUP_CONTROL_CORE_RELEASE_MASK) != 0 =>
                {
                    st.steps.push(RebootStep::CoreRelease);
                    st.released = true;
                    st.core_held = false;
                    // Bootloader clears BRAM HANDOFF/RESULT/M2S/IPC magic and publishes CORE_READY.
                    st.write_bram_u64(platform::HANDOFF_BASE, 0);
                    st.write_bram_u64(platform::RESULT_BASE, 0);
                    st.write_bram_u64(platform::M2S_EVENTS_BASE, 0);
                    st.write_bram_u64(platform::IPC_BASE, 0);
                    if st.fault != RebootFault::NeverReady {
                        st.core_ready = true;
                    }
                }
                _ => {}
            }
            Ok(())
        }
    }

    #[derive(Debug)]
    struct MockDdrMmio(Arc<Mutex<MockRebootState>>);
    impl MmioBackend for MockDdrMmio {
        fn len(&self) -> usize {
            self.0.lock().unwrap().ddr.len()
        }
        fn read8(&self, offset: usize) -> Result<u8, AccessError> {
            Ok(self.0.lock().unwrap().ddr[offset])
        }
        fn read16(&self, offset: usize) -> Result<u16, AccessError> {
            let st = self.0.lock().unwrap();
            Ok(u16::from_le_bytes(st.ddr[offset..offset + 2].try_into().unwrap()))
        }
        fn read32(&self, offset: usize) -> Result<u32, AccessError> {
            let st = self.0.lock().unwrap();
            Ok(u32::from_le_bytes(st.ddr[offset..offset + 4].try_into().unwrap()))
        }
        fn write8(&self, offset: usize, value: u8) -> Result<(), AccessError> {
            let mut st = self.0.lock().unwrap();
            st.ddr[offset] = value;
            st.ddr_write_count += 1;
            Ok(())
        }
        fn write16(&self, offset: usize, value: u16) -> Result<(), AccessError> {
            let mut st = self.0.lock().unwrap();
            st.ddr[offset..offset + 2].copy_from_slice(&value.to_le_bytes());
            st.ddr_write_count += 1;
            Ok(())
        }
        fn write32(&self, offset: usize, value: u32) -> Result<(), AccessError> {
            let mut st = self.0.lock().unwrap();
            st.ddr[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
            st.ddr_write_count += 1;
            Ok(())
        }
        fn write_bytes(&self, offset: usize, bytes: &[u8]) -> Result<(), AccessError> {
            let mut st = self.0.lock().unwrap();
            st.ddr[offset..offset + bytes.len()].copy_from_slice(bytes);
            st.ddr_write_count += bytes.len();
            st.steps.push(RebootStep::DdrWrite(offset, bytes.len()));
            Ok(())
        }
        fn read_bytes(&self, offset: usize, buf: &mut [u8]) -> Result<(), AccessError> {
            let st = self.0.lock().unwrap();
            buf.copy_from_slice(&st.ddr[offset..offset + buf.len()]);
            Ok(())
        }
    }

    #[derive(Debug)]
    struct MockBramMmio(Arc<Mutex<MockRebootState>>);
    impl MmioBackend for MockBramMmio {
        fn len(&self) -> usize {
            platform::BRAM_SIZE as usize
        }
        fn read8(&self, offset: usize) -> Result<u8, AccessError> {
            Ok(self.0.lock().unwrap().bram[offset])
        }
        fn read16(&self, offset: usize) -> Result<u16, AccessError> {
            let st = self.0.lock().unwrap();
            Ok(u16::from_le_bytes(st.bram[offset..offset + 2].try_into().unwrap()))
        }
        fn read32(&self, offset: usize) -> Result<u32, AccessError> {
            let st = self.0.lock().unwrap();
            Ok(u32::from_le_bytes(st.bram[offset..offset + 4].try_into().unwrap()))
        }
        fn write8(&self, offset: usize, value: u8) -> Result<(), AccessError> {
            self.0.lock().unwrap().bram[offset] = value;
            Ok(())
        }
        fn write16(&self, offset: usize, value: u16) -> Result<(), AccessError> {
            self.0.lock().unwrap().bram[offset..offset + 2].copy_from_slice(&value.to_le_bytes());
            Ok(())
        }
        fn write32(&self, offset: usize, value: u32) -> Result<(), AccessError> {
            self.0.lock().unwrap().bram[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
            Ok(())
        }
    }

    #[derive(Debug)]
    struct MockMboxMmio(Arc<Mutex<MockRebootState>>);
    impl MmioBackend for MockMboxMmio {
        fn len(&self) -> usize {
            platform::MAILBOX_CORE_SPAN as usize
        }
        fn read8(&self, offset: usize) -> Result<u8, AccessError> {
            Ok(self.0.lock().unwrap().mbox[offset])
        }
        fn read16(&self, offset: usize) -> Result<u16, AccessError> {
            let st = self.0.lock().unwrap();
            Ok(u16::from_le_bytes(st.mbox[offset..offset + 2].try_into().unwrap()))
        }
        fn read32(&self, offset: usize) -> Result<u32, AccessError> {
            let st = self.0.lock().unwrap();
            let reg = offset & !7;
            let hi = (offset & 4) != 0;
            let val64 = if reg == platform::MBOX_CORE_STATUS as usize {
                st.core_status_word()
            } else if reg == platform::MBOX_DOORBELL_COUNT as usize {
                st.doorbell_count
            } else if reg == platform::MBOX_IRQ_STATUS as usize {
                0
            } else {
                u64::from_le_bytes(st.mbox[reg..reg + 8].try_into().unwrap())
            };
            Ok(if hi { (val64 >> 32) as u32 } else { val64 as u32 })
        }
        fn write8(&self, offset: usize, value: u8) -> Result<(), AccessError> {
            self.0.lock().unwrap().mbox[offset] = value;
            Ok(())
        }
        fn write16(&self, offset: usize, value: u16) -> Result<(), AccessError> {
            self.0.lock().unwrap().mbox[offset..offset + 2].copy_from_slice(&value.to_le_bytes());
            Ok(())
        }
        fn write32(&self, offset: usize, value: u32) -> Result<(), AccessError> {
            let mut st = self.0.lock().unwrap();
            st.mbox[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
            if offset == platform::MBOX_DOORBELL as usize && value == 1 {
                st.doorbell_count += 1;
                let entry_pc = st.read_mbox_u64(platform::MBOX_ENTRY_PC);
                let img_base = st.read_mbox_u64(platform::MBOX_IMG_BASE);
                let img_len = st.read_mbox_u64(platform::MBOX_IMG_LEN);
                let req_meta = st.read_mbox_u64(platform::MBOX_REQ_META);
                let cmd = req_meta & platform::MBOX_REQ_META_CMD_MASK;
                let flags = ((req_meta >> platform::MBOX_REQ_META_FLAGS_SHIFT)
                    & platform::MBOX_REQ_META_FLAGS_MASK) as u32;
                let seq = req_meta >> platform::MBOX_REQ_META_SEQ_SHIFT;
                st.steps.push(RebootStep::Doorbell(cmd, flags, seq));
                st.core_seq = seq;
                match st.fault {
                    RebootFault::RejectBoot(reason) => {
                        st.core_result = platform::MBOX_RESULT_REJECTED;
                        st.core_reason = reason;
                    }
                    _ => {
                        st.core_result = platform::MBOX_RESULT_ACCEPTED;
                        st.core_reason = platform::BOOT_REASON_NONE;
                        st.write_bram_u64(platform::HANDOFF_BASE + platform::HANDOFF_MAGIC_OFFSET, platform::HANDOFF_MAGIC);
                        st.write_bram_u64(platform::HANDOFF_BASE + platform::HANDOFF_SEQ_OFFSET, seq);
                        st.write_bram_u64(platform::HANDOFF_BASE + platform::HANDOFF_STATE_OFFSET, HANDOFF_STATE_ACCEPTED);
                        st.write_bram_u64(platform::HANDOFF_BASE + platform::HANDOFF_REASON_OFFSET, 0);
                        st.write_bram_u64(platform::HANDOFF_BASE + platform::HANDOFF_ENTRY_PC_OFFSET, entry_pc);
                        st.write_bram_u64(platform::HANDOFF_BASE + platform::HANDOFF_IMG_BASE_OFFSET, img_base);
                        st.write_bram_u64(platform::HANDOFF_BASE + platform::HANDOFF_IMG_LEN_OFFSET, img_len);
                        st.write_bram_u64(platform::HANDOFF_BASE + platform::HANDOFF_MAILBOX_BASE_OFFSET, platform::MAILBOX_BASE);
                        st.write_bram_u64(platform::RESULT_BASE + platform::RESULT_MAGIC_OFFSET, platform::RESULT_MAGIC);
                        st.write_bram_u64(platform::RESULT_BASE + platform::RESULT_COUNTER_OFFSET, 1);
                    }
                }
            }
            Ok(())
        }
    }

    #[derive(Debug)]
    struct MockBackend(Arc<Mutex<MockRebootState>>);
    impl HardwareBackend for MockBackend {
        fn name(&self) -> &'static str {
            "mock-reboot"
        }
        fn clock(&self) -> Arc<dyn WaitClock> {
            Arc::new(MockClock(Arc::clone(&self.0)))
        }
        fn page_size(&self) -> u64 {
            4096
        }
        fn uio_dev_path(&self, index: usize) -> Result<String, HpsError> {
            Ok(format!("mock://uio{index}"))
        }
        fn uio_devices(&self) -> Result<Vec<UioDevice>, HpsError> {
            Ok(Vec::new())
        }
        fn open_irq(&self, _device: &str) -> Result<Box<dyn IrqWaiter>, HpsError> {
            Err(HpsError::Uio(UioError::IrqNotAvailable))
        }
        fn uio_irq_info(&self, _device: &str) -> Result<UioIrqInfo, HpsError> {
            Err(HpsError::Uio(UioError::DeviceNotFound))
        }
        fn uio_irq_enable(&self, _device: &str) -> Result<UioIrqControlResult, HpsError> {
            Err(HpsError::Uio(UioError::IrqNotAvailable))
        }
        fn uio_irq_disable(&self, _device: &str) -> Result<UioIrqControlResult, HpsError> {
            Err(HpsError::Uio(UioError::IrqNotAvailable))
        }
        fn uio_irq_wait(
            &self,
            _device: &str,
            _timeout: Option<Duration>,
            _rearm: bool,
        ) -> Result<UioIrqWaitResult, HpsError> {
            Err(HpsError::Uio(UioError::IrqNotAvailable))
        }
        fn open_bram(&self, _selector: &BramSelector) -> Result<Bram, HpsError> {
            Ok(Bram::from_mmio_with_clock(
                Mmio::from_backend(Arc::new(MockBramMmio(Arc::clone(&self.0)))),
                self.clock(),
            ))
        }
        fn open_ddr(&self, _selector: &DdrSelector) -> Result<Ddr, HpsError> {
            Ok(Ddr::from_backend_parts(
                Mmio::from_backend(Arc::new(MockDdrMmio(Arc::clone(&self.0)))),
                None,
                DdrTransport::Sim {
                    device_name: "ingrid-ddr".to_string(),
                    index: 3,
                },
            ))
        }
        fn open_cache_ctrl(&self, _device: &str) -> Result<CacheCtrl, HpsError> {
            Err(HpsError::Uio(UioError::DeviceNotFound))
        }
        fn open_mailbox(&self, _device: &str) -> Result<Mailbox, HpsError> {
            Ok(Mailbox::from_mmio_with_clock(
                Mmio::from_backend(Arc::new(MockMboxMmio(Arc::clone(&self.0)))),
                self.clock(),
            ))
        }
        fn bringup_bus(&self) -> Result<Box<dyn BringupBus>, HpsError> {
            Ok(Box::new(MockBringup(Arc::clone(&self.0))))
        }
        fn ghrd_status(&self) -> Result<GhrdStatusOutcome, HpsError> {
            Err(HpsError::Backend(BackendError::HardwareRequired {
                operation: "ghrd",
                reason: "mock".to_string(),
            }))
        }
        fn ghrd_sysid(&self) -> Result<SysIdOutcome, HpsError> {
            Err(HpsError::Backend(BackendError::HardwareRequired {
                operation: "ghrd",
                reason: "mock".to_string(),
            }))
        }
        fn enable_bridge(&self) -> Result<BridgeEnableOutcome, HpsError> {
            Err(HpsError::Backend(BackendError::HardwareRequired {
                operation: "ghrd",
                reason: "mock".to_string(),
            }))
        }
        fn led_get(&self) -> Result<u8, HpsError> {
            Err(HpsError::Backend(BackendError::HardwareRequired {
                operation: "ghrd",
                reason: "mock".to_string(),
            }))
        }
        fn led_set(&self, _value: u8) -> Result<LedReadback, HpsError> {
            Err(HpsError::Backend(BackendError::HardwareRequired {
                operation: "ghrd",
                reason: "mock".to_string(),
            }))
        }
        fn fpga_managers(&self) -> Result<Vec<FpgaManagerInfo>, HpsError> {
            Ok(Vec::new())
        }
        fn overlay_endpoint_available(&self) -> Result<bool, HpsError> {
            Ok(false)
        }
    }

    #[test]
    fn core_reboot_sequences_hold_stage_release_ready_boot_and_is_idempotent() {
        let state = Arc::new(Mutex::new(MockRebootState::new(64 * 1024)));
        // Place a DDR preservation canary outside the staged payload window.
        state.lock().unwrap().ddr[0x8000..0x8008]
            .copy_from_slice(&0xDEAD_BEEF_CAFE_BABEu64.to_le_bytes());
        // Place stale IPC magic in BRAM to prove core_release clears it.
        state
            .lock()
            .unwrap()
            .write_bram_u64(platform::IPC_BASE, 0x494E_4752_4950_4331);

        let hps = IngridHps::with_backend(
            crate::BoundaryConfig::default(),
            Arc::new(MockBackend(Arc::clone(&state))),
        );

        let image = vec![0x13u8, 0x00, 0x00, 0x00, 0x6F, 0x00, 0x00, 0x00];
        let report1 = hps
            .core_reboot(&CoreRebootOptions {
                payload: RebootPayloadSource::StageBytes(image.clone()),
                base: platform::PAYLOAD_BASE,
                entry: platform::PAYLOAD_BASE,
                mode: BootMode::Supervisor,
                wait_mode: WaitMode::Auto,
                ..Default::default()
            })
            .unwrap();

        assert!(report1.staged_to_ddr);
        assert!(report1.ddr_preserved_outside_image);
        assert_eq!(report1.restart.epoch_before, 0);
        assert_eq!(report1.restart.epoch_after, 1);
        assert_eq!(report1.mode, BootMode::Supervisor);
        assert!(report1.ready_status.ready);
        assert_eq!(report1.ready_wait_strategy, WaitStrategyUsed::PolledFallback);
        assert_eq!(report1.boot.status.result, CoreResult::Accepted);
        assert_eq!(report1.boot.seq, 1);
        assert!(report1.boot.evidence.unwrap().advancing);

        // Verify exact chronological register sequencing: HOLD -> DDR write -> RELEASE -> DOORBELL.
        assert_eq!(
            state.lock().unwrap().steps,
            vec![
                RebootStep::RestartHold,
                RebootStep::DdrWrite(0, image.len()),
                RebootStep::CoreRelease,
                RebootStep::Doorbell(platform::MBOX_CMD_BOOT, platform::BOOT_FLAG_SMODE as u32, 1),
            ]
        );
        // Canary outside staged image is 100% preserved.
        assert_eq!(
            u64::from_le_bytes(state.lock().unwrap().ddr[0x8000..0x8008].try_into().unwrap()),
            0xDEAD_BEEF_CAFE_BABE
        );

        // 2nd idempotent reboot with --no-stage (ReuseDdr): ZERO DDR writes!
        let writes_before = state.lock().unwrap().ddr_write_count;
        state.lock().unwrap().steps.clear();
        let report2 = hps
            .core_reboot(&CoreRebootOptions {
                payload: RebootPayloadSource::ReuseDdr {
                    img_len: image.len() as u64,
                },
                base: platform::PAYLOAD_BASE,
                entry: platform::PAYLOAD_BASE + 4,
                mode: BootMode::Machine,
                wait_mode: WaitMode::Poll,
                ..Default::default()
            })
            .unwrap();
        assert!(!report2.staged_to_ddr);
        assert_eq!(state.lock().unwrap().ddr_write_count, writes_before);
        assert_eq!(report2.restart.epoch_before, 1);
        assert_eq!(report2.restart.epoch_after, 2);
        assert_eq!(report2.ready_wait_strategy, WaitStrategyUsed::Poll);
        assert_eq!(report2.boot.status.result, CoreResult::Accepted);
        assert_eq!(
            state.lock().unwrap().steps,
            vec![
                RebootStep::RestartHold,
                RebootStep::CoreRelease,
                RebootStep::Doorbell(platform::MBOX_CMD_BOOT, 0, 1),
            ]
        );
    }

    #[test]
    fn core_reboot_rejects_invalid_boot_range_before_touching_reset_or_ddr() {
        let state = Arc::new(Mutex::new(MockRebootState::new(64 * 1024)));
        let hps = IngridHps::with_backend(
            crate::BoundaryConfig::default(),
            Arc::new(MockBackend(Arc::clone(&state))),
        );

        let bad_cases: &[(u64, u64, u64)] = &[
            (platform::PAYLOAD_BASE, platform::PAYLOAD_BASE, 0),                    // empty
            (0x0000_4000, 0x0000_4000, 64),                                         // BRAM base
            (0xFFFF_FFFF_8000_0000, 0xFFFF_FFFF_8000_0000, 64),                     // sign-extended
            (platform::PAYLOAD_END - 16, platform::PAYLOAD_END - 16, 32),           // overflows DDR end
            (platform::PAYLOAD_BASE, platform::PAYLOAD_BASE + 64, 64),              // entry == base + len
            (platform::PAYLOAD_BASE + 16, platform::PAYLOAD_BASE, 64),              // entry < base
            (platform::PAYLOAD_BASE, platform::PAYLOAD_BASE + 2, 64),               // misaligned entry
        ];
        for &(base, entry, img_len) in bad_cases {
            let err = hps
                .core_reboot(&CoreRebootOptions {
                    payload: RebootPayloadSource::ReuseDdr { img_len },
                    base,
                    entry,
                    ..Default::default()
                })
                .unwrap_err();
            assert!(
                matches!(err, HpsError::Boot(BootError::InvalidBootRange { .. })),
                "expected InvalidBootRange for ({base:#x}, {entry:#x}, {img_len:#x}), got {err:?}"
            );
        }
        // ZERO hardware side effects: core was never reset and DDR never written.
        let st = state.lock().unwrap();
        assert!(st.steps.is_empty());
        assert_eq!(st.epoch, 0);
        assert_eq!(st.ddr_write_count, 0);
    }

    #[test]
    fn core_reboot_surfaces_typed_drain_stage_timeouts_core_ready_timeout_and_reject() {
        // 1. Hardware drain timeout at DrainDdr leaves core held and skips DDR/release.
        {
            let state = Arc::new(Mutex::new(MockRebootState::new(64 * 1024)));
            state.lock().unwrap().fault = RebootFault::HwTimeoutAt(DrainStage::DrainDdr);
            let hps = IngridHps::with_backend(
                crate::BoundaryConfig::default(),
                Arc::new(MockBackend(Arc::clone(&state))),
            );
            let err = hps
                .core_reboot(&CoreRebootOptions {
                    payload: RebootPayloadSource::StageBytes(vec![0u8; 16]),
                    ..Default::default()
                })
                .unwrap_err();
            assert!(matches!(
                err,
                HpsError::Ghrd(GhrdError::RestartTimeout {
                    fault_stage: DrainStage::DrainDdr,
                    stall_active: false,
                })
            ));
            let st = state.lock().unwrap();
            assert!(st.core_held);
            assert_eq!(st.ddr_write_count, 0);
            assert_eq!(st.steps, vec![RebootStep::RestartHold]);
        }

        // 2. Poll timeout surfaces typed DrainStage::BarrierMbox.
        {
            let state = Arc::new(Mutex::new(MockRebootState::new(64 * 1024)));
            state.lock().unwrap().fault = RebootFault::StayBusyAt(DrainStage::BarrierMbox);
            let hps = IngridHps::with_backend(
                crate::BoundaryConfig::default(),
                Arc::new(MockBackend(Arc::clone(&state))),
            );
            let err = hps
                .core_reboot(&CoreRebootOptions {
                    payload: RebootPayloadSource::StageBytes(vec![0u8; 16]),
                    timeout_ms: 5,
                    ..Default::default()
                })
                .unwrap_err();
            assert!(matches!(
                err,
                HpsError::Ghrd(GhrdError::RestartPollTimeout {
                    busy: true,
                    stall_active: true,
                    live_stage: DrainStage::BarrierMbox,
                })
            ));
        }

        // 3. CORE_READY timeout after release stops before ringing mailbox doorbell.
        {
            let state = Arc::new(Mutex::new(MockRebootState::new(64 * 1024)));
            state.lock().unwrap().fault = RebootFault::NeverReady;
            let hps = IngridHps::with_backend(
                crate::BoundaryConfig::default(),
                Arc::new(MockBackend(Arc::clone(&state))),
            );
            let err = hps
                .core_reboot(&CoreRebootOptions {
                    payload: RebootPayloadSource::StageBytes(vec![0u8; 16]),
                    wait_mode: WaitMode::Poll,
                    timeout_ms: 5,
                    ..Default::default()
                })
                .unwrap_err();
            assert!(matches!(err, HpsError::Wait(WaitError::Timeout)));
            let st = state.lock().unwrap();
            assert_eq!(
                st.steps,
                vec![
                    RebootStep::RestartHold,
                    RebootStep::DdrWrite(0, 16),
                    RebootStep::CoreRelease,
                ]
            );
        }

        // 4. Bootloader rejection returns structured Rejected outcome (no handoff wait).
        {
            let state = Arc::new(Mutex::new(MockRebootState::new(64 * 1024)));
            state.lock().unwrap().fault = RebootFault::RejectBoot(platform::BOOT_REASON_BAD_IMAGE);
            let hps = IngridHps::with_backend(
                crate::BoundaryConfig::default(),
                Arc::new(MockBackend(Arc::clone(&state))),
            );
            let report = hps
                .core_reboot(&CoreRebootOptions {
                    payload: RebootPayloadSource::StageBytes(vec![0u8; 16]),
                    wait_mode: WaitMode::Poll,
                    ..Default::default()
                })
                .unwrap();
            assert_eq!(report.boot.status.result, CoreResult::Rejected);
            assert_eq!(report.boot.status.reason, platform::BOOT_REASON_BAD_IMAGE);
            assert!(report.boot.handoff.is_none());
        }
    }

    #[test]
    fn opensbi_flags_and_segment_validation_enforce_layout_invariants() {
        use crate::protocol::boot::{
            validate_ddr_segments, DdrSegment, BOOT_FLAG_OPENSBI, OPENSBI_DEFAULT_DTB_ADDR,
            OPENSBI_DEFAULT_FW_ADDR, OPENSBI_DEFAULT_KERNEL_ADDR,
        };

        assert_eq!(BootMode::OpenSbi.flags(), BOOT_FLAG_OPENSBI);
        assert_eq!(
            BootMode::opensbi_flags_for_dtb(OPENSBI_DEFAULT_DTB_ADDR).unwrap(),
            BOOT_FLAG_OPENSBI
        );
        // Non-default 4 KiB-aligned DTB address encodes page offset in bits [15:2].
        let custom_dtb = platform::PAYLOAD_BASE + 0x001E_0000;
        assert_eq!(
            BootMode::opensbi_flags_for_dtb(custom_dtb).unwrap(),
            BOOT_FLAG_OPENSBI | (0x1E0u32 << 2)
        );
        // Misaligned and out-of-range DTB addresses fail cleanly.
        assert!(matches!(
            BootMode::opensbi_flags_for_dtb(OPENSBI_DEFAULT_DTB_ADDR + 4),
            Err(BootError::InvalidBootRange { .. })
        ));
        assert!(matches!(
            BootMode::opensbi_flags_for_dtb(0x0000_4000),
            Err(BootError::InvalidBootRange { .. })
        ));

        let fw = [0x13u8; 64];
        let dtb = [0xD0u8; 64];
        let kernel = [0x93u8; 64];
        validate_ddr_segments(&[
            DdrSegment {
                name: "opensbi",
                addr: OPENSBI_DEFAULT_FW_ADDR,
                bytes: &fw,
            },
            DdrSegment {
                name: "dtb",
                addr: OPENSBI_DEFAULT_DTB_ADDR,
                bytes: &dtb,
            },
            DdrSegment {
                name: "kernel",
                addr: OPENSBI_DEFAULT_KERNEL_ADDR,
                bytes: &kernel,
            },
        ])
        .unwrap();

        // Overlapping segments (dtb spills into kernel) must be rejected.
        let oversized_dtb = vec![0xD0u8; 0x10001];
        assert!(matches!(
            validate_ddr_segments(&[
                DdrSegment {
                    name: "opensbi",
                    addr: OPENSBI_DEFAULT_FW_ADDR,
                    bytes: &fw,
                },
                DdrSegment {
                    name: "dtb",
                    addr: OPENSBI_DEFAULT_DTB_ADDR,
                    bytes: &oversized_dtb,
                },
                DdrSegment {
                    name: "kernel",
                    addr: OPENSBI_DEFAULT_KERNEL_ADDR,
                    bytes: &kernel,
                },
            ]),
            Err(BootError::InvalidBootRange { .. })
        ));
    }

    #[test]
    fn core_reboot_opensbi_stages_three_segments_and_supports_repeatable_warm_reboot() {
        use crate::protocol::boot::{
            BOOT_FLAG_OPENSBI, OPENSBI_DEFAULT_DTB_ADDR, OPENSBI_DEFAULT_FW_ADDR,
            OPENSBI_DEFAULT_KERNEL_ADDR,
        };

        // 3 MiB mock DDR covers fw_jump @ 0x0, dtb @ 0x1F_0000, kernel @ 0x20_0000.
        let state = Arc::new(Mutex::new(MockRebootState::new(3 * 1024 * 1024)));
        let canary_off = 0x0028_0000usize;
        state.lock().unwrap().ddr[canary_off..canary_off + 8]
            .copy_from_slice(&0xCAFE_BABE_1234_5678u64.to_le_bytes());

        let hps = IngridHps::with_backend(
            crate::BoundaryConfig::default(),
            Arc::new(MockBackend(Arc::clone(&state))),
        );

        let fw_bytes = vec![0xAAu8; 128];
        let dtb_bytes = vec![0xBBu8; 64];
        let kernel_bytes = vec![0xCCu8; 256];

        // 1. Overlapping segments fail fast BEFORE touching reset or DDR.
        let overlap_err = hps
            .core_reboot(&CoreRebootOptions {
                payload: RebootPayloadSource::StageOpenSbiBytes {
                    opensbi_bytes: fw_bytes.clone(),
                    dtb_bytes: vec![0xBBu8; 0x10004],
                    kernel_bytes: kernel_bytes.clone(),
                    opensbi_addr: OPENSBI_DEFAULT_FW_ADDR,
                    dtb_addr: OPENSBI_DEFAULT_DTB_ADDR,
                    kernel_addr: OPENSBI_DEFAULT_KERNEL_ADDR,
                },
                base: OPENSBI_DEFAULT_FW_ADDR,
                entry: OPENSBI_DEFAULT_FW_ADDR,
                mode: BootMode::OpenSbi,
                wait_mode: WaitMode::Poll,
                ..Default::default()
            })
            .unwrap_err();
        assert!(matches!(
            overlap_err,
            HpsError::Boot(BootError::InvalidBootRange { .. })
        ));
        assert!(state.lock().unwrap().steps.is_empty());
        assert_eq!(state.lock().unwrap().ddr_write_count, 0);

        // 2. Full triple-stage OpenSBI reboot: stages fw, dtb, kernel while held in reset.
        let report1 = hps
            .core_reboot(&CoreRebootOptions {
                payload: RebootPayloadSource::StageOpenSbiBytes {
                    opensbi_bytes: fw_bytes.clone(),
                    dtb_bytes: dtb_bytes.clone(),
                    kernel_bytes: kernel_bytes.clone(),
                    opensbi_addr: OPENSBI_DEFAULT_FW_ADDR,
                    dtb_addr: OPENSBI_DEFAULT_DTB_ADDR,
                    kernel_addr: OPENSBI_DEFAULT_KERNEL_ADDR,
                },
                base: OPENSBI_DEFAULT_FW_ADDR,
                entry: OPENSBI_DEFAULT_FW_ADDR,
                mode: BootMode::OpenSbi,
                wait_mode: WaitMode::Poll,
                ..Default::default()
            })
            .unwrap();

        assert!(report1.staged_to_ddr);
        assert_eq!(report1.mode, BootMode::OpenSbi);
        assert_eq!(report1.base, OPENSBI_DEFAULT_FW_ADDR);
        assert_eq!(report1.entry, OPENSBI_DEFAULT_FW_ADDR);
        assert_eq!(report1.payload_len, fw_bytes.len() as u64);
        assert_eq!(report1.restart.epoch_before, 0);
        assert_eq!(report1.restart.epoch_after, 1);
        assert_eq!(report1.boot.status.result, CoreResult::Accepted);

        {
            let st = state.lock().unwrap();
            assert_eq!(
                st.steps,
                vec![
                    RebootStep::RestartHold,
                    RebootStep::DdrWrite(0x0000_0000, fw_bytes.len()),
                    RebootStep::DdrWrite(0x001F_0000, dtb_bytes.len()),
                    RebootStep::DdrWrite(0x0020_0000, kernel_bytes.len()),
                    RebootStep::CoreRelease,
                    RebootStep::Doorbell(platform::MBOX_CMD_BOOT, BOOT_FLAG_OPENSBI, 1),
                ]
            );
            assert_eq!(&st.ddr[0..fw_bytes.len()], fw_bytes.as_slice());
            assert_eq!(
                &st.ddr[0x001F_0000..0x001F_0000 + dtb_bytes.len()],
                dtb_bytes.as_slice()
            );
            assert_eq!(
                &st.ddr[0x0020_0000..0x0020_0000 + kernel_bytes.len()],
                kernel_bytes.as_slice()
            );
            assert_eq!(
                u64::from_le_bytes(st.ddr[canary_off..canary_off + 8].try_into().unwrap()),
                0xCAFE_BABE_1234_5678
            );
        }

        // 3. ReuseDdr (--no-stage) is rejected for BootMode::OpenSbi BEFORE touching
        //    reset or DDR (upstream OpenSBI fw_jump mutates .data and patches DTB in place).
        let writes_before = state.lock().unwrap().ddr_write_count;
        state.lock().unwrap().steps.clear();
        let reuse_err = hps
            .core_reboot(&CoreRebootOptions {
                payload: RebootPayloadSource::ReuseDdr {
                    img_len: fw_bytes.len() as u64,
                },
                base: OPENSBI_DEFAULT_FW_ADDR,
                entry: OPENSBI_DEFAULT_FW_ADDR,
                mode: BootMode::OpenSbi,
                wait_mode: WaitMode::Poll,
                ..Default::default()
            })
            .unwrap_err();
        assert!(matches!(
            reuse_err,
            HpsError::Boot(BootError::InvalidBootRange { .. })
        ));
        assert!(state.lock().unwrap().steps.is_empty());
        assert_eq!(state.lock().unwrap().ddr_write_count, writes_before);

        // 4. Repeatable staged OpenSBI reboot succeeds and preserves non-overlapping DDR canary.
        let report2 = hps
            .core_reboot(&CoreRebootOptions {
                payload: RebootPayloadSource::StageOpenSbiBytes {
                    opensbi_bytes: fw_bytes.clone(),
                    dtb_bytes: dtb_bytes.clone(),
                    kernel_bytes: kernel_bytes.clone(),
                    opensbi_addr: OPENSBI_DEFAULT_FW_ADDR,
                    dtb_addr: OPENSBI_DEFAULT_DTB_ADDR,
                    kernel_addr: OPENSBI_DEFAULT_KERNEL_ADDR,
                },
                base: OPENSBI_DEFAULT_FW_ADDR,
                entry: OPENSBI_DEFAULT_FW_ADDR,
                mode: BootMode::OpenSbi,
                wait_mode: WaitMode::Poll,
                ..Default::default()
            })
            .unwrap();
        assert!(report2.staged_to_ddr);
        assert_eq!(report2.mode, BootMode::OpenSbi);
        assert_eq!(report2.restart.epoch_before, 1);
        assert_eq!(report2.restart.epoch_after, 2);
        assert_eq!(
            u64::from_le_bytes(
                state.lock().unwrap().ddr[canary_off..canary_off + 8]
                    .try_into()
                    .unwrap()
            ),
            0xCAFE_BABE_1234_5678
        );
    }
}
