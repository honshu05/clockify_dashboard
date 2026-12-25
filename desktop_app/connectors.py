"""Unified Connector Registry & Subprocess Runner (Bridge + JSON-Lines protocol).

Connects existing Clockify, Terranix, ES Excel, Analytics DAG, and Cockpit Exporter scripts
to the currently mounted SQLite database without blocking the UI.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from desktop_app.db import DBManager, utc_now_iso
from desktop_app.keychain import build_subprocess_env


@dataclass
class ConnectorSpec:
    id: str
    display_name: str
    category: str  # ingest | audit | transform | export
    description: str
    modes: List[str] = field(default_factory=lambda: ["run"])
    requires_secret: List[str] = field(default_factory=list)
    params_hint: List[Dict[str, str]] = field(default_factory=list)
    triggers_downstream: List[str] = field(default_factory=list)
    available: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def build_registry(workspace: Path) -> List[ConnectorSpec]:
    return [
        ConnectorSpec(
            id="workspace_seed",
            display_name="Import Current Workspace into SQLite",
            category="ingest",
            description=(
                "Loads existing CSV/XLSX master files (collated timesheets, projects, onboarding, "
                "AMD/MUM invoices, fixed expenses, benchmarks) and cached *.js snapshots into the active DB."
            ),
            modes=["full", "snapshots_only"],
            triggers_downstream=[],
            available=(workspace / "Clockify export").exists(),
        ),
        ConnectorSpec(
            id="clockify_live",
            display_name="Clockify Live API Sync",
            category="ingest",
            description=(
                "Runs fetch_live_data.py using credentials stored in macOS Keychain "
                "(never saved inside the SQLite DB or app bundle)."
            ),
            modes=["run"],
            requires_secret=["CLOCKIFY_API_KEY", "CLOCKIFY_WORKSPACE_ID"],
            triggers_downstream=["rebuild_analytics"],
            available=(workspace / "fetch_live_data.py").exists(),
        ),
        ConnectorSpec(
            id="terranix_monthly",
            display_name="Terranix Monthly Excel Reconcile & Merge",
            category="audit",
            description=(
                "Wraps Clockify export/converter/process_terranix_month.py with safe Audit, Dry-Run, "
                "and Commit modes. Committing automatically syncs back into SQLite."
            ),
            modes=["audit", "dry-run", "commit"],
            params_hint=[
                {
                    "name": "month_dir",
                    "label": "Month folder path",
                    "placeholder": "Clockify export/Timesheet chkd/Nov 2026",
                },
                {
                    "name": "batch_id",
                    "label": "Batch ID (optional)",
                    "placeholder": "Terranix_2026_11",
                },
            ],
            triggers_downstream=["workspace_seed", "rebuild_analytics"],
            available=(workspace / "Clockify export" / "converter" / "process_terranix_month.py").exists(),
        ),
        ConnectorSpec(
            id="es_timesheets",
            display_name="Custom ES Timesheets Converter",
            category="ingest",
            description="Runs convert_es_timesheets.py to normalize custom Excel timesheet workbooks.",
            modes=["run"],
            available=(workspace / "convert_es_timesheets.py").exists(),
        ),
        ConnectorSpec(
            id="rebuild_analytics",
            display_name="Rebuild Analytics DAG & DB Snapshots",
            category="transform",
            description=(
                "Runs the collation pipeline in dependency order: collate_data (--from-collated) → "
                "collate_project_data → generate_cashflow_data → collate_user_intelligence → "
                "collate_seasonal_intelligence, then caches results into computed_snapshots."
            ),
            modes=["all", "cashflow_and_seasonal", "user_intelligence"],
            available=(workspace / "collate_data.py").exists(),
        ),
        ConnectorSpec(
            id="export_cockpit_html",
            display_name="Export Shareable Standalone HTML",
            category="export",
            description=(
                "Runs build_cockpit_export.py to generate self-contained HTML cockpit snapshots "
                "in export/ for colleagues who do not install the app."
            ),
            modes=["run"],
            available=(workspace / "build_cockpit_export.py").exists(),
        ),
    ]


class JobRunner:
    """Runs connector subprocesses on background threads with live logs & cancellation."""

    def __init__(self, workspace: Path, db_manager: DBManager) -> None:
        self.workspace = workspace.resolve()
        self.db_manager = db_manager
        self._lock = threading.RLock()
        self._active_proc: Optional[subprocess.Popen] = None
        self._active_job: Optional[Dict[str, Any]] = None
        self._logs: List[str] = []

    def registry(self) -> List[Dict[str, Any]]:
        return [c.to_dict() for c in build_registry(self.workspace)]

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": self._active_job is not None and self._active_job.get("status") == "running",
                "job": dict(self._active_job) if self._active_job else None,
                "logs": list(self._logs[-300:]),
            }

    def cancel(self) -> bool:
        with self._lock:
            if self._active_proc is not None and self._active_proc.poll() is None:
                self._active_proc.terminate()
                self._append_log("[cancelled] Sent terminate signal to active job.")
                if self._active_job:
                    self._active_job["status"] = "cancelled"
                return True
            return False

    def _append_log(self, line: str) -> None:
        self._logs.append(line.rstrip("\n"))
        if len(self._logs) > 2000:
            self._logs = self._logs[-1000:]

    def _build_commands(
        self, connector_id: str, mode: str, params: Dict[str, Any], db_path: Path
    ) -> List[List[str]]:
        py = sys.executable
        ws = str(self.workspace)

        if connector_id == "workspace_seed":
            cmd = [py, "-m", "desktop_app.seed_from_workspace", "--db", str(db_path), "--workspace", ws]
            if mode == "snapshots_only":
                cmd.append("--only-snapshots")
            return [cmd]

        if connector_id == "clockify_live":
            return [[py, str(self.workspace / "fetch_live_data.py")]]

        if connector_id == "terranix_monthly":
            script = str(self.workspace / "Clockify export" / "converter" / "process_terranix_month.py")
            cmd = [py, script]
            month_dir = (params.get("month_dir") or "").strip()
            if month_dir:
                cmd.extend(["--month-dir", month_dir])
            batch_id = (params.get("batch_id") or "").strip()
            if batch_id:
                cmd.extend(["--batch-id", batch_id])
            if mode == "audit":
                cmd.append("--audit")
            elif mode == "commit":
                cmd.append("--commit")
            else:
                cmd.append("--dry-run")
            cmds = [cmd]
            if mode == "commit":
                # Sync committed CSV updates back into the mounted SQLite DB
                cmds.append([py, "-m", "desktop_app.seed_from_workspace", "--db", str(db_path), "--workspace", ws])
            return cmds

        if connector_id == "es_timesheets":
            return [[py, str(self.workspace / "convert_es_timesheets.py")]]

        if connector_id == "rebuild_analytics":
            cmds: List[List[str]] = []
            if mode == "cashflow_and_seasonal":
                cmds = [
                    [py, str(self.workspace / "generate_cashflow_data.py")],
                    [py, str(self.workspace / "collate_seasonal_intelligence.py")],
                ]
            elif mode == "user_intelligence":
                cmds = [[py, str(self.workspace / "collate_user_intelligence.py")]]
            else:
                cmds = [
                    [py, str(self.workspace / "collate_data.py"), "--from-collated"],
                    [py, str(self.workspace / "collate_project_data.py")],
                    [py, str(self.workspace / "generate_cashflow_data.py")],
                    [py, str(self.workspace / "collate_user_intelligence.py")],
                    [py, str(self.workspace / "collate_seasonal_intelligence.py")],
                ]
            # Always cache refreshed *.js payloads into active SQLite DB
            cmds.append(
                [
                    py,
                    "-m",
                    "desktop_app.seed_from_workspace",
                    "--db",
                    str(db_path),
                    "--workspace",
                    ws,
                    "--only-snapshots",
                ]
            )
            return cmds

        if connector_id == "export_cockpit_html":
            return [[py, str(self.workspace / "build_cockpit_export.py")]]

        raise ValueError(f"Unknown connector: {connector_id}")

    def start(self, connector_id: str, mode: str = "run", params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = params or {}
        if not self.db_manager.is_mounted or self.db_manager.db_path is None:
            raise RuntimeError("Mount or create a SQLite database before running connectors.")
        if self.db_manager.read_only and connector_id not in ("export_cockpit_html",):
            raise PermissionError("Cannot run data-writing connectors while DB is mounted Read-Only.")

        with self._lock:
            if self._active_job and self._active_job.get("status") == "running":
                raise RuntimeError("Another connector job is already running.")

            db_path = self.db_manager.db_path
            cmds = self._build_commands(connector_id, mode, params, db_path)
            run_id = f"run_{uuid.uuid4().hex[:10]}"
            started_at = utc_now_iso()
            self._logs = []
            self._active_job = {
                "run_id": run_id,
                "connector_id": connector_id,
                "mode": mode,
                "status": "running",
                "started_at": started_at,
                "finished_at": None,
                "step_index": 0,
                "step_total": len(cmds),
                "params": params,
                "error_message": "",
            }
            self.db_manager.record_connector_run(
                run_id=run_id,
                connector_id=connector_id,
                mode=mode,
                status="running",
                started_at=started_at,
                params=params,
            )

        thread = threading.Thread(
            target=self._run_sequence,
            args=(run_id, connector_id, mode, params, cmds, started_at),
            daemon=True,
        )
        thread.start()
        return self.status()

    def _run_sequence(
        self,
        run_id: str,
        connector_id: str,
        mode: str,
        params: Dict[str, Any],
        cmds: List[List[str]],
        started_at: str,
    ) -> None:
        env = build_subprocess_env()
        status = "success"
        err_msg = ""

        try:
            for idx, cmd in enumerate(cmds, start=1):
                with self._lock:
                    if self._active_job and self._active_job.get("status") == "cancelled":
                        status = "cancelled"
                        break
                    if self._active_job:
                        self._active_job["step_index"] = idx
                    self._append_log(f"--- Step {idx}/{len(cmds)}: {' '.join(Path(c).name if i > 0 and '/' in c else c for i, c in enumerate(cmd))} ---")

                proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.workspace),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                with self._lock:
                    self._active_proc = proc

                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    # Pretty-format JSON-lines events if emitted
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            evt = json.loads(line)
                            if "event" in evt:
                                label = evt.get("event", "log").upper()
                                msg = evt.get("message") or json.dumps({k: v for k, v in evt.items() if k not in ("event", "ts")})
                                with self._lock:
                                    self._append_log(f"[{label}] {msg}")
                                continue
                        except json.JSONDecodeError:
                            pass
                    with self._lock:
                        self._append_log(line)

                rc = proc.wait()
                with self._lock:
                    if self._active_job and self._active_job.get("status") == "cancelled":
                        status = "cancelled"
                        break
                if rc != 0:
                    status = "error"
                    err_msg = f"Step {idx}/{len(cmds)} exited with code {rc}."
                    with self._lock:
                        self._append_log(f"[ERROR] {err_msg}")
                    break

        except Exception as exc:
            status = "error"
            err_msg = str(exc)
            with self._lock:
                self._append_log(f"[ERROR] {err_msg}")

        finished_at = utc_now_iso()
        with self._lock:
            self._active_proc = None
            if self._active_job:
                self._active_job["status"] = status
                self._active_job["finished_at"] = finished_at
                self._active_job["error_message"] = err_msg
            log_tail = "\n".join(self._logs[-200:])

        self.db_manager.record_connector_run(
            run_id=run_id,
            connector_id=connector_id,
            mode=mode,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            params=params,
            log_tail=log_tail,
            error_message=err_msg,
        )
