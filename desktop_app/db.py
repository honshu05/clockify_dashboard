"""Plug-in / Plug-out SQLite Database Manager for Terranix Clockify Dashboard.

Provides:
- Versioned schema initialization & compatibility guard (`schema_meta`)
- Plug in (open/switch) in Read-Write or Read-Only (`?mode=ro`) mode
- Plug out (atomic snapshot export via SQLite Online Backup API + clean WAL detach)
- Optional sanitized export (strips billing rates/amounts & emails)
- Cloud-sync folder detection warnings (iCloud / Google Drive / Dropbox / OneDrive)
- Batch tracking & one-click atomic rollback by `import_batch`
- Pre-computed dashboard view snapshot cache (`computed_snapshots`)
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from desktop_app import APP_NAME, APP_VERSION, SCHEMA_VERSION

CLOUD_SYNC_MARKERS = (
    "Library/Mobile Documents",
    "Google Drive",
    "Dropbox",
    "OneDrive",
    "Box Sync",
    "pCloud",
)

VIEW_JS_MAP: Dict[str, Tuple[str, str]] = {
    "dashboard": ("dashboard_data.js", "window.dashboardData"),
    "project": ("project_data.js", "window.projectData"),
    "cashflow": ("project_cashflow_data.js", "window.projectCashflowData"),
    "seasonal": ("seasonal_intelligence_data.js", "window.seasonalIntelligenceData"),
    "user_intel": ("user_intelligence_data.js", "window.userIntelligenceData"),
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS import_batches (
    batch_id TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    source_label TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'committed', -- staged | committed | reverted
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
CREATE INDEX IF NOT EXISTS idx_staging_batch ON staging_time_entries(batch_id);

CREATE TABLE IF NOT EXISTS audit_issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'warning', -- info | warning | error
    issue_type TEXT NOT NULL,
    message TEXT NOT NULL,
    row_ref TEXT DEFAULT '',
    resolution_status TEXT NOT NULL DEFAULT 'open', -- open | accepted | ignored | resolved
    resolution_note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_batch ON audit_issues(batch_id);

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
    office TEXT NOT NULL, -- AMD | MUM | OTHER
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
CREATE INDEX IF NOT EXISTS idx_invoices_office ON invoices(office);
CREATE INDEX IF NOT EXISTS idx_invoices_project ON invoices(project);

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
CREATE INDEX IF NOT EXISTS idx_rate_history_user ON rate_history(user);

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
    status TEXT NOT NULL, -- running | success | error | cancelled
    started_at TEXT NOT NULL,
    finished_at TEXT,
    params_json TEXT DEFAULT '{}',
    log_tail TEXT DEFAULT '',
    error_message TEXT DEFAULT ''
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_app_support_dir() -> Path:
    base = Path.home() / "Library" / "Application Support" / "TerranixClockifyDashboard"
    base.mkdir(parents=True, exist_ok=True)
    return base


def detect_cloud_sync_path(path: Path) -> Optional[str]:
    resolved = str(path.expanduser().resolve())
    for marker in CLOUD_SYNC_MARKERS:
        if marker in resolved:
            return marker
    return None


def _sqlite_ro_uri(path: Path) -> str:
    encoded = urllib.parse.quote(str(path.resolve()))
    return f"file:{encoded}?mode=ro"


def init_schema_on_connection(conn: sqlite3.Connection, workspace_label: str = "Workspace") -> None:
    conn.executescript(SCHEMA_SQL)
    now = utc_now_iso()
    defaults = {
        "schema_version": str(SCHEMA_VERSION),
        "app_version": APP_VERSION,
        "workspace_label": workspace_label,
        "created_at": now,
        "last_modified_at": now,
        "last_batch_id": "",
        "data_as_of_date": "",
    }
    for key, value in defaults.items():
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)",
            (key, value),
        )
    conn.commit()


class DBCompatibilityError(Exception):
    """Raised when an opened file is not a compatible dashboard SQLite DB."""


class DBManager:
    """Thread-safe manager for the currently mounted (plugged-in) SQLite database."""

    def __init__(self, state_file: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        self._state_file = state_file or (get_app_support_dir() / "app_state.json")
        self._conn: Optional[sqlite3.Connection] = None
        self._db_path: Optional[Path] = None
        self._read_only: bool = False
        self._warnings: List[str] = []

    # ------------------------------------------------------------------
    # State persistence (recent DB list & last opened DB)
    # ------------------------------------------------------------------
    def _load_state(self) -> Dict[str, Any]:
        if not self._state_file.exists():
            return {"recent_dbs": [], "last_db_path": None}
        try:
            return json.loads(self._state_file.read_text(encoding="utf-8"))
        except Exception:
            return {"recent_dbs": [], "last_db_path": None}

    def _save_state(self, state: Dict[str, Any]) -> None:
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        self._state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")

    def list_recent_dbs(self) -> List[Dict[str, Any]]:
        state = self._load_state()
        out = []
        for item in state.get("recent_dbs", []):
            p = Path(item.get("path", ""))
            out.append({**item, "exists": p.exists()})
        return out

    def _remember_db(self, path: Path, label: str, read_only: bool) -> None:
        state = self._load_state()
        recent = [x for x in state.get("recent_dbs", []) if x.get("path") != str(path)]
        recent.insert(
            0,
            {
                "path": str(path),
                "label": label,
                "read_only": read_only,
                "last_opened": utc_now_iso(),
            },
        )
        state["recent_dbs"] = recent[:15]
        state["last_db_path"] = str(path)
        self._save_state(state)

    def get_last_db_path(self) -> Optional[str]:
        return self._load_state().get("last_db_path")

    # ------------------------------------------------------------------
    # Lifecycle: Create / Plug In / Detach / Plug Out (Snapshot)
    # ------------------------------------------------------------------
    def create_db(self, dest_path: str | Path, workspace_label: str = "Terranix Workspace") -> Dict[str, Any]:
        path = Path(dest_path).expanduser().resolve()
        if not path.suffix:
            path = path.with_suffix(".db")
        path.parent.mkdir(parents=True, exist_ok=True)

        with self._lock:
            self.close_db()
            conn = sqlite3.connect(str(path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            init_schema_on_connection(conn, workspace_label=workspace_label)
            self._conn = conn
            self._db_path = path
            self._read_only = False
            self._warnings = []
            cloud = detect_cloud_sync_path(path)
            if cloud:
                self._warnings.append(
                    f"Database is inside a cloud-synced folder ({cloud}). "
                    "Avoid concurrent edits from multiple computers; export snapshots to share."
                )
            self._remember_db(path, workspace_label, False)
            return self.status()

    def open_db(self, db_path: str | Path, read_only: bool = False) -> Dict[str, Any]:
        path = Path(db_path).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"Database file not found: {path}")

        warnings: List[str] = []
        effective_ro = read_only or (not os.access(path, os.W_OK))
        if effective_ro and not read_only:
            warnings.append("File is not writable by OS permissions; mounted Read-Only.")

        cloud = detect_cloud_sync_path(path)
        if cloud and not effective_ro:
            warnings.append(
                f"Database is inside a cloud-synced folder ({cloud}). "
                "Do not let multiple users write simultaneously."
            )

        # Validate compatibility before disconnecting the currently active DB
        if effective_ro:
            test_conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True, check_same_thread=False)
        else:
            test_conn = sqlite3.connect(str(path), check_same_thread=False)
        test_conn.row_factory = sqlite3.Row

        try:
            row = test_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_meta'"
            ).fetchone()
            if not row:
                raise DBCompatibilityError(
                    "Selected SQLite file is missing `schema_meta` and is not a compatible dashboard database."
                )
            meta = {
                r["key"]: r["value"]
                for r in test_conn.execute("SELECT key, value FROM schema_meta").fetchall()
            }
            db_ver = int(meta.get("schema_version", "0"))
            if db_ver > SCHEMA_VERSION:
                if not effective_ro:
                    test_conn.close()
                    test_conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True, check_same_thread=False)
                    test_conn.row_factory = sqlite3.Row
                    effective_ro = True
                warnings.append(
                    f"Database schema v{db_ver} is newer than this app (v{SCHEMA_VERSION}). Mounted Read-Only."
                )
            elif db_ver < SCHEMA_VERSION and not effective_ro:
                warnings.append(
                    f"Database schema v{db_ver} is older than app v{SCHEMA_VERSION}. "
                    "Schema tables ensured via safe CREATE IF NOT EXISTS."
                )
                init_schema_on_connection(test_conn, meta.get("workspace_label", path.stem))
            if not effective_ro:
                test_conn.execute("PRAGMA journal_mode=WAL;")
                test_conn.execute("PRAGMA foreign_keys=ON;")
        except Exception:
            test_conn.close()
            raise

        with self._lock:
            self.close_db()
            self._conn = test_conn
            self._db_path = path
            self._read_only = effective_ro
            self._warnings = warnings
            label = meta.get("workspace_label", path.stem)
            self._remember_db(path, label, effective_ro)
            return self.status()

    def close_db(self) -> None:
        with self._lock:
            if self._conn is not None:
                if not self._read_only:
                    try:
                        self._conn.commit()
                        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                    except sqlite3.Error:
                        pass
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
            self._conn = None
            self._db_path = None
            self._read_only = False
            self._warnings = []

    def export_snapshot(self, dest_path: str | Path, sanitize: bool = False) -> Dict[str, Any]:
        """Atomically plug-out / snapshot the mounted DB using SQLite Online Backup API."""
        with self._lock:
            if self._conn is None or self._db_path is None:
                raise RuntimeError("No database is currently mounted.")
            dest = Path(dest_path).expanduser().resolve()
            if not dest.suffix:
                dest = dest.with_suffix(".db")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest == self._db_path:
                raise ValueError("Snapshot destination must be different from the currently mounted database.")

            backup_conn = sqlite3.connect(str(dest))
            try:
                self._conn.backup(backup_conn)
                if sanitize:
                    backup_conn.execute(
                        "UPDATE time_entries SET billable_rate = 0, billable_amount = 0, email = ''"
                    )
                    backup_conn.execute("DELETE FROM rate_history")
                    backup_conn.execute("DELETE FROM connector_runs")
                    backup_conn.execute(
                        "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('sanitized', 'true')"
                    )
                backup_conn.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('exported_at', ?)",
                    (utc_now_iso(),),
                )
                backup_conn.commit()
                backup_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            finally:
                backup_conn.close()

            return {
                "status": "exported",
                "dest_path": str(dest),
                "size_bytes": dest.stat().st_size,
                "sanitized": sanitize,
            }

    # ------------------------------------------------------------------
    # Query / Metadata / Snapshot helpers
    # ------------------------------------------------------------------
    @property
    def is_mounted(self) -> bool:
        return self._conn is not None and self._db_path is not None

    @property
    def db_path(self) -> Optional[Path]:
        return self._db_path

    @property
    def read_only(self) -> bool:
        return self._read_only

    def _require_conn(self, write: bool = False) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("No SQLite database is currently mounted.")
        if write and self._read_only:
            raise PermissionError("Database is mounted Read-Only.")
        return self._conn

    def get_meta(self) -> Dict[str, str]:
        with self._lock:
            conn = self._require_conn(write=False)
            rows = conn.execute("SELECT key, value FROM schema_meta").fetchall()
            return {r["key"]: r["value"] for r in rows}

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            conn = self._require_conn(write=True)
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                (key, value),
            )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('last_modified_at', ?)",
                (utc_now_iso(),),
            )
            conn.commit()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            if not self.is_mounted:
                return {
                    "mounted": False,
                    "db_path": None,
                    "read_only": False,
                    "warnings": [],
                    "meta": {},
                    "counts": {},
                    "recent_dbs": self.list_recent_dbs(),
                }
            conn = self._require_conn(write=False)
            meta = self.get_meta()
            counts = {}
            for tbl in (
                "time_entries",
                "projects",
                "project_onboarding",
                "invoices",
                "fixed_monthly_expenses",
                "user_benchmarks",
                "import_batches",
                "computed_snapshots",
                "audit_issues",
            ):
                try:
                    counts[tbl] = conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()["c"]
                except sqlite3.Error:
                    counts[tbl] = 0
            size_bytes = self._db_path.stat().st_size if self._db_path and self._db_path.exists() else 0
            return {
                "mounted": True,
                "db_path": str(self._db_path),
                "db_name": self._db_path.name if self._db_path else "",
                "size_bytes": size_bytes,
                "read_only": self._read_only,
                "warnings": list(self._warnings),
                "meta": meta,
                "counts": counts,
                "app_version": APP_VERSION,
                "schema_version": SCHEMA_VERSION,
                "recent_dbs": self.list_recent_dbs(),
            }

    def list_batches(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._require_conn(write=False)
            rows = conn.execute(
                "SELECT * FROM import_batches ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def rollback_batch(self, batch_id: str) -> Dict[str, Any]:
        with self._lock:
            conn = self._require_conn(write=True)
            batch = conn.execute(
                "SELECT * FROM import_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if not batch:
                raise ValueError(f"Batch not found: {batch_id}")
            if batch["status"] == "reverted":
                return {"batch_id": batch_id, "status": "already_reverted", "deleted_rows": 0}

            with conn:
                cur_t = conn.execute("DELETE FROM time_entries WHERE import_batch = ?", (batch_id,))
                cur_i = conn.execute("DELETE FROM invoices WHERE import_batch = ?", (batch_id,))
                conn.execute(
                    "UPDATE import_batches SET status = 'reverted' WHERE batch_id = ?",
                    (batch_id,),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('last_modified_at', ?)",
                    (utc_now_iso(),),
                )
            return {
                "batch_id": batch_id,
                "status": "reverted",
                "deleted_time_entries": cur_t.rowcount,
                "deleted_invoices": cur_i.rowcount,
            }

    def get_snapshot_raw(self, view_key: str) -> Optional[str]:
        with self._lock:
            if not self.is_mounted:
                return None
            conn = self._require_conn(write=False)
            row = conn.execute(
                "SELECT payload_json FROM computed_snapshots WHERE view_key = ?",
                (view_key,),
            ).fetchone()
            return row["payload_json"] if row else None

    def set_snapshot_raw(self, view_key: str, payload_json: str, source_hash: str = "") -> None:
        with self._lock:
            conn = self._require_conn(write=True)
            conn.execute(
                """
                INSERT OR REPLACE INTO computed_snapshots (view_key, payload_json, source_hash, computed_at)
                VALUES (?, ?, ?, ?)
                """,
                (view_key, payload_json, source_hash, utc_now_iso()),
            )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('last_modified_at', ?)",
                (utc_now_iso(),),
            )
            conn.commit()

    def record_connector_run(
        self,
        run_id: str,
        connector_id: str,
        mode: str,
        status: str,
        started_at: str,
        finished_at: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        log_tail: str = "",
        error_message: str = "",
    ) -> None:
        with self._lock:
            if not self.is_mounted or self._read_only:
                return
            conn = self._require_conn(write=True)
            conn.execute(
                """
                INSERT OR REPLACE INTO connector_runs
                (run_id, connector_id, mode, status, started_at, finished_at, params_json, log_tail, error_message)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    connector_id,
                    mode,
                    status,
                    started_at,
                    finished_at,
                    json.dumps(params or {}),
                    log_tail[-8000:],
                    error_message,
                ),
            )
            conn.commit()

    def list_connector_runs(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._require_conn(write=False)
            rows = conn.execute(
                "SELECT * FROM connector_runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
