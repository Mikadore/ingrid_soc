//! End-to-end subprocess tests executing the compiled `ingrid-hps` CLI binary
//! across multiple sequential commands against one persistent Verilator fabric
//! simulator (`ingrid_fabric_sim`).
//!
//! When `INGRID_SIM_BIN` is unset, this test skips cleanly so
//! `cargo test --workspace --locked` always succeeds on a clean checkout.

use std::env;
use std::fs;
use std::path::PathBuf;
use std::process::{Child, Command, Output, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant};

use ingrid_hps::sim::SimClient;

static CLI_SOCKET_SEQ: AtomicU64 = AtomicU64::new(0);

/// True when the run was started with the Spike tandem co-simulation addon
/// (`INGRID_SIM_COSIM=1`, set by `uv run ingrid test hps-sim-cosim`).
fn cosim_enabled() -> bool {
    match env::var_os("INGRID_SIM_COSIM") {
        Some(val) => !val.is_empty() && val != "0",
        None => false,
    }
}

struct CliSimHarness {
    child: Child,
    socket_path: PathBuf,
    root: PathBuf,
}

impl CliSimHarness {
    fn spawn() -> Option<Self> {
        let sim_bin = match env::var_os("INGRID_SIM_BIN") {
            Some(val) if !val.is_empty() => PathBuf::from(val),
            _ => {
                eprintln!("skipping verilator_cli_e2e: INGRID_SIM_BIN is not set");
                return None;
            }
        };
        let root = env::var_os("INGRID_ROOT")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../.."));
        let bootloader = root.join("build/sw/bootloader/bootloader.bin");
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

        let pid = std::process::id();
        let seq = CLI_SOCKET_SEQ.fetch_add(1, Ordering::Relaxed);
        let socket_path = env::temp_dir().join(format!("ingrid-cli-e2e-{pid}-{seq}.sock"));
        let _ = fs::remove_file(&socket_path);

        let mut child = Command::new(&sim_bin)
            .arg("--socket")
            .arg(&socket_path)
            .arg("--bootloader")
            .arg(&bootloader)
            .arg("--ddr-wait-cycles")
            .arg("1")
            .arg("--ddr-read-latency")
            .arg("2")
            .args(
                env::var("INGRID_SIM_EXTRA_ARGS")
                    .unwrap_or_default()
                    .split_whitespace(),
            )
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap_or_else(|err| panic!("failed to spawn {}: {err}", sim_bin.display()));

        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            if let Ok(client) = SimClient::connect(&socket_path)
                && client.ping().is_ok()
            {
                break;
            }
            if let Some(status) = child.try_wait().expect("try_wait failed") {
                let out = child.wait_with_output().expect("wait_with_output failed");
                panic!(
                    "simulator exited early ({status}):\nstdout:\n{}\nstderr:\n{}",
                    String::from_utf8_lossy(&out.stdout),
                    String::from_utf8_lossy(&out.stderr),
                );
            }
            if Instant::now() >= deadline {
                let _ = child.kill();
                let out = child.wait_with_output().expect("wait_with_output failed");
                panic!(
                    "timed out waiting for simulator socket {}:\nstdout:\n{}\nstderr:\n{}",
                    socket_path.display(),
                    String::from_utf8_lossy(&out.stdout),
                    String::from_utf8_lossy(&out.stderr),
                );
            }
            thread::sleep(Duration::from_millis(10));
        }

        Some(Self {
            child,
            socket_path,
            root,
        })
    }

    fn run_cli_flag(&self, args: &[&str]) -> Output {
        Command::new(env!("CARGO_BIN_EXE_ingrid-hps"))
            .arg("--sim-socket")
            .arg(&self.socket_path)
            .args(args)
            .env_remove("INGRID_SIM_SOCKET")
            .output()
            .expect("failed to execute ingrid-hps CLI")
    }

    fn run_cli_env(&self, args: &[&str]) -> Output {
        Command::new(env!("CARGO_BIN_EXE_ingrid-hps"))
            .args(args)
            .env("INGRID_SIM_SOCKET", &self.socket_path)
            .output()
            .expect("failed to execute ingrid-hps CLI")
    }
}

impl Drop for CliSimHarness {
    fn drop(&mut self) {
        if cosim_enabled() && !thread::panicking() {
            match SimClient::connect(&self.socket_path) {
                Ok(client) => match client.get_cosim_stats() {
                    Ok(stats) => {
                        assert!(
                            stats.active,
                            "Spike cosim did not activate for the CLI E2E run"
                        );
                        assert_eq!(
                            stats.mismatches, 0,
                            "Spike cosim reported architectural divergences in the CLI E2E run"
                        );
                        assert!(
                            stats.committed_insns > 0,
                            "Spike cosim verified no retired instructions in the CLI E2E run"
                        );
                    }
                    Err(err) => panic!("failed to query Spike cosim stats: {err}"),
                },
                Err(err) => panic!("failed to connect for Spike cosim stats: {err}"),
            }
        }
        if let Ok(client) = SimClient::connect(&self.socket_path) {
            let _ = client.shutdown();
        }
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

fn assert_ok(label: &str, out: &Output) -> String {
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();
    assert!(
        out.status.success(),
        "{label} failed ({:?})\nstdout:\n{stdout}\nstderr:\n{stderr}",
        out.status
    );
    stdout
}

#[test]
fn cli_e2e_sequential_commands_against_persistent_verilator_simulator() {
    let Some(sim) = CliSimHarness::spawn() else {
        return;
    };
    let payload = sim.root.join("build/sw/payload/payload.bin");
    let uart_payload = sim.root.join("build/sw/uart-payload/uart-payload.bin");
    assert!(payload.is_file(), "missing {}", payload.display());
    assert!(uart_payload.is_file(), "missing {}", uart_payload.display());

    // 1. UIO discovery over --sim-socket exposes all 4 devices.
    let uio_list = assert_ok("uio list", &sim.run_cli_flag(&["uio", "list"]));
    assert!(uio_list.contains("ghrd-bram"), "{uio_list}");
    assert!(uio_list.contains("ingrid-mbox"), "{uio_list}");
    assert!(uio_list.contains("ingrid-cache"), "{uio_list}");
    assert!(uio_list.contains("ingrid-ddr"), "{uio_list}");

    // 2. Hard DE10-Nano GHRD command fails honestly with hardware-required error.
    let ghrd_out = sim.run_cli_flag(&["ghrd", "status"]);
    assert!(!ghrd_out.status.success());
    let ghrd_err = String::from_utf8_lossy(&ghrd_out.stderr);
    assert!(
        ghrd_err.contains("DE10-Nano hardware"),
        "expected hardware-required error, got: {ghrd_err}"
    );

    // 3. Cache control info, status, drain, invalidate through CLI.
    let cache_info = assert_ok("cache info", &sim.run_cli_flag(&["cache", "info"]));
    assert!(cache_info.contains("HAS_CACHE_STORAGE: yes"), "{cache_info}");
    assert!(cache_info.contains("DDR_WINDOW:        64 MiB"), "{cache_info}");
    let cache_drain = assert_ok(
        "cache drain --force",
        &sim.run_cli_flag(&["cache", "drain", "--force"]),
    );
    assert!(cache_drain.contains("DRAIN_DONE:      yes"), "{cache_drain}");
    let cache_inv = assert_ok(
        "cache invalidate",
        &sim.run_cli_flag(&["cache", "invalidate"]),
    );
    assert!(cache_inv.contains("INVAL_DONE:      yes"), "{cache_inv}");

    // 4. core status -> core release -> mbox status (via INGRID_SIM_SOCKET env fallback).
    let status0 = assert_ok("core status", &sim.run_cli_flag(&["core", "status"]));
    assert!(status0.contains("CORE_RELEASED no"), "{status0}");
    assert!(status0.contains("RESTART_CAPABLE yes"), "{status0}");

    let rel = assert_ok("core release", &sim.run_cli_flag(&["core", "release"]));
    assert!(rel.contains("CORE_RELEASED yes"), "{rel}");

    let mbox_st = assert_ok("mbox status (env)", &sim.run_cli_env(&["mbox", "status"]));
    assert!(mbox_st.contains("CORE_READY: yes"), "{mbox_st}");

    // 5. 32 KiB BRAM write & readback (inside 0x0..0x7FFF) and out-of-bounds rejection at 0x8000.
    let bram_info = assert_ok("bram info", &sim.run_cli_flag(&["bram", "info"]));
    assert!(bram_info.contains("32 KiB"), "{bram_info}");
    assert_ok(
        "bram write",
        &sim.run_cli_flag(&[
            "bram",
            "write",
            "--offset",
            "0x4200",
            "--width",
            "64",
            "--value",
            "0x1122334455667788",
        ]),
    );
    let bram_rd = assert_ok(
        "bram read",
        &sim.run_cli_flag(&["bram", "read", "--offset", "0x4200", "--width", "64"]),
    );
    assert!(bram_rd.contains("0x1122334455667788"), "{bram_rd}");
    let bram_oob = sim.run_cli_flag(&["bram", "read", "--offset", "0x8000", "--width", "32"]);
    assert!(!bram_oob.status.success(), "BRAM offset 0x8000 must fail");

    // 6. 64 MiB DDR info, write, readback through CLI.
    let ddr_info = assert_ok("ddr info", &sim.run_cli_flag(&["ddr", "info"]));
    assert!(ddr_info.contains("64 MiB"), "{ddr_info}");
    assert!(ddr_info.contains("0x80000000..0x83ffffff"), "{ddr_info}");
    assert!(ddr_info.contains("0x30000000..0x33ffffff"), "{ddr_info}");
    assert_ok(
        "ddr write",
        &sim.run_cli_flag(&[
            "ddr",
            "write",
            "--offset",
            "0x100200",
            "--width",
            "64",
            "--value",
            "0xCAFEBABE11223344",
        ]),
    );
    let ddr_rd = assert_ok(
        "ddr read",
        &sim.run_cli_flag(&["ddr", "read", "--offset", "0x100200", "--width", "64"]),
    );
    assert!(ddr_rd.contains("0xcafebabe11223344"), "{ddr_rd}");

    // 7. Boot payload.bin into DDR via --wait-mode irq, then verify DDR ownership guard.
    let boot1 = assert_ok(
        "boot run payload",
        &sim.run_cli_flag(&[
            "boot",
            "run",
            "--payload",
            payload.to_str().unwrap(),
            "--wait-mode",
            "irq",
        ]),
    );
    assert!(boot1.contains("strategy: irq"), "{boot1}");
    assert!(boot1.contains("Core result: accepted"), "{boot1}");
    assert!(boot1.contains("0x80000000"), "{boot1}");
    assert!(boot1.contains("advancing"), "{boot1}");

    // Second boot while active MUST fail via ownership guard instructing `core restart`.
    let blocked = sim.run_cli_flag(&[
        "boot",
        "run",
        "--payload",
        uart_payload.to_str().unwrap(),
        "--wait-mode",
        "irq",
    ]);
    assert!(
        !blocked.status.success(),
        "second boot_run while active must fail"
    );
    let blocked_err = String::from_utf8_lossy(&blocked.stderr);
    assert!(
        blocked_err.contains("core restart"),
        "expected ownership guard error mentioning 'core restart', got: {blocked_err}"
    );

    // 8. Warm restart --auto-resume against the same persistent simulator.
    let restart = assert_ok(
        "core restart --auto-resume",
        &sim.run_cli_flag(&["core", "restart", "--auto-resume"]),
    );
    assert!(restart.contains("epoch 0 -> 1"), "{restart}");
    assert!(restart.contains("auto-resume"), "{restart}");

    // 9. Second boot (uart-payload.bin) after warm restart + ddr verify + UART TX banner.
    let boot2 = assert_ok(
        "boot run uart-payload",
        &sim.run_cli_flag(&[
            "boot",
            "run",
            "--payload",
            uart_payload.to_str().unwrap(),
            "--wait-mode",
            "irq",
        ]),
    );
    assert!(boot2.contains("strategy: irq"), "{boot2}");
    assert!(boot2.contains("Core result: accepted"), "{boot2}");
    assert!(boot2.contains("advancing"), "{boot2}");

    let ddr_ver = assert_ok(
        "ddr verify",
        &sim.run_cli_flag(&["ddr", "verify", "--payload", uart_payload.to_str().unwrap()]),
    );
    assert!(ddr_ver.contains("DDR verify OK"), "{ddr_ver}");

    let client = SimClient::connect(self_socket(&sim)).unwrap();
    let mut tx = client.uart_take_tx(0).unwrap();
    for _ in 0..40 {
        if tx.len() >= 8 {
            break;
        }
        client.step_ns(100_000).unwrap();
        tx.extend_from_slice(&client.uart_take_tx(0).unwrap());
    }
    assert_eq!(tx, b"INGRID\r\n");
    assert_eq!(client.get_ddr_stats(false).unwrap().violation_count, 0);
}

fn self_socket(sim: &CliSimHarness) -> &std::path::Path {
    &sim.socket_path
}

#[test]
fn cli_e2e_smode_kernel_boot_ipc_status_smoke_and_usb_tx() {
    let Some(sim) = CliSimHarness::spawn() else {
        return;
    };
    let kernel = sim.root.join("build/kernel/kernel.bin");
    assert!(kernel.is_file(), "missing {}", kernel.display());

    // 1. Release core and boot Zig kernel into S-mode via `--mode s`.
    assert_ok("core release", &sim.run_cli_flag(&["core", "release"]));
    let boot = assert_ok(
        "boot run --mode s kernel",
        &sim.run_cli_flag(&[
            "boot",
            "run",
            "--mode",
            "s",
            "--payload",
            kernel.to_str().unwrap(),
            "--wait-mode",
            "irq",
            "--timeout",
            "5000",
        ]),
    );
    assert!(boot.contains("mode S-mode"), "{boot}");
    assert!(boot.contains("Core result: accepted"), "{boot}");

    // 2. Single-process bidirectional IPC v2 + USB_TX_DATA smoke check.
    let smoke = assert_ok(
        "ipc smoke --usb-tx-data",
        &sim.run_cli_flag(&[
            "ipc",
            "smoke",
            "--echo",
            "cli-smode-echo",
            "--usb-tx-data",
            "cli-smode-usb-payload",
            "--buf-offset",
            "16",
            "--cookie",
            "0x1234",
            "--timeout",
            "10000",
        ]),
    );
    assert!(smoke.contains("IPC smoke OK:"), "{smoke}");
    assert!(smoke.contains("ECHO (match)"), "{smoke}");
    assert!(smoke.contains("HOST_CALL_DONE:"), "{smoke}");
    assert!(smoke.contains("USB_TX_DATA (OK):"), "{smoke}");
    assert!(smoke.contains("INGRM2S1 ok"), "{smoke}");

    // 3. Stateless `mbox send-event` with malformed event ID -> MALFORMED == 1.
    assert_ok(
        "mbox send-event malformed",
        &sim.run_cli_flag(&["mbox", "send-event", "--event-id", "0xDEAD"]),
    );
    let st_mal = assert_ok("ipc status after malformed", &sim.run_cli_flag(&["ipc", "status"]));
    assert!(st_mal.contains("OVERFLOW / MALFORMED: 0 / 1"), "{st_mal}");

    // 4. Stateless `mbox send-event --usb-tx-data` (exact SSH workflow) + `ipc status` check.
    let ev_out = assert_ok(
        "mbox send-event --usb-tx-data",
        &sim.run_cli_flag(&[
            "mbox",
            "send-event",
            "--usb-tx-data",
            "stateless-ssh-usb-tx",
            "--buf-offset",
            "64",
            "--cookie",
            "0x9999",
        ]),
    );
    assert!(ev_out.contains("USB_TX_DATA event sent"), "{ev_out}");

    // Advance simulator until S-mode finishes the prior 115,200-baud UART log and
    // processes the stateless USB_TX_DATA event via SSIP. Drop SimClient before
    // each subprocess invocation because ingrid_fabric_sim serves one client at a time.
    let mut st_done = String::new();
    for _ in 0..80 {
        {
            let client = SimClient::connect(self_socket(&sim)).unwrap();
            client.step_ns(500_000).unwrap();
        }
        st_done = assert_ok("ipc status after usb-tx", &sim.run_cli_flag(&["ipc", "status"]));
        if st_done.contains("USB_TX_DONE_COUNT:    2") {
            break;
        }
    }
    assert!(st_done.contains("USB_TX_DONE_COUNT:    2"), "{st_done}");
    assert!(
        st_done.contains("LAST_USB_TX_COOKIE:   0x0000000000009999"),
        "{st_done}"
    );

    // 5. Unified `core reboot --no-stage --mode s` reboots S-mode kernel in place (zero DDR writes)
    //    and clears prior malformed/USB counters cleanly.
    let kernel_len = fs::metadata(&kernel).unwrap().len().to_string();
    let reboot_out = assert_ok(
        "core reboot --no-stage --mode s",
        &sim.run_cli_flag(&[
            "core",
            "reboot",
            "--no-stage",
            "--img-len",
            &kernel_len,
            "--mode",
            "s",
            "--wait-mode",
            "irq",
            "--timeout-ms",
            "5000",
        ]),
    );
    assert!(reboot_out.contains("Core reboot completed (epoch 0 -> 1"), "{reboot_out}");
    assert!(reboot_out.contains("zero DDR writes"), "{reboot_out}");
    assert!(reboot_out.contains("result accepted"), "{reboot_out}");

    let smoke2 = assert_ok(
        "ipc smoke after core reboot",
        &sim.run_cli_flag(&[
            "ipc",
            "smoke",
            "--echo",
            "post-reboot-echo",
            "--usb-tx-data",
            "post-reboot-usb",
            "--cookie",
            "0x7777",
            "--timeout",
            "10000",
        ]),
    );
    assert!(smoke2.contains("IPC smoke OK:"), "{smoke2}");
    assert!(smoke2.contains("OVERFLOW / MALFORMED: 0 / 0"), "{smoke2}");
    assert!(smoke2.contains("USB_TX_DONE_COUNT:    1"), "{smoke2}");

    let client = SimClient::connect(self_socket(&sim)).unwrap();
    assert_eq!(client.get_ddr_stats(false).unwrap().violation_count, 0);
}
