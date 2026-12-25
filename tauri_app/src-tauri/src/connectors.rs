use crate::db::{utc_now_iso, DbManager};
use crate::keychain;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use uuid::Uuid;

#[derive(Debug, Clone, Serialize)]
pub struct ParamHint {
    pub name: String,
    pub label: String,
    pub placeholder: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct ConnectorSpec {
    pub id: String,
    pub display_name: String,
    pub category: String,
    pub description: String,
    pub modes: Vec<String>,
    pub requires_secret: Vec<String>,
    pub params_hint: Vec<ParamHint>,
    pub available: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ActiveJob {
    pub run_id: String,
    pub connector_id: String,
    pub mode: String,
    pub status: String,
    pub started_at: String,
    pub finished_at: Option<String>,
    pub step_index: usize,
    pub step_total: usize,
    pub error_message: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct JobStatus {
    pub running: bool,
    pub job: Option<ActiveJob>,
    pub logs: Vec<String>,
}

struct RunnerInner {
    job: Option<ActiveJob>,
    logs: Vec<String>,
    cancel_flag: bool,
    child_pid: Option<u32>,
}

pub struct JobRunner {
    inner: Arc<Mutex<RunnerInner>>,
}

impl Default for JobRunner {
    fn default() -> Self {
        Self::new()
    }
}

impl JobRunner {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(Mutex::new(RunnerInner {
                job: None,
                logs: Vec::new(),
                cancel_flag: false,
                child_pid: None,
            })),
        }
    }

    pub fn registry(&self, workspace: &Path) -> Vec<ConnectorSpec> {
        vec![
            ConnectorSpec {
                id: "workspace_seed".into(),
                display_name: "Import Current Workspace into SQLite".into(),
                category: "ingest".into(),
                description: "Loads existing CSV/XLSX master files (collated timesheets, projects, onboarding, AMD/MUM invoices, fixed expenses, benchmarks) and cached *.js snapshots into the active DB.".into(),
                modes: vec!["full".into(), "snapshots_only".into()],
                requires_secret: vec![],
                params_hint: vec![],
                available: workspace.join("Clockify export").exists()
                    && workspace.join("desktop_app").join("seed_from_workspace.py").exists(),
            },
            ConnectorSpec {
                id: "clockify_live".into(),
                display_name: "Clockify Live API Sync".into(),
                category: "ingest".into(),
                description: "Runs fetch_live_data.py using credentials injected from macOS Keychain (never saved inside .db or .app).".into(),
                modes: vec!["run".into()],
                requires_secret: vec!["CLOCKIFY_API_KEY".into(), "CLOCKIFY_WORKSPACE_ID".into()],
                params_hint: vec![],
                available: workspace.join("fetch_live_data.py").exists(),
            },
            ConnectorSpec {
                id: "terranix_monthly".into(),
                display_name: "Terranix Monthly Excel Reconcile & Merge".into(),
                category: "audit".into(),
                description: "Wraps process_terranix_month.py with Audit, Dry-Run, and Commit modes. Commit automatically syncs back into SQLite.".into(),
                modes: vec!["audit".into(), "dry-run".into(), "commit".into()],
                requires_secret: vec![],
                params_hint: vec![
                    ParamHint {
                        name: "month_dir".into(),
                        label: "Month folder path".into(),
                        placeholder: "Clockify export/Timesheet chkd/Nov 2026".into(),
                    },
                    ParamHint {
                        name: "batch_id".into(),
                        label: "Batch ID (optional)".into(),
                        placeholder: "Terranix_2026_11".into(),
                    },
                ],
                available: workspace
                    .join("Clockify export")
                    .join("converter")
                    .join("process_terranix_month.py")
                    .exists(),
            },
            ConnectorSpec {
                id: "es_timesheets".into(),
                display_name: "Custom ES Timesheets Converter".into(),
                category: "ingest".into(),
                description: "Runs convert_es_timesheets.py to normalize custom Excel timesheet workbooks.".into(),
                modes: vec!["run".into()],
                requires_secret: vec![],
                params_hint: vec![],
                available: workspace.join("convert_es_timesheets.py").exists(),
            },
            ConnectorSpec {
                id: "rebuild_analytics".into(),
                display_name: "Rebuild Analytics DAG & DB Snapshots".into(),
                category: "transform".into(),
                description: "Runs collate_data (--from-collated) -> collate_project_data -> generate_cashflow_data -> collate_user_intelligence -> collate_seasonal_intelligence, then caches into SQLite computed_snapshots.".into(),
                modes: vec!["all".into(), "cashflow_and_seasonal".into(), "user_intelligence".into()],
                requires_secret: vec![],
                params_hint: vec![],
                available: workspace.join("collate_data.py").exists(),
            },
            ConnectorSpec {
                id: "export_cockpit_html".into(),
                display_name: "Export Shareable Standalone HTML".into(),
                category: "export".into(),
                description: "Runs build_cockpit_export.py to generate self-contained HTML cockpit files in export/ for colleagues.".into(),
                modes: vec!["run".into()],
                requires_secret: vec![],
                params_hint: vec![],
                available: workspace.join("build_cockpit_export.py").exists(),
            },
        ]
    }

    pub fn status(&self) -> JobStatus {
        let g = self.inner.lock().unwrap();
        let running = g
            .job
            .as_ref()
            .map(|j| j.status == "running")
            .unwrap_or(false);
        let start = g.logs.len().saturating_sub(300);
        JobStatus {
            running,
            job: g.job.clone(),
            logs: g.logs[start..].to_vec(),
        }
    }

    pub fn cancel(&self) -> bool {
        let pid = {
            let mut g = self.inner.lock().unwrap();
            g.cancel_flag = true;
            if let Some(job) = g.job.as_mut() {
                if job.status == "running" {
                    job.status = "cancelled".into();
                }
            }
            g.child_pid
        };
        if let Some(pid) = pid {
            let _ = Command::new("/bin/kill")
                .args(["-TERM", &pid.to_string()])
                .status();
            return true;
        }
        false
    }

    fn build_commands(
        workspace: &Path,
        db_path: &Path,
        connector_id: &str,
        mode: &str,
        params: &HashMap<String, String>,
    ) -> Result<Vec<Vec<String>>, String> {
        let py = "python3".to_string();
        let ws = workspace.to_string_lossy().to_string();
        let db = db_path.to_string_lossy().to_string();
        let script = |rel: &str| workspace.join(rel).to_string_lossy().to_string();

        let cmds = match connector_id {
            "workspace_seed" => {
                let mut c = vec![
                    py,
                    "-m".into(),
                    "desktop_app.seed_from_workspace".into(),
                    "--db".into(),
                    db,
                    "--workspace".into(),
                    ws,
                ];
                if mode == "snapshots_only" {
                    c.push("--only-snapshots".into());
                }
                vec![c]
            }
            "clockify_live" => vec![vec![py, script("fetch_live_data.py")]],
            "terranix_monthly" => {
                let mut c = vec![
                    py.clone(),
                    script("Clockify export/converter/process_terranix_month.py"),
                ];
                if let Some(md) = params.get("month_dir").filter(|s| !s.trim().is_empty()) {
                    let md_trimmed = md.trim();
                    if md_trimmed.contains('\0') {
                        return Err("Invalid month_dir: contains null byte.".into());
                    }
                    let md_path = Path::new(md_trimmed);
                    let resolved = if md_path.is_absolute() {
                        md_path.to_path_buf()
                    } else {
                        workspace.join(md_path)
                    };
                    if !resolved.exists() || !resolved.is_dir() {
                        return Err(format!(
                            "Invalid month_dir: folder does not exist: {}",
                            md_trimmed
                        ));
                    }
                    c.push("--month-dir".into());
                    c.push(md_trimmed.to_string());
                }
                if let Some(bid) = params.get("batch_id").filter(|s| !s.trim().is_empty()) {
                    let bid_trimmed = bid.trim();
                    let valid = bid_trimmed
                        .chars()
                        .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | '-'));
                    if !valid {
                        return Err(format!(
                            "Invalid batch_id '{}': only [A-Za-z0-9_.-]+ are allowed.",
                            bid_trimmed
                        ));
                    }
                    c.push("--batch-id".into());
                    c.push(bid_trimmed.to_string());
                }
                match mode {
                    "audit" => c.push("--audit".into()),
                    "commit" => c.push("--commit".into()),
                    _ => c.push("--dry-run".into()),
                }
                let mut list = vec![c];
                if mode == "commit" {
                    list.push(vec![
                        py,
                        "-m".into(),
                        "desktop_app.seed_from_workspace".into(),
                        "--db".into(),
                        db,
                        "--workspace".into(),
                        ws,
                    ]);
                }
                list
            }
            "es_timesheets" => vec![vec![py, script("convert_es_timesheets.py")]],
            "rebuild_analytics" => {
                let mut list = match mode {
                    "cashflow_and_seasonal" => vec![
                        vec![py.clone(), script("generate_cashflow_data.py")],
                        vec![py.clone(), script("collate_seasonal_intelligence.py")],
                    ],
                    "user_intelligence" => {
                        vec![vec![py.clone(), script("collate_user_intelligence.py")]]
                    }
                    _ => vec![
                        vec![py.clone(), script("collate_data.py"), "--from-collated".into()],
                        vec![py.clone(), script("collate_project_data.py")],
                        vec![py.clone(), script("generate_cashflow_data.py")],
                        vec![py.clone(), script("collate_user_intelligence.py")],
                        vec![py.clone(), script("collate_seasonal_intelligence.py")],
                    ],
                };
                list.push(vec![
                    py,
                    "-m".into(),
                    "desktop_app.seed_from_workspace".into(),
                    "--db".into(),
                    db,
                    "--workspace".into(),
                    ws,
                    "--only-snapshots".into(),
                ]);
                list
            }
            "export_cockpit_html" => vec![vec![py, script("build_cockpit_export.py")]],
            other => return Err(format!("Unknown connector: {}", other)),
        };

        Ok(cmds)
    }

    pub fn start(
        &self,
        db_manager: Arc<DbManager>,
        connector_id: String,
        mode: String,
        params: HashMap<String, String>,
    ) -> Result<JobStatus, String> {
        let (db_path, read_only) = db_manager.get_mounted_info()?;
        if read_only && connector_id != "export_cockpit_html" {
            return Err("Cannot run data-writing connectors while DB is mounted Read-Only.".into());
        }
        let workspace: PathBuf = db_manager.get_workspace();
        let cmds = Self::build_commands(&workspace, &db_path, &connector_id, &mode, &params)?;

        let run_id = format!("run_{}", &Uuid::new_v4().simple().to_string()[..10]);
        let started_at = utc_now_iso();
        let params_json = serde_json::to_string(&params).unwrap_or_else(|_| "{}".into());

        {
            let mut g = self.inner.lock().unwrap();
            if g.job
                .as_ref()
                .map(|j| j.status == "running")
                .unwrap_or(false)
            {
                return Err("Another connector job is already running.".into());
            }
            g.logs.clear();
            g.cancel_flag = false;
            g.child_pid = None;
            g.job = Some(ActiveJob {
                run_id: run_id.clone(),
                connector_id: connector_id.clone(),
                mode: mode.clone(),
                status: "running".into(),
                started_at: started_at.clone(),
                finished_at: None,
                step_index: 0,
                step_total: cmds.len(),
                error_message: String::new(),
            });
        }

        db_manager.record_connector_run(
            &run_id,
            &connector_id,
            &mode,
            "running",
            &started_at,
            None,
            &params_json,
            "",
            "",
        );

        let inner_arc = Arc::clone(&self.inner);
        thread::spawn(move || {
            let mut final_status = "success".to_string();
            let mut err_msg = String::new();

            for (idx, cmd_args) in cmds.iter().enumerate() {
                {
                    let mut g = inner_arc.lock().unwrap();
                    if g.cancel_flag {
                        final_status = "cancelled".into();
                        break;
                    }
                    if let Some(j) = g.job.as_mut() {
                        j.step_index = idx + 1;
                    }
                    g.logs.push(format!(
                        "--- Step {}/{}: {} ---",
                        idx + 1,
                        cmds.len(),
                        cmd_args.join(" ")
                    ));
                }

                let mut cmd = Command::new(&cmd_args[0]);
                cmd.args(&cmd_args[1..])
                    .current_dir(&workspace)
                    .stdout(Stdio::piped())
                    .stderr(Stdio::piped());
                keychain::inject_env(&mut cmd);

                let mut child = match cmd.spawn() {
                    Ok(c) => c,
                    Err(e) => {
                        final_status = "error".into();
                        err_msg = format!("Failed to start {}: {}", cmd_args[0], e);
                        let mut g = inner_arc.lock().unwrap();
                        g.logs.push(format!("[ERROR] {}", err_msg));
                        break;
                    }
                };

                {
                    let mut g = inner_arc.lock().unwrap();
                    g.child_pid = Some(child.id());
                }

                if let Some(stdout) = child.stdout.take() {
                    let reader = BufReader::new(stdout);
                    for line in reader.lines().map_while(Result::ok) {
                        let trimmed = line.trim();
                        if trimmed.is_empty() {
                            continue;
                        }
                        let formatted = if trimmed.starts_with('{') && trimmed.ends_with('}') {
                            if let Ok(v) = serde_json::from_str::<serde_json::Value>(trimmed) {
                                if let Some(evt) = v.get("event").and_then(|x| x.as_str()) {
                                    let msg = v
                                        .get("message")
                                        .and_then(|x| x.as_str())
                                        .map(|s| s.to_string())
                                        .unwrap_or_else(|| trimmed.to_string());
                                    format!("[{}] {}", evt.to_uppercase(), msg)
                                } else {
                                    trimmed.to_string()
                                }
                            } else {
                                trimmed.to_string()
                            }
                        } else {
                            trimmed.to_string()
                        };
                        let mut g = inner_arc.lock().unwrap();
                        g.logs.push(formatted);
                        if g.logs.len() > 2000 {
                            let drop_n = g.logs.len() - 1000;
                            g.logs.drain(0..drop_n);
                        }
                    }
                }

                if let Some(stderr) = child.stderr.take() {
                    let reader = BufReader::new(stderr);
                    for line in reader.lines().map_while(Result::ok) {
                        let trimmed = line.trim();
                        if !trimmed.is_empty() {
                            let mut g = inner_arc.lock().unwrap();
                            g.logs.push(format!("[stderr] {}", trimmed));
                        }
                    }
                }

                let wait_res = child.wait();
                let cancelled = {
                    let mut g = inner_arc.lock().unwrap();
                    g.child_pid = None;
                    g.cancel_flag
                };
                if cancelled {
                    final_status = "cancelled".into();
                    break;
                }
                match wait_res {
                    Ok(st) if st.success() => {}
                    Ok(st) => {
                        final_status = "error".into();
                        err_msg = format!("Step {}/{} exited with {}", idx + 1, cmds.len(), st);
                        let mut g = inner_arc.lock().unwrap();
                        g.logs.push(format!("[ERROR] {}", err_msg));
                        break;
                    }
                    Err(e) => {
                        final_status = "error".into();
                        err_msg = e.to_string();
                        break;
                    }
                }
            }

            let finished_at = utc_now_iso();
            let log_tail = {
                let mut g = inner_arc.lock().unwrap();
                if let Some(j) = g.job.as_mut() {
                    j.status = final_status.clone();
                    j.finished_at = Some(finished_at.clone());
                    j.error_message = err_msg.clone();
                }
                let start = g.logs.len().saturating_sub(200);
                g.logs[start..].join("\n")
            };

            db_manager.record_connector_run(
                &run_id,
                &connector_id,
                &mode,
                &final_status,
                &started_at,
                Some(&finished_at),
                &params_json,
                &log_tail,
                &err_msg,
            );
        });

        Ok(self.status())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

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
    fn build_commands_validates_month_dir_and_batch_id() {
        let ws = TempDirGuard::new("terranix_conn_ws");
        let month_dir = ws.path().join("Nov 2026");
        fs::create_dir_all(&month_dir).unwrap();
        let db_path = ws.path().join("test.db");

        // Valid relative month_dir and batch_id
        let mut params = HashMap::new();
        params.insert("month_dir".into(), "Nov 2026".into());
        params.insert("batch_id".into(), "Terranix_2026-11.v1".into());
        let cmds = JobRunner::build_commands(ws.path(), &db_path, "terranix_monthly", "dry-run", &params)
            .expect("valid params should succeed");
        assert_eq!(cmds.len(), 1);
        assert!(cmds[0].contains(&"--month-dir".to_string()));
        assert!(cmds[0].contains(&"Nov 2026".to_string()));
        assert!(cmds[0].contains(&"--batch-id".to_string()));
        assert!(cmds[0].contains(&"Terranix_2026-11.v1".to_string()));

        // Valid absolute month_dir
        let mut abs_params = HashMap::new();
        abs_params.insert("month_dir".into(), month_dir.to_string_lossy().to_string());
        assert!(JobRunner::build_commands(ws.path(), &db_path, "terranix_monthly", "audit", &abs_params).is_ok());

        // Nonexistent month_dir
        let mut bad_dir = HashMap::new();
        bad_dir.insert("month_dir".into(), "Missing 2099".into());
        assert!(JobRunner::build_commands(ws.path(), &db_path, "terranix_monthly", "audit", &bad_dir).is_err());

        // Null byte in month_dir
        let mut null_dir = HashMap::new();
        null_dir.insert("month_dir".into(), "Nov 2026\0bad".into());
        assert!(JobRunner::build_commands(ws.path(), &db_path, "terranix_monthly", "audit", &null_dir).is_err());

        // Invalid batch_id values
        for bad_bid in ["bad;id", "a b", "id$(whoami)", "id\nline", "a/b"] {
            let mut bad_params = HashMap::new();
            bad_params.insert("batch_id".into(), bad_bid.into());
            assert!(
                JobRunner::build_commands(ws.path(), &db_path, "terranix_monthly", "audit", &bad_params).is_err(),
                "expected error for batch_id={:?}",
                bad_bid
            );
        }
    }

    #[test]
    fn build_commands_rejects_unknown_connector() {
        let ws = TempDirGuard::new("terranix_conn_unk");
        let db_path = ws.path().join("test.db");
        let res = JobRunner::build_commands(ws.path(), &db_path, "nonexistent_connector", "run", &HashMap::new());
        assert!(res.is_err());
    }
}
