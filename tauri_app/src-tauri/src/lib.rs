mod connectors;
mod db;
mod keychain;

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
    db: Arc<DbManager>,
    runner: Arc<JobRunner>,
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
            let hi = (bytes[i + 1] as char).to_digit(16)?;
            let lo = (bytes[i + 2] as char).to_digit(16)?;
            out.push(((hi << 4) | lo) as u8);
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
    if decoded.is_empty()
        || decoded.contains('\0')
        || decoded.starts_with('/')
        || decoded.starts_with('\\')
        || decoded.contains('\\')
    {
        return None;
    }
    let rel = Path::new(&decoded);
    for comp in rel.components() {
        match comp {
            Component::Normal(_) | Component::CurDir => {}
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => return None,
        }
    }
    let canon_ws = fs::canonicalize(workspace).ok()?;
    let canon_full = fs::canonicalize(canon_ws.join(rel)).ok()?;
    if !canon_full.starts_with(&canon_ws) || !canon_full.is_file() {
        return None;
    }
    Some(canon_full)
}

fn validate_path_arg(path: &str, field: &str) -> Result<String, String> {
    let trimmed = path.trim();
    if trimmed.is_empty() {
        return Err(format!("{} cannot be empty.", field));
    }
    if trimmed.contains('\0') {
        return Err(format!("{} contains invalid null byte.", field));
    }
    Ok(trimmed.to_string())
}

fn default_workspace_dir() -> PathBuf {
    // When running from repo (`tauri_app/src-tauri`), walk up to repo root if it exists.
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

#[tauri::command]
fn get_app_info(state: State<'_, AppState>) -> AppInfo {
    AppInfo {
        workspace: state.db.get_workspace().to_string_lossy().to_string(),
        default_db_path: app_support_dir()
            .join("terranix_dashboard.db")
            .to_string_lossy()
            .to_string(),
    }
}

#[tauri::command]
fn set_workspace_path(state: State<'_, AppState>, path: String) -> Result<DbStatus, String> {
    let trimmed = validate_path_arg(&path, "Workspace path")?;
    state.db.set_workspace(&trimmed)
}

#[tauri::command]
fn db_status(state: State<'_, AppState>) -> Result<DbStatus, String> {
    state.db.status()
}

#[tauri::command]
fn db_create(
    state: State<'_, AppState>,
    path: String,
    label: Option<String>,
) -> Result<DbStatus, String> {
    let trimmed = validate_path_arg(&path, "Database path")?;
    let lbl = label
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "Terranix Workspace".into());
    state.db.create_db(&trimmed, &lbl)
}

#[tauri::command]
fn db_open(
    state: State<'_, AppState>,
    path: String,
    read_only: Option<bool>,
) -> Result<DbStatus, String> {
    let trimmed = validate_path_arg(&path, "Database path")?;
    state.db.open_db(&trimmed, read_only.unwrap_or(false))
}

#[tauri::command]
fn db_detach(state: State<'_, AppState>) -> Result<DbStatus, String> {
    state.db.detach()
}

#[tauri::command]
fn db_export(
    state: State<'_, AppState>,
    dest_path: String,
    sanitize: Option<bool>,
) -> Result<ExportResult, String> {
    state
        .db
        .export_snapshot(&dest_path, sanitize.unwrap_or(false))
}

#[tauri::command]
fn db_batches(state: State<'_, AppState>) -> Result<Vec<BatchRow>, String> {
    state.db.list_batches()
}

#[tauri::command]
fn db_rollback(state: State<'_, AppState>, batch_id: String) -> Result<RollbackResult, String> {
    state.db.rollback_batch(&batch_id)
}

#[tauri::command]
fn list_connectors(state: State<'_, AppState>) -> Vec<ConnectorSpec> {
    let ws = state.db.get_workspace();
    state.runner.registry(&ws)
}

#[tauri::command]
fn run_connector(
    state: State<'_, AppState>,
    connector_id: String,
    mode: String,
    params: Option<HashMap<String, String>>,
) -> Result<JobStatus, String> {
    state.runner.start(
        Arc::clone(&state.db),
        connector_id,
        mode,
        params.unwrap_or_default(),
    )
}

#[tauri::command]
fn job_status(state: State<'_, AppState>) -> JobStatus {
    state.runner.status()
}

#[tauri::command]
fn cancel_job(state: State<'_, AppState>) -> bool {
    state.runner.cancel()
}

#[tauri::command]
fn get_secret_status() -> SecretStatus {
    keychain::status()
}

#[tauri::command]
fn save_secrets(api_key: Option<String>, workspace_id: Option<String>) -> SecretStatus {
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
    keychain::status()
}

#[tauri::command]
fn list_views(state: State<'_, AppState>) -> Vec<ViewInfo> {
    let ws = state.db.get_workspace();
    ALLOWED_VIEWS
        .iter()
        .filter(|(f, _, _)| ws.join(f).exists())
        .map(|(f, l, d)| ViewInfo {
            file: (*f).into(),
            label: (*l).into(),
            description: (*d).into(),
        })
        .collect()
}

#[tauri::command]
fn open_dashboard_window(app: tauri::AppHandle, file: String, title: String) -> Result<(), String> {
    if !is_allowed_view(&file) {
        return Err(format!("View is not allowed: {}", file));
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
    let db = Arc::new(DbManager::new(default_workspace_dir()));
    let runner = Arc::new(JobRunner::new());
    let db_for_proto = Arc::clone(&db);

    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(AppState { db, runner })
        .register_uri_scheme_protocol("terranix", move |_ctx, request| {
            let raw_path = request.uri().path().trim_start_matches('/');
            let file_path = if raw_path.is_empty() {
                "dashboard.html"
            } else {
                raw_path
            };

            // Intercept 5 dashboard JS bundles -> serve live from mounted SQLite DB!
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
            if let Some(full) = resolve_safe_workspace_file(&ws, file_path) {
                if let Ok(bytes) = fs::read(&full) {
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
            get_app_info,
            set_workspace_path,
            db_status,
            db_create,
            db_open,
            db_detach,
            db_export,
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
        let ws = TempDirGuard::new("terranix_ws_sec");
        let sub = ws.path().join("assets");
        fs::create_dir_all(&sub).unwrap();
        let ok_file = sub.join("app.js");
        fs::write(&ok_file, "console.log('ok');").unwrap();

        let root_file = ws.path().join("dashboard.html");
        fs::write(&root_file, "<h1>ok</h1>").unwrap();

        let resolved = resolve_safe_workspace_file(ws.path(), "dashboard.html");
        assert_eq!(resolved, Some(fs::canonicalize(&root_file).unwrap()));

        let resolved_sub = resolve_safe_workspace_file(ws.path(), "assets/app.js");
        assert_eq!(resolved_sub, Some(fs::canonicalize(&ok_file).unwrap()));

        assert!(resolve_safe_workspace_file(ws.path(), "../etc/passwd").is_none());
        assert!(resolve_safe_workspace_file(ws.path(), "..\\secret").is_none());
        assert!(resolve_safe_workspace_file(ws.path(), "/etc/passwd").is_none());
        assert!(resolve_safe_workspace_file(ws.path(), "dashboard.html\0.png").is_none());
        assert!(resolve_safe_workspace_file(ws.path(), "%2e%2e/secret").is_none());
        assert!(resolve_safe_workspace_file(ws.path(), "%2E%2E%2Fetc%2Fpasswd").is_none());
        assert!(resolve_safe_workspace_file(ws.path(), "missing.html").is_none());
        assert!(resolve_safe_workspace_file(ws.path(), "").is_none());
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
