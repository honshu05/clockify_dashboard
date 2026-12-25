# Mac App Architecture Notes — Plug-in SQLite & Sub-Script Integration

**Date:** 2026-12-25 18:50 IST  
**Project:** Clockify / Terranix Dashboard  
**Status:** Design notes only (no code changes yet)

---

## 1. Goals & Constraints

- **Local macOS `.app`**, zero separate terminal or manual `server.py` startup.
- **Plug-in / plug-out SQLite DB**: open, switch, create, backup, detach, and share `.db` files freely.
- **Connect all existing sub-scripts** (Clockify API sync, custom Excel/ES timesheets, Terranix monthly outputs, invoices, fixed expenses, benchmarks, project master, cockpit exporters) into one cohesive workflow inside the app.
- **Shareable with colleagues** (snapshots or per-user local DBs), with **zero bundled secrets** (no `.env` or API keys inside the `.app` or `.db`).
- **License preference**: prioritize MIT / Apache-2.0 / BSD / PSF-licensed tooling (confirm before adopting anything else such as GPL).

---

## 2. Plug-in & Plug-out SQLite Architecture

### 2.1 Core Principle: Active DB Abstraction
Nothing in the UI or scripts should hardcode a single database path. Every read, write, and job execution receives the currently mounted `db_path` (and `mode`).

### 2.2 Plug-in / Plug-out Lifecycle Operations
- **Create New DB**: initialize a blank `.db` file with the latest versioned schema migrations.
- **Plug In (Open / Switch DB)**:
  - Native macOS file picker (`*.db`, `*.sqlite`, `*.sqlite3`) + Recent DBs list.
  - Validates the file before switching (checks `sqlite_master` + `schema_meta` table).
  - Cleanly closes the previous DB connection (checkpointing WAL if enabled) and swaps the active handle without requiring an app restart.
  - Optional **"Default Workspace DB"** stored in `~/Library/Application Support/<AppName>/default.db`.
- **Read-Only vs. Read-Write Mount Modes**:
  - Open colleague-shared snapshots using SQLite URI `?mode=ro` (or automatic fallback if OS file permissions are read-only).
  - Clear UI badge showing **Read-Only** vs. **Editable**, disabling import/sync/edit actions in Read-Only mode.
- **Plug Out (Export Snapshot / Detach)**:
  - Use SQLite's **Online Backup API** (`sqlite3.Connection.backup()`) or `VACUUM INTO 'path.db'` so snapshots are atomic and never corrupted mid-write.
  - Optional **Sanitize / Strip Option** when exporting to share (e.g., drop sensitive rate tables, audit notes, or specific clients if needed).
  - **Detach**: checkpoint WAL, close file handle, release locks so the user can safely AirDrop, email, zip, or move the `.db` file.
- **Schema Versioning & Compatibility Guard**:
  - Maintain a `schema_meta` table:
    - `schema_version` (integer)
    - `app_version` (string)
    - `workspace_label` (string, e.g. `"Terranix FY26–27"`)
    - `created_at`, `last_modified_at`
    - `last_batch_id`
    - `data_as_of_date`
  - **On plug-in**:
    - `db_version == app_version` → open normally.
    - `db_version < app_version` → prompt user to auto-backup + migrate forward.
    - `db_version > app_version` → warn and offer Read-Only open (or prompt to update app).
    - Missing `schema_meta` → reject cleanly with explanation (not a compatible dashboard DB).

### 2.3 Safety & Multi-User Caveats
- **Cloud-synced folders (iCloud / Drive / Dropbox)**: detect common cloud-sync paths and show a warning if two people might write simultaneously (SQLite is not safe for concurrent multi-writer access over cloud sync). Recommend *working locally* and sharing exported snapshots.
- **Separate secrets from `.db`**: store `CLOCKIFY_API_KEY` and `CLOCKIFY_WORKSPACE_ID` in **macOS Keychain** (never inside `.db` or `.app`). Plugging out and sharing a `.db` can never leak credentials.
- **Crash-safe writes**: use `PRAGMA journal_mode=WAL;` and `PRAGMA foreign_keys=ON;` for read-write sessions; run `PRAGMA wal_checkpoint(TRUNCATE);` before plug-out / snapshot / quit.

---

## 3. Inventory of Existing Scripts & How They Map to Roles

Before connecting scripts to the app, separate them into **4 clear buckets**:

### A. Ingestors / Connectors (bring external data in)
| Script / Source | Input | Current Output | App Role |
|---|---|---|---|
| `fetch_live_data.py` | Clockify REST API (key in Keychain, not `.env`) | Live CSV / records | **Clockify Live Sync** connector |
| `Clockify export/converter/process_terranix_month.py` | Terranix monthly `.xlsx` folder | Audit `.xlsx`, `Terranix_Resolved_Conflicts.json`, merged rows in `collated_timesheet_data.csv` | **Terranix Monthly** connector (supports `--audit`, `--dry-run`, `--commit`) |
| `convert_es_timesheets.py` | Custom ES timesheet `.xlsx` workbooks | Normalized CSV | **Custom Excel / ES** connector |
| `reconcile_september_dashboard.py`, `generate_audit_excel.py`, `generate_summary_csv.py` | Monthly Excel sheets + live CSV | Audit Excel, Summary CSV | Reference logic to generalize into reusable **Monthly Audit** connector |
| Static/Manual Files (`Project Onboarding.csv`, `ES INV AMD.csv`, `ES INV MUM.csv`, `fixed_monthly_expenses.csv`, `user_benchmarks.xlsx`, `Clockify_Project_export_*.csv`, `ES Proposals Final.xlsx`) | User-uploaded CSV / XLSX | Flat files read by collators | **Master Data / Finance Importers** (or in-app editable tables) |

### B. Core Transformers / Collators (derive analytics)
| Script | Reads | Currently Writes | Dependency Order |
|---|---|---|---|
| `collate_data.py` | `collated_timesheet_data.csv` (has `--from-collated`) | `dashboard_data.js` | Stage 1 (after timesheet changes) |
| `collate_project_data.py` | `Clockify_Project_export_*.csv` + timesheets | `project_data.js` | Stage 1 (after project/timesheet changes) |
| `generate_cashflow_data.py` | `Project Onboarding.csv`, `collated_timesheet_data.csv`, `ES INV *.csv`, `fixed_monthly_expenses.csv` | `project_cashflow_data.js` | Stage 2 (after timesheets, onboarding, invoices, or expenses) |
| `collate_user_intelligence.py` | `collated_timesheet_data.csv`, `user_benchmarks.xlsx` | `user_intelligence_data.js` | Stage 2 (after timesheets or benchmarks) |
| `collate_seasonal_intelligence.py` | `collated_timesheet_data.csv`, `project_cashflow_data.js` | `seasonal_intelligence_data.js` | Stage 3 (depends on cashflow output) |
| `extract_layer3_sample.py` | Entry descriptions | Extracted JSON / XLSX | Optional enrichment job |

### C. Exporters / Outputs
| Script | Purpose | App Role |
|---|---|---|
| `build_cockpit_export.py` | Prunes datasets & embeds into standalone HTML in `export/` | **Shareable HTML Snapshot** exporter |
| `export_all_dashboards_to_pdf.js` | Puppeteer PDF rendering | Optional PDF export (note: Puppeteer/Chromium is heavy to bundle; consider native WebView print-to-PDF instead) |

### D. One-Off Historical / Migration Scripts (DO NOT wire into app UI)
- `fix_v02_sept.py`, `fix_v03.py`, `mark_sept_final_data.py`, `mark_oct_final_data.py`, `migrate_oct_from_sept.py`, `process_all_3_folders.py`, `rename_wbs_projects.py`, `populate_wbs_*`, `apply_user_review_updates.py`, etc.
- Keep these in a `scripts/archive/` folder for CLI reference only. Don't clutter the app UI with historical one-offs.

---

## 4. How to Connect the Sub-Scripts to the App (Thorough Pattern)

### 4.1 The Canonical SQLite Layer (Stop scripts from talking via loose CSVs)
Right now, scripts pass data around via flat files (`collated_timesheet_data.csv`, `*.js`, `Terranix_Resolved_Conflicts.json`). With SQLite, the DB becomes the **single source of truth**:

- **Raw & Audit Tables**:
  - `import_batches` (`batch_id`, `source_type`, `source_label`, `status` [`staged`/`committed`/`reverted`], `row_count`, `started_at`, `committed_at`, `summary_json`, `operator_note`)
  - `staging_time_entries` (holds rows during `--audit` / `--dry-run` before commit)
  - `audit_issues` (conflicts, overlaps, duplicates, rate mismatches, unknown projects/users, resolution status)
- **Canonical Data Tables**:
  - `time_entries` (with existing lineage fields: `import_batch`, `import_date`, `import_source`, `source_row_id` — enables **batch-level rollback**!)
  - `projects`, `project_onboarding`, `users`, `user_benchmarks`, `invoices`, `fixed_monthly_expenses`, `proposals`, `stage_budgets`
  - `rate_history` (replaces hardcoded `SEPT_RATES` dicts duplicated across scripts!)
- **Pre-Computed View Cache Tables**:
  - `computed_snapshots` (`view_key`, `payload_json`, `source_revision_hash`, `computed_at`)
  - Lets the existing HTML/JS dashboards stay fast with minimal UI rewrite, while still allowing direct SQL queries later for filtering/drilldowns.

### 4.2 Standard Connector / Job Adapter Contract
Wrap every connected sub-script behind a uniform contract so the app treats Clockify API, Terranix Excel, ES Excel, and CSV uploads identically:

```
Connector Spec:
- id:              e.g. "terranix_monthly", "clockify_live", "es_timesheets", "invoices_csv"
- display_name:    Human-readable name shown in Data Hub UI
- category:        "ingest" | "audit" | "transform" | "export"
- input_schema:    Files / folder / date range / options (renders form automatically in UI)
- supports_dry_run: true/false
- requires_secret: e.g. ["CLOCKIFY_API_KEY", "CLOCKIFY_WORKSPACE_ID"] or []
- writes_tables:   ["time_entries"] or ["invoices"]
- triggers_downstream: e.g. ["collate_data", "generate_cashflow_data", ...]
```

### 4.3 Two-Stage Safe Import Workflow (Matches Your Existing Terranix Flow)
1. **Stage / Audit / Dry-Run**
   - User picks input file(s) or folder (or date range for Clockify sync).
   - Script validates columns (schema check), detects duplicates/overlaps/unknown projects/missing rates, and writes into `staging_time_entries` + `audit_issues`.
   - App displays summary card: *X new rows, Y duplicates skipped, Z conflicts needing review*.
   - Optional: **"Export Review Excel"** button (for colleagues who prefer resolving in Excel) + **"Import Resolved Excel"** button to bring answers back in.
2. **Commit**
   - Runs inside a single **SQLite transaction** (`BEGIN ... COMMIT`, automatic `ROLLBACK` on any error).
   - Assigns an `import_batch_id` to every inserted/updated row.
   - Automatically runs only the affected **downstream collators** (DAG rebuild).
3. **Undo / Rollback Batch**
   - Replaces `collated_backup_pre_*.csv` files with a clean **"Revert Batch"** button that deletes/restores rows tied to that `import_batch_id` inside a transaction and triggers rebuild.

### 4.4 Execution Mechanism: How the App Calls Each Sub-Script
Compare 3 ways to invoke the scripts — they can even be phased in order:

| Approach | How It Works | Pros | Cons |
|---|---|---|---|
| **1. Bridge Wrapper (Phase 1 / Fastest)** | App spawns existing script writing to a temp scratch folder, then reads its CSV/XLSX/JSON output into SQLite. | Zero risk while migrating; keeps existing scripts untouched. | Temp disk I/O; less granular progress reporting. |
| **2. Subprocess CLI Worker with JSON-Lines (Recommended long-term)** | Each script accepts `--db <path> --mode <audit\|dry-run\|commit> --params <json>` and emits newline-delimited JSON events (`progress`, `log`, `issue`, `done`, `error`) on `stdout`. | Works with **both** `pywebview` and Tauri (sidecar); crash-isolated; cancellable; **still runnable standalone from terminal!** | Small refactor per script to add CLI flags + JSON event emitter helper. |
| **3. In-Process Python Import (`pywebview` only)** | App imports script modules directly on a background worker thread and passes a shared SQLite connection + progress callback. | Fastest execution; zero subprocess startup overhead. | Only works if app shell is Python; crashes/memory leaks affect app process. |

**Key takeaway:** Option **2 (CLI worker + JSON-lines protocol)** gives the cleanest boundary — scripts stay testable and usable outside the app, the UI never freezes, cancellation works reliably, and you aren't locked into a single desktop shell (works for `pywebview` *or* Tauri).

### 4.5 Dependency Graph (Smart Incremental Rebuilds)
Encode the rebuild graph explicitly so the app doesn't blindly re-run everything:

```mermaid
flowchart LR
    T[Clockify Live / Terranix / ES Excel] --> DB[(time_entries)]
    P[Project Master CSV] --> PM[(projects)]
    I[Invoices / Onboarding / Fixed Exp] --> FIN[(finance tables)]
    B[User Benchmarks XLSX] --> UB[(user_benchmarks)]

    DB --> CD[collate_data]
    DB --> CPD[collate_project_data]
    PM --> CPD
    DB --> GC[generate_cashflow_data]
    FIN --> GC
    DB --> CUI[collate_user_intelligence]
    UB --> CUI
    DB --> CSI[collate_seasonal_intelligence]
    GC --> CSI

    CD --> SNAP[(computed_snapshots)]
    CPD --> SNAP
    GC --> SNAP
    CUI --> SNAP
    CSI --> SNAP
```

- Editing `fixed_monthly_expenses` → re-runs **only** `generate_cashflow_data` → `collate_seasonal_intelligence`.
- Editing `user_benchmarks` → re-runs **only** `collate_user_intelligence`.
- Committing a new timesheet batch → re-runs `collate_data`, `collate_project_data`, `generate_cashflow_data`, `collate_user_intelligence`, `collate_seasonal_intelligence` in topological order.

### 4.6 Handling Custom / Changing Excel Formats & Future Plugins
- **Column-mapping validator**: before staging an Excel/CSV, inspect headers against expected aliases. If a column was renamed in a new export, show a lightweight mapping dialog and optionally save the alias preset in the DB.
- **Hardcoded rates cleanup**: move `SEPT_RATES` and similar dictionaries out of Python scripts into a `rate_history` table (effective from/to dates per user) editable in the app.
- **Optional External Connector Folder (future extensibility)**: allow power users to drop new connector folders into `~/Library/Application Support/<AppName>/connectors/` containing `manifest.json` + `run.py` following the same CLI JSON-lines contract — lets you add new ERP/Excel scripts without rebuilding the `.app`. *(Security note: warn users and only execute explicitly trusted local connectors.)*

---

## 5. Serving Data to the Existing Dashboards Inside the App

- Add a thin data-loader adapter in `cockpit_core.js` / dashboard HTML pages:
  - When running inside the desktop app: fetch payloads from the app bridge (`GET /api/snapshot/<view>` or IPC call) reading `computed_snapshots` from the **currently mounted SQLite DB**.
  - When running standalone/exported: fall back seamlessly to inline globals / `*.js` files (so `build_cockpit_export.py` keeps working unchanged!).
- When the user switches/plugs in a different `.db`, the app broadcasts a `db-changed` event and all open views reload their data immediately.

---

## 6. Recommended In-App "Data Hub" UI Sections

1. **Top Bar DB Pill**: active DB name, data-as-of date, size, `Read-Only` / `Editable` badge, quick menu (`Switch DB`, `New DB`, `Export Snapshot`, `Detach`).
2. **Data Sources / Importers**: cards for each connector (Clockify Live Sync, Terranix Monthly, ES Timesheets, Invoices & Fixed Expenses, Project Master, User Benchmarks) with last run time & status.
3. **Conflict & Audit Queue**: view staged issues, resolve inline (or round-trip via Excel), approve/commit or discard.
4. **Batch History**: timeline of all `import_batches` with row counts, notes, and one-click **Rollback** for committed batches.
5. **Job Runner Drawer**: background execution with live progress bar, step logs, cancel button, and actionable error summary.
6. **Settings**: Clockify API key/workspace (stored in **macOS Keychain**), default DB location, auto-backup before import toggle.

---

## 7. Open Decisions to Settle Before Implementation

1. **Desktop shell**:
   - `pywebview` (BSD-3-Clause) + Briefcase (BSD-3-Clause) — fastest reuse of Python scripts.
   - Tauri (MIT/Apache-2.0) — smallest/cleanest native `.app`, runs Python scripts as bundled sidecar or ported later.
2. **Colleague workflow**: Read-Only snapshot `.db` files vs. each colleague importing their own data locally vs. future hosted sync DB.
3. **Conflict resolution UX**: In-app table only, or keep Excel round-trip (`*_Conflicts_Overlaps_Review.xlsx`) as a first-class option?
4. **Standalone HTML export**: Keep `build_cockpit_export.py` as an in-app "Export Shareable HTML" button for colleagues who don't even want to install the `.app`?
5. **Rate cards / Master data**: Move `SEPT_RATES` and onboarding/fixed-expense CSVs into editable in-app DB tables?
6. **Distribution**: Internal ad-hoc sharing (unsigned `.app` with Gatekeeper instructions) vs. Apple Developer signed & notarized `.dmg` (\$99/yr).
7. **Legacy `*.js` fallback**: Keep generating `*.js` during dev/transition, or switch cleanly to SQLite-only inside the app?
