#!/usr/bin/env python3
"""Import existing workspace CSV / XLSX / JS datasets into a plugged-in SQLite database.

Runnable standalone from terminal OR invoked by the desktop app via JSON-lines stdout protocol:
  python3 -m desktop_app.seed_from_workspace --db /path/to/workspace.db [--workspace .] [--only-snapshots]
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from desktop_app.db import VIEW_JS_MAP, init_schema_on_connection, utc_now_iso


def emit(event: str, **payload: Any) -> None:
    msg = {"event": event, "ts": utc_now_iso(), **payload}
    print(json.dumps(msg), flush=True)


def parse_float(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    s = re.sub(r"[^\d.\-]", "", str(val))
    if not s or s in ("-", ".", "-."):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def extract_js_json_literal(path: Path) -> Tuple[str, str]:
    """Return (json_string, sha256_hex) from a `window.varName = {...};` JS file."""
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    eq = text.find("=")
    if eq == -1:
        raise ValueError(f"Could not find assignment '=' in {path.name}")
    body = text[eq + 1 :].strip()
    if body.endswith(";"):
        body = body[:-1].strip()
    # Validate JSON structure cleanly
    json.loads(body)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    return body, digest


def sync_snapshots_from_workspace(conn: sqlite3.Connection, workspace: Path) -> int:
    count = 0
    for view_key, (filename, _var_name) in VIEW_JS_MAP.items():
        fp = workspace / filename
        if not fp.exists():
            emit("log", message=f"Skipping missing snapshot file: {filename}")
            continue
        payload_json, digest = extract_js_json_literal(fp)
        conn.execute(
            """
            INSERT OR REPLACE INTO computed_snapshots (view_key, payload_json, source_hash, computed_at)
            VALUES (?, ?, ?, ?)
            """,
            (view_key, payload_json, digest, utc_now_iso()),
        )
        count += 1
        emit("progress", step="snapshots", message=f"Cached view snapshot: {view_key} ({filename})")
    conn.commit()
    return count


def import_time_entries(conn: sqlite3.Connection, workspace: Path) -> int:
    csv_path = workspace / "Clockify export" / "collated_timesheet_data.csv"
    if not csv_path.exists():
        emit("log", message="collated_timesheet_data.csv not found; skipping time_entries.")
        return 0

    batch_id = f"workspace_seed_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    now = utc_now_iso()
    rows_to_insert: List[Tuple[Any, ...]] = []
    max_date = ""

    with open(csv_path, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        for r in reader:
            start_date = (r.get("Start Date") or "").strip()
            batch_val = (r.get("import_batch") or "").strip() or batch_id
            if start_date and start_date > max_date:
                max_date = start_date
            rows_to_insert.append(
                (
                    (r.get("Project") or "").strip(),
                    (r.get("Project Manager") or "").strip(),
                    (r.get("Description") or "").strip(),
                    (r.get("Stage") or "").strip(),
                    (r.get("User") or "").strip(),
                    (r.get("Email") or "").strip(),
                    (r.get("Billable") or "").strip(),
                    start_date,
                    (r.get("Start Time") or "").strip(),
                    (r.get("End Date") or "").strip(),
                    (r.get("End Time") or "").strip(),
                    (r.get("Duration (h)") or "").strip(),
                    parse_float(r.get("Duration (decimal)")),
                    parse_float(r.get("Billable Rate")),
                    parse_float(r.get("Billable Amount")),
                    (r.get("Date of creation") or "").strip(),
                    batch_val,
                    (r.get("import_date") or "").strip() or now,
                    (r.get("import_source") or "").strip() or csv_path.name,
                    (r.get("source_row_id") or "").strip(),
                )
            )

    with conn:
        # Replace previous workspace seed entries cleanly to avoid duplicates on re-seed
        conn.execute("DELETE FROM time_entries")
        conn.executemany(
            """
            INSERT INTO time_entries (
                project, project_manager, description, stage, user, email, billable,
                start_date, start_time, end_date, end_time, duration_h, duration_decimal,
                billable_rate, billable_amount, date_of_creation,
                import_batch, import_date, import_source, source_row_id
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows_to_insert,
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO import_batches
            (batch_id, source_type, source_label, status, row_count, started_at, committed_at, summary_json, operator_note)
            VALUES (?, ?, ?, 'committed', ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                "workspace_seed",
                "collated_timesheet_data.csv",
                len(rows_to_insert),
                now,
                now,
                json.dumps({"file": str(csv_path.name), "rows": len(rows_to_insert)}),
                "Initial workspace import",
            ),
        )
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('last_batch_id', ?)",
            (batch_id,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('data_as_of_date', ?)",
            (now[:10],),
        )

    emit("progress", step="time_entries", message=f"Imported {len(rows_to_insert):,} time entries.")
    return len(rows_to_insert)


def import_projects(conn: sqlite3.Connection, workspace: Path) -> int:
    candidates = [
        workspace / "Clockify export" / "Clockify_Project_export_19_10_2026.csv",
        workspace / "Clockify export" / "Clockify_Project_export_07_08_2026.csv",
    ]
    now = utc_now_iso()
    seen = set()
    rows = []
    for idx, fp in enumerate(candidates):
        if not fp.exists():
            continue
        with open(fp, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
            for r in csv.DictReader(f):
                name = (r.get("Project") or "").strip()
                if not name or name in seen:
                    continue
                seen.add(name)
                status = (r.get("Status") or "").strip()
                if idx > 0 and not status:
                    status = "Inactive"
                rows.append(
                    (
                        name,
                        (r.get("Project Manager") or r.get("Project manager") or "").strip(),
                        status,
                        (r.get("Visibility") or "").strip(),
                        (r.get("Stage") or "").strip(),
                        parse_float(r.get("Tracked (h)")),
                        parse_float(r.get("Estimated (h)")),
                        parse_float(r.get("Remaining (h)")),
                        parse_float(r.get("Overage (h)")),
                        parse_float(r.get("Progress(%)")),
                        (r.get("Project members") or "").strip(),
                        (r.get("Note") or "").strip(),
                        fp.name,
                        now,
                    )
                )
    if not rows:
        return 0
    with conn:
        conn.execute("DELETE FROM projects")
        conn.executemany(
            """
            INSERT INTO projects (
                project, project_manager, status, visibility, stage,
                tracked_h, estimated_h, remaining_h, overage_h, progress_pct,
                project_members, note, source_file, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )
    emit("progress", step="projects", message=f"Imported {len(rows):,} projects.")
    return len(rows)


def import_onboarding(conn: sqlite3.Connection, workspace: Path) -> int:
    fp = workspace / "Clockify export" / "Project Onboarding.csv"
    if not fp.exists():
        return 0
    now = utc_now_iso()
    rows = []
    with open(fp, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            rows.append(
                (
                    (r.get("Title") or "").strip(),
                    (r.get("Project (Internal)") or "").strip(),
                    (r.get("Project No") or "").strip(),
                    (r.get("Project Code") or "").strip(),
                    (r.get("Status") or "").strip(),
                    (r.get("Director") or "").strip(),
                    (r.get("PM") or "").strip(),
                    (r.get("Group company") or "").strip(),
                    (r.get("Project Client") or "").strip(),
                    (r.get("Fees") or "").strip(),
                    (r.get("Total Recd") or "").strip(),
                    (r.get("Total Fee Pending") or "").strip(),
                    json.dumps(r),
                    now,
                )
            )
    with conn:
        conn.execute("DELETE FROM project_onboarding")
        conn.executemany(
            """
            INSERT INTO project_onboarding (
                title, project_internal, project_no, project_code, status,
                director, pm, group_company, project_client,
                fees, total_recd, total_fee_pending, raw_json, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )
    emit("progress", step="onboarding", message=f"Imported {len(rows):,} onboarding records.")
    return len(rows)


def import_invoices(conn: sqlite3.Connection, workspace: Path) -> int:
    files = [
        ("AMD", workspace / "Clockify export" / "ES INV AMD.csv"),
        ("MUM", workspace / "Clockify export" / "ES INV MUM.csv"),
    ]
    rows = []
    batch_id = f"invoices_seed_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    for office, fp in files:
        if not fp.exists():
            continue
        with open(fp, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
            for r in csv.DictReader(f):
                rows.append(
                    (
                        office,
                        (r.get("INV NO") or "").strip(),
                        (r.get("DATE") or "").strip(),
                        (r.get("PROJECT") or "").strip(),
                        (r.get("CLAIM NO") or "").strip(),
                        parse_float(r.get("ECPL AMT")),
                        parse_float(r.get("TDS")),
                        parse_float(r.get("GST")),
                        parse_float(r.get("INV AMT")),
                        parse_float(r.get("TO RECV")),
                        parse_float(r.get("RECD ACTUAL")),
                        (r.get("RECD DATE") or "").strip(),
                        (r.get("Status") or "").strip(),
                        (r.get("Approval Status") or "").strip(),
                        json.dumps(r),
                        batch_id,
                    )
                )
    if not rows:
        return 0
    with conn:
        conn.execute("DELETE FROM invoices")
        conn.executemany(
            """
            INSERT INTO invoices (
                office, inv_no, inv_date, project, claim_no,
                ecpl_amt, tds, gst, inv_amt, to_recv, recd_actual,
                recd_date, status, approval_status, raw_json, import_batch
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )
    emit("progress", step="invoices", message=f"Imported {len(rows):,} invoices (AMD/MUM).")
    return len(rows)


def import_fixed_expenses(conn: sqlite3.Connection, workspace: Path) -> int:
    fp = workspace / "fixed_monthly_expenses.csv"
    if not fp.exists():
        return 0
    now = utc_now_iso()
    rows = []
    with open(fp, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            month = (r.get("Month") or "").strip()
            if not month:
                continue
            raw_val = (r.get("FixedExpenses") or "").strip()
            val = parse_float(raw_val) if raw_val else None
            rows.append((month, val, now))
    with conn:
        conn.execute("DELETE FROM fixed_monthly_expenses")
        conn.executemany(
            "INSERT OR REPLACE INTO fixed_monthly_expenses (month, fixed_expenses, updated_at) VALUES (?, ?, ?)",
            rows,
        )
    emit("progress", step="fixed_expenses", message=f"Imported {len(rows):,} fixed expense rows.")
    return len(rows)


def import_benchmarks(conn: sqlite3.Connection, workspace: Path) -> int:
    fp = workspace / "user_benchmarks.xlsx"
    if not fp.exists():
        return 0
    try:
        import pandas as pd
    except ImportError:
        emit("log", message="pandas not installed; skipping user_benchmarks.xlsx.")
        return 0
    now = utc_now_iso()
    df = pd.read_excel(fp).fillna("")
    rows = []
    for rec in df.to_dict(orient="records"):
        user = str(rec.get("User") or rec.get("Name") or rec.get("user") or "").strip()
        rows.append((user, json.dumps(rec, default=str), now))
    with conn:
        conn.execute("DELETE FROM user_benchmarks")
        conn.executemany(
            "INSERT INTO user_benchmarks (user, raw_json, updated_at) VALUES (?, ?, ?)",
            rows,
        )
    emit("progress", step="benchmarks", message=f"Imported {len(rows):,} user benchmark rows.")
    return len(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed SQLite DB from existing workspace files")
    parser.add_argument("--db", required=True, help="Target SQLite database path")
    parser.add_argument("--workspace", default=".", help="Workspace root directory")
    parser.add_argument("--only-snapshots", action="store_true", help="Only sync computed *.js snapshots")
    args = parser.parse_args()

    db_path = Path(args.db).expanduser().resolve()
    workspace = Path(args.workspace).expanduser().resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    emit("start", db=str(db_path), workspace=str(workspace), only_snapshots=args.only_snapshots)

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    init_schema_on_connection(conn, workspace_label=workspace.name)

    try:
        summary: Dict[str, int] = {}
        if not args.only_snapshots:
            summary["time_entries"] = import_time_entries(conn, workspace)
            summary["projects"] = import_projects(conn, workspace)
            summary["project_onboarding"] = import_onboarding(conn, workspace)
            summary["invoices"] = import_invoices(conn, workspace)
            summary["fixed_monthly_expenses"] = import_fixed_expenses(conn, workspace)
            summary["user_benchmarks"] = import_benchmarks(conn, workspace)
        summary["computed_snapshots"] = sync_snapshots_from_workspace(conn, workspace)
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('last_modified_at', ?)",
            (utc_now_iso(),),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        emit("done", status="success", summary=summary)
    except Exception as exc:
        emit("error", message=str(exc))
        sys.exit(1)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
