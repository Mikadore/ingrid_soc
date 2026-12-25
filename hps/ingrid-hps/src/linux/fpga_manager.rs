//! Linux FPGA manager / overlay adapter primitives.
//!
//! Linux exposes the FPGA manager class at `/sys/class/fpga_manager/fpgaN`
//! (`name`, `state`). Runtime overlay loading uses the configfs endpoint at
//! `/sys/kernel/config/device-tree/overlays`; docs/05 and image patches record
//! that this project's pinned kernel does not expose that endpoint yet. This
//! adapter reports both facts honestly and never invents hardware parameters.

use std::fs;
use std::path::Path;

use crate::error::FpgaManagerError;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FpgaManagerInfo {
    pub index: usize,
    pub name: String,
    pub state: String,
}

fn read_optional(path: &Path) -> Result<Option<String>, FpgaManagerError> {
    match fs::read_to_string(path) {
        Ok(text) => Ok(Some(text.trim().to_string())),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(err) => Err(FpgaManagerError::Io(err)),
    }
}

/// Discovers FPGA managers through the Linux class interface.
pub fn discover_fpga_managers(sysfs_root: &str) -> Result<Vec<FpgaManagerInfo>, FpgaManagerError> {
    let class_dir = Path::new(sysfs_root).join("class/fpga_manager");
    let entries = match fs::read_dir(&class_dir) {
        Ok(entries) => entries,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            return Err(FpgaManagerError::ManagerNotFound(format!(
                "no FPGA manager class found under {sysfs_root}/class/fpga_manager"
            )))
        }
        Err(err) => return Err(FpgaManagerError::Io(err)),
    };
    let mut managers = Vec::new();
    for entry in entries {
        let entry = entry.map_err(FpgaManagerError::Io)?;
        let file_name = entry.file_name().to_string_lossy().to_string();
        if !file_name.starts_with("fpga") {
            continue;
        }
        let index = match file_name[4..].parse::<usize>() {
            Ok(value) => value,
            Err(_) => continue,
        };
        let dir = class_dir.join(&file_name);
        let name = read_optional(&dir.join("name"))?
            .unwrap_or_else(|| format!("fpga{index}"));
        let state = read_optional(&dir.join("state"))?.unwrap_or_default();
        managers.push(FpgaManagerInfo { index, name, state });
    }
    managers.sort_by_key(|manager| manager.index);
    Ok(managers)
}

/// Reports whether the documented configfs device-tree overlay endpoint is
/// available on this kernel/host. Read-only; does not mount or write configfs.
pub fn overlay_endpoint_available(sysfs_root: &str) -> Result<bool, FpgaManagerError> {
    let endpoint = Path::new(sysfs_root).join("kernel/config/device-tree/overlays");
    match fs::metadata(&endpoint) {
        Ok(meta) if meta.is_dir() => Ok(true),
        Ok(_) => Err(FpgaManagerError::OverlayEndpointUnavailable(format!(
            "{sysfs_root}/kernel/config/device-tree/overlays is not a directory"
        ))),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            Err(FpgaManagerError::OverlayEndpointUnavailable(format!(
                "{sysfs_root}/kernel/config/device-tree/overlays is not exposed (pinned kernel lacks configfs overlay endpoint)"
            )))
        }
        Err(err) => Err(FpgaManagerError::Io(err)),
    }
}
