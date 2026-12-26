//! Render the authoritative platform constants for the Rust crate.
//!
//! `build.py` (`PlatformMapConfig`) and `pybuild.mapgen` remain the single
//! source of truth for the HPS/FPGA contract. This build script invokes that
//! renderer into Cargo's `OUT_DIR`, so a clean checkout can run `cargo check`
//! or `cargo test` without first running Python/Ninja to populate the ignored
//! `build/generated/` directory. The Python/Ninja `register-map` target still
//! produces the same `build/generated/ingrid_platform.rs` view for inspection
//! and for graph dependencies.

use std::env;
use std::path::PathBuf;
use std::process::Command;

fn main() {
    let manifest_dir = PathBuf::from(
        env::var_os("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR is set by Cargo"),
    );
    let root = manifest_dir
        .join("../..")
        .canonicalize()
        .expect("repository root must exist above hps/ingrid-hps");

    // The generated constants depend on the project description and the
    // renderer/schema under pybuild. Track them so edits regenerate promptly.
    println!("cargo:rerun-if-changed={}", root.join("build.py").display());
    println!("cargo:rerun-if-changed={}", root.join("pybuild").display());

    let out = PathBuf::from(env::var_os("OUT_DIR").expect("OUT_DIR is set by Cargo"))
        .join("ingrid_platform.rs");
    let python = env::var_os("INGRID_PYTHON")
        .or_else(|| env::var_os("PYTHON"))
        .unwrap_or_else(|| "python3".into());

    let status = Command::new(&python)
        .arg("-m")
        .arg("pybuild.mapgen")
        .arg("--root")
        .arg(&root)
        .arg("--rust-out")
        .arg(&out)
        .current_dir(&root)
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .status()
        .unwrap_or_else(|err| {
            panic!(
                "failed to run Python ({}) to render the HPS platform constants: {err}",
                python.to_string_lossy()
            )
        });
    assert!(
        status.success(),
        "pybuild.mapgen failed while rendering the HPS platform constants"
    );
}
