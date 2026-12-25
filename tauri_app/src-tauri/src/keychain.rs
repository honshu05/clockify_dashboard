use serde::Serialize;
use std::collections::HashMap;
use std::process::Command;

const SERVICE_NAME: &str = "TerranixClockifyDashboard";
pub const KNOWN_KEYS: &[&str] = &["CLOCKIFY_API_KEY", "CLOCKIFY_WORKSPACE_ID"];

#[derive(Debug, Clone, Serialize)]
pub struct SecretStatus {
    pub secrets: HashMap<String, bool>,
}

pub fn get_secret(account: &str) -> Option<String> {
    let out = Command::new("/usr/bin/security")
        .args(["find-generic-password", "-s", SERVICE_NAME, "-a", account, "-w"])
        .output()
        .ok()?;
    if out.status.success() {
        let val = String::from_utf8_lossy(&out.stdout).trim().to_string();
        if !val.is_empty() {
            return Some(val);
        }
    }
    std::env::var(account).ok().filter(|v| !v.is_empty())
}

pub fn set_secret(account: &str, value: &str) -> bool {
    Command::new("/usr/bin/security")
        .args([
            "add-generic-password",
            "-U",
            "-s",
            SERVICE_NAME,
            "-a",
            account,
            "-w",
            value,
        ])
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

pub fn delete_secret(account: &str) -> bool {
    Command::new("/usr/bin/security")
        .args(["delete-generic-password", "-s", SERVICE_NAME, "-a", account])
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

pub fn status() -> SecretStatus {
    let mut map = HashMap::new();
    for key in KNOWN_KEYS {
        map.insert((*key).to_string(), get_secret(key).is_some());
    }
    SecretStatus { secrets: map }
}

pub fn inject_env(cmd: &mut Command) {
    for key in KNOWN_KEYS {
        if let Some(val) = get_secret(key) {
            cmd.env(key, val);
        }
    }
}
