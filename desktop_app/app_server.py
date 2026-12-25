"""Local desktop HTTP server + SQLite Data Hub API.

Serves:
- `/` or `/hub`                -> Data Hub UI (`desktop_app/static/hub.html`)
- `/*_data.js`                 -> Intercepted & served directly from the mounted SQLite DB's
                                  `computed_snapshots` table (falls back to disk if DB has no snapshot)
- `/*.html`, `/*.css`, `/*.js` -> Existing dashboards served seamlessly with zero edits
- `/api/*`                     -> Plug-in/plug-out DB, Batch rollback, Connectors, Job runner, Keychain
"""

from __future__ import annotations

import http.server
import json
import os
import socket
import socketserver
import traceback
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional

from desktop_app.connectors import JobRunner
from desktop_app.db import (
    VIEW_JS_MAP,
    DBCompatibilityError,
    DBManager,
    get_app_support_dir,
)
from desktop_app.keychain import KNOWN_KEYS, delete_secret, get_keychain_status, set_secret

JS_FILE_TO_VIEW = {filename: (view_key, var_name) for view_key, (filename, var_name) in VIEW_JS_MAP.items()}
STATIC_DIR = Path(__file__).resolve().parent / "static"


def find_available_port(start_port: int = 8765, max_attempts: int = 50) -> int:
    for port in range(start_port, start_port + max_attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.25)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"No available port found starting at {start_port}")


class AppState:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.resolve()
        self.db = DBManager()
        self.runner = JobRunner(self.workspace, self.db)

        # Auto-mount last used DB if it still exists, otherwise leave ready to create/open
        last = self.db.get_last_db_path()
        if last and Path(last).exists():
            try:
                self.db.open_db(last, read_only=False)
            except Exception:
                pass


def make_handler(app_state: AppState):
    class HubHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(app_state.workspace), **kwargs)

        def log_message(self, format: str, *args: Any) -> None:
            # Keep console output quiet and clean
            pass

        def end_headers(self) -> None:
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            super().end_headers()

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, data: bytes, content_type: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        # --------------------------------------------------------------
        # GET Routing
        # --------------------------------------------------------------
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path in ("/", "/hub", "/hub.html"):
                hub_file = STATIC_DIR / "hub.html"
                return self._send_bytes(hub_file.read_bytes(), "text/html; charset=utf-8")

            # Intercept 5 dashboard JS datasets -> serve live from mounted SQLite DB!
            basename = path.lstrip("/")
            if basename in JS_FILE_TO_VIEW and app_state.db.is_mounted:
                view_key, var_name = JS_FILE_TO_VIEW[basename]
                raw_json = app_state.db.get_snapshot_raw(view_key)
                if raw_json is not None:
                    js = f"{var_name} = {raw_json};\n".encode("utf-8")
                    return self._send_bytes(js, "application/javascript; charset=utf-8")

            if path == "/api/db/status":
                return self._send_json(app_state.db.status())

            if path == "/api/db/batches":
                if not app_state.db.is_mounted:
                    return self._send_json({"batches": []})
                return self._send_json({"batches": app_state.db.list_batches()})

            if path == "/api/db/runs":
                if not app_state.db.is_mounted:
                    return self._send_json({"runs": []})
                return self._send_json({"runs": app_state.db.list_connector_runs()})

            if path == "/api/connectors":
                return self._send_json({"connectors": app_state.runner.registry()})

            if path == "/api/jobs/status":
                return self._send_json(app_state.runner.status())

            if path == "/api/settings/secrets":
                return self._send_json({"secrets": get_keychain_status()})

            if path == "/api/views":
                views = []
                for fname, label, desc in (
                    ("owner_cockpit.html", "Owner Cockpit", "Executive studio health & portfolio"),
                    ("finance_cockpit.html", "Finance Cockpit", "Cashflow, invoices, billing & expenses"),
                    ("hr_cockpit.html", "HR Cockpit", "Utilization, team health & benchmarks"),
                    ("pm_cockpit.html", "PM Cockpit", "Project delivery & budget tracking"),
                    ("executive_dashboard.html", "Executive Dashboard", "High-level KPI overview"),
                    ("dashboard.html", "Full Analytics Dashboard", "All historical Clockify & Terranix analytics"),
                    ("pm_project_dashboard.html", "PM Project Dashboard", "Detailed project hours & stages"),
                    ("user_intelligence.html", "User Intelligence", "Individual patterns & benchmarks"),
                ):
                    if (app_state.workspace / fname).exists():
                        views.append({"file": fname, "label": label, "description": desc})
                return self._send_json({"views": views})

            if path == "/api/app/info":
                return self._send_json(
                    {
                        "workspace": str(app_state.workspace),
                        "default_db_path": str(get_app_support_dir() / "terranix_dashboard.db"),
                    }
                )

            return super().do_GET()

        # --------------------------------------------------------------
        # POST Routing
        # --------------------------------------------------------------
        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()

                if path == "/api/db/create":
                    db_path = (body.get("path") or "").strip() or str(
                        get_app_support_dir() / "terranix_dashboard.db"
                    )
                    label = (body.get("label") or "").strip() or Path(db_path).stem
                    return self._send_json(app_state.db.create_db(db_path, workspace_label=label))

                if path == "/api/db/open":
                    db_path = (body.get("path") or "").strip()
                    if not db_path:
                        return self._send_json({"error": "Missing `path`."}, 400)
                    read_only = bool(body.get("read_only", False))
                    return self._send_json(app_state.db.open_db(db_path, read_only=read_only))

                if path == "/api/db/detach":
                    app_state.db.close_db()
                    return self._send_json(app_state.db.status())

                if path == "/api/db/export":
                    dest = (body.get("dest_path") or "").strip()
                    if not dest:
                        return self._send_json({"error": "Missing `dest_path`."}, 400)
                    sanitize = bool(body.get("sanitize", False))
                    return self._send_json(app_state.db.export_snapshot(dest, sanitize=sanitize))

                if path == "/api/db/rollback":
                    batch_id = (body.get("batch_id") or "").strip()
                    if not batch_id:
                        return self._send_json({"error": "Missing `batch_id`."}, 400)
                    return self._send_json(app_state.db.rollback_batch(batch_id))

                if path == "/api/jobs/run":
                    connector_id = (body.get("connector_id") or "").strip()
                    mode = (body.get("mode") or "run").strip()
                    params = body.get("params") or {}
                    return self._send_json(app_state.runner.start(connector_id, mode=mode, params=params))

                if path == "/api/jobs/cancel":
                    ok = app_state.runner.cancel()
                    return self._send_json({"cancelled": ok})

                if path == "/api/settings/secrets":
                    saved = {}
                    for k in KNOWN_KEYS:
                        if k in body:
                            val = str(body[k] or "").strip()
                            if val:
                                saved[k] = set_secret(k, val)
                            else:
                                saved[k] = delete_secret(k)
                    return self._send_json({"saved": saved, "secrets": get_keychain_status()})

                return self._send_json({"error": f"Unknown endpoint: {path}"}, 404)

            except DBCompatibilityError as exc:
                return self._send_json({"error": str(exc)}, 409)
            except (FileNotFoundError, ValueError) as exc:
                return self._send_json({"error": str(exc)}, 400)
            except PermissionError as exc:
                return self._send_json({"error": str(exc)}, 403)
            except Exception as exc:
                traceback.print_exc()
                return self._send_json({"error": str(exc)}, 500)

    return HubHandler


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_server(workspace: Path, port: Optional[int] = None) -> tuple[ThreadedTCPServer, AppState, int]:
    chosen_port = port if port is not None else find_available_port()
    state = AppState(workspace)
    server = ThreadedTCPServer(("127.0.0.1", chosen_port), make_handler(state))
    actual_port = server.server_address[1]
    return server, state, actual_port
