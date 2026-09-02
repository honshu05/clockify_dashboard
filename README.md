# Terranix Clockify Dashboard

An enterprise-grade, lightweight analytics suite and live synchronization engine for Clockify timesheet data. Built with modern, responsive dashboards providing executive project KPIs, stage-wise budget tracking, financial burn rates, and team rate change history.

---

## 🚀 Key Features

- **📊 Dual Analytical Dashboards:**
  - **Executive Analytics Dashboard (`dashboard.html`):** High-level KPI summary, monthly/yearly effort trends, stage distributions, team member rate audits, and project profit/burn headroom.
  - **PM Project Health & Budget Dashboard (`pm_project_dashboard.html`):** Project Manager-centric monitoring with real-time budget vs. actual effort, over-budget & over-time alerts, and interactive project progress breakdown.
- **🔄 Live Synchronization (`fetch_live_data.py`):**
  - Connects directly to Clockify Detailed Reports & Workspace APIs.
  - Incrementally ingests new timesheet entries, resolves project managers, maps hourly billing rates, and calculates earned amounts.
- **⚡ Zero Build Step / Dependency-Light:**
  - Standalone HTML/JS dashboards powered by modern Vanilla CSS, Tailwind CSS, and ApexCharts.
  - Embedded Python lightweight HTTP/API server (`server.py`) supporting one-click live synchronization right from the web UI.
- **📈 Comprehensive Project Financials (`collate_project_data.py`):**
  - Calculates Estimated vs. Tracked hours, remaining runway, overage percentages, and contract revenue burn.

---

## 🛠️ System Architecture & Data Pipeline

```
Clockify API  ──(fetch_live_data.py)──>  Clockify export/ (CSV)
                                                  │
                                         (collate_data.py)
                                                  │
                                                  ▼
                                         dashboard_data.js (JSON)
                                                  │
                                      (collate_project_data.py)
                                                  │
                                                  ▼
                                          project_data.js (JSON)
                                                  │
                                                  ▼
                                 [ dashboard.html / pm_project_dashboard.html ]
```

---

## 📋 Prerequisites

- **Python 3.8+**
- Python packages:
  ```bash
  pip install requests pandas
  ```
- *(Optional)* Clockify API Key and Workspace ID for live sync.

---

## ⚡ Quick Start Guide

### 1. Clone the Repository
```bash
git clone https://github.com/your-username/timesheets-analytics.git
cd timesheets-analytics
```

### 2. Configure Environment (Optional for Live Sync)
Copy the example environment file:
```bash
cp .env.example .env
```
Edit `.env` with your Clockify credentials:
```env
CLOCKIFY_API_KEY=your_api_key_here
CLOCKIFY_WORKSPACE_ID=your_workspace_id_here
```

### 3. Start the Local Server
```bash
python3 server.py
```
Open your browser to:
- **PM Project Dashboard:** `http://localhost:8000/pm_project_dashboard.html`
- **Analytics Dashboard:** `http://localhost:8000/dashboard.html`

> 💡 *Note: The repository ships with realistic mock data in `dashboard_data.js` and `project_data.js` so you can explore all charts and tables immediately without connecting an API.*

---

## 📁 Repository Structure

```
├── dashboard.html              # Executive analytics and stage financial dashboard
├── pm_project_dashboard.html   # PM-specific project health and budget monitor
├── dashboard_data.js           # Sample dataset for effort trends and user rate logs
├── project_data.js             # Sample dataset for project progress and budgets
├── server.py                   # Lightweight local web server with /api/sync endpoint
├── fetch_live_data.py          # Clockify API ingestion script
├── collate_data.py             # Aggregation pipeline generating dashboard_data.js
├── collate_project_data.py     # Financial health calculations generating project_data.js
├── .env.example                # Sample configuration template for API keys
├── .gitignore                  # Git exclusions for confidential exports and secrets
├── LICENSE                     # GNU Affero General Public License v3.0 (AGPL-3.0)
└── README.md                   # Documentation and user guide
```

---

## 🔒 Security & Data Privacy

- **Never commit `.env` or proprietary CSV exports:** `.gitignore` is pre-configured to exclude all `.env` files, `zArchive/`, and timesheet `.csv` exports.
- **Sample Datasets Included:** Demo datasets use anonymized project names and mock metrics to ensure zero client or personnel data leakage.

---

## 📄 License

This project is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** - see the [LICENSE](LICENSE) file for details.
