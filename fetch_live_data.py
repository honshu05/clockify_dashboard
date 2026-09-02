import os
import re
import json
import requests
import pandas as pd
from datetime import datetime, timedelta, timezone

def load_config():
    # Load .env file if present
    env_paths = [
        ".env",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    ]
    
    config = {}
    for path in env_paths:
        if os.path.exists(path):
            print(f"Loading environment from: {path}")
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        config[k.strip()] = v.strip()
            break
            
    # Fallback to system env
    api_key = config.get("CLOCKIFY_API_KEY") or os.getenv("CLOCKIFY_API_KEY")
    workspace_id = config.get("CLOCKIFY_WORKSPACE_ID") or os.getenv("CLOCKIFY_WORKSPACE_ID")
    
    if not api_key or not workspace_id:
        raise ValueError("CLOCKIFY_API_KEY or CLOCKIFY_WORKSPACE_ID not found in configuration.")
        
    return api_key, workspace_id

def get_latest_date():
    import glob
    export_dir = "Clockify export"
    
    # 1. Check max date from static archives (excluding live & collated)
    static_files = glob.glob(os.path.join(export_dir, "Clockify_User_Data_Export_*.csv"))
    static_files = [f for f in static_files if "live" not in f and "collated" not in f]
    
    historical_max = datetime(2026, 1, 1)
    if static_files:
        for f in static_files:
            try:
                df_s = pd.read_csv(f, usecols=["Start Date"])
                dates = pd.to_datetime(df_s["Start Date"], format="%d/%m/%Y", errors="coerce").dropna()
                if not dates.empty and dates.max() > historical_max:
                    historical_max = dates.max()
            except Exception:
                pass
                
    fallback_start = historical_max - timedelta(days=7)
    
    live_csv = os.path.join(export_dir, "Clockify_User_Data_Export_live.csv")
    if not os.path.exists(live_csv):
        print(f"No live entries file found. Fetching from historical cutoff: {fallback_start.strftime('%Y-%m-%d')}")
        return fallback_start
        
    try:
        live_df = pd.read_csv(live_csv)
        live_df["Parsed Start Date"] = pd.to_datetime(live_df["Start Date"], format="%d/%m/%Y", errors="coerce")
        # Check if live CSV contains valid rates
        billable_rows = live_df[live_df["Billable"].astype(str).str.lower() == "yes"]
        rate_numeric = pd.to_numeric(billable_rows["Billable Rate (₹)"], errors="coerce").fillna(0.0)
        
        # If billable rows have 0 rates, force re-fetch from fallback_start
        if not billable_rows.empty and (rate_numeric > 0).sum() == 0:
            print(f"Detected zero-rates in existing live data. Re-fetching from: {fallback_start.strftime('%Y-%m-%d')}")
            return fallback_start
            
        max_date = live_df["Parsed Start Date"].max()
        if pd.isna(max_date):
            return fallback_start
            
        start_date = max_date - timedelta(days=7)
        print(f"Latest date in dataset: {max_date.strftime('%Y-%m-%d')}. Fetching from: {start_date.strftime('%Y-%m-%d')}")
        return start_date
    except Exception as e:
        print(f"Error checking live CSV ({e}), fetching from: {fallback_start.strftime('%Y-%m-%d')}")
        return fallback_start

def fetch_users_and_projects(api_key, workspace_id):
    headers = {
        "X-Api-Key": api_key,
        "Content-Type": "application/json"
    }
    
    # 1. Fetch Users
    print("Fetching workspace users...")
    users_url = f"https://api.clockify.me/api/v1/workspaces/{workspace_id}/users?page-size=1000"
    res_users = requests.get(users_url, headers=headers)
    if res_users.status_code != 200:
        print(f"Warning: Failed to fetch users (status {res_users.status_code}). Project managers may not be mapped.")
        return {}, {}
        
    users_map = {u["id"]: u["name"] for u in res_users.json()}
    
    # 2. Fetch Projects and build project manager mapping
    print("Fetching projects mapping...")
    projects_url = f"https://api.clockify.me/api/v1/workspaces/{workspace_id}/projects?page-size=1000"
    res_projects = requests.get(projects_url, headers=headers)
    if res_projects.status_code != 200:
        print(f"Warning: Failed to fetch projects (status {res_projects.status_code}).")
        return users_map, {}
        
    project_managers = {}
    for p in res_projects.json():
        p_name = p.get("name")
        managers = []
        memberships = p.get("memberships") or []
        for m in memberships:
            if m.get("userRole") == "PROJECT_MANAGER":
                u_name = users_map.get(m.get("userId"))
                if u_name:
                    managers.append(u_name)
        if managers:
            project_managers[p_name] = ", ".join(managers)
            
    return users_map, project_managers

def fetch_incremental_entries(api_key, workspace_id, start_date):
    headers = {
        "X-Api-Key": api_key,
        "Content-Type": "application/json"
    }
    
    url = f"https://reports.api.clockify.me/v1/workspaces/{workspace_id}/reports/detailed"
    
    # Format dates for API
    start_iso = start_date.strftime("%Y-%m-%dT00:00:00.000Z")
    end_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT23:59:59.999Z")
    
    page = 1
    all_timeentries = []
    
    print(f"Requesting detailed report entries page by page...")
    while True:
        payload = {
            "dateRangeStart": start_iso,
            "dateRangeEnd": end_iso,
            "detailedFilter": {
                "page": page,
                "pageSize": 1000,
                "sortColumn": "DATE"
            },
            "exportType": "JSON",
            "amountShown": "EARNED"
        }
        
        res = requests.post(url, headers=headers, json=payload)
        if res.status_code != 200:
            print(f"Error fetching page {page}: {res.status_code} - {res.text}")
            break
            
        data = res.json()
        entries = data.get("timeentries") or []
        if not entries:
            break
            
        print(f"Page {page}: Received {len(entries)} entries.")
        all_timeentries.extend(entries)
        
        # Check if we have received all pages
        if len(entries) < 1000:
            break
        page += 1
        
    print(f"Total entries fetched from API: {len(all_timeentries)}")
    return all_timeentries

def map_entries_to_csv(entries, project_managers):
    mapped_records = []
    
    for entry in entries:
        proj_name = entry.get("projectName") or ""
        
        # Look up manager
        proj_manager = project_managers.get(proj_name) or ""
        
        # Calculate Durations
        duration_seconds = entry.get("timeInterval", {}).get("duration") or 0
        hours = duration_seconds // 3600
        minutes = (duration_seconds % 3600) // 60
        duration_h = f"{hours}:{minutes:02d}"
        duration_decimal = round(duration_seconds / 3600.0, 2)
        
        # Parse Dates
        start_str = entry.get("timeInterval", {}).get("start") or ""
        end_str = entry.get("timeInterval", {}).get("end") or ""
        
        start_date, start_time = "", ""
        if start_str:
            try:
                dt_start = datetime.strptime(start_str[:19], "%Y-%m-%dT%H:%M:%S")
                # Format to Clockify export CSV local format
                start_date = dt_start.strftime("%d/%m/%Y")
                start_time = dt_start.strftime("%H:%M")
            except Exception:
                pass
                
        end_date, end_time = "", ""
        if end_str:
            try:
                dt_end = datetime.strptime(end_str[:19], "%Y-%m-%dT%H:%M:%S")
                end_date = dt_end.strftime("%d/%m/%Y")
                end_time = dt_end.strftime("%H:%M")
            except Exception:
                pass
                
        # Creation Date is same as start date in local format
        creation_date = start_date
        
        # Rate & Amount from Clockify Reports API (amounts/rates are returned in paise/cents, divided by 100)
        raw_rate = entry.get("rate")
        if raw_rate is None:
            raw_rate = entry.get("earnedRate") or 0.0
        rate = float(raw_rate) / 100.0
        
        raw_amount = entry.get("amount")
        if raw_amount is None:
            raw_amount = entry.get("earnedAmount") or 0.0
        amount = float(raw_amount) / 100.0
        
        mapped_records.append({
            "Project": proj_name,
            "Project Manager": proj_manager,
            "Description": entry.get("description") or "",
            "Stage": entry.get("taskName") or "",
            "User": entry.get("userName") or "",
            "Group": "",  # Optional, not used in aggregates
            "Email": entry.get("userEmail") or "",
            "Tags": ", ".join([t.get("name", "") for t in entry.get("tags") or [] if t.get("name")]),
            "Billable": "Yes" if entry.get("billable") else "No",
            "Start Date": start_date,
            "Start Time": start_time,
            "End Date": end_date,
            "End Time": end_time,
            "Duration (h)": duration_h,
            "Duration (decimal)": duration_decimal,
            "Billable Rate (₹)": f"{rate:.2f}",
            "Billable Amount (₹)": f"{amount:.2f}",
            "Date of creation": creation_date
        })
        
    return pd.DataFrame(mapped_records)

def merge_and_save(new_df):
    export_file = "Clockify export/Clockify_User_Data_Export_live.csv"
    
    if os.path.exists(export_file):
        print(f"Merging with existing live entries file: {export_file}")
        old_df = pd.read_csv(export_file)
        combined = pd.concat([old_df, new_df], ignore_index=True)
    else:
        combined = new_df
        
    # Drop exact duplicates to ensure safety
    if not combined.empty:
        # Standard columns to check uniqueness
        dup_cols = ["Project", "User", "Email", "Start Date", "Start Time", "Duration (decimal)", "Description"]
        before_count = len(combined)
        combined = combined.drop_duplicates(subset=dup_cols, keep="last")
        after_count = len(combined)
        print(f"Duplicates filtered out: {before_count - after_count} entries removed. Remaining new/live entries: {after_count}")
        
    os.makedirs(os.path.dirname(export_file), exist_ok=True)
    combined.to_csv(export_file, index=False, encoding="utf-8-sig")
    print(f"Saved live entries data to: {export_file}")

def main():
    try:
        api_key, workspace_id = load_config()
    except Exception as e:
        print(f"Error: {e}")
        return
        
    start_date = get_latest_date()
    
    # Fetch managers mapping
    users_map, project_managers = fetch_users_and_projects(api_key, workspace_id)
    
    # Fetch Entries
    entries = fetch_incremental_entries(api_key, workspace_id, start_date)
    
    if not entries:
        print("No new entries found from the API.")
        return
        
    new_df = map_entries_to_csv(entries, project_managers)
    merge_and_save(new_df)
    
    # Automatically trigger calculations
    print("\n--- Triggering Collation & Calculations ---")
    import importlib
    import collate_data
    import collate_project_data
    importlib.reload(collate_data)
    importlib.reload(collate_project_data)
    
    print("Collating timesheet data...")
    collate_data.clean_and_collate()
    
    print("Processing project metrics...")
    collate_project_data.process_project_data()
    
    print("\nLive sync and dashboard refresh completed successfully!")

if __name__ == "__main__":
    main()
