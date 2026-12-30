//! Boundary configuration. The Linux roots and `/dev/mem` node are selected
//! through environment variables or CLI options; production defaults remain
//! `/sys`, `/dev`, and `/dev/mem`.

pub const DEFAULT_SYSFS_ROOT: &str = "/sys";
pub const ENV_SYSFS_ROOT: &str = "INGRID_SYSFS_ROOT";
pub const DEFAULT_DEV_ROOT: &str = "/dev";
pub const ENV_DEV_ROOT: &str = "INGRID_DEV_ROOT";
pub const DEFAULT_DEV_MEM: &str = "/dev/mem";
pub const ENV_DEV_MEM: &str = "INGRID_DEV_MEM";
pub const ENV_SIM_SOCKET: &str = "INGRID_SIM_SOCKET";

#[derive(Debug, Clone)]
pub struct BoundaryConfig {
    pub sysfs_root: String,
    pub dev_root: String,
    pub dev_mem_path: String,
}

impl Default for BoundaryConfig {
    fn default() -> Self {
        Self {
            sysfs_root: DEFAULT_SYSFS_ROOT.to_string(),
            dev_root: DEFAULT_DEV_ROOT.to_string(),
            dev_mem_path: DEFAULT_DEV_MEM.to_string(),
        }
    }
}

impl BoundaryConfig {
    pub fn new(
        sysfs_root: impl Into<String>,
        dev_root: impl Into<String>,
        dev_mem_path: impl Into<String>,
    ) -> Self {
        Self {
            sysfs_root: sysfs_root.into(),
            dev_root: dev_root.into(),
            dev_mem_path: dev_mem_path.into(),
        }
    }

    /// Resolves CLI options against the INGRID_* fixture environment variables
    /// and the production defaults. The option overrides the environment.
    pub fn resolve(
        sysfs_root: Option<&str>,
        dev_root: Option<&str>,
    ) -> Self {
        let sysfs = sysfs_root
            .map(str::to_string)
            .or_else(|| std::env::var(ENV_SYSFS_ROOT).ok())
            .unwrap_or_else(|| DEFAULT_SYSFS_ROOT.to_string());
        let dev = dev_root
            .map(str::to_string)
            .or_else(|| std::env::var(ENV_DEV_ROOT).ok())
            .unwrap_or_else(|| DEFAULT_DEV_ROOT.to_string());
        let dev_mem = std::env::var(ENV_DEV_MEM)
            .ok()
            .unwrap_or_else(|| DEFAULT_DEV_MEM.to_string());
        Self {
            sysfs_root: sysfs,
            dev_root: dev,
            dev_mem_path: dev_mem,
        }
    }

    /// Resolves the optional Verilator simulator Unix socket path from an
    /// explicit CLI flag with `INGRID_SIM_SOCKET` environment fallback.
    pub fn resolve_sim_socket(sim_socket: Option<&str>) -> Option<String> {
        sim_socket
            .map(str::to_string)
            .or_else(|| std::env::var(ENV_SIM_SOCKET).ok())
            .filter(|value| !value.trim().is_empty())
    }
}
