import os
import glob
import re
import json
import pandas as pd

def clean_and_collate():
    export_dir = "Clockify export"
    all_files = glob.glob(os.path.join(export_dir, "Clockify_User_Data_Export_*.csv"))
    
    # Exclude previously collated file if script is rerun
    all_files = [f for f in all_files if "collated" not in f]
    
    print(f"Found {len(all_files)} CSV files to process.")
    
    df_list = []
    
    for file_path in all_files:
        print(f"Reading: {file_path}")
        df = pd.read_csv(file_path)
        
        # Normalize column names to standard lowercase for matching
        column_mapping = {}
        for col in df.columns:
            col_lower = col.strip().lower()
            if "project manager" in col_lower:
                column_mapping[col] = "Project Manager"
            elif "project" in col_lower:
                column_mapping[col] = "Project"
            elif "description" in col_lower:
                column_mapping[col] = "Description"
            elif "stage" in col_lower:
                column_mapping[col] = "Stage"
            elif "user" in col_lower:
                column_mapping[col] = "User"
            elif "email" in col_lower:
                column_mapping[col] = "Email"
            elif "billable rate" in col_lower:
                column_mapping[col] = "Billable Rate"
            elif "billable amount" in col_lower:
                column_mapping[col] = "Billable Amount"
            elif "billable" in col_lower:
                column_mapping[col] = "Billable"
            elif "start date" in col_lower:
                column_mapping[col] = "Start Date"
            elif "start time" in col_lower:
                column_mapping[col] = "Start Time"
            elif "end date" in col_lower:
                column_mapping[col] = "End Date"
            elif "end time" in col_lower:
                column_mapping[col] = "End Time"
            elif "duration (h)" in col_lower:
                column_mapping[col] = "Duration (h)"
            elif "duration (decimal)" in col_lower:
                column_mapping[col] = "Duration (decimal)"
            elif "date of creation" in col_lower:
                column_mapping[col] = "Date of creation"
        
        df = df.rename(columns=column_mapping)
        
        # Keep only required columns
        req_cols = [
            "Project", "Project Manager", "Description", "Stage", "User", "Email",
            "Billable", "Start Date", "Start Time", "End Date", "End Time",
            "Duration (h)", "Duration (decimal)", "Billable Rate", "Billable Amount",
            "Date of creation"
        ]
        
        # Ensure columns exist
        for col in req_cols:
            if col not in df.columns:
                df[col] = None
                
        df = df[req_cols]
        df_list.append(df)
        
    if not df_list:
        print("No CSV files found.")
        return
        
    combined_df = pd.concat(df_list, ignore_index=True)
    
    # Parse Dates
    combined_df["Parsed Start Date"] = pd.to_datetime(combined_df["Start Date"], format="%d/%m/%Y", errors="coerce")
    # Fallback for other formats if any
    combined_df["Parsed Start Date"] = combined_df["Parsed Start Date"].fillna(
        pd.to_datetime(combined_df["Start Date"], errors="coerce")
    )
    
    # Fill missing parsed dates
    combined_df = combined_df.dropna(subset=["Parsed Start Date"])
    
    # Deduplicate across files (keeping the latest live/updated records)
    dup_cols = ["Project", "User", "Email", "Start Date", "Start Time", "Duration (decimal)", "Description"]
    before_count = len(combined_df)
    combined_df = combined_df.drop_duplicates(subset=dup_cols, keep="last")
    after_count = len(combined_df)
    if before_count != after_count:
        print(f"Removed {before_count - after_count} duplicate rows across export files.")
    
    # Sort chronologically to track rate changes correctly
    combined_df = combined_df.sort_values(by=["Parsed Start Date", "Start Time"])
    
    # Clean numeric columns
    for col in ["Duration (decimal)", "Billable Rate", "Billable Amount"]:
        if combined_df[col].dtype == object:
            combined_df[col] = combined_df[col].astype(str).str.replace(r'[^\d\.]', '', regex=True)
        combined_df[col] = pd.to_numeric(combined_df[col], errors="coerce").fillna(0.0)

    # Label empty stages explicitly
    combined_df["Stage"] = combined_df["Stage"].fillna("no stage").astype(str).str.strip()
    combined_df.loc[combined_df["Stage"] == "", "Stage"] = "no stage"
        
    # Save unified CSV (in same format as requested)
    output_csv = os.path.join(export_dir, "collated_timesheet_data.csv")
    combined_df.drop(columns=["Parsed Start Date"]).to_csv(output_csv, index=False)
    print(f"Collated data saved to: {output_csv}")
    
    # --- Aggregations for Visualization ---
    combined_df["Year"] = combined_df["Parsed Start Date"].dt.year
    combined_df["Month"] = combined_df["Parsed Start Date"].dt.strftime("%Y-%m")
    
    # Project Aggregations
    # 1. Total time and cost
    proj_totals = combined_df.groupby("Project", dropna=False).agg({
        "Duration (decimal)": "sum",
        "Billable Amount": "sum"
    }).reset_index().to_dict(orient="records")
    
    # 2. Stage-wise time and cost
    stage_totals = combined_df.groupby(["Project", "Stage"], dropna=False).agg({
        "Duration (decimal)": "sum",
        "Billable Amount": "sum"
    }).reset_index().to_dict(orient="records")
    
    # 3. Monthly/Yearly trends by project
    proj_monthly = combined_df.groupby(["Project", "Month"], dropna=False).agg({
        "Duration (decimal)": "sum",
        "Billable Amount": "sum"
    }).reset_index().sort_values(by="Month").to_dict(orient="records")
    
    proj_yearly = combined_df.groupby(["Project", "Year"], dropna=False).agg({
        "Duration (decimal)": "sum",
        "Billable Amount": "sum"
    }).reset_index().sort_values(by="Year").to_dict(orient="records")
    
    # User Aggregations
    # 1. User total time/cost by Month/Year/Project/Stage
    user_agg = combined_df.groupby(["User", "Month", "Year", "Project", "Stage"], dropna=False).agg({
        "Duration (decimal)": "sum",
        "Billable Amount": "sum"
    }).reset_index().to_dict(orient="records")
    
    # 2. Rate Change log
    rate_changes = []
    # Group by user and find rate changes chronologically
    for user, group in combined_df.groupby("User"):
        group_sorted = group.sort_values(by=["Parsed Start Date", "Start Time"])
        last_rate = None
        for idx, row in group_sorted.iterrows():
            curr_rate = row["Billable Rate"]
            # Exclude non-billable zero rate or establish first rate if non-zero
            if last_rate is None:
                last_rate = curr_rate
                rate_changes.append({
                    "User": user,
                    "Email": row["Email"],
                    "Date": row["Start Date"],
                    "Old Rate": 0.0,
                    "New Rate": curr_rate,
                    "Type": "Initial Rate"
                })
            elif curr_rate != last_rate:
                rate_changes.append({
                    "User": user,
                    "Email": row["Email"],
                    "Date": row["Start Date"],
                    "Old Rate": last_rate,
                    "New Rate": curr_rate,
                    "Type": "Rate Change"
                })
                last_rate = curr_rate
                
    # Prepare JSON structure
    dashboard_data = {
        "projects": {
            "totals": proj_totals,
            "stage_totals": stage_totals,
            "monthly": proj_monthly,
            "yearly": proj_yearly
        },
        "users": {
            "aggregates": user_agg,
            "rate_changes": rate_changes
        }
    }
    
    json_path = os.path.join(export_dir, "dashboard_data.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(dashboard_data, f, indent=2)
        
    print(f"Dashboard aggregation data saved to: {json_path}")
    
    js_path = "dashboard_data.js"
    with open(js_path, "w", encoding="utf-8") as f:
        f.write("window.dashboardData = ")
        json.dump(dashboard_data, f, indent=2)
        f.write(";\n")
        
    print(f"Dashboard JS data saved to: {js_path}")

if __name__ == "__main__":
    clean_and_collate()
