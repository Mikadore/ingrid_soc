//! End-to-end integration tests running the real `ingrid-hps` library against
//! the compiled Verilator RTL fabric simulator (`ingrid_fabric_sim`) and linked
//! Zig RV64 firmware (`bootloader.bin`, `payload.bin`, `uart-payload.bin`,
//! `ddr-proof.bin`, `kernel.bin`).
//!
//! When `INGRID_SIM_BIN` is unset (for example on a clean checkout running
//! `cargo test --workspace --locked`), every test returns cleanly without
//! failing so native library unit tests never require prebuilt RTL. When
//! `INGRID_SIM_BIN` is set (as under `uv run ingrid test hps-sim`), every test
//! executes against the real RTL simulator and asserts all artifacts exist.

use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use ingrid_hps::error::{
    AccessError, BackendError, BootError, HpsError, IpcError, StagingGuardReason, UioError,
    WaitError,
};
use ingrid_hps::ghrd::{GHRD_BRAM_ADDR, GHRD_BRAM_SIZE};
use ingrid_hps::protocol::cache_ctrl;
use ingrid_hps::protocol::ipc::HOST_CALL_OK;
use ingrid_hps::protocol::mailbox::{self, HANDOFF_STATE_REJECTED};
use ingrid_hps::sim::{SimBackend, SimClockConfig, SimControl, SimWaitClock};
use ingrid_hps::{
    fnv1a_64, platform, spawn_ipc_driver, AccessWidth, AsyncIpc, AsyncIpcOptions, BootMode,
    BootRunOptions, BramSelector, BuiltInHostHandler, CoreRebootOptions, CoreRestartOptions,
    CoreResult, DdrAccessMode, DdrSelector, IngridHps, IpcEvent, IpcTransport, KernelIpcVersion,
    M2sEventQueue, RebootPayloadSource, SimAsyncIrqWaiter, WaitClock, WaitMode, WaitStrategyUsed,
};

static SOCKET_SEQ: AtomicU64 = AtomicU64::new(0);

/// True when the test run was started with the Spike tandem co-simulation
/// addon (`INGRID_SIM_COSIM=1`, set by `uv run ingrid test hps-sim-cosim`).
fn cosim_enabled() -> bool {
    match env::var_os("INGRID_SIM_COSIM") {
        Some(val) => !val.is_empty() && val != "0",
        None => false,
    }
}

/// Extra simulator arguments injected into every `RunningSim::spawn` call
/// (used to run the identical suite with `--cosim`).
fn sim_extra_args() -> Vec<String> {
    env::var("INGRID_SIM_EXTRA_ARGS")
        .unwrap_or_default()
        .split_whitespace()
        .map(str::to_string)
        .collect()
}
const PANIC_MAGIC: u64 = 0x5041_4E49_4321_0000; // "PANIC!\0\0"

struct SimEnv {
    sim_bin: PathBuf,
    bootloader: PathBuf,
    payload: PathBuf,
    uart_payload: PathBuf,
    ddr_proof: PathBuf,
    kernel: PathBuf,
    kernel_opensbi: PathBuf,
    opensbi_fw: PathBuf,
    opensbi_dtb: PathBuf,
    linux_image: PathBuf,
    linux_dtb: PathBuf,
}

fn require_sim_env() -> Option<SimEnv> {
    let sim_bin = match env::var_os("INGRID_SIM_BIN") {
        Some(val) if !val.is_empty() => PathBuf::from(val),
        _ => {
            eprintln!("skipping verilator_e2e: INGRID_SIM_BIN is not set");
            return None;
        }
    };
    let root = env::var_os("INGRID_ROOT")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../.."));
    let bootloader = root.join("build/sw/bootloader/bootloader.bin");
    let payload = root.join("build/sw/payload/payload.bin");
    let uart_payload = root.join("build/sw/uart-payload/uart-payload.bin");
    let ddr_proof = root.join("build/sw/ddr-proof/ddr-proof.bin");
    let kernel = root.join("build/kernel/kernel.bin");
    let kernel_opensbi = root.join("build/kernel/kernel-opensbi.bin");
    let opensbi_fw = root.join("build/opensbi/fw_jump.bin");
    let opensbi_dtb = root.join("build/generated/ingrid.dtb");
    let linux_image = root.join("build/linux-rv64/Image");
    let linux_dtb = root.join("build/linux-rv64/ingrid-linux.dtb");
    assert!(
        sim_bin.is_file(),
        "INGRID_SIM_BIN does not exist: {}",
        sim_bin.display()
    );
    assert!(
        bootloader.is_file(),
        "missing bootloader image: {}",
        bootloader.display()
    );
    assert!(
        payload.is_file(),
        "missing payload image: {}",
        payload.display()
    );
    assert!(
        uart_payload.is_file(),
        "missing uart-payload image: {}",
        uart_payload.display()
    );
    assert!(
        ddr_proof.is_file(),
        "missing >128 KiB ddr-proof image: {}",
        ddr_proof.display()
    );
    assert!(
        kernel.is_file(),
        "missing kernel image: {}",
        kernel.display()
    );
    Some(SimEnv {
        sim_bin,
        bootloader,
        payload,
        uart_payload,
        ddr_proof,
        kernel,
        kernel_opensbi,
        opensbi_fw,
        opensbi_dtb,
        linux_image,
        linux_dtb,
    })
}

struct RunningSim {
    child: Child,
    socket_path: PathBuf,
    backend: Arc<SimBackend>,
    hps: IngridHps,
}

impl RunningSim {
    fn spawn(env: &SimEnv, label: &str) -> Self {
        Self::spawn_with_args(env, label, &[])
    }

    fn spawn_with_args(env: &SimEnv, label: &str, extra_args: &[&str]) -> Self {
        let pid = std::process::id();
        let seq = SOCKET_SEQ.fetch_add(1, Ordering::Relaxed);
        let socket_path = env::temp_dir().join(format!("ingrid-e2e-{label}-{pid}-{seq}.sock"));
        let _ = fs::remove_file(&socket_path);

        let mut child = Command::new(&env.sim_bin)
            .arg("--socket")
            .arg(&socket_path)
            .arg("--bootloader")
            .arg(&env.bootloader)
            .args(extra_args)
            .args(sim_extra_args())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap_or_else(|err| {
                panic!("failed to spawn {}: {err}", env.sim_bin.display());
            });

        let deadline = Instant::now() + Duration::from_secs(15);
        let backend = loop {
            match SimBackend::connect(&socket_path) {
                Ok(sim) => break Arc::new(sim),
                Err(err) => {
                    if let Some(status) = child.try_wait().expect("try_wait failed") {
                        let output = child.wait_with_output().expect("wait_with_output failed");
                        panic!(
                            "simulator exited early ({status}) before socket {} became ready:\nstdout:\n{}\nstderr:\n{}",
                            socket_path.display(),
                            String::from_utf8_lossy(&output.stdout),
                            String::from_utf8_lossy(&output.stderr),
                        );
                    }
                    if Instant::now() >= deadline {
                        let _ = child.kill();
                        let output = child.wait_with_output().expect("wait_with_output failed");
                        panic!(
                            "timed out waiting for simulator socket {} ({err}):\nstdout:\n{}\nstderr:\n{}",
                            socket_path.display(),
                            String::from_utf8_lossy(&output.stdout),
                            String::from_utf8_lossy(&output.stderr),
                        );
                    }
                    thread::sleep(Duration::from_millis(10));
                }
            }
        };

        let hps = IngridHps::with_sim_backend(Arc::clone(&backend));
        Self {
            child,
            socket_path,
            backend,
            hps,
        }
    }

    fn control(&self) -> SimControl {
        self.backend.control()
    }
}

impl Drop for RunningSim {
    fn drop(&mut self) {
        // In cosim mode every test asserts that Spike actually verified this
        // run's retired instructions and that no architectural divergence was
        // ever observed. Skipped while unwinding so a real test failure is
        // not masked by a double panic.
        if cosim_enabled() && !thread::panicking() {
            match self.backend.control().cosim_stats() {
                Ok(stats) => {
                    assert!(
                        stats.active,
                        "Spike cosim did not activate (was --cosim passed and INGRID_SIM_COSIM built in?)"
                    );
                    assert_eq!(
                        stats.mismatches, 0,
                        "Spike cosim reported {} architectural divergences (stats: {stats:?})",
                        stats.mismatches
                    );
                    assert!(
                        stats.committed_insns > 0,
                        "Spike cosim verified no retired instructions (stats: {stats:?})"
                    );
                }
                Err(err) => panic!("failed to query Spike cosim stats: {err}"),
            }
        }
        let _ = self.backend.control().shutdown();
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            match self.child.try_wait() {
                Ok(Some(_)) => break,
                Ok(None) if Instant::now() < deadline => {
                    thread::sleep(Duration::from_millis(10));
                }
                _ => {
                    let _ = self.child.kill();
                    let _ = self.child.wait();
                    break;
                }
            }
        }
        let _ = fs::remove_file(&self.socket_path);
    }
}

fn path_string(path: &Path) -> String {
    path.to_str()
        .expect("test artifact path must be valid UTF-8")
        .to_string()
}

#[test]
fn e2e_core_release_mbox_ready_bram_ddr_cache_ctrl_and_hw_boundaries() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "release-bram-ddr");
    let hps = &sim.hps;

    // Initial state: core held in reset, restart-capable, bootloader not yet released.
    let status0 = hps.core_restart_status().unwrap();
    assert!(!status0.requested);
    assert!(!status0.released);
    assert!(status0.restart_capable);
    assert!(status0.core_held);
    assert_eq!(status0.epoch, 0);

    // Ownership guard refuses boot_run while core is held in reset.
    let held_err = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .expect_err("boot_run must refuse when core is held in reset");
    assert!(
        matches!(
            held_err,
            HpsError::Boot(BootError::StagingRefused(StagingGuardReason::CoreHeldInReset))
        ),
        "unexpected error while held in reset: {held_err:?}"
    );

    let mbox_info = hps.mbox_info(mailbox::DEVICE_NAME).unwrap();
    assert!(mbox_info.id_ok);
    assert!(mbox_info.caps_ok);
    assert!(mbox_info.caps.hps_notify);

    let mbox0 = hps.mbox_status(mailbox::DEVICE_NAME).unwrap();
    assert!(!mbox0.core.ready);

    // Verify ingrid_cache_ctrl identity, honest L1 CAPS, DDR window, and maintenance.
    let cache_info = hps.cache_info(cache_ctrl::DEVICE_NAME).unwrap();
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
    assert!(!cache_info.status.has_errors());

    let d0 = hps
        .cache_drain(cache_ctrl::DEVICE_NAME, false, 2000)
        .unwrap();
    assert!(d0.status.drain_done);
    assert_eq!(d0.epoch_after, d0.epoch_before + 1);
    let d1 = hps
        .cache_drain(cache_ctrl::DEVICE_NAME, true, 2000)
        .unwrap();
    assert!(d1.status.drain_done);
    assert_eq!(d1.epoch_after, d0.epoch_after + 1);
    let inv = hps
        .cache_invalidate(cache_ctrl::DEVICE_NAME, 2000)
        .unwrap();
    assert!(inv.status.inval_done);
    assert_eq!(inv.epoch_after, d1.epoch_after + 1);

    // Hardware-only DE10-Nano operations must explicitly fail.
    assert!(matches!(
        hps.ghrd_status(),
        Err(HpsError::Backend(BackendError::HardwareRequired { .. }))
    ));
    assert!(matches!(
        hps.enable_bridge(),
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
    assert!(matches!(
        hps.open_ddr(&DdrSelector {
            mode: DdrAccessMode::DevMem,
            ..Default::default()
        }),
        Err(HpsError::Backend(BackendError::HardwareRequired { .. }))
    ));

    // Release the core and verify bootloader reaches CORE_READY=1.
    let released = hps.core_release().unwrap();
    assert!(released.requested);
    assert!(released.released);
    assert!(!released.halted);

    let mbox1 = hps.mbox_status(mailbox::DEVICE_NAME).unwrap();
    assert!(mbox1.core.ready, "bootloader did not publish CORE_READY");
    assert!(!mbox1.core.busy);
    assert_eq!(mbox1.core.result, CoreResult::None);

    // Verify 32 KiB BRAM info, bounds, and 8/16/32/64-bit write/readback inside reserved gap.
    let sel = BramSelector::default();
    let bram_info = hps.bram_info(&sel).unwrap();
    assert_eq!(bram_info.physical_start, GHRD_BRAM_ADDR);
    assert_eq!(bram_info.mmio_len, GHRD_BRAM_SIZE as usize);
    assert_eq!(bram_info.mmio_len, 0x8000);
    assert!(matches!(
        hps.bram_read(&sel, 0x8000, AccessWidth::W32, 1),
        Err(HpsError::Access(AccessError::AccessOutOfBounds))
    ));

    let bram_off = 0x4200u64;
    hps.bram_write(&sel, bram_off, AccessWidth::W8, 0xA5)
        .unwrap();
    hps.bram_write(&sel, bram_off + 1, AccessWidth::W8, 0x5A)
        .unwrap();
    hps.bram_write(&sel, bram_off + 2, AccessWidth::W16, 0xBEEF)
        .unwrap();
    hps.bram_write(&sel, bram_off + 4, AccessWidth::W32, 0xDEAD_C0DE)
        .unwrap();
    hps.bram_write(&sel, bram_off + 8, AccessWidth::W64, 0x0123_4567_89AB_CDEF)
        .unwrap();
    assert_eq!(
        hps.bram_read(&sel, bram_off + 8, AccessWidth::W64, 1).unwrap()[0].value,
        0x0123_4567_89AB_CDEF
    );

    // Verify 64 MiB DDR info and 8/16/32/64-bit write/readback past 1 MiB.
    let ddr_sel = DdrSelector::default();
    let ddr_info = hps.ddr_info(&ddr_sel).unwrap();
    assert_eq!(ddr_info.core_base, platform::DDR_CORE_BASE);
    assert_eq!(ddr_info.hps_phys_base, platform::DDR_HPS_PHYS_BASE);
    assert_eq!(ddr_info.size_bytes, platform::DDR_SIZE);

    let ddr_off = 0x0010_0200u64;
    hps.ddr_write(&ddr_sel, ddr_off, AccessWidth::W8, 0xA5)
        .unwrap();
    hps.ddr_write(&ddr_sel, ddr_off + 1, AccessWidth::W8, 0x5A)
        .unwrap();
    hps.ddr_write(&ddr_sel, ddr_off + 2, AccessWidth::W16, 0xBEEF)
        .unwrap();
    hps.ddr_write(&ddr_sel, ddr_off + 4, AccessWidth::W32, 0xDEAD_C0DE)
        .unwrap();
    hps.ddr_write(&ddr_sel, ddr_off + 8, AccessWidth::W64, 0x0123_4567_89AB_CDEF)
        .unwrap();
    assert_eq!(
        hps.ddr_read(&ddr_sel, ddr_off + 8, AccessWidth::W64, 1).unwrap()[0].value,
        0x0123_4567_89AB_CDEF
    );
    assert_eq!(sim.control().ddr_stats(false).unwrap().violation_count, 0);
}

#[test]
fn e2e_boot_run_payload_with_irq_mode_and_ownership_guard() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "boot-irq-guard");
    let hps = &sim.hps;
    let ctrl = sim.control();

    let released = hps.core_release().unwrap();
    assert!(released.released);
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    let outcome = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(outcome.wait_strategy, WaitStrategyUsed::Irq);
    assert_eq!(outcome.status.result, CoreResult::Accepted);
    assert_eq!(outcome.status.seq, 1);
    assert_eq!(outcome.status.reason, platform::BOOT_REASON_NONE);

    let handoff = outcome.handoff.expect("handoff record missing");
    assert_eq!(handoff.magic, platform::HANDOFF_MAGIC);
    assert_eq!(handoff.seq, 1);
    assert!(handoff.is_accepted());
    assert_eq!(handoff.entry_pc, platform::PAYLOAD_BASE);
    assert_eq!(handoff.img_base, platform::PAYLOAD_BASE);
    assert_eq!(handoff.img_len, outcome.payload_len as u64);
    assert_eq!(handoff.mailbox_base, platform::MAILBOX_BASE);

    let evidence = outcome.evidence.expect("result evidence missing");
    assert!(
        evidence.published,
        "RESULT_MAGIC was not published: {evidence:?}"
    );
    assert!(
        evidence.advancing,
        "RESULT counter did not advance: {evidence:?}"
    );
    assert!(evidence.second.counter > evidence.first.counter);

    // Payload executes directly from DDR (live auipc PC published at RESULT+0x10).
    let bram = hps.open_bram(&BramSelector::default()).unwrap();
    let live_pc = bram
        .mmio
        .read64((platform::RESULT_BASE + 0x10) as usize)
        .unwrap();
    assert!(
        (platform::DDR_CORE_BASE..platform::DDR_CORE_END).contains(&live_pc),
        "expected payload live PC in DDR window, got 0x{live_pc:016x}"
    );

    let stats = ctrl.ddr_stats(false).unwrap();
    assert!(stats.core_reads > 0, "expected core DDR fetches");
    assert!(stats.core_writes > 0, "expected core DDR writes");
    assert_eq!(stats.violation_count, 0, "unexpected DDR bus violations");

    // Ownership guard must refuse staging over an active DDR payload without touching DDR.
    let ddr_before = ctrl.read_ddr(0, outcome.payload_len).unwrap();
    let guard_err = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.uart_payload),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .expect_err("ownership guard must refuse boot_run while payload is active");
    assert!(
        matches!(
            guard_err,
            HpsError::Boot(BootError::StagingRefused(
                StagingGuardReason::PayloadActive { seq: 1 }
            ))
        ),
        "unexpected ownership guard error: {guard_err:?}"
    );
    assert!(
        guard_err.to_string().contains("core restart"),
        "guard error must instruct 'core restart': {guard_err}"
    );
    let ddr_after = ctrl.read_ddr(0, outcome.payload_len).unwrap();
    assert_eq!(
        ddr_before, ddr_after,
        "ownership guard must not overwrite DDR when refusing"
    );
}

#[test]
fn e2e_ddr_proof_gt_128kib_with_wait_states_latency_and_stalled_warm_restart() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let proof_len = fs::metadata(&env.ddr_proof).unwrap().len();
    assert!(
        proof_len > 128 * 1024,
        "ddr-proof.bin must exceed legacy 96 KiB payload & 128 KiB BRAM limits (got {proof_len} B)"
    );

    // Spawn simulator with nonzero DDR waitrequest stalls AND nonzero read latency.
    let sim = RunningSim::spawn_with_args(
        &env,
        "ddr-proof-stalled",
        &["--ddr-wait-cycles", "2", "--ddr-read-latency", "3"],
    );
    let hps = &sim.hps;
    let ctrl = sim.control();

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Boot >128 KiB DDR proof payload through ordered DDR staging + IRQ wait.
    let outcome = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.ddr_proof),
            wait_mode: WaitMode::Irq,
            timeout_ms: 5000,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(outcome.wait_strategy, WaitStrategyUsed::Irq);
    assert_eq!(outcome.status.result, CoreResult::Accepted);
    assert_eq!(outcome.payload_len as u64, proof_len);

    // Wait for ddr-proof to finish zeroing 32 KiB .bss + checksumming 8 KiB .rodata
    // + testing all 8 SDRAM banks under wait_cycles=2, read_latency=3.
    let bram = hps.open_bram(&BramSelector::default()).unwrap();
    let mut published = false;
    for _ in 0..80 {
        let ra = bram.result_area().unwrap();
        assert_ne!(
            ra.magic, PANIC_MAGIC,
            "ddr-proof panicked at stage {}",
            ra.counter
        );
        if ra.magic == platform::RESULT_MAGIC {
            published = true;
            break;
        }
        ctrl.step_ns(500_000).unwrap();
    }
    assert!(published, "ddr-proof did not publish RESULT_MAGIC in time");

    // Verify all published DDR execution & multi-bank proof fields in BRAM RESULT.
    let res_base = platform::RESULT_BASE as usize;
    let low_pc = bram.mmio.read64(res_base + 0x10).unwrap();
    let high_pc = bram.mmio.read64(res_base + 0x18).unwrap();
    let live_sp = bram.mmio.read64(res_base + 0x20).unwrap();
    let rodata_sum = bram.mmio.read64(res_base + 0x28).unwrap();
    let span_bytes = bram.mmio.read64(res_base + 0x30).unwrap();
    let cache_caps = bram.mmio.read64(res_base + 0x38).unwrap();

    assert!(
        (platform::DDR_CORE_BASE..platform::DDR_CORE_END).contains(&low_pc),
        "low_pc outside DDR: 0x{low_pc:016x}"
    );
    assert!(
        (platform::DDR_CORE_BASE + 0x22000..platform::DDR_CORE_END).contains(&high_pc),
        "high_pc did not execute past +136 KiB in DDR: 0x{high_pc:016x}"
    );
    assert!(
        (platform::DDR_CORE_BASE + 0x20000..=platform::DDR_CORE_END).contains(&live_sp),
        "live_sp not on DDR stack: 0x{live_sp:016x}"
    );
    assert_ne!(rodata_sum, 0, "rodata checksum unexpectedly zero");
    assert!(
        span_bytes > 128 * 1024,
        "reported payload span must exceed 128 KiB (got {span_bytes})"
    );
    assert_eq!(cache_caps, platform::CACHE_CTRL_CAPS_VALUE);

    // Allow the 16-byte `DDR_PROOF PASS\r\n` 115,200-baud UART banner (~1.39 ms)
    // to drain and confirm the counter advances afterwards.
    let c1 = bram.result_area().unwrap().counter;
    ctrl.step_ns(2_500_000).unwrap();
    let c2 = bram.result_area().unwrap().counter;
    assert!(c2 > c1, "ddr-proof counter did not advance ({c1} -> {c2})");
    let uart_banner = String::from_utf8_lossy(&ctrl.uart_take_tx(0).unwrap()).to_string();
    assert!(
        uart_banner.contains("DDR_PROOF PASS"),
        "expected DDR_PROOF PASS banner on UART, got: {uart_banner:?}"
    );

    // Verify core-side DDR traffic counts and zero out-of-window / burst violations.
    // With `ingrid_cache_l1_v0` (16 KiB direct-mapped write-through L1), instruction
    // fetches and repeated data loads hit in cache (~389 256-bit line refills across
    // all 11 ddr-proof stages), while write-through stores still drive >1000 DDR writes.
    let stats = ctrl.ddr_stats(false).unwrap();
    assert!(stats.core_reads > 100, "too few DDR reads: {stats:?}");
    assert!(stats.core_writes > 1000, "too few DDR writes: {stats:?}");
    assert_eq!(stats.violation_count, 0, "DDR violations detected: {stats:?}");

    // Exercise ingrid_cache_ctrl DRAIN, DRAIN_FORCE, and INVAL_ALL under live stalled DDR.
    let st_pre = hps.cache_status(cache_ctrl::DEVICE_NAME).unwrap();
    assert!(!st_pre.has_errors(), "unexpected cache_ctrl error: {st_pre:?}");
    let drained = hps
        .cache_drain(cache_ctrl::DEVICE_NAME, true, 5000)
        .unwrap();
    assert!(drained.status.drain_done);
    assert_eq!(drained.status.dirty_bank_mask, 0);
    assert!(!drained.status.has_errors());

    let inval = hps
        .cache_invalidate(cache_ctrl::DEVICE_NAME, 5000)
        .unwrap();
    assert!(inval.status.inval_done);
    assert!(!inval.status.has_errors());

    // Exercise runtime DDR timing switch: latency-0 (same-edge) then heavy stalls (4 wait, 6 lat),
    // followed by warm restart while DDR is heavily stalled!
    let lat0 = ctrl.set_ddr_config(0, 0).unwrap();
    assert_eq!((lat0.wait_cycles, lat0.read_latency), (0, 0));
    ctrl.step_ns(200_000).unwrap();
    let c3 = bram.result_area().unwrap().counter;
    assert!(c3 > c2, "counter did not advance under latency-0 DDR");

    let stalled = ctrl.set_ddr_config(4, 6).unwrap();
    assert_eq!((stalled.wait_cycles, stalled.read_latency), (4, 6));
    ctrl.step_ns(100_000).unwrap();

    let restarted = hps
        .core_restart(&CoreRestartOptions {
            auto_resume: true,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(restarted.epoch_after, 1);
    assert!(restarted.status.released);
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Boot a 2nd payload cleanly after stalled warm restart.
    let boot2 = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            wait_mode: WaitMode::Irq,
            timeout_ms: 5000,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(boot2.status.result, CoreResult::Accepted);
    let ev2 = boot2.evidence.expect("second payload evidence missing");
    assert!(ev2.published && ev2.advancing);
    assert_eq!(ctrl.ddr_stats(false).unwrap().violation_count, 0);
}

#[test]
fn e2e_boot_run_irq_none_auto_fallback_and_irq_refusal() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "irq-none");
    let hps = &sim.hps;
    let ctrl = sim.control();

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Simulate a legacy IRQ-less DTB (`UIO_IRQ_NONE`).
    ctrl.set_irq_available(false).unwrap();
    assert_eq!(
        hps.uio_irq_info(mailbox::DEVICE_NAME).unwrap().irq_declared,
        Some(false)
    );
    assert!(matches!(
        hps.uio_irq_enable(mailbox::DEVICE_NAME),
        Err(HpsError::Uio(UioError::IrqNotAvailable))
    ));

    // WaitMode::Auto must fall back cleanly to PolledFallback and complete boot.
    let auto_outcome = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            wait_mode: WaitMode::Auto,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(auto_outcome.wait_strategy, WaitStrategyUsed::PolledFallback);
    assert_eq!(auto_outcome.status.result, CoreResult::Accepted);
    let ev = auto_outcome.evidence.expect("evidence missing");
    assert!(ev.published && ev.advancing);

    // Warm restart back to bootloader while UIO_IRQ_NONE is still active, then
    // confirm explicit WaitMode::Irq refuses with IrqNotAvailable.
    let restarted = hps
        .core_restart(&CoreRestartOptions {
            auto_resume: true,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(restarted.epoch_after, 1);

    let err = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .expect_err("WaitMode::Irq must fail when UIO_IRQ_NONE is active");
    assert!(
        matches!(
            err,
            HpsError::Boot(BootError::Wait(WaitError::Irq(UioError::IrqNotAvailable)))
        ),
        "unexpected error for WaitMode::Irq with UIO_IRQ_NONE: {err:?}"
    );
}

#[test]
fn e2e_reject_bad_entry_and_recover() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "reject-recover");
    let hps = &sim.hps;

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Misaligned entry PC triggers BOOT_REASON_BAD_ENTRY without jumping.
    let rejected = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE + 2,
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(rejected.wait_strategy, WaitStrategyUsed::Irq);
    assert_eq!(rejected.status.result, CoreResult::Rejected);
    assert_eq!(rejected.status.reason, platform::BOOT_REASON_BAD_ENTRY);
    assert_eq!(rejected.status.seq, 1);
    assert!(rejected.handoff.is_none());
    assert!(rejected.evidence.is_none());

    // Confirm bootloader recorded the rejected handoff in shared BRAM.
    let bram = hps.open_bram(&BramSelector::default()).unwrap();
    let ho_rej = bram.handoff().unwrap();
    assert_eq!(ho_rej.magic, platform::HANDOFF_MAGIC);
    assert_eq!(ho_rej.seq, 1);
    assert_eq!(ho_rej.state, HANDOFF_STATE_REJECTED);
    assert_eq!(ho_rej.reason, platform::BOOT_REASON_BAD_ENTRY);

    // Without restarting the core, the bootloader recovers and accepts seq=2.
    let accepted = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(accepted.wait_strategy, WaitStrategyUsed::Irq);
    assert_eq!(accepted.status.result, CoreResult::Accepted);
    assert_eq!(accepted.status.seq, 2);
    let ev = accepted.evidence.expect("evidence missing");
    assert!(ev.published && ev.advancing);
}

#[test]
fn e2e_warm_restart_hold_preserves_bram_and_ddr_and_auto_resume_boots_uart_payload() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "restart-uart");
    let hps = &sim.hps;
    let ctrl = sim.control();
    let bram_sel = BramSelector::default();
    let ddr_sel = DdrSelector::default();

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Boot first payload (`payload.bin`) from DDR.
    let boot1 = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(boot1.status.result, CoreResult::Accepted);

    // Write sentinels in both 32 KiB BRAM and 64 MiB DDR to prove both survive warm restart.
    let bram_sentinel_off = 0x4F00u64;
    let bram_sentinel_val = 0xCAFE_BABE_1234_5678u64;
    let ddr_sentinel_off = 0x0010_0000u64;
    let ddr_sentinel_val = 0x55AA_DEAD_BEEF_9911u64;
    hps.bram_write(&bram_sel, bram_sentinel_off, AccessWidth::W64, bram_sentinel_val)
        .unwrap();
    hps.ddr_write(&ddr_sel, ddr_sentinel_off, AccessWidth::W64, ddr_sentinel_val)
        .unwrap();

    // Warm restart with --hold (AUTO_RESUME=0): core parks in reset, epoch 0 -> 1.
    let hold_out = hps
        .core_restart(&CoreRestartOptions {
            auto_resume: false,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(hold_out.epoch_before, 0);
    assert_eq!(hold_out.epoch_after, 1);
    assert!(!hold_out.auto_resume);
    assert!(hold_out.status.core_held);
    assert!(!hold_out.status.released);
    assert!(!hold_out.status.requested);
    assert!(hold_out.status.done && !hold_out.status.busy);

    // Both BRAM and DDR sentinels survived warm restart while mailbox was soft-reset.
    assert_eq!(
        hps.bram_read(&bram_sel, bram_sentinel_off, AccessWidth::W64, 1)
            .unwrap()[0]
            .value,
        bram_sentinel_val
    );
    assert_eq!(
        hps.ddr_read(&ddr_sel, ddr_sentinel_off, AccessWidth::W64, 1)
            .unwrap()[0]
            .value,
        ddr_sentinel_val
    );
    assert!(!hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Explicit core release resumes the bootloader from preserved BRAM.
    let rel2 = hps.core_release().unwrap();
    assert!(rel2.requested && rel2.released);
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Warm restart with --auto-resume (AUTO_RESUME=1): epoch 1 -> 2, bootloader ready.
    let resume_out = hps
        .core_restart(&CoreRestartOptions {
            auto_resume: true,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(resume_out.epoch_before, 1);
    assert_eq!(resume_out.epoch_after, 2);
    assert!(resume_out.auto_resume);
    assert!(!resume_out.status.core_held);
    assert!(resume_out.status.released);
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Boot second payload (`uart-payload.bin`) from DDR and assert UART TX receives "INGRID\r\n".
    let boot2 = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.uart_payload),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(boot2.wait_strategy, WaitStrategyUsed::Irq);
    assert_eq!(boot2.status.result, CoreResult::Accepted);
    let ev2 = boot2.evidence.expect("uart-payload evidence missing");
    assert!(ev2.published && ev2.advancing);

    let mut tx_bytes = ctrl.uart_take_tx(0).unwrap();
    for _ in 0..40 {
        if tx_bytes.len() >= 8 {
            break;
        }
        ctrl.step_ns(100_000).unwrap();
        tx_bytes.extend_from_slice(&ctrl.uart_take_tx(0).unwrap());
    }
    assert_eq!(
        tx_bytes,
        b"INGRID\r\n",
        "unexpected UART TX banner: {:?}",
        String::from_utf8_lossy(&tx_bytes)
    );
    assert_eq!(ctrl.ddr_stats(false).unwrap().violation_count, 0);
}

async fn wait_ipc_event<F>(
    ipc: &mut AsyncIpc,
    timeout: Duration,
    what: &str,
    mut predicate: F,
) -> IpcEvent
where
    F: FnMut(&IpcEvent) -> bool,
{
    tokio::time::timeout(timeout, async {
        loop {
            let event = ipc.next_event().await.expect("IPC event channel closed");
            if predicate(&event) {
                return event;
            }
        }
    })
    .await
    .unwrap_or_else(|_| panic!("timed out waiting for IPC event: {what}"))
}

#[test]
fn e2e_async_ipc_v2_kernel_in_ddr_bidirectional_flows() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn_with_args(
        &env,
        "async-ipc-v2-ddr",
        &["--ddr-wait-cycles", "1", "--ddr-read-latency", "2"],
    );
    let hps = &sim.hps;

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Boot the DDR-linked Zig RV64IMSU kernel into S-mode via the resident M-monitor.
    let boot = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.kernel),
            wait_mode: WaitMode::Irq,
            timeout_ms: 5000,
            mode: BootMode::Supervisor,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(boot.mode, BootMode::Supervisor);
    assert_eq!(boot.status.result, CoreResult::Accepted);
    assert!(boot.handoff.is_some(), "kernel boot handoff missing");

    // Probe the uncached BRAM IPC v2 header (`0x5000..0x7FFF`).
    let bram = hps.open_bram(&BramSelector::default()).unwrap();
    let mailbox_handle = hps.open_mailbox(mailbox::DEVICE_NAME).unwrap();
    let transport = IpcTransport::new(bram, mailbox_handle);
    let probe_clock = SimWaitClock::new(
        sim.backend.client().clone(),
        SimClockConfig {
            poll_step_ns: 100_000,
            ..Default::default()
        },
    );
    let mut version: Option<KernelIpcVersion> = None;
    for _ in 0..300 {
        match transport.probe_kernel_version() {
            Ok(found) => {
                version = Some(found);
                break;
            }
            Err(IpcError::Uninitialized) => {
                WaitClock::sleep_poll(&probe_clock, Duration::from_millis(1));
            }
            Err(err) => panic!("unexpected IPC header probe failure: {err}"),
        }
    }
    let version = version.expect("kernel never published the INGRIPC1 header");
    assert_eq!(
        version,
        KernelIpcVersion::V2,
        "expected build/kernel/kernel.bin to publish IPC v2 header, got {version:?}"
    );
    transport
        .validate_header()
        .expect("kernel published an invalid IPC v2 header");

    // Kernel publishes `INGRIPC1` early and writes `RESULT` (`INGRIDOK` + DDR
    // pc/sp/heap evidence at `RESULT+0x20..+0x38`) once its ecall/MSI/200us
    // oneshot self-tests complete. Wait for `INGRIDOK` before inspecting DDR evidence.
    let res_base = platform::RESULT_BASE as usize;
    let mut result_ok = false;
    for _ in 0..300 {
        if transport.bram.mmio.read64(res_base).unwrap() == platform::RESULT_MAGIC {
            result_ok = true;
            break;
        }
        WaitClock::sleep_poll(&probe_clock, Duration::from_millis(1));
    }
    assert!(
        result_ok,
        "kernel never published INGRIDOK after INGRIPC1 (got 0x{:016x})",
        transport.bram.mmio.read64(res_base).unwrap()
    );

    // Verify kernel published DDR pc/sp/heap evidence in BRAM RESULT+0x20..+0x38.
    let kern_pc = transport.bram.mmio.read64(res_base + 0x20).unwrap();
    let kern_sp = transport.bram.mmio.read64(res_base + 0x28).unwrap();
    let heap_base = transport.bram.mmio.read64(res_base + 0x30).unwrap();
    let heap_size = transport.bram.mmio.read64(res_base + 0x38).unwrap();
    assert!(
        (platform::DDR_CORE_BASE..platform::DDR_CORE_END).contains(&kern_pc),
        "kernel PC not in DDR: 0x{kern_pc:016x}"
    );
    assert!(
        (platform::DDR_CORE_BASE..=platform::DDR_CORE_END).contains(&kern_sp),
        "kernel SP not in DDR: 0x{kern_sp:016x}"
    );
    assert!(
        (platform::DDR_CORE_BASE..platform::DDR_CORE_END).contains(&heap_base),
        "kernel heap_base not in DDR: 0x{heap_base:016x}"
    );
    assert!(
        heap_size > 60 * 1024 * 1024,
        "expected >60 MiB DDR kernel heap, got {heap_size}"
    );

    // Verify resident M-mode monitor initialized the M->S event queue (`0x4800..0x4FFF`).
    let m2s_initial = transport
        .m2s_queue()
        .validate_header()
        .expect("M-mode monitor did not initialize m2s_events header");
    assert_eq!(m2s_initial.malformed_count, 0);
    assert_eq!(m2s_initial.overflow_count, 0);

    let waiter =
        SimAsyncIrqWaiter::from_backend(&sim.backend).expect("open simulator async IRQ waiter");
    let options = AsyncIpcOptions {
        default_request_timeout: Duration::from_secs(10),
        irq_wait_slice: Duration::from_millis(100),
        poll_interval: Duration::from_millis(1),
        command_channel_capacity: 16,
        event_channel_capacity: 64,
    };
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("build Tokio runtime for async IPC E2E");
    runtime.block_on(async move {
        let mut ipc = spawn_ipc_driver(
            transport,
            waiter,
            Arc::new(BuiltInHostHandler),
            options,
        );
        let client = ipc.client();

        // Flow 2 (core->HPS): boot-ready and periodic heartbeat events.
        let boot_event = wait_ipc_event(
            &mut ipc,
            Duration::from_secs(30),
            "EVT_BOOT_READY",
            IpcEvent::is_boot_ready,
        )
        .await;
        assert!(
            boot_event.boot_ready_uptime().is_some(),
            "malformed EVT_BOOT_READY payload: {:?}",
            boot_event.payload
        );

        let heartbeat_event = wait_ipc_event(
            &mut ipc,
            Duration::from_secs(30),
            "EVT_HEARTBEAT",
            IpcEvent::is_heartbeat,
        )
        .await;
        let heartbeat = heartbeat_event
            .heartbeat()
            .expect("malformed EVT_HEARTBEAT payload");
        assert!(
            heartbeat.heartbeat_count >= 1,
            "heartbeat count did not advance: {heartbeat:?}"
        );

        // Flow 1 (HPS->core): PING, ECHO, GET_STATS (verifying 64 MiB DDR heap!).
        let uptime = tokio::time::timeout(Duration::from_secs(30), client.ping())
            .await
            .expect("PING timed out")
            .expect("PING failed");
        assert!(uptime > 0, "kernel uptime ticks must advance: {uptime}");

        let echo_payload = b"ingrid-ddr3-ipc-v2";
        let echoed = tokio::time::timeout(Duration::from_secs(30), client.echo(echo_payload))
            .await
            .expect("ECHO timed out")
            .expect("ECHO failed");
        assert_eq!(echoed, echo_payload);

        let stats = tokio::time::timeout(Duration::from_secs(30), client.get_stats())
            .await
            .expect("GET_STATS timed out")
            .expect("GET_STATS failed");
        assert!(stats.uptime_ticks > 0);
        assert!(stats.heartbeat_count >= 1);
        assert!(
            stats.heap_remaining > 60 * 1024 * 1024,
            "expected >60 MiB DDR heap_remaining, got {}",
            stats.heap_remaining
        );

        // Flow 3 (core->HPS->core): TEST_CALL_HPS -> HOST_ECHO -> EVT_HOST_CALL_DONE.
        let tag = b"hps-v2-ddr-tag";
        let call_corr =
            tokio::time::timeout(Duration::from_secs(30), client.test_call_hps(100, tag))
                .await
                .expect("TEST_CALL_HPS timed out")
                .expect("TEST_CALL_HPS failed");
        assert_ne!(call_corr, 0, "kernel assigned corr_id 0");

        let done_event = wait_ipc_event(
            &mut ipc,
            Duration::from_secs(30),
            "EVT_HOST_CALL_DONE",
            |event| {
                event
                    .host_call_done()
                    .is_some_and(|done| done.corr_id == call_corr)
            },
        )
        .await;
        let done = done_event
            .host_call_done()
            .expect("malformed EVT_HOST_CALL_DONE payload");
        assert_eq!(done.corr_id, call_corr);
        assert_eq!(done.outcome, HOST_CALL_OK);
        assert_eq!(done.remote_status, 0);
        assert_eq!(done.data, tag);

        ipc.shutdown().await;
    });

    // Confirm CMD_IPC doorbells advanced the coalesced M->S doorbell epoch without errors.
    let m2s_final = hps.m2s_status(&BramSelector::default()).unwrap();
    assert!(
        m2s_final.ipc_doorbell_epoch >= 1,
        "expected M-monitor to increment ipc_doorbell_epoch on CMD_IPC, got {m2s_final:?}"
    );
    assert_eq!(m2s_final.malformed_count, 0);
    assert_eq!(m2s_final.overflow_count, 0);
    assert_eq!(sim.control().ddr_stats(false).unwrap().violation_count, 0);
}

#[test]
fn e2e_smode_monitor_ssip_usb_tx_data_malformed_wrap_and_overflow() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn_with_args(
        &env,
        "smode-usb-tx-data",
        &["--ddr-wait-cycles", "1", "--ddr-read-latency", "2"],
    );
    let hps = &sim.hps;
    let ctrl = sim.control();

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // 1. Boot DDR-linked Zig kernel into S-mode via REQ_META[31:8] = BOOT_FLAG_SMODE.
    let boot = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.kernel),
            wait_mode: WaitMode::Irq,
            timeout_ms: 5000,
            mode: BootMode::Supervisor,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(boot.mode, BootMode::Supervisor);
    assert_eq!(boot.status.result, CoreResult::Accepted);
    assert!(boot.handoff.is_some());

    // Wait for kernel S-mode boot self-tests (satp=Bare, SBI_PING, U-ECALL
    // delegation, negative M-CSR/PMP traps, SSIP, tickless STIP) to publish INGRIDOK.
    let bram = hps.open_bram(&BramSelector::default()).unwrap();
    let mailbox_handle = hps.open_mailbox(mailbox::DEVICE_NAME).unwrap();
    let transport = IpcTransport::new(bram, mailbox_handle);
    let probe_clock = SimWaitClock::new(
        sim.backend.client().clone(),
        SimClockConfig {
            poll_step_ns: 100_000,
            ..Default::default()
        },
    );
    let res_base = platform::RESULT_BASE as usize;
    let mut ready = false;
    for _ in 0..1200 {
        let magic = transport.bram.mmio.read64(res_base).unwrap();
        assert_ne!(
            magic, PANIC_MAGIC,
            "S-mode kernel panicked during startup; UART TX:\n{}",
            String::from_utf8_lossy(&ctrl.uart_take_tx(0).unwrap_or_default())
        );
        if transport.probe_kernel_version().ok() == Some(KernelIpcVersion::V2)
            && magic == platform::RESULT_MAGIC
        {
            ready = true;
            break;
        }
        WaitClock::sleep_poll(&probe_clock, Duration::from_millis(1));
    }
    assert!(
        ready,
        "S-mode kernel never completed startup self-tests (result_magic=0x{:016x}); UART TX:\n{}",
        transport.bram.mmio.read64(res_base).unwrap(),
        String::from_utf8_lossy(&ctrl.uart_take_tx(0).unwrap_or_default())
    );
    let m2s = transport.m2s_queue();
    let hdr0 = m2s.validate_header().unwrap();
    assert_eq!(hdr0.usb_tx_done_count, 0);
    assert_eq!(hdr0.malformed_count, 0);
    assert_eq!(hdr0.overflow_count, 0);

    // 2. Ownership guard MUST refuse staging a new payload over running S-mode kernel.
    let guard_err = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap_err();
    assert!(
        matches!(
            guard_err,
            HpsError::Boot(BootError::StagingRefused(StagingGuardReason::PayloadActive { .. }))
        ),
        "expected PayloadActive guard while S-mode kernel runs, got: {guard_err:?}"
    );

    // 3. Single USB_TX_DATA + malformed rejection + 20-event queue wrap interleaved with IPC v2.
    let waiter =
        SimAsyncIrqWaiter::from_backend(&sim.backend).expect("open simulator async IRQ waiter");
    let options = AsyncIpcOptions {
        default_request_timeout: Duration::from_secs(10),
        irq_wait_slice: Duration::from_millis(100),
        poll_interval: Duration::from_millis(1),
        command_channel_capacity: 32,
        event_channel_capacity: 128,
    };
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("build Tokio runtime");
    let m2s_check = m2s.clone();
    runtime.block_on(async move {
        let mut ipc = spawn_ipc_driver(
            transport,
            waiter,
            Arc::new(BuiltInHostHandler),
            options,
        );
        let client = ipc.client();

        // Drain initial EVT_BOOT_READY so the channel is clean.
        let _boot_evt = wait_ipc_event(
            &mut ipc,
            Duration::from_secs(30),
            "EVT_BOOT_READY",
            IpcEvent::is_boot_ready,
        )
        .await;

        // 3a. Valid USB_TX_DATA at nonzero offset -> M-monitor -> SSIP -> S-handler -> OP_EVT_USB_TX_DONE.
        let payload0 = b"ingrid-smode-ssip-usb-tx-data-proof!!";
        let cookie0 = 0xCAFE_0001u64;
        let rcpt0 = tokio::time::timeout(
            Duration::from_secs(15),
            client.send_usb_tx_data(32, payload0, cookie0, Some(Duration::from_secs(10))),
        )
        .await
        .expect("send_usb_tx_data timed out")
        .expect("send_usb_tx_data failed");
        let done0 = wait_ipc_event(
            &mut ipc,
            Duration::from_secs(30),
            "OP_EVT_USB_TX_DONE #0",
            |evt| {
                evt.usb_tx_done()
                    .is_some_and(|d| d.transfer_cookie == cookie0)
            },
        )
        .await
        .usb_tx_done()
        .unwrap();
        assert_eq!(done0.mbox_seq, rcpt0.mbox_seq);
        assert_eq!(done0.len, payload0.len() as u64);
        assert_eq!(done0.checksum, fnv1a_64(payload0));

        let hdr1 = m2s_check.read_header().unwrap();
        assert_eq!(hdr1.usb_tx_done_count, 1);
        assert_eq!(hdr1.last_usb_tx_cookie, cookie0);
        assert_eq!(hdr1.last_usb_tx_len, payload0.len() as u64);
        assert_eq!(hdr1.last_usb_tx_checksum, fnv1a_64(payload0));
        assert_eq!(hdr1.malformed_count, 0);

        // 3b. Malformed CMD_EVENT vectors: all must be ACKed by M-monitor and rejected with malformed_count++.
        let bad_events: &[(u32, u64, u64, u64)] = &[
            (0, 0, 16, 0xBAD0),                                           // zero event_id
            (u32::from(platform::M2S_EVENT_UART_RX), 0, 1, 0xBAD1),       // M-internal UART_RX rejected from HPS
            (0x0000_BEEF, 0, 16, 0xBAD2),                                 // unknown event_id
            (u32::from(platform::M2S_EVENT_USB_TX_DATA), 0, 0, 0xBAD3),   // zero len
            (u32::from(platform::M2S_EVENT_USB_TX_DATA), 800, 200, 0xBAD4), // offset + len > 896
            (
                u32::from(platform::M2S_EVENT_USB_TX_DATA),
                u64::MAX - 8,
                16,
                0xBAD5,
            ), // overflow wraparound
        ];
        for &(event_id, arg0, arg1, arg2) in bad_events {
            let _seq = tokio::time::timeout(
                Duration::from_secs(15),
                client.send_mailbox_event(event_id, arg0, arg1, arg2, Some(Duration::from_secs(10))),
            )
            .await
            .expect("send_mailbox_event timed out")
            .expect("send_mailbox_event failed");
        }
        // Issue a PING round-trip so the monitor has definitely ACKed every malformed doorbell.
        let _ = tokio::time::timeout(Duration::from_secs(15), client.ping())
            .await
            .expect("PING after malformed events timed out")
            .expect("PING after malformed events failed");
        let hdr_mal = m2s_check.read_header().unwrap();
        assert_eq!(
            hdr_mal.malformed_count,
            bad_events.len() as u64,
            "expected all {} malformed events counted, got {hdr_mal:?}",
            bad_events.len()
        );
        assert_eq!(
            hdr_mal.usb_tx_done_count, 1,
            "malformed events must never reach S-mode USB_TX_DATA handler"
        );

        // 3c. Queue wrap (> 16 slots): send 20 valid USB_TX_DATA events interleaved with IPC ECHO.
        for i in 0u64..20 {
            let msg = format!("wrap-usb-tx-slot-{i:02}-payload-bytes");
            let off = (i * 32) % 640;
            let cookie = 0x1000_0000 + i;
            let rcpt = tokio::time::timeout(
                Duration::from_secs(15),
                client.send_usb_tx_data(off, msg.as_bytes(), cookie, Some(Duration::from_secs(10))),
            )
            .await
            .expect("wrap send_usb_tx_data timed out")
            .expect("wrap send_usb_tx_data failed");
            if i % 5 == 0 {
                let echo_msg = format!("interleaved-ipc-{i}");
                let echoed = tokio::time::timeout(
                    Duration::from_secs(15),
                    client.echo(echo_msg.as_bytes()),
                )
                .await
                .expect("interleaved ECHO timed out")
                .expect("interleaved ECHO failed");
                assert_eq!(echoed, echo_msg.as_bytes());
            }
            let done = wait_ipc_event(
                &mut ipc,
                Duration::from_secs(30),
                "wrap OP_EVT_USB_TX_DONE",
                |evt| {
                    evt.usb_tx_done()
                        .is_some_and(|d| d.transfer_cookie == cookie)
                },
            )
            .await
            .usb_tx_done()
            .unwrap();
            assert_eq!(done.mbox_seq, rcpt.mbox_seq);
            assert_eq!(done.len, msg.len() as u64);
            assert_eq!(done.checksum, fnv1a_64(msg.as_bytes()));
        }

        let hdr_wrap = m2s_check.read_header().unwrap();
        assert_eq!(hdr_wrap.usb_tx_done_count, 21);
        assert!(hdr_wrap.prod_count >= 21);
        assert_eq!(hdr_wrap.cons_count, hdr_wrap.prod_count);
        assert_eq!(hdr_wrap.overflow_count, 0);
        assert!(hdr_wrap.ipc_doorbell_epoch >= 5);

        ipc.shutdown().await;
    });

    // 4. Full/overflow test: preempt S-mode with rapid M-mode MEI CMD_EVENT doorbells
    //    faster than S-mode can drain (> 16 slots), proving overflow_count > 0 without
    //    corrupting any of the 16 queued slots, followed by clean drain recovery.
    let mbox_direct = hps.open_mailbox(mailbox::DEVICE_NAME).unwrap();
    let bram_direct = hps.open_bram(&BramSelector::default()).unwrap();
    let m2s_direct = M2sEventQueue::from_bram(&bram_direct);
    let burst_payload = b"overflow-probe-fixed-buffer-bytes";
    let burst_checksum = m2s_direct.write_usb_tx_buf(0, burst_payload).unwrap();
    let before_burst = m2s_direct.read_header().unwrap();

    // Step tiny slices (400 ns = 20 core cycles) between doorbells so M-monitor
    // immediately preempts S-mode on every MEI and saturates the 16-slot ring.
    let seq_base = mbox_direct.doorbell_count().unwrap() + 1;
    let burst_total = 24u64;
    for (k, seq) in (0..burst_total).zip(seq_base..) {
        // Wait for M-monitor ACK (clears IRQ_STATUS.PENDING in ~40 cycles).
        for _ in 0..500 {
            if !mbox_direct.irq_status().unwrap().pending {
                break;
            }
            ctrl.step_ns(400).unwrap();
        }
        assert!(
            !mbox_direct.irq_status().unwrap().pending,
            "M-monitor did not ACK burst doorbell #{k}"
        );
        let sent = mbox_direct
            .try_send_event(
                u32::from(platform::M2S_EVENT_USB_TX_DATA),
                0,
                burst_payload.len() as u64,
                0x2000_0000 + k,
                seq,
            )
            .unwrap();
        assert!(sent, "doorbell unexpectedly busy on burst #{k}");
        ctrl.step_ns(400).unwrap();
    }

    // Now stop preempting and let S-mode drain every enqueued slot cleanly
    // (each USB_TX_DATA prints an ~85-char 115,200-baud UART log = ~7.4 ms/event,
    // so 16 queued slots take ~120 ms of simulated time).
    for _ in 0..1200 {
        let cur = m2s_direct.read_header().unwrap();
        if !mbox_direct.irq_status().unwrap().pending
            && cur.prod_count + cur.overflow_count >= before_burst.prod_count + burst_total
            && cur.cons_count == cur.prod_count
        {
            break;
        }
        ctrl.step_ns(250_000).unwrap();
    }
    let after_burst = m2s_direct.read_header().unwrap();
    assert!(
        after_burst.overflow_count > 0,
        "expected 24 rapid MEI doorbells to saturate 16-slot ring and increment overflow_count: before={before_burst:?}, after={after_burst:?}"
    );
    assert_eq!(
        after_burst.cons_count, after_burst.prod_count,
        "S-mode failed to drain all non-overflow slots cleanly: {after_burst:?}"
    );
    assert_eq!(
        (after_burst.prod_count - before_burst.prod_count) + after_burst.overflow_count,
        burst_total,
        "every burst doorbell must be either enqueued or counted in overflow_count: {after_burst:?}"
    );
    assert_eq!(after_burst.last_usb_tx_checksum, burst_checksum);
    let irq_final = mbox_direct.irq_status().unwrap();
    assert!(!irq_final.overrun, "mailbox reported unexpected OVERRUN");
    assert!(!irq_final.ack_error, "mailbox reported unexpected ACK_ERROR");

    // 5. Warm restart --auto-resume resets back to M-mode bootloader cleanly and boots payload.bin.
    let restart = hps
        .core_restart(&CoreRestartOptions {
            auto_resume: true,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(restart.epoch_after, restart.epoch_before + 1);
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    let m_boot = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            wait_mode: WaitMode::Irq,
            mode: BootMode::Machine,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(m_boot.status.result, CoreResult::Accepted);
    assert!(m_boot.evidence.unwrap().advancing);
    assert_eq!(ctrl.ddr_stats(false).unwrap().violation_count, 0);
}

#[test]
fn e2e_core_reboot_smode_to_smode_clears_stale_state_preserves_ddr_and_supports_no_stage() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn_with_args(
        &env,
        "core-reboot-smode",
        &["--ddr-wait-cycles", "2", "--ddr-read-latency", "3"],
    );
    let hps = &sim.hps;
    let ctrl = sim.control();
    let ddr_sel = DdrSelector::default();
    let bram_sel = BramSelector::default();
    let kernel_len = fs::metadata(&env.kernel).unwrap().len();

    // Write a DDR preservation canary near the top of 64 MiB DDR before any reboot.
    let canary_off = platform::DDR_SIZE - 0x1000;
    let canary_val = 0x55AA_1357_2468_BEEFu64;
    hps.ddr_write(&ddr_sel, canary_off, AccessWidth::W64, canary_val)
        .unwrap();

    // 0. Invalid boot range must fail BEFORE touching reset registers (epoch stays 0, core still held).
    let bad = hps
        .core_reboot(&CoreRebootOptions {
            payload: RebootPayloadSource::ReuseDdr { img_len: 64 },
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE + 2, // misaligned
            ..Default::default()
        })
        .unwrap_err();
    assert!(matches!(
        bad,
        HpsError::Boot(BootError::InvalidBootRange { .. })
    ));
    assert_eq!(hps.core_restart_status().unwrap().epoch, 0);
    assert!(hps.core_restart_status().unwrap().core_held);

    // 1. Reboot #1 directly from C_HELD into S-mode kernel.bin (stages DDR while core is held).
    let r1 = hps
        .core_reboot(&CoreRebootOptions {
            payload: RebootPayloadSource::StageFile(path_string(&env.kernel)),
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            mode: BootMode::Supervisor,
            wait_mode: WaitMode::Irq,
            timeout_ms: 5000,
            ..Default::default()
        })
        .unwrap();
    assert!(r1.staged_to_ddr);
    assert_eq!(r1.restart.epoch_before, 0);
    assert_eq!(r1.restart.epoch_after, 1);
    assert_eq!(r1.boot.status.result, CoreResult::Accepted);
    assert_eq!(r1.boot.seq, 1);

    // Wait for kernel #1 to finish startup, then intentionally leave stale state
    // (IPC v2 active, malformed event counted, USB_TX_DATA done, HPS_NOTIFY asserted).
    let smoke1 = hps
        .ipc_smoke(
            &bram_sel,
            mailbox::DEVICE_NAME,
            b"run1-echo",
            Some((0, b"run1-usb-tx", 0xAA01)),
            10_000,
        )
        .unwrap();
    assert_eq!(smoke1.echoed, b"run1-echo");
    assert_eq!(smoke1.m2s_after.usb_tx_done_count, 1);
    hps.mbox_send_event(mailbox::DEVICE_NAME, 0xDEAD, 0, 0, 0, None, 2000, true)
        .unwrap();
    assert_eq!(hps.m2s_status(&bram_sel).unwrap().malformed_count, 1);

    // 2. Reboot #2 (S-mode -> S-mode) with --no-stage (ReuseDdr: ZERO DDR writes!)
    //    while kernel #1 is actively running in DDR with stale mailbox/IPC/m2s state.
    let r2 = hps
        .core_reboot(&CoreRebootOptions {
            payload: RebootPayloadSource::ReuseDdr {
                img_len: kernel_len,
            },
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            mode: BootMode::Supervisor,
            wait_mode: WaitMode::Irq,
            timeout_ms: 5000,
            ..Default::default()
        })
        .unwrap();
    assert!(!r2.staged_to_ddr);
    assert_eq!(r2.restart.epoch_before, 1);
    assert_eq!(r2.restart.epoch_after, 2);
    assert_eq!(r2.boot.status.result, CoreResult::Accepted);
    assert_eq!(r2.boot.seq, 1, "mailbox doorbell_count must have soft-reset to 0");

    // DDR canary survived both reboots intact.
    assert_eq!(
        hps.ddr_read(&ddr_sel, canary_off, AccessWidth::W64, 1)
            .unwrap()[0]
            .value,
        canary_val
    );

    // Fresh S-mode kernel #2 starts with clean IPC v2 and clean m2s_events (zero leak from run #1).
    let smoke2 = hps
        .ipc_smoke(
            &bram_sel,
            mailbox::DEVICE_NAME,
            b"run2-fresh-echo",
            Some((16, b"run2-usb-tx-fresh", 0xBB02)),
            10_000,
        )
        .unwrap();
    assert_eq!(smoke2.echoed, b"run2-fresh-echo");
    assert_eq!(smoke2.m2s_after.malformed_count, 0);
    assert_eq!(smoke2.m2s_after.usb_tx_done_count, 1);
    assert_eq!(smoke2.m2s_after.last_usb_tx_cookie, 0xBB02);
    assert_eq!(
        smoke2.m2s_after.last_usb_tx_checksum,
        fnv1a_64(b"run2-usb-tx-fresh")
    );

    // 3. Reboot #3 (S-mode -> M-mode >128 KiB ddr-proof.bin) via core_reboot.
    let r3 = hps
        .core_reboot(&CoreRebootOptions {
            payload: RebootPayloadSource::StageFile(path_string(&env.ddr_proof)),
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            mode: BootMode::Machine,
            wait_mode: WaitMode::Irq,
            timeout_ms: 5000,
            ..Default::default()
        })
        .unwrap();
    assert!(r3.staged_to_ddr);
    assert_eq!(r3.restart.epoch_before, 2);
    assert_eq!(r3.restart.epoch_after, 3);
    assert_eq!(r3.boot.status.result, CoreResult::Accepted);

    // Confirm DDR canary still 100% preserved and zero DDR protocol violations.
    assert_eq!(
        hps.ddr_read(&ddr_sel, canary_off, AccessWidth::W64, 1)
            .unwrap()[0]
            .value,
        canary_val
    );
    assert_eq!(ctrl.ddr_stats(false).unwrap().violation_count, 0);
}

#[test]
fn e2e_opensbi_triple_stage_boot_plic_ipc_and_warm_reboot() {
    let Some(env) = require_sim_env() else {
        return;
    };
    assert!(
        env.opensbi_fw.is_file(),
        "missing OpenSBI image: {}",
        env.opensbi_fw.display()
    );
    assert!(
        env.opensbi_dtb.is_file(),
        "missing DTB image: {}",
        env.opensbi_dtb.display()
    );
    assert!(
        env.kernel_opensbi.is_file(),
        "missing OpenSBI kernel image: {}",
        env.kernel_opensbi.display()
    );

    let sim = RunningSim::spawn(&env, "opensbi-e2e");
    let hps = &sim.hps;
    let ctrl = sim.control();
    let bram_sel = BramSelector::default();
    let res_base = platform::RESULT_BASE as usize;

    // 1. Triple-stage boot from C_HELD:
    //    BRAM stage-0 -> OpenSBI fw_jump.bin @ 0x8000_0000
    //                 -> ingrid.dtb @ 0x801F_0000
    //                 -> S-mode Zig kernel-opensbi.bin @ 0x8020_0000.
    let r1 = hps
        .core_reboot(&CoreRebootOptions {
            payload: RebootPayloadSource::StageOpenSbiFiles {
                opensbi_path: path_string(&env.opensbi_fw),
                dtb_path: path_string(&env.opensbi_dtb),
                kernel_path: path_string(&env.kernel_opensbi),
                opensbi_addr: 0x8000_0000,
                dtb_addr: 0x801F_0000,
                kernel_addr: 0x8020_0000,
            },
            mode: BootMode::OpenSbi,
            wait_mode: WaitMode::Irq,
            timeout_ms: 5000,
            ..Default::default()
        })
        .unwrap();
    assert!(r1.staged_to_ddr);
    assert_eq!(r1.restart.epoch_before, 0);
    assert_eq!(r1.restart.epoch_after, 1);
    assert_eq!(r1.boot.status.result, CoreResult::Accepted);
    assert_eq!(r1.boot.seq, 1);

    // 2. Step simulation until OpenSBI finishes booting and Zig S-mode kernel
    //    publishes RESULT_MAGIC (INGRIDOK) + IPC v2 header (INGRIPC1).
    let transport = IpcTransport::new(
        hps.open_bram(&bram_sel).unwrap(),
        hps.open_mailbox(mailbox::DEVICE_NAME).unwrap(),
    );
    let mut uart_log = String::new();
    let mut ready = false;
    for _ in 0..2600 {
        ctrl.step_ns(500_000).unwrap();
        let chunk = ctrl.uart_take_tx(0).unwrap();
        if !chunk.is_empty() {
            uart_log.push_str(&String::from_utf8_lossy(&chunk));
        }
        let magic = transport.bram.mmio.read64(res_base).unwrap();
        assert!(
            magic != PANIC_MAGIC && magic != 0x494E_4752_4944_4552,
            "OpenSBI Zig kernel panicked during boot (magic=0x{magic:016x}); UART log:\n{uart_log}"
        );
        if transport.probe_kernel_version().ok() == Some(KernelIpcVersion::V2)
            && magic == platform::RESULT_MAGIC
        {
            ready = true;
            break;
        }
    }
    // Drain any trailing READY banner bytes.
    for _ in 0..10 {
        ctrl.step_ns(500_000).unwrap();
        let tail = ctrl.uart_take_tx(0).unwrap();
        if !tail.is_empty() {
            uart_log.push_str(&String::from_utf8_lossy(&tail));
        }
    }

    eprintln!("=== OpenSBI -> Zig Kernel UART Log ===\n{uart_log}\n======================================");

    assert!(
        ready,
        "OpenSBI Zig kernel never reached READY (result_magic=0x{:016x}, status={:?}, ra=0x{:x}, sp=0x{:x}, a0=0x{:x}, a1=0x{:x}, s0=0x{:x}, t0=0x{:x}); UART log:\n{uart_log}",
        transport.bram.mmio.read64(res_base).unwrap(),
        hps.core_restart_status(),
        ctrl.dbg_read_reg(1).unwrap_or(0),
        ctrl.dbg_read_reg(2).unwrap_or(0),
        ctrl.dbg_read_reg(10).unwrap_or(0),
        ctrl.dbg_read_reg(11).unwrap_or(0),
        ctrl.dbg_read_reg(8).unwrap_or(0),
        ctrl.dbg_read_reg(5).unwrap_or(0),
    );
    assert!(
        uart_log.contains("OpenSBI"),
        "expected OpenSBI boot banner in UART log:\n{uart_log}"
    );
    assert!(
        uart_log.contains("INGRID KERNEL OPENSBI S-MODE\r\n"),
        "expected Zig DBCN early banner with clean CRLF in UART log:\n{uart_log}"
    );
    assert!(
        !uart_log.contains("\r\r\n"),
        "unexpected double-CR (\\r\\r\\n) in OpenSBI/DBCN UART log:\n{uart_log:?}"
    );
    assert!(
        uart_log.contains("ext[dbcn=1 time=1 srst=1]"),
        "expected SBI v2.0 DBCN/TIME/SRST probe in UART log:\n{uart_log}"
    );
    assert!(
        uart_log.contains("plic=0xc000000(ndev=4) uart=0x20100(irq=2) mbox=0x20000(irq=1)"),
        "expected FDT peripheral/IRQ discovery in UART log:\n{uart_log}"
    );
    assert!(
        uart_log.contains("frame_alloc total=16384"),
        "expected frame_alloc stats in UART log:\n{uart_log}"
    );
    assert!(
        uart_log.contains("sv39=on satp=0x80000000"),
        "expected live Sv39 activation ('sv39=on satp=0x80000000...') in UART log:\n{uart_log}"
    );
    assert!(
        uart_log.contains("ctx=1 thresh=0 enabled_irqs=[1,2]"),
        "expected PLIC Context 1 S-mode init in UART log:\n{uart_log}"
    );
    assert!(
        uart_log.contains("opensbi_timer=ok"),
        "expected OpenSBI TIME/STIP self-test in UART log:\n{uart_log}"
    );
    assert!(
        uart_log.contains("READY hart=0"),
        "expected READY log line in UART log:\n{uart_log}"
    );

    // 3. Exercise direct S-mode PLIC SEIP mailbox doorbell -> IPC v2 echo!
    let waiter = SimAsyncIrqWaiter::from_backend(&sim.backend).unwrap();
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    rt.block_on(async {
        let ipc = spawn_ipc_driver(
            transport,
            waiter,
            Arc::new(BuiltInHostHandler),
            AsyncIpcOptions {
                default_request_timeout: Duration::from_secs(10),
                irq_wait_slice: Duration::from_millis(100),
                poll_interval: Duration::from_millis(1),
                command_channel_capacity: 32,
                event_channel_capacity: 128,
            },
        );
        let client = ipc.client();
        let echoed = client
            .echo(b"opensbi-plic-seip-hello")
            .await
            .expect("IPC v2 echo via S-mode PLIC SEIP failed");
        assert_eq!(echoed, b"opensbi-plic-seip-hello");
        ipc.shutdown().await;
    });

    // 4. Exercise direct S-mode PLIC SEIP UART RX interrupt!
    ctrl.uart_push_rx(b"Z").unwrap();
    let mut rx_seen = false;
    for _ in 0..80 {
        ctrl.step_ns(500_000).unwrap();
        let chunk = ctrl.uart_take_tx(0).unwrap();
        if !chunk.is_empty() {
            uart_log.push_str(&String::from_utf8_lossy(&chunk));
        }
        if uart_log.contains("uart rx=0x5a count=1") {
            rx_seen = true;
            break;
        }
    }
    assert!(
        rx_seen,
        "expected S-mode PLIC SEIP UART RX log ('uart rx=0x5a count=1'); UART log:\n{uart_log}"
    );

    // 5. Repeatable warm reboot back into OpenSBI + S-mode Zig kernel!
    let r2 = hps
        .core_reboot(&CoreRebootOptions {
            payload: RebootPayloadSource::StageOpenSbiFiles {
                opensbi_path: path_string(&env.opensbi_fw),
                dtb_path: path_string(&env.opensbi_dtb),
                kernel_path: path_string(&env.kernel_opensbi),
                opensbi_addr: 0x8000_0000,
                dtb_addr: 0x801F_0000,
                kernel_addr: 0x8020_0000,
            },
            mode: BootMode::OpenSbi,
            wait_mode: WaitMode::Irq,
            timeout_ms: 5000,
            ..Default::default()
        })
        .unwrap();
    assert!(r2.staged_to_ddr);
    assert_eq!(r2.restart.epoch_before, 1);
    assert_eq!(r2.restart.epoch_after, 2);
    assert_eq!(r2.boot.status.result, CoreResult::Accepted);
    assert_eq!(r2.boot.seq, 1);

    let transport2 = IpcTransport::new(
        hps.open_bram(&bram_sel).unwrap(),
        hps.open_mailbox(mailbox::DEVICE_NAME).unwrap(),
    );
    let mut uart_log2 = String::new();
    let mut ready2 = false;
    for _ in 0..2600 {
        ctrl.step_ns(500_000).unwrap();
        let chunk = ctrl.uart_take_tx(0).unwrap();
        if !chunk.is_empty() {
            uart_log2.push_str(&String::from_utf8_lossy(&chunk));
        }
        let magic = transport2.bram.mmio.read64(res_base).unwrap();
        assert!(
            magic != PANIC_MAGIC && magic != 0x494E_4752_4944_4552,
            "warm-rebooted OpenSBI kernel panicked (magic=0x{magic:016x}):\n{uart_log2}"
        );
        if transport2.probe_kernel_version().ok() == Some(KernelIpcVersion::V2)
            && magic == platform::RESULT_MAGIC
        {
            ready2 = true;
            break;
        }
    }
    assert!(
        ready2,
        "warm-rebooted OpenSBI kernel never reached READY:\n{uart_log2}"
    );
    assert!(uart_log2.contains("OpenSBI"));
    assert!(uart_log2.contains("INGRID KERNEL OPENSBI S-MODE"));
    assert!(
        uart_log2.contains("sv39=on satp=0x80000000"),
        "expected live Sv39 activation after warm reboot:\n{uart_log2}"
    );

    let waiter2 = SimAsyncIrqWaiter::from_backend(&sim.backend).unwrap();
    rt.block_on(async {
        let ipc2 = spawn_ipc_driver(
            transport2,
            waiter2,
            Arc::new(BuiltInHostHandler),
            AsyncIpcOptions {
                default_request_timeout: Duration::from_secs(10),
                irq_wait_slice: Duration::from_millis(100),
                poll_interval: Duration::from_millis(1),
                command_channel_capacity: 32,
                event_channel_capacity: 128,
            },
        );
        let client2 = ipc2.client();
        let echoed2 = client2
            .echo(b"opensbi-reboot-ok")
            .await
            .expect("IPC v2 echo after OpenSBI warm reboot failed");
        assert_eq!(echoed2, b"opensbi-reboot-ok");
        ipc2.shutdown().await;
    });
    assert_eq!(ctrl.ddr_stats(false).unwrap().violation_count, 0);
}

fn rv_addi(rd: u32, rs1: u32, imm12: i32) -> u32 {
    (((imm12 as u32) & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | ((rd & 0x1F) << 7) | 0x13
}

fn rv_ori(rd: u32, rs1: u32, imm12: i32) -> u32 {
    (((imm12 as u32) & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | (6 << 12) | ((rd & 0x1F) << 7) | 0x13
}

fn rv_slli(rd: u32, rs1: u32, shamt: u32) -> u32 {
    ((shamt & 0x3F) << 20) | ((rs1 & 0x1F) << 15) | (1 << 12) | ((rd & 0x1F) << 7) | 0x13
}

fn rv_ld(rd: u32, rs1: u32, imm12: i32) -> u32 {
    (((imm12 as u32) & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | (3 << 12) | ((rd & 0x1F) << 7) | 0x03
}

fn rv_store(funct3: u32, rs2: u32, rs1: u32, imm12: i32) -> u32 {
    let u = (imm12 as u32) & 0xFFF;
    ((u >> 5) << 25)
        | ((rs2 & 0x1F) << 20)
        | ((rs1 & 0x1F) << 15)
        | ((funct3 & 0x7) << 12)
        | ((u & 0x1F) << 7)
        | 0x23
}

fn rv_li_u64(out: &mut Vec<u32>, rd: u32, val: u64) {
    out.push(rv_addi(rd, 0, ((val >> 55) & 0x1FF) as i32));
    for shift in [44u32, 33, 22, 11, 0] {
        out.push(rv_slli(rd, rd, 11));
        let chunk = ((val >> shift) & 0x7FF) as i32;
        if chunk != 0 {
            out.push(rv_ori(rd, rd, chunk));
        }
    }
}

fn pack_rv_words(words: &[u32]) -> Vec<u8> {
    let mut bytes = Vec::with_capacity(words.len() * 4);
    for &w in words {
        bytes.extend_from_slice(&w.to_le_bytes());
    }
    bytes
}

#[test]
fn e2e_hdmi_video_pattern_mmio_cell_ram_and_warm_restart_preservation() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "hdmi-e2e");
    let hps = &sim.hps;
    let ctrl = sim.control();
    let bram_sel = BramSelector::default();

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Scratch area inside uncached shared BRAM (`0x4200..0x42FF`) for probe outputs.
    const OUT_BASE: u64 = 0x4200;
    const FB_WORD0_INIT: u64 = 0x4D44_3C43_2F42_1E41;
    const FB_WORD0_EXPECTED: u64 = 0x4D44_995A_2F42_7E41;
    const FB_WORD_TOP: u64 = 0xCAFE_BABE_1234_5678;
    // Default power-on 'A' (0x41) rows 0..7 packed little-endian (`pybuild/hdmi_font.py`).
    const FONT_A_DEFAULT_LO: u64 = 0xFE_C6_C6_6C_38_10_00_00;
    const FONT_A_CUSTOM_LO_INIT: u64 = 0x3C_C3_0F_F0_55_AA_81_FF;
    const FONT_A_CUSTOM_LO_PATCHED: u64 = 0x3C_C3_0F_F0_55_99_81_FF;
    const FONT_A_OFFSET: i32 = 0x41 * 16;

    // Probe 1: inspect power-on HDMI CSR defaults (video pattern generator active),
    // exercise 32 KiB Cell Framebuffer RAM and 4 KiB Video Font RAM byte enables
    // (sd/sh/sb), reconfigure display CSRs + palette + IRQ_ENABLE, commit, and
    // publish RESULT_MAGIC.
    let mut p1: Vec<u32> = Vec::new();
    rv_li_u64(&mut p1, 10, platform::HDMI_CTRL_BASE); // x10 = 0x20400
    rv_li_u64(&mut p1, 11, platform::HDMI_FB_BASE); // x11 = 0x28000
    rv_li_u64(&mut p1, 12, OUT_BASE); // x12 = 0x4200
    rv_li_u64(&mut p1, 13, platform::RESULT_BASE); // x13 = 0x4040
    rv_li_u64(&mut p1, 15, platform::HDMI_FONT_BASE); // x15 = 0x24000

    // Capture reset CSR state: ID, CAPS, GEOMETRY, CTRL, STATUS, PALETTE[0], PALETTE[15].
    for (idx, reg_off) in [0x00, 0x08, 0x10, 0x18, 0x48, 0x80, 0xF8]
        .into_iter()
        .enumerate()
    {
        p1.push(rv_ld(5, 10, reg_off));
        p1.push(rv_store(3, 5, 12, (idx * 8) as i32));
    }

    // Exercise 32 KiB Cell Framebuffer RAM (64-bit sd, 16-bit sh, 8-bit sb, and top word 0x7FF8).
    rv_li_u64(&mut p1, 6, FB_WORD0_INIT);
    p1.push(rv_store(3, 6, 11, 0)); // sd word0 @ 0x28000
    rv_li_u64(&mut p1, 6, 0x995A);
    p1.push(rv_store(1, 6, 11, 4)); // sh cell 2 @ 0x28004
    rv_li_u64(&mut p1, 6, 0x7E);
    p1.push(rv_store(0, 6, 11, 1)); // sb cell 0 attr @ 0x28001
    p1.push(rv_ld(5, 11, 0));
    p1.push(rv_store(3, 5, 12, 7 * 8)); // OUT[7] = FB[0]

    rv_li_u64(&mut p1, 14, platform::HDMI_FB_BASE + platform::HDMI_FB_SPAN - 8);
    rv_li_u64(&mut p1, 6, FB_WORD_TOP);
    p1.push(rv_store(3, 6, 14, 0)); // sd top word @ 0x2FFF8
    p1.push(rv_ld(5, 14, 0));
    p1.push(rv_store(3, 5, 12, 8 * 8)); // OUT[8] = FB[0x7FF8]

    // Exercise 4 KiB Video Font RAM: read power-on default 'A', overwrite with custom bitmap
    // via 64-bit `sd` + partial byte `sb`, and read back.
    p1.push(rv_ld(5, 15, FONT_A_OFFSET));
    p1.push(rv_store(3, 5, 12, 9 * 8)); // OUT[9] = default 'A' rows 0..7
    rv_li_u64(&mut p1, 6, FONT_A_CUSTOM_LO_INIT);
    p1.push(rv_store(3, 6, 15, FONT_A_OFFSET)); // sd custom 'A' @ 0x24410
    rv_li_u64(&mut p1, 6, 0x99);
    p1.push(rv_store(0, 6, 15, FONT_A_OFFSET + 2)); // sb row 2 patch @ 0x24412
    p1.push(rv_ld(5, 15, FONT_A_OFFSET));
    p1.push(rv_store(3, 5, 12, 10 * 8)); // OUT[10] = patched custom 'A' rows 0..7

    // Reconfigure HDMI CSRs (clear TEST_PATTERN, set HDMI_MODE, scroll, cursor, border, palette[4], IRQ_ENABLE),
    // switch output mode to 480p60 (preset 1 -> 80x30 dynamic GEOMETRY), and exercise the
    // `hdmi_pll_reconfig` Avalon-MM slave (`0x20600`) with 480p60 Fractional-N PLL parameters.
    rv_li_u64(&mut p1, 6, 0x25); // ENABLE=1, AUTO_COMMIT=1, TEST_PATTERN=0, HDMI_MODE=1
    p1.push(rv_store(3, 6, 10, 0x18));
    rv_li_u64(&mut p1, 6, 13);
    p1.push(rv_store(3, 6, 10, 0x20)); // SCROLL_ROW = 13
    rv_li_u64(&mut p1, 6, (22 << 8) | 77);
    p1.push(rv_store(3, 6, 10, 0x28)); // CURSOR_POS = (row=22, col=77)
    rv_li_u64(&mut p1, 6, 0x112233);
    p1.push(rv_store(3, 6, 10, 0x38)); // BORDER_RGB
    rv_li_u64(&mut p1, 6, 0xDEADBE);
    p1.push(rv_store(3, 6, 10, 0x80 + 4 * 8)); // PALETTE[4]
    rv_li_u64(&mut p1, 6, 0x07);
    p1.push(rv_store(3, 6, 10, 0x58)); // IRQ_ENABLE = all 3 bits

    // Switch to Preset 1 (480p60: 640x480, 80x30, -H/-V, 4:3, VIC 1) and record dynamic GEOMETRY.
    rv_li_u64(&mut p1, 6, platform::HDMI_MODE_480P60_ID);
    p1.push(rv_store(3, 6, 10, platform::HDMI_MODE_PRESET as i32));
    p1.push(rv_ld(5, 10, 0x10));
    p1.push(rv_store(3, 5, 12, 11 * 8)); // OUT[11] = 480p60 GEOMETRY

    // Exercise `hdmi_pll_reconfig` (`0x20600`) with 32-bit stores/loads (`sw`/`lw`):
    //   MODE=1 (polling), N, M, C, DSM_K, START=1, then spin until STATUS[0]==1.
    rv_li_u64(&mut p1, 16, platform::HDMI_PLL_BASE);
    rv_li_u64(&mut p1, 6, 1);
    p1.push(rv_store(2, 6, 16, platform::HDMI_PLL_MODE as i32));
    rv_li_u64(&mut p1, 6, platform::HDMI_MODE_480P60_PLL_N as u64);
    p1.push(rv_store(2, 6, 16, platform::HDMI_PLL_N_COUNTER as i32));
    rv_li_u64(&mut p1, 6, platform::HDMI_MODE_480P60_PLL_M as u64);
    p1.push(rv_store(2, 6, 16, platform::HDMI_PLL_M_COUNTER as i32));
    rv_li_u64(&mut p1, 6, platform::HDMI_MODE_480P60_PLL_C as u64);
    p1.push(rv_store(2, 6, 16, platform::HDMI_PLL_C_COUNTER as i32));
    rv_li_u64(&mut p1, 6, platform::HDMI_MODE_480P60_PLL_K as u64);
    p1.push(rv_store(2, 6, 16, platform::HDMI_PLL_DSM_K as i32));
    rv_li_u64(&mut p1, 6, 1);
    p1.push(rv_store(2, 6, 16, platform::HDMI_PLL_START as i32));
    // Poll `PLL_STATUS[0] == 1` (behavioral relock completes in 6 cycles).
    // lwu x5, 0x04(x16); andi x5, x5, 1; beq x5, x0, -8
    p1.push((0x04u32 << 20) | (16u32 << 15) | (6u32 << 12) | (5u32 << 7) | 0x03); // lwu x5, 4(x16)
    p1.push((1u32 << 20) | (5u32 << 15) | (7u32 << 12) | (5u32 << 7) | 0x13); // andi x5, x5, 1
    p1.push(0xFE02_8CE3); // beq x5, x0, -8
    // Read back programmed PLL_K (`0x1C`) into OUT[12].
    p1.push((0x1Cu32 << 20) | (16u32 << 15) | (6u32 << 12) | (5u32 << 7) | 0x03); // lwu x5, 0x1c(x16)
    p1.push(rv_store(3, 5, 12, 12 * 8));

    rv_li_u64(&mut p1, 6, 0x03);
    p1.push(rv_store(3, 6, 10, 0x40)); // COMMIT.LATCH | COMMIT.I2C_REINIT

    // Publish RESULT.counter = 1 and RESULT.magic = INGRIDOK, then park in WFI.
    rv_li_u64(&mut p1, 6, 1);
    p1.push(rv_store(3, 6, 13, 8));
    rv_li_u64(&mut p1, 6, platform::RESULT_MAGIC);
    p1.push(rv_store(3, 6, 13, 0));
    p1.push(0x1050_0073); // wfi
    p1.push(0x0000_006F); // jal x0, 0

    let pid = std::process::id();
    let seq = SOCKET_SEQ.fetch_add(1, Ordering::Relaxed);
    let p1_path = env::temp_dir().join(format!("ingrid-hdmi-p1-{pid}-{seq}.bin"));
    fs::write(&p1_path, pack_rv_words(&p1)).unwrap();

    let boot1 = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&p1_path),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap();
    let _ = fs::remove_file(&p1_path);
    assert_eq!(boot1.status.result, CoreResult::Accepted);

    let bram = hps.open_bram(&bram_sel).unwrap();
    let mut p1_done = false;
    for _ in 0..40 {
        if bram.result_area().unwrap().magic == platform::RESULT_MAGIC {
            p1_done = true;
            break;
        }
        ctrl.step_ns(100_000).unwrap();
    }
    assert!(p1_done, "HDMI Probe 1 did not publish RESULT_MAGIC");

    let out = OUT_BASE as usize;
    assert_eq!(bram.mmio.read64(out).unwrap(), platform::HDMI_ID_VALUE);
    assert_eq!(
        bram.mmio.read64(out + 8).unwrap(),
        platform::HDMI_CAPS_VALUE
    );
    assert_eq!(
        bram.mmio.read64(out + 16).unwrap(),
        platform::HDMI_GEOMETRY_VALUE
    );
    assert_eq!(
        bram.mmio.read64(out + 24).unwrap(),
        0x0D,
        "expected power-on CTRL = ENABLE|AUTO_COMMIT|TEST_PATTERN (0x0D)"
    );
    let status = bram.mmio.read64(out + 32).unwrap();
    assert_ne!(
        status & (1 << 5),
        0,
        "expected HDMI STATUS.PLL_LOCKED=1 from live 74.25 MHz clk_pix, got 0x{status:x}"
    );
    assert_eq!(bram.mmio.read64(out + 40).unwrap(), 0x000000);
    assert_eq!(bram.mmio.read64(out + 48).unwrap(), 0xFFFFFF);
    assert_eq!(bram.mmio.read64(out + 56).unwrap(), FB_WORD0_EXPECTED);
    assert_eq!(bram.mmio.read64(out + 64).unwrap(), FB_WORD_TOP);
    assert_eq!(bram.mmio.read64(out + 72).unwrap(), FONT_A_DEFAULT_LO);
    assert_eq!(bram.mmio.read64(out + 80).unwrap(), FONT_A_CUSTOM_LO_PATCHED);
    assert_eq!(
        bram.mmio.read64(out + 88).unwrap(),
        (64u64 << 48) | (256u64 << 32) | (30u64 << 16) | 80u64,
        "expected dynamic GEOMETRY = 80x30 after MODE_PRESET=1 (480p60)"
    );
    assert_eq!(
        bram.mmio.read64(out + 96).unwrap(),
        platform::HDMI_MODE_480P60_PLL_K as u64,
        "expected hdmi_pll_reconfig DSM_K readback to match 480p60"
    );

    // Warm core restart exercises the 7th low-bus barrier (INGRID_BARRIER_ADDR_HDMI)
    // and hdmi_soft_rst (which must preserve display CSRs + 32 KiB Cell RAM while
    // clearing IRQ_ENABLE and IRQ_PENDING).
    let restarted = hps
        .core_restart(&CoreRestartOptions {
            auto_resume: true,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(restarted.epoch_after, 1);
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Clear RESULT.magic before Probe 2.
    bram.mmio.write64(platform::RESULT_BASE as usize, 0).unwrap();

    // Probe 2: read back HDMI CSRs, IRQ regs, and Cell RAM after warm restart.
    let mut p2: Vec<u32> = Vec::new();
    rv_li_u64(&mut p2, 10, platform::HDMI_CTRL_BASE);
    rv_li_u64(&mut p2, 11, platform::HDMI_FB_BASE);
    rv_li_u64(&mut p2, 12, OUT_BASE + 0x80);
    rv_li_u64(&mut p2, 13, platform::RESULT_BASE);
    rv_li_u64(&mut p2, 14, platform::HDMI_FB_BASE + platform::HDMI_FB_SPAN - 8);
    rv_li_u64(&mut p2, 15, platform::HDMI_FONT_BASE);

    for (idx, reg_off) in [0x18, 0x20, 0x28, 0x38, 0x80 + 4 * 8, 0x58, 0x60, 0x118]
        .into_iter()
        .enumerate()
    {
        p2.push(rv_ld(5, 10, reg_off));
        p2.push(rv_store(3, 5, 12, (idx * 8) as i32));
    }
    p2.push(rv_ld(5, 11, 0));
    p2.push(rv_store(3, 5, 12, 8 * 8));
    p2.push(rv_ld(5, 14, 0));
    p2.push(rv_store(3, 5, 12, 9 * 8));
    p2.push(rv_ld(5, 15, FONT_A_OFFSET));
    p2.push(rv_store(3, 5, 12, 10 * 8));

    rv_li_u64(&mut p2, 6, 2);
    p2.push(rv_store(3, 6, 13, 8));
    rv_li_u64(&mut p2, 6, platform::RESULT_MAGIC);
    p2.push(rv_store(3, 6, 13, 0));
    p2.push(0x1050_0073); // wfi
    p2.push(0x0000_006F); // jal x0, 0

    let p2_path = env::temp_dir().join(format!("ingrid-hdmi-p2-{pid}-{seq}.bin"));
    fs::write(&p2_path, pack_rv_words(&p2)).unwrap();

    let boot2 = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&p2_path),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap();
    let _ = fs::remove_file(&p2_path);
    assert_eq!(boot2.status.result, CoreResult::Accepted);

    let mut p2_done = false;
    for _ in 0..40 {
        if bram.result_area().unwrap().magic == platform::RESULT_MAGIC {
            p2_done = true;
            break;
        }
        ctrl.step_ns(100_000).unwrap();
    }
    assert!(p2_done, "HDMI Probe 2 did not publish RESULT_MAGIC");

    let out2 = (OUT_BASE + 0x80) as usize;
    assert_eq!(bram.mmio.read64(out2).unwrap(), 0x25); // CTRL preserved
    assert_eq!(bram.mmio.read64(out2 + 8).unwrap(), 13); // SCROLL_ROW preserved
    assert_eq!(bram.mmio.read64(out2 + 16).unwrap(), (22 << 8) | 77); // CURSOR_POS preserved
    assert_eq!(bram.mmio.read64(out2 + 24).unwrap(), 0x112233); // BORDER_RGB preserved
    assert_eq!(bram.mmio.read64(out2 + 32).unwrap(), 0xDEADBE); // PALETTE[4] preserved
    assert_eq!(bram.mmio.read64(out2 + 40).unwrap(), 0); // IRQ_ENABLE cleared on soft_rst
    assert_eq!(bram.mmio.read64(out2 + 48).unwrap(), 0); // IRQ_PENDING cleared on soft_rst
    assert_eq!(bram.mmio.read64(out2 + 56).unwrap(), platform::HDMI_MODE_480P60_ID); // MODE_PRESET preserved
    assert_eq!(bram.mmio.read64(out2 + 64).unwrap(), FB_WORD0_EXPECTED); // Cell RAM preserved
    assert_eq!(bram.mmio.read64(out2 + 72).unwrap(), FB_WORD_TOP); // Cell RAM top preserved
    assert_eq!(bram.mmio.read64(out2 + 80).unwrap(), FONT_A_CUSTOM_LO_PATCHED); // Font RAM preserved

    let cache_st = hps.cache_status(cache_ctrl::DEVICE_NAME).unwrap();
    assert!(!cache_st.has_errors(), "unexpected cache_ctrl errors: {cache_st:?}");
    assert_eq!(ctrl.ddr_stats(false).unwrap().violation_count, 0);
}

fn rv_andi(rd: u32, rs1: u32, imm12: i32) -> u32 {
    (((imm12 as u32) & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | (7 << 12) | ((rd & 0x1F) << 7) | 0x13
}

fn rv_auipc(rd: u32, imm20: u32) -> u32 {
    ((imm20 & 0xFFFFF) << 12) | ((rd & 0x1F) << 7) | 0x17
}

fn rv_csrrw(rd: u32, csr: u32, rs1: u32) -> u32 {
    ((csr & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | (1 << 12) | ((rd & 0x1F) << 7) | 0x73
}

fn rv_csrrs(rd: u32, csr: u32, rs1: u32) -> u32 {
    ((csr & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | (2 << 12) | ((rd & 0x1F) << 7) | 0x73
}

fn rv_csrrc(rd: u32, csr: u32, rs1: u32) -> u32 {
    ((csr & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | (3 << 12) | ((rd & 0x1F) << 7) | 0x73
}

fn rv_csrrsi(rd: u32, csr: u32, zimm5: u32) -> u32 {
    ((csr & 0xFFF) << 20) | ((zimm5 & 0x1F) << 15) | (6 << 12) | ((rd & 0x1F) << 7) | 0x73
}

fn rv_blt(rs1: u32, rs2: u32, off_bytes: i32) -> u32 {
    let u = off_bytes as u32;
    (((u >> 12) & 1) << 31)
        | (((u >> 5) & 0x3F) << 25)
        | ((rs2 & 0x1F) << 20)
        | ((rs1 & 0x1F) << 15)
        | (4 << 12)
        | (((u >> 1) & 0xF) << 8)
        | (((u >> 11) & 1) << 7)
        | 0x63
}

#[test]
fn e2e_sstc_and_svpbmt_smode_lockstep() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "sstc-svpbmt-e2e");
    let hps = &sim.hps;
    let ctrl = sim.control();
    let bram_sel = BramSelector::default();
    let ddr_sel = DdrSelector::default();

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Scratch area inside uncached shared BRAM (`0x4200..0x427F`).
    const OUT_BASE: u64 = 0x4200;
    // Sv39 3-level page tables staged in DDR3 (`0x8020_0000..0x8020_2FFF`).
    const PT_L2_PA: u64 = 0x8020_0000;
    const PT_L1_PA: u64 = 0x8020_1000;
    const PT_L0_PA: u64 = 0x8020_2000;
    const VA_NC: u64 = 0x4000_0000;
    const VA_IO: u64 = 0x4000_1000;
    const VA_RSVD: u64 = 0x4000_2000;
    const PA_NC: u64 = 0x8010_0000;
    const PA_IO: u64 = 0x8010_1000;
    const PA_RSVD: u64 = 0x8010_2000;
    const VAL_NC: u64 = 0x1122_3344_5566_7788;
    const VAL_IO: u64 = 0xAABB_CCDD_EEFF_0011;

    // Pre-populate zeroed L2/L1/L0 Sv39 page tables in DDR3 via HPS.
    let ddr = hps.open_ddr(&ddr_sel).unwrap();
    let mut pt_pages = vec![0u8; 3 * 4096];
    let put_pte = |buf: &mut [u8], page_idx: usize, entry_idx: usize, val: u64| {
        let off = page_idx * 4096 + entry_idx * 8;
        buf[off..off + 8].copy_from_slice(&val.to_le_bytes());
    };
    // L2[0]: 1 GiB gigapage VA 0x0000_0000 -> PA 0x0000_0000 (BRAM/MMIO, PMA)
    put_pte(&mut pt_pages, 0, 0, 0xCF);
    // L2[1]: non-leaf -> L1 PT (VA 0x4000_0000..0x7FFF_FFFF)
    put_pte(&mut pt_pages, 0, 1, ((PT_L1_PA >> 12) << 10) | 0x01);
    // L2[2]: 1 GiB gigapage VA 0x8000_0000 -> PA 0x8000_0000 (DDR3, PMA)
    put_pte(&mut pt_pages, 0, 2, ((0x8000_0000u64 >> 12) << 10) | 0xCF);
    // L1[0]: non-leaf -> L0 PT (VA 0x4000_0000..0x401F_FFFF)
    put_pte(&mut pt_pages, 1, 0, ((PT_L0_PA >> 12) << 10) | 0x01);
    // L0[0]: 4 KiB leaf -> PA_NC with PBMT=1 (Non-Cacheable)
    put_pte(&mut pt_pages, 2, 0, (1u64 << 61) | ((PA_NC >> 12) << 10) | 0xC7);
    // L0[1]: 4 KiB leaf -> PA_IO with PBMT=2 (Strongly-Ordered I/O)
    put_pte(&mut pt_pages, 2, 1, (2u64 << 61) | ((PA_IO >> 12) << 10) | 0xC7);
    // L0[2]: 4 KiB leaf -> PA_RSVD with PBMT=3 (Reserved -> Load Page Fault)
    put_pte(&mut pt_pages, 2, 2, (3u64 << 61) | ((PA_RSVD >> 12) << 10) | 0xC7);
    ddr.mmio
        .write_bytes((PT_L2_PA - platform::DDR_CORE_BASE) as usize, &pt_pages)
        .unwrap();

    // Assemble a position-independent M-mode -> S-mode Sv39 + Svpbmt + Sstc payload.
    let mut p: Vec<u32> = Vec::new();
    rv_li_u64(&mut p, 12, OUT_BASE); // x12 = 0x4200 (BRAM scratch output)
    rv_li_u64(&mut p, 13, platform::RESULT_BASE); // x13 = 0x4040

    // PMP0 NAPOT all 4 GiB RWX so S-mode can access BRAM/DDR/MMIO.
    rv_li_u64(&mut p, 5, 0x1FFF_FFFF);
    p.push(rv_csrrw(0, 0x3B0, 5)); // pmpaddr0
    rv_li_u64(&mut p, 5, 0x1F);
    p.push(rv_csrrw(0, 0x3A0, 5)); // pmpcfg0

    // Delegate exceptions (incl. Load Page Fault 13) and S-mode IRQs (incl. STIP 5).
    rv_li_u64(&mut p, 5, 0xB3FF);
    p.push(rv_csrrw(0, 0x302, 5)); // medeleg
    rv_li_u64(&mut p, 5, 0x0222);
    p.push(rv_csrrw(0, 0x303, 5)); // mideleg
    rv_li_u64(&mut p, 5, 0x7);
    p.push(rv_csrrw(0, 0x306, 5)); // mcounteren (CY|TM|IR)

    // Enable menvcfg STCE[63]|PBMTE[62]|CBZE[7]|CBCFE[6]|CBIE[5:4]=11 plus FIOM[0] (must WARL-clear).
    rv_li_u64(&mut p, 5, 0xC000_0000_0000_00F1);
    p.push(rv_csrrw(0, 0x30A, 5)); // menvcfg
    p.push(rv_csrrs(5, 0x30A, 0)); // readback menvcfg
    p.push(rv_store(3, 5, 12, 0)); // OUT[0] = menvcfg

    // Verify Sstc RO mip.STIP while STCE=1 and stimecmp = max.
    p.push(rv_addi(5, 0, -1));
    p.push(rv_csrrw(0, 0x14D, 5)); // stimecmp = 0xFFFF_FFFF_FFFF_FFFF
    p.push(rv_addi(5, 0, 0x20));
    p.push(rv_csrrs(0, 0x344, 5)); // csrs mip, STIP (must be ignored!)
    p.push(rv_csrrs(5, 0x344, 0)); // csrr mip
    p.push(rv_andi(5, 5, 0x20));
    p.push(rv_store(3, 5, 12, 8)); // OUT[1] = mip & STIP (must be 0)

    // Set stvec = trap_handler (patched below) and mepc = s_mode_entry (patched below).
    let stvec_auipc_idx = p.len();
    p.push(rv_auipc(5, 0));
    let stvec_addi_idx = p.len();
    p.push(rv_addi(5, 5, 0)); // patched with (trap_handler - stvec_auipc) * 4
    p.push(rv_csrrw(0, 0x105, 5)); // stvec = trap_handler (direct mode)

    let mepc_auipc_idx = p.len();
    p.push(rv_auipc(6, 0));
    let mepc_addi_idx = p.len();
    p.push(rv_addi(6, 6, 0)); // patched with (s_mode_entry - mepc_auipc) * 4
    p.push(rv_csrrw(0, 0x341, 6)); // mepc = s_mode_entry

    // Enable Sv39 satp + sfence.vma, set mstatus.MPP = S-mode (01), and MRET.
    rv_li_u64(&mut p, 5, (8u64 << 60) | (PT_L2_PA >> 12));
    p.push(rv_csrrw(0, 0x180, 5)); // satp
    p.push(0x1200_0073); // sfence.vma x0, x0
    rv_li_u64(&mut p, 5, 0x1800);
    p.push(rv_csrrc(0, 0x300, 5)); // clear MPP
    rv_li_u64(&mut p, 5, 0x0800);
    p.push(rv_csrrs(0, 0x300, 5)); // set MPP = S-mode
    p.push(0x3020_0073); // mret

    // --- S-mode entry (Sv39 + Svpbmt + Sstc active) ---
    let s_mode_entry_idx = p.len();
    // 1. Svpbmt NC (PBMT=1): store & load via VA_NC, and check direct PA_NC coherence.
    rv_li_u64(&mut p, 10, VA_NC);
    rv_li_u64(&mut p, 11, PA_NC);
    rv_li_u64(&mut p, 6, VAL_NC);
    p.push(rv_store(3, 6, 10, 0)); // sd VAL_NC -> VA_NC (bypasses L1)
    p.push(rv_ld(5, 10, 0)); // ld via VA_NC
    p.push(rv_store(3, 5, 12, 16)); // OUT[2] = VAL_NC
    p.push(rv_ld(5, 11, 0)); // ld via identity PMA PA_NC
    p.push(rv_store(3, 5, 12, 24)); // OUT[3] = VAL_NC

    // 2. Svpbmt IO (PBMT=2): store & load via VA_IO.
    rv_li_u64(&mut p, 10, VA_IO);
    rv_li_u64(&mut p, 6, VAL_IO);
    p.push(rv_store(3, 6, 10, 0)); // sd VAL_IO -> VA_IO
    p.push(rv_ld(5, 10, 0)); // ld via VA_IO
    p.push(rv_store(3, 5, 12, 32)); // OUT[4] = VAL_IO

    // 3. Svpbmt Reserved (PBMT=3): load via VA_RSVD -> Load Page Fault (13) to S-mode handler.
    rv_li_u64(&mut p, 10, VA_RSVD);
    p.push(rv_ld(5, 10, 0)); // faults -> handler logs OUT[5..6] and skips +4

    // 4. Sstc direct STIP: enable sie.STIE + sstatus.SIE, arm stimecmp = 0 -> immediate STIP trap!
    p.push(rv_addi(5, 0, 0x20));
    p.push(rv_csrrw(0, 0x104, 5)); // sie = STIE
    p.push(rv_csrrsi(0, 0x100, 2)); // sstatus.SIE = 1
    p.push(rv_csrrw(0, 0x14D, 0)); // stimecmp = 0 -> STIP fires on next fetch!
    for _ in 0..4 {
        p.push(0x0000_0013); // nop
    }

    // Publish RESULT.counter = 1 and RESULT.magic = INGRIDOK, then park.
    rv_li_u64(&mut p, 6, 1);
    p.push(rv_store(3, 6, 13, 8));
    rv_li_u64(&mut p, 6, platform::RESULT_MAGIC);
    p.push(rv_store(3, 6, 13, 0));
    p.push(0x1050_0073); // wfi
    p.push(0x0000_006F); // jal x0, 0

    // --- S-mode Trap Handler (stvec direct mode) ---
    let trap_handler_idx = p.len();
    p.push(rv_csrrs(28, 0x142, 0)); // csrr t3, scause
    let blt_idx = p.len();
    p.push(0); // patched: blt t3, x0, irq_branch
    // Exception path (Load Page Fault on PBMT=3):
    p.push(rv_store(3, 28, 12, 40)); // OUT[5] = scause
    p.push(rv_csrrs(29, 0x143, 0)); // csrr t4, stval
    p.push(rv_store(3, 29, 12, 48)); // OUT[6] = stval
    p.push(rv_csrrs(29, 0x141, 0)); // csrr t4, sepc
    p.push(rv_addi(29, 29, 4)); // advance past 32-bit faulting ld
    p.push(rv_csrrw(0, 0x141, 29)); // csrw sepc, t4
    p.push(0x1020_0073); // sret
    // Interrupt path (Sstc STIP):
    let irq_branch_idx = p.len();
    p.push(rv_addi(29, 0, -1)); // t4 = 0xFFFF_FFFF_FFFF_FFFF
    p.push(rv_csrrw(0, 0x14D, 29)); // csrw stimecmp, -1 (clears STIP directly)
    p.push(rv_csrrs(30, 0x144, 0)); // csrr t5, sip
    p.push(rv_andi(30, 30, 0x20)); // isolate STIP
    p.push(rv_store(3, 28, 12, 56)); // OUT[7] = scause (0x8000_0000_0000_0005)
    p.push(rv_store(3, 30, 12, 64)); // OUT[8] = sip & STIP (0)
    p.push(0x1020_0073); // sret

    // Patch PC-relative offsets.
    p[stvec_addi_idx] = rv_addi(5, 5, ((trap_handler_idx - stvec_auipc_idx) * 4) as i32);
    p[mepc_addi_idx] = rv_addi(6, 6, ((s_mode_entry_idx - mepc_auipc_idx) * 4) as i32);
    p[blt_idx] = rv_blt(28, 0, ((irq_branch_idx - blt_idx) * 4) as i32);

    let pid = std::process::id();
    let seq = SOCKET_SEQ.fetch_add(1, Ordering::Relaxed);
    let bin_path = env::temp_dir().join(format!("ingrid-sstc-svpbmt-{pid}-{seq}.bin"));
    fs::write(&bin_path, pack_rv_words(&p)).unwrap();

    let boot = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&bin_path),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap();
    let _ = fs::remove_file(&bin_path);
    assert_eq!(boot.status.result, CoreResult::Accepted);

    let bram = hps.open_bram(&bram_sel).unwrap();
    let mut done = false;
    for _ in 0..40 {
        if bram.result_area().unwrap().magic == platform::RESULT_MAGIC {
            done = true;
            break;
        }
        ctrl.step_ns(100_000).unwrap();
    }
    assert!(done, "Sstc/Svpbmt payload did not publish RESULT_MAGIC");

    let out = OUT_BASE as usize;
    assert_eq!(
        bram.mmio.read64(out).unwrap(),
        0xC000_0000_0000_00F0,
        "expected menvcfg = STCE|PBMTE|CBZE|CBCFE|CBIE with FIOM cleared"
    );
    assert_eq!(
        bram.mmio.read64(out + 8).unwrap(),
        0,
        "expected mip.STIP to remain 0 (read-only) while menvcfg.STCE == 1"
    );
    assert_eq!(bram.mmio.read64(out + 16).unwrap(), VAL_NC);
    assert_eq!(bram.mmio.read64(out + 24).unwrap(), VAL_NC);
    assert_eq!(bram.mmio.read64(out + 32).unwrap(), VAL_IO);
    assert_eq!(
        bram.mmio.read64(out + 40).unwrap(),
        13,
        "expected Load Page Fault (13) for Svpbmt reserved PBMT=3"
    );
    assert_eq!(
        bram.mmio.read64(out + 48).unwrap(),
        VA_RSVD,
        "expected stval == VA_RSVD on PBMT=3 Load Page Fault"
    );
    assert_eq!(
        bram.mmio.read64(out + 56).unwrap(),
        0x8000_0000_0000_0005,
        "expected direct S-mode Sstc STIP interrupt (cause 5)"
    );
    assert_eq!(
        bram.mmio.read64(out + 64).unwrap(),
        0,
        "expected sip.STIP == 0 after writing stimecmp = -1 in S-mode"
    );

    let cache_st = hps.cache_status(cache_ctrl::DEVICE_NAME).unwrap();
    assert!(!cache_st.has_errors(), "unexpected cache_ctrl errors: {cache_st:?}");
    assert_eq!(ctrl.ddr_stats(false).unwrap().violation_count, 0);
}

/// Negative test: the Spike tandem checker must actually catch an injected
/// architectural divergence.
///
/// `--cosim-inject-mismatch` perturbs exactly one RVFI observation handed to
/// Spike (never the RTL), simulating a buggy commit tap. The simulator must
/// report a rich mismatch diagnostic, answer subsequent IPC opcodes with
/// `INTERNAL_ERROR`, and exit non-zero. Runs only in cosim mode (the baseline
/// simulator was built without `INGRID_SIM_COSIM`).
#[test]
fn e2e_cosim_detects_injected_architectural_divergence() {
    let Some(env) = require_sim_env() else {
        return;
    };
    if !cosim_enabled() {
        eprintln!("skipping e2e_cosim_detects_injected_architectural_divergence: not in cosim mode");
        return;
    }

    for kind in ["rd", "next-pc"] {
        let pid = std::process::id();
        let seq = SOCKET_SEQ.fetch_add(1, Ordering::Relaxed);
        let socket_path =
            env::temp_dir().join(format!("ingrid-cosim-negative-{kind}-{pid}-{seq}.sock"));
        let _ = fs::remove_file(&socket_path);

        let mut child = Command::new(&env.sim_bin)
            .arg("--socket")
            .arg(&socket_path)
            .arg("--bootloader")
            .arg(&env.bootloader)
            .arg("--cosim")
            .arg("--cosim-inject-mismatch")
            .arg(kind)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap_or_else(|err| panic!("failed to spawn {}: {err}", env.sim_bin.display()));

        let deadline = Instant::now() + Duration::from_secs(15);
        let backend = loop {
            match SimBackend::connect(&socket_path) {
                Ok(sim) => break Arc::new(sim),
                Err(err) => {
                    if let Some(status) = child.try_wait().expect("try_wait failed") {
                        let output = child.wait_with_output().expect("wait_with_output failed");
                        panic!(
                            "simulator exited early ({status}) before socket became ready:\nstderr:\n{}",
                            String::from_utf8_lossy(&output.stderr)
                        );
                    }
                    assert!(
                        Instant::now() < deadline,
                        "timed out waiting for simulator socket ({err})"
                    );
                    thread::sleep(Duration::from_millis(10));
                }
            }
        };
        let hps = IngridHps::with_sim_backend(Arc::clone(&backend));

        // Releasing the core starts the bootloader; the injected divergence
        // fires after a handful of retired instructions.
        let _ = hps.core_release();

        let mut internal_error: Option<String> = None;
        let deadline = Instant::now() + Duration::from_secs(15);
        while Instant::now() < deadline {
            match hps.mbox_status(mailbox::DEVICE_NAME) {
                Ok(_) => thread::sleep(Duration::from_millis(5)),
                Err(err) => {
                    internal_error = Some(format!("{err:?}"));
                    break;
                }
            }
        }
        let err = internal_error
            .unwrap_or_else(|| panic!("injected '{kind}' divergence was never detected"));
        assert!(
            err.contains("INTERNAL_ERROR"),
            "expected INTERNAL_ERROR after divergence, got: {err}"
        );

        // Diagnostics + shutdown must both still work, and the process must
        // exit non-zero.
        let stats = backend.control().cosim_stats().expect("cosim stats query");
        assert!(stats.mismatches > 0, "mismatch counter stayed zero: {stats:?}");
        assert!(!stats.active, "cosim reported active after divergence: {stats:?}");
        let _ = backend.control().shutdown();
        let output = child.wait_with_output().expect("wait_with_output failed");
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !output.status.success(),
            "simulator must exit non-zero after a divergence, status: {}",
            output.status
        );
        assert!(
            stderr.contains("MISMATCH") && stderr.contains("injected"),
            "missing divergence diagnostics in stderr:\n{stderr}"
        );
        let _ = fs::remove_file(&socket_path);
    }
}

/// Fast S-mode Sv39 Svvptc lockstep verification:
/// Initially leaves `L0[0]` invalid (`V=0`), executes a Load to `VA_SVVPTC`
/// (taking Load Page Fault cause 13), has the S-mode trap handler write a valid
/// `V=1` leaf PTE into DDR3 and return via `sret` with **zero `sfence.vma`**,
/// then verifies the re-executed Load and a Store+Load round-trip succeed with
/// zero Spike cosim divergence and zero DDR/cache errors.
#[test]
fn e2e_svvptc_v0_to_v1_no_sfence_smode_lockstep() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "svvptc-e2e");
    let hps = &sim.hps;
    let ctrl = sim.control();
    let bram_sel = BramSelector::default();
    let ddr_sel = DdrSelector::default();

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    const OUT_BASE: u64 = 0x4200;
    const PT_L2_PA: u64 = 0x8020_0000;
    const PT_L1_PA: u64 = 0x8020_1000;
    const PT_L0_PA: u64 = 0x8020_2000;
    const VA_SVVPTC: u64 = 0x4000_0000;
    const PA_SVVPTC: u64 = 0x8010_4000;
    const INIT_VAL: u64 = 0x5656_5054_435F_4F4B; // "VVPTC_OK"
    const NEW_VAL: u64 = 0x1357_9BDF_2468_ACE0;
    // Valid 4 KiB leaf PTE: V|R|W|A|D (0xC7), PMA=0
    const VALID_LEAF_PTE: u64 = ((PA_SVVPTC >> 12) << 10) | 0xC7;

    let ddr = hps.open_ddr(&ddr_sel).unwrap();
    let mut pt_pages = vec![0u8; 3 * 4096];
    let put_pte = |buf: &mut [u8], page_idx: usize, entry_idx: usize, val: u64| {
        let off = page_idx * 4096 + entry_idx * 8;
        buf[off..off + 8].copy_from_slice(&val.to_le_bytes());
    };
    // L2[0]: 1 GiB gigapage VA 0x0000_0000 -> PA 0x0000_0000 (BRAM/MMIO)
    put_pte(&mut pt_pages, 0, 0, 0xCF);
    // L2[1]: non-leaf -> L1 PT (VA 0x4000_0000..0x7FFF_FFFF)
    put_pte(&mut pt_pages, 0, 1, ((PT_L1_PA >> 12) << 10) | 0x01);
    // L2[2]: 1 GiB gigapage VA 0x8000_0000 -> PA 0x8000_0000 (DDR3 identity)
    put_pte(&mut pt_pages, 0, 2, ((0x8000_0000u64 >> 12) << 10) | 0xCF);
    // L1[0]: non-leaf -> L0 PT; L0[0] stays 0 (V=0!) until S-mode fault handler populates it.
    put_pte(&mut pt_pages, 1, 0, ((PT_L0_PA >> 12) << 10) | 0x01);
    ddr.mmio
        .write_bytes((PT_L2_PA - platform::DDR_CORE_BASE) as usize, &pt_pages)
        .unwrap();
    ddr.mmio
        .write64((PA_SVVPTC - platform::DDR_CORE_BASE) as usize, INIT_VAL)
        .unwrap();

    let mut p: Vec<u32> = Vec::new();
    rv_li_u64(&mut p, 12, OUT_BASE);
    rv_li_u64(&mut p, 13, platform::RESULT_BASE);

    // PMP0 NAPOT all 4 GiB RWX.
    rv_li_u64(&mut p, 5, 0x1FFF_FFFF);
    p.push(rv_csrrw(0, 0x3B0, 5));
    rv_li_u64(&mut p, 5, 0x1F);
    p.push(rv_csrrw(0, 0x3A0, 5));

    // Delegate exceptions (incl. Load Page Fault 13) to S-mode.
    rv_li_u64(&mut p, 5, 0xB3FF);
    p.push(rv_csrrw(0, 0x302, 5));

    let stvec_auipc_idx = p.len();
    p.push(rv_auipc(5, 0));
    let stvec_addi_idx = p.len();
    p.push(rv_addi(5, 5, 0));
    p.push(rv_csrrw(0, 0x105, 5)); // stvec = trap_handler

    let mepc_auipc_idx = p.len();
    p.push(rv_auipc(6, 0));
    let mepc_addi_idx = p.len();
    p.push(rv_addi(6, 6, 0));
    p.push(rv_csrrw(0, 0x341, 6)); // mepc = s_mode_entry

    // Activate Sv39 + initial sfence.vma, enter S-mode via MRET.
    rv_li_u64(&mut p, 5, (8u64 << 60) | (PT_L2_PA >> 12));
    p.push(rv_csrrw(0, 0x180, 5)); // satp
    p.push(0x1200_0073); // sfence.vma x0, x0 (initial setup only)
    rv_li_u64(&mut p, 5, 0x1800);
    p.push(rv_csrrc(0, 0x300, 5)); // clear mstatus.MPP
    rv_li_u64(&mut p, 5, 0x0800);
    p.push(rv_csrrs(0, 0x300, 5)); // set mstatus.MPP = S-mode (01)
    p.push(0x3020_0073); // mret

    // --- S-mode entry ---
    let s_mode_entry_idx = p.len();
    rv_li_u64(&mut p, 14, VA_SVVPTC);
    rv_li_u64(&mut p, 15, NEW_VAL);
    // First execution faults (L0[0].V == 0); S-mode handler populates L0[0] and
    // returns to THIS exact instruction with ZERO sfence.vma!
    p.push(rv_ld(16, 14, 0)); // ld a6, 0(VA_SVVPTC)
    p.push(rv_store(3, 16, 12, 0)); // OUT[0] = INIT_VAL
    p.push(rv_store(3, 15, 14, 0)); // sd NEW_VAL, 0(VA_SVVPTC)
    p.push(rv_ld(17, 14, 0)); // ld a7, 0(VA_SVVPTC)
    p.push(rv_store(3, 17, 12, 8)); // OUT[1] = NEW_VAL

    rv_li_u64(&mut p, 6, 1);
    p.push(rv_store(3, 6, 13, 8));
    rv_li_u64(&mut p, 6, platform::RESULT_MAGIC);
    p.push(rv_store(3, 6, 13, 0));
    p.push(0x1050_0073); // wfi
    p.push(0x0000_006F); // jal x0, 0

    // --- S-mode Trap Handler (demand-paging V=0 -> V=1 with ZERO sfence.vma) ---
    let trap_handler_idx = p.len();
    p.push(rv_csrrs(28, 0x142, 0)); // csrr t3, scause
    p.push(rv_store(3, 28, 12, 16)); // OUT[2] = scause (13)
    p.push(rv_csrrs(29, 0x143, 0)); // csrr t4, stval
    p.push(rv_store(3, 29, 12, 24)); // OUT[3] = stval (VA_SVVPTC)
    rv_li_u64(&mut p, 30, PT_L0_PA);
    rv_li_u64(&mut p, 31, VALID_LEAF_PTE);
    p.push(rv_store(3, 31, 30, 0)); // write V=1 leaf PTE into L0[0]
    // Intentionally NO sfence.vma! Return to faulting sepc via SRET (Svvptc).
    p.push(0x1020_0073); // sret

    p[stvec_addi_idx] = rv_addi(5, 5, ((trap_handler_idx - stvec_auipc_idx) * 4) as i32);
    p[mepc_addi_idx] = rv_addi(6, 6, ((s_mode_entry_idx - mepc_auipc_idx) * 4) as i32);

    let pid = std::process::id();
    let seq = SOCKET_SEQ.fetch_add(1, Ordering::Relaxed);
    let bin_path = env::temp_dir().join(format!("ingrid-svvptc-{pid}-{seq}.bin"));
    fs::write(&bin_path, pack_rv_words(&p)).unwrap();

    let boot = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&bin_path),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap();
    let _ = fs::remove_file(&bin_path);
    assert_eq!(boot.status.result, CoreResult::Accepted);

    let bram = hps.open_bram(&bram_sel).unwrap();
    let mut done = false;
    for _ in 0..40 {
        if bram.result_area().unwrap().magic == platform::RESULT_MAGIC {
            done = true;
            break;
        }
        ctrl.step_ns(100_000).unwrap();
    }
    assert!(done, "Svvptc payload did not publish RESULT_MAGIC");

    let out = OUT_BASE as usize;
    assert_eq!(bram.mmio.read64(out).unwrap(), INIT_VAL);
    assert_eq!(bram.mmio.read64(out + 8).unwrap(), NEW_VAL);
    assert_eq!(
        bram.mmio.read64(out + 16).unwrap(),
        13,
        "expected Load Page Fault (13) on initial V=0 PTE"
    );
    assert_eq!(
        bram.mmio.read64(out + 24).unwrap(),
        VA_SVVPTC,
        "expected stval == VA_SVVPTC on initial V=0 fault"
    );

    let cache_st = hps.cache_status(cache_ctrl::DEVICE_NAME).unwrap();
    assert!(!cache_st.has_errors(), "unexpected cache_ctrl errors: {cache_st:?}");
    assert_eq!(ctrl.ddr_stats(false).unwrap().violation_count, 0);
}

#[test]
fn e2e_linux_rv64_tty_ing0_earlycon_console_and_rx_irq() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let linux_image = env::var_os("INGRID_LINUX_IMAGE_OVERRIDE")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| env.linux_image.clone());

    if !linux_image.is_file() || !env.linux_dtb.is_file() || !env.opensbi_fw.is_file() {
        eprintln!(
            "skipping e2e_linux_rv64_tty_ing0_earlycon_console_and_rx_irq: missing Linux RV64 or OpenSBI build artifacts"
        );
        return;
    }

    // Opt-in in default CI runs because booting full Linux 6.12 in Verilator
    // RTL simulation takes several minutes. Set INGRID_LINUX_E2E=1 for earlycon
    // + ISA boot check, or INGRID_LINUX_E2E_FULL=1 for full /init + PLIC IRQ 2.
    let run_full = env::var("INGRID_LINUX_E2E_FULL")
        .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
        .unwrap_or(false);
    let run_linux = run_full
        || env::var("INGRID_LINUX_E2E")
            .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
            .unwrap_or(false);
    if !run_linux {
        eprintln!(
            "skipping e2e_linux_rv64_tty_ing0_earlycon_console_and_rx_irq: set INGRID_LINUX_E2E=1 or INGRID_LINUX_E2E_FULL=1"
        );
        return;
    }

    let sim = RunningSim::spawn(&env, "linux-tty-ing0");
    let hps = &sim.hps;
    let ctrl = sim.control();
    let t0 = Instant::now();

    let r1 = hps
        .core_reboot(&CoreRebootOptions {
            payload: RebootPayloadSource::StageOpenSbiFiles {
                opensbi_path: path_string(&env.opensbi_fw),
                dtb_path: path_string(&env.linux_dtb),
                kernel_path: path_string(&linux_image),
                opensbi_addr: 0x8000_0000,
                dtb_addr: 0x801F_0000,
                kernel_addr: 0x8020_0000,
            },
            mode: BootMode::OpenSbi,
            wait_mode: WaitMode::Irq,
            timeout_ms: 15_000,
            ..Default::default()
        })
        .unwrap();
    assert!(r1.staged_to_ddr);
    assert_eq!(r1.boot.status.result, CoreResult::Accepted);

    let mut uart_log = String::new();
    let mut saw_earlycon = false;
    let mut saw_isa = false;
    let mut saw_tty_console = false;
    let mut saw_init_banner = false;
    let mut sent_cmd = false;
    let mut saw_cmd_done = false;

    // Step in 2 ms simulated chunks (160,000 core cycles @ 80 MHz per chunk).
    let max_steps: usize = if run_full { 15_000 } else { 1_500 };
    for step in 0..max_steps {
        ctrl.step_ns(2_000_000).unwrap();
        let chunk = ctrl.uart_take_tx(0).unwrap();
        if !chunk.is_empty() {
            let text = String::from_utf8_lossy(&chunk);
            eprint!("{text}");
            uart_log.push_str(&text);
        }

        if !saw_earlycon && uart_log.contains("earlycon: ingrid_uart0") {
            saw_earlycon = true;
            eprintln!(
                "\n[linux-e2e] earlycon: ingrid_uart0 at step={step} wall={:.1}s",
                t0.elapsed().as_secs_f64()
            );
        }
        if !saw_isa && uart_log.contains("riscv: base ISA extensions") {
            saw_isa = true;
            eprintln!(
                "\n[linux-e2e] riscv ISA probe at step={step} wall={:.1}s",
                t0.elapsed().as_secs_f64()
            );
        }
        if !saw_tty_console && uart_log.contains("console [ttyING0] enabled") {
            saw_tty_console = true;
            eprintln!(
                "\n[linux-e2e] console [ttyING0] enabled at step={step} wall={:.1}s",
                t0.elapsed().as_secs_f64()
            );
        }
        if !saw_init_banner && uart_log.contains("Console: /dev/ttyING0") {
            saw_init_banner = true;
            eprintln!(
                "\n[linux-e2e] /init on /dev/ttyING0 at step={step} wall={:.1}s",
                t0.elapsed().as_secs_f64()
            );
        }

        if !run_full && saw_earlycon && saw_isa {
            break;
        }

        if run_full
            && saw_tty_console
            && !sent_cmd
            && (uart_log.contains("ingrid-rv64:") && uart_log.contains("# "))
        {
            // Inject interactive shell command over UART RX -> triggers PLIC Source 2 IRQ!
            ctrl.uart_push_rx(b"cat /proc/interrupts; echo INGRID_UART_IRQ_DONE\n")
                .unwrap();
            sent_cmd = true;
            eprintln!(
                "\n[linux-e2e] injected UART RX command at step={step} wall={:.1}s",
                t0.elapsed().as_secs_f64()
            );
        }

        if sent_cmd && uart_log.contains("\nINGRID_UART_IRQ_DONE") {
            saw_cmd_done = true;
            eprintln!(
                "\n[linux-e2e] received INGRID_UART_IRQ_DONE at step={step} wall={:.1}s",
                t0.elapsed().as_secs_f64()
            );
            break;
        }

        assert!(
            !uart_log.contains("Kernel panic") && !uart_log.contains("Oops -"),
            "Linux kernel panic/oops during boot (step={step}); UART log:\n{uart_log}"
        );
    }

    assert!(
        uart_log.contains("OpenSBI"),
        "expected OpenSBI banner in UART log:\n{uart_log}"
    );
    assert!(
        saw_earlycon,
        "expected 'earlycon: ingrid_uart0' in UART log:\n{uart_log}"
    );
    assert!(
        saw_isa,
        "expected 'riscv: base ISA extensions' in UART log:\n{uart_log}"
    );

    if run_full {
        assert!(
            saw_tty_console,
            "expected 'console [ttyING0] enabled' in UART log:\n{uart_log}"
        );
        assert!(
            saw_init_banner && sent_cmd && saw_cmd_done,
            "expected /init prompt and interactive UART RX command completion; UART log:\n{uart_log}"
        );
        // Verify /proc/interrupts shows ingrid_uart with a non-zero PLIC IRQ count.
        let uart_irq_line = uart_log
            .lines()
            .find(|l| l.contains("SiFive PLIC") && l.contains("ingrid_uart"));
        let irq_line = uart_irq_line.unwrap_or_else(|| {
            panic!("expected ingrid_uart line in /proc/interrupts; UART log:\n{uart_log}")
        });
        let fields: Vec<&str> = irq_line.split_whitespace().collect();
        let count: u64 = fields
            .get(1)
            .and_then(|s| s.parse().ok())
            .unwrap_or(0);
        assert!(
            count > 0,
            "expected non-zero ingrid_uart PLIC IRQ count in line {irq_line:?}"
        );
    }

    let cache_st = hps.cache_status(cache_ctrl::DEVICE_NAME).unwrap();
    assert!(!cache_st.has_errors(), "unexpected cache_ctrl errors: {cache_st:?}");
    assert_eq!(ctrl.ddr_stats(false).unwrap().violation_count, 0);
}
