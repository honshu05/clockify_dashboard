import os
import re
import json
import pandas as pd

def process_project_data():
    project_csv = "Clockify export/Clockify_Project_export_07_08_2026.csv"
    fee_csv = "Clockify export/Total Fee.csv"
    
    if not os.path.exists(project_csv):
        print(f"Error: {project_csv} not found.")
        return
    if not os.path.exists(fee_csv):
        print(f"Error: {fee_csv} not found.")
        return
        
    print(f"Reading project data from: {project_csv}")
    print(f"Reading fee data from: {fee_csv}")
    
    # Read fees using pandas to support headers cleanly
    fee_df = pd.read_csv(fee_csv, encoding="utf-8-sig")
    fee_df.columns = [c.strip() for c in fee_df.columns]
    
    fee_dict = {}
    recd_dict = {}
    for _, row in fee_df.iterrows():
        code = str(row["Code"]).strip().upper()
        
        try:
            total_fee = float(row["Total Fee"])
        except (ValueError, KeyError):
            total_fee = 0.0
            
        try:
            recd_fee = float(row["Recd Fee"])
        except (ValueError, KeyError):
            recd_fee = 0.0
            
        fee_dict[code] = total_fee
        recd_dict[code] = recd_fee

    df = pd.read_csv(project_csv, encoding="utf-8-sig")
    df.columns = [c.strip() for c in df.columns]
    
    # Match function
    def get_fee(project_name):
        if not isinstance(project_name, str):
            return 0.0, 0.0
        project_name_clean = project_name.strip()
        # Direct lookup by project name
        if project_name_clean.upper() in fee_dict:
            return fee_dict[project_name_clean.upper()], recd_dict.get(project_name_clean.upper(), 0.0)
            
        # Lookup by project code prefix (e.g., 'PRJ01' from 'PRJ01 - Alpha')
        match = re.match(r'^([A-Za-z0-9]+)', project_name_clean)
        if match:
            code = match.group(1).upper()
            fee = fee_dict.get(code)
            recd = recd_dict.get(code, 0.0)
            if fee is not None:
                return fee, recd
        return 0.0, 0.0

    fees_and_recd = df["Project"].apply(get_fee)
    df["Total Fees"] = [x[0] for x in fees_and_recd]
    df["Recd Fees"] = [x[1] for x in fees_and_recd]
    
    # Update project metrics from collated timesheet data if available
    timesheet_csv = "Clockify export/collated_timesheet_data.csv"
    if os.path.exists(timesheet_csv):
        print(f"Aggregating live timesheet metrics from: {timesheet_csv}")
        ts_df = pd.read_csv(timesheet_csv)
        ts_df["Duration (decimal)"] = pd.to_numeric(ts_df["Duration (decimal)"], errors="coerce").fillna(0.0)
        ts_df["Billable Amount"] = pd.to_numeric(ts_df["Billable Amount"], errors="coerce").fillna(0.0)
        ts_df["Billable"] = ts_df["Billable"].astype(str).str.strip().str.lower()
        
        # Build project metrics map
        proj_stats = {}
        for proj_name, group in ts_df.groupby("Project"):
            if pd.isna(proj_name) or not str(proj_name).strip():
                continue
            p_clean = str(proj_name).strip()
            tracked_total = group["Duration (decimal)"].sum()
            billable_hours = group[group["Billable"].isin(["yes", "true", "1"])]["Duration (decimal)"].sum()
            non_billable_hours = group[~group["Billable"].isin(["yes", "true", "1"])]["Duration (decimal)"].sum()
            amount_total = group["Billable Amount"].sum()
            
            proj_stats[p_clean] = {
                "Tracked (h)": tracked_total,
                "Billable (h)": billable_hours,
                "Non-billable (h)": non_billable_hours,
                "Amount (₹)": amount_total
            }
            
        # Update existing records in df
        for idx, row in df.iterrows():
            p_name = str(row["Project"]).strip()
            if p_name in proj_stats:
                st = proj_stats[p_name]
                df.at[idx, "Tracked (h)"] = st["Tracked (h)"]
                df.at[idx, "Billable (h)"] = st["Billable (h)"]
                df.at[idx, "Non-billable (h)"] = st["Non-billable (h)"]
                df.at[idx, "Amount (₹)"] = st["Amount (₹)"]

    # Clean numeric columns (convert to float, fill NaN with 0 or empty for specific ones)
    numeric_cols = [
        "Tracked (h)", "Estimated (h)", "Remaining (h)", "Overage (h)", 
        "Progress(%)", "Billable (h)", "Non-billable (h)", "Amount (₹)", "Total Fees", "Recd Fees"
    ]
    
    for col in numeric_cols:
        if col in df.columns:
            if df[col].dtype == object:
                df[col] = df[col].astype(str).str.replace(r'[^\d\.]', '', regex=True)
            df[col] = pd.to_numeric(df[col], errors="coerce")
            
    fill_zero_cols = ["Tracked (h)", "Progress(%)", "Billable (h)", "Non-billable (h)", "Amount (₹)", "Total Fees", "Recd Fees"]
    for col in fill_zero_cols:
        if col in df.columns:
            df[col] = df[col].fillna(0.0)

    # Perform the calculations for Estimated, Remaining, Overage, Progress(%)
    def recalculate_hours(row):
        tracked = row["Tracked (h)"]
        amount = row["Amount (₹)"]
        total_fees = row["Total Fees"]
        
        # Formula: Total Hours Pending + Tracked
        total_hours_pending = (total_fees - 1.75 * amount) / 1500.0
        estimated = tracked + total_hours_pending
        
        # Progress (%)
        progress = (tracked * 100.0 / estimated) if estimated > 0.0 else 0.0
        
        # Remaining and Overage
        if estimated > tracked:
            remaining = estimated - tracked
            overage = 0.0
        else:
            remaining = 0.0
            overage = tracked - estimated
            
        return pd.Series([estimated, remaining, overage, progress])

    df[["Estimated (h)", "Remaining (h)", "Overage (h)", "Progress(%)"]] = df.apply(recalculate_hours, axis=1)
    
    # Save back to project CSV on disk
    df.to_csv(project_csv, index=False, encoding="utf-8-sig")
            
    project_records = df.to_dict(orient="records")
    for record in project_records:
        for key, val in record.items():
            if pd.isna(val):
                record[key] = None
    
    output_js_path = "project_data.js"
    with open(output_js_path, "w", encoding="utf-8") as f:
        f.write("window.projectData = ")
        json.dump(project_records, f, indent=2)
        f.write(";\n")
        
    print(f"Successfully processed {len(project_records)} projects and saved to {output_js_path}")

if __name__ == "__main__":
    process_project_data()
