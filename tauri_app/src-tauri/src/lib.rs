mod auth;
mod connectors;
mod db;
mod keychain;

use auth::{AuthManager, AuthStatus};
use connectors::{ConnectorSpec, JobRunner, JobStatus};
use db::{app_support_dir, view_js_mapping, BatchRow, DbManager, DbStatus, ExportResult, RollbackResult};
use keychain::SecretStatus;
use serde::Serialize;
use std::collections::HashMap;
use std::fs;
use std::path::{Component, Path, PathBuf};
use std::sync::Arc;
use tauri::{http, Manager, State, WebviewUrl, WebviewWindowBuilder};

struct AppState {
    auth: Arc<AuthManager>,
    db: Arc<DbManager>,
    runner: Arc<JobRunner>,
}

const ALLOWED_VIEWS: &[(&str, &str, &str)] = &[
    ("owner_cockpit.html", "Owner Cockpit", "Executive studio health & portfolio"),
    ("finance_cockpit.html", "Finance Cockpit", "Cashflow, invoices, billing & expenses"),
    ("hr_cockpit.html", "HR Cockpit", "Utilization, team health & benchmarks"),
    ("pm_cockpit.html", "PM Cockpit", "Project delivery & budget tracking"),
    ("executive_dashboard.html", "Executive Dashboard", "High-level KPI overview"),
    ("dashboard.html", "Full Analytics Dashboard", "All historical Clockify & Terranix analytics"),
    ("pm_project_dashboard.html", "PM Project Dashboard", "Detailed project hours & stages"),
    ("user_intelligence.html", "User Intelligence", "Individual patterns & benchmarks"),
];

pub fn is_allowed_view(file: &str) -> bool {
    ALLOWED_VIEWS.iter().any(|(f, _, _)| *f == file)
}

fn percent_decode(input: &str) -> Option<String> {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            if i + 2 >= bytes.len() {
                return None;
            }
            let hex = std::str::from_utf8(&bytes[i + 1..i + 3]).ok()?;
            let val = u8::from_str_radix(hex, 16).ok()?;
            out.push(val);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8(out).ok()
}

pub fn resolve_safe_workspace_file(workspace: &Path, raw_path: &str) -> Option<PathBuf> {
    if raw_path.is_empty() || raw_path.contains('\0') {
        return None;
    }
    let decoded = percent_decode(raw_path)?;
    if decoded.is_empty() || decoded.contains('\0') || decoded.contains('\\') {
        return None;
    }
    let rel = decoded.trim_start_matches('/');
    if rel.is_empty() || decoded.starts_with('/') {
        return None;
    }
    let rel_path = Path::new(rel);
    if rel_path.is_absolute() {
        return None;
    }
    for comp in rel_path.components() {
        match comp {
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => return None,
            Component::CurDir | Component::Normal(_) => {}
        }
    }
    let canon_ws = fs::canonicalize(workspace).ok()?;
    let candidate = canon_ws.join(rel_path);
    let canon_full = fs::canonicalize(candidate).ok()?;
    if !canon_full.starts_with(&canon_ws) || !canon_full.is_file() {
        return None;
    }
    Some(canon_full)
}

fn validate_path_arg(path: &str, label: &str) -> Result<String, String> {
    let trimmed = path.trim();
    if trimmed.is_empty() || trimmed.contains('\0') {
        return Err(format!("{} cannot be empty or contain null bytes.", label));
    }
    Ok(trimmed.to_string())
}

fn close_all_view_windows(app: &tauri::AppHandle) {
    for (label, win) in app.webview_windows() {
        if label.starts_with("view-") {
            let _ = win.close();
        }
    }
}

#[derive(Serialize)]
struct ViewInfo {
    file: String,
    label: String,
    description: String,
}

#[derive(Serialize)]
struct AppInfo {
    workspace: String,
    default_db_path: String,
}

fn default_workspace_dir() -> PathBuf {
    if let Ok(cwd) = std::env::current_dir() {
        for cand in [
            cwd.clone(),
            cwd.parent().map(PathBuf::from).unwrap_or_default(),
            cwd.parent()
                .and_then(|p| p.parent())
                .map(PathBuf::from)
                .unwrap_or_default(),
        ] {
            if cand.join("dashboard.html").exists() {
                return cand;
            }
        }
        return cwd;
    }
    PathBuf::from(".")
}

fn mime_for(path: &str) -> &'static str {
    let lower = path.to_lowercase();
    if lower.ends_with(".html") {
        "text/html; charset=utf-8"
    } else if lower.ends_with(".js") || lower.ends_with(".mjs") {
        "application/javascript; charset=utf-8"
    } else if lower.ends_with(".css") {
        "text/css; charset=utf-8"
    } else if lower.ends_with(".json") {
        "application/json; charset=utf-8"
    } else if lower.ends_with(".svg") {
        "image/svg+xml"
    } else if lower.ends_with(".png") {
        "image/png"
    } else if lower.ends_with(".jpg") || lower.ends_with(".jpeg") {
        "image/jpeg"
    } else if lower.ends_with(".woff2") {
        "font/woff2"
    } else {
        "application/octet-stream"
    }
}

// ------------------------------------------------------------------
// Auth / App Lock Commands (always callable)
// ------------------------------------------------------------------
#[tauri::command]
fn auth_status(state: State<'_, AppState>) -> AuthStatus {
    state.auth.status()
}

#[tauri::command]
fn auth_setup(
    state: State<'_, AppState>,
    passphrase: String,
    touch_id_enabled: Option<bool>,
) -> Result<AuthStatus, String> {
    state
        .auth
        .setup_passphrase(&passphrase, touch_id_enabled.unwrap_or(false))
}

#[tauri::command]
fn auth_unlock(state: State<'_, AppState>, passphrase: String) -> Result<AuthStatus, String> {
    state.auth.unlock_with_passphrase(&passphrase)
}

#[tauri::command]
fn auth_unlock_touchid(state: State<'_, AppState>) -> Result<AuthStatus, String> {
    state.auth.unlock_with_touch_id()
}

#[tauri::command]
fn auth_lock(app: tauri::AppHandle, state: State<'_, AppState>) -> AuthStatus {
    close_all_view_windows(&app);
    state.auth.lock()
}

#[tauri::command]
fn auth_heartbeat(state: State<'_, AppState>) -> AuthStatus {
    state.auth.record_activity();
    state.auth.status()
}

#[tauri::command]
fn auth_change_passphrase(
    state: State<'_, AppState>,
    current: String,
    new_passphrase: String,
) -> Result<AuthStatus, String> {
    state.auth.change_passphrase(&current, &new_passphrase)
}

#[tauri::command]
fn auth_update_settings(
    state: State<'_, AppState>,
    auto_lock_minutes: Option<u64>,
    touch_id_enabled: Option<bool>,
) -> Result<AuthStatus, String> {
    state
        .auth
        .update_settings(auto_lock_minutes, touch_id_enabled)
}

// ------------------------------------------------------------------
// Protected Commands (fail-closed until unlocked)
// ------------------------------------------------------------------
#[tauri::command]
fn get_app_info(state: State<'_, AppState>) -> Result<AppInfo, String> {
    state.auth.require_unlocked()?;
    Ok(AppInfo {
        workspace: state.db.get_workspace().to_string_lossy().to_string(),
        default_db_path: app_support_dir()
            .join("terranix_dashboard.db")
            .to_string_lossy()
            .to_string(),
    })
}

#[tauri::command]
fn set_workspace_path(state: State<'_, AppState>, path: String) -> Result<DbStatus, String> {
    state.auth.require_unlocked()?;
    let valid = validate_path_arg(&path, "Workspace path")?;
    state.db.set_workspace(&valid)
}

#[tauri::command]
fn db_status(state: State<'_, AppState>) -> Result<DbStatus, String> {
    state.auth.require_unlocked()?;
    state.db.status()
}

#[tauri::command]
fn db_create(
    state: State<'_, AppState>,
    path: String,
    label: Option<String>,
    password: Option<String>,
) -> Result<DbStatus, String> {
    state.auth.require_unlocked()?;
    let valid = validate_path_arg(&path, "Database path")?;
    let lbl = label
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "Terranix Workspace".into());
    state.db.create_db(&valid, &lbl, password.as_deref())
}

#[tauri::command]
fn db_open(
    state: State<'_, AppState>,
    path: String,
    read_only: Option<bool>,
    password: Option<String>,
) -> Result<DbStatus, String> {
    state.auth.require_unlocked()?;
    let valid = validate_path_arg(&path, "Database path")?;
    state
        .db
        .open_db(&valid, read_only.unwrap_or(false), password.as_deref())
}

#[tauri::command]
fn db_detach(state: State<'_, AppState>) -> Result<DbStatus, String> {
    state.auth.require_unlocked()?;
    state.db.detach()
}

#[tauri::command]
fn db_export(
    state: State<'_, AppState>,
    dest_path: String,
    sanitize: Option<bool>,
    export_password: Option<String>,
) -> Result<ExportResult, String> {
    state.auth.require_unlocked()?;
    let valid = validate_path_arg(&dest_path, "Export destination path")?;
    state
        .db
        .export_snapshot(&valid, sanitize.unwrap_or(false), export_password.as_deref())
}

#[tauri::command]
fn db_encrypt(state: State<'_, AppState>, new_password: String) -> Result<DbStatus, String> {
    state.auth.require_unlocked()?;
    state.db.encrypt_current_db(&new_password)
}

#[tauri::command]
fn db_batches(state: State<'_, AppState>) -> Result<Vec<BatchRow>, String> {
    state.auth.require_unlocked()?;
    state.db.list_batches()
}

#[tauri::command]
fn db_rollback(state: State<'_, AppState>, batch_id: String) -> Result<RollbackResult, String> {
    state.auth.require_unlocked()?;
    state.db.rollback_batch(&batch_id)
}

#[tauri::command]
fn list_connectors(state: State<'_, AppState>) -> Result<Vec<ConnectorSpec>, String> {
    state.auth.require_unlocked()?;
    let ws = state.db.get_workspace();
    Ok(state.runner.registry(&ws))
}

#[tauri::command]
fn run_connector(
    state: State<'_, AppState>,
    connector_id: String,
    mode: String,
    params: Option<HashMap<String, String>>,
) -> Result<JobStatus, String> {
    state.auth.require_unlocked()?;
    state.runner.start(
        Arc::clone(&state.db),
        connector_id,
        mode,
        params.unwrap_or_default(),
    )
}

#[tauri::command]
fn job_status(state: State<'_, AppState>) -> Result<JobStatus, String> {
    state.auth.require_unlocked()?;
    Ok(state.runner.status())
}

#[tauri::command]
fn cancel_job(state: State<'_, AppState>) -> Result<bool, String> {
    state.auth.require_unlocked()?;
    Ok(state.runner.cancel())
}

#[tauri::command]
fn get_secret_status(state: State<'_, AppState>) -> Result<SecretStatus, String> {
    state.auth.require_unlocked()?;
    Ok(keychain::status())
}

#[tauri::command]
fn save_secrets(
    state: State<'_, AppState>,
    api_key: Option<String>,
    workspace_id: Option<String>,
) -> Result<SecretStatus, String> {
    state.auth.require_unlocked()?;
    if let Some(val) = api_key {
        let t = val.trim();
        if t.is_empty() {
            keychain::delete_secret("CLOCKIFY_API_KEY");
        } else {
            keychain::set_secret("CLOCKIFY_API_KEY", t);
        }
    }
    if let Some(val) = workspace_id {
        let t = val.trim();
        if t.is_empty() {
            keychain::delete_secret("CLOCKIFY_WORKSPACE_ID");
        } else {
            keychain::set_secret("CLOCKIFY_WORKSPACE_ID", t);
        }
    }
    Ok(keychain::status())
}

#[tauri::command]
fn list_views(state: State<'_, AppState>) -> Result<Vec<ViewInfo>, String> {
    state.auth.require_unlocked()?;
    let ws = state.db.get_workspace();
    Ok(ALLOWED_VIEWS
        .iter()
        .filter(|(f, _, _)| ws.join(f).exists())
        .map(|(f, l, d)| ViewInfo {
            file: (*f).into(),
            label: (*l).into(),
            description: (*d).into(),
        })
        .collect())
}

#[tauri::command]
fn open_dashboard_window(
    app: tauri::AppHandle,
    state: State<'_, AppState>,
    file: String,
    title: String,
) -> Result<(), String> {
    state.auth.require_unlocked()?;
    if !is_allowed_view(&file) {
        return Err(format!("Blocked opening non-allowlisted view: {}", file));
    }
    let label = format!("view-{}", file.replace(['.', '/'], "-"));
    if let Some(existing) = app.get_webview_window(&label) {
        let _ = existing.set_focus();
        let _ = existing.reload();
        return Ok(());
    }
    let url_str = format!("terranix://localhost/{}", file);
    let url: tauri::Url = url_str.parse().map_err(|e| format!("{:?}", e))?;
    WebviewWindowBuilder::new(&app, label, WebviewUrl::CustomProtocol(url))
        .title(title)
        .inner_size(1340.0, 860.0)
        .min_inner_size(900.0, 600.0)
        .build()
        .map_err(|e| e.to_string())?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let auth = Arc::new(AuthManager::new());
    let db = Arc::new(DbManager::new(default_workspace_dir()));
    let runner = Arc::new(JobRunner::new());
    let auth_for_proto = Arc::clone(&auth);
    let db_for_proto = Arc::clone(&db);

    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(AppState { auth, db, runner })
        .register_uri_scheme_protocol("terranix", move |_ctx, request| {
            // Fail closed: block ALL dashboard content when app is locked
            if !auth_for_proto.is_unlocked() {
                return http::Response::builder()
                    .status(401)
                    .header("Content-Type", "text/plain; charset=utf-8")
                    .body(b"App is locked. Please unlock Terranix Clockify Dashboard first.".to_vec())
                    .unwrap();
            }

            let raw_path = request.uri().path().trim_start_matches('/');
            let file_path = if raw_path.is_empty() {
                "dashboard.html"
            } else {
                raw_path
            };

            if let Some((view_key, var_name)) = view_js_mapping(file_path) {
                if let Some(payload) = db_for_proto.get_snapshot_raw(view_key) {
                    let body = format!("{} = {};\n", var_name, payload);
                    return http::Response::builder()
                        .status(200)
                        .header("Content-Type", "application/javascript; charset=utf-8")
                        .header("Cache-Control", "no-store")
                        .body(body.into_bytes())
                        .unwrap();
                }
            }

            let ws = db_for_proto.get_workspace();
            if let Some(safe_full) = resolve_safe_workspace_file(&ws, file_path) {
                if let Ok(bytes) = fs::read(&safe_full) {
                    return http::Response::builder()
                        .status(200)
                        .header("Content-Type", mime_for(file_path))
                        .header("Cache-Control", "no-store")
                        .body(bytes)
                        .unwrap();
                }
            }

            http::Response::builder()
                .status(404)
                .header("Content-Type", "text/plain; charset=utf-8")
                .body(format!("Not found: {}", file_path).into_bytes())
                .unwrap()
        })
        .invoke_handler(tauri::generate_handler![
            auth_status,
            auth_setup,
            auth_unlock,
            auth_unlock_touchid,
            auth_lock,
            auth_heartbeat,
            auth_change_passphrase,
            auth_update_settings,
            get_app_info,
            set_workspace_path,
            db_status,
            db_create,
            db_open,
            db_detach,
            db_export,
            db_encrypt,
            db_batches,
            db_rollback,
            list_connectors,
            run_connector,
            job_status,
            cancel_job,
            get_secret_status,
            save_secrets,
            list_views,
            open_dashboard_window
        ])
        .run(tauri::generate_context!())
        .expect("error while running Terranix Clockify Dashboard");
}

#[cfg(test)]
mod tests {
    use super::*;
    use uuid::Uuid;

    struct TempDirGuard(PathBuf);

    impl TempDirGuard {
        fn new(prefix: &str) -> Self {
            let dir = std::env::temp_dir().join(format!("{}_{}", prefix, Uuid::new_v4().simple()));
            fs::create_dir_all(&dir).expect("create temp dir");
            Self(dir)
        }
        fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TempDirGuard {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn resolve_safe_workspace_file_allows_normal_and_blocks_traversal() {
        let tmp = TempDirGuard::new("terranix_ws_safe");
        let good = tmp.path().join("dashboard.html");
        fs::write(&good, "<h1>ok</h1>").unwrap();
        let sub = tmp.path().join("assets");
        fs::create_dir_all(&sub).unwrap();
        fs::write(sub.join("app.css"), "body{}").unwrap();

        assert!(resolve_safe_workspace_file(tmp.path(), "dashboard.html").is_some());
        assert!(resolve_safe_workspace_file(tmp.path(), "assets/app.css").is_some());
        assert!(resolve_safe_workspace_file(tmp.path(), "../etc/passwd").is_none());
        assert!(resolve_safe_workspace_file(tmp.path(), "..\\secret").is_none());
        assert!(resolve_safe_workspace_file(tmp.path(), "/etc/passwd").is_none());
        assert!(resolve_safe_workspace_file(tmp.path(), "dashboard.html\0.png").is_none());
        assert!(resolve_safe_workspace_file(tmp.path(), "%2e%2e/secret").is_none());
        assert!(resolve_safe_workspace_file(tmp.path(), "missing.html").is_none());
    }

    #[test]
    fn is_allowed_view_enforces_allowlist() {
        assert!(is_allowed_view("dashboard.html"));
        assert!(is_allowed_view("owner_cockpit.html"));
        assert!(!is_allowed_view("../dashboard.html"));
        assert!(!is_allowed_view("evil.html"));
        assert!(!is_allowed_view(""));
    }
}
