//! End-to-end integration tests running the real `ingrid-hps` library against
//! the compiled Verilator RTL fabric simulator (`ingrid_fabric_sim`) and linked
//! Zig RV64 firmware (`bootloader.bin`, `payload.bin`, `uart-payload.bin`).
//!
//! When `INGRID_SIM_BIN` is unset (for example on a clean checkout running
//! `cargo test --workspace --locked`), every test returns cleanly without
//! failing so native library unit tests never require prebuilt RTL.

use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use ingrid_hps::error::{BackendError, BootError, HpsError, IpcError, UioError, WaitError};
use ingrid_hps::ghrd::{GHRD_BRAM_ADDR, GHRD_BRAM_SIZE};
use ingrid_hps::protocol::mailbox::{self, HANDOFF_STATE_REJECTED};
use ingrid_hps::protocol::ipc::HOST_CALL_OK;
use ingrid_hps::sim::{SimBackend, SimClockConfig, SimControl, SimWaitClock};
use ingrid_hps::{
    platform, spawn_ipc_driver, AccessWidth, AsyncIpc, AsyncIpcOptions, BootRunOptions,
    BramSelector, BuiltInHostHandler, CoreRestartOptions, CoreResult, IpcEvent, IpcTransport,
    KernelIpcVersion, IngridHps, SimAsyncIrqWaiter, WaitClock, WaitMode, WaitStrategyUsed,
};

static SOCKET_SEQ: AtomicU64 = AtomicU64::new(0);

struct SimEnv {
    sim_bin: PathBuf,
    bootloader: PathBuf,
    payload: PathBuf,
    uart_payload: PathBuf,
    kernel: PathBuf,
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
    let kernel = root.join("build/kernel/kernel.bin");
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
        kernel.is_file(),
        "missing kernel image: {}",
        kernel.display()
    );
    Some(SimEnv {
        sim_bin,
        bootloader,
        payload,
        uart_payload,
        kernel,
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
        let pid = std::process::id();
        let seq = SOCKET_SEQ.fetch_add(1, Ordering::Relaxed);
        let socket_path = env::temp_dir().join(format!("ingrid-e2e-{label}-{pid}-{seq}.sock"));
        let _ = fs::remove_file(&socket_path);

        let mut child = Command::new(&env.sim_bin)
            .arg("--socket")
            .arg(&socket_path)
            .arg("--bootloader")
            .arg(&env.bootloader)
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
fn e2e_core_release_mbox_ready_bram_widths_and_hw_boundaries() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "release-bram");
    let hps = &sim.hps;

    // Initial state: core held in reset, restart-capable, bootloader not yet released.
    let status0 = hps.core_restart_status().unwrap();
    assert!(!status0.requested);
    assert!(!status0.released);
    assert!(status0.restart_capable);
    assert!(status0.core_held);
    assert_eq!(status0.epoch, 0);

    let mbox_info = hps.mbox_info(mailbox::DEVICE_NAME).unwrap();
    assert!(mbox_info.id_ok);
    assert!(mbox_info.caps_ok);
    assert!(mbox_info.caps.hps_notify);

    let mbox0 = hps.mbox_status(mailbox::DEVICE_NAME).unwrap();
    assert!(!mbox0.core.ready);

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

    // Release the core and verify bootloader reaches CORE_READY=1.
    let released = hps.core_release().unwrap();
    assert!(released.requested);
    assert!(released.released);
    assert!(!released.halted);

    let mbox1 = hps.mbox_status(mailbox::DEVICE_NAME).unwrap();
    assert!(mbox1.core.ready, "bootloader did not publish CORE_READY");
    assert!(!mbox1.core.busy);
    assert_eq!(mbox1.core.result, CoreResult::None);

    // Verify BRAM info and 8/16/32/64-bit write/readback inside payload region.
    let sel = BramSelector::default();
    let bram_info = hps.bram_info(&sel).unwrap();
    assert_eq!(bram_info.physical_start, GHRD_BRAM_ADDR);
    assert_eq!(bram_info.mmio_len, GHRD_BRAM_SIZE as usize);

    let base = platform::PAYLOAD_BASE + 0x200;
    hps.bram_write(&sel, base, AccessWidth::W8, 0xA5).unwrap();
    hps.bram_write(&sel, base + 1, AccessWidth::W8, 0x5A).unwrap();
    hps.bram_write(&sel, base + 2, AccessWidth::W16, 0xBEEF)
        .unwrap();
    hps.bram_write(&sel, base + 4, AccessWidth::W32, 0xDEAD_C0DE)
        .unwrap();
    hps.bram_write(&sel, base + 8, AccessWidth::W64, 0x0123_4567_89AB_CDEF)
        .unwrap();

    assert_eq!(hps.bram_read(&sel, base, AccessWidth::W8, 1).unwrap()[0].value, 0xA5);
    assert_eq!(
        hps.bram_read(&sel, base + 1, AccessWidth::W8, 1).unwrap()[0].value,
        0x5A
    );
    assert_eq!(
        hps.bram_read(&sel, base + 2, AccessWidth::W16, 1).unwrap()[0].value,
        0xBEEF
    );
    assert_eq!(
        hps.bram_read(&sel, base + 4, AccessWidth::W32, 1).unwrap()[0].value,
        0xDEAD_C0DE
    );
    assert_eq!(
        hps.bram_read(&sel, base + 8, AccessWidth::W64, 1).unwrap()[0].value,
        0x0123_4567_89AB_CDEF
    );
}

#[test]
fn e2e_boot_run_payload_with_irq_mode() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "boot-irq");
    let hps = &sim.hps;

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
    assert!(evidence.published, "RESULT_MAGIC was not published: {evidence:?}");
    assert!(
        evidence.advancing,
        "RESULT counter did not advance: {evidence:?}"
    );
    assert_eq!(evidence.first.magic, platform::RESULT_MAGIC);
    assert_eq!(evidence.second.magic, platform::RESULT_MAGIC);
    assert!(evidence.second.counter > evidence.first.counter);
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
fn e2e_warm_restart_hold_preserves_bram_and_auto_resume_boots_uart_payload() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "restart-uart");
    let hps = &sim.hps;
    let ctrl = sim.control();
    let sel = BramSelector::default();

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Boot first payload (`payload.bin`).
    let boot1 = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.payload),
            wait_mode: WaitMode::Irq,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(boot1.status.result, CoreResult::Accepted);

    // Write a sentinel near the top of BRAM to prove warm restart preserves RAM.
    let sentinel_offset = platform::PAYLOAD_END - 16;
    let sentinel_value = 0xCAFE_BABE_1234_5678u64;
    hps.bram_write(&sel, sentinel_offset, AccessWidth::W64, sentinel_value)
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

    // Shared BRAM sentinel survived warm restart while mailbox was soft-reset.
    let readback = hps
        .bram_read(&sel, sentinel_offset, AccessWidth::W64, 1)
        .unwrap()[0]
        .value;
    assert_eq!(readback, sentinel_value);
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

    // Boot second payload (`uart-payload.bin`) and assert UART TX receives "INGRID\r\n".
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

    // 8 bytes @ 115200 baud takes ~692 us of simulated time; drain TX while stepping.
    let mut tx_bytes = ctrl.uart_take_tx(0).unwrap();
    for _ in 0..30 {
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
fn e2e_async_ipc_v2_kernel_flows_or_detects_legacy_v1() {
    let Some(env) = require_sim_env() else {
        return;
    };
    let sim = RunningSim::spawn(&env, "async-ipc-v2");
    let hps = &sim.hps;

    hps.core_release().unwrap();
    assert!(hps.mbox_status(mailbox::DEVICE_NAME).unwrap().core.ready);

    // Boot the linked Zig kernel from build/kernel/kernel.bin through the
    // existing ordered bootloader flow.
    let boot = hps
        .boot_run(&BootRunOptions {
            payload_path: path_string(&env.kernel),
            wait_mode: WaitMode::Irq,
            timeout_ms: 5000,
            ..Default::default()
        })
        .unwrap();
    assert_eq!(boot.status.result, CoreResult::Accepted);
    assert!(boot.handoff.is_some(), "kernel boot handoff missing");

    // Probe the kernel IPC header, advancing simulated time until the kernel
    // publishes INGRIPC1. Legacy v1 kernels are reported explicitly, never
    // treated as a passing v2 run.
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
    for _ in 0..200 {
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
    match version {
        KernelIpcVersion::V1 => {
            eprintln!(
                "verilator_e2e: kernel.bin uses legacy IPC v1 (header version 1); \
                 skipping IPC v2 async assertions (requires the IPC v2 kernel build)"
            );
            return;
        }
        KernelIpcVersion::V2 => {}
    }
    transport
        .validate_header()
        .expect("kernel published an invalid IPC v2 header");

    let waiter = SimAsyncIrqWaiter::from_backend(&sim.backend)
        .expect("open simulator async IRQ waiter");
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

        // Flow 2: boot-ready and periodic heartbeat events.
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

        // Flow 1: HPS -> kernel PING, ECHO, GET_STATS.
        let uptime = tokio::time::timeout(Duration::from_secs(30), client.ping())
            .await
            .expect("PING timed out")
            .expect("PING failed");
        assert!(uptime > 0, "kernel uptime ticks must advance: {uptime}");

        let echo_payload = b"ingrid-ipc-v2";
        let echoed = tokio::time::timeout(
            Duration::from_secs(30),
            client.echo(echo_payload),
        )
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
        assert!(stats.heap_remaining > 0);

        // Flow 3: TEST_CALL_HPS -> HOST_ECHO -> EVT_HOST_CALL_DONE.
        let tag = b"hps-v2-tag";
        let call_corr = tokio::time::timeout(
            Duration::from_secs(30),
            client.test_call_hps(100, tag),
        )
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
}
