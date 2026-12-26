use crate::db::app_support_dir;
use argon2::{
    password_hash::{PasswordHash, PasswordHasher, PasswordVerifier, SaltString},
    Argon2,
};
use rand_core::OsRng;
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

const MIN_PASSPHRASE_LEN: usize = 8;
const DEFAULT_AUTO_LOCK_MINUTES: u64 = 15;

#[derive(Debug, Clone, Serialize, Deserialize)]
struct SecurityConfigFile {
    passphrase_hash: String,
    #[serde(default = "default_auto_lock")]
    auto_lock_minutes: u64,
    #[serde(default)]
    touch_id_enabled: bool,
}

fn default_auto_lock() -> u64 {
    DEFAULT_AUTO_LOCK_MINUTES
}

#[derive(Debug, Clone, Serialize)]
pub struct AuthStatus {
    pub state: String, // "needs_setup" | "locked" | "unlocked"
    pub auto_lock_minutes: u64,
    pub touch_id_enabled: bool,
    pub touch_id_available: bool,
    pub failed_attempts: u32,
    pub lockout_remaining_secs: u64,
}

struct AuthInner {
    config: Option<SecurityConfigFile>,
    unlocked: bool,
    failed_attempts: u32,
    lockout_until_epoch: u64,
    last_activity_epoch: u64,
}

pub struct AuthManager {
    config_file: PathBuf,
    inner: Mutex<AuthInner>,
}

fn now_epoch() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn backoff_seconds(failed_attempts: u32) -> u64 {
    match failed_attempts {
        0..=4 => 0,
        5 => 5,
        6 => 15,
        7 => 30,
        _ => 60,
    }
}

fn hash_passphrase(passphrase: &str) -> Result<String, String> {
    let salt = SaltString::generate(&mut OsRng);
    Argon2::default()
        .hash_password(passphrase.as_bytes(), &salt)
        .map(|h| h.to_string())
        .map_err(|e| format!("Failed to hash passphrase: {}", e))
}

fn verify_passphrase(passphrase: &str, phc_hash: &str) -> bool {
    let Ok(parsed) = PasswordHash::new(phc_hash) else {
        return false;
    };
    Argon2::default()
        .verify_password(passphrase.as_bytes(), &parsed)
        .is_ok()
}

fn touchid_helper_path() -> Option<PathBuf> {
    if let Ok(exe) = std::env::current_exe() {
        if let Some(macos_dir) = exe.parent() {
            let bundled = macos_dir.join("terranix-touchid");
            if bundled.exists() {
                return Some(bundled);
            }
            let resources = macos_dir.parent().map(|p| p.join("Resources").join("terranix-touchid"));
            if let Some(r) = resources {
                if r.exists() {
                    return Some(r);
                }
            }
        }
    }
    None
}

pub fn touch_id_available() -> bool {
    let Some(helper) = touchid_helper_path() else {
        return false;
    };
    Command::new(helper)
        .arg("check")
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false)
}

fn run_touch_id_prompt(reason: &str) -> Result<(), String> {
    let helper = touchid_helper_path()
        .ok_or_else(|| "Touch ID helper is unavailable on this build. Use your passphrase.".to_string())?;
    let out = Command::new(helper)
        .args(["auth", reason])
        .output()
        .map_err(|e| format!("Failed to start Touch ID prompt: {}", e))?;
    if out.status.success() {
        Ok(())
    } else {
        let msg = String::from_utf8_lossy(&out.stderr).trim().to_string();
        Err(if msg.is_empty() {
            "Touch ID authentication was cancelled or failed.".to_string()
        } else {
            msg
        })
    }
}

impl AuthManager {
    pub fn new() -> Self {
        Self::with_config_file(app_support_dir().join("security.json"))
    }

    pub fn with_config_file(config_file: PathBuf) -> Self {
        let config = Self::load_config(&config_file);
        Self {
            config_file,
            inner: Mutex::new(AuthInner {
                config,
                unlocked: false,
                failed_attempts: 0,
                lockout_until_epoch: 0,
                last_activity_epoch: now_epoch(),
            }),
        }
    }

    fn load_config(path: &Path) -> Option<SecurityConfigFile> {
        if !path.exists() {
            return None;
        }
        fs::read_to_string(path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
    }

    fn save_config(&self, cfg: &SecurityConfigFile) -> Result<(), String> {
        if let Some(parent) = self.config_file.parent() {
            fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let json = serde_json::to_string_pretty(cfg).map_err(|e| e.to_string())?;
        // Write with restrictive permissions on Unix (owner read/write only)
        fs::write(&self.config_file, json).map_err(|e| e.to_string())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(&self.config_file, fs::Permissions::from_mode(0o600));
        }
        Ok(())
    }

    fn maybe_auto_lock(inner: &mut AuthInner) {
        if !inner.unlocked {
            return;
        }
        let mins = inner
            .config
            .as_ref()
            .map(|c| c.auto_lock_minutes)
            .unwrap_or(DEFAULT_AUTO_LOCK_MINUTES);
        if mins == 0 {
            return;
        }
        let now = now_epoch();
        if now.saturating_sub(inner.last_activity_epoch) >= mins.saturating_mul(60) {
            inner.unlocked = false;
        }
    }

    pub fn is_unlocked(&self) -> bool {
        let Ok(mut inner) = self.inner.lock() else {
            return false;
        };
        Self::maybe_auto_lock(&mut inner);
        inner.unlocked
    }

    pub fn require_unlocked(&self) -> Result<(), String> {
        let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
        Self::maybe_auto_lock(&mut inner);
        if inner.config.is_none() {
            return Err("App passphrase setup required before opening data.".to_string());
        }
        if !inner.unlocked {
            return Err("App is locked. Please unlock to continue.".to_string());
        }
        inner.last_activity_epoch = now_epoch();
        Ok(())
    }

    pub fn record_activity(&self) {
        if let Ok(mut inner) = self.inner.lock() {
            if inner.unlocked {
                Self::maybe_auto_lock(&mut inner);
                if inner.unlocked {
                    inner.last_activity_epoch = now_epoch();
                }
            }
        }
    }

    pub fn status(&self) -> AuthStatus {
        let mut inner = self.inner.lock().unwrap();
        Self::maybe_auto_lock(&mut inner);
        let now = now_epoch();
        let remaining = inner.lockout_until_epoch.saturating_sub(now);
        let state = if inner.config.is_none() {
            "needs_setup"
        } else if inner.unlocked {
            "unlocked"
        } else {
            "locked"
        };
        AuthStatus {
            state: state.to_string(),
            auto_lock_minutes: inner
                .config
                .as_ref()
                .map(|c| c.auto_lock_minutes)
                .unwrap_or(DEFAULT_AUTO_LOCK_MINUTES),
            touch_id_enabled: inner
                .config
                .as_ref()
                .map(|c| c.touch_id_enabled)
                .unwrap_or(false),
            touch_id_available: touch_id_available(),
            failed_attempts: inner.failed_attempts,
            lockout_remaining_secs: remaining,
        }
    }

    pub fn setup_passphrase(&self, passphrase: &str, touch_id_enabled: bool) -> Result<AuthStatus, String> {
        if passphrase.chars().count() < MIN_PASSPHRASE_LEN {
            return Err(format!(
                "Passphrase must be at least {} characters long.",
                MIN_PASSPHRASE_LEN
            ));
        }
        let hash = hash_passphrase(passphrase)?;
        let cfg = SecurityConfigFile {
            passphrase_hash: hash,
            auto_lock_minutes: DEFAULT_AUTO_LOCK_MINUTES,
            touch_id_enabled,
        };
        {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            if inner.config.is_some() {
                return Err("Passphrase is already configured. Use Change Passphrase instead.".to_string());
            }
            self.save_config(&cfg)?;
            inner.config = Some(cfg);
            inner.unlocked = true;
            inner.failed_attempts = 0;
            inner.lockout_until_epoch = 0;
            inner.last_activity_epoch = now_epoch();
        }
        Ok(self.status())
    }

    pub fn unlock_with_passphrase(&self, passphrase: &str) -> Result<AuthStatus, String> {
        let now = now_epoch();
        let phc_hash = {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            let cfg = inner
                .config
                .as_ref()
                .ok_or_else(|| "Passphrase not configured yet.".to_string())?;
            if inner.lockout_until_epoch > now {
                let wait = inner.lockout_until_epoch - now;
                return Err(format!(
                    "Too many failed attempts. Please wait {} second(s) and try again.",
                    wait
                ));
            }
            cfg.passphrase_hash.clone()
        };

        if verify_passphrase(passphrase, &phc_hash) {
            {
                let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
                inner.unlocked = true;
                inner.failed_attempts = 0;
                inner.lockout_until_epoch = 0;
                inner.last_activity_epoch = now_epoch();
            }
            Ok(self.status())
        } else {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.failed_attempts = inner.failed_attempts.saturating_add(1);
            let wait = backoff_seconds(inner.failed_attempts);
            if wait > 0 {
                inner.lockout_until_epoch = now_epoch().saturating_add(wait);
                Err(format!(
                    "Incorrect passphrase. Locked out for {} second(s).",
                    wait
                ))
            } else {
                Err("Incorrect passphrase.".to_string())
            }
        }
    }

    pub fn unlock_with_touch_id(&self) -> Result<AuthStatus, String> {
        {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            let cfg = inner
                .config
                .as_ref()
                .ok_or_else(|| "Passphrase not configured yet.".to_string())?;
            if !cfg.touch_id_enabled {
                return Err("Touch ID unlock is disabled in Settings.".to_string());
            }
        }
        run_touch_id_prompt("Unlock Terranix Clockify Dashboard")?;
        {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.unlocked = true;
            inner.failed_attempts = 0;
            inner.lockout_until_epoch = 0;
            inner.last_activity_epoch = now_epoch();
        }
        Ok(self.status())
    }

    pub fn lock(&self) -> AuthStatus {
        if let Ok(mut inner) = self.inner.lock() {
            inner.unlocked = false;
        }
        self.status()
    }

    pub fn change_passphrase(&self, current: &str, new_pass: &str) -> Result<AuthStatus, String> {
        self.require_unlocked()?;
        if new_pass.chars().count() < MIN_PASSPHRASE_LEN {
            return Err(format!(
                "New passphrase must be at least {} characters long.",
                MIN_PASSPHRASE_LEN
            ));
        }
        let phc_hash = {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner
                .config
                .as_ref()
                .ok_or_else(|| "Passphrase not configured.".to_string())?
                .passphrase_hash
                .clone()
        };
        if !verify_passphrase(current, &phc_hash) {
            return Err("Current passphrase is incorrect.".to_string());
        }
        let new_hash = hash_passphrase(new_pass)?;
        {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            if let Some(cfg) = inner.config.as_mut() {
                cfg.passphrase_hash = new_hash;
                let snapshot = cfg.clone();
                self.save_config(&snapshot)?;
            }
        }
        Ok(self.status())
    }

    pub fn update_settings(&self, auto_lock_minutes: Option<u64>, touch_id_enabled: Option<bool>) -> Result<AuthStatus, String> {
        self.require_unlocked()?;
        {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            if let Some(cfg) = inner.config.as_mut() {
                if let Some(mins) = auto_lock_minutes {
                    cfg.auto_lock_minutes = mins.min(240);
                }
                if let Some(tid) = touch_id_enabled {
                    cfg.touch_id_enabled = tid;
                }
                let snapshot = cfg.clone();
                self.save_config(&snapshot)?;
            }
        }
        Ok(self.status())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use uuid::Uuid;

    struct TempDirGuard(PathBuf);
    impl TempDirGuard {
        fn new(prefix: &str) -> Self {
            let dir = std::env::temp_dir().join(format!("{}_{}", prefix, Uuid::new_v4().simple()));
            fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
    }
    impl Drop for TempDirGuard {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn setup_lock_unlock_and_change_passphrase() {
        let tmp = TempDirGuard::new("auth_flow");
        let auth = AuthManager::with_config_file(tmp.0.join("security.json"));
        assert_eq!(auth.status().state, "needs_setup");
        assert!(auth.require_unlocked().is_err());

        // Short passphrase rejected
        assert!(auth.setup_passphrase("short", false).is_err());

        let st = auth.setup_passphrase("StrongPass!2026", false).unwrap();
        assert_eq!(st.state, "unlocked");
        assert!(auth.require_unlocked().is_ok());

        // Verify raw passphrase is NOT stored on disk
        let raw = fs::read_to_string(tmp.0.join("security.json")).unwrap();
        assert!(!raw.contains("StrongPass!2026"));
        assert!(raw.contains("$argon2id$"));

        // Lock blocks access
        assert_eq!(auth.lock().state, "locked");
        assert!(auth.require_unlocked().is_err());

        // Wrong password fails
        assert!(auth.unlock_with_passphrase("wrong-password").is_err());
        assert_eq!(auth.status().failed_attempts, 1);

        // Correct password unlocks & resets counter
        let u = auth.unlock_with_passphrase("StrongPass!2026").unwrap();
        assert_eq!(u.state, "unlocked");
        assert_eq!(u.failed_attempts, 0);

        // Change passphrase requires current
        assert!(auth.change_passphrase("wrong-curr", "NewStrongPass!2027").is_err());
        assert!(auth.change_passphrase("StrongPass!2026", "NewStrongPass!2027").is_ok());
        auth.lock();
        assert!(auth.unlock_with_passphrase("StrongPass!2026").is_err());
        assert!(auth.unlock_with_passphrase("NewStrongPass!2027").is_ok());
    }

    #[test]
    fn brute_force_backoff_triggers_after_five_failures() {
        let tmp = TempDirGuard::new("auth_backoff");
        let auth = AuthManager::with_config_file(tmp.0.join("security.json"));
        auth.setup_passphrase("CorrectHorseBattery", false).unwrap();
        auth.lock();

        for i in 1..=5 {
            let err = auth.unlock_with_passphrase("wrong").unwrap_err();
            if i == 5 {
                assert!(err.contains("Locked out"), "expected lockout msg, got: {}", err);
            }
        }
        assert!(auth.status().lockout_remaining_secs > 0);
        // Even correct password is blocked during lockout window
        let err = auth.unlock_with_passphrase("CorrectHorseBattery").unwrap_err();
        assert!(err.contains("Too many failed attempts"), "got: {}", err);
    }
}
