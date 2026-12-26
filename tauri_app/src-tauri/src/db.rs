use chrono::Utc;
use rusqlite::{backup::Backup, Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Duration;

pub const APP_VERSION: &str = "0.1.0";
pub const SCHEMA_VERSION: i64 = 1;

const CLOUD_SYNC_MARKERS: &[&str] = &[
    "Library/Mobile Documents",
    "Google Drive",
    "Dropbox",
    "OneDrive",
    "Box Sync",
    "pCloud",
];

pub const SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS import_batches (
    batch_id TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    source_label TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'committed',
    row_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    committed_at TEXT,
    summary_json TEXT,
    operator_note TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS time_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT DEFAULT '',
    project_manager TEXT DEFAULT '',
    description TEXT DEFAULT '',
    stage TEXT DEFAULT '',
    user TEXT DEFAULT '',
    email TEXT DEFAULT '',
    billable TEXT DEFAULT '',
    start_date TEXT DEFAULT '',
    start_time TEXT DEFAULT '',
    end_date TEXT DEFAULT '',
    end_time TEXT DEFAULT '',
    duration_h TEXT DEFAULT '',
    duration_decimal REAL DEFAULT 0.0,
    billable_rate REAL DEFAULT 0.0,
    billable_amount REAL DEFAULT 0.0,
    date_of_creation TEXT DEFAULT '',
    import_batch TEXT DEFAULT '',
    import_date TEXT DEFAULT '',
    import_source TEXT DEFAULT '',
    source_row_id TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_time_entries_batch ON time_entries(import_batch);
CREATE INDEX IF NOT EXISTS idx_time_entries_project ON time_entries(project);
CREATE INDEX IF NOT EXISTS idx_time_entries_user ON time_entries(user);
CREATE INDEX IF NOT EXISTS idx_time_entries_start_date ON time_entries(start_date);

CREATE TABLE IF NOT EXISTS staging_time_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    issue_flag INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'warning',
    issue_type TEXT NOT NULL,
    message TEXT NOT NULL,
    row_ref TEXT DEFAULT '',
    resolution_status TEXT NOT NULL DEFAULT 'open',
    resolution_note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    project TEXT PRIMARY KEY,
    project_manager TEXT DEFAULT '',
    status TEXT DEFAULT '',
    visibility TEXT DEFAULT '',
    stage TEXT DEFAULT '',
    tracked_h REAL DEFAULT 0.0,
    estimated_h REAL DEFAULT 0.0,
    remaining_h REAL DEFAULT 0.0,
    overage_h REAL DEFAULT 0.0,
    progress_pct REAL DEFAULT 0.0,
    project_members TEXT DEFAULT '',
    note TEXT DEFAULT '',
    source_file TEXT DEFAULT '',
    updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS project_onboarding (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT DEFAULT '',
    project_internal TEXT DEFAULT '',
    project_no TEXT DEFAULT '',
    project_code TEXT DEFAULT '',
    status TEXT DEFAULT '',
    director TEXT DEFAULT '',
    pm TEXT DEFAULT '',
    group_company TEXT DEFAULT '',
    project_client TEXT DEFAULT '',
    fees TEXT DEFAULT '',
    total_recd TEXT DEFAULT '',
    total_fee_pending TEXT DEFAULT '',
    raw_json TEXT DEFAULT '{}',
    updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    office TEXT NOT NULL,
    inv_no TEXT DEFAULT '',
    inv_date TEXT DEFAULT '',
    project TEXT DEFAULT '',
    claim_no TEXT DEFAULT '',
    ecpl_amt REAL DEFAULT 0.0,
    tds REAL DEFAULT 0.0,
    gst REAL DEFAULT 0.0,
    inv_amt REAL DEFAULT 0.0,
    to_recv REAL DEFAULT 0.0,
    recd_actual REAL DEFAULT 0.0,
    recd_date TEXT DEFAULT '',
    status TEXT DEFAULT '',
    approval_status TEXT DEFAULT '',
    raw_json TEXT DEFAULT '{}',
    import_batch TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS fixed_monthly_expenses (
    month TEXT PRIMARY KEY,
    fixed_expenses REAL,
    updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS user_benchmarks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS rate_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user TEXT NOT NULL,
    hourly_rate REAL NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT DEFAULT '',
    note TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS computed_snapshots (
    view_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    source_hash TEXT DEFAULT '',
    computed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS connector_runs (
    run_id TEXT PRIMARY KEY,
    connector_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'run',
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    params_json TEXT DEFAULT '{}',
    log_tail TEXT DEFAULT '',
    error_message TEXT DEFAULT ''
);
"#;

pub fn utc_now_iso() -> String {
    Utc::now().format("%Y-%m-%dT%H:%M:%SZ").to_string()
}

pub fn app_support_dir() -> PathBuf {
    let home = std::env::var("HOME").unwrap_or_else(|_| ".".into());
    let dir = PathBuf::from(home)
        .join("Library")
        .join("Application Support")
        .join("TerranixClockifyDashboard");
    let _ = fs::create_dir_all(&dir);
    dir
}

pub fn detect_cloud_sync(path: &Path) -> Option<String> {
    let s = path.to_string_lossy();
    for marker in CLOUD_SYNC_MARKERS {
        if s.contains(marker) {
            return Some((*marker).to_string());
        }
    }
    None
}

pub fn view_js_mapping(filename: &str) -> Option<(&'static str, &'static str)> {
    match filename {
        "dashboard_data.js" => Some(("dashboard", "window.dashboardData")),
        "project_data.js" => Some(("project", "window.projectData")),
        "project_cashflow_data.js" => Some(("cashflow", "window.projectCashflowData")),
        "seasonal_intelligence_data.js" => Some(("seasonal", "window.seasonalIntelligenceData")),
        "user_intelligence_data.js" => Some(("user_intel", "window.userIntelligenceData")),
        _ => None,
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RecentDb {
    pub path: String,
    pub label: String,
    pub read_only: bool,
    pub last_opened: String,
    #[serde(default)]
    pub exists: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
struct AppStateFile {
    #[serde(default)]
    recent_dbs: Vec<RecentDb>,
    #[serde(default)]
    last_db_path: Option<String>,
    #[serde(default)]
    workspace_path: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct DbStatus {
    pub mounted: bool,
    pub db_path: Option<String>,
    pub db_name: String,
    pub size_bytes: u64,
    pub read_only: bool,
    pub encrypted: bool,
    pub warnings: Vec<String>,
    pub meta: HashMap<String, String>,
    pub counts: HashMap<String, i64>,
    pub recent_dbs: Vec<RecentDb>,
    pub app_version: String,
    pub schema_version: i64,
    pub workspace_path: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct ExportResult {
    pub status: String,
    pub dest_path: String,
    pub size_bytes: u64,
    pub sanitized: bool,
    pub encrypted: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct BatchRow {
    pub batch_id: String,
    pub source_type: String,
    pub source_label: String,
    pub status: String,
    pub row_count: i64,
    pub started_at: String,
    pub committed_at: Option<String>,
    pub operator_note: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct RollbackResult {
    pub batch_id: String,
    pub status: String,
    pub deleted_time_entries: usize,
    pub deleted_invoices: usize,
}

struct InnerDb {
    conn: Option<Connection>,
    db_path: Option<PathBuf>,
    read_only: bool,
    encrypted: bool,
    warnings: Vec<String>,
    workspace_path: PathBuf,
}

fn sql_quote_literal(val: &str) -> String {
    format!("'{}'", val.replace('\'', "''"))
}

fn apply_sqlcipher_key(conn: &Connection, password: &str) -> Result<(), String> {
    conn.execute_batch(&format!("PRAGMA key = {};", sql_quote_literal(password)))
        .map_err(|e| format!("Failed to apply encryption key: {}", e))
}

pub struct DbManager {
    inner: Mutex<InnerDb>,
    state_file: PathBuf,
}

impl DbManager {
    pub fn new(default_workspace: PathBuf) -> Self {
        let state_file = app_support_dir().join("app_state.json");
        let persisted = Self::load_state_from(&state_file);
        let workspace_path = persisted
            .workspace_path
            .map(PathBuf::from)
            .filter(|p| p.exists())
            .unwrap_or(default_workspace);

        let manager = Self {
            inner: Mutex::new(InnerDb {
                conn: None,
                db_path: None,
                read_only: false,
                encrypted: false,
                warnings: Vec::new(),
                workspace_path,
            }),
            state_file,
        };

        // Auto-mount last used DB if present (plain SQLite auto-mounts; encrypted DB asks for password)
        if let Some(last) = persisted.last_db_path {
            if Path::new(&last).exists() {
                let _ = manager.open_db(&last, false, None);
            }
        }

        manager
    }

    #[cfg(test)]
    pub fn new_for_test(default_workspace: PathBuf, state_file: PathBuf) -> Self {
        Self {
            inner: Mutex::new(InnerDb {
                conn: None,
                db_path: None,
                read_only: false,
                encrypted: false,
                warnings: Vec::new(),
                workspace_path: default_workspace,
            }),
            state_file,
        }
    }

    fn load_state_from(path: &Path) -> AppStateFile {
        if !path.exists() {
            return AppStateFile::default();
        }
        fs::read_to_string(path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default()
    }

    fn load_state(&self) -> AppStateFile {
        Self::load_state_from(&self.state_file)
    }

    fn save_state(&self, state: &AppStateFile) {
        if let Some(parent) = self.state_file.parent() {
            let _ = fs::create_dir_all(parent);
        }
        if let Ok(json) = serde_json::to_string_pretty(state) {
            let _ = fs::write(&self.state_file, json);
        }
    }

    fn remember_db(&self, path: &Path, label: &str, read_only: bool) {
        let mut state = self.load_state();
        let path_str = path.to_string_lossy().to_string();
        state.recent_dbs.retain(|r| r.path != path_str);
        state.recent_dbs.insert(
            0,
            RecentDb {
                path: path_str.clone(),
                label: label.to_string(),
                read_only,
                last_opened: utc_now_iso(),
                exists: true,
            },
        );
        state.recent_dbs.truncate(15);
        state.last_db_path = Some(path_str);
        self.save_state(&state);
    }

    pub fn list_recent(&self) -> Vec<RecentDb> {
        let state = self.load_state();
        state
            .recent_dbs
            .into_iter()
            .map(|mut r| {
                r.exists = Path::new(&r.path).exists();
                r
            })
            .collect()
    }

    pub fn set_workspace(&self, path: &str) -> Result<DbStatus, String> {
        let trimmed = path.trim();
        if trimmed.is_empty() || trimmed.contains('\0') {
            return Err("Workspace path cannot be empty or contain null bytes.".to_string());
        }
        let p = PathBuf::from(trimmed);
        if !p.exists() || !p.is_dir() {
            return Err(format!("Workspace folder not found: {}", path));
        }
        let canon = fs::canonicalize(&p).unwrap_or(p);
        {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.workspace_path = canon.clone();
        }
        let mut state = self.load_state();
        state.workspace_path = Some(canon.to_string_lossy().to_string());
        self.save_state(&state);
        self.status()
    }

    pub fn get_workspace(&self) -> PathBuf {
        self.inner
            .lock()
            .map(|g| g.workspace_path.clone())
            .unwrap_or_else(|_| PathBuf::from("."))
    }

    pub fn get_mounted_info(&self) -> Result<(PathBuf, bool), String> {
        let inner = self.inner.lock().map_err(|e| e.to_string())?;
        let p = inner
            .db_path
            .clone()
            .ok_or_else(|| "No SQLite database is currently mounted.".to_string())?;
        Ok((p, inner.read_only))
    }

    fn init_schema(conn: &Connection, workspace_label: &str) -> Result<(), String> {
        conn.execute_batch(SCHEMA_SQL).map_err(|e| e.to_string())?;
        let now = utc_now_iso();
        let defaults = [
            ("schema_version", SCHEMA_VERSION.to_string()),
            ("app_version", APP_VERSION.to_string()),
            ("workspace_label", workspace_label.to_string()),
            ("created_at", now.clone()),
            ("last_modified_at", now),
            ("last_batch_id", String::new()),
            ("data_as_of_date", String::new()),
        ];
        for (k, v) in defaults {
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?1, ?2)",
                [k, &v],
            )
            .map_err(|e| e.to_string())?;
        }
        Ok(())
    }

    fn close_inner(inner: &mut InnerDb) {
        if let Some(conn) = inner.conn.take() {
            if !inner.read_only {
                let _ = conn.execute_batch("PRAGMA wal_checkpoint(TRUNCATE);");
            }
            drop(conn);
        }
        inner.db_path = None;
        inner.read_only = false;
        inner.encrypted = false;
        inner.warnings.clear();
    }

    pub fn create_db(
        &self,
        dest_path: &str,
        workspace_label: &str,
        password: Option<&str>,
    ) -> Result<DbStatus, String> {
        let trimmed = dest_path.trim();
        if trimmed.is_empty() || trimmed.contains('\0') {
            return Err("Database path cannot be empty or contain null bytes.".to_string());
        }
        let mut path = PathBuf::from(trimmed);
        if path.extension().is_none() {
            path.set_extension("db");
        }
        if let Some(parent) = path.parent() {
            if !parent.as_os_str().is_empty() {
                fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            }
        }
        let conn = Connection::open(&path).map_err(|e| e.to_string())?;
        let key_opt = password.map(|s| s.trim()).filter(|s| !s.is_empty());
        if let Some(pw) = key_opt {
            apply_sqlcipher_key(&conn, pw)?;
        }
        conn.execute_batch("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;")
            .map_err(|e| e.to_string())?;
        Self::init_schema(&conn, workspace_label)?;

        let mut warnings = Vec::new();
        if let Some(marker) = detect_cloud_sync(&path) {
            warnings.push(format!(
                "Database is inside a cloud-synced folder ({}). Avoid concurrent writes across computers; export snapshots to share.",
                marker
            ));
        }

        let canon = fs::canonicalize(&path).unwrap_or(path);
        {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            Self::close_inner(&mut inner);
            inner.conn = Some(conn);
            inner.db_path = Some(canon.clone());
            inner.read_only = false;
            inner.encrypted = key_opt.is_some();
            inner.warnings = warnings;
        }
        self.remember_db(&canon, workspace_label, false);
        self.status()
    }

    pub fn open_db(
        &self,
        db_path: &str,
        read_only: bool,
        password: Option<&str>,
    ) -> Result<DbStatus, String> {
        let trimmed = db_path.trim();
        if trimmed.is_empty() || trimmed.contains('\0') {
            return Err("Database path cannot be empty or contain null bytes.".to_string());
        }
        let path = PathBuf::from(trimmed);
        if !path.exists() {
            return Err(format!("Database file not found: {}", db_path));
        }
        let canon = fs::canonicalize(&path).unwrap_or(path);
        let mut warnings = Vec::new();

        let os_ro = fs::metadata(&canon)
            .map(|m| m.permissions().readonly())
            .unwrap_or(false);
        let mut effective_ro = read_only || os_ro;
        if os_ro && !read_only {
            warnings.push("File is OS read-only; mounted Read-Only.".to_string());
        }
        if !effective_ro {
            if let Some(marker) = detect_cloud_sync(&canon) {
                warnings.push(format!(
                    "Database is inside a cloud-synced folder ({}). Do not write simultaneously from multiple computers.",
                    marker
                ));
            }
        }

        let key_opt = password.map(|s| s.trim()).filter(|s| !s.is_empty());
        let open_conn = |ro: bool| -> Result<Connection, String> {
            let flags = if ro {
                OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX
            } else {
                OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX
            };
            let c = Connection::open_with_flags(&canon, flags).map_err(|e| e.to_string())?;
            if let Some(pw) = key_opt {
                apply_sqlcipher_key(&c, pw)?;
            }
            Ok(c)
        };

        let mut conn = open_conn(effective_ro)?;
        let has_meta: bool = match conn.query_row(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='schema_meta'",
            [],
            |row| row.get::<_, i64>(0),
        ) {
            Ok(c) => c > 0,
            Err(e) => {
                let msg = e.to_string().to_lowercase();
                if msg.contains("file is not a database") || msg.contains("encrypted") || msg.contains("not a database") {
                    return Err("Database is encrypted or password is incorrect.".to_string());
                }
                return Err(e.to_string());
            }
        };
        if !has_meta {
            return Err(
                "Selected SQLite file is missing `schema_meta` and is not a compatible dashboard database."
                    .to_string(),
            );
        }

        let meta = Self::read_meta_conn(&conn);
        let db_ver: i64 = meta
            .get("schema_version")
            .and_then(|v| v.parse().ok())
            .unwrap_or(0);

        if db_ver > SCHEMA_VERSION {
            if !effective_ro {
                drop(conn);
                conn = open_conn(true)?;
                effective_ro = true;
            }
            warnings.push(format!(
                "Database schema v{} is newer than this app (v{}). Mounted Read-Only.",
                db_ver, SCHEMA_VERSION
            ));
        } else if db_ver < SCHEMA_VERSION && !effective_ro {
            let label = meta
                .get("workspace_label")
                .cloned()
                .unwrap_or_else(|| "Workspace".to_string());
            Self::init_schema(&conn, &label)?;
            warnings.push(format!(
                "Upgraded older schema v{} -> v{} safely.",
                db_ver, SCHEMA_VERSION
            ));
        }

        if !effective_ro {
            let _ = conn.execute_batch("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;");
        }

        let label = meta
            .get("workspace_label")
            .cloned()
            .unwrap_or_else(|| {
                canon
                    .file_stem()
                    .map(|s| s.to_string_lossy().to_string())
                    .unwrap_or_else(|| "Workspace".to_string())
            });

        {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            Self::close_inner(&mut inner);
            inner.conn = Some(conn);
            inner.db_path = Some(canon.clone());
            inner.read_only = effective_ro;
            inner.encrypted = key_opt.is_some();
            inner.warnings = warnings;
        }
        self.remember_db(&canon, &label, effective_ro);
        self.status()
    }

    pub fn detach(&self) -> Result<DbStatus, String> {
        {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            Self::close_inner(&mut inner);
        }
        self.status()
    }

    pub fn export_snapshot(
        &self,
        dest_path: &str,
        sanitize: bool,
        export_password: Option<&str>,
    ) -> Result<ExportResult, String> {
        let mut dest = PathBuf::from(dest_path.trim());
        if dest.extension().is_none() {
            dest.set_extension("db");
        }
        if let Some(parent) = dest.parent() {
            fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let key_opt = export_password.map(|s| s.trim()).filter(|s| !s.is_empty());

        let inner = self.inner.lock().map_err(|e| e.to_string())?;
        let src = inner
            .conn
            .as_ref()
            .ok_or_else(|| "No SQLite database is currently mounted.".to_string())?;
        if let Some(src_path) = &inner.db_path {
            if let Ok(canon_dest) = fs::canonicalize(&dest) {
                if &canon_dest == src_path {
                    return Err("Destination must differ from the currently mounted database.".to_string());
                }
            }
        }

        if let Some(pw) = key_opt {
            let _ = fs::remove_file(&dest);
            // Pre-create empty file so ATTACH works even when `src` was opened without SQLITE_OPEN_CREATE
            fs::OpenOptions::new()
                .create(true)
                .truncate(true)
                .write(true)
                .open(&dest)
                .map_err(|e| format!("Failed to create export DB file: {}", e))?;
            let attach_sql = format!(
                "ATTACH DATABASE {} AS export_db KEY {};",
                sql_quote_literal(&dest.to_string_lossy()),
                sql_quote_literal(pw)
            );
            src.execute_batch(&attach_sql)
                .map_err(|e| format!("Failed to attach encrypted export DB: {}", e))?;
            let export_res = src.execute_batch("SELECT sqlcipher_export('export_db');");
            let _ = src.execute_batch("DETACH DATABASE export_db;");
            export_res.map_err(|e| format!("Failed to export encrypted snapshot: {}", e))?;

            let dst_conn = Connection::open(&dest).map_err(|e| e.to_string())?;
            apply_sqlcipher_key(&dst_conn, pw)?;
            if sanitize {
                dst_conn
                    .execute_batch(
                        "UPDATE time_entries SET billable_rate = 0, billable_amount = 0, email = '';
                         DELETE FROM rate_history;
                         DELETE FROM connector_runs;
                         INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('sanitized', 'true');",
                    )
                    .map_err(|e| e.to_string())?;
            }
            dst_conn
                .execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('exported_at', ?1)",
                    [utc_now_iso()],
                )
                .map_err(|e| e.to_string())?;
            let _ = dst_conn.execute_batch("PRAGMA wal_checkpoint(TRUNCATE);");
        } else {
            let mut dst_conn = Connection::open(&dest).map_err(|e| e.to_string())?;
            {
                let backup = Backup::new(src, &mut dst_conn).map_err(|e| e.to_string())?;
                backup
                    .run_to_completion(100, Duration::from_millis(5), None)
                    .map_err(|e| e.to_string())?;
            }
            if sanitize {
                dst_conn
                    .execute_batch(
                        "UPDATE time_entries SET billable_rate = 0, billable_amount = 0, email = '';
                         DELETE FROM rate_history;
                         DELETE FROM connector_runs;
                         INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('sanitized', 'true');",
                    )
                    .map_err(|e| e.to_string())?;
            }
            dst_conn
                .execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('exported_at', ?1)",
                    [utc_now_iso()],
                )
                .map_err(|e| e.to_string())?;
            let _ = dst_conn.execute_batch("PRAGMA wal_checkpoint(TRUNCATE);");
        }

        let size_bytes = fs::metadata(&dest).map(|m| m.len()).unwrap_or(0);
        Ok(ExportResult {
            status: "exported".to_string(),
            dest_path: dest.to_string_lossy().to_string(),
            size_bytes,
            sanitized: sanitize,
            encrypted: key_opt.is_some(),
        })
    }

    pub fn encrypt_current_db(&self, new_password: &str) -> Result<DbStatus, String> {
        let pw = new_password.trim();
        if pw.chars().count() < 8 {
            return Err("Database password must be at least 8 characters long.".to_string());
        }
        let (src_path, temp_path) = {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            if inner.read_only {
                return Err("Cannot encrypt a database mounted Read-Only.".to_string());
            }
            let src_path = inner
                .db_path
                .clone()
                .ok_or_else(|| "No database is currently mounted.".to_string())?;
            let temp_path = src_path.with_extension("db.enc_tmp");
            if inner.encrypted {
                let conn = inner.conn.as_ref().unwrap();
                conn.execute_batch(&format!("PRAGMA rekey = {};", sql_quote_literal(pw)))
                    .map_err(|e| format!("Failed to rekey database: {}", e))?;
                return self.status();
            }
            (src_path, temp_path)
        };

        self.export_snapshot(&temp_path.to_string_lossy(), false, Some(pw))?;
        self.detach()?;
        let _ = fs::remove_file(src_path.with_extension("db-wal"));
        let _ = fs::remove_file(src_path.with_extension("db-shm"));
        fs::rename(&temp_path, &src_path).map_err(|e| e.to_string())?;
        self.open_db(&src_path.to_string_lossy(), false, Some(pw))
    }

    fn read_meta_conn(conn: &Connection) -> HashMap<String, String> {
        let mut map = HashMap::new();
        if let Ok(mut stmt) = conn.prepare("SELECT key, value FROM schema_meta") {
            if let Ok(rows) = stmt.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))) {
                for item in rows.flatten() {
                    map.insert(item.0, item.1);
                }
            }
        }
        map
    }

    pub fn get_snapshot_raw(&self, view_key: &str) -> Option<String> {
        let inner = self.inner.lock().ok()?;
        let conn = inner.conn.as_ref()?;
        conn.query_row(
            "SELECT payload_json FROM computed_snapshots WHERE view_key = ?1",
            [view_key],
            |r| r.get::<_, String>(0),
        )
        .ok()
    }

    pub fn status(&self) -> Result<DbStatus, String> {
        let recent = self.list_recent();
        let inner = self.inner.lock().map_err(|e| e.to_string())?;
        let ws = inner.workspace_path.to_string_lossy().to_string();

        let Some(conn) = inner.conn.as_ref() else {
            return Ok(DbStatus {
                mounted: false,
                db_path: None,
                db_name: String::new(),
                size_bytes: 0,
                read_only: false,
                encrypted: false,
                warnings: Vec::new(),
                meta: HashMap::new(),
                counts: HashMap::new(),
                recent_dbs: recent,
                app_version: APP_VERSION.to_string(),
                schema_version: SCHEMA_VERSION,
                workspace_path: ws,
            });
        };

        let meta = Self::read_meta_conn(conn);
        let mut counts = HashMap::new();
        for tbl in [
            "time_entries",
            "projects",
            "project_onboarding",
            "invoices",
            "fixed_monthly_expenses",
            "user_benchmarks",
            "import_batches",
            "computed_snapshots",
            "audit_issues",
        ] {
            let c: i64 = conn
                .query_row(&format!("SELECT COUNT(*) FROM {}", tbl), [], |r| r.get(0))
                .unwrap_or(0);
            counts.insert(tbl.to_string(), c);
        }

        let db_path = inner.db_path.as_ref().map(|p| p.to_string_lossy().to_string());
        let db_name = inner
            .db_path
            .as_ref()
            .and_then(|p| p.file_name())
            .map(|n| n.to_string_lossy().to_string())
            .unwrap_or_default();
        let size_bytes = inner
            .db_path
            .as_ref()
            .and_then(|p| fs::metadata(p).ok())
            .map(|m| m.len())
            .unwrap_or(0);

        Ok(DbStatus {
            mounted: true,
            db_path,
            db_name,
            size_bytes,
            read_only: inner.read_only,
            encrypted: inner.encrypted,
            warnings: inner.warnings.clone(),
            meta,
            counts,
            recent_dbs: recent,
            app_version: APP_VERSION.to_string(),
            schema_version: SCHEMA_VERSION,
            workspace_path: ws,
        })
    }

    pub fn list_batches(&self) -> Result<Vec<BatchRow>, String> {
        let inner = self.inner.lock().map_err(|e| e.to_string())?;
        let Some(conn) = inner.conn.as_ref() else {
            return Ok(Vec::new());
        };
        let mut stmt = conn
            .prepare(
                "SELECT batch_id, source_type, source_label, status, row_count, started_at, committed_at, COALESCE(operator_note,'')
                 FROM import_batches ORDER BY started_at DESC LIMIT 50",
            )
            .map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map([], |r| {
                Ok(BatchRow {
                    batch_id: r.get(0)?,
                    source_type: r.get(1)?,
                    source_label: r.get(2)?,
                    status: r.get(3)?,
                    row_count: r.get(4)?,
                    started_at: r.get(5)?,
                    committed_at: r.get(6)?,
                    operator_note: r.get(7)?,
                })
            })
            .map_err(|e| e.to_string())?;
        Ok(rows.flatten().collect())
    }

    pub fn rollback_batch(&self, batch_id: &str) -> Result<RollbackResult, String> {
        let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
        if inner.read_only {
            return Err("Database is mounted Read-Only.".to_string());
        }
        let conn = inner
            .conn
            .as_mut()
            .ok_or_else(|| "No database is mounted.".to_string())?;
        let tx = conn.transaction().map_err(|e| e.to_string())?;
        let deleted_time_entries = tx
            .execute("DELETE FROM time_entries WHERE import_batch = ?1", [batch_id])
            .map_err(|e| e.to_string())?;
        let deleted_invoices = tx
            .execute("DELETE FROM invoices WHERE import_batch = ?1", [batch_id])
            .map_err(|e| e.to_string())?;
        tx.execute(
            "UPDATE import_batches SET status = 'reverted' WHERE batch_id = ?1",
            [batch_id],
        )
        .map_err(|e| e.to_string())?;
        tx.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('last_modified_at', ?1)",
            [utc_now_iso()],
        )
        .map_err(|e| e.to_string())?;
        tx.commit().map_err(|e| e.to_string())?;

        Ok(RollbackResult {
            batch_id: batch_id.to_string(),
            status: "reverted".to_string(),
            deleted_time_entries,
            deleted_invoices,
        })
    }

    pub fn record_connector_run(
        &self,
        run_id: &str,
        connector_id: &str,
        mode: &str,
        status: &str,
        started_at: &str,
        finished_at: Option<&str>,
        params_json: &str,
        log_tail: &str,
        error_message: &str,
    ) {
        if let Ok(inner) = self.inner.lock() {
            if inner.read_only {
                return;
            }
            if let Some(conn) = inner.conn.as_ref() {
                let tail: String = log_tail
                    .chars()
                    .rev()
                    .take(8000)
                    .collect::<String>()
                    .chars()
                    .rev()
                    .collect();
                let _ = conn.execute(
                    "INSERT OR REPLACE INTO connector_runs
                     (run_id, connector_id, mode, status, started_at, finished_at, params_json, log_tail, error_message)
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
                    rusqlite::params![
                        run_id,
                        connector_id,
                        mode,
                        status,
                        started_at,
                        finished_at,
                        params_json,
                        tail,
                        error_message
                    ],
                );
            }
        }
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

    fn make_manager(tmp: &TempDirGuard) -> DbManager {
        DbManager::new_for_test(tmp.path().to_path_buf(), tmp.path().join("app_state.json"))
    }

    #[test]
    fn create_export_sanitize_and_verify_ro() {
        let tmp = TempDirGuard::new("terranix_db_sanitize");
        let mgr = make_manager(&tmp);
        let db_file = tmp.path().join("main.db");
        let st = mgr.create_db(&db_file.to_string_lossy(), "Studio Test", None).unwrap();
        assert!(st.mounted);
        assert!(!st.read_only);
        assert!(!st.encrypted);

        {
            let inner = mgr.inner.lock().unwrap();
            let conn = inner.conn.as_ref().unwrap();
            conn.execute(
                "INSERT INTO time_entries (project, user, email, billable_rate, billable_amount, import_batch)
                 VALUES ('Proj A', 'Test User', 'test@example.com', 150.0, 450.0, 'batch_1')",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO invoices (office, inv_no, inv_amt, import_batch)
                 VALUES ('AMD', 'INV-001', 1000.0, 'batch_1')",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO rate_history (user, hourly_rate, effective_from)
                 VALUES ('Test User', 150.0, '2026-01-01')",
                [],
            )
            .unwrap();
        }
        mgr.record_connector_run("run_1", "workspace_seed", "full", "success", "2026-01-01T00:00:00Z", None, "{}", "ok", "");

        let exported = tmp.path().join("sanitized.db");
        let res = mgr.export_snapshot(&exported.to_string_lossy(), true, None).unwrap();
        assert!(res.sanitized);
        assert!(!res.encrypted);
        assert!(res.size_bytes > 0);

        let st_ro = mgr.open_db(&exported.to_string_lossy(), true, None).unwrap();
        assert!(st_ro.mounted);
        assert!(st_ro.read_only);
        assert_eq!(st_ro.meta.get("sanitized").map(String::as_str), Some("true"));

        let inner = mgr.inner.lock().unwrap();
        let conn = inner.conn.as_ref().unwrap();
        let (rate, amt, email): (f64, f64, String) = conn
            .query_row(
                "SELECT billable_rate, billable_amount, email FROM time_entries LIMIT 1",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!(rate, 0.0);
        assert_eq!(amt, 0.0);
        assert_eq!(email, "");

        let rh_count: i64 = conn.query_row("SELECT COUNT(*) FROM rate_history", [], |r| r.get(0)).unwrap();
        let cr_count: i64 = conn.query_row("SELECT COUNT(*) FROM connector_runs", [], |r| r.get(0)).unwrap();
        assert_eq!(rh_count, 0);
        assert_eq!(cr_count, 0);
    }

    #[test]
    fn ro_db_rejects_write_operations() {
        let tmp = TempDirGuard::new("terranix_db_ro");
        let mgr = make_manager(&tmp);
        let db_file = tmp.path().join("ro.db");
        mgr.create_db(&db_file.to_string_lossy(), "RO Test", None).unwrap();
        mgr.open_db(&db_file.to_string_lossy(), true, None).unwrap();

        assert!(mgr.rollback_batch("batch_1").is_err());

        mgr.record_connector_run("run_ro", "workspace_seed", "full", "success", "2026-01-01T00:00:00Z", None, "{}", "ok", "");
        let inner = mgr.inner.lock().unwrap();
        let conn = inner.conn.as_ref().unwrap();
        let cr_count: i64 = conn.query_row("SELECT COUNT(*) FROM connector_runs", [], |r| r.get(0)).unwrap();
        assert_eq!(cr_count, 0);
    }

    #[test]
    fn open_db_rejects_foreign_sqlite_without_schema_meta() {
        let tmp = TempDirGuard::new("terranix_db_foreign");
        let foreign = tmp.path().join("foreign.db");
        let conn = Connection::open(&foreign).unwrap();
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)", []).unwrap();
        drop(conn);

        let mgr = make_manager(&tmp);
        let err = mgr.open_db(&foreign.to_string_lossy(), false, None).unwrap_err();
        assert!(err.contains("schema_meta"));
    }

    #[test]
    fn open_db_mounts_newer_schema_as_read_only_with_warning() {
        let tmp = TempDirGuard::new("terranix_db_newer");
        let mgr = make_manager(&tmp);
        let db_file = tmp.path().join("newer.db");
        mgr.create_db(&db_file.to_string_lossy(), "Future", None).unwrap();
        {
            let inner = mgr.inner.lock().unwrap();
            let conn = inner.conn.as_ref().unwrap();
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?1)",
                [(SCHEMA_VERSION + 1).to_string()],
            )
            .unwrap();
        }
        mgr.detach().unwrap();

        let st = mgr.open_db(&db_file.to_string_lossy(), false, None).unwrap();
        assert!(st.read_only);
        assert!(st.warnings.iter().any(|w| w.contains("newer")));
    }

    #[test]
    fn open_db_upgrades_older_schema_version_zero() {
        let tmp = TempDirGuard::new("terranix_db_older");
        let mgr = make_manager(&tmp);
        let db_file = tmp.path().join("older.db");
        let conn = Connection::open(&db_file).unwrap();
        conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)", []).unwrap();
        conn.execute("INSERT INTO schema_meta (key, value) VALUES ('schema_version', '0')", []).unwrap();
        conn.execute("INSERT INTO schema_meta (key, value) VALUES ('workspace_label', 'Legacy')", []).unwrap();
        drop(conn);

        let st = mgr.open_db(&db_file.to_string_lossy(), false, None).unwrap();
        assert!(!st.read_only);
        assert!(st.warnings.iter().any(|w| w.contains("Upgraded")));
        assert!(st.counts.contains_key("time_entries"));
    }

    #[test]
    fn export_snapshot_rejects_overwriting_mounted_db() {
        let tmp = TempDirGuard::new("terranix_db_self_export");
        let mgr = make_manager(&tmp);
        let db_file = tmp.path().join("self.db");
        mgr.create_db(&db_file.to_string_lossy(), "Self", None).unwrap();

        let err = mgr.export_snapshot(&db_file.to_string_lossy(), false, None).unwrap_err();
        assert!(err.contains("differ"));
    }

    #[test]
    fn rollback_batch_deletes_only_matching_batch_and_marks_reverted() {
        let tmp = TempDirGuard::new("terranix_db_rollback");
        let mgr = make_manager(&tmp);
        let db_file = tmp.path().join("rb.db");
        mgr.create_db(&db_file.to_string_lossy(), "Rollback", None).unwrap();

        {
            let inner = mgr.inner.lock().unwrap();
            let conn = inner.conn.as_ref().unwrap();
            conn.execute(
                "INSERT INTO import_batches (batch_id, source_type, source_label, status, row_count, started_at)
                 VALUES ('b1', 'excel', 'Jan', 'committed', 1, '2026-01-01T00:00:00Z'),
                        ('b2', 'excel', 'Feb', 'committed', 1, '2026-02-01T00:00:00Z')",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO time_entries (project, user, import_batch)
                 VALUES ('P1', 'U1', 'b1'), ('P2', 'U2', 'b2')",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO invoices (office, inv_no, import_batch)
                 VALUES ('AMD', 'I1', 'b1'), ('MUM', 'I2', 'b2')",
                [],
            )
            .unwrap();
        }

        let res = mgr.rollback_batch("b1").unwrap();
        assert_eq!(res.status, "reverted");
        assert_eq!(res.deleted_time_entries, 1);
        assert_eq!(res.deleted_invoices, 1);

        let batches = mgr.list_batches().unwrap();
        let b1 = batches.iter().find(|b| b.batch_id == "b1").unwrap();
        let b2 = batches.iter().find(|b| b.batch_id == "b2").unwrap();
        assert_eq!(b1.status, "reverted");
        assert_eq!(b2.status, "committed");

        let inner = mgr.inner.lock().unwrap();
        let conn = inner.conn.as_ref().unwrap();
        let te_left: i64 = conn.query_row("SELECT COUNT(*) FROM time_entries", [], |r| r.get(0)).unwrap();
        let inv_left: i64 = conn.query_row("SELECT COUNT(*) FROM invoices", [], |r| r.get(0)).unwrap();
        assert_eq!(te_left, 1);
        assert_eq!(inv_left, 1);
    }

    #[test]
    fn odd_inputs_and_invalid_paths() {
        let tmp = TempDirGuard::new("terranix_db_odd");
        let mgr = make_manager(&tmp);
        let odd_file = tmp.path().join("Studio 'A' café 📊.db");
        let odd_label = "Studio \"Quote\" — naïve 🚀";

        let st = mgr.create_db(&odd_file.to_string_lossy(), odd_label, None).unwrap();
        assert!(st.mounted);
        assert_eq!(st.meta.get("workspace_label").map(String::as_str), Some(odd_label));

        assert!(mgr.create_db("", "x", None).is_err());
        assert!(mgr.create_db("   ", "x", None).is_err());
        assert!(mgr.open_db("", false, None).is_err());
        assert!(mgr.open_db(&tmp.path().join("missing.db").to_string_lossy(), false, None).is_err());
        assert!(mgr.set_workspace("").is_err());
        assert!(mgr.set_workspace(&tmp.path().join("missing_dir").to_string_lossy()).is_err());
    }

    #[test]
    fn sqlcipher_encrypted_create_open_and_reject_wrong_key() {
        let tmp = TempDirGuard::new("terranix_sqlcipher");
        let mgr = make_manager(&tmp);
        let enc_file = tmp.path().join("secret.db");
        let st = mgr.create_db(&enc_file.to_string_lossy(), "Secret Studio", Some("MasterKey!2026")).unwrap();
        assert!(st.encrypted);
        mgr.detach().unwrap();

        // Raw file must NOT be readable without key or with wrong key
        assert!(mgr.open_db(&enc_file.to_string_lossy(), false, None).is_err());
        assert!(mgr.open_db(&enc_file.to_string_lossy(), false, Some("WrongKey!999")).is_err());

        // Correct key mounts cleanly
        let ok = mgr.open_db(&enc_file.to_string_lossy(), false, Some("MasterKey!2026")).unwrap();
        assert!(ok.encrypted);
        assert_eq!(ok.meta.get("workspace_label").map(String::as_str), Some("Secret Studio"));
    }

    #[test]
    fn encrypt_plain_db_and_export_with_separate_password() {
        let tmp = TempDirGuard::new("terranix_sqlcipher_export");
        let mgr = make_manager(&tmp);
        let plain_file = tmp.path().join("plain.db");
        mgr.create_db(&plain_file.to_string_lossy(), "Upgrade Me", None).unwrap();
        {
            let inner = mgr.inner.lock().unwrap();
            let conn = inner.conn.as_ref().unwrap();
            conn.execute(
                "INSERT INTO time_entries (project, user, email, billable_rate, billable_amount)
                 VALUES ('SecretProj', 'Alice', 'alice@example.com', 500.0, 1000.0)",
                [],
            )
            .unwrap();
        }

        // Convert plain -> encrypted in-place
        let enc_st = mgr.encrypt_current_db("OwnerMaster!2026").unwrap();
        assert!(enc_st.encrypted);

        // Export sanitized snapshot with a DIFFERENT colleague sharing password
        let shared = tmp.path().join("colleague.db");
        let exp = mgr.export_snapshot(&shared.to_string_lossy(), true, Some("ShareTemp!888")).unwrap();
        assert!(exp.encrypted);
        assert!(exp.sanitized);

        // Colleague file opens ONLY with sharing password, NOT master or empty
        assert!(mgr.open_db(&shared.to_string_lossy(), true, None).is_err());
        assert!(mgr.open_db(&shared.to_string_lossy(), true, Some("OwnerMaster!2026")).is_err());
        let col_st = mgr.open_db(&shared.to_string_lossy(), true, Some("ShareTemp!888")).unwrap();
        assert!(col_st.encrypted);
        assert!(col_st.read_only);
        assert_eq!(col_st.meta.get("sanitized").map(String::as_str), Some("true"));
    }

    #[test]
    fn detect_cloud_sync_catches_known_providers() {
        assert!(detect_cloud_sync(Path::new("/Users/a/Library/Mobile Documents/com~apple~CloudDocs/x.db")).is_some());
        assert!(detect_cloud_sync(Path::new("/Users/a/Dropbox/work/x.db")).is_some());
        assert!(detect_cloud_sync(Path::new("/Users/a/Google Drive/My Drive/x.db")).is_some());
        assert!(detect_cloud_sync(Path::new("/Users/a/OneDrive/x.db")).is_some());
        assert!(detect_cloud_sync(Path::new("/Users/a/Documents/LocalData/x.db")).is_none());
    }
}
