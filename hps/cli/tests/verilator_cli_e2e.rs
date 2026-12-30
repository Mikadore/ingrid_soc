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
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap_or_else(|err| panic!("failed to spawn {}: {err}", sim_bin.display()));

        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            if let Ok(client) = SimClient::connect(&socket_path) {
                if client.ping().is_ok() {
                    break;
                }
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

    // 1. UIO discovery over --sim-socket.
    let uio_list = assert_ok("uio list", &sim.run_cli_flag(&["uio", "list"]));
    assert!(uio_list.contains("ghrd-bram"), "{uio_list}");
    assert!(uio_list.contains("ingrid-mbox"), "{uio_list}");

    // 2. Hard DE10-Nano GHRD command fails honestly with hardware-required error.
    let ghrd_out = sim.run_cli_flag(&["ghrd", "status"]);
    assert!(!ghrd_out.status.success());
    let ghrd_err = String::from_utf8_lossy(&ghrd_out.stderr);
    assert!(
        ghrd_err.contains("DE10-Nano hardware"),
        "expected hardware-required error, got: {ghrd_err}"
    );

    // 3. core status -> core release -> mbox status (via INGRID_SIM_SOCKET env fallback).
    let status0 = assert_ok("core status", &sim.run_cli_flag(&["core", "status"]));
    assert!(status0.contains("CORE_RELEASED no"), "{status0}");
    assert!(status0.contains("RESTART_CAPABLE yes"), "{status0}");

    let rel = assert_ok("core release", &sim.run_cli_flag(&["core", "release"]));
    assert!(rel.contains("CORE_RELEASED yes"), "{rel}");

    let mbox_st = assert_ok("mbox status (env)", &sim.run_cli_env(&["mbox", "status"]));
    assert!(mbox_st.contains("CORE_READY: yes"), "{mbox_st}");

    // 4. BRAM write & readback through CLI.
    assert_ok(
        "bram write",
        &sim.run_cli_flag(&[
            "bram",
            "write",
            "--offset",
            "0x8200",
            "--width",
            "64",
            "--value",
            "0x1122334455667788",
        ]),
    );
    let bram_rd = assert_ok(
        "bram read",
        &sim.run_cli_flag(&["bram", "read", "--offset", "0x8200", "--width", "64"]),
    );
    assert!(bram_rd.contains("0x1122334455667788"), "{bram_rd}");

    // 5. Boot payload.bin via --wait-mode irq.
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
    assert!(boot1.contains("advancing"), "{boot1}");

    // 5b. Attempting a second boot without `core restart` or `--force-restage`
    //     is refused before touching BRAM or ringing the doorbell.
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
        "second boot without core restart must fail"
    );
    let blocked_err = String::from_utf8_lossy(&blocked.stderr);
    assert!(
        blocked_err.contains("already active"),
        "expected active-payload message, got: {blocked_err}"
    );
    assert!(
        blocked_err.contains("ingrid-hps core restart"),
        "expected restart hint, got: {blocked_err}"
    );
    let mbox_after_blocked = assert_ok("mbox status after blocked", &sim.run_cli_flag(&["mbox", "status"]));
    assert!(
        mbox_after_blocked.contains("DOORBELL_COUNT: 1"),
        "{mbox_after_blocked}"
    );

    // 6. Warm restart --auto-resume against the same persistent simulator.
    let restart = assert_ok(
        "core restart --auto-resume",
        &sim.run_cli_flag(&["core", "restart", "--auto-resume"]),
    );
    assert!(restart.contains("epoch 0 -> 1"), "{restart}");
    assert!(restart.contains("auto-resume"), "{restart}");

    // 7. Second boot (uart-payload.bin) after warm restart + verify UART TX banner.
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

    let client = SimClient::connect(&sim.socket_path).unwrap();
    let mut tx = client.uart_take_tx(0).unwrap();
    for _ in 0..30 {
        if tx.len() >= 8 {
            break;
        }
        client.step_ns(100_000).unwrap();
        tx.extend_from_slice(&client.uart_take_tx(0).unwrap());
    }
    assert_eq!(tx, b"INGRID\r\n");
}
